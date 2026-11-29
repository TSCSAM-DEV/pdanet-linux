#!/usr/bin/env python3
"""Check the real phone link without touching the machine's networking.

The mock suites prove the protocol and the datapath, but they cannot prove the
handset agrees with either.  This script drives the real link through the app's
own code and reports what it sees:

1. discover the phone over adb and forward its ``pdanet`` socket,
2. handshake and read the build number,
3. resolve a name *through the phone* (DNS-over-TCP) and print the answer,
4. open a plain HTTP stream through the phone and print the status line,
5. print the link's counters.

It creates a TUN device nowhere, installs no route and changes no resolver: the
only state it adds is one adb port forward, removed on the way out.

    python3 -I -u tools/verify_real_phone.py [serial]
"""

from __future__ import annotations

import os
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pdanet_linux.core.adb import Adb, AdbError  # noqa: E402
from pdanet_linux.core.pdanet_link import LinkError, PdanetLink  # noqa: E402

HOST_PORT = 18777
PROBE_HOST = "example.com"
PROBE_PORT = 80

#: Same order the tunnel uses: the abstract socket first, then the USB server,
#: then the hotspot server.  Only one of them exists on a given phone build.
ATTEMPTS = (
    ("socket", "localabstract:pdanet"),
    ("usb", "tcp:8739"),
    ("wifi", "tcp:8740"),
)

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


def main() -> int:
    serial = sys.argv[1] if len(sys.argv) > 1 else ""

    adb = Adb()
    devices = [d for d in adb.devices() if d.state == "device"]
    if not devices:
        print("no phone attached")
        return 1
    if serial:
        devices = [d for d in devices if d.serial == serial]
        if not devices:
            print(f"{serial} is not attached")
            return 1
    phone = devices[0]
    print(f"phone: {phone.model or phone.serial} ({phone.serial})")

    link = None
    link_name = ""
    forwarded = False
    for candidate, remote in ATTEMPTS:
        try:
            adb.forward(phone.serial, HOST_PORT, remote)
        except AdbError as exc:
            print(f"  {candidate}: forward failed ({exc})")
            continue
        forwarded = True
        print("\n[handshake]")
        print(f"  trying the {candidate} link ({remote})")
        probe = PdanetLink("127.0.0.1", HOST_PORT)
        probe.start()
        try:
            if probe.handshake():
                link, link_name = probe, candidate
                break
        except (LinkError, OSError):
            pass
        probe.stop()
        adb.remove_forward(phone.serial, HOST_PORT)
        forwarded = False

    if link is None:
        print("  FAIL  no link answered the handshake")
        print(f"\n{PASSED} passed, {FAILED + 1} failed")
        return 1

    try:
        check("the phone answered the handshake", True)
        print(f"    link={link_name} build={link.build!r}")

        print("\n[resolution through the phone]")
        started = time.monotonic()
        address = None
        try:
            address = link.resolve(PROBE_HOST)
        except LinkError as exc:
            check(f"{PROBE_HOST} resolved through the phone", False, str(exc))
        else:
            elapsed = (time.monotonic() - started) * 1000
            check(f"{PROBE_HOST} resolved through the phone", bool(address),
                  str(address))
            print(f"    {PROBE_HOST} -> {address} ({elapsed:.0f} ms)")
            check("the answer is not a fake-IP placeholder",
                  bool(address) and not address.startswith("198.18."),
                  str(address))

        if address:
            print("\n[a real HTTP stream through the phone]")
            chunks: list[bytes] = []
            opened: list[bool] = []
            closed: list[bool] = []

            def on_data(chunk: bytes) -> None:
                chunks.append(chunk)

            def on_close(abnormal: bool) -> None:
                closed.append(abnormal)

            conn = link.open_stream(PROBE_HOST, PROBE_PORT, on_data, on_close)
            deadline = time.monotonic() + 20
            request = (
                f"GET / HTTP/1.0\r\nHost: {PROBE_HOST}\r\n"
                "User-Agent: pdanet-linux-verify\r\n\r\n"
            ).encode()
            sent = False
            while time.monotonic() < deadline:
                stream = link.stream_state(conn)
                if stream is None or stream.failed:
                    break
                if stream.opened and not sent:
                    opened.append(True)
                    link.send(conn, request)
                    sent = True
                if closed:
                    break
                time.sleep(0.02)

            payload = b"".join(chunks)
            check("the phone opened the connection", bool(opened))
            check("the phone carried bytes back", bool(payload),
                  f"{len(payload)} bytes")
            if payload:
                status = payload.split(b"\r\n", 1)[0].decode("latin-1")
                print(f"    {status}")
                check("it looks like an HTTP answer",
                      status.startswith("HTTP/"), status)
                body_head = payload.decode("latin-1", "replace")[:200]
                print("    " + body_head.replace("\r\n", "\n    ")[:400])
            link.close_stream(conn)

        print("\n[counters]")
        stats = link.stats
        check("bytes went up", stats.bytes_up > 0, str(stats.bytes_up))
        check("bytes came down", stats.bytes_down > 0, str(stats.bytes_down))
        print(f"    {stats}")
    finally:
        link.stop()
        if forwarded:
            try:
                adb.remove_forward(phone.serial, HOST_PORT)
            except AdbError:
                pass

    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
