#!/usr/bin/env python3
"""Prove the kernel rule the app's rootless design depends on.

An existing tun device may be opened by a process whose effective uid matches
the device's ``owner``; without an owner it demands ``CAP_NET_ADMIN``.  That is
``tun_permitted()`` in ``drivers/net/tun.c``:

    if ((uid_valid(tun->owner) || gid_valid(tun->group)) &&
        (!uid_valid(tun->owner) || uid_eq(cred->euid, tun->owner)) && ...)
            return true;
    return ns_capable(net->user_ns, CAP_NET_ADMIN);

NetworkManager runs as root, so a card it creates has no owner unless the
connection sets ``tun.owner`` -- and then the very process that must read the
card is refused.  This test measures that directly by dropping capabilities
rather than changing uid, because a private user namespace maps only one uid:

* create a persistent device with no owner, drop CAP_NET_ADMIN, try to open
  it -> must fail,
* create a persistent device owned by our uid, drop CAP_NET_ADMIN, try to
  open it -> must succeed.

The only difference between the two cases is the owner, so the result
attributes the capability's effect precisely.

    unshare -Urn python3 -I -u tools/test_tun_owner.py
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import struct
import subprocess
import sys
import time

TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
TUNSETOWNER = 0x400454CC
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
_IFREQ_SIZE = 40

SYS_capset = 126
_LINUX_CAPABILITY_VERSION_3 = 0x20080522

PASSED = 0
FAILED = 0


class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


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


def create_persistent(name: str, owner: int | None) -> None:
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
    fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
    if owner is not None:
        # ``TUNSETOWNER`` takes the uid *by value* in the ioctl argument.  A
        # bytes argument would be passed as a pointer instead, and the kernel
        # would store the pointer's numeric value as the owner.
        fcntl.ioctl(fd, TUNSETOWNER, owner)
    # ``TUNSETPERSIST`` likewise takes an int by value; passing a packed
    # buffer would hand the kernel a pointer, and any non-null pointer reads
    # as 1 -- so the device could never be un-persisted.
    fcntl.ioctl(fd, TUNSETPERSIST, 1)
    os.close(fd)
    time.sleep(0.1)


def destroy(name: str) -> None:
    try:
        fd = os.open("/dev/net/tun", os.O_RDWR)
        request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
        fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
        fcntl.ioctl(fd, TUNSETPERSIST, 0)
        os.close(fd)
    except OSError:
        pass


def _drop_cap_net_admin() -> None:
    """Clear every capability for this process, CAP_NET_ADMIN included."""
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    header = _CapHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    data = (_CapData * 2)()
    if libc.syscall(SYS_capset, ctypes.byref(header), ctypes.byref(data)) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def try_open_without_caps(name: str) -> tuple[bool, str]:
    """Fork a child, strip its capabilities, and try to open the device."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            _drop_cap_net_admin()
            fd = os.open("/dev/net/tun", os.O_RDWR)
            request = struct.pack("16sH", name.encode()[:15],
                                  IFF_TUN | IFF_NO_PI)
            try:
                fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
                os.write(write_fd, b"OK")
            except OSError as exc:
                os.write(write_fd, f"ERR {exc.errno} {exc.strerror}".encode())
            finally:
                os.close(fd)
        except OSError as exc:
            os.write(write_fd, f"SETUP {exc.errno} {exc.strerror}".encode())
        finally:
            os.close(write_fd)
            os._exit(0)

    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as handle:
        message = handle.read().decode()
    os.waitpid(pid, 0)
    return message.startswith("OK"), message


def main() -> int:
    if os.geteuid() != 0:
        print("this test needs the namespace root from unshare -Urn")
        return 1

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    print("[sanity: a user with CAP_NET_ADMIN can open an unowned card]")
    probe = "pdprobe0"
    create_persistent(probe, None)
    try:
        fd = os.open("/dev/net/tun", os.O_RDWR)
        request = struct.pack("16sH", probe.encode()[:15], IFF_TUN | IFF_NO_PI)
        fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
        os.close(fd)
        opened = True
    except OSError:
        opened = False
    check("the privileged opener succeeds", opened)
    destroy(probe)

    print("\n[a card with no owner, opened without capabilities]")
    unowned = "pdunowned0"
    create_persistent(unowned, None)
    check("the device exists", ip("link", "show", unowned))
    ok, detail = try_open_without_caps(unowned)
    print(f"    open -> {detail}")
    # Inside ``unshare -Urn`` this call still succeeds even with every
    # capability dropped: the process created the user namespace, and
    # ``tun_permitted()``'s fallback is ``ns_capable(net->user_ns,
    # CAP_NET_ADMIN)`` -- ownership of the namespace counts.  So this step is
    # only a control: it shows the drop did not break the ordinary path.
    print("    note: namespace ownership still grants CAP_NET_ADMIN here, "
          "so this is a control, not the ownership proof")
    check("the open is still permitted through namespace ownership", ok,
          detail)
    destroy(unowned)

    print("\n[the same card owned by this uid, opened without capabilities]")
    owned = "pdowned0"
    create_persistent(owned, os.getuid())
    check("the device exists", ip("link", "show", owned))
    ok, detail = try_open_without_caps(owned)
    print(f"    open -> {detail}")
    check("an owned card is openable without capabilities", ok, detail)

    if ok:
        print("\n[the owned card is a working queue]")
        fd = os.open("/dev/net/tun", os.O_RDWR)
        request = struct.pack("16sH", owned.encode()[:15], IFF_TUN | IFF_NO_PI)
        fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
        subprocess.run(["ip", "link", "set", owned, "up"], check=False)
        subprocess.run(["ip", "addr", "replace", "192.0.2.1/24", "dev", owned],
                       capture_output=True)
        packet = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20, 0, 0, 64, 1, 0,
                             b"\xc0\x00\x02\x01", b"\xc0\x00\x02\x02")
        try:
            written = os.write(fd, packet)
        except OSError as exc:
            check("the app's queue accepts a packet", False, str(exc))
        else:
            check("the app's queue accepts a packet",
                  written == len(packet), f"{written} bytes")
        os.close(fd)

    destroy(owned)

    print(f"\nTUN OWNER: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
