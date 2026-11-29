"""Decide whether the app is allowed to activate.

The requirement is narrow on purpose: the tunnel may only come up when the
computer is genuinely attached to the phone, either

* **USB tethering** -- the cable is connected, USB debugging works, and the
  phone reports that tethering is on, or
* **the PdaNet hotspot** -- the desktop has joined the WiFi network the phone
  publishes.

Anything else must refuse to start.  In particular, a phone that is merely
plugged in for charging must not be treated as usable, and a random WiFi
network must not be mistaken for the phone's own.

The phone's tethering state is read with read-only ``adb`` commands.  The
screen is never touched: an earlier version tapped the USB tether checkbox
and turned the user's own setting off.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from enum import Enum

from .adb import Adb, AdbError


class Trigger(Enum):
    """Why activation is allowed (or not)."""

    NONE = "none"
    USB_TETHER = "usb"
    HOTSPOT = "hotspot"


@dataclass
class Readiness:
    """The verdict, with enough detail for the UI to explain itself."""

    trigger: Trigger = Trigger.NONE
    ready: bool = False
    reason: str = ""
    detail: str = ""
    serial: str = ""

    @property
    def label(self) -> str:
        return {
            Trigger.USB_TETHER: "USB tethering",
            Trigger.HOTSPOT: "PdaNet hotspot",
            Trigger.NONE: "Not connected",
        }[self.trigger]


#: Names the phone uses for the hotspot.  PdaNet's default SSID is the phone's
#: model, but users rename it, so this is a hint rather than a rule.
_HOTSPOT_HINTS = ("pdanet", "foxfi")

#: Interface names that appear on the desktop when it joins a hotspot.
_WIFI_PREFIXES = ("wl", "wlan", "wlp", "wlo", "wifi")


def _nmcli_active_ssid() -> str | None:
    """SSID the desktop is currently associated with, if any."""
    try:
        proc = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        active, _, ssid = line.partition(":")
        if active.strip().lower() == "yes" and ssid.strip():
            return ssid.strip()
    return None


def _iwgetid() -> str | None:
    """Fallback for systems without NetworkManager."""
    try:
        proc = subprocess.run(
            ["iwgetid", "-r"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    ssid = proc.stdout.strip()
    return ssid or None


def current_ssid() -> str | None:
    return _nmcli_active_ssid() or _iwgetid()


def _local_addresses() -> set[str]:
    """IPv4 addresses this machine holds, without shelling out to ``ip``."""
    addresses: set[str] = set()
    try:
        import socket as _socket

        for info in _socket.getaddrinfo(
            _socket.gethostname(), None, _socket.AF_INET
        ):
            addresses.add(info[4][0])
    except OSError:
        pass
    return addresses


def _is_private(address: str) -> bool:
    parts = address.split(".")
    if len(parts) != 4:
        return False
    try:
        first, second = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
    )


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


class ActivationGate:
    """Answers 'may the tunnel start right now?'."""

    def __init__(self, adb: Adb | None = None) -> None:
        self.adb = adb or Adb()

    # -- USB --------------------------------------------------------------

    @staticmethod
    def _listening_ports(shell_output: str) -> set[int]:
        """Ports in LISTEN state, parsed from ``/proc/net/tcp{,6}``.

        The phone-side port number is the hex field after the last colon of
        the local address, e.g. ``...:2223`` is port 8739.
        """
        ports: set[int] = set()
        for line in shell_output.splitlines():
            fields = line.split()
            # sl local_address rem_address st ...
            if len(fields) < 4 or fields[3] != "0A":  # 0A == TCP_LISTEN
                continue
            local = fields[1]
            if ":" not in local:
                continue
            try:
                ports.add(int(local.rsplit(":", 1)[1], 16))
            except ValueError:
                continue
        return ports

    def pdanet_server_listening(self, serial: str) -> tuple[bool, str]:
        """Is the PdaNet app itself accepting connections on the phone?

        This is the one signal that is both direct and portable.  The app
        opens its server socket *only* after its USB (or hotspot) mode has
        been activated, so a listening port proves the user turned tethering
        on -- no matter what the ROM reports in ``sys.usb.config``.

        It matters because several ROMs (Xiaomi/MIUI among them) keep
        ``sys.usb.config`` at ``none``, do not publish ``TETHERING_USB`` in
        ``dumpsys connectivity`` and never create an ``rndis0`` interface, so
        all of the other probes come back empty on a perfectly working phone.
        """
        try:
            dump = self.adb.shell(serial, "cat /proc/net/tcp /proc/net/tcp6", timeout=15)
        except AdbError as exc:
            return False, f"could not read the phone's sockets: {exc}"

        ports = self._listening_ports(dump)
        # 8739 is the USB server; 8740 is the WiFi-hotspot variant.  Either
        # means the app is in an active sharing mode.
        for port, label in ((8739, "USB"), (8740, "hotspot")):
            if port in ports:
                return True, f"PdaNet {label} server is listening on {port}"
        return False, "the PdaNet server is not listening"

    def usb_tethering_active(self, serial: str) -> tuple[bool, str]:
        """Read the phone's tethering state over adb, without touching the UI.

        Signals, in order of reliability:

        the PdaNet server socket
            Port 8739/8740 listening means the app itself has been switched
            into a sharing mode.  This is the only probe that works on ROMs
            that hide the tethering state, so it is tried first.
        ``sys.usb.config``
            ``rndis``/``ncm`` means the kernel is in USB-tethering mode.
        ``dumpsys connectivity``
            The ``TETHERING_USB`` state, which is what the Settings toggle sets.
        the phone's own addresses
            A ``rndis0``/``usb0`` interface with an address is proof tethering
            is actually carrying traffic.
        """
        listening, listen_detail = self.pdanet_server_listening(serial)
        if listening:
            return True, listen_detail

        try:
            config = self.adb.getprop(serial, "sys.usb.config")
        except AdbError:
            config = ""

        lowered = config.lower()
        if "rndis" in lowered or "ncm" in lowered or "tether" in lowered:
            return True, f"sys.usb.config={config}"

        try:
            dump = self.adb.shell(serial, "dumpsys connectivity", timeout=20)
        except AdbError:
            dump = ""
        if re.search(r"TETHERING_USB[^\n]*\bstate[^\n]*\bCONNECTED", dump):
            return True, "dumpsys: TETHERING_USB CONNECTED"

        try:
            addresses = self.adb.shell(serial, "ip -4 addr show", timeout=15)
        except AdbError:
            addresses = ""
        for match in re.finditer(
            r"\d+:\s+(rndis0|usb0|ncm0):.*?inet\s+(\d+\.\d+\.\d+\.\d+)",
            addresses,
            re.DOTALL,
        ):
            if _is_private(match.group(2)):
                return True, f"{match.group(1)} has {match.group(2)}"

        if not config:
            return False, listen_detail
        return False, f"{listen_detail}; sys.usb.config={config}"

    # -- hotspot ----------------------------------------------------------

    def hotspot_joined(self, serial: str | None = None) -> tuple[bool, str]:
        """Is the desktop on the phone's hotspot?"""
        ssid = current_ssid()
        if ssid is None:
            return False, "not associated with any WiFi network"
        lowered = ssid.lower()
        if any(hint in lowered for hint in _HOTSPOT_HINTS):
            return True, f"joined the hotspot {ssid!r}"
        # A user-renamed hotspot will not contain the hint.  Fall back to the
        # phone's own idea of its hotspot name when we can read it.
        if serial:
            try:
                name = self.adb.getprop(serial, "persist.sys.wifi.hotspot.ssid")
            except AdbError:
                name = ""
            if name and name.strip().lower() == lowered:
                return True, f"joined the hotspot {ssid!r}"
        return False, f"joined {ssid!r}, which is not the phone's hotspot"

    # -- verdict ----------------------------------------------------------

    def check(self, device=None) -> Readiness:
        """Decide whether activation is permitted, and say why."""
        if not self.adb.available:
            return Readiness(
                reason="adb is not installed",
                detail="Install adb so the phone can be inspected.",
            )
        try:
            self.adb.start_server()
            devices = self.adb.devices()
        except AdbError as exc:
            return Readiness(reason="adb could not list devices", detail=str(exc))

        usable = [d for d in devices if d.is_usable]
        unauthorised = [d for d in devices if d.is_unauthorized]

        if not usable:
            if unauthorised:
                return Readiness(
                    reason="the phone is not authorised",
                    detail="Unlock the phone and accept the USB debugging prompt.",
                )
            # No USB device at all: the hotspot is the only way in.
            ok, detail = self.hotspot_joined()
            if ok:
                return Readiness(
                    trigger=Trigger.HOTSPOT,
                    ready=True,
                    reason="connected to the PdaNet hotspot",
                    detail=detail,
                )
            return Readiness(
                reason="no phone attached",
                detail=(
                    "Connect the phone by USB with USB tethering on, or join the "
                    f"PdaNet hotspot. ({detail})"
                ),
            )

        device = usable[0]
        usb_ok, usb_detail = self.usb_tethering_active(device.serial)
        if usb_ok:
            return Readiness(
                trigger=Trigger.USB_TETHER,
                ready=True,
                reason="USB tethering is active",
                detail=usb_detail,
                serial=device.serial,
            )

        hotspot_ok, hotspot_detail = self.hotspot_joined(device.serial)
        if hotspot_ok:
            return Readiness(
                trigger=Trigger.HOTSPOT,
                ready=True,
                reason="connected to the PdaNet hotspot",
                detail=hotspot_detail,
                serial=device.serial,
            )

        return Readiness(
            reason="the phone is connected but not tethering",
            detail=(
                "Turn on USB tethering in the PdaNet+ app, or join its hotspot. "
                f"({usb_detail})"
            ),
            serial=device.serial,
        )
