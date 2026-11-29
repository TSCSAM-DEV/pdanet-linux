#!/usr/bin/env python3
"""End-to-end test of UsbTunnel with a fake adb and a fake phone.

The fake adb is a script that answers the subcommands the tunnel uses and
opens a relay from the forwarded port to the mock phone, which speaks the
real PdaNet framing (see ``mock_phone.py``).  That means this test exercises
the same code the real device would, without needing one attached:

    Socks5Client -> Socks5Server -> PdanetLink -> fake adb relay
                -> mock phone -> a real HTTP server

Run: python3 -I tools/test_e2e.py
"""

from __future__ import annotations

import http.server
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from pdanet_linux.core.adb import Adb  # noqa: E402
from pdanet_linux.core import socks  # noqa: E402
from pdanet_linux.core.socks import Socks5Client  # noqa: E402
from pdanet_linux.core.tunnel import TunnelError, TunnelState, UsbTunnel  # noqa: E402

import mock_phone  # noqa: E402

FAKE_ADB = """#!/usr/bin/env python3
import sys, os, subprocess, time

PHONE_PORT = os.environ.get("FAKE_PHONE_PORT", "0")
STATE_FILE = os.environ.get("FAKE_ADB_STATE", "/tmp/fake-adb-forwards.txt")
args = sys.argv[1:]

# The program aims every command at its own server with a leading transport
# flag (adb -L tcp:<port> ...).  A real adb accepts that before the command;
# this stand-in must do the same, or every command arrives mis-parsed.
FLAGS = ("-L", "-P")
while args and args[0] in FLAGS:
    args = args[2:]

def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()

if not args:
    sys.exit(0)

if args[0] == "version":
    out("Android Debug Bridge version 1.0.41\\nVersion 99.0.0-fake\\n")
    sys.exit(0)

if args[0] in ("start-server", "kill-server"):
    sys.exit(0)

if args[0] == "devices":
    out("List of devices attached\\n")
    out("FAKE123456\\tdevice product:test model:Fake_Phone device:test transport_id:1\\n")
    sys.exit(0)

rest = args[2:] if args[0] == "-s" else args
if not rest:
    sys.exit(0)

cmd = rest[0]

if cmd == "wait-for-device":
    sys.exit(0)

if cmd == "shell":
    shell_cmd = " ".join(rest[1:])
    if "pm list packages" in shell_cmd:
        out("package:com.pdanet\\n")
    elif "cat /proc/net/unix" in shell_cmd:
        out("... @pdanet ...\\n")
    elif "getprop sys.usb.config" in shell_cmd:
        out("rndis,adb\\n")
    elif "ip -4 addr" in shell_cmd:
        out("3: rndis0: <UP> mtu 1500\\n    inet 192.168.42.129/24 brd 192.168.42.255\\n")
    elif "dumpsys connectivity" in shell_cmd:
        out("TETHERING_USB state CONNECTED\\n")
    elif "getprop" in shell_cmd:
        out("fake\\n")
    sys.exit(0)

if cmd == "forward":
    if "--list" in rest:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as fh:
                out(fh.read())
        sys.exit(0)
    if "--remove" in rest:
        idx = rest.index("--remove")
        target = rest[idx + 1]
        if os.path.exists(STATE_FILE):
            lines = [l for l in open(STATE_FILE).read().splitlines() if target not in l]
            open(STATE_FILE, "w").write("\\n".join(lines) + ("\\n" if lines else ""))
        sys.exit(0)
    spec = rest[1]
    host_port = int(spec.split(":")[1])
    with open(STATE_FILE, "a") as fh:
        fh.write("tcp:%d %s\\n" % (host_port, rest[2]))
    code = (
        "import socket,threading,os\\n"
        f"LP={host_port}\\nPP={PHONE_PORT}\\n"
        # The real adb dies with its server; this stand-in must die with the
        # test that started it.  Without this watch a relay from an earlier
        # run survives, holds the same local port with SO_REUSEADDR, and the
        # next run's connections are delivered to a mock phone that is long
        # gone -- the test then fails for a reason unrelated to the code.
        # The pid comes from the environment because this script's own parent
        # is the fake adb, which exits as soon as the relay is spawned.
        "WATCH=int(os.environ.get('FAKE_ADB_PARENT') or 0)\\n"
        "def _watch():\\n"
        "    while True:\\n"
        "        try:\\n"
        "            os.kill(WATCH, 0)\\n"
        "        except OSError:\\n"
        "            os._exit(0)\\n"
        "        threading.Event().wait(0.5)\\n"
        "if WATCH:\\n"
        "    threading.Thread(target=_watch,daemon=True).start()\\n"
        "s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\\n"
        "s.bind(('127.0.0.1',LP));s.listen(32)\\n"
        "def pump(a,b):\\n"
        "    try:\\n"
        "        while True:\\n"
        "            d=a.recv(65536)\\n"
        "            if not d: break\\n"
        "            b.sendall(d)\\n"
        "    except OSError: pass\\n"
        "    finally:\\n"
        "        for x in (a,b):\\n"
        "            try: x.close()\\n"
        "            except OSError: pass\\n"
        "while True:\\n"
        "    c,_=s.accept()\\n"
        "    try: u=socket.create_connection(('127.0.0.1',PP),timeout=5)\\n"
        "    except OSError:\\n"
        "        c.close(); continue\\n"
        "    threading.Thread(target=pump,args=(c,u),daemon=True).start()\\n"
        "    threading.Thread(target=pump,args=(u,c),daemon=True).start()\\n"
    )
    subprocess.Popen([sys.executable, "-c", code],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    time.sleep(0.4)
    sys.exit(0)

sys.exit(0)
"""

