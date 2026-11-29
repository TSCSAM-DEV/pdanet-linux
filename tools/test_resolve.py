#!/usr/bin/env python3
"""Prove names are resolved in a way the phone can actually use.

The bug this covers: ``CMD_OPEN`` carries a four-byte address, so a hostname
must be resolved before it goes on the wire.  Doing that with the desktop's
resolver looks correct and is wrong on any machine running a fake-IP DNS proxy
(xray, sing-box, clash, mihomo): those answer every name with a placeholder
out of ``198.18.0.0/15``, and a placeholder names nothing the phone can dial.
The tunnel then reports healthy connections that carry no data.

So the link resolves *through the phone*, over DNS-over-TCP.  This suite
checks both halves of that contract:

* a phone that answers DNS gets asked for the real address, and that address
  -- not the desktop's placeholder -- is what ``CMD_OPEN`` carries;
* a phone that will not answer DNS makes the link fail loudly instead of
  quietly dialling a placeholder.

The suite deliberately poisons the desktop resolver for its own duration, so
the failure it guards against is present rather than assumed.

    python3 -I tools/test_resolve.py
"""

from __future__ import annotations

import os
import socket
import struct
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pdanet_linux.core.dns as dnsmod  # noqa: E402
import pdanet_linux.core.pdanet_link as pl  # noqa: E402

PASSED = 0
FAILED = 0

#: What the poisoned desktop resolver claims every name is.
PLACEHOLDER = "198.19.99.7"
#: What the fake internet says the name really is.
REAL = "93.184.216.34"


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def _swap16(value: int) -> int:
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


def _ip_from_int(value: int) -> str:
    return ".".join(str((value >> (8 * i)) & 0xFF) for i in range(4))


def _dns_answer(query: bytes, address: str) -> bytes:
    """Build a minimal DNS answer for whatever ``query`` asked."""
    if len(query) < 12:
        return b""
    ident = query[:2]
    offset = 12
    while offset < len(query) and query[offset] != 0:
        offset += 1 + query[offset]
    end = offset + 5
    if end > len(query):
        return b""
    question = query[12:end]
    header = (
        ident
        + b"\x81\x80"
        + b"\x00\x01" + b"\x00\x01"
        + b"\x00\x00\x00\x00"
    )
    answer = (
        b"\xc0\x0c"
        + b"\x00\x01\x00\x01"
        + struct.pack("!I", 60)
        + b"\x00\x04"
        + socket.inet_aton(address)
    )
    return header + question + answer


class FakePhone(threading.Thread):
    """A phone that answers DNS-over-TCP and records every CMD_OPEN.

    ``answer_dns`` selects the two scenarios: a phone that serves the link
    properly, and one that refuses DNS so the fallback path can be observed.
    """

    def __init__(self, listener: socket.socket, *, answer_dns: bool) -> None:
        super().__init__(daemon=True)
        self.listener = listener
        self.answer_dns = answer_dns
        self.opens: list[tuple[str, int]] = []
        self.dns_asked = 0
        self.done = threading.Event()

    def run(self) -> None:
        client, _ = self.listener.accept()
        remotes: dict[int, bytearray] = {}
        lock = threading.Lock()

        def send(cmd: int, aux: int, conn: int, payload: bytes = b"",
                 length: int | None = None) -> None:
            field = len(payload) if length is None else length
            frame = struct.pack("<8I", cmd, aux, conn, 0, field, field, 0, 0)
            with lock:
                try:
                    client.sendall(frame + payload)
                except OSError:
                    pass

        try:
            while not self.done.is_set():
                header = self._read(client, 32)
                if header is None:
                    return
                cmd, conn, _seq, length, addr, port, _x, _f = struct.unpack(
                    ">8I", header
                )
                payload = b""
                if length:
                    got = self._read(client, length)
                    if got is None:
                        return
                    payload = got

                if cmd == 15:  # HELLO
                    send(30, 9, 0)
                elif cmd == 10:  # OPEN
                    address = _ip_from_int(addr)
                    target_port = _swap16(port)
                    self.opens.append((address, target_port))
                    if target_port == 53 and not self.answer_dns:
                        send(20, 1, conn)  # refuse
                        continue
                    if target_port == 53:
                        self.dns_asked += 1
                        remotes[conn] = bytearray()
                        send(20, 0, conn)
                        continue
                    send(20, 1, conn)  # anything else: refuse, test is over
                elif cmd == 11:  # DATA
                    pending = remotes.get(conn)
                    if pending is not None:
                        pending.extend(payload)
                        # Serve the query once the length prefix and the whole
                        # message have arrived, as RFC 7766 describes.
                        if len(pending) >= 2:
                            expected = struct.unpack("!H", bytes(pending[:2]))[0]
                            if len(pending) >= 2 + expected:
                                reply = _dns_answer(
                                    bytes(pending[2:2 + expected]), REAL
                                )
                                framed = struct.pack("!H", len(reply)) + reply
                                send(22, 0, conn, framed)
                                send(23, 0, conn)
                elif cmd == 12:  # CLOSE
                    remotes.pop(conn, None)
        finally:
            for remote in remotes.values():
                try:
                    remote.close()
                except OSError:
                    pass
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _read(sock: socket.socket, count: int) -> bytes | None:
        chunks = []
        remaining = count
        while remaining > 0:
            try:
                chunk = sock.recv(remaining)
            except OSError:
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


