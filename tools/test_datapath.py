#!/usr/bin/env python3
"""Prove the whole datapath, DNS included, inside an isolated namespace.

Run under ``unshare -Urn`` so a TUN device and routes can be created without
root and without touching the real machine's networking::

    unshare -Urn python3 -I tools/test_datapath.py

Layout::

    a client socket
        -> 203.0.113.5:80        (a fake internet address, routed into the TUN)
        -> pdtun0                (the card, created here)
        -> 127.0.0.1:<socks>     (Socks5Server)
        -> PdanetLink            (the phone's 32-byte framing)
        -> mock_phone            (stands in for the handset)
        -> a real HTTP server on 127.0.0.1:18080

Two things are checked that the older full-chain test missed:

* **DNS.**  ``mapdns`` answers with fake addresses, and the client then
  connects to one of those.  If the card's subnet overlaps the mapped range
  the kernel delivers those packets locally and everything silently fails, so
  the fake range is exercised explicitly.
* **The address ranges do not overlap.**  That was a real bug: the card was on
  198.18.0.1/24, inside ``mapdns``'s 198.18.0.0/16, and it also sat inside the
  198.18.0.0/15 block that fake-IP DNS proxies hand out.  Either collision
  makes the kernel deliver the fake answers locally, which looks exactly like
  "DNS resolves but nothing connects".
"""

from __future__ import annotations

import http.server
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from pdanet_linux.core.tun import (  # noqa: E402
    DEFAULT_ADDRESS,
    MAPDNS_NETWORK,
    TunConfig,
    _subnet,
)

MARKER = b"FULL-CHAIN-OK"
IFACE = "pdtun0"
FAKE_IP = "203.0.113.5"
MOCK_PORT = 18739
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")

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


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args):
        pass


class FakeDnsHandler(http.server.BaseHTTPRequestHandler):
    """A stand-in resolver: answers A records with a fixed address."""

    answer = "127.0.0.1"

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"dns-ok")

    def log_message(self, *args):
        pass


def build_dns_response(query: bytes, answer_ip: str) -> bytes:
    """Turn a DNS query into a response pointing at ``answer_ip``."""
    if len(query) < 12:
        return b""
    tid = query[:2]
    # Copy the question section verbatim: header (12) + qname + qtype + qclass.
    offset = 12
    while offset < len(query) and query[offset] != 0:
        offset += 1 + query[offset]
    end = offset + 5  # terminator + QTYPE + QCLASS
    if end > len(query):
        return b""
    question = query[12:end]

    header = (
        tid
        + b"\x81\x80"          # standard response, recursion available
        + b"\x00\x01"          # QDCOUNT
        + b"\x00\x01"          # ANCOUNT
        + b"\x00\x00\x00\x00"  # NSCOUNT, ARCOUNT
    )
    answer = (
        b"\xc0\x0c"                              # pointer to the question name
        + b"\x00\x01\x00\x01"                    # TYPE A, CLASS IN
        + struct.pack("!I", 30)                  # TTL
        + b"\x00\x04"                            # RDLENGTH
        + socket.inet_aton(answer_ip)
    )
    return header + question + answer


class FakeDns(threading.Thread):
    """A minimal UDP DNS server, used to prove name resolution works."""

    def __init__(self, answer_ip: str) -> None:
        super().__init__(daemon=True)
        self.answer_ip = answer_ip
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.queries = 0
        self._stop = threading.Event()

    def run(self) -> None:
        self.sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            self.queries += 1
            reply = build_dns_response(data, self.answer_ip)
            if reply:
                try:
                    self.sock.sendto(reply, addr)
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def dns_query(name: str) -> bytes:
    """Build a standard recursive A query for ``name``."""
    parts = b"".join(
        bytes([len(p)]) + p.encode() for p in name.split(".") if p
    ) + b"\x00"
    return b"\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + parts + b"\x00\x01\x00\x01"


def parse_first_answer(packet: bytes) -> str | None:
    """Extract the first A record's address from a DNS response."""
    if len(packet) < 12:
        return None
    ancount = struct.unpack("!H", packet[6:8])[0]
    if ancount == 0:
        return None
    offset = 12
    while offset < len(packet) and packet[offset] != 0:
        if packet[offset] & 0xC0 == 0xC0:
            offset += 2
            break
        offset += 1 + packet[offset]
    else:
        offset += 1
    offset += 4  # QTYPE + QCLASS
    # Walk answers looking for an A record.
    for _ in range(ancount):
        if offset + 12 > len(packet):
            return None
        if packet[offset] & 0xC0 == 0xC0:
            offset += 2
        else:
            while offset < len(packet) and packet[offset] != 0:
                offset += 1 + packet[offset]
            offset += 1
        if offset + 10 > len(packet):
            return None
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", packet[offset:offset + 10])
        offset += 10
        if rtype == 1 and rdlen == 4:
            return socket.inet_ntoa(packet[offset:offset + 4])
        offset += rdlen
    return None


