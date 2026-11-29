"""Start the tunnel so that it dies with the program that started it.

Linux can be asked to send a process a signal when its parent exits:
``prctl(PR_SET_PDEATHSIG, ...)``.  It has to be asked for *inside* the process
that is to die, so it cannot be set from the program on a ready-made child,
and it cannot be set through ``preexec_fn`` safely: the program is threaded,
and ``preexec_fn`` runs between ``fork`` and ``exec`` where only
async-signal-safe calls are allowed.

So the tunnel is not started directly.  This file is.  It asks for the signal,
checks that the parent is still there, puts the signal dispositions back to
their defaults, and replaces itself with the real command.

The parent is a *thread*, and that is the whole difficulty.  The signal is
delivered when the thread that created the process exits -- not when the
process does.  The program used to start the tunnel from a worker thread that
ends as soon as the connection is up, so the tunnel died the moment the
connection was made.  Measured: a tunnel started from a worker thread that
ended one second later was dead at exactly one second; started from a thread
that outlived it, it lived.  On the desktop this was the whole of the 1.0.6
failure: connected, then cut three seconds later when the monitor found the
tunnel gone, five times in a row.

This file therefore cannot solve that on its own, and does not try.  The
thread that starts it has to be one that lives as long as the tunnel;
``_TunnelProcess.start()`` in ``tun.py`` starts it from such a thread.

Why it matters at all, measured in a private network namespace: a tunnel
started the old way outlived a program that was killed with SIGKILL, SIGTERM,
SIGHUP or SIGQUIT every time, and was left holding the card and a full CPU
core.  Started through this file it died in all four.

One limit of the mechanism, so nobody is surprised by it: the signal is
cleared when a setuid binary is executed, so it does nothing for the
``pkexec``/``sudo`` fallback path, where the tunnel runs as another user.  On
that path the program's own shutdown still stops the tunnel, and the sweep at
start-up catches what a crash leaves behind.

    python3 -I -B pdanet_linux/core/tunnel_launch.py SIGNAL -- COMMAND [ARGS...]
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys

PR_SET_PDEATHSIG = 1


def main(argv: list[str]) -> int:
    if len(argv) < 4 or argv[2] != "--":
        print("usage: tunnel_launch.py SIGNAL -- COMMAND [ARGS...]", file=sys.stderr)
        return 2
    try:
        signum = int(argv[1])
    except ValueError:
        print(f"tunnel_launch: not a signal number: {argv[1]!r}", file=sys.stderr)
        return 2
    command = argv[3:]

    libc = ctypes.CDLL(None, use_errno=True)
    # Ask for the signal first and check the parent afterwards.  The other
    # order loses a race: the parent can die between the check and the request,
    # and then no signal will ever arrive.
    if libc.prctl(PR_SET_PDEATHSIG, signum, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        print(f"tunnel_launch: prctl(PR_SET_PDEATHSIG) failed: {os.strerror(error)}",
              file=sys.stderr)
        return 1
    if os.getppid() == 1:
        # The parent is gone already; nothing will ever signal this process.
        print("tunnel_launch: the parent is already gone", file=sys.stderr)
        return 1

    # A signal that is ignored on exec stays ignored, and a tunnel that
    # ignored its parent's death signal would be exactly the orphan this
    # file exists to prevent.  The defaults are restored for that reason.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(number, signal.SIG_DFL)
        except (ValueError, OSError):
            pass

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (ValueError, OSError):
            pass
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        print(f"tunnel_launch: could not start {command[0]}: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
