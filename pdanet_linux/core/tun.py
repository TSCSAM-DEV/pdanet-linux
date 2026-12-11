"""The virtual network card: a TUN device bridged to the phone.

This is the Linux answer to ``pneteth.sys``.  On Windows PdaNet installs an
NDIS Ethernet miniport and ``PdaNetPC.exe`` runs a whole IP stack behind it.
On Linux a TUN device plus ``hev-socks5-tunnel`` does the same job with far
less code: the kernel hands us IP packets, ``hev`` turns them into SOCKS5
connections, and our relay carries those to the phone.

Creating the device and steering routes into it need ``CAP_NET_ADMIN``.  Rather
than asking for it -- one polkit prompt per ``ip`` invocation, and the watcher
would repeat them forever -- the card is created by NetworkManager as a
user-owned connection (:mod:`.nm`).  That needs no authentication, and it also
makes the card a normal NetworkManager device: it appears in ``nmcli``, in the
applet, and in tools that enumerate connections.

The tunnel process then receives the interface descriptor as an inherited file
descriptor (``HEV_TUN_FD``).  With an external descriptor ``hev`` skips MTU,
address, and link-state configuration entirely -- those need privileges, and
NetworkManager has already done them -- so nothing in the data path runs as
root.

The old privileged path is kept as a fallback for machines without
NetworkManager, where ``pkexec``/``sudo`` are the only way in.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import orphans

#: Starts the tunnel so that it dies with this program.  See the file.
_LAUNCHER = Path(__file__).with_name("tunnel_launch.py")

#: Where the program's tunnels write their log.  A tunnel is recognised as
#: ours partly by writing here, so this has to be the path its config is given.
LOG_PATH = Path.home() / ".cache" / "pdanet-linux" / "tunnel.log"


def clear_leftover_tunnels(binary: str) -> int:
    """Close any of this program's tunnels still running; return how many.

    The last guard before a tunnel is started.  Whatever is still running --
    from an earlier run, or from a connect that failed in this one -- is
    closed first, so the program never has two tunnels on the one card.  A
    tunnel this process holds is not touched: it is a child of this process,
    which is one of the things the finder rules out.
    """
    try:
        found = orphans.sweep(Path(binary), LOG_PATH, log=lambda _message: None)
    except Exception:
        return 0
    return len(found)

from . import nm

#: Interface name.  Short, because Linux limits names to 15 characters.
DEFAULT_IFACE = "pdtun0"

#: The address the interface gets.  TEST-NET-1 (RFC 5737): reserved for
#: documentation, so it is never routed on any real network and cannot clash
#: with a home, office, or VPN subnet.
#:
#: Two hard rules decide this value, and breaking either one is silent:
#:
#: * it must **not** overlap :data:`MAPDNS_NETWORK`, or the kernel delivers the
#:   fake DNS answers locally instead of into the TUN;
#: * it must **not** overlap :data:`FAKEIP_POOLS`, the block that fake-IP DNS
#:   proxies hand out.  A machine running one of those (xray, sing-box, clash,
#:   mihomo all default to 198.18.0.0/15) resolves every name to an address in
#:   that block, so a card sitting there swallows the connections.
DEFAULT_ADDRESS = "192.0.2.1"

#: /24 of the same documentation block.
DEFAULT_NETMASK = "255.255.255.0"

#: Route metric used when nothing better is known.  The effective value is
#: lowered at bring-up time whenever the machine already has a lower-metric
#: default route (a VPN, say).  The metric is not what makes the card carry
#: traffic -- that is the /2 quarters; it only keeps the new routes from
#: colliding with routes that are already there.
ROUTE_METRIC = 5

#: The subnet applied when the card is created.  Kept at /24: a wider mask
#: installs a connected route that covers more addresses than the card should
#: own, and whichever of those overlap a real destination get hijacked.
CARD_PREFIX = 24

#: DNS resolver the phone's own mapper forwards to.  ``mapdns`` in hev turns
#: lookups for this address into SOCKS5 connections, which is the only way to
#: carry DNS over a TCP-only link.
DNS_ADDRESS = "1.1.1.1"
DNS_PORT = 53

#: The range ``mapdns`` allocates fake answers from.  Must not overlap the
#: card's own subnet, or those answers are delivered locally and never reach
#: the tunnel.
#:
#: ``198.18.0.0/16`` is RFC 2544 benchmarking space: no real destination uses
#: it, so a fake answer can never collide with a genuine one.  A /16 (not a
#: /24) is required by ``hev``: ``mapped_dns_construct`` refuses a cache larger
#: than the host part of the mask, and the cache holds 10000 names.
#:
#: Fake-IP proxies also draw from ``198.18.0.0/15``, so this range is shared
#: with them on purpose -- what matters is that the *card* stays outside both,
#: and that this range is routed into the card explicitly.
MAPDNS_NETWORK = "198.18.0.0"
MAPDNS_NETMASK = "255.255.0.0"

#: Blocks that fake-IP DNS proxies hand out on the desktop.  xray, sing-box,
#: clash and mihomo all default to ``198.18.0.0/15``.  The card must stay
#: outside it: a machine running such a proxy resolves every name to an
#: address in this block, and a card whose own subnet covers one of those
#: addresses makes the kernel deliver the connection locally.  The failure is
#: invisible from the tunnel's point of view -- the log shows a healthy link
#: and no traffic -- so it is checked up front.
FAKEIP_POOLS = ("198.18.0.0/15",)

#: The four quarters of the IPv4 unicast space, installed instead of ``default``.
#:
#: A plain default route loses to a VPN in two different ways, and both were
#: measured in a throwaway network namespace:
#:
#: *Policy routing.*  WireGuard and WARP install::
#:
#:     218: from all lookup main suppress_prefixlength 0
#:
#: ``suppress_prefixlength 0`` suppresses routes whose prefix length is 0 --
#: exactly the default route, and nothing else.  With that rule in place,
#: ``ip route get 1.1.1.1`` returned the VPN's device even with
#: ``default dev card metric 0`` in the main table.
#:
#: *``redirect-gateway def1``.*  OpenVPN does not touch the default route; it
#: adds the pair ``0.0.0.0/1`` and ``128.0.0.0/1`` at metric 0, which is more
#: specific than a default.  A card that installs the same two prefixes at a
#: worse metric loses the tie on metric and carries nothing.  Measured: with
#: an OpenVPN-style def1 pair at metric 0 in place, a card /1 pair at metric 1
#: never won a single ``ip route get``.
#:
#: Both hazards have the same answer: cover the space with routes *longer*
#: than a /1.  Four ``/2`` routes are not a default (so the suppression rule
#: leaves them alone) and are longer than any def1 half (so prefix length
#: decides before metric).  Measured in the same namespace, the card's /2
#: quarters at metric 50 won ``ip route get`` for every probe destination with
#: the def1 pair present, and still won once WireGuard's two rules were added.
#:
#: A tunnel that installs /2 routes of its own would still win on metric.
#: That is reported by :func:`route_conflict` rather than answered by
#: escalating to /3 and /4: each step narrower steals more specific
#: destinations from the other tunnel, and every VPN in common use stops at
#: the def1 pair.
DEFAULT_ROUTE_QUARTERS = ("0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/2")


class TunError(RuntimeError):
    """Raised when the virtual interface cannot be created or configured."""


def _binary(name: str) -> str | None:
    return shutil.which(name)


def _run_privileged(args: list[str], *, timeout: float = 20.0) -> tuple[int, str]:
    """Run a command as root, trying pkexec, then sudo -n, then directly.

    Returns ``(returncode, combined output)``.  A return code of 127 means no
    privilege mechanism was available at all.

    Only used by :class:`PrivilegedInterface`, the fallback for systems
    without NetworkManager; the default path never asks for a password.
    """
    attempts: list[list[str]] = []
    # When the process already holds the privilege -- run as root, or inside
    # a user namespace that maps root -- asking for it again only gets in the
    # way, so try the bare command first.
    root = os.geteuid() == 0
    if root:
        attempts.append(list(args))
    pkexec = _binary("pkexec")
    if pkexec:
        attempts.append([pkexec, *args])
    sudo = _binary("sudo")
    if sudo:
        attempts.append([sudo, "-n", *args])
    if not root:
        attempts.append(list(args))

    last: tuple[int, str] = (127, "no privilege helper found")
    for command in attempts:
        try:
            proc = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last = (127, str(exc))
            continue
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0:
            return 0, output
        last = (proc.returncode, output)
        # pkexec without an agent hangs or fails with 126/127; sudo -n says
        # "a password is required".  Both mean: try the next mechanism.
        if proc.returncode in (126, 127) or "password is required" in output:
            continue
        # A real failure (e.g. the interface already exists) should stop us.
        return last
    return last


@dataclass
class TunConfig:
    """Everything the card and ``hev-socks5-tunnel`` need to know."""

    interface: str = DEFAULT_IFACE
    address: str = DEFAULT_ADDRESS
    netmask: str = DEFAULT_NETMASK
    mtu: int = 1500
    relay_host: str = "127.0.0.1"
    relay_port: int = 1080
    log_path: str | None = None
    #: Enable UDP relaying.  The phone's protocol is TCP-only in USB mode, so
    #: this stays off unless a future link supports it.
    udp: bool = False
    #: Map DNS onto SOCKS5 so name resolution works over the tunnel.
    map_dns: bool = True
    #: Steer the default route into the card.  Applied only once the tunnel is
    #: confirmed alive -- a default route into a TUN nobody reads blackholes
    #: the machine.
    default_route: bool = True
    #: NetworkManager connection name.
    connection_name: str = "pdanet"
    #: Resolver used when :attr:`map_dns` is on.
    dns: str = DNS_ADDRESS
    #: Route metric for everything installed through the card.
    route_metric: int = ROUTE_METRIC

    def _check_ranges(self) -> None:
        """Refuse a config whose addresses collide with anything local.

        Two collisions are possible and both are silent -- DNS resolves,
        nothing connects -- so they are worth failing loudly instead:

        * the card's subnet overlapping the range ``mapdns`` hands out.  The
          kernel delivers a packet addressed inside the card's own subnet to
          the link rather than into the TUN, so those answers never leave.
        * the card's subnet overlapping a fake-IP pool.  A machine running
          xray/sing-box/clash resolves every name to an address in
          ``198.18.0.0/15``; a card covering part of that block swallows the
          connections the local resolver just told the application to make.
          This is what broke a real session: the card was on 198.18.0.1/24,
          the desktop's proxy answered 198.19.203.68, and every connection
          was delivered locally instead of being carried.
        """
        card = _subnet(self.address, self.netmask)
        if card is None:
            return

        if self.map_dns:
            mapped = _subnet(MAPDNS_NETWORK, MAPDNS_NETMASK)
            if mapped is not None and card.overlaps(mapped):
                raise TunError(
                    f"the network card ({self.address}/{self.netmask}) overlaps "
                    f"the range reserved for mapped DNS answers "
                    f"({MAPDNS_NETWORK}/{MAPDNS_NETMASK}). Every DNS answer "
                    "would be delivered locally instead of through the tunnel. "
                    "Change one of them."
                )

        for pool in FAKEIP_POOLS:
            if card.overlaps(ipaddress.IPv4Network(pool)):
                raise TunError(
                    f"the network card ({self.address}/{self.netmask}) overlaps "
                    f"{pool}, which fake-IP DNS proxies (xray, sing-box, clash, "
                    "mihomo) hand out. On a machine running one of those, every "
                    "resolved name would point at an address the kernel "
                    "delivers locally instead of through the tunnel. Move the "
                    "card to another range."
                )

    @property
    def default_route_quarters(self) -> list[str]:
        """The routes that carry "everything" into the card.

        Returned even when :attr:`default_route` is off only by the caller's
        choice; this property itself does not consult it.  See
        :data:`DEFAULT_ROUTE_QUARTERS` for why these are four ``/2`` routes
        instead of a single default route, and why /1 is not enough.
        """
        return list(DEFAULT_ROUTE_QUARTERS)

    @property
    def mapped_dns_route(self) -> str | None:
        """The route that must exist for mapped answers to reach the card.

        ``mapdns`` hands out addresses from its own range, which is *not* the
        card's subnet.  Without an explicit route those packets follow the
        default route -- fine in isolation, but on a machine with a VPN or a
        proxy their default route wins and every DNS-derived connection leaves
        the wrong way.  Installing the mapped range as a host route into the
        card removes the dependency on who owns the default route.
        """
        if not self.map_dns:
            return None
        network = _subnet(MAPDNS_NETWORK, MAPDNS_NETMASK)
        if network is None:
            return None
        return str(network)

    def render(self) -> str:
        self._check_ranges()
        lines = [
            "tunnel:",
            f"  name: {self.interface}",
            f"  mtu: {self.mtu}",
            f"  ipv4: {self.address}",
            f"  ipv6: 'fc00::1'",
            "",
            "socks5:",
            f"  port: {self.relay_port}",
            f"  address: {self.relay_host}",
            f"  udp: {'udp' if self.udp else 'off'}",
        ]
        if self.map_dns:
            lines += [
                "",
                "mapdns:",
                f"  address: {DNS_ADDRESS}",
                f"  port: {DNS_PORT}",
                f"  network: {MAPDNS_NETWORK}",
                f"  netmask: {MAPDNS_NETMASK}",
                "  cache-size: 10000",
            ]
        lines += [
            "",
            "misc:",
            f"  log-file: {self.log_path or 'stderr'}",
            "  log-level: info",
            "  task-stack-size: 20480",
            "  connect-timeout: 10000",
            "  read-write-timeout: 120000",
            "",
        ]
        return "\n".join(lines)


@dataclass
class TunInfo:
    interface: str
    address: str
    netmask: str
    mtu: int
    relay_host: str
    relay_port: int


class _TunnelProcess:
    """Runs ``hev-socks5-tunnel``, optionally with an inherited descriptor."""

    def __init__(self, binary: str, config: TunConfig) -> None:
        self.binary = binary
        self.config = config
        self.process: subprocess.Popen | None = None
        self._config_path: Path | None = None
        self._tun_fd: int | None = None
        #: The thread the tunnel was started from.  It has to outlive the
        #: tunnel: see ``start``.
        self._keeper: threading.Thread | None = None
        self._started = threading.Event()
        self._start_error: TunError | None = None

    @property
    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def write_config(self) -> None:
        handle = tempfile.NamedTemporaryFile(
            "w", prefix="pdanet-hev-", suffix=".yaml", delete=False
        )
        try:
            handle.write(self.config.render())
        finally:
            handle.close()
        self._config_path = Path(handle.name)

    def take_fd(self, fd: int) -> None:
        self._tun_fd = fd

    def start(self) -> None:
        """Launch hev.  With a descriptor this needs no privileges at all."""
        if self._config_path is None:
            self.write_config()

        env = dict(os.environ)
        pass_fds: tuple[int, ...] = ()
        if self._tun_fd is not None:
            env["HEV_TUN_FD"] = str(self._tun_fd)
            pass_fds = (self._tun_fd,)
            # Through the launcher, so the tunnel dies with this program even
            # when the program is killed outright.  Measured: started directly
            # it outlived a SIGKILLed program every time and was left holding
            # the card and a core.
            command = [sys.executable, "-I", "-B", str(_LAUNCHER), "9", "--",
                       self.binary, str(self._config_path)]
        else:
            # Fallback path: hev must open /dev/net/tun and configure the
            # device itself, which needs privilege.
            pkexec = _binary("pkexec")
            sudo = _binary("sudo")
            if os.geteuid() == 0:
                command = [self.binary, str(self._config_path)]
            elif pkexec:
                command = [pkexec, self.binary, str(self._config_path)]
            elif sudo:
                command = [sudo, "-n", self.binary, str(self._config_path)]
            else:
                command = [self.binary, str(self._config_path)]

        # The tunnel is started from a thread of its own, and that thread
        # stays alive for as long as the tunnel does.  It has to.
        #
        # The launcher asks the kernel to end the tunnel when its *parent*
        # exits, and on Linux "parent" here means the thread that created the
        # process, not the process as a whole.  The program creates the tunnel
        # from a worker thread that finishes as soon as the connection is up,
        # so a tunnel created on that thread died the moment the connection
        # was made -- measured to the second, and it was the whole of the 1.0.6
        # failure: connected, then cut three seconds later when the monitor
        # found the tunnel gone.  A thread that does nothing but wait on the
        # tunnel is the shortest-lived thread that is still long enough.
        self._keeper = threading.Thread(
            target=self._keeper_main, name="tunnel-keeper", daemon=True,
            args=(command, env, pass_fds),
        )
        self._started.clear()
        self._start_error = None
        self._keeper.start()
        # Return as soon as the process exists, so that wait_ready(), which
        # follows at once, has something to look at.  A failure to start is
        # raised here, on the caller's thread, where it was raised before.
        self._started.wait(timeout=30.0)
        if self._start_error is not None:
            raise self._start_error
        if self.process is None:
            raise TunError("the tunnel process was not started")

    def _keeper_main(self, command, env, pass_fds) -> None:
        """Start the tunnel, then stay alive until it ends."""
        try:
            log = (
                open(self.config.log_path, "ab", buffering=0)
                if self.config.log_path
                else subprocess.DEVNULL
            )
            try:
                self.process = subprocess.Popen(
                    command,
                    stdout=log,
                    stderr=subprocess.STDOUT if log is not subprocess.DEVNULL
                    else subprocess.DEVNULL,
                    env=env,
                    pass_fds=pass_fds,
                    start_new_session=True,
                )
            finally:
                if log is not subprocess.DEVNULL:
                    log.close()
        except OSError as exc:
            self._start_error = TunError(f"could not start the tunnel process: {exc}")
            self._started.set()
            return
        self._started.set()
        # Nothing more to do but outlive the tunnel: wait for it.  If it is
        # ended by stop(), that call waits on the Popen object itself and
        # this wait returns at the same time.
        self.process.wait()

    def wait_ready(self, timeout: float = 8.0) -> None:
        """Confirm the process did not exit during startup."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise TunError(
                    "the tunnel process exited immediately "
                    f"(code {self.process.returncode}). "
                    "Check the log for details."
                )
            time.sleep(0.15)
        # Still running after the grace period: treat as up.

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except OSError:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except OSError:
                    process.kill()

        if self._tun_fd is not None:
            try:
                os.close(self._tun_fd)
            except OSError:
                pass
            self._tun_fd = None

        if self._config_path is not None:
            try:
                self._config_path.unlink()
            except OSError:
                pass
            self._config_path = None