MARKER = b"E2E-PAYLOAD"
PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args):
        pass


class ThreadingHTTPServer(http.server.ThreadingHTTPServer):
    """A server that can hold the probe's idle connection and still answer.

    The health probe opens a connection and closes it without sending a
    request, which keeps a single-threaded server busy until its socket times
    out; the payload connection would then queue behind it for the whole test.
    The real internet does not behave that way, so neither should the mock.
    """

    daemon_threads = True


def main() -> int:
    # A private directory, removed however the run ends.  It used to be a
    # fixed name under /tmp that stayed behind after every run and that any
    # other process could have created first.
    with tempfile.TemporaryDirectory(prefix="pdanet-e2e-") as scratch:
        return run(Path(scratch))


def run(tmp: Path) -> int:
    fake_adb = tmp / "adb"
    fake_adb.write_text(FAKE_ADB)
    fake_adb.chmod(0o755)
    state = tmp / "forwards.txt"
    if state.exists():
        state.unlink()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    phone_port = 18741
    mock_phone.serve(
        port=phone_port,
        verbose=False,
        # The mock phone shares this process, so point the destination at the
        # HTTP server directly; a real handset would use its own link.  The
        # second entry is the health probe's literal address: without it the
        # probe would try to reach the real 1.1.1.1 from the test machine and
        # fail whenever the sandbox has no route -- which says nothing about
        # the tunnel.
        routes={
            ("93.184.216.34", 80): ("127.0.0.1", http_port),
            (socks.PROBE_HOST, socks.PROBE_PORT): ("127.0.0.1", http_port),
        },
    )
    time.sleep(0.2)

    os.environ["FAKE_PHONE_PORT"] = str(phone_port)
    os.environ["FAKE_ADB_STATE"] = str(state)
    # The relay the fake adb spawns watches this pid and exits with it, so a
    # crashed or interrupted run cannot leave a listener behind.
    os.environ["FAKE_ADB_PARENT"] = str(os.getpid())

    adb = Adb(fake_adb)
    print(f"fake adb at {adb.binary}")
    check("adb version", adb.version().startswith("1.0.41"), adb.version())

    devices = adb.devices()
    check("one device", len(devices) == 1, str(devices))
    check("device usable", bool(devices) and devices[0].is_usable)
    check("device name", devices[0].display_name == "Fake Phone",
          devices[0].display_name)
    check("pdanet installed", adb.is_pdanet_installed("FAKE123456"))
    check("abstract socket", adb.is_abstract_socket_present("FAKE123456"))

    # --- the tunnel -------------------------------------------------------
    tunnel = UsbTunnel(adb)
    try:
        info = tunnel.start(auto_launch_app=False)
    except TunnelError as exc:
        check("tunnel starts", False, str(exc))
        httpd.shutdown()
        return 1

    print(f"tunnel up: host_port={info.host_port} "
          f"relay={info.relay_host}:{info.relay_port} link={info.link}")
    check("state is CONNECTED", tunnel.state is TunnelState.CONNECTED,
          str(tunnel.state))
    check("health check", tunnel.health_check())

    client = Socks5Client(info.relay_host, info.relay_port, timeout=10)
    sock = client.connect("93.184.216.34", 80)
    sock.sendall(b"GET / HTTP/1.0\r\nHost: example.com\r\n\r\n")
    received = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        received += chunk
    sock.close()
    client.close()
    print(f"payload through tunnel: {received[-60:]!r}")
    check("payload came back", MARKER in received, received[:80].decode("latin-1"))

    stats = tunnel.stats()
    print(f"stats: conns={stats.connections} up={stats.bytes_up} "
          f"down={stats.bytes_down}")
    check("stats counted", stats.bytes_up > 0 and stats.bytes_down > 0, str(stats))

    tunnel.stop()
    check("state is IDLE", tunnel.state is TunnelState.IDLE, str(tunnel.state))
    remaining = adb.forward_list("FAKE123456")
    print(f"remaining forwards: {remaining}")

    # --- failure path -----------------------------------------------------
    os.environ["FAKE_PHONE_PORT"] = "1"  # nothing listens there
    tunnel2 = UsbTunnel(adb)
    failed = False
    try:
        tunnel2.start(auto_launch_app=False)
    except TunnelError as exc:
        failed = True
        print(f"expected failure: {str(exc).splitlines()[0]}")
    finally:
        tunnel2.stop()
    check("dead phone is reported", failed)

    httpd.shutdown()
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
