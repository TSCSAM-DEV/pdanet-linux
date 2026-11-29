#!/usr/bin/env python3
"""Prove that pdanet-ping measures what it claims, without any network.

The tool under test is ``tools/tcping.py``.  It is checked in-process against
a listening socket on the loopback interface, so nothing leaves the machine
and no privileges are needed:

    python3 -I tools/test_tcping.py

Three behaviours matter and each one has a way to be silently wrong:

* a listening port must be reported as a reply, with a plausible time;
* a closed port must also be reported as a reply -- "refused" rather than
  "loss" is the whole reason this tool exists, since a refused connection
  proves the host is reachable;
* an address that answers nothing must be reported as a loss and must make
  the tool exit non-zero, or a broken tunnel would look fine.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import socket
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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


def load():
    """Import tools/tcping.py by path, since it is not an importable module."""
    path = os.path.join(ROOT, "tools", "tcping.py")
    spec = importlib.util.spec_from_file_location("tcping_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def listener() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock, sock.getsockname()[1]


def closed_port() -> int:
    """A port with nothing listening: bind, read the number, release it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def run_tool(module, argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.main(["pdanet-ping", *argv])
    return code, buffer.getvalue()


def main() -> int:
    module = load()

    print("\n[a resolved address is used as-is]")
    check("a literal passes through", module.resolve("127.0.0.1") == "127.0.0.1")

    print("\n[a listening port answers]")
    sock, port = listener()
    try:
        code, output = run_tool(module, ["127.0.0.1", str(port), "-c", "2",
                                         "-i", "0", "-W", "2"])
        check("exit status is zero", code == 0, str(code))
        check("two replies were printed", output.count("reply from") == 2, output)
        check("the statistics line is present",
              "2 probes transmitted, 2 answered" in output, output)
        check("a round-trip time is reported", "rtt min/avg/max" in output, output)
    finally:
        sock.close()

    print("\n[a closed port still counts as a host that answered]")
    port = closed_port()
    code, output = run_tool(module, ["127.0.0.1", str(port), "-c", "1",
                                     "-i", "0", "-W", "2"])
    check("exit status is zero", code == 0, str(code))
    check("the refusal is reported as a reply", "reply from" in output, output)
    check("the refusal says the host is up",
          "connection refused, host is up" in output, output)

    print("\n[an HTTP reply proves the far end serves]")
    sock, port = listener()

    def serve() -> None:
        try:
            connection, _ = sock.accept()
            connection.recv(512)
            connection.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            connection.close()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        code, output = run_tool(module, ["127.0.0.1", str(port), "-c", "1",
                                         "-i", "0", "-W", "2", "--http"])
        check("an HTTP reply is accepted", code == 0, output)
        check("it is reported as a reply", "reply from" in output, output)
    finally:
        sock.close()
        thread.join(timeout=2)

    print("\n[a fake-IP answer is refused instead of probed]")
    real = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 ("198.18.4.7", 0))]

    socket.getaddrinfo = fake_getaddrinfo  # type: ignore[assignment]
    try:
        try:
            module.resolve("example.com")
        except SystemExit as exc:
            message = str(exc)
        else:
            message = ""
        check("it refuses the placeholder", "fake-IP" in message, message)
    finally:
        socket.getaddrinfo = real  # type: ignore[assignment]

    print("\n[nothing answering is a loss and a non-zero exit]")
    # 203.0.113.1 is TEST-NET-3: routed nowhere, so the connection cannot be
    # answered by anything on this machine.
    code, output = run_tool(module, ["203.0.113.1", "9", "-c", "1",
                                     "-i", "0", "-W", "1"])
    check("exit status is non-zero", code == 1, str(code))
    check("the loss is reported", "100% loss" in output, output)
    check("it points at the diagnostic",
          "pdanet-diagnose" in output, output)

    print(f"\nTCPING: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
