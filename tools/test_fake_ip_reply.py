#!/usr/bin/env python3
"""A name that resolves only to a fake-IP placeholder must be answered, not crashed on.

What the user's terminal showed on 2026-11-28, three times a minute while
the link was working:

    Exception in thread socks5-client:
      ...
    LinkError: signaler-pa.clients6.google.com resolved to 198.18.0.1, a
    fake-IP placeholder from a local DNS proxy. ...

A desktop that runs a fake-IP proxy (xray, sing-box, clash, mihomo) answers
every name with a placeholder out of 198.18.0.0/15.  The phone cannot dial
those, so the program is right to refuse them.  What was wrong is what
happened next: ``LinkError`` was not caught in the client handler, so it
escaped the thread.  The client got no reply and waited for one, the failure
was never counted, and Python printed the traceback.

This feeds the relay exactly such a name and checks the three things: a
reply arrives, the reply says the host is unreachable (so a browser does not
retry it at once), the failure is counted, and nothing reaches the thread's
error hook.

    unshare -Urn python3 -B tools/test_fake_ip_reply.py
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mock_phone  # noqa: E402
import pdanet_linux.core.pdanet_link as link_module  # noqa: E402
from pdanet_linux.core.pdanet_link import PdanetLink  # noqa: E402
from pdanet_linux.core.socks import (  # noqa: E402
    REP_GENERAL_FAILURE,
    REP_HOST_UNREACHABLE,
    SOCKS_VERSION,
    Socks5Server,
)

MOCK_PORT = 18739
NAME = "signaler-pa.clients6.google.com"
PLACEHOLDER = "198.18.0.1"


def check(name: str, ok: bool, detail: str = "") -> int:
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if detail else ""))
    return 0 if ok else 1


def socks_connect(host: str, port: int, target: str) -> int | None:
    """Do a SOCKS5 CONNECT by hand and return the reply code, or None."""
    sock = socket.create_connection((host, port), timeout=5.0)
    sock.settimeout(5.0)
    try:
        sock.sendall(bytes([SOCKS_VERSION, 1, 0x00]))
        if sock.recv(2) != bytes([SOCKS_VERSION, 0x00]):
            return None
        raw = target.encode()
        sock.sendall(bytes([SOCKS_VERSION, 1, 0x00, 0x03, len(raw)]) + raw
                     + port.to_bytes(2, "big"))
        reply = sock.recv(10)
        return reply[1] if len(reply) >= 2 else None
    finally:
        sock.close()


def main() -> int:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    # The desktop's resolver answers with a placeholder, as a fake-IP proxy does.
    link_module._desktop_lookup = lambda host: [PLACEHOLDER]
    # The tunnel's own resolver has nothing to say for this name either.
    link_module.TunnelResolver.resolve = lambda self, name: (_ for _ in ()).throw(
        link_module.DnsError("no answer through the tunnel")
    )

    escaped: list[object] = []
    original_hook = threading.excepthook

    def hook(args: threading.ExceptHookArgs) -> None:
        escaped.append(args.exc_value)

    threading.excepthook = hook

    mock_phone.serve(port=MOCK_PORT, verbose=False)
    time.sleep(0.3)
    link = PdanetLink("127.0.0.1", MOCK_PORT)
    link.start()
    socks = Socks5Server(link)
    host, port = socks.start()

    failures = 0
    before = socks.stats.failures
    started = time.monotonic()
    code = socks_connect(host, port, NAME)
    took = time.monotonic() - started
    time.sleep(0.2)
    threading.excepthook = original_hook

    print(f"a name the desktop resolves only to {PLACEHOLDER}:")
    failures += check("the client got a reply", code is not None, f"{took:.2f} s")
    failures += check("the reply says the host is unreachable",
                      code == REP_HOST_UNREACHABLE, f"reply code {code}")
    failures += check("not a general failure, which makes browsers retry",
                      code != REP_GENERAL_FAILURE)
    failures += check("the failure was counted", socks.stats.failures == before + 1,
                      f"{socks.stats.failures - before} counted")
    failures += check("nothing reached the thread's error hook", not escaped,
                      f"{len(escaped)} exception(s)")

    socks.stop()
    link.stop()
    print("PASSED" if not failures else "FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
