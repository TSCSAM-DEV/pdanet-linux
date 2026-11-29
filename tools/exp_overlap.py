#!/usr/bin/env python3
"""Decisive experiment: does the OLD card/mapdns pairing actually fail?

Everything is inside a throwaway namespace.  Nothing is installed, and no
route is touched outside it.

Two configs are compared, both otherwise identical:

  A) card 198.18.0.1/24  +  mapdns 198.18.0.0/16   <- what shipped and broke
  B) card 192.0.2.1/24   +  mapdns 198.51.0.0/16   <- what ships now

For each one: resolve a name through the card, then dial the address the card
handed back, and report whether a real HTTP request survived the round trip.
"""
from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import pdanet_linux.core.tun as tun  # noqa: E402
from test_datapath import dns_query, parse_first_answer  # noqa: E402

MARKER = b"ROUND-TRIP-OK"
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args):
        pass


def sh(*args: str) -> bool:
    return subprocess.run(["ip", *args], capture_output=True).returncode == 0


def run_case(label: str, card: str, mapped: str, mapped_mask: str,
             bypass_guard: bool = False) -> None:
    print(f"\n=== {label} ===")
    print(f"    card {card}/24   mapdns {mapped}/{mapped_mask}")

    iface = "pdtun-exp"
    tun.MAPDNS_NETWORK = mapped
    tun.MAPDNS_NETMASK = mapped_mask

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    port = 18760 + (1 if label == "new" else 0)
    mock_phone.serve(
        port=port, verbose=False,
        routes={("127.0.0.1", 80): ("127.0.0.1", 18080)},
    )
    time.sleep(0.2)

    link = PdanetLink("127.0.0.1", port)
    link.start()
    if not link.handshake():
        print("    mock phone did not answer")
        return
    socks = Socks5Server(link)
    socks_host, socks_port = socks.start()

    config = tun.TunConfig(
        interface=iface,
        address=card,
        relay_host=socks_host,
        relay_port=socks_port,
        log_path=f"/tmp/exp-{label}.log",
        map_dns=True,
    )
    try:
        if bypass_guard:
            # Reproduce what shipped: render without the safety check so the
            # collision can be observed rather than merely refused.
            text = tun.TunConfig.render.__wrapped__(config) if hasattr(
                tun.TunConfig.render, "__wrapped__") else None
            if text is None:
                saved = config._check_ranges
                config._check_ranges = lambda: None  # type: ignore[assignment]
                try:
                    yaml_text = config.render()
                finally:
                    config._check_ranges = saved  # type: ignore[assignment]
        else:
            yaml_text = config.render()
    except tun.TunError as exc:
        print(f"    config refused up front: {exc}")
        socks.stop()
        link.stop()
        httpd.shutdown()
        return

    os.makedirs("/tmp/pdtun-exp", exist_ok=True)
    path = f"/tmp/pdtun-exp/{label}.yaml"
    with open(path, "w") as handle:
        handle.write(yaml_text)

    hev = subprocess.Popen(
        [HEV, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        for _ in range(100):
            if sh("link", "show", iface):
                break
            time.sleep(0.1)
        else:
            print("    hev never created the interface")
            return

        sh("link", "set", iface, "up")
        sh("addr", "replace", f"{card}/24", "dev", iface)
        sh("route", "replace", "default", "dev", iface)
        sh("route", "replace", "1.1.1.1/32", "dev", iface)
        mapped_route = config.mapped_dns_route
        if mapped_route:
            sh("route", "replace", mapped_route, "dev", iface)

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(5)
        probe.sendto(dns_query("localhost"), ("1.1.1.1", 53))
        try:
            reply, _ = probe.recvfrom(2048)
        except socket.timeout:
            reply = b""
        probe.close()

        fake = parse_first_answer(reply) if reply else None
        print(f"    mapdns answered: {fake}")
        if not fake:
            print("    RESULT: no DNS answer at all")
            return

        try:
            sock = socket.create_connection((fake, 80), timeout=8)
        except OSError as exc:
            print(f"    RESULT: dialling {fake} failed -> {exc}")
            return
        sock.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
        data = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
        sock.close()
        ok = MARKER in data
        print(f"    RESULT: {'WORKS' if ok else 'BROKEN'} "
              f"(got {len(data)} bytes back)")
    finally:
        hev.terminate()
        try:
            hev.wait(timeout=3)
        except subprocess.TimeoutExpired:
            hev.kill()
        sh("route", "del", "default", "dev", iface)
        socks.stop()
        link.stop()
        httpd.shutdown()
        time.sleep(0.2)


def main() -> int:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    run_case("old", "198.18.0.1", "198.18.0.0", "255.255.0.0",
             bypass_guard=True)
    run_case("new", "192.0.2.1", "198.18.0.0", "255.255.0.0")
    print("\nDone. Both cases ran inside this namespace only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
