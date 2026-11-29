#!/usr/bin/env python3
"""Hold the tunnel's lifetime to what was asked for: one tunnel, and none left
behind.

Three things guard that, and each is checked here:

1. The tunnel dies with the program.  It is started through
   ``tunnel_launch.py``, which asks the kernel to signal it when the program
   that started it exits.  Checked by killing the program every way there is,
   and once the old way for contrast.
2. On every start the program sweeps for tunnels an earlier run left behind
   and closes them.  Checked by leaving one on purpose and sweeping.
3. The sweep never touches a live tunnel.  A leftover is a tunnel whose
   parent is gone; one whose parent is alive is in use, whoever looks for it.
4. The tunnel outlives the *thread* that started it.  The program starts it
   from a worker thread that ends as soon as the connection is up; the
   parent-death signal is delivered when the creating thread exits, so a
   tunnel created on that thread died the moment the connection was made.
   That was the whole of the 1.0.6 failure, and no test saw it because every
   test started the tunnel from a thread that lived on.  [5] starts it through
   the program's own class from a thread that ends at once.

Everything runs in a private network namespace with the real tunnel binary
and the real launcher, so neither the host's networking nor a running copy of
the program is ever touched.  The tunnels here are given a config that points
at no relay, so they carry nothing.

The test has a home directory of its own, and that is load-bearing.  The guard
recognises one of the program's tunnels partly by the log it writes to, and
that log lives under the home directory -- which a network namespace does
*not* change.  Pointed at the real home, a sweep would read the user's real
log and be one rule away from the user's real tunnels.  So HOME is redirected
before any of the program's modules is imported, and the sweep is handed the
log path that follows from it.

    unshare -Urn python3 -I tools/test_tunnel_lifetime.py
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = tempfile.TemporaryDirectory(prefix="pdanet-home-")
os.environ["HOME"] = _HOME.name
(Path(_HOME.name) / ".cache" / "pdanet-linux").mkdir(parents=True, exist_ok=True)
_TMP = tempfile.TemporaryDirectory(prefix="pdanet-tmp-")
os.environ["TMPDIR"] = _TMP.name        # children inherit it, stand-ins included

from pdanet_linux.core import orphans  # noqa: E402
from pdanet_linux.core import tun  # noqa: E402

#: The log the program's tunnels write to, under this test's own home.
LOG_PATH = tun.LOG_PATH

HEV = ROOT / "data" / "bin" / "hev-socks5-tunnel"
LAUNCHER = ROOT / "pdanet_linux" / "core" / "tunnel_launch.py"
IFACE = "pdprobe0"

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def sh(*args: str) -> None:
    subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def wait_gone(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


def write_config(folder: str) -> str:
    path = os.path.join(folder, orphans.CONFIG_PREFIX + "life" + orphans.CONFIG_SUFFIX)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            f"tunnel:\n  name: {IFACE}\n  mtu: 1500\n  ipv4: 192.0.2.1\n"
            "socks5:\n  port: 9\n  address: 127.0.0.1\n  udp: 'off'\n"
            "misc:\n  log-level: warn\n"
        )
    return path


#: A stand-in for the program.  It makes the card the way the program does,
#: starts one tunnel from a worker thread that then ends -- which is what the
#: program does -- prints the tunnel's pid, and stays alive until killed.
#: argv: LAUNCHER(0|1) HEV CONFIG LOG
PROGRAM = r'''
import fcntl, os, struct, subprocess, sys, threading, time
launcher, hev, cfg, log = sys.argv[1] == "1", sys.argv[2], sys.argv[3], sys.argv[4]
os.system("ip link set lo up 2>/dev/null")
os.system("ip tuntap add mode tun dev pdprobe0 2>/dev/null")
os.system("ip link set pdprobe0 up 2>/dev/null")
fd = os.open("/dev/net/tun", os.O_RDWR)
fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH", b"pdprobe0", 0x0001))
out = open(log, "ab", buffering=0)
def work():
    cmd = [hev, cfg]
    if launcher:
        cmd = [sys.executable, "-I", "-B", %r, "9", "--"] + cmd
    p = subprocess.Popen(cmd, env=dict(os.environ, HEV_TUN_FD=str(fd)), pass_fds=(fd,),
                         stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    print(p.pid, flush=True)
t = threading.Thread(target=work); t.start(); t.join()
time.sleep(60)
''' % str(LAUNCHER)


#: The stand-in that matters: it starts the tunnel through the program's own
#: ``_TunnelProcess.start()``, from a worker thread that ends at once, and
#: prints the tunnel's pid.  Then it stays alive until killed.
#: argv: ROOT HEV LOG WORKER-LIFETIME
#: How long the stand-in's worker thread lives before it ends.  The real one
#: lives for at least 8 s (the tunnel's start-up wait).  Measured on the 1.0.6
#: code: a worker that ended at once left the tunnel alive, because the
#: parent-death signal was not armed yet; one that ended after 1 s killed the
#: tunnel at 1.1 s, and one that ended after 2.5 s killed it at 2.6 s.
WORKER_LIFE = 1.0

REAL_PROGRAM = r'''
import fcntl, os, struct, sys, threading, time
root, hev, log, life = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
sys.path.insert(0, root)
os.system("ip link set lo up 2>/dev/null")
os.system("ip tuntap add mode tun dev pdprobe0 2>/dev/null")
os.system("ip link set pdprobe0 up 2>/dev/null")
fd = os.open("/dev/net/tun", os.O_RDWR)
fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH", b"pdprobe0", 0x0001))
from pathlib import Path
from pdanet_linux.core.tun import TunConfig, _TunnelProcess
cfg = TunConfig(interface="pdprobe0", address="192.0.2.1", netmask="255.255.255.0", mtu=1500,
                relay_host="127.0.0.1", relay_port=9, log_path=log)
proc = _TunnelProcess(hev, cfg)
proc.take_fd(fd)
def work():
    proc.start()                       # the program's real start path
    print(proc.process.pid, flush=True)
    # The real connect worker stays for the tunnel's 8 s start-up wait and
    # the work that follows; it ends only once the connection is up.
    time.sleep(life)
t = threading.Thread(target=work); t.start()   # the worker ends `life` seconds later
t.join()
print("worker-ended", flush=True)              # the program itself lives on
time.sleep(60)
'''


def start_real_program(folder: str) -> tuple[subprocess.Popen, int]:
    """The real start path, from a worker thread that has ended."""
    log = str(LOG_PATH)
    program = subprocess.Popen(
        [sys.executable, "-I", "-c", REAL_PROGRAM, str(ROOT), str(HEV), log, repr(WORKER_LIFE)],
        stdout=subprocess.PIPE, text=True,
    )
    hev_pid = int(program.stdout.readline().strip())
    # The stand-in says when its worker has ended; do not look before that.
    program.stdout.readline()
    return program, hev_pid, time.monotonic()


def start_tunnel_here(config: str, log: str) -> subprocess.Popen:
    """A tunnel started by THIS process, on a card THIS process makes."""
    import fcntl
    import struct

    sh("ip", "tuntap", "add", "mode", "tun", "dev", IFACE)
    sh("ip", "link", "set", IFACE, "up")
    fd = os.open("/dev/net/tun", os.O_RDWR)
    fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH", IFACE.encode(), 0x0001))
    out = open(str(LOG_PATH), "ab", buffering=0)
    return subprocess.Popen(
        [str(HEV), config], env=dict(os.environ, HEV_TUN_FD=str(fd)),
        pass_fds=(fd,), stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
    )


# ------------------------------------------------------------------ tests


def test_dies_with_program(folder: str) -> None:
    print("[1] the tunnel dies with its program, however the program ends]")
    log = str(LOG_PATH)
    ways = (("SIGKILL", signal.SIGKILL), ("SIGTERM", signal.SIGTERM),
            ("SIGHUP", signal.SIGHUP), ("SIGQUIT", signal.SIGQUIT))
    for launcher, label in ((True, ways), (False, ways[:1])):
        for name, signum in label:
            sh("ip", "link", "del", IFACE)
            cfg = write_config(folder)
            program = subprocess.Popen(
                [sys.executable, "-I", "-c", PROGRAM, "1" if launcher else "0",
                 str(HEV), cfg, log],
                stdout=subprocess.PIPE, text=True)
            try:
                hev_pid = int(program.stdout.readline().strip())
                time.sleep(1.0)
                up = alive(hev_pid)
                os.kill(program.pid, signum)
                program.wait(timeout=10)
                gone = wait_gone(hev_pid, 3.0)
                how = "through the launcher" if launcher else "directly (the old way)"
                check(f"{name}, started {how}: up while the program lived", up)
                if launcher:
                    check(f"{name}, started through the launcher: gone with the program", gone)
                else:
                    check(f"{name}, started directly: SURVIVES the program (the bug)", not gone)
            finally:
                if program.poll() is None:
                    program.kill()
                if alive(hev_pid):
                    os.kill(hev_pid, signal.SIGKILL)


def test_sweep(folder: str) -> None:
    print("\n[2] a tunnel whose parent is alive is not a leftover, whoever asks]")
    log = str(LOG_PATH)
    cfg = write_config(folder)
    live = start_tunnel_here(cfg, log)
    time.sleep(1.0)
    try:
        check("the tunnel is running", alive(live.pid))
        # Asked from the process that holds it...
        found = orphans.find(HEV, LOG_PATH)
        check("its own process does not match it", all(o.pid != live.pid for o in found),
              str([o.pid for o in found]))
        # ...and from a completely different process, which is the case that
        # once matched a live tunnel: from outside its parent is just a pid.
        code = (
            "import os, sys; sys.path.insert(0, %r); os.environ['HOME'] = %r; "
            "from pathlib import Path; from pdanet_linux.core import orphans; "
            "print([o.pid for o in orphans.find(Path(%r), Path(%r))])"
        ) % (str(ROOT), _HOME.name, str(HEV), str(LOG_PATH))
        answer = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                                text=True, timeout=30).stdout.strip()
        check("another process does not match it either", str(live.pid) not in answer, answer)
        orphans.sweep(HEV, LOG_PATH, live=frozenset({live.pid}), log=lambda _m: None)
        check("a sweep leaves it running", alive(live.pid))
    finally:
        if alive(live.pid):
            live.kill()
    sh("ip", "link", "del", IFACE)


def test_sweep_closes_a_real_leftover(folder: str) -> None:
    print("\n[2b] a tunnel whose program is gone is closed by the sweep]")
    log = str(LOG_PATH)
    sh("ip", "link", "del", IFACE)
    cfg = write_config(folder)
    # A short-lived program starts the tunnel directly (the old way, so it
    # survives) and exits, leaving it behind.
    leaver = r'''
import fcntl, os, struct, subprocess, sys
hev, cfg, log = sys.argv[1], sys.argv[2], sys.argv[3]
os.system("ip tuntap add mode tun dev pdprobe0 2>/dev/null"); os.system("ip link set pdprobe0 up 2>/dev/null")
fd = os.open("/dev/net/tun", os.O_RDWR)
fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH", b"pdprobe0", 0x0001))
out = open(log, "ab", buffering=0)
p = subprocess.Popen([hev, cfg], env=dict(os.environ, HEV_TUN_FD=str(fd)),
                     pass_fds=(fd,), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
print(p.pid, flush=True)
'''
    program = subprocess.Popen([sys.executable, "-I", "-c", leaver, str(HEV), cfg, log],
                               stdout=subprocess.PIPE, text=True)
    hev_pid = int(program.stdout.readline().strip())
    program.wait(timeout=10)
    time.sleep(1.0)
    try:
        check("the tunnel is still there after its program exited", alive(hev_pid))
        found = orphans.find(HEV, LOG_PATH)
        check("the finder sees it, and only it", [o.pid for o in found] == [hev_pid],
              str([o.pid for o in found]))
        orphans.sweep(HEV, LOG_PATH, log=lambda _m: None)
        check("the sweep closed it", not alive(hev_pid))
        check("its config file went with it", not os.path.exists(cfg))
    finally:
        if alive(hev_pid):
            os.kill(hev_pid, signal.SIGKILL)
    sh("ip", "link", "del", IFACE)


def test_live_is_kept(folder: str) -> None:
    print("\n[3] a live tunnel is never touched by a sweep]")
    log = str(LOG_PATH)
    cfg = write_config(folder)
    live = start_tunnel_here(cfg, log)
    time.sleep(1.0)
    try:
        check("the live tunnel is running", alive(live.pid))
        found = orphans.find(HEV, LOG_PATH)
        check("not matched, even when not named (it is this process's child)",
              all(o.pid != live.pid for o in found), str([o.pid for o in found]))
        found = orphans.find(HEV, LOG_PATH, live=frozenset({live.pid}))
        check("not matched when named", all(o.pid != live.pid for o in found))
        orphans.sweep(HEV, LOG_PATH, live=frozenset({live.pid}), log=lambda _m: None)
        check("a sweep leaves it running", alive(live.pid))
    finally:
        if alive(live.pid):
            live.kill()
    sh("ip", "link", "del", IFACE)


def test_not_ours(folder: str) -> None:
    print("\n[4] processes that are not our tunnels are never matched]")
    log = str(LOG_PATH)
    cfg = write_config(folder)
    out = open(str(LOG_PATH), "ab", buffering=0)
    # The same argument and the same log, but another program.
    other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)", cfg],
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        time.sleep(0.3)
        found = orphans.find(HEV, LOG_PATH)
        check("a process with our argument and log but another program is not matched",
              all(o.pid != other.pid for o in found))
    finally:
        other.kill()
        out.close()
    # And ours with another log: not matched either.
    sh("ip", "tuntap", "add", "mode", "tun", "dev", IFACE)
    sh("ip", "link", "set", IFACE, "up")
    import fcntl
    import struct

    fd = os.open("/dev/net/tun", os.O_RDWR)
    fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH", IFACE.encode(), 0x0001))
    elsewhere = os.path.join(folder, "elsewhere.log")
    out2 = open(elsewhere, "ab", buffering=0)
    tunnel = subprocess.Popen([str(HEV), cfg], env=dict(os.environ, HEV_TUN_FD=str(fd)),
                               pass_fds=(fd,), stdout=out2, stderr=subprocess.STDOUT,
                               start_new_session=True)
    try:
        time.sleep(0.5)
        found = orphans.find(HEV, LOG_PATH)
        check("our tunnel writing to another log is not matched",
              all(o.pid != tunnel.pid for o in found))
    finally:
        tunnel.kill()
        out2.close()
        os.close(fd)
    sh("ip", "link", "del", IFACE)


def test_outlives_its_thread(folder: str) -> None:
    print("\n[5] the tunnel outlives the thread that started it (the 1.0.6 bug)")
    sh("ip", "link", "del", IFACE)
    program, hev_pid, _ = start_real_program(folder)
    try:
        # The worker has ended by now; the tunnel must not have gone with it.
        time.sleep(1.5)
        check("the tunnel outlives the worker thread that started it",
              alive(hev_pid),
              f"tunnel {hev_pid} is {open(f'/proc/{hev_pid}/stat').read().rsplit(')', 1)[1].split()[0] if os.path.exists(f'/proc/{hev_pid}') else 'gone'}")
        time.sleep(3.0)
        check("... and the tunnel is still alive when the monitor's first pass would look",
              alive(hev_pid))
        # And it still dies with the program.
        os.kill(program.pid, signal.SIGKILL)
        program.wait(timeout=10)
        check("... and dies with the program", wait_gone(hev_pid, 5.0))
    finally:
        if program.poll() is None:
            program.kill()
        if alive(hev_pid):
            os.kill(hev_pid, signal.SIGKILL)


def main() -> int:
    sh("ip", "link", "set", "lo", "up")
    check("the tunnel binary is available",
          HEV.is_file() and os.access(str(HEV), os.X_OK), str(HEV))
    check("the launcher is there", LAUNCHER.is_file(), str(LAUNCHER))
    with tempfile.TemporaryDirectory(prefix="pdanet-life-") as folder:
        test_dies_with_program(folder)
        test_sweep(folder)
        test_sweep_closes_a_real_leftover(folder)
        test_live_is_kept(folder)
        test_not_ours(folder)
        test_outlives_its_thread(folder)
    print(f"\nTUNNEL LIFETIME: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
