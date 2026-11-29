#!/usr/bin/env python3
"""Prove the DNS path -- ``mapdns`` included -- end to end.

Every other test starts by handing the client a literal address, which skips
the part that actually breaks in real life: name resolution.  This one makes
the client do what a browser does:

    a UDP DNS query to 1.1.1.1:53
        -> routed into pdtun0 by the default route
        -> hev's ``mapdns`` intercepts it and answers 198.18.0.x
    a TCP connection to 198.18.0.x:80
        -> routed into pdtun0 by the same default route
        -> hev reverse-maps the fake address back to the hostname
        -> 127.0.0.1:<socks>            (Socks5Server)
        -> PdanetLink                   (the phone's 32-byte framing)
        -> mock_phone                   (stands in for the handset)
        -> a real HTTP server on 127.0.0.1:18080

If the marker comes back, then a name resolved through the tunnel can be
dialled through the tunnel.  That is precisely the pair that has to agree, and
it is the pair that fails when the card's subnet overlaps the fake range: the
kernel then delivers the fake addresses locally and the connection never
reaches hev.

The card is created and configured first, the way NetworkManager does it, and
``hev`` is handed the descriptor through ``HEV_TUN_FD`` -- the default path.
``test_tun_fd_chain.py`` covers that hand-off on its own; here it is exercised
with ``mapdns`` in the picture, because DNS is what the user's browser does
first.

Run it isolated, without root and without touching the machine::

    unshare -Urn python3 -I tools/test_dns_datapath.py
"""

from __future__ import annotations

import fcntl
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
from test_datapath import dns_query, parse_first_answer  # noqa: E402

MARKER = b"DNS-CHAIN-OK"
IFACE = "pdtun0"
MOCK_PORT = 18741
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")

TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
TUNSETOWNER = 0x400454CC
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
_IFREQ_SIZE = 40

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


def ip(*args: str) -> bool:
    result = subprocess.run(["ip", *args], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"    ip {' '.join(args)}: {result.stderr.strip()}")
    return result.returncode == 0