def start_phone(answer_dns: bool) -> tuple[FakePhone, int]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    phone = FakePhone(listener, answer_dns=answer_dns)
    phone.start()
    return phone, listener.getsockname()[1]


def poison_desktop_resolver() -> None:
    """Make the desktop resolver answer with a fake-IP placeholder.

    This is the condition the fix exists for.  Only the link's fallback lookup
    is replaced, so the link's own connection to the phone still works and the
    test observes the real code path.
    """
    def fake_lookup(host: str) -> list[str]:
        return [PLACEHOLDER]

    pl._desktop_lookup = fake_lookup  # type: ignore[assignment]


def restore_desktop_resolver(original) -> None:
    pl._desktop_lookup = original  # type: ignore[assignment]


def test_phone_answers_dns(original) -> None:
    print("\n[a phone that serves DNS]")
    poison_desktop_resolver()
    phone, port = start_phone(answer_dns=True)
    link = pl.PdanetLink("127.0.0.1", port)
    link.start()
    try:
        check("the link came up", link.handshake())
        address = link.resolve("www.example.com")
        check("the address is the real one, not the placeholder",
              address == REAL, address)
        check("the desktop placeholder was not used", address != PLACEHOLDER,
              address)
        check("DNS was asked through the phone", phone.dns_asked > 0,
              str(phone.dns_asked))

        # Now a name through open_stream: the phone must be told the real
        # address, which is the whole point.  A fresh name is used so the
        # resolver's cache cannot satisfy it without asking.
        phone.opens.clear()
        try:
            conn = link.open_stream("fresh.example.test", 443,
                                    lambda b: None, lambda a: None)
            # open_stream only queues the frame; give the phone a moment to
            # record it before the assertion reads the list.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if any(port_ == 443 for _addr, port_ in phone.opens):
                    break
                time.sleep(0.02)
            del conn
        except pl.LinkError as exc:
            check("open_stream reached the phone", False, str(exc))
        else:
            dialled = [o for o in phone.opens if o[1] == 443]
            check("the phone was told the real address",
                  bool(dialled) and dialled[0][0] == REAL, str(phone.opens))
        check("the second name was resolved through the phone too",
              phone.dns_asked >= 2, str(phone.dns_asked))
    finally:
        link.stop()
        phone.done.set()
        restore_desktop_resolver(original)


def test_phone_refuses_dns(original) -> None:
    print("\n[a phone that will not answer DNS]")
    poison_desktop_resolver()
    phone, port = start_phone(answer_dns=False)
    link = pl.PdanetLink("127.0.0.1", port)
    link.start()
    try:
        check("the link came up", link.handshake())
        raised = None
        try:
            link.resolve("www.example.com")
        except pl.LinkError as exc:
            raised = exc
        check("resolution fails instead of returning a placeholder",
              raised is not None, "it returned something")
        if raised is not None:
            check("the error names the placeholder problem",
                  "fake-IP" in str(raised) or "placeholder" in str(raised),
                  str(raised))
            print(f"    error: {raised}")
        dialled_placeholder = [o for o in phone.opens if o[0] == PLACEHOLDER]
        check("the placeholder was never dialled",
              not dialled_placeholder, str(dialled_placeholder))
    finally:
        link.stop()
        phone.done.set()
        restore_desktop_resolver(original)


def test_literal_passthrough(original) -> None:
    print("\n[a literal address needs no lookup]")
    phone, port = start_phone(answer_dns=True)
    link = pl.PdanetLink("127.0.0.1", port)
    link.start()
    try:
        check("the link came up", link.handshake())
        check("a literal is returned unchanged",
              link.resolve("93.184.216.34") == "93.184.216.34")
        check("no DNS was asked", phone.dns_asked == 0, str(phone.dns_asked))
    finally:
        link.stop()
        phone.done.set()


def test_parsing() -> None:
    print("\n[the DNS codec]")
    query = dnsmod.build_a_query("www.example.com", 0x1234)
    check("a query is a well-formed DNS message",
          len(query) > 12 and query[0:2] == b"\x12\x34", query.hex())
    answer = _dns_answer(query, REAL)
    check("an A record parses back out",
          dnsmod.parse_first_a(answer) == REAL,
          str(dnsmod.parse_first_a(answer)))
    check("an empty message yields nothing", dnsmod.parse_first_a(b"") is None)
    check("a message with no answers yields nothing",
          dnsmod.parse_first_a(query) is None)
    check("fake-IP answers are recognised",
          dnsmod.is_fake_ip(PLACEHOLDER) is True)
    check("real answers are not mistaken for fake ones",
          dnsmod.is_fake_ip(REAL) is False)


def main() -> int:
    original = pl._desktop_lookup
    test_parsing()
    test_literal_passthrough(original)
    test_phone_answers_dns(original)
    test_phone_refuses_dns(original)
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
