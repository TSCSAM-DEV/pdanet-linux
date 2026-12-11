"""A report file for the connection path, so a failure on a user's desktop can
be read afterwards.

The program writes the tunnel's log, but that only says what the tunnel saw.
When the connection is cut, nothing records *who cut it and why*: three
different conditions in the monitor all end in the same "Connection lost",
and a tunnel that never received a packet writes nothing at all.  On a
desktop where 1.0.6 connected and was cut three seconds later, five times,
the tunnel log held one line per attempt and nothing else.

So every decision on the path writes one line here: when it was taken, which
branch, and the values the branch was computed from.

    2026-11-28 07:00:40.541  monitor  pass=1  card: tunnel-not-running  poll=None
    2026-11-28 07:00:40.544  monitor  verdict  disconnect  failures=3  card_failures=3

Three rules, because this code runs on the path it describes:

* It never raises.  A diagnostic that can break the thing it diagnoses is
  worse than no diagnostic.
* It never blocks for long.  The file is opened once and kept; a write that
  fails is dropped, not retried.
* It is small.  One line per event, human-readable, no structure to parse.

The file is ``~/.cache/pdanet-linux/connect.log``.  It is truncated at the
start of every run, so what it holds is one run's story.

It is off unless it is asked for, with ``PDANET_REPORT=1`` in the
environment.  Writing a file on every pass of the monitor is not something a
program should do unasked, and the report is only ever wanted when something
has gone wrong that could not be seen any other way:

    PDANET_REPORT=1 pdanet

That is how the 1.0.6 failure was found: the tunnel was dying the moment the
thread that started it ended, three seconds after the connection was made,
and nothing else recorded it.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()
_HANDLE = None

#: The name of the environment variable that turns the report on.
SWITCH = "PDANET_REPORT"


def enabled() -> bool:
    """Is the report asked for?  Read from the environment each time, so a
    test can turn it on for one run without touching the program."""
    return os.environ.get(SWITCH, "") not in ("", "0", "no", "false")


def path() -> Path:
    return Path.home() / ".cache" / "pdanet-linux" / "connect.log"


def start(run_label: str = "") -> None:
    """Open the report for this run, replacing the previous run's.

    Does nothing, and creates nothing, when the report is not asked for: a
    file that appears in the user's home because a program merely started is
    the kind of surprise this module exists to avoid.
    """
    global _HANDLE
    if not enabled():
        return
    with _LOCK:
        try:
            path().parent.mkdir(parents=True, exist_ok=True)
            _HANDLE = open(path(), "w", encoding="utf-8", buffering=1)
            _HANDLE.write(
                f"# PdaNet connection report\n"
                f"# started {time.strftime('%Y-%m-%d %H:%M:%S')}"
                f"{('  ' + run_label) if run_label else ''}\n"
            )
        except OSError:
            _HANDLE = None


def log(event: str, **fields) -> None:
    """Write one line: time, event, and its values.

    Values are rendered with ``repr`` so that ``None``, ``True`` and the
    empty string cannot be confused.
    """
    if not enabled():
        return
    with _LOCK:
        handle = _HANDLE
        if handle is None:
            return
        parts = "  ".join(f"{key}={value!r}" for key, value in fields.items())
        # ``time.time()`` is a float and multiplying it loses precision at
        # exactly the moment the line is written; ``time_ns`` is an integer
        # count and cannot drift across a second boundary.
        millis = (time.time_ns() // 1_000_000) % 1000
        line = f"{time.strftime('%H:%M:%S')}.{millis:03d}  {event:<12}"
        if parts:
            line += f"  {parts}"
        try:
            handle.write(line + "\n")
        except (OSError, ValueError):
            pass


def stop() -> None:
    global _HANDLE
    with _LOCK:
        if _HANDLE is not None:
            try:
                _HANDLE.write(f"# ended {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                _HANDLE.close()
            except (OSError, ValueError):
                pass
        _HANDLE = None


def describe_process(pid: int | None) -> str:
    """What ``/proc`` says about a process, for the report."""
    if pid is None:
        return "pid=None"
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        name = Path(f"/proc/{pid}/comm").read_text().strip()
        ppid = Path(f"/proc/{pid}/status").read_text().split("PPid:")[1].split()[0]
    except (OSError, IndexError):
        return f"pid={pid} gone"
    return f"pid={pid} state={state} comm={name} ppid={ppid}"


def describe_interface(name: str) -> str:
    """Whether a card exists and is up, from ``/sys``, without running a tool."""
    try:
        flags = Path(f"/sys/class/net/{name}/flags").read_text().strip()
        operstate = Path(f"/sys/class/net/{name}/operstate").read_text().strip()
    except OSError:
        return f"{name}: missing"
    up = "up" if int(flags, 16) & 1 else "DOWN"
    return f"{name}: {up} operstate={operstate}"


def describe_route(destination: str = "1.1.1.1") -> str:
    """Which interface the kernel would send to.

    The kernel is asked directly, with ``ip route get``, under a short
    timeout.  Reading ``/proc/net/route`` instead was tried and is a trap:
    that file stores each address with its bytes reversed, so a route table
    read as plain integers matches the wrong routes -- measured, a /2 route
    appeared to cover an address the kernel routes through a /24.

    A tool that could hang has no place on the connect path, so the call is
    bounded: if ``ip`` does not answer in time the report says so and the
    program goes on.
    """
    import subprocess

    try:
        done = subprocess.run(
            ["ip", "route", "get", destination],
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return f"route to {destination}: not read"
    first = (done.stdout or done.stderr).strip().splitlines()
    return f"route to {destination}: {first[0]}" if first else f"route to {destination}: no answer"
