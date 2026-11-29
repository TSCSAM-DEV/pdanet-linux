#!/usr/bin/env python3
"""Tests for the SOCKS5 front end and the phone link's framing.

The relay no longer forwards to an upstream SOCKS proxy: it multiplexes onto
:class:`PdanetLink`.  These tests drive it against :mod:`mock_phone`, which
implements the phone's own side of the protocol, so a regression in the
framing shows up here rather than on real hardware.

    python3 -I tools/test_socks.py
"""

from __future__ import annotations

import http.server
import os
import socket
import struct
import sys
import threading
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from pdanet_linux.core.pdanet_link import PdanetLink  # noqa: E402
from pdanet_linux.core.pdanet_proto import (  # noqa: E402
    Event,
    Request,
    ip_to_int,
    int_to_ip,
)
from pdanet_linux.core.socks import (  # noqa: E402
    Socks5Client,
    Socks5Server,
    encode_address,
)

import mock_phone  # noqa: E402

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
        body = b"RELAY-OK"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_codec() -> None:
    print("\n[codec]")

    # The phone reads CMD_OPEN's port with com.pdanet.c.a(), a 16-bit swap,
    # so what we put on the wire must be pre-swapped.
    frame = Request.open(3, "10.1.19.2", 443)
    cmd, conn, _seq, length, addr, port, _extra, _flags = struct.unpack(
        ">8I", frame.encode()[:32]
    )
    check("cmd is CMD_OPEN", cmd == 10, str(cmd))
    check("conn id survives", conn == 3, str(conn))
    check("no payload for OPEN", length == 0, str(length))
    check("address is little-octet-first", int_to_ip(addr) == "10.1.19.2",
          int_to_ip(addr))
    swapped = ((port & 0xFF) << 8) | ((port >> 8) & 0xFF)
    check("port is pre-swapped", swapped == 443, f"phone would read {swapped}")

    # HELLO carries the build number in the conn slot.
    hello = Request.hello(build=5232)
    fields = struct.unpack(">8I", hello.encode()[:32])
    check("HELLO cmd", fields[0] == 15, str(fields[0]))
    check("HELLO build in slot 1", fields[1] == 5232, str(fields[1]))
    check("HELLO asks for variant 1", bool(fields[7] & 0x100), hex(fields[7]))

    # DATA carries its length twice: header length and the flags word.
    data = Request.data(9, b"hello world")
    fields = struct.unpack(">8I", data.encode()[:32])
    check("DATA length field", fields[3] == 11, str(fields[3]))
    check("DATA flags mirror length", fields[7] == 11, str(fields[7]))

    # Events come back little-endian with the connection at offset 8.
    header = struct.pack("<8I", 22, 0, 9, 4, 5, 5, 0, 0)
    event = Event.decode(header, b"abcde")
    check("event cmd", event.cmd == 22, str(event.cmd))
    check("event conn at offset 8", event.conn == 9, str(event.conn))
    check("event payload", event.payload == b"abcde", repr(event.payload))

    check("ip round trip", int_to_ip(ip_to_int("192.168.1.7")) == "192.168.1.7")


def test_address_encoding() -> None:
    print("\n[socks addressing]")
    raw = encode_address("example.com", 80)
    check("domain ATYP", raw[0] == 0x03, hex(raw[0]))
    check("domain length", raw[1] == 11, str(raw[1]))
    check("domain bytes", raw[2:13] == b"example.com", repr(raw[2:13]))
    check("port big-endian", raw[-2:] == b"\x00\x50", raw[-2:].hex())

    raw = encode_address("1.2.3.4", 8080)
    check("ipv4 ATYP", raw[0] == 0x01, hex(raw[0]))
    check("ipv4 bytes", raw[1:5] == b"\x01\x02\x03\x04", raw[1:5].hex())


def test_relay() -> None:
    print("\n[relay through the phone protocol]")
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    mock_phone.serve(port=18739, verbose=False)
    time.sleep(0.2)

    link = PdanetLink("127.0.0.1", 18739)
    link.start()
    check("link handshakes", link.is_alive)

    server = Socks5Server(link)
    host, port = server.start()
    check("relay listens", port > 0, str(port))

    client = Socks5Client(host, port, timeout=10)
    sock = client.connect("127.0.0.1", http_port)
    sock.sendall(b"GET / HTTP/1.0\r\nHost: x\r\n\r\n")
    received = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        received += chunk
    sock.close()
    check("payload came back", b"RELAY-OK" in received, received[:80].decode("latin-1"))
    check("link counted the upload", link.stats.bytes_up > 0, str(link.stats.bytes_up))
    check("link counted the download", link.stats.bytes_down > 0, str(link.stats.bytes_down))
    check("no failures", link.stats.failures == 0, str(link.stats.failures))

    # A refused connection must fail the SOCKS request rather than hang.
    client2 = Socks5Client(host, port, timeout=10)
    refused = False
    try:
        client2.connect("127.0.0.1", 1)
    except Exception:
        refused = True
    check("refused target is reported", refused)

    server.stop()
    link.stop()
    httpd.shutdown()


def test_teardown() -> None:
    print("\n[teardown]")
    mock_phone.serve(port=18740, verbose=False)
    time.sleep(0.15)
    link = PdanetLink("127.0.0.1", 18740)
    link.start()
    server = Socks5Server(link)
    server.start()

    # Open a stream directly and drop the whole link; the callback must fire
    # so the SOCKS client is not left waiting.
    closed = threading.Event()
    link.open_stream("127.0.0.1", 9, lambda _b: None, lambda _ab: closed.set())
    link.stop()
    check("stream close callback fired", closed.wait(3.0))
    check("link reports dead", not link.is_alive)
    server.stop()


def main() -> int:
    for test in (test_codec, test_address_encoding, test_relay, test_teardown):
        try:
            test()
        except Exception:
            global FAILED
            FAILED += 1
            print(f"  ERROR in {test.__name__}:")
            traceback.print_exc()
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