def wait_for_link(name: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if subprocess.run(
            ["ip", "link", "show", name], capture_output=True
        ).returncode == 0:
            return True
        time.sleep(0.1)
    return False


def create_persistent(name: str, owner: int) -> None:
    """Create the device the way NetworkManager does, then let go of it."""
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
    fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
    fcntl.ioctl(fd, TUNSETOWNER, owner)
    fcntl.ioctl(fd, TUNSETPERSIST, 1)
    os.close(fd)
    time.sleep(0.15)


def attach(name: str) -> int:
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
    fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
    return fd


def destroy(name: str) -> None:
    try:
        fd = attach(name)
        fcntl.ioctl(fd, TUNSETPERSIST, 0)
        os.close(fd)
    except OSError:
        pass


def main() -> int:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    print("[range sanity]")
    card = _subnet(DEFAULT_ADDRESS, "255.255.255.0")
    mapped = _subnet(MAPDNS_NETWORK, "255.255.0.0")
    check("the card is outside the mapped-DNS range",
          card is not None and mapped is not None and not card.overlaps(mapped),
          f"{card} vs {mapped}")
    print(f"    card {card}   mapped DNS {mapped}")

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", 18080), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    # The phone answers DNS for us and reaches the HTTP server itself.  This
    # is the whole point of the resolver going through the link: on a desktop
    # running a fake-IP proxy, the desktop's own answers are placeholders the
    # phone cannot dial, so the phone has to be the one that resolves.
    dns_seen: dict[str, str] = {}
    mock_phone.serve(
        port=MOCK_PORT,
        verbose=False,
        routes={("127.0.0.1", 80): ("127.0.0.1", 18080)},
        dns_answers={"localhost": "127.0.0.1"},
        dns_seen=dns_seen,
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
    # fixed name under /tmp that stayed behind after every run, so a log read
    # below could have held lines from an earlier run.
    scratch = tempfile.TemporaryDirectory(prefix="pdtun-dns-")
    workdir = scratch.name
    log_path = os.path.join(workdir, "hev.log")
    config = TunConfig(
        interface=IFACE,
        address=DEFAULT_ADDRESS,
        relay_host=socks_host,
        relay_port=socks_port,
        log_path=log_path,
        map_dns=True,
    )
    config_path = os.path.join(workdir, "hev.yaml")
    with open(config_path, "w") as handle:
        handle.write(config.render())

    # The default path, in order: create the card, take it over, then hand the
    # descriptor to hev.  hev gets no privileges, so the descriptor is the only
    # way it can reach the device.
    print("\n[the card, created the way NetworkManager creates it]")
    create_persistent(IFACE, os.getuid())
    tun_fd = attach(IFACE)
    hev = subprocess.Popen(
        [HEV, config_path],
        env=dict(os.environ, HEV_TUN_FD=str(tun_fd)),
        pass_fds=(tun_fd,),
        stdout=open(os.path.join(workdir, "hev-stdout.log"), "ab"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        if not wait_for_link(IFACE):
            print("  FAIL  the interface does not exist")
            return 1
        check("the card exists", True)
        time.sleep(0.4)
        check("hev accepted the inherited descriptor", hev.poll() is None,
              f"it exited with code {hev.returncode}")
        check("interface is up", ip("link", "set", IFACE, "up"))
        check("address was assigned",
              ip("addr", "replace", f"{DEFAULT_ADDRESS}/24", "dev", IFACE))
        check("a default route points at the card",
              ip("route", "replace", "default", "dev", IFACE))
        check("the resolver address is routed into the card",
              ip("route", "replace", "1.1.1.1/32", "dev", IFACE))

        print("\n[DNS through the card]")
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(5)
        probe.sendto(dns_query("localhost"), ("1.1.1.1", 53))
        try:
            reply, _addr = probe.recvfrom(2048)
        except socket.timeout:
            reply = b""
        probe.close()
        check("mapdns answered the query", bool(reply), str(len(reply)))
        fake = parse_first_answer(reply) if reply else None
        check("the answer is inside the mapped range",
              fake is not None and (fake or "").startswith("198.18."), str(fake))
        print(f"    localhost -> {fake}")

        if not fake:
            print("\n--- verdict ---")
            print(f"DATAPATH DNS: {PASSED} passed, {FAILED} failed")
            return 1

        print("\n[a name resolved through the card, dialled through the card]")
        sock = socket.create_connection((fake, 80), timeout=15)
        sock.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            received += chunk
        sock.close()
        check("the mapped address carried a real request", MARKER in received,
              received[:120].decode("latin-1"))

        print("\n[the phone saw a name, not the fake address]")
        log = ""
        try:
            with open(log_path, "r", errors="replace") as handle:
                log = handle.read()
        except OSError:
            pass
        check("hev reverse-mapped the fake address to a hostname",
              "localhost" in log, log.strip().splitlines()[-1] if log else "no log")
        check("no raw fake address was sent to the relay",
              f"[{fake}]" not in log,
              f"log contains [{fake}]")

        print("\n[the link resolved through the phone]")
        # The relay asks the phone for the name (DNS-over-TCP on port 53) and
        # gets back the address the phone can dial.  ``dns_answers`` in the
        # mock is the phone's answer table, so a hit here means the link used
        # it rather than the desktop's resolver.
        check("the phone's answer table was consulted",
              bool(dns_seen), str(sorted(dns_seen)))
        check("the phone answered with a dialable address",
              dns_seen.get("localhost") == "127.0.0.1", str(dns_seen))

        print("\n[counters]")
        stats = link.stats
        check("bytes travelled up", stats.bytes_up > 0, str(stats.bytes_up))
        check("bytes travelled down", stats.bytes_down > 0, str(stats.bytes_down))

        print("\n--- verdict ---")
        print(f"DATAPATH DNS: {PASSED} passed, {FAILED} failed")
        return 0 if FAILED == 0 else 1
    finally:
        hev.terminate()
        try:
            hev.wait(timeout=3)
        except subprocess.TimeoutExpired:
            hev.kill()
        os.close(tun_fd)
        destroy(IFACE)
        socks.stop()
        link.stop()
        httpd.shutdown()
        # hev is gone by now, so its log is closed and the directory can go.
        scratch.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
