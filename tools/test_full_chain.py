#!/usr/bin/env python3
"""Prove the whole Linux data path in one process tree.

    curl/HTTP client
        -> 203.0.113.5:80            (a fake internet address)
        -> pdtun0 (TUN created by hev-socks5-tunnel)
        -> 127.0.0.1:<socks>         (our Socks5Server)
        -> PdanetLink                (the phone's 32-byte framing)
        -> mock_phone on :18739      (stands in for the handset)
        -> a real HTTP server on 127.0.0.1:18080

If the marker text arrives, every layer agrees with every other layer.
Run under ``unshare -Urn`` so the TUN can be created without root.
"""

from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

MARKER = b"FULL-CHAIN-OK"
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")
IFACE = "pdtun0"
FAKE_IP = "203.0.113.5"
MOCK_PORT = 18739


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args):
        pass


def main() -> int:
    # A fresh network namespace starts with loopback down, and everything in
    # this test is on 127.0.0.1.
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    # The mock phone must reach the HTTP server the way a real handset would:
    # over its own link, not through the TUN this process just installed.
    mock_phone.serve(
        port=MOCK_PORT,
        verbose=False,
        routes={(FAKE_IP, 80): ("127.0.0.1", 18080)},
    )
    time.sleep(0.2)

    link = PdanetLink("127.0.0.1", MOCK_PORT)
    link.start()
    socks = Socks5Server(link)
    socks_host, socks_port = socks.start()
    print(f"socks relay on {socks_host}:{socks_port}")

    # A private directory, removed however the run ends.  It used to be a
    # fixed name under /tmp that stayed behind after every run.
    scratch = tempfile.TemporaryDirectory(prefix="pdtun-chain-")
    workdir = scratch.name
    config = f"""
tunnel:
  name: {IFACE}
  mtu: 1500
  ipv4: 192.0.2.1

socks5:
  port: {socks_port}
  address: {socks_host}
  udp: 'off'

misc:
  log-file: {workdir}/hev.log
  log-level: info
"""
    config_path = os.path.join(workdir, "hev.yaml")
    with open(config_path, "w") as handle:
        handle.write(config)

    hev = subprocess.Popen([HEV, config_path])
    try:
        for _ in range(40):
            time.sleep(0.1)
            if subprocess.run(
                ["ip", "link", "show", IFACE],
                capture_output=True,
            ).returncode == 0:
                break
        else:
            print("FAIL: hev never created the interface")
            return 1

        for args in (
            ["ip", "link", "set", IFACE, "up"],
            ["ip", "route", "add", f"{FAKE_IP}/32", "dev", IFACE],
        ):
            result = subprocess.run(args, capture_output=True, text=True)
            if result.returncode != 0:
                print(f"FAIL: {' '.join(args)}: {result.stderr.strip()}")
                return 1

        # Talk to the fake internet address.  A plain socket keeps this test
        # free of curl/proxy-environment surprises.
        sock = socket.create_connection((FAKE_IP, 80), timeout=15)
        sock.sendall(b"GET / HTTP/1.0\r\nHost: test\r\n\r\n")
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            received += chunk
        sock.close()

        print("--- response ---")
        print(received.decode("latin-1").strip())
        ok = MARKER in received
        print("--- verdict ---")
        print("FULL CHAIN:", "OK" if ok else "FAILED")
        print("link stats:", link.stats)
        return 0 if ok else 1
    finally:
        hev.terminate()
        try:
            hev.wait(timeout=3)
        except subprocess.TimeoutExpired:
            hev.kill()
        socks.stop()
        link.stop()
        httpd.shutdown()
        # hev is gone by now, so its log is closed and the directory can go.
        # Removing it here rather than when the object is collected keeps the
        # directory from living on if this test is ever called from a longer
        # running process.
        scratch.cleanup()


if __name__ == "__main__":
    sys.exit(main())
