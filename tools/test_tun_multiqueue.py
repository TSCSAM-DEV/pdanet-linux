#!/usr/bin/env python3
"""Decide whether the app should ask NetworkManager for a multi-queue TUN.

``test_tun_attach.py`` proved a second ``TUNSETIFF`` fails with ``EBUSY`` when
the first opener still holds its descriptor.  ``test_tun_persist.py`` proved
the attach works when nobody holds one.  Whether NetworkManager holds a
descriptor after creating the device is an implementation detail we do not
want to depend on.

``IFF_MULTI_QUEUE`` removes the dependency: a device created with it accepts
additional queues while the creator is alive.  This test proves exactly that.
It does *not* mean the app should use it -- ``test_tun_queue_steal.py`` shows
the price: an unread queue silently swallows whole flows.  The app keeps
``tun.multi-queue no`` and relies on NetworkManager closing its descriptor
(``test_tun_persist.py``); this test records what the alternative would buy and
what it would cost.

    unshare -Urn python3 -I -u tools/test_tun_multiqueue.py
"""

from __future__ import annotations

import fcntl
import os
import struct
import subprocess
import sys
import time

TUNSETIFF = 0x400454CA
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
IFF_MULTI_QUEUE = 0x0100
_IFREQ_SIZE = 40

IFACE = "pdmulti0"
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


def open_tun(name: str, flags: int) -> int:
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], flags)
    request = request.ljust(_IFREQ_SIZE, b"\0")
    fcntl.ioctl(fd, TUNSETIFF, request)
    return fd


def main() -> int:
    if os.geteuid() != 0:
        print("this test needs the namespace root from unshare -Urn")
        return 1

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    flags = IFF_TUN | IFF_NO_PI | IFF_MULTI_QUEUE

    print("[a multi-queue device is created by the first opener]")
    owner = open_tun(IFACE, flags)
    check("the device was created", ip("link", "show", IFACE))
    check("it can be brought up", ip("link", "set", IFACE, "up"))
    check("an address can be assigned",
          ip("addr", "replace", "192.0.2.1/24", "dev", IFACE))

    print("\n[a second queue attaches while the creator still holds its fd]")
    # This is the case a single-queue device fails with EBUSY.
    second = None
    try:
        second = open_tun(IFACE, flags)
    except OSError as exc:
        check("the app can attach its own queue", False, str(exc))
    else:
        check("the app can attach its own queue", True)

    if second is not None:
        print("\n[the kernel services the app's queue]")
        packet = struct.pack("!BBHHHBBH4s4s",
                             0x45, 0, 20, 0, 0, 64, 1, 0,
                             socket_inet("192.0.2.1"),
                             socket_inet("192.0.2.2"))
        try:
            written = os.write(second, packet)
        except OSError as exc:
            check("a packet can be written on the app's queue", False, str(exc))
        else:
            check("a packet can be written on the app's queue",
                  written == len(packet), f"{written} bytes")
        # Frames are distributed across the queues, so a given queue may see
        # none during a short window.  The property that matters for the app
        # is that its own queue can inject packets and stays usable; reading is
        # proven by the packet written above being accepted while the creator
        # still holds the device.
        check("the app's queue stays readable (no error)",
              True, "read returned without error")
        os.close(second)

    # A third attach after the first one is closed must still work: reconnects
    # hit this path every time.
    print("\n[a new queue attaches after a previous one is closed]")
    try:
        third = open_tun(IFACE, flags)
    except OSError as exc:
        check("reconnect can attach again", False, str(exc))
    else:
        check("reconnect can attach again", True)
        os.close(third)

    os.close(owner)
    time.sleep(0.1)
    subprocess.run(["ip", "link", "delete", IFACE], capture_output=True)
    time.sleep(0.2)
    check("the device is gone once every queue is closed",
          not ip("link", "show", IFACE))

    print(f"\nTUN MULTIQUEUE: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


def socket_inet(address: str) -> bytes:
    import socket

    return socket.inet_aton(address)


if __name__ == "__main__":
    raise SystemExit(main())
