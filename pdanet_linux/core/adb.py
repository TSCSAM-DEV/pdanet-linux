"""adb binary management and device discovery.

PdaNet+ on Windows does not shell out to ``adb.exe``; it speaks the adb host
protocol directly (the format string ``%04xhost-serial:%s:forward:tcp:%d;
localabstract:pdanet`` is present in PdaNetPC.exe).  Driving the ``adb``
command line achieves the same forwarding with far less code, so this module
wraps the official platform-tools binary.

The phone side listens on the local abstract socket named ``pdanet``.  A
forward therefore looks like::

    adb -s <serial> forward tcp:4711 localabstract:pdanet

After that, a plain TCP connection to 127.0.0.1:4711 is carried over USB to
the phone's PdaNet service, which speaks the custom 32-byte-framed protocol
implemented in :mod:`pdanet_linux.core.pdanet_proto` -- *not* SOCKS5.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

# The local abstract socket name exposed by the PdaNet+ Android app.
PHONE_SOCKET = "localabstract:pdanet"

PLATFORM_TOOLS_URL = (
    "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"
)

# How long a single adb invocation may take before we give up on it.
ADB_TIMEOUT = 25


class AdbError(RuntimeError):
    """Raised when an adb command fails or adb itself is unusable."""


@dataclass
class Device:
    """An Android device as reported by ``adb devices -l``."""

    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport_id: str = ""

    @property
    def is_usable(self) -> bool:
        return self.state == "device"

    @property
    def is_unauthorized(self) -> bool:
        return self.state == "unauthorized"

    @property
    def display_name(self) -> str:
        if self.model:
            # adb reports underscores in place of spaces.
            return self.model.replace("_", " ")
        return self.serial

    def __str__(self) -> str:
        return f"{self.display_name} ({self.serial})"


def _parse_device_line(line: str) -> Device | None:
    """Parse one non-header line of ``adb devices -l``."""
    parts = line.split()
    if len(parts) < 2:
        return None
    serial, state = parts[0], parts[1]
    extras: dict[str, str] = {}
    for token in parts[2:]:
        if ":" in token:
            key, _, value = token.partition(":")
            extras[key] = value
    return Device(
        serial=serial,
        state=state,
        model=extras.get("model", ""),
        product=extras.get("product", ""),
        device=extras.get("device", ""),
        transport_id=extras.get("transport_id", ""),
    )


class Adb:
    """A thin, thread-safe wrapper around the adb command line tool."""

    def __init__(self, binary: str | os.PathLike[str] | None = None) -> None:
        self._binary = Path(binary) if binary else None
        self._lock = threading.Lock()
        self._forwarded: dict[str, int] = {}

    # -- binary discovery -------------------------------------------------

    @property
    def binary(self) -> Path:
        if self._binary and self._binary.exists():
            return self._binary
        found = self._locate()
        if found is None:
            # No adb anywhere -- neither the system's nor a bundled one.
            # Fetch the platform-tools rather than leave the user stuck; the
            # download is the same one the installer performs.
            try:
                return self.download_platform_tools()
            except AdbError:
                raise
            except Exception as exc:  # network down, no space, no permission
                raise AdbError(
                    "could not download the adb platform-tools: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
        self._binary = found
        return found

    @property
    def available(self) -> bool:
        try:
            return self.binary.exists()
        except AdbError:
            return False

    @staticmethod
    def candidate_paths() -> Iterable[Path]:
        """Where an adb binary is looked for, in order.

        The system's adb comes first on purpose, and 1.0.9's decision to drop
        it was reversed for a measured reason: USB device discovery is
        **exclusive**.  The adb server that comes up first takes the phone's
        USB interface, and a second server on a different port -- the
        dedicated-port design of 1.0.9 -- sees *no devices at all*; tried
        twice on the desktop while a real phone was attached, 2026-11-30:

            server on 5038:  List of devices attached   (empty)
            server on 5037:  4e52aeaf   device

        So the program must use the server that already owns the phone.  But
        adb clients kill a server of a different version, which is what made
        two adb versions on port 5037 fight and abort (the crash dialog of
        2026-11-29 23:37, bundled 37.0.3 against Debian's 34.0.4).  The
        resolution of the two together: use the *shared* server, and prefer
        the *system's* adb binary for it -- the same binary every other tool
        on the machine runs, so nobody's client finds a version mismatch and
        kills anybody's server.  The bundled copy is the fallback for
        machines with no adb at all.
        """
        env = os.environ.get("PDANET_ADB")
        if env:
            yield Path(env)
        which = shutil.which("adb")
        if which:
            yield Path(which)
        for prefix in ("/usr/lib/android-sdk/platform-tools",
                       "/opt/android-sdk/platform-tools",
                       "/usr/local/platform-tools"):
            yield Path(prefix) / "adb"
        # The bundled copy: the installer's, the package's, and a copy
        # unpacked next to the app during development.
        here = Path(__file__).resolve().parent.parent.parent
        yield here / "tools" / "platform-tools" / "adb"
        yield Path.home() / ".local" / "share" / "pdanet-linux" / "platform-tools" / "adb"
        yield Path.home() / "pdanet-tools" / "platform-tools" / "adb"

    def _locate(self) -> Path | None:
        for path in self.candidate_paths():
            if path.exists() and os.access(path, os.X_OK):
                return path
        return None

    # -- running commands -------------------------------------------------

    def _run(
        self,
        args: list[str],
        *,
        timeout: int = ADB_TIMEOUT,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        # No dedicated port: USB discovery is exclusive, so the server that
        # already owns the phone is the one on adb's standard port, and this
        # program must be a client of it (see candidate_paths for the full
        # measurement and the reasoning).
        cmd = [str(self.binary), *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                # adb writes its daemon startup chatter to stderr; keep it out
                # of the caller's way but preserve it on failure.
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb {' '.join(args)} timed out after {timeout}s") from exc
        except FileNotFoundError as exc:
            raise AdbError(f"adb binary not executable: {cmd[0]}") from exc

        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise AdbError(f"adb {' '.join(args)} failed: {detail}")
        return proc

    # -- device discovery -------------------------------------------------

    def start_server(self) -> None:
        """Make sure the adb server is running."""
        self._run(["start-server"], timeout=30)

    def kill_server(self) -> None:
        self._run(["kill-server"], check=False)

    def version(self) -> str:
        out = self._run(["version"]).stdout
        for line in out.splitlines():
            if line.startswith("Android Debug Bridge version"):
                return line.split()[-1]
        return out.strip().splitlines()[0] if out.strip() else "unknown"

    def devices(self) -> list[Device]:
        """Return every device adb currently knows about."""
        with self._lock:
            proc = self._run(["devices", "-l"])
        result: list[Device] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parsed = _parse_device_line(line)
            if parsed is not None:
                result.append(parsed)
        return result

    def first_usable(self) -> Device | None:
        for device in self.devices():
            if device.is_usable:
                return device
        return None

    def wait_for_device(self, serial: str, timeout: int = 20) -> bool:
        try:
            self._run(["-s", serial, "wait-for-device"], timeout=timeout)
            return True
        except AdbError:
            return False

    # -- shell ------------------------------------------------------------

    def shell(self, serial: str, command: str, timeout: int = ADB_TIMEOUT) -> str:
        return self._run(["-s", serial, "shell", command], timeout=timeout).stdout

    def getprop(self, serial: str, prop: str) -> str:
        try:
            return self.shell(serial, f"getprop {prop}", timeout=10).strip()
        except AdbError:
            return ""

    def is_pdanet_installed(self, serial: str) -> bool:
        """Check for the PdaNet+ package on the phone."""
        try:
            out = self.shell(serial, "pm list packages com.pdanet", timeout=15)
        except AdbError:
            return False
        return "package:com.pdanet" in out

    def is_abstract_socket_present(self, serial: str) -> bool:
        """Best-effort check that the phone's PdaNet service is listening.

        The abstract socket only exists while the app's service is running, so
        this is a useful readiness probe before opening a forward.
        """
        try:
            out = self.shell(serial, "cat /proc/net/unix", timeout=10)
        except AdbError:
            return False
        return "@pdanet" in out or "pdanet" in out

    def start_pdanet_app(self, serial: str) -> bool:
        """Bring the PdaNet+ activity to the foreground so its service runs."""
        try:
            self.shell(
                serial,
                "am start -n com.foxfi.HotspotSettings/.HotspotSettings",
                timeout=15,
            )
            return True
        except AdbError:
            pass
        try:
            self.shell(
                serial,
                "monkey -p com.pdanet -c android.intent.category.LAUNCHER 1",
                timeout=15,
            )
            return True
        except AdbError:
            return False

    # -- port forwarding --------------------------------------------------

    def forward(self, serial: str, host_port: int, remote: str = PHONE_SOCKET) -> None:
        """Forward a local TCP port to a socket on the phone."""
        self._run(
            ["-s", serial, "forward", f"tcp:{host_port}", remote],
            timeout=15,
        )
        self._forwarded[serial] = host_port

    def forward_list(self, serial: str) -> list[str]:
        try:
            out = self._run(["-s", serial, "forward", "--list"], timeout=10).stdout
        except AdbError:
            return []
        return [line.strip() for line in out.splitlines() if line.strip()]

    def remove_forward(self, serial: str, host_port: int) -> None:
        try:
            self._run(
                ["-s", serial, "forward", "--remove", f"tcp:{host_port}"],
                timeout=10,
                check=False,
            )
        finally:
            if self._forwarded.get(serial) == host_port:
                del self._forwarded[serial]

    def remove_all_forwards(self, serial: str) -> None:
        for line in self.forward_list(serial):
            # lines look like "tcp:4711 localabstract:pdanet"
            match = re.search(r"tcp:(\d+)", line)
            if match:
                self.remove_forward(serial, int(match.group(1)))

    # -- app installation -------------------------------------------------

    def install(self, serial: str, apk_path: str | os.PathLike[str]) -> bool:
        """Install (or reinstall) an APK on the phone."""
        apk = Path(apk_path)
        if not apk.exists():
            raise AdbError(f"APK not found: {apk}")
        proc = self._run(
            ["-s", serial, "install", "-r", "-g", str(apk)],
            timeout=180,
            check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return "Success" in out

    # -- platform-tools bootstrap ----------------------------------------

    def download_platform_tools(
        self,
        *,
        progress: "callable | None" = None,
        destination: Path | None = None,
    ) -> Path:
        """Fetch the official platform-tools archive and unpack ``adb``.

        Used when no adb is present on the system.  The archive is verified to
        be a valid zip before anything is extracted from it, and only the
        platform-tools subtree is unpacked.
        """
        target_root = destination or (
            Path.home() / ".local" / "share" / "pdanet-linux"
        )
        target_root.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="pdanet-adb-") as tmpdir:
            archive = Path(tmpdir) / "platform-tools.zip"
            if progress:
                progress("Downloading platform-tools…")
            with urllib.request.urlopen(PLATFORM_TOOLS_URL, timeout=120) as response:
                data = response.read()
            archive.write_bytes(data)

            if progress:
                progress("Verifying archive…")
            if not zipfile.is_zipfile(archive):
                raise AdbError("Downloaded platform-tools archive is not a valid zip")

            if progress:
                progress("Extracting…")
            with zipfile.ZipFile(archive) as zf:
                # Refuse absolute paths or traversal outside the target.
                for member in zf.namelist():
                    resolved = (target_root / member).resolve()
                    if not str(resolved).startswith(str(target_root.resolve())):
                        raise AdbError(f"unsafe path in archive: {member}")
                zf.extractall(target_root)

        adb_path = target_root / "platform-tools" / "adb"
        if not adb_path.exists():
            raise AdbError("platform-tools archive did not contain adb")
        adb_path.chmod(0o755)
        self._binary = adb_path
        return adb_path


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
