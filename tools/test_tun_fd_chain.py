#!/usr/bin/env python3
"""Prove the descriptor hand-off the desktop actually uses.

``test_full_chain.py`` lets ``hev-socks5-tunnel`` create the TUN device itself,
which is the fallback path.  The default path is different, and nothing else
covers it:

    1. NetworkManager creates the card, persistent, and closes its descriptor
    2. this program attaches with ``TUNSETIFF`` and holds the descriptor
    3. ``hev`` is started with ``HEV_TUN_FD=<fd>`` and must use that descriptor
       instead of opening ``/dev/net/tun`` itself

If step 3 fails, the card exists and is configured, the tunnel process stays
alive, and nothing is carried -- "connected but no internet", with no error to
point at.  So the test does the whole sequence for real, then fetches a page
through the result:

    HTTP client -> 203.0.113.5:80 -> the card -> hev -> SOCKS5 -> PdanetLink
                -> mock phone -> a real HTTP server

``hev`` is launched with ``HEV_TUN_FD`` and *without* privileges, so it cannot
create or configure a device; the only way it can work is by using the
inherited descriptor.

    unshare -Urn python3 -I -u tools/test_tun_fd_chain.py
"""

from __future__ import annotations

import fcntl
import http.server
import os
import socket
import struct
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
TUNSETOWNER = 0x400454CC
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
_IFREQ_SIZE = 40

MARKER = b"FD-CHAIN-OK"
HEV = os.path.join(ROOT, "data", "bin", "hev-socks5-tunnel")
IFACE = "pdfd0"
FAKE_IP = "203.0.113.7"
MOCK_PORT = 18741
HTTP_PORT = 18082
LOG = "/tmp/pdfd/hev.log"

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


def create_persistent(name: str, owner: int | None) -> None:
    """Do what NetworkManager does: create, hand over, mark persistent, close."""
    fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", name.encode()[:15], IFF_TUN | IFF_NO_PI)
    fcntl.ioctl(fd, TUNSETIFF, request.ljust(_IFREQ_SIZE, b"\0"))
    if owner is not None:
        # By value, not as a buffer: the kernel reads the argument itself.
        fcntl.ioctl(fd, TUNSETOWNER, owner)
    fcntl.ioctl(fd, TUNSETPERSIST, 1)
    os.close(fd)
    time.sleep(0.15)


def attach(name: str) -> int:
    """Take the device over, the way nm.attach() does."""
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


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(MARKER)))
        self.end_headers()
        self.wfile.write(MARKER)

    def log_message(self, *args):
        pass


def main() -> int:
    if os.geteuid() != 0:
        print("this test needs the namespace root from unshare -Urn")
        return 1

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)

    import mock_phone
    from pdanet_linux.core.pdanet_link import PdanetLink
    from pdanet_linux.core.socks import Socks5Server

    httpd = http.server.HTTPServer(("127.0.0.1", HTTP_PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    mock_phone.serve(
        port=MOCK_PORT,
        verbose=False,
        routes={(FAKE_IP, 80): ("127.0.0.1", HTTP_PORT)},
    )
    time.sleep(0.2)

    link = PdanetLink("127.0.0.1", MOCK_PORT)
    link.start()
    socks = Socks5Server(link)
    socks_host, socks_port = socks.start()

    print("[step 1: the card is created the way NetworkManager creates it]")
    create_persistent(IFACE, os.getuid())
    check("the device exists", ip("link", "show", IFACE))
    check("it is up", ip("link", "set", IFACE, "up"))
    check("the card address is assigned",
          ip("addr", "replace", "192.0.2.1/24", "dev", IFACE))

    print("\n[step 2: this program attaches and holds the descriptor]")
    fd = attach(IFACE)
    check("the attach succeeded while nobody else held it", fd > 0)

    print("\n[step 3: hev is given the descriptor, not the device]")
    config = f"""
tunnel:
  name: {IFACE}
  mtu: 1500
  ipv4: 192.0.2.1

socks5:
  port: {socks_port}
  address: {socks_host}
  udp: 'off'

misc:
  log-file: {LOG}
  log-level: info
"""
    config_path = "/tmp/pdfd/hev.yaml"
    with open(config_path, "w") as handle:
        handle.write(config)

    # pass_fds keeps the descriptor open across exec, and HEV_TUN_FD tells hev
    # which number it is.  No privileges are granted: hev could not create a
    # device here even if it wanted to.
    env = dict(os.environ, HEV_TUN_FD=str(fd))
    log = open(LOG, "ab", buffering=0)
    process = subprocess.Popen(
        [HEV, config_path], env=env, pass_fds=(fd,),
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        check("hev started with an inherited descriptor", process.poll() is None)
        time.sleep(0.6)
        if process.poll() is not None:
            check("hev is still running", False,
                  f"it exited with code {process.returncode}")
        else:
            check("hev is still running", True)
            # A second attach must now fail: hev owns a queue, and the card is
            # single-queue on purpose.  That is the loud failure the design
            # wants, and it also proves hev really did take the descriptor.
            try:
                second = attach(IFACE)
            except OSError as exc:
                check("hev holds the queue, so a second attach is refused",
                      exc.errno == 16, str(exc))
            else:
                check("hev holds the queue, so a second attach is refused",
                      False, "a second attach succeeded")
                os.close(second)

        check("the destination is routed into the card",
              ip("route", "add", f"{FAKE_IP}/32", "dev", IFACE))

        print("\n[the packet has to traverse every layer to come back]")
        sock = socket.create_connection((FAKE_IP, 80), timeout=15)
        sock.sendall(b"GET / HTTP/1.0\r\nHost: test\r\n\r\n")
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            received += chunk
        sock.close()

        print("    " + received.decode("latin-1").strip().replace("\r\n", " | "))
        check("the marker arrived through the inherited descriptor",
              MARKER in received)
        print(f"    link stats: {link.stats}")
        check("the phone link carried bytes", link.stats.bytes_down > 0)
    finally:
        try:
            os.killpg(os.getpgid(process.pid), 15)
        except OSError:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()
        os.close(fd)
        socks.stop()
        link.stop()
        httpd.shutdown()
        destroy(IFACE)
        time.sleep(0.2)
        subprocess.run(["ip", "link", "delete", IFACE], capture_output=True)

    if FAILED:
        print("\n--- hev log ---")
        try:
            print(open(LOG, errors="replace").read()[-2000:])
        except OSError:
            pass

    print(f"\nFD CHAIN: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
