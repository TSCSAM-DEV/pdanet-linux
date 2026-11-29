#!/usr/bin/env python3
"""Compare the two ways a TUN device can outlive its creator.

``tools/test_tun_attach.py`` shows that a second ``TUNSETIFF`` on a device
whose first opener is still alive fails with ``EBUSY``.  So the app's
unprivileged attach only works if NetworkManager does what a persistent TUN
setup does: mark the device persistent and close the descriptor.

This test performs exactly that sequence and then attaches the way
:func:`pdanet_linux.core.nm.attach` does:

    TUNSETIFF -> TUNSETPERSIST 1 -> close
    TUNSETIFF (same name) -> read/write packets

    unshare -Urn python3 -I -u tools/test_tun_persist.py
"""

from __future__ import annotations

import fcntl
import os
import socket
import struct
import subprocess
import sys
import time

TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
_IFREQ_SIZE = 40

IFACE = "pdpersist0"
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


def ip(*args: str) -> bool:
    result = subprocess.run(["ip", *args], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"    ip {' '.join(args)}: {result.stderr.strip()}")
    return result.returncode == 0


def open_tun(name: str) -> int:
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
    request = request.ljust(_IFREQ_SIZE, b"\0")
    fcntl.ioctl(fd, TUNSETIFF, request)
    return fd


def main() -> int:
    if os.geteuid() != 0:
        print("this test needs the namespace root from unshare -Urn")
        return 1

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    print("[create the device the way a persistent TUN setup does]")
    fd = open_tun(IFACE)
    check("the device was created", True)
    try:
        fcntl.ioctl(fd, TUNSETPERSIST, 1)
    except OSError as exc:
        check("the device was marked persistent", False, str(exc))
        os.close(fd)
        print(f"\nTUN PERSIST: {PASSED} passed, {FAILED} failed")
        return 1
    check("the device was marked persistent", True)
    os.close(fd)
    time.sleep(0.2)
    check("the device survives its creator closing", ip("link", "show", IFACE))

    print("\n[attach with no descriptor held by anyone]")
    check("it can be brought up", ip("link", "set", IFACE, "up"))
    check("an address can be assigned",
          ip("addr", "replace", "192.0.2.1/24", "dev", IFACE))

    attached = None
    try:
        attached = open_tun(IFACE)
    except OSError as exc:
        check("a second descriptor attaches", False, str(exc))
    else:
        check("a second descriptor attaches", True)

    if attached is not None:
        print("\n[the attached descriptor is a live queue]")
        # Two directions matter and they are proven differently.  Writing must
        # be accepted -- that is the app handing a packet to the kernel.
        # Reading is proven by the kernel emitting frames on its own: a fresh
        # interface sends IPv6 router solicitations, which arrive here.
        payload = b"pdanet-attach-probe"
        icmp = struct.pack("!BBHHH", 8, 0, 0, 1, 1) + payload
        checksum = 0
        for i in range(0, len(icmp), 2):
            word = (icmp[i] << 8) + (icmp[i + 1] if i + 1 < len(icmp) else 0)
            checksum += word
        while checksum >> 16:
            checksum = (checksum & 0xFFFF) + (checksum >> 16)
        icmp = icmp[:2] + struct.pack("!H", ~checksum & 0xFFFF) + icmp[4:]

        src = socket.inet_aton("192.0.2.1")
        dst = socket.inet_aton("192.0.2.2")
        total = 20 + len(icmp)
        ip_header = struct.pack(
            "!BBHHHBBH4s4s", 0x45, 0, total, 0x1234, 0, 64, 1, 0, src, dst
        )
        packet = ip_header + icmp

        try:
            written = os.write(attached, packet)
        except OSError as exc:
            check("the app can hand a packet to the kernel", False, str(exc))
        else:
            check("the app can hand a packet to the kernel",
                  written == len(packet), f"{written} of {len(packet)} bytes")

        emitted = b""
        try:
            os.set_blocking(attached, False)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not emitted:
                try:
                    emitted = os.read(attached, 4096)
                except BlockingIOError:
                    time.sleep(0.01)
        except OSError as exc:
            check("the kernel emits frames on the descriptor", False, str(exc))
        else:
            check("the kernel emits frames on the descriptor",
                  bool(emitted), "nothing was read back")
            if emitted:
                print(f"    first frame: {emitted[:20].hex()}")
        os.close(attached)

    print("\n[clean up]")
    subprocess.run(["ip", "link", "set", IFACE, "down"], capture_output=True)
    try:
        cleanup = open_tun(IFACE)
        fcntl.ioctl(cleanup, TUNSETPERSIST, 0)
        os.close(cleanup)
    except OSError:
        pass
    time.sleep(0.5)
    if ip("link", "show", IFACE):
        subprocess.run(["ip", "link", "delete", IFACE], capture_output=True)
        time.sleep(0.2)
    check("the device can be removed", not ip("link", "show", IFACE))

    print(f"\nTUN PERSIST: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