class VirtualInterface:
    """The network card, backed by a NetworkManager connection.

    ``start()`` is deliberately staged.  The card comes up inert -- address
    only, no default route, no DNS -- so a failure never takes the desktop
    offline.  Routing is applied by :meth:`activate_routing`, which the
    manager calls only after the tunnel is confirmed to be carrying traffic.
    """

    def __init__(
        self,
        binary: str | os.PathLike[str],
        config: TunConfig,
        *,
        routes: list[str] | None = None,
    ) -> None:
        self.binary = str(binary)
        self.config = config
        self.routes = routes or []
        self._nm = nm.NmTun(config)
        self._tunnel = _TunnelProcess(self.binary, config)
        self._lock = threading.RLock()
        self._routing_active = False

    # -- availability -----------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._tunnel.is_running

    @property
    def tunnel_pid(self) -> int | None:
        """The tunnel process's pid, or None when there is none.

        For the report: a tunnel that is alive but carrying nothing looks
        exactly like one that is not running, unless its pid can be named.
        """
        process = self._tunnel.process
        return process.pid if process is not None else None

    def interface_exists(self) -> bool:
        try:
            proc = subprocess.run(
                ["ip", "link", "show", self.config.interface],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    # -- lifecycle --------------------------------------------------------

    def start(self) -> TunInfo:
        with self._lock:
            if self._tunnel.is_running:
                return self.info()

            if not Path(self.binary).is_file():
                raise TunError(
                    f"the tunnel binary is missing: {self.binary}. "
                    "Re-run the installer so it can fetch hev-socks5-tunnel."
                )

            # Never a second tunnel on the card: whatever is still running is
            # closed before this one starts.
            clear_leftover_tunnels(self.binary)

            if not nm.available():
                raise TunError(
                    "NetworkManager is not available, so the network card "
                    "cannot be created without administrator rights. Install "
                    "NetworkManager (package 'network-manager') and try again."
                )

            self._nm.create()

            try:
                fd = nm.attach(self.config.interface)
                self._tunnel.take_fd(fd)
                self._tunnel.write_config()
                self._tunnel.start()
                self._tunnel.wait_ready()
            except Exception:
                self._tunnel.stop()
                self._nm.delete()
                raise

            return self.info()

    def activate_routing(self) -> None:
        """Start steering traffic into the card.

        Called once the tunnel is confirmed alive.  Until this point the card
        carries an address and nothing else, so no traffic can be lost.
        """
        with self._lock:
            if self._routing_active:
                return
            self._nm.activate_routing()
            self._routing_active = True

    def stop(self) -> None:
        with self._lock:
            # Take the routing down first.  Deleting the connection removes the
            # default route; if the tunnel were killed first there would be a
            # window where the desktop points its traffic at a card nobody is
            # reading, which looks like a total network outage.
            self._nm.delete()
            self._tunnel.stop()
            self._routing_active = False

    # -- introspection ----------------------------------------------------

    def info(self) -> TunInfo:
        return TunInfo(
            interface=self.config.interface,
            address=self.config.address,
            netmask=self.config.netmask,
            mtu=self.config.mtu,
            relay_host=self.config.relay_host,
            relay_port=self.config.relay_port,
        )

    def counters(self) -> tuple[int, int] | None:
        """Read ``/sys/class/net/<iface>/statistics`` for RX and TX bytes."""
        base = Path("/sys/class/net") / self.config.interface / "statistics"
        try:
            rx = int((base / "rx_bytes").read_text().strip())
            tx = int((base / "tx_bytes").read_text().strip())
        except (OSError, ValueError):
            return None
        return tx, rx

    def owns_default_route(self) -> bool:
        """See :func:`owns_default_route`."""
        return owns_default_route(self.config.interface)

    def route_conflict(self) -> str | None:
        """See :func:`route_conflict`."""
        return route_conflict(self.config.interface)


class PrivilegedInterface:
    """Fallback for systems without NetworkManager.

    Creates the device with ``ip tuntap`` through ``pkexec``/``sudo`` and lets
    ``hev`` open it itself.  Every step prompts for a password, which is why
    this is not the default.
    """

    def __init__(
        self,
        binary: str | os.PathLike[str],
        config: TunConfig,
        *,
        routes: list[str] | None = None,
    ) -> None:
        self.binary = str(binary)
        self.config = config
        self.routes = routes or []
        self._tunnel = _TunnelProcess(self.binary, config)
        self._lock = threading.RLock()
        self._added_routes: list[str] = []

    @property
    def is_running(self) -> bool:
        return self._tunnel.is_running

    @property
    def tunnel_pid(self) -> int | None:
        """The tunnel process's pid, or None when there is none.

        For the report: a tunnel that is alive but carrying nothing looks
        exactly like one that is not running, unless its pid can be named.
        """
        process = self._tunnel.process
        return process.pid if process is not None else None

    def interface_exists(self) -> bool:
        try:
            proc = subprocess.run(
                ["ip", "link", "show", self.config.interface],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    def start(self) -> TunInfo:
        with self._lock:
            if self._tunnel.is_running:
                return self.info()

            if not Path(self.binary).is_file():
                raise TunError(
                    f"the tunnel binary is missing: {self.binary}. "
                    "Re-run the installer so it can fetch hev-socks5-tunnel."
                )

            # Never a second tunnel on the card: whatever is still running is
            # closed before this one starts.
            clear_leftover_tunnels(self.binary)

            if not self.interface_exists():
                code, output = _run_privileged(
                    ["ip", "tuntap", "add", "dev", self.config.interface,
                     "mode", "tun"]
                )
                if code != 0 and "exists" not in output.lower():
                    raise TunError(
                        "could not create the network interface. "
                        f"The system said: {output.strip() or code}"
                    )
                _run_privileged(["ip", "link", "del", self.config.interface])

            self._tunnel.write_config()
            self._tunnel.start()

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if not self._tunnel.is_running:
                    raise TunError(
                        "the tunnel process exited immediately. "
                        "Check the log for details."
                    )
                if self.interface_exists():
                    break
                time.sleep(0.15)
            else:
                raise TunError(
                    f"the interface {self.config.interface} never appeared. "
                    "The tunnel process may have failed to open /dev/net/tun."
                )

            self._configure_interface()
            return self.info()

    def activate_routing(self) -> None:
        """Install the routes, now that the tunnel is known to be alive."""
        with self._lock:
            self._install_routes()
    def _configure_interface(self) -> None:
        prefix = _netmask_to_prefix(self.config.netmask)
        for args in (
            ["ip", "link", "set", self.config.interface, "up"],
            ["ip", "addr", "replace",
             f"{self.config.address}/{prefix}",
             "dev", self.config.interface],
        ):
            code, output = _run_privileged(args)
            if code != 0:
                raise TunError(
                    f"could not configure {self.config.interface}: "
                    f"{output.strip() or code}"
                )

    def _install_routes(self) -> None:
        """Add the routes this card should carry (fallback path only)."""
        wanted: list[str] = []
        if self.config.default_route:
            wanted.extend(self.config.default_route_quarters)
        if self.config.map_dns:
            wanted.append(f"{self.config.dns}/32")
            mapped = self.config.mapped_dns_route
            if mapped:
                wanted.append(mapped)
        wanted.extend(self.routes)

        for route in wanted:
            code, _output = _run_privileged(
                ["ip", "route", "replace", route,
                 "dev", self.config.interface,
                 "metric", str(self.config.route_metric)]
            )
            if code == 0:
                self._added_routes.append(route)

    def stop(self) -> None:
        with self._lock:
            for route in reversed(self._added_routes):
                _run_privileged(["ip", "route", "del", route,
                                 "dev", self.config.interface])
            self._added_routes.clear()

            self._tunnel.stop()

            if self.interface_exists():
                _run_privileged(["ip", "link", "del", self.config.interface])

    def info(self) -> TunInfo:
        return TunInfo(
            interface=self.config.interface,
            address=self.config.address,
            netmask=self.config.netmask,
            mtu=self.config.mtu,
            relay_host=self.config.relay_host,
            relay_port=self.config.relay_port,
        )

    def counters(self) -> tuple[int, int] | None:
        base = Path("/sys/class/net") / self.config.interface / "statistics"
        try:
            rx = int((base / "rx_bytes").read_text().strip())
            tx = int((base / "tx_bytes").read_text().strip())
        except (OSError, ValueError):
            return None
        return tx, rx

    #: The fallback path installs its routes itself, so the same read-only
    #: check applies; it is defined once and shared with the default path.
    def owns_default_route(self) -> bool:
        """See :func:`owns_default_route`."""
        return owns_default_route(self.config.interface)

    def route_conflict(self) -> str | None:
        """See :func:`route_conflict`."""
        return route_conflict(self.config.interface)


def create_interface(
    binary: str | os.PathLike[str],
    config: TunConfig,
    *,
    routes: list[str] | None = None,
):
    """Build the best available implementation for this machine."""
    if nm.available():
        return VirtualInterface(binary, config, routes=routes)
    return PrivilegedInterface(binary, config, routes=routes)


def choose_route_metric(preferred: int = ROUTE_METRIC) -> int:
    """Return a metric for the card's routes that cannot collide with anything.

    The card installs four ``/2`` quarters rather than a default route (see
    :data:`DEFAULT_ROUTE_QUARTERS`), so the metric is not what makes the card
    win: a /2 is longer than both a default and the /1 halves OpenVPN's
    ``redirect-gateway def1`` adds, and prefix length is compared before
    metric.  Measured in a namespace, the four quarters at metric 50 beat an
    OpenVPN-style def1 pair at metric 0, and also beat WireGuard's
    ``suppress_prefixlength 0`` rule.

    What still matters is not colliding.  The kernel refuses a second route
    with *the same prefix and the same metric* (``RTNETLINK answers: File
    exists``), which would make ``activate_routing`` fail.  So the metric is
    kept one below the best default route already installed, purely to stay
    clear of whatever the machine already has.

    Metric 0 used to be refused outright, on the reasoning that it is unsigned
    and therefore unbeatable.  That reasoning applied to a default route; with
    the ``/2`` quarters it no longer does, and refusing would have blocked
    connecting on every machine running WireGuard -- which installs its own
    route at metric 0 -- for no reason.

    Read-only: it only inspects the current routing table.
    """
    try:
        proc = subprocess.run(
            ["ip", "-4", "route", "show", "default"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return preferred
    if proc.returncode != 0:
        return preferred

    best: int | None = None
    for line in proc.stdout.splitlines():
        fields = line.split()
        if "default" not in fields:
            continue
        metric = 0  # the kernel's default when no metric is given
        if "metric" in fields:
            try:
                metric = int(fields[fields.index("metric") + 1])
            except (IndexError, ValueError):
                continue
        if best is None or metric < best:
            best = metric
    if best is None:
        return preferred
    # One better than the best route already installed, but never below 1:
    # 0 is legal in the kernel, yet ``ipv4.route-metric 0`` is ambiguous in
    # NetworkManager (a non-positive value can mean "let me choose").
    return max(1, best - 1)


#: Destinations used to ask the kernel which device traffic would really use.
#: All are public addresses no ordinary network routes specifically: two RFC
#: 5737 documentation blocks and a well-known anycast resolver.  Whatever
#: answers for them is the default route in effect, including policy routing
#: that a plain ``ip route show default`` cannot reveal.
PROBE_DESTINATIONS = ("203.0.113.1", "1.1.1.1")


def route_device(destination: str) -> str | None:
    """Ask the kernel which interface a packet to ``destination`` would use.

    This is the only honest way to answer the question on a machine with
    policy routing.  ``ip route show default`` lists the *main* table, but a
    VPN installs rules such as::

        218: from all lookup main suppress_prefixlength 0
        219: not from all fwmark 0xca6c lookup 51820

    ``suppress_prefixlength 0`` makes the kernel ignore every default route in
    the main table, so a card relying on a default route is never consulted no
    matter what metric it has.  Measured in a namespace: with those two rules
    installed, ``ip route get 1.1.1.1`` returned the VPN device even when the
    main table held ``default dev card metric 0``.

    This is why the card installs the four ``/2`` quarters instead of a
    default route -- prefix length 0 is what the suppression rule hides, and a
    /2 is longer than either half of a def1 pair -- and why this function
    exists to verify the result rather than trusting the table.  ``ip route
    get`` evaluates the same rules the packet will, including the caller's
    uid, so it reports the real answer for this process.
    """
    try:
        proc = subprocess.run(
            ["ip", "-4", "route", "get", destination],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    fields = proc.stdout.split()
    if "dev" not in fields:
        return None
    try:
        return fields[fields.index("dev") + 1]
    except IndexError:
        return None


def route_devices(
    destinations: tuple[str, ...] = PROBE_DESTINATIONS,
) -> dict[str, str | None]:
    """Map each probe destination to the device the kernel would use."""
    return {dest: route_device(dest) for dest in destinations}


def owns_default_route(
    interface: str, destinations: tuple[str, ...] = PROBE_DESTINATIONS
) -> bool:
    """True when every probe destination leaves through ``interface``."""
    devices = route_devices(destinations)
    return bool(devices) and all(device == interface for device in devices.values())


def route_conflict(
    interface: str, destinations: tuple[str, ...] = PROBE_DESTINATIONS
) -> str | None:
    """Explain how traffic escapes the card, or None when it does not.

    Returned text is shown to the user, so it names the device that wins: a
    message saying "another route has a lower metric" is useless when the real
    cause is a more specific route or a policy rule.

    This is the backstop, not the mechanism.  The card normally wins by
    installing the /2 quarters (see :data:`DEFAULT_ROUTE_QUARTERS`) rather
    than a default route.  If a probe destination still escapes -- something
    more specific than a /2 is claiming it, or the routes never went in --
    this says which device took it.
    """
    devices = route_devices(destinations)
    escaping = sorted({dev for dev in devices.values() if dev != interface},
                      key=lambda dev: str(dev))
    if not escaping:
        return None

    named = ", ".join(dev or "no route" for dev in escaping)
    reaches_card = any(dev == interface for dev in devices.values())
    if not reaches_card:
        return (
            "Traffic is not going through the network card: the kernel sends "
            f"it to {named}. The card's routes are not in place, or another "
            "tunnel has more specific routes. Disconnect the other tunnel and "
            "connect again."
        )
    return (
        "Part of the traffic is bypassing the network card: the kernel sends "
        f"some of it to {named}. Another tunnel is intercepting it; "
        "disconnect that tunnel, then connect again."
    )


def _subnet(address: str, netmask: str):
    """Return an ``ipaddress.IPv4Network`` for an address and a netmask."""
    try:
        prefix = _netmask_to_prefix(netmask)
        return ipaddress.IPv4Network(f"{address}/{prefix}", strict=False)
    except (ValueError, TunError):
        return None


def _netmask_to_prefix(netmask: str) -> int:
    """Turn ``255.255.255.0`` into ``24``."""
    try:
        parts = [int(part) for part in netmask.split(".")]
    except ValueError:
        raise TunError(f"bad netmask: {netmask!r}") from None
    if len(parts) != 4:
        raise TunError(f"bad netmask: {netmask!r}")
    bits = 0
    for part in parts:
        bits += bin(part).count("1")
    return bits


def default_asset_dirs() -> list[Path]:
    """Where the bundled tunnel binary may live.

    ``data/bin`` sits at the project root in a checkout and at the install
    prefix (``~/.local/share/pdanet-linux``) after ``install.sh``, so resolving
    from this file covers both.
    """
    root = Path(__file__).resolve().parents[2]
    return [root / "data" / "bin", Path.home() / ".local" / "share" / "pdanet-linux" / "data" / "bin"]


def find_binary(roots: list[Path] | None = None) -> Path | None:
    """Locate ``hev-socks5-tunnel`` in the package or on ``PATH``."""
    candidates: list[Path] = []
    if roots:
        candidates.extend(root / "hev-socks5-tunnel" for root in roots)
    which = shutil.which("hev-socks5-tunnel")
    if which:
        candidates.append(Path(which))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None
