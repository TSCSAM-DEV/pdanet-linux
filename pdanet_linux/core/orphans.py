"""Find tunnels left behind by an earlier run of this program, and close them.

A tunnel is a separate process, and anything that ends the program without
letting it clean up can leave that process running: a crash, a ``kill -9``, a
power cut, a session that ends.  Such a tunnel keeps a handle on the network
card and, once the relay it was serving has gone, spins on its dead
connections -- on the desktop this was written for it held one CPU core for
seventeen minutes.  It carries no traffic, because the relay it talks to no
longer exists, but it is in the way and it is hot.

The first line of defence is that the tunnel is now started so that it dies
with the program (``tunnel_launch.py``).  This is the second: whatever is
already there when the program starts is found and closed.  It catches what
the first cannot -- a tunnel left by a version before that change, and the
``pkexec``/``sudo`` path, where the kernel clears the parent-death signal.

What counts as ours.  All four, never fewer, so that no other process on the
machine is ever matched:

* its program is this package's own ``hev-socks5-tunnel``;
* its one argument is a config file named the way this program names them;
* its standard output is this program's tunnel log;
* its parent is gone -- it has been re-parented, which on Linux means its
  parent is the init process (pid 1) or, inside a systemd user session, the
  user's systemd;
* and it is not one the caller holds.

The parent test is what keeps a sweep from cutting the connection it is meant
to protect, and it has to be the "parent is gone" form.  Measured on the
desktop this was written for: with "the parent is not this process" instead,
the finder run from any other process -- a test, a second copy -- matched the
live tunnel along with the leftover one, because from outside every tunnel's
parent is merely "some other pid".  A live tunnel has a living parent, the
program that is using it; a leftover does not.  Naming the tunnels the caller
holds is kept as well, as a second lock on the same door.
"""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

#: How the config file of one of our tunnels is named (``tun.py``).
CONFIG_PREFIX = "pdanet-hev-"
CONFIG_SUFFIX = ".yaml"


@dataclass(frozen=True)
class Orphan:
    """A tunnel process left over from an earlier run."""
    pid: int
    config: str
    exe: str


def _read_link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _argv(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read().split(b"\0")
    except OSError:
        return []


def _ppid(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return -1


def _orphaned(pid: int) -> bool:
    """Has this process been re-parented, i.e. is its original parent gone?

    A process whose parent died is adopted by pid 1, or by the ``subreaper``
    of its session, which under systemd is the user's ``systemd``.  So its
    parent is pid 1, or a process named ``systemd``.  The name is checked
    rather than a particular pid, which keeps this true after a reboot.
    """
    parent = _ppid(pid)
    if parent <= 0:
        return False
    if parent == 1:
        return True
    try:
        with open(f"/proc/{parent}/comm", encoding="utf-8") as handle:
            return handle.read().strip() == "systemd"
    except OSError:
        # The parent vanished between the two reads: orphaned by now.
        return True


def _is_ours(pid: int, binary: str, log_path: str, live: frozenset[int]) -> str | None:
    """The config file of one of our leftover tunnels, or None if this is not
    one, or is one whose parent is still alive, or is one the caller holds.

    ``binary`` is the tunnel executable this program would run, with
    ``(deleted)`` tolerated: an upgrade replaces the file while a tunnel from
    the previous version is still running from it, and such a tunnel is
    exactly what this is looking for.
    """
    exe = _read_link(f"/proc/{pid}/exe")
    if not exe:
        return None
    if exe != binary and exe != f"{binary} (deleted)":
        return None

    args = [part.decode("utf-8", "replace") for part in _argv(pid) if part]
    if len(args) != 2:
        return None
    config = args[1]
    name = os.path.basename(config)
    if not (name.startswith(CONFIG_PREFIX) and name.endswith(CONFIG_SUFFIX)):
        return None

    # Our tunnels write their log to the program's log file.
    if _read_link(f"/proc/{pid}/fd/1") != log_path:
        return None

    # A tunnel with a living parent is in use; only one that has been
    # re-parented was left behind.
    if pid in live or not _orphaned(pid):
        return None
    return config


def find(binary: Path, log_path: Path, live: frozenset[int] = frozenset()) -> list[Orphan]:
    """Every tunnel of ours left over from an earlier run.

    ``live`` holds the pids of tunnels the caller started and still holds.
    """
    found: list[Orphan] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        config = _is_ours(pid, str(binary), str(log_path), live)
        if config is not None:
            found.append(Orphan(pid=pid, config=config, exe=str(binary)))
    return found


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return False


def close(orphan: Orphan, log=print) -> bool:
    """End one leftover tunnel.  True when it is gone.

    Asked to terminate first, the way the program's own shutdown asks; ended
    by force if it has not gone after a few seconds.  A tunnel found by
    ``find`` is by definition not the live one, so nothing in use is touched.
    """
    try:
        os.kill(orphan.pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        log(f"  tunnel {orphan.pid} belongs to another user; left alone")
        return False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _alive(orphan.pid):
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(orphan.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _alive(orphan.pid):
            time.sleep(0.1)

    gone = not _alive(orphan.pid)
    # The config file went with the tunnel that owned it, or it did not;
    # either way it is this program's and holds nothing anyone needs.
    try:
        os.unlink(orphan.config)
    except OSError:
        pass
    return gone


def sweep(binary: Path, log_path: Path, live: frozenset[int] = frozenset(),
          log=print) -> list[Orphan]:
    """Find and close every leftover tunnel.  Returns the ones found.

    ``live`` holds the pids of tunnels the caller started and still holds;
    they are never touched.
    """
    orphans = find(binary, log_path, live)
    for orphan in orphans:
        if close(orphan, log):
            log(f"  closed a tunnel left over from an earlier run (pid {orphan.pid})")
        else:
            log(f"  could not close a tunnel left over from an earlier run (pid {orphan.pid})")
    return orphans
