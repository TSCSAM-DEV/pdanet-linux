#!/usr/bin/env python3
"""A ``ping`` that works over a TCP-only link.

``ping`` cannot work through PdaNet, and no routing change can make it work:
the phone's protocol carries TCP streams and nothing else.  ``CMD_OPEN``
carries one IPv4 address and one port, and the app on the phone answers by
opening an ordinary ``java.net.Socket``.  There is no ICMP command, no raw
socket, and no reply path for an echo request.  UDP and ICMP exist only in
the app's raw-IP mode (``CMD_RAW_IP``, ``HELLO_VARIANT_2``), which switches
the whole link into a different protocol that this client never requests.

So the thing a user actually wants from ``ping`` -- "is the far end there,
and how far away is it" -- has to be asked in the one language the link
speaks.  This tool does that: it opens a TCP connection, measures how long
the handshake takes, and reports it in the shape ``ping`` uses.

    pdanet-ping example.com              # port 443, the usual case
    pdanet-ping 1.1.1.1 80               # an explicit port
    pdanet-ping -c 5 example.com         # five probes instead of four
    pdanet-ping --http example.com       # prove that TLS or HTTP answers

Each probe opens and immediately closes a connection, which is exactly what
``ping`` does with an echo request: no payload is sent unless ``--http`` is
asked for.  A refused connection still proves reachability, so it is reported
as ``refused`` rather than as a loss -- that distinction is the whole reason
this tool exists.

Exit status mirrors ``ping``: 0 when at least one probe answered, 1 when
none did, 2 for a usage error.
"""

from __future__ import annotations

import argparse
import errno
import socket
import statistics
import sys
import time

#: Ports tried when the user names none.  443 first because every network
#: that filters anything filters 80 more aggressively than 443.
DEFAULT_PORTS = (443, 80)

#: Matches the default of the ``ping`` everyone already knows.
DEFAULT_COUNT = 4


def resolve(host: str) -> str:
    """Return a dialable address for ``host``, refusing fake-IP placeholders.

    A literal address is used as-is.  A name is resolved with the desktop's
    resolver, but an answer inside a fake-IP pool is rejected: those addresses
    belong to a local proxy's DNS, and the phone cannot dial them.  Reporting
    that clearly is better than opening a socket that cannot work.

    Deliberately does **not** import the PdaNet package.  This tool must stay
    usable when the card is down or the package is half-installed, which is
    exactly when someone reaches for it.
    """
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass

    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET)
    except socket.gaierror as exc:
        raise SystemExit(f"pdanet-ping: cannot resolve {host}: {exc}") from exc

    addresses = [info[4][0] for info in infos]
    if not addresses:
        raise SystemExit(f"pdanet-ping: {host} resolved to nothing")

    # 198.18.0.0/15 is what xray, sing-box, clash and mihomo hand out, and
    # also what the tunnel's own mapdns placeholder uses.  Only the latter is
    # dialable, and this tool cannot tell them apart from here, so say so
    # instead of silently probing an address that means "a name" elsewhere.
    for address in addresses:
        parts = [int(part) for part in address.split(".")]
        if parts[0] == 198 and 18 <= parts[1] <= 19:
            raise SystemExit(
                f"pdanet-ping: {host} resolved to {address}, inside the "
                "fake-IP range. Either a local DNS proxy (xray, sing-box, "
                "clash) is answering, or the tunnel's mapdns placeholder is "
                "and the card is not carrying traffic. Run pdanet-diagnose."
            )
    return addresses[0]


