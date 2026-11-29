#!/usr/bin/env python3
"""The health check must measure the phone link, not one address of the internet.

What happened on the user's desktop on 2026-11-28, read from their own
report: five times in one session the program cut a connection that was
working.  During each of the three failed passes before a cut, the tunnel's
own log shows new connections being opened through the phone -- 22, 42, 3,
19 and 7 of them -- while the health probe, which asks the phone to connect
to one fixed address in the internet, was refused or left unanswered.  A
carrier that filters that one address, or a slow moment on the radio, makes
exactly that.

So the probe's failure is not evidence that the link is dead.  The evidence
that it is alive is a frame from the phone: every stream the phone opens,
every byte it sends back and every stream it closes arrives as one.  When
the phone has spoken within the last few seconds, the link is alive and the
probe is not even sent.

    unshare -Urn python3 -B tools/test_health_evidence.py
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mock_phone  # noqa: E402
from pdanet_linux.core import socks as socks_module  # noqa: E402
from pdanet_linux.core.pdanet_link import PdanetLink  # noqa: E402
from pdanet_linux.core.socks import Socks5Server  # noqa: E402

MARKER = b"the internet answers\n"
FAKE_IP = "203.0.113.10"
PROBES_SENT: list[float] = []
MOCK_PORT = 18739


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the name is the HTTP method
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args) -> None:
        pass


def check(name: str, ok: bool, detail: str = "") -> int:
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if detail else ""))
    return 0 if ok else 1


def real_request(host: str, port: int) -> bool:
    client = socks_module.Socks5Client(host, port, timeout=5.0)
    sock = client.connect(FAKE_IP, 80)
    sock.sendall(b"GET / HTTP/1.0\r\nHost: test\r\n\r\n")
    received = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        received += chunk
    sock.close()
    client.close()
    return MARKER in received


def main() -> int:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    mode = sys.argv[1] if len(sys.argv) > 1 else "refused"
    probe_seen: list[int] = []

    original_open = mock_phone.Session._open

    def open_or_fail(self, conn: int, host: str, port: int) -> None:
        if host == socks_module.PROBE_HOST:
            probe_seen.append(conn)
            if mode == "refused":
                self.send(mock_phone.EV_OPEN_OK, aux=1, conn=conn)
            return                          # silent: the phone never answers it
        original_open(self, conn, host, port)

    mock_phone.Session._open = open_or_fail

    # Count the probes the program sends, without changing what they do.
    original_probe = socks_module.probe

    def counting_probe(*args, **kwargs):
        PROBES_SENT.append(time.monotonic())
        return original_probe(*args, **kwargs)

    httpd = HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    mock_phone.serve(port=18739, verbose=False,
                     routes={(FAKE_IP, 80): ("127.0.0.1", 18080)})
    time.sleep(0.3)

    link = PdanetLink("127.0.0.1", 18739)
    link.start()
    socks = Socks5Server(link)
    host, port = socks.start()

    from pdanet_linux.core import tunnel as tunnel_module
    tunnel_module.probe = counting_probe

    # A tunnel object the way the manager has one: real constructor, a live
    # link, and the state a started tunnel is in.
    from pdanet_linux.core import tunnel as tunnel_module
    from pdanet_linux.core.tunnel import TunnelInfo, TunnelState, UsbTunnel
    tunnel_module.probe = counting_probe

    class NoAdb:
        """Enough of ``Adb`` for a tunnel that is already up."""

        def start_server(self) -> None:
            pass

    tun = UsbTunnel(adb=NoAdb())
    tun.link = link
    tun.state = TunnelState.CONNECTED
    tun.info = TunnelInfo(
        serial="FAKE123", device_name="Stand-in phone", host_port=MOCK_PORT,
        relay_host=host, relay_port=port, link="usb", established_at=time.time(),
    )

    failures = 0
    print(f"[{mode}] the phone {'refuses' if mode == 'refused' else 'never answers'} the probe's address;"
          " every other destination is opened")

    # 1. The probe on its own does fail, which is what this test is about.
    started = time.monotonic()
    print(f"  the probe alone says healthy: "
          f"{socks_module.probe(host, port, timeout=2.0)}   "
          f"({time.monotonic() - started:.1f} s)")

    # 2. The link is carrying traffic right now.
    failures += check("a real request through the link answers", real_request(host, port))

    # 3. The health check, on a link the phone just spoke on.
    before = len(PROBES_SENT)
    healthy = tun.health_check()
    failures += check("health check says healthy while traffic flows", healthy)
    failures += check("it did not send a probe: the phone's own traffic is the evidence",
                      len(PROBES_SENT) == before, f"{len(PROBES_SENT) - before} sent")

    # 4. Three monitor passes in a row, the way the manager runs them, with
    #    traffic flowing each time: none may report an unhealthy link.
    unhealthy = 0
    for _ in range(3):
        real_request(host, port)
        if not tun.health_check():
            unhealthy += 1
    failures += check("three passes with traffic flowing: no unhealthy verdict", unhealthy == 0,
                      f"{unhealthy} unhealthy")

    # 5. A quiet spell: no traffic, and the phone silent.  Now, and only now,
    #    the probe is the last resort -- and the stand-in phone still refuses it.
    tun.link._last_frame = 0.0
    before = len(PROBES_SENT)
    quiet = tun.health_check()
    failures += check("with the phone silent and no traffic, the probe is sent",
                      len(PROBES_SENT) == before + 1, f"{len(PROBES_SENT) - before} sent")
    failures += check("and its verdict is reported as it was found", quiet is False)

    socks.stop()
    link.stop()
    httpd.shutdown()
    print(f"[{mode}] {'PASSED' if not failures else 'FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
