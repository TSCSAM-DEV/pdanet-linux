#!/usr/bin/env python3
"""Does the card carry the fake answers ``mapdns`` hands out, or does it leak?

The subtle failure this reproduces:

``mapdns`` allocates answers out of a /16, but the card only owns a /24.  Every
answer with a host octet above 255 therefore has **no route into the card** and
follows the default route instead.  When something else owns a better-metric
default route -- a VPN, a proxy, ``xray_tun`` at metric 1, which is what the
reporting machine had -- those answers leave the wrong way and the connection
dies.  The first 256 names appear to work, which reads as "it just about
pings".

This harness installs exactly that situation and measures how many of 300
resolved names can actually be dialled:

  competitor default route, metric 1  (a TUN nobody reads, like xray_tun)
  card default route,      metric 5

  A) card 198.18.0.1/24, mapdns 198.18.0.0/16, no route for the /16
     -> only the answers inside 198.18.0.0/24 reach the card
  B) card 192.0.2.1/24,  mapdns 198.18.0.0/16, /16 routed into the card
     -> every answer reaches the card

Run isolated, without root, touching nothing::

    unshare -Urn python3 -I tools/exp_mapdns_route.py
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

MARKER = b"CARRIED-OK"
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")
IFACE = "pdroute0"
LOSER = "pdnowhere0"   # the stand-in for a VPN's better-metric default
NAMES = 300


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


def ask_resolver(port_sock: socket.socket, name: str) -> str | None:
    port_sock.sendto(dns_query(name), ("1.1.1.1", 53))
    try:
        reply, _ = port_sock.recvfrom(2048)
    except socket.timeout:
        return None
    return parse_first_answer(reply)


def try_dial(address: str) -> bool:
    try:
        sock = socket.create_connection((address, 80), timeout=6)
    except OSError:
        return False
    try:
        sock.sendall(b"GET / HTTP/1.0\r\nHost: n\r\n\r\n")
        got = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            got += chunk
    except OSError:
        return False
    finally:
        sock.close()
    return MARKER in got


def run_case(label: str, card: str, route_mapped: bool) -> None:
    print(f"\n=== {label} ===")
    print(f"    card {card}/24   mapdns {tun.MAPDNS_NETWORK}/{tun.MAPDNS_NETMASK}"
          f"   route the whole mapped /16: {route_mapped}")

    # A TUN with nobody reading it: packets sent here vanish, which is what a
    # competing default route does to traffic that does not reach the card.
    sh("tuntap", "add", "dev", LOSER, "mode", "tun")
    sh("link", "set", LOSER, "up")
    sh("route", "replace", "default", "dev", LOSER, "metric", "1")
    sh("addr", "replace", "10.99.0.1/24", "dev", LOSER)

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    # Any name the phone is asked for resolves to the local HTTP server.
    port = 18780 if label == "A" else 18781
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
        interface=IFACE, address=card,
        relay_host=socks_host, relay_port=socks_port,
        log_path=f"/tmp/exp-route-{label}.log", map_dns=True,
    )
    os.makedirs("/tmp/pdtun-exp", exist_ok=True)
    path = f"/tmp/pdtun-exp/route-{label}.yaml"
    with open(path, "w") as handle:
        if label == "A":
            # Reproduce the shipped pairing exactly.  The guard in render()
            # refuses it -- that is what the guard is for -- so the control
            # case has to bypass it to be observed at all.
            saved = config._check_ranges
            config._check_ranges = lambda: None  # type: ignore[assignment]
            try:
                handle.write(config.render())
            finally:
                config._check_ranges = saved  # type: ignore[assignment]
        else:
            handle.write(config.render())

    hev = subprocess.Popen([HEV, path], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            if sh("link", "show", IFACE):
                break
            time.sleep(0.1)
        else:
            print("    hev never created the interface")
            return

        sh("link", "set", IFACE, "up")
        sh("addr", "replace", f"{card}/24", "dev", IFACE)
        sh("route", "replace", "default", "dev", IFACE, "metric", "5")
        sh("route", "replace", "1.1.1.1/32", "dev", IFACE)
        if route_mapped:
            sh("route", "replace", f"{tun.MAPDNS_NETWORK}/16", "dev", IFACE)

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(3)
        answers = [ask_resolver(probe, f"n{i}.test") for i in range(NAMES)]
        probe.close()

        seen = [a for a in answers if a]
        print(f"    mapdns answered {len(seen)}/{NAMES} names")
        if not seen:
            print("    RESULT: mapdns said nothing")
            return
        inside = sum(1 for a in seen if a.startswith(card.rsplit(".", 1)[0] + "."))
        print(f"    answers inside the card's own /24: {inside}")
        print(f"    first {seen[0]}   last {seen[-1]}")

        carried = sum(1 for a in seen if try_dial(a))
        pct = 100 * carried / len(seen)
        print(f"    RESULT: {carried}/{len(seen)} answers were carried "
              f"({pct:.0f}%)")
    finally:
        hev.terminate()
        try:
            hev.wait(timeout=3)
        except subprocess.TimeoutExpired:
            hev.kill()
        sh("route", "del", "default", "dev", IFACE)
        sh("route", "del", "default", "dev", LOSER)
        sh("link", "del", LOSER)
        socks.stop()
        link.stop()
        httpd.shutdown()
        time.sleep(0.3)


def main() -> int:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    run_case("A", "198.18.0.1", route_mapped=False)   # what shipped
    run_case("B", "192.0.2.1", route_mapped=True)     # what ships now
    print("\nDone. Everything ran inside this namespace.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
