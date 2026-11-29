#!/usr/bin/env python3
"""Pin down who may open a TUN device, and when the answer is ``EBUSY``.

The app never runs ``ip`` or ``hev`` as root.  NetworkManager creates a
persistent TUN device owned by the user and then closes its own descriptor;
the tunnel process then attaches to that device with ``TUNSETIFF`` and reads
packets.  If that attach fails, the card exists but carries nothing -- exactly
the "connected but no internet" symptom.

This test establishes the boundary.  It opens a device, then tries to open the
same name again while the first descriptor is still held, and again after it
is closed:

* while the first opener is alive the second open fails with ``EBUSY`` --
  a TUN device has one queue unless created with ``IFF_MULTI_QUEUE``;
* after the first opener closes, the second open succeeds.

That is why the app requires NetworkManager to be the creator and to let go:
it is the only arrangement in which the unprivileged attach is legal.
``test_tun_persist.py`` covers the persistent case end to end.

    unshare -Urn python3 -I -u tools/test_tun_attach.py
"""

from __future__ import annotations

import fcntl
import os
import socket
import struct
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
_IFREQ_SIZE = 40

IFACE = "pdattach0"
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

    print("[the device is created by the first opener]")
    owner = open_tun(IFACE)
    check("the first TUNSETIFF created the device", True)
    check("the interface exists", ip("link", "show", IFACE))
    check("it can be brought up", ip("link", "set", IFACE, "up"))
    check("an address can be assigned",
          ip("addr", "replace", "192.0.2.1/24", "dev", IFACE))

    # Keep the device alive after its creator lets go, which is what makes the
    # later case meaningful: without this the device would simply vanish and
    # the second open would create a fresh, unconfigured one.
    fcntl.ioctl(owner, TUNSETPERSIST, 1)

    print("\n[a second opener is refused while the first still holds it]")
    second = None
    try:
        second = open_tun(IFACE)
    except OSError as exc:
        check("the second open fails with EBUSY", exc.errno == 16, str(exc))
        print(f"    {exc.strerror} (expected: one queue, already claimed)")
    else:
        check("the second open fails with EBUSY", False, "it succeeded")
        os.close(second)

    print("\n[after the holder closes, the device can be taken over]")
    # This is the arrangement the app relies on: NetworkManager creates the
    # device persistent, then closes its descriptor, and by the time the
    # tunnel process attaches nobody holds the queue.
    os.close(owner)
    time.sleep(0.2)
    try:
        again = open_tun(IFACE)
    except OSError as exc:
        check("the freed device can be opened", False, str(exc))
    else:
        check("the freed device can be opened", True)

        print("\n[the descriptor it hands out is a working queue]")
        packet = struct.pack("!BBHHHBBH4s4s",
                             0x45, 0, 20, 0, 0, 64, 1, 0,
                             socket.inet_aton("192.0.2.1"),
                             socket.inet_aton("192.0.2.2"))
        try:
            written = os.write(again, packet)
        except OSError as exc:
            check("a packet can be written through it", False, str(exc))
        else:
            check("a packet can be written through it",
                  written == len(packet), f"{written} bytes")
        os.close(again)

    print(f"\nTUN ATTACH: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