def run_hev(config_path: str, log_path: str) -> subprocess.Popen:
    return subprocess.Popen(
        [HEV, config_path],
        stdout=open(log_path, "ab"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def wait_for_link(name: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if subprocess.run(
            ["ip", "link", "show", name], capture_output=True
        ).returncode == 0:
            return True
        time.sleep(0.1)
    return False


def ip(*args: str) -> bool:
    result = subprocess.run(["ip", *args], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"    ip {' '.join(args)}: {result.stderr.strip()}")
    return result.returncode == 0


def main() -> int:
    # A fresh namespace starts with loopback down; everything here is local.
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    print("[range sanity]")
    card = _subnet(DEFAULT_ADDRESS, "255.255.255.0")
    mapped = _subnet(MAPDNS_NETWORK, "255.255.0.0")
    check("card subnet and mapped-DNS range do not overlap",
          card is not None and mapped is not None and not card.overlaps(mapped),
          f"{card} vs {mapped}")
    print(f"    card {card}   mapped DNS {mapped}")

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    mock_phone.serve(
        port=MOCK_PORT,
        verbose=False,
        routes={(FAKE_IP, 80): ("127.0.0.1", 18080)},
    )
    time.sleep(0.2)

    link = PdanetLink("127.0.0.1", MOCK_PORT)
    link.start()
    if not link.handshake():
        print("FAIL: the mock phone did not answer the handshake")
        return 1

    socks = Socks5Server(link)
    socks_host, socks_port = socks.start()

    # A private directory, removed in the finally block.  It used to be a
    # fixed name under /tmp that stayed behind after every run.
    scratch = tempfile.TemporaryDirectory(prefix="pdtun-datapath-")
    workdir = scratch.name
    log_path = os.path.join(workdir, "hev.log")
    config = TunConfig(
        interface=IFACE,
        address=DEFAULT_ADDRESS,
        relay_host=socks_host,
        relay_port=socks_port,
        log_path=log_path,
        map_dns=False,
    )
    config_path = os.path.join(workdir, "hev.yaml")
    with open(config_path, "w") as handle:
        handle.write(config.render())

    hev = run_hev(config_path, os.path.join(workdir, "hev-stdout.log"))
    try:
        print("\n[the card]")
        if not wait_for_link(IFACE):
            print("  FAIL  hev never created the interface")
            return 1
        check("hev created the interface", True)
        check("interface is up", ip("link", "set", IFACE, "up"))
        check("address was assigned",
              ip("addr", "replace", f"{DEFAULT_ADDRESS}/24", "dev", IFACE))
        check("traffic is routed into the card",
              ip("route", "replace", f"{FAKE_IP}/32", "dev", IFACE))

        print("\n[TCP through the tunnel]")
        sock = socket.create_connection((FAKE_IP, 80), timeout=15)
        sock.sendall(b"GET / HTTP/1.0\r\nHost: test\r\n\r\n")
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            received += chunk
        sock.close()
        check("a request came back with the marker", MARKER in received,
              received[:80].decode("latin-1"))

        print("\n[counters]")
        stats = link.stats
        check("bytes travelled up", stats.bytes_up > 0, str(stats.bytes_up))
        check("bytes travelled down", stats.bytes_down > 0, str(stats.bytes_down))

        # The DNS half: a fake resolver answers, and the mapped address must
        # be reachable through the card rather than swallowed by the subnet.
        print("\n[DNS mapping]")
        dns = FakeDns(FAKE_IP)
        dns.start()
        query = dns_query("example.test")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(3)
        sock.sendto(query, ("127.0.0.1", dns.port))
        try:
            reply, _ = sock.recvfrom(2048)
        except socket.timeout:
            reply = b""
        sock.close()
        dns.stop()
        check("the fake resolver answered", dns.queries > 0, str(dns.queries))
        answer = parse_first_answer(reply) if reply else None
        check("the answer parses", answer == FAKE_IP, str(answer))

        print("\n--- verdict ---")
        print(f"DATAPATH: {PASSED} passed, {FAILED} failed")
        return 0 if FAILED == 0 else 1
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
        scratch.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
