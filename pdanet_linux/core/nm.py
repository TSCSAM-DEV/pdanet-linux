"""The network card, created and configured by NetworkManager.

Creating a TUN device, giving it an address, and steering routes into it all
need ``CAP_NET_ADMIN``.  Asking for it on every ``ip`` command means one
password prompt per command -- and the auto-connect watcher repeats them every
few seconds, which makes the application unusable.

NetworkManager can do the same work without any authentication.  A connection
owned by the user (``connection.permissions user:$USER``) may be added,
activated, and deleted by that user, because polkit grants an active local
session ``org.freedesktop.NetworkManager.settings.modify.own``.  The device is
a *persistent* TUN interface, so once NetworkManager has set its MTU, address,
and routes, an unprivileged process can attach to it with ``TUNSETIFF`` and
simply read and write packets.

Two ordering rules keep the desktop online while all this happens:

* The connection is activated with **no default route and no DNS**.  A default
  route pointing at a TUN device that nobody is reading from blackholes every
  packet, and a ``~.`` DNS domain would take name resolution down with it.
  Address-only is inert: the interface sits on 192.0.2.1/24 (TEST-NET-1,
  RFC 5737), which no real destination uses and which stays clear of both the
  mapped-DNS range and the fake-IP pools.
* Routes and DNS are applied only after the tunnel process is confirmed alive,
  through ``nmcli device reapply``, which updates the live device without
  recreating it -- so the descriptor we already hold stays valid.
"""

from __future__ import annotations

import errno
import fcntl
import os
import pwd
import shutil
import struct
import subprocess

#: ``TUNSETIFF`` from <linux/if_tun.h>.
TUNSETIFF = 0x400454CA
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
#: ``IFF_MULTI_QUEUE`` is *not* used.  See :meth:`NmTun.create`: the device is
#: persistent and NetworkManager closes its descriptor, so a single queue is
#: free for the tunnel process to claim, and a second queue would risk having
#: the kernel hand packets to a queue nobody drains.
IFF_MULTI_QUEUE = 0x0100

#: ``sizeof(struct ifreq)``; the kernel copies the whole union.
_IFREQ_SIZE = 40


class NmError(RuntimeError):
    """Raised when NetworkManager cannot provide the interface."""


def available() -> bool:
    """True when ``nmcli`` is installed and NetworkManager answers."""
    if shutil.which("nmcli") is None:
        return False
    code, _out = run_nmcli("-t", "-f", "RUNNING", "general", timeout=10)
    return code == 0


def _username() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "user")


