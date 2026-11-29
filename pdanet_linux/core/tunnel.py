"""The tunnel: adb forward + the phone link + a local SOCKS5 relay.

The data path, end to end::

    applications
        -> pdtun0                (TUN device, created by hev-socks5-tunnel)
        -> 127.0.0.1:<relay>     (Socks5Server, this module)
        -> PdanetLink            (the phone's 32-byte framing)
        -> adb forward tcp:<n>   (USB or the WiFi hotspot)
        -> phone: CMD_OPEN       (the phone opens a real socket)
        -> internet

Unlike the Windows build there is no virtual Ethernet adapter and no DHCP or
ARP: the phone terminates TCP itself, so all this side has to do is multiplex
connections onto one link.  ``pneteth.sys`` is replaced by a TUN device, and
the userspace IP stack inside ``PdaNetPC.exe`` is replaced by
``hev-socks5-tunnel`` plus :class:`PdanetLink`.
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from enum import Enum

from .adb import Adb, AdbError, Device
from .pdanet_link import LinkError, PdanetLink
from .socks import Socks5Server, probe

#: Ports the phone's service listens on.  8739 is USB, 8740 is the WiFi
#: hotspot (``com.pdanet.g.run()``).
PORT_USB = 8739
PORT_WIFI = 8740

#: The abstract socket, used instead when the phone's ``useUnixSocket``
#: preference is on.  It has no port, so it is forwarded to ``localabstract``.
ABSTRACT_SOCKET = "localabstract:pdanet"


class TunnelState(Enum):
    IDLE = "idle"
    STARTING = "starting"
    CONNECTED = "connected"
    STOPPING = "stopping"
    ERROR = "error"


class TunnelError(RuntimeError):
    """Raised when the tunnel cannot be established."""


@dataclass
class TunnelInfo:
    serial: str
    device_name: str
    host_port: int          # local port adb forwards to the phone
    relay_host: str         # where our SOCKS5 relay listens
    relay_port: int
    link: str               # "usb", "wifi" or "socket"
    established_at: float


class UsbTunnel:
    """Owns the adb forward, the phone link, and the local SOCKS relay."""

    def __init__(self, adb: Adb | None = None) -> None:
        self.adb = adb or Adb()
        self.state = TunnelState.IDLE
        self.info: TunnelInfo | None = None
        self.link: PdanetLink | None = None
        self._server: Socks5Server | None = None
        self._host_port: int | None = None
        self._serial: str | None = None
        self._lock = threading.RLock()

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _ensure_device(self) -> Device:
        device = self.adb.first_usable()
        if device is None:
            devices = self.adb.devices()
            if any(d.is_unauthorized for d in devices):
                raise TunnelError(
                    "Phone is connected but not authorised. Unlock the phone and "
                    "accept the USB debugging prompt."
                )
            raise TunnelError(
                "No Android device found. Connect the phone by USB and enable USB "
                "debugging, or join the PdaNet hotspot over WiFi."
            )
        return device

    # -- lifecycle --------------------------------------------------------

    def start(self, *, device: Device | None = None,
              auto_launch_app: bool = True) -> TunnelInfo:
        with self._lock:
            if self.state is TunnelState.CONNECTED and self.info is not None:
                return self.info
            self.state = TunnelState.STARTING
            try:
                return self._start_locked(device, auto_launch_app)
            except Exception:
                self.state = TunnelState.ERROR
                self._teardown_locked()
                raise

    def _start_locked(self, device: Device | None,
                      auto_launch_app: bool) -> TunnelInfo:
        self.adb.start_server()
        target = device or self._ensure_device()

        if not self.adb.is_pdanet_installed(target.serial):
            raise TunnelError(
                "The PdaNet+ app is not installed on the phone. Install PdaNet.apk "
                "first, or use the 'Install app' button."
            )

        if auto_launch_app and not self.adb.is_abstract_socket_present(target.serial):
            self.adb.start_pdanet_app(target.serial)
            for _ in range(10):
                time.sleep(0.4)
                if self.adb.is_abstract_socket_present(target.serial):
                    break

        # Try the abstract socket first (what PdaNetPC.exe uses), then the USB
        # port, then the WiFi port.  Each attempt gets its own forward.
        attempts: list[tuple[str, str]] = [
            ("socket", ABSTRACT_SOCKET),
            ("usb", f"tcp:{PORT_USB}"),
            ("wifi", f"tcp:{PORT_WIFI}"),
        ]
        failures: list[str] = []
        for link_name, remote in attempts:
            host_port = self._free_port()
            try:
                self.adb.forward(target.serial, host_port, remote)
            except AdbError as exc:
                failures.append(f"{link_name}: {exc}")
                continue

            try:
                self._host_port = host_port
                self._serial = target.serial
                link = PdanetLink("127.0.0.1", host_port)
                link.start()
                if not link.handshake():
                    link.stop()
                    raise LinkError("the phone did not answer the handshake")
                self.link = link
            except (LinkError, OSError) as exc:
                failures.append(f"{link_name}: {exc}")
                self._release_forward()
                continue

            server = Socks5Server(link)
            relay_host, relay_port = server.start()
            self._server = server

            info = TunnelInfo(
                serial=target.serial,
                device_name=target.display_name,
                host_port=host_port,
                relay_host=relay_host,
                relay_port=relay_port,
                link=link_name,
                established_at=time.time(),
            )
            self.info = info
            self.state = TunnelState.CONNECTED
            return info

        raise TunnelError(
            "The phone did not accept a PdaNet connection. Open the PdaNet+ app "
            "on the phone, turn on USB tethering (or join its hotspot), and make "
            "sure no other PdaNet client is connected.\n"
            + "\n".join(failures)
        )

    def _release_forward(self) -> None:
        if self._serial is not None and self._host_port is not None:
            try:
                self.adb.remove_forward(self._serial, self._host_port)
            except AdbError:
                pass
        self._host_port = None

    def stop(self) -> None:
        with self._lock:
            self.state = TunnelState.STOPPING
            self._teardown_locked()
            self.state = TunnelState.IDLE

    def _teardown_locked(self) -> None:
        if self._server is not None:
            try:
                self._server.stop()
            finally:
                self._server = None
        if self.link is not None:
            try:
                self.link.stop()
            finally:
                self.link = None
        self._release_forward()
        self._serial = None
        self.info = None

    # -- introspection ----------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self.state is TunnelState.CONNECTED and self.info is not None

    def stats(self):
        """Counters for the UI.

        The link owns the real byte counts; the relay only knows about its own
        side, so prefer the link when it is up.
        """
        if self.link is not None:
            return self.link.stats
        if self._server is not None:
            return self._server.stats
        return None

    #: How recent a frame from the phone must be to count as proof of life.
    #: The monitor runs every three seconds, so two of its passes fit inside
    #: this window: a link that carried traffic one moment ago is not probed
    #: again the next.
    FRAME_EVIDENCE_SECONDS = 8.0

    def health_check(self) -> bool:
        """Tell whether the phone is still answering on this link.

        The link itself comes first: if its socket is gone, nothing else
        matters.  Then the phone's own recent traffic.  Every stream it
        opens, every byte it sends back and every stream it closes arrives as
        a frame, so a frame in the last few seconds *is* the phone answering.

        Only when the phone has been silent is a probe sent, and the probe
        asks the phone to connect to one fixed address in the internet.  That
        makes it a test of the carrier as much as of the phone: on
        2026-11-28 the user's own report shows five disconnects in one
        session where the tunnel opened 3 to 42 new connections during the
        three failed probes before each cut.  The link was alive; one
        address behind it was not.  So a probe is the last resort, never a
        reason by itself to doubt a link that is carrying traffic.
        """
        if not self.is_connected or self.info is None:
            return False
        if self.link is None or not self.link.is_alive:
            return False
        if self.link.seconds_since_frame < self.FRAME_EVIDENCE_SECONDS:
            return True
        return probe(self.info.relay_host, self.info.relay_port, timeout=5.0)
