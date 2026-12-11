"""Connection manager: the single owner of the link, the relay, and the NIC.

The UI never touches adb, sockets, or ``ip``.  It asks the manager to
``connect()`` or ``disconnect()`` and listens for state changes, which keeps
the GTK main loop free of blocking work and gives one place to enforce two
invariants:

* the tunnel only starts when :class:`~.gate.ActivationGate` agrees, and
* whatever was created -- interface, routes, adb forward, threads -- is torn
  down again, in reverse order, on every exit path.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from . import orphans, report
from .adb import Adb, AdbError, Device
from .gate import ActivationGate, Readiness, Trigger
from .tun import (
    TunConfig,
    TunError,
    TunInfo,
    choose_route_metric,
    create_interface,
    default_asset_dirs,
    find_binary,
)

from .tunnel import TunnelError, TunnelInfo, UsbTunnel


class State(Enum):
    DISCONNECTED = "disconnected"
    CHECKING = "checking"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"
    ERROR = "error"


#: Fallback text for the routing warning, used by the tests and as the
#: message when no specific device name could be determined.  The live
#: message normally comes from :func:`~.tun.route_conflict`, which names the
#: device that is actually winning.
ROUTE_WARNING = (
    "Traffic is not going through the network card. Another route (a VPN, or "
    "a proxy) is taking it instead. Disconnect that route and connect again."
)


@dataclass
class Status:
    state: State = State.DISCONNECTED
    message: str = ""
    device: Device | None = None
    info: TunnelInfo | None = None
    nic: TunInfo | None = None
    readiness: Readiness | None = None
    error: str | None = None
    bytes_up: int = 0
    bytes_down: int = 0
    connections: int = 0
    adb_version: str = ""
    trigger: Trigger = Trigger.NONE
    timestamp: float = 0.0


Listener = Callable[[Status], None]


class ConnectionManager:
    """Coordinates the gate, the phone link, and the virtual network card."""

    def __init__(
        self,
        adb: Adb | None = None,
        *,
        asset_dirs: list[Path] | None = None,
        auto_connect: bool = False,
        sweep_orphans: bool = False,
    ) -> None:
        self.adb = adb or Adb()
        self.gate = ActivationGate(self.adb)
        self.tunnel = UsbTunnel(self.adb)

        self._asset_dirs = asset_dirs if asset_dirs is not None else default_asset_dirs()
        self._nic = None
        self._status = Status(timestamp=time.time())
        self._listeners: list[Listener] = []
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._monitor: threading.Thread | None = None
        self._stop_monitor = threading.Event()

        # Auto-connect: poll the gate while idle and start the moment the
        # phone begins tethering or the desktop joins its hotspot.  Off by
        # default so tests stay deterministic; the app turns it on.
        self._auto_connect = auto_connect
        self._suppressed: Trigger | None = None
        #: The routing warning currently shown, if any.  Kept so the monitor
        #: can tell its own text apart from a real failure and clear it.
        self._route_text: str | None = None
        self._watcher: threading.Thread | None = None
        self._stop_watcher = threading.Event()
        if auto_connect:
            self._start_watcher()

        # A tunnel left behind by an earlier run is closed now, in the
        # background.  Off unless asked: a test that builds a manager must
        # never reach for processes it did not start.
        self._sweep_done = threading.Event()
        self._swept: list = []
        if sweep_orphans:
            self._start_sweep()

    # -- report ------------------------------------------------------------

    def _say(self, event: str, **fields) -> None:
        """One line in the connection report.  Never raises, never blocks."""
        try:
            report.log(event, **fields)
        except Exception:
            pass

    def _describe(self) -> str:
        """Card, tunnel and route as they are right now, for the report."""
        parts = [report.describe_interface("pdtun0")]
        tunnel_pid = getattr(self._nic, "tunnel_pid", None)
        parts.append(report.describe_process(tunnel_pid))
        parts.append(report.describe_route())
        return "  ".join(parts)

    # -- leftover tunnels ---------------------------------------------------

    def _start_sweep(self) -> None:
        """Close tunnels an earlier run left behind, off the main thread."""
        binary = find_binary(self._asset_dirs)
        log_path = Path.home() / ".cache" / "pdanet-linux" / "tunnel.log"
        if binary is None:
            self._sweep_done.set()
            return

        def worker() -> None:
            try:
                # Tunnels this process holds are named so the sweep cannot
                # take one for a leftover.  None yet: this runs at start-up.
                self._swept = orphans.sweep(binary, log_path, live=frozenset(),
                                            log=self._log_sweep)
            except Exception:
                pass
            finally:
                self._sweep_done.set()

        threading.Thread(target=worker, name="tunnel-sweep", daemon=True).start()

    def _log_sweep(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    def wait_for_sweep(self, timeout: float = 8.0) -> None:
        """Block until the start-up sweep has finished.

        Called before a tunnel is started, so that a leftover is never still
        holding the card when the new one attaches to it.
        """
        self._sweep_done.wait(timeout)

    # -- observer pattern -------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _publish(self, **changes) -> Status:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)
            self._status.timestamp = time.time()
            status = Status(**self._status.__dict__)
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception:
                # A broken listener must not take the manager down.
                pass
        return status

    @property
    def status(self) -> Status:
        with self._lock:
            return Status(**self._status.__dict__)

    # -- readiness --------------------------------------------------------

    def check_ready(self) -> Readiness:
        """Run the activation gate, and remember the verdict."""
        readiness = self.gate.check()
        self._publish(readiness=readiness, trigger=readiness.trigger)
        return readiness

    def check_ready_async(self, done: Callable[[Readiness], None]) -> None:
        def worker() -> None:
            readiness = self.check_ready()
            try:
                done(readiness)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True, name="gate").start()

    # -- device scanning --------------------------------------------------

    def scan_devices(self) -> list[Device]:
        try:
            if not self.adb.available:
                return []
            self.adb.start_server()
            return self.adb.devices()
        except AdbError:
            return []

    def scan_devices_async(self, done: Callable[[list[Device]], None]) -> None:
        def worker() -> None:
            devices = self.scan_devices()
            # A scan is also the moment to find out whether the phone is
            # sharing, so the UI can say "Ready" or "No tethering" before the
            # user presses Connect.  Without this the badge would stay on
            # "Detected" until a connection attempt ran the gate.
            try:
                readiness = self.gate.check()
            except Exception:
                readiness = None
            if readiness is not None:
                self._publish(readiness=readiness, trigger=readiness.trigger)
            try:
                done(devices)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True, name="scan").start()

    # -- connect / disconnect ---------------------------------------------

    def connect_async(self, device: Device | None = None, *,
                      automatic: bool = False) -> None:
        if not automatic:
            # An explicit connect cancels any earlier "stay disconnected" choice.
            self._suppressed = None
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._connect_worker,
                args=(device,),
                name="connect",
                daemon=True,
            )
            self._worker.start()

    def _connect_worker(self, device: Device | None) -> None:
        try:
            # Before anything touches the card: a tunnel left by an earlier run
            # must be gone by now, and the start-up sweep runs in the
            # background.  Returns at once when there was no sweep.
            self.wait_for_sweep()
            self._publish(state=State.CHECKING, message="Checking the phone…",
                          error=None, info=None, nic=None)

            readiness = self.gate.check(device)
            self._publish(readiness=readiness, trigger=readiness.trigger)
            if not readiness.ready:
                self._publish(
                    state=State.ERROR,
                    message=readiness.reason or "Not ready",
                    error=readiness.detail or readiness.reason,
                )
                return

            try:
                version = self.adb.version()
            except AdbError as exc:
                self._publish(state=State.ERROR, error=str(exc),
                              message="adb is not available")
                return

            # Negotiate the route metric before doing any work.  It only has to
            # avoid a collision now (the /1 routes are what win, not the
            # metric), but a table that cannot be read is still worth reporting
            # before the phone link is opened.
            try:
                route_metric = choose_route_metric()
            except TunError as exc:
                self._publish(state=State.ERROR,
                              message="Cannot take over routing",
                              error=str(exc))
                return

            self._publish(adb_version=version, state=State.CONNECTING,
                          message=f"Connecting over {readiness.label}…")

            info = self.tunnel.start(device=device)

            binary = find_binary(self._asset_dirs)
            if binary is None:
                self.tunnel.stop()
                self._publish(
                    state=State.ERROR,
                    message="The tunnel component is missing",
                    error=(
                        "hev-socks5-tunnel was not found. Reinstall the package "
                        "(apt install --reinstall pdanet-linux) or re-run "
                        "install.sh if it was installed for this user only, "
                        "then try again."
                    ),
                )
                return

            log_dir = Path.home() / ".cache" / "pdanet-linux"
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                log_path = None
            else:
                log_path = str(log_dir / "tunnel.log")
            config = TunConfig(
                relay_host=info.relay_host,
                relay_port=info.relay_port,
                log_path=log_path,
                # A default route only wins if it has the lowest metric, and
                # this machine may already have a VPN or proxy at metric 1.
                # The table was read above, before any of this started.
                route_metric=route_metric,
            )
            nic = create_interface(binary, config)
            self._publish(message="Creating the network card…")
            self._say("card", step="start", relay=f"{info.relay_host}:{info.relay_port}")
            try:
                nic_info = nic.start()
            except TunError as exc:
                self._say("card", step="FAILED", error=str(exc)[:200])
                self.tunnel.stop()
                self._publish(
                    state=State.ERROR,
                    message="Could not create the network card",
                    error=str(exc),
                )
                return
            self._nic = nic
            self._say("card", step="up", state=self._describe())

            # The card exists and is inert.  Only now, with the phone link and
            # the relay already proven, does traffic start being steered into
            # it.  Order matters: a default route pointing at a TUN device that
            # nothing is reading takes the whole desktop offline.
            self._publish(message="Bringing the network card online…")
            try:
                nic.activate_routing()
            except TunError as exc:
                self._say("route", step="FAILED", error=str(exc)[:200], state=self._describe())
                self._cleanup()
                self._publish(
                    state=State.ERROR,
                    message="Could not route traffic through the card",
                    error=str(exc),
                )
                return

            # Check the routing *now* rather than leaving it to the monitor.
            # The card installs the /1 pair, which normally wins even on a
            # machine where a VPN's policy rules hide default routes.  But
            # something more specific can still claim a destination, so ask
            # before publishing: reporting plain "Connected" for the three
            # seconds the monitor needs would be the small lie this whole
            # program exists to avoid.
            self._say("route", step="applied", state=self._describe())
            conflict = nic.route_conflict()
            self._say("route", step="conflict-check", conflict=conflict)
            if conflict is not None:
                self._route_text = conflict
                self._publish(
                    state=State.CONNECTED,
                    info=info,
                    nic=nic_info,
                    device=self.adb.first_usable(),
                    message="The network card is not carrying traffic",
                    error=conflict,
                )
            else:
                self._route_text = None
                self._publish(
                    state=State.CONNECTED,
                    info=info,
                    nic=nic_info,
                    device=self.adb.first_usable(),
                    message=f"Connected to {info.device_name}",
                    error=None,
                )
            self._start_monitor()
        except (TunnelError, AdbError, TunError) as exc:
            self._say("connect", step="FAILED", kind=type(exc).__name__, error=str(exc)[:300],
                      state=self._describe())
            self._cleanup()
            self._publish(state=State.ERROR, error=str(exc), message=str(exc),
                          info=None, nic=None)
        except Exception as exc:  # defensive: never leave the UI hanging
            self._say("connect", step="FAILED", kind="unexpected",
                      error=f"{type(exc).__name__}: {exc}"[:300], state=self._describe())
            self._cleanup()
            self._publish(state=State.ERROR, error=f"Unexpected error: {exc}",
                          message="Connection failed")

    def disconnect_async(self) -> None:
        # A manual disconnect must survive the auto-connect watcher: remember
        # which trigger the user declined so it is not acted on again until
        # the phone stops and restarts sharing.
        self._suppressed = self._status.trigger
        threading.Thread(target=self._disconnect_worker, name="disconnect",
                         daemon=True).start()

    def _disconnect_worker(self) -> None:
        self._stop_monitor.set()
        self._publish(state=State.DISCONNECTING, message="Disconnecting…")
        try:
            self._cleanup()
        finally:
            self._publish(
                state=State.DISCONNECTED,
                info=None,
                nic=None,
                message="Disconnected",
                error=None,
                bytes_up=0,
                bytes_down=0,
                connections=0,
            )

    def _cleanup(self) -> None:
        """Tear everything down, newest first, never raising."""
        nic, self._nic = self._nic, None
        if nic is not None:
            try:
                nic.stop()
            except Exception:
                pass
        try:
            self.tunnel.stop()
        except Exception:
            pass

    # -- monitoring -------------------------------------------------------

    def _start_watcher(self) -> None:
        """Watch the gate while disconnected and connect automatically."""
        if self._watcher is not None and self._watcher.is_alive():
            return
        self._stop_watcher.clear()
        self._watcher = threading.Thread(
            target=self._watch_loop, name="gate-watch", daemon=True
        )
        self._watcher.start()

    def _watch_loop(self) -> None:
        while not self._stop_watcher.wait(4.0):
            if self._status.state not in (State.DISCONNECTED, State.ERROR):
                continue
            if self._worker is not None and self._worker.is_alive():
                continue

            readiness = self.gate.check()
            self._publish(readiness=readiness, trigger=readiness.trigger)
            if not readiness.ready:
                # Conditions went away; let the next appearance trigger again.
                self._suppressed = None
                continue
            if self._suppressed is readiness.trigger:
                # The user disconnected by hand.  Do not fight them: wait
                # until the trigger changes or disappears.
                continue
            self.connect_async(automatic=True)

    def set_auto_connect(self, enabled: bool) -> None:
        self._auto_connect = enabled
        if enabled:
            self._start_watcher()
        else:
            self._stop_watcher.set()

    def _start_monitor(self) -> None:
        self._stop_monitor.clear()
        if self._monitor is not None and self._monitor.is_alive():
            return
        self._monitor = threading.Thread(
            target=self._monitor_loop, name="monitor", daemon=True
        )
        self._monitor.start()

    def _monitor_loop(self) -> None:
        failures = 0
        #: Consecutive monitor passes in which the card was missing.  Separate
        #: from ``failures``: a dead tunnel process is definitive, while a
        #: missing interface can flap for a moment, so it is given the same
        #: three-strike grace as an unhealthy link.
        card_failures = 0
        passes = 0
        while not self._stop_monitor.wait(3.0):
            if self._status.state is not State.CONNECTED:
                continue
            passes += 1
            report.log("monitor", pass_no=passes, begin=True, state="CONNECTED",
                       card=report.describe_interface("pdtun0"),
                       tunnel=report.describe_process(getattr(self._nic, "tunnel_pid", None)),
                       nic_running=self._nic.is_running if self._nic is not None else None,
                       iface_exists=self._nic.interface_exists() if self._nic is not None else None)

            changes: dict = {}
            stats = self.tunnel.stats()
            if stats is not None:
                changes.update(
                    bytes_up=stats.bytes_up,
                    bytes_down=stats.bytes_down,
                    connections=stats.connections,
                )
            nic = self._nic
            card_problem: str | None = None
            if nic is not None:
                counters = nic.counters()
                if counters is not None:
                    tx, rx = counters
                    changes["bytes_up"] = tx
                    changes["bytes_down"] = rx
                if not nic.is_running:
                    # Nothing is reading the card any more, so no traffic can
                    # be carried.  Definitive, no grace period.
                    card_failures = 3
                    card_problem = (
                        "The tunnel process stopped. Connect again."
                    )
                elif nic.interface_exists():
                    card_failures = 0
                else:
                    # The card can vanish underneath us: NetworkManager can be
                    # restarted, or the connection removed by hand.  The tunnel
                    # process keeps running and the link probe still answers,
                    # so without this check the window would keep saying
                    # "Connected" over a card that does not exist.
                    card_failures += 1
                    if card_failures >= 3:
                        card_problem = (
                            "The network card disappeared. NetworkManager was "
                            "restarted or the connection was removed; connect "
                            "again."
                        )

            if card_failures >= 3:
                # The card is gone; the link probe says nothing about that.
                # ``card_problem`` alone drives the verdict below.  This used
                # to force ``failures`` to 3 as well, which cut a connection
                # whose link was still perfectly healthy the moment the card
                # flapped -- the card and the link are separate things and
                # each has its own three-strike count for that reason.
                healthy = False
            else:
                healthy = self.tunnel.health_check()
                report.log("monitor", pass_no=passes, healthy=healthy,
                           failures=failures + (0 if healthy else 1),
                           tunnel_connected=self.tunnel.is_connected,
                           link_alive=bool(self.tunnel.link is not None and self.tunnel.link.is_alive))
                if healthy:
                    failures = 0
                else:
                    failures += 1
                    changes["message"] = "Checking the connection…"

            # The phone link being healthy says nothing about whether the card
            # is the route the kernel would choose.  A VPN started after we
            # connected, or a route that never got applied, leaves a link that
            # answers probes and a desktop that loads nothing -- the exact
            # symptom this program exists to avoid.  Report it rather than
            # showing "Connected" over a card carrying no traffic.
            if healthy and nic is not None:
                conflict = nic.route_conflict()
                if conflict is None:
                    # Clear the warning only if it was ours to begin with: a
                    # failure reported by the connect path must not be wiped
                    # by a healthy monitor pass.  ``_route_text`` is the text
                    # this monitor last published, so comparing against it
                    # (and against ``None``, the state before any conflict)
                    # keeps the check honest as the text changes.
                    if self._status.error is not None and (
                        self._status.error == ROUTE_WARNING
                        or self._status.error == self._route_text
                    ):
                        changes["error"] = None
                        changes["message"] = "Connected"
                        self._route_text = None
                else:
                    changes["message"] = "The network card is not carrying traffic"
                    changes["error"] = conflict
                    self._route_text = conflict

            if changes:
                self._publish(**changes)

            if card_problem is not None:
                report.log("monitor", pass_no=passes, verdict="disconnect",
                           why=("tunnel-not-running" if nic is not None and not nic.is_running
                                else "card-missing"),
                           card_failures=card_failures, failures=failures,
                           state=self._describe())
                self._stop_monitor.set()
                self._cleanup()
                self._publish(
                    state=State.ERROR,
                    info=None,
                    nic=None,
                    message="Connection lost",
                    error=card_problem,
                )
                return

            if failures >= 3:
                report.log("monitor", pass_no=passes, verdict="disconnect",
                           why="health-failed", card_failures=card_failures,
                           failures=failures, state=self._describe())
                self._stop_monitor.set()
                self._cleanup()
                self._publish(
                    state=State.ERROR,
                    info=None,
                    nic=None,
                    message="Connection lost",
                    error=(
                        "The USB connection dropped or the phone stopped "
                        "responding. Reconnect the cable and try again."
                    ),
                )
                return

    # -- misc -------------------------------------------------------------

    def shutdown(self) -> None:
        """Clean up for application exit."""
        self._stop_watcher.set()
        self._stop_monitor.set()
        self._cleanup()
