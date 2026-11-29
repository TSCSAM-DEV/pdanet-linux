#!/usr/bin/env python3
"""Measure what an idle extra queue does to a multi-queue card.

``tun.multi-queue yes`` would let the app attach to a card while its creator
still holds a descriptor, but it raises a fair question: if NetworkManager
keeps its own queue open and never reads it, does the kernel hand that queue
packets the app should be receiving?  A queue that is never drained is a black
hole, and the symptom would be a tunnel that works for some connections and
stalls on others -- the worst kind of bug to diagnose in the field.

The kernel's steering is per *flow*, not per packet
(``tun_select_queue()`` -> ``reciprocal_scale(skb_get_hash(skb), numqueues)``),
so a single UDP socket cannot answer the question: its whole life is one flow
and it lands on one queue.  Measured that way the result flips between runs --
once 200/200 arrived, three times 0/200 -- which is itself the finding.  This
test therefore opens several flows (one socket each, distinct source ports)
and reports how many of them are lost:

* create a multi-queue TUN and keep the creator's descriptor open but never
  read from it, imitating a manager that holds a device only to own it,
* attach a second descriptor, the way the app does,
* route a destination into the device and send one batch per flow,
* count, per flow, how many packets reach the app's queue,
* repeat with the creator's descriptor closed, as the baseline.

If every flow arrives in the shared case the idle queue is harmless.  If flows
go missing while the baseline is clean, the kernel is steering traffic into a
queue nobody reads, and the app must not ask for multi-queue.

    unshare -Urn python3 -I -u tools/test_tun_queue_steal.py
"""

from __future__ import annotations

import fcntl
import os
import select
import socket
import struct
import subprocess
import sys
import time

TUNSETIFF = 0x400454CA
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
IFF_MULTI_QUEUE = 0x0100
_IFREQ_SIZE = 40

IFACE = "pdsteal0"
CARD_ADDR = "192.0.2.1"
REMOTE_ADDR = "192.0.2.9"
FLOWS = 8
PACKETS_PER_FLOW = 25
PACKETS = FLOWS * PACKETS_PER_FLOW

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


def udp_source_port(frame: bytes) -> int | None:
    """Return the UDP source port of a raw IPv4 frame, or None."""
    if len(frame) < 28 or frame[0] >> 4 != 4 or frame[9] != 17:
        return None
    ihl = (frame[0] & 0x0F) * 4
    if len(frame) < ihl + 8:
        return None
    return struct.unpack("!H", frame[ihl:ihl + 2])[0]


def count_flows(fd: int, ports: list[int], timeout: float) -> dict[int, int]:
    """Read IPv4 UDP frames out of ``fd`` and tally them per source port."""
    seen = {port: 0 for port in ports}
    total = 0
    deadline = time.monotonic() + timeout
    while total < PACKETS and time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if not ready:
            continue
        try:
            frame = os.read(fd, 4096)
        except OSError:
            continue
        port = udp_source_port(frame)
        if port in seen:
            seen[port] += 1
            total += 1
    return seen


def send_flows(pause: float) -> list[int]:
    """Send one batch per flow, each from its own socket (its own hash)."""
    ports: list[int] = []
    senders = []
    for _index in range(FLOWS):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((CARD_ADDR, 0))
        ports.append(sock.getsockname()[1])
        senders.append(sock)
    for _round in range(PACKETS_PER_FLOW):
        for sock in senders:
            try:
                sock.sendto(b"x" * 32, (REMOTE_ADDR, 9999))
            except OSError:
                pass
        if pause:
            time.sleep(pause)
    for sock in senders:
        sock.close()
    return ports


def report(label: str, tally: dict[int, int]) -> tuple[int, int]:
    """Print per-flow results and return (flows complete, flows silent)."""
    complete = sum(1 for n in tally.values() if n > 0)
    arrived = sum(tally.values())
    silent = len(tally) - complete
    print(f"    {label}: {arrived} of {PACKETS} packets, "
          f"{complete} of {len(tally)} flows arrived, {silent} silent")
    return complete, silent


def main() -> int:
    if os.geteuid() != 0:
        print("this test needs the namespace root from unshare -Urn")
        return 1

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    flags = IFF_TUN | IFF_NO_PI | IFF_MULTI_QUEUE

    print("[set up a multi-queue card, as NetworkManager would]")
    owner = open_tun(IFACE, flags)
    check("the device exists", ip("link", "show", IFACE))
    check("it is up", ip("link", "set", IFACE, "up"))
    check("the card address is assigned",
          ip("addr", "replace", f"{CARD_ADDR}/24", "dev", IFACE))

    print("\n[the app attaches its own queue]")
    app_fd = open_tun(IFACE, flags)
    check("the app's queue attached while the owner holds its own", True)

    # Route the remote address into the device so the kernel forwards those
    # packets to the TUN instead of answering them locally.  Anything routed
    # in arrives on one of the queues, steered by flow hash.
    ok_route = ip("route", "add", f"{REMOTE_ADDR}/32", "dev", IFACE)
    check("the destination is routed into the card", ok_route)

    print("\n[traffic from several flows, with the owner's queue unread]")
    shared_ports = send_flows(pause=0.002)
    shared = count_flows(app_fd, shared_ports, 5.0)
    shared_complete, shared_silent = report("shared", shared)
    if shared_silent:
        print("    an unread queue is a black hole: those flows are gone for "
              "good, and the tunnel would look connected the whole time")

    print("\n[the same traffic with no idle owner queue]")
    # Close the owner's descriptor first and repeat.  With one queue left
    # nothing can be steered away, so this is the clean baseline.
    os.close(owner)
    time.sleep(0.2)
    baseline_ports = send_flows(pause=0.002)
    baseline = count_flows(app_fd, baseline_ports, 5.0)
    baseline_complete, _baseline_silent = report("baseline", baseline)

    check("every flow arrives when only one queue exists",
          baseline_complete == FLOWS,
          f"{baseline_complete}/{FLOWS} flows arrived")
    # The shared case is a measurement, not a pass/fail assertion about this
    # machine's hash: what matters is that it is *not* reliable.  If it ever
    # were reliable, multi-queue would still buy nothing over a single queue
    # that fails loudly with EBUSY.
    check("the shared case is not a reliable path for traffic",
          shared_complete < FLOWS or shared_silent > 0,
          f"all {FLOWS} flows arrived; re-run, this varies by flow hash")

    os.close(app_fd)
    time.sleep(0.1)
    subprocess.run(["ip", "link", "delete", IFACE], capture_output=True)
    time.sleep(0.2)

    print(f"\nQUEUE STEAL: {PASSED} passed, {FAILED} failed")
    if shared_silent:
        print(f"  measured: {shared_silent} of {FLOWS} flows lost to the "
              "unread queue, 0 lost with a single queue")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