def probe(address: str, port: int, timeout: float, http: bool) -> tuple[str, float]:
    """One connection attempt.

    Returns ``(outcome, seconds)`` where outcome is ``"ok"``, ``"refused"``,
    or a short error word.  ``refused`` counts as a success: the far end
    answered, it just does not listen on that port, which is what a firewall
    in front of a live host looks like too.
    """
    started = time.monotonic()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((address, port))
        elapsed = time.monotonic() - started
        if http:
            request = (
                f"HEAD / HTTP/1.0\r\nHost: {address}\r\n"
                "User-Agent: pdanet-ping\r\n\r\n"
            )
            sock.sendall(request.encode("ascii"))
            sock.settimeout(timeout)
            reply = sock.recv(16)
            if not reply:
                return "empty", elapsed
            if not reply.startswith(b"HTTP/"):
                return "not-http", elapsed
        return "ok", elapsed
    except socket.timeout:
        return "timeout", time.monotonic() - started
    except OSError as exc:
        elapsed = time.monotonic() - started
        if exc.errno == errno.ECONNREFUSED:
            return "refused", elapsed
        if exc.errno == errno.ENETUNREACH:
            return "unreachable", elapsed
        if exc.errno == errno.EHOSTUNREACH:
            return "no-route", elapsed
        return (exc.strerror or "error").split()[0].lower(), elapsed
    finally:
        try:
            sock.close()
        except OSError:
            pass


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pdanet-ping",
        description=(
            "Measure reachability over TCP, because the phone's protocol "
            "carries TCP and nothing else. ICMP (real ping) cannot work."
        ),
    )
    parser.add_argument("host", help="a name or a literal IPv4 address")
    parser.add_argument(
        "port", nargs="?", type=int, default=None,
        help=f"port to connect to (default: try {DEFAULT_PORTS})",
    )
    parser.add_argument(
        "-c", "--count", type=int, default=DEFAULT_COUNT,
        help=f"number of probes (default {DEFAULT_COUNT})",
    )
    parser.add_argument(
        "-i", "--interval", type=float, default=1.0,
        help="seconds between probes (default 1)",
    )
    parser.add_argument(
        "-W", "--timeout", type=float, default=5.0,
        help="seconds to wait for one probe (default 5)",
    )
    parser.add_argument(
        "--http", action="store_true",
        help="also send a HEAD request, proving TLS/HTTP answers",
    )
    args = parser.parse_args(argv[1:])

    if args.count < 1:
        parser.error("--count must be at least 1")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")

    address = resolve(args.host)
    ports = (args.port,) if args.port else DEFAULT_PORTS

    print(f"TCP-PING {args.host} ({address}) port {', '.join(map(str, ports))}")
    print()

    answered = 0
    timings: list[float] = []
    port = ports[0]

    for sequence in range(1, args.count + 1):
        # Pick the first port that has ever answered, and stay on it: mixed
        # ports would mix unrelated latencies into one average.
        outcome, elapsed = probe(address, port, args.timeout, args.http)
        if outcome in ("refused", "not-http", "empty") and args.port is None:
            for alternative in ports[1:]:
                other, other_elapsed = probe(
                    address, alternative, args.timeout, args.http
                )
                if other not in ("refused", "timeout", "unreachable", "no-route"):
                    port, outcome, elapsed = alternative, other, other_elapsed
                    break
        if outcome in ("ok", "refused"):
            answered += 1
            timings.append(elapsed * 1000.0)
            millis = elapsed * 1000.0
            detail = "" if outcome == "ok" else " (connection refused, host is up)"
            print(
                f"reply from {address}:{port} tcp_seq={sequence} "
                f"time={millis:.1f} ms{detail}"
            )
        else:
            print(f"no reply from {address}:{port} tcp_seq={sequence} ({outcome})")
        if sequence < args.count:
            time.sleep(max(0.0, args.interval - elapsed))

    print()
    print(f"--- {args.host} tcp-ping statistics ---")
    print(
        f"{args.count} probes transmitted, {answered} answered, "
        f"{100 * (args.count - answered) // args.count}% loss"
    )
    if timings:
        print(
            f"rtt min/avg/max = {min(timings):.1f}/"
            f"{statistics.fmean(timings):.1f}/{max(timings):.1f} ms"
        )

    if not answered:
        print()
        print("Nothing answered. This is a TCP failure, so it is a real one:")
        print("  pdanet-diagnose        # which layer is broken")
        print("  ~/.cache/pdanet-linux/tunnel.log   # what the tunnel did")
        return 1

    if not args.http:
        print()
        print("A TCP handshake completed, which is what 'there is internet'")
        print("means on this link. Real ping cannot work over PdaNet: the")
        print("phone's protocol has no ICMP channel.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)