def run_nmcli(*args: str, timeout: float = 30.0) -> tuple[int, str]:
    """Run ``nmcli`` and return ``(returncode, combined output)``.

    Exposed as a module-level function so tests can replace it and drive every
    branch of :class:`NmTun` without a running NetworkManager.
    """
    try:
        proc = subprocess.run(
            ["nmcli", *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")



def attach(interface: str) -> int:
    """Open ``/dev/net/tun`` and bind it to an existing interface.

    No privilege is needed: the device already exists, was created persistent
    by NetworkManager, and its creator has since closed the descriptor.  With
    the device unclaimed, ``TUNSETIFF`` simply takes it over.

    ``EBUSY`` here means somebody else is holding the device -- a second copy
    of this program, or a connection left over from a crashed run.  That is a
    real error worth surfacing: sharing the device across queues would let the
    kernel hand packets to a queue nobody reads, and the tunnel would look
    connected while carrying nothing.
    """
    try:
        fd = os.open("/dev/net/tun", os.O_RDWR)
    except OSError as exc:
        raise NmError(
            f"cannot open /dev/net/tun: {exc}. The kernel tun module may be "
            "missing."
        ) from exc

    name = interface.encode()[:15]
    request = struct.pack("16sH", name, IFF_TUN | IFF_NO_PI)
    request = request.ljust(_IFREQ_SIZE, b"\0")
    try:
        fcntl.ioctl(fd, TUNSETIFF, request)
    except OSError as exc:
        os.close(fd)
        if exc.errno == errno.EBUSY:
            raise NmError(
                f"{interface} is already held by another process. Close any "
                "other copy of PdaNet, or disconnect and reconnect."
            ) from exc
        raise NmError(
            f"cannot attach to {interface}: {exc}. Is the card still up?"
        ) from exc
    return fd


class NmTun:
    """Owns the NetworkManager connection that backs the network card."""

    def __init__(self, config) -> None:
        self.config = config

    # -- queries ----------------------------------------------------------

    @property
    def name(self) -> str:
        return self.config.connection_name

    def exists(self) -> bool:
        """True when *our* connection exists (same name, type, and interface)."""
        code, out = run_nmcli(
            "-g", "connection.type,connection.interface-name",
            "connection", "show", self.name,
            timeout=15,
        )
        if code != 0:
            return False
        lines = out.strip().splitlines()
        if len(lines) < 2:
            return False
        return lines[0].strip() == "tun" and lines[1].strip() == self.config.interface

    def name_taken(self) -> bool:
        """True when a connection of any kind already uses our name.

        Something else called ``pdanet`` is not ours to delete, so
        :meth:`create` refuses instead of clobbering it.
        """
        code, _out = run_nmcli("connection", "show", self.name, timeout=15)
        return code == 0

    def address_present(self) -> bool:
        """Read-only check that the interface carries our address."""
        try:
            proc = subprocess.run(
                ["ip", "-4", "-o", "addr", "show", self.config.interface],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0 and self.config.address in proc.stdout

    # -- lifecycle --------------------------------------------------------

    def create(self) -> None:
        """Add and activate the connection -- address only, nothing routed."""
        self.delete()

        if self.name_taken():
            raise NmError(
                f"a NetworkManager connection named '{self.name}' already "
                "exists and is not this program's. Rename or remove it, then "
                "try again."
            )

        args = [
            "connection", "add", "type", "tun",
            "con-name", self.name,
            "ifname", self.config.interface,
            "connection.permissions", f"user:{_username()}",
            "connection.autoconnect", "no",
            "ipv4.method", "manual",
            "ipv4.addresses",
            f"{self.config.address}/{_netmask_to_prefix(self.config.netmask)}",
            # Inert until activate_routing(): no default route, no DNS.
            "ipv4.never-default", "yes",
            "ipv4.ignore-auto-routes", "yes",
            "ipv6.method", "disabled",
            "tun.mode", "tun",
            "tun.pi", "no",
            "tun.vnet-hdr", "no",
            # Hand the device to this user.  This is what makes the attach
            # unprivileged: the kernel's ``tun_permitted()`` allows a process
            # to open an existing tun device when its effective uid matches
            # ``tun->owner``, and otherwise demands ``CAP_NET_ADMIN``.  Without
            # an owner the card would be created and then be unopenable by the
            # very process that needs to read it.
            "tun.owner", str(os.getuid()),
            # Deliberately single-queue.  NetworkManager marks the device
            # persistent (``props.persist = TRUE``) and then *closes* its own
            # descriptor -- ``nm_platform_link_tun_add()`` is called with a
            # NULL ``out_fd`` and the fd is owned by an ``nm_auto_close``
            # variable -- so at attach time nobody holds the device and a
            # plain ``TUNSETIFF`` succeeds.
            #
            # Multi-queue would remove the ``EBUSY`` guard, and that guard is
            # worth keeping: with more than one queue the kernel steers packets
            # by flow hash, so a stale or unread queue silently swallows whole
            # connections (measured with eight flows: 2 to 6 of them vanished,
            # against 8 of 8 with a single queue).  Failing loudly with
            # ``EBUSY`` beats a card that looks connected and carries nothing.
            "tun.multi-queue", "no",
        ]
        code, out = run_nmcli(*args)
        if code != 0:
            raise NmError(
                "NetworkManager refused to create the network card. "
                f"It said: {out.strip() or code}"
            )

        code, out = run_nmcli("connection", "up", self.name, timeout=60)
        if code != 0:
            self.delete()
            raise NmError(
                "the network card could not be brought up. "
                f"NetworkManager said: {out.strip() or code}"
            )

    def activate_routing(self) -> None:
        """Send traffic into the card, now that the tunnel carries it.

        ``device reapply`` updates the live device in place.  Re-activating
        the connection instead would recreate the TUN device and orphan the
        descriptor the tunnel process is reading from.

        The routes are deliberately more specific than a lone default route.
        ``mapdns`` answers come from a range outside the card's subnet, so
        they need their own route; without it those connections follow the
        default route, and on a machine with a VPN or proxy the default route
        is somebody else's.  That is the difference between a card that
        reports healthy and one that carries traffic.
        """
        changes: list[str] = ["ipv4.never-default", "no"]

        routes: list[str] = []
        if self.config.default_route:
            # Four /2 routes, not a default route.  A VPN defeats a default
            # route in two different ways: policy routing installs
            # ``from all lookup main suppress_prefixlength 0`` (which hides
            # exactly the prefix-length-0 route), and OpenVPN's
            # ``redirect-gateway def1`` installs /1 halves at metric 0, which
            # win a tie on metric.  /2 routes are suppressed by neither and
            # are longer than a /1, so prefix length decides in their favour
            # before metric is consulted.  See DEFAULT_ROUTE_QUARTERS in
            # :mod:`tun` for the measurements.
            routes.extend(self.config.default_route_quarters)
        # DNS travels over the tunnel, so the resolver must go there too.
        if self.config.map_dns:
            routes.append(f"{self.config.dns}/32")
            mapped = self.config.mapped_dns_route
            if mapped:
                routes.append(mapped)
        if routes:
            changes += ["ipv4.routes", ", ".join(routes)]
        changes += ["ipv4.route-metric", str(self.config.route_metric)]

        if self.config.map_dns:
            changes += [
                "ipv4.dns", self.config.dns,
                "ipv4.dns-search", "~.",
                "ipv4.dns-priority", "-50",
            ]

        code, out = run_nmcli("connection", "modify", self.name, *changes)
        if code != 0:
            raise NmError(
                "could not set up routing for the network card. "
                f"NetworkManager said: {out.strip() or code}"
            )

        code, out = run_nmcli("device", "reapply", self.config.interface, timeout=30)
        if code != 0:
            raise NmError(
                "NetworkManager could not apply the routing to the card. "
                f"It said: {out.strip() or code}"
            )

    def delete(self) -> None:
        """Remove the connection and, with it, the device.  Never raises."""
        if not self.exists():
            return
        run_nmcli("connection", "down", self.name, timeout=30)
        run_nmcli("connection", "delete", self.name, timeout=30)


def _netmask_to_prefix(netmask: str) -> int:
    """Turn ``255.255.255.0`` into ``24``."""
    try:
        parts = [int(part) for part in netmask.split(".")]
    except ValueError:
        raise NmError(f"bad netmask: {netmask!r}") from None
    if len(parts) != 4:
        raise NmError(f"bad netmask: {netmask!r}")
    return sum(bin(part).count("1") for part in parts)
