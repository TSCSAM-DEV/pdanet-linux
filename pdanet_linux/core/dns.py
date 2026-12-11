"""Name resolution for destinations the phone will dial.

``CMD_OPEN`` carries a four-byte address, not a name, so every hostname has to
be resolved before it goes on the wire.  The obvious place is the desktop's
own resolver -- and that is exactly what breaks on a machine running a fake-IP
DNS proxy.

xray, sing-box, clash and mihomo all answer every query with a placeholder out
of ``198.18.0.0/15`` and turn that placeholder back into a connection inside
the proxy.  A placeholder is meaningless to the phone: it names no destination
on the internet, so the phone cannot connect to it.  The failure is quiet --
the tunnel log shows a connection attempt, the app sees an early close, and
nothing anywhere says "wrong address".  On the machine this was found on, the
desktop resolver answered ``www.example.com -> 198.19.99.7``.

The fix is to ask a resolver *through the phone's own link*, over DNS-over-TCP
(RFC 7766).  The answer then comes from the same network the phone will dial
from, which is also more correct than the desktop's view: a CDN should hand
the phone an address near the phone.

The desktop resolver is still used as a last resort, but an answer from a
fake-IP block is rejected rather than handed to the phone.
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import time

#: Addresses that fake-IP DNS proxies hand out.  Keeping this here rather than
#: in :mod:`.tun` lets the link use it without importing the card machinery;
#: ``tun`` re-exports it for the range checks.
FAKE_IP_NETWORKS = ("198.18.0.0/15",)

#: Used first for DNS-over-TCP through the phone.
DEFAULT_DNS_SERVER = "1.1.1.1"
DEFAULT_DNS_PORT = 53

_TYPE_A = 1
_CLASS_IN = 1

#: Answers are kept this long before being asked again.  The phone link is fast
#: but a DNS round trip is still a round trip, and a page load asks for the
#: same handful of names repeatedly.
DEFAULT_TTL = 300.0

#: Upper bound on cached names, so a long session cannot grow without limit.
_MAX_CACHE = 512


class DnsError(RuntimeError):
    """Raised when a name cannot be turned into an address the phone can use."""


def is_fake_ip(address: str) -> bool:
    """True when ``address`` is a fake-IP placeholder rather than a destination."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in ipaddress.IPv4Network(net) for net in FAKE_IP_NETWORKS)


def build_a_query(name: str, ident: int = 0) -> bytes:
    """Build a standard recursive query for an A record."""
    labels = [part for part in name.split(".") if part]
    if not labels:
        raise DnsError(f"not a hostname: {name!r}")
    encoded = b""
    for label in labels:
        raw = label.encode("idna")
        if len(raw) > 63:
            raise DnsError(f"label too long in {name!r}")
        encoded += bytes([len(raw)]) + raw
    encoded += b"\x00"
    header = struct.pack("!HHHHHH", ident & 0xFFFF, 0x0100, 1, 0, 0, 0)
    return header + encoded + struct.pack("!HH", _TYPE_A, _CLASS_IN)


def parse_first_a(packet: bytes) -> str | None:
    """Return the first A record in a DNS message, or ``None``.

    Compression pointers, the question section, and answer types other than A
    are all skipped properly: a resolver is free to answer with a CNAME chain,
    and treating the first record as the address would then read the wrong
    field.
    """
    if len(packet) < 12:
        return None
    _ident, _flags, qdcount, ancount = struct.unpack("!HHHH", packet[:8])
    if ancount == 0:
        return None

    offset = 12
    for _ in range(qdcount):
        offset = _skip_name(packet, offset)
        if offset is None or offset + 4 > len(packet):
            return None
        offset += 4  # QTYPE + QCLASS

    for _ in range(ancount):
        offset = _skip_name(packet, offset)
        if offset is None or offset + 10 > len(packet):
            return None
        rtype, _rclass, _ttl, rdlen = struct.unpack(
            "!HHIH", packet[offset:offset + 10]
        )
        offset += 10
        if offset + rdlen > len(packet):
            return None
        if rtype == _TYPE_A and rdlen == 4:
            return socket.inet_ntoa(packet[offset:offset + 4])
        offset += rdlen
    return None


def _skip_name(packet: bytes, offset: int) -> int | None:
    """Step over a possibly-compressed name and return the next offset."""
    while offset < len(packet):
        length = packet[offset]
        if length == 0:
            return offset + 1
        if length & 0xC0 == 0xC0:
            # A pointer is two bytes and always ends the name.
            return offset + 2 if offset + 1 < len(packet) else None
        if length > 63:
            return None
        offset += 1 + length
    return None


def candidate_servers(primary: str = DEFAULT_DNS_SERVER) -> list[str]:
    """Resolvers to try through the tunnel, best first.

    ``1.1.1.1`` is the default because it answers quickly and is widely
    reachable, but a network that blocks it is common enough that the machine's
    own configured nameservers are tried afterwards.  Loopback entries are
    skipped: ``127.0.0.53`` is systemd-resolved on *this* machine, and asking
    the phone to connect there would reach the phone's own loopback.
    """
    servers = [primary] if primary else []
    try:
        with open("/etc/resolv.conf", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.split()
                if len(fields) < 2 or fields[0] != "nameserver":
                    continue
                address = fields[1]
                if not _is_routable_ipv4(address) or address in servers:
                    continue
                servers.append(address)
    except OSError:
        pass
    return servers


def _is_routable_ipv4(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified)


class TunnelResolver:
    """Resolve names by asking a DNS server over the phone's link.

    The resolver borrows the link's byte-stream API: it opens an ordinary
    stream to the resolver's address, writes the length-prefixed query, and
    reads the answer back.  Nothing here knows how the phone frames anything,
    which keeps the protocol code in one place.
    """

    def __init__(
        self,
        link,
        *,
        servers: list[str] | None = None,
        port: int = DEFAULT_DNS_PORT,
        timeout: float = 8.0,
        ttl: float = DEFAULT_TTL,
    ) -> None:
        self.link = link
        self.servers = servers if servers is not None else candidate_servers()
        self.port = port
        self.timeout = timeout
        self.ttl = ttl
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._ident = int(time.time()) & 0x7FFF

    # -- public -----------------------------------------------------------

    def resolve(self, name: str) -> str:
        """Return an address for ``name`` that the phone can dial."""
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(name)
            if hit is not None and hit[1] > now:
                return hit[0]

        failures: list[str] = []
        for server in self.servers:
            try:
                address = self._ask(name, server)
            except (DnsError, OSError) as exc:
                failures.append(f"{server}: {exc}")
                continue
            with self._lock:
                self._cache_put(name, address, now + self.ttl)
            return address

        raise DnsError(
            f"cannot resolve {name} through the tunnel"
            + ("" if not failures else f" ({'; '.join(failures)})")
        )

    def forget(self, name: str | None = None) -> None:
        with self._lock:
            if name is None:
                self._cache.clear()
            else:
                self._cache.pop(name, None)

    def _cache_put(self, name: str, address: str, expires: float) -> None:
        """Store one answer, evicting only what is cheapest to lose.

        The cache used to be emptied wholesale once it reached ``_MAX_CACHE``,
        which on a page load asking for dozens of names threw away every
        answer still in date -- including the ones the next request would ask
        for again.  Evicting the *expired* entries first and then the oldest
        keeps the hot set.  Called with the lock held.
        """
        if len(self._cache) < _MAX_CACHE:
            self._cache[name] = (address, expires)
            return
        now = time.monotonic()
        expired = [key for key, (_addr, deadline) in self._cache.items()
                   if deadline <= now]
        if expired:
            for key in expired:
                self._cache.pop(key, None)
            self._cache[name] = (address, expires)
            return
        # Nothing has expired, so drop the entry that expires soonest: it is
        # the one whose answer is closest to being asked for again anyway.
        oldest = min(self._cache, key=lambda key: self._cache[key][1])
        self._cache.pop(oldest, None)
        self._cache[name] = (address, expires)

    # -- one query --------------------------------------------------------

    def _ask(self, name: str, server: str) -> str:
        with self._lock:
            self._ident = (self._ident + 1) & 0xFFFF
            ident = self._ident
        query = build_a_query(name, ident)
        request = struct.pack("!H", len(query)) + query

        received = bytearray()
        awaken = threading.Event()
        closed = threading.Event()

        def on_data(chunk: bytes) -> None:
            received.extend(chunk)
            awaken.set()

        def on_close(_abnormal: bool) -> None:
            closed.set()
            awaken.set()

        conn = self.link.open_stream(server, self.port, on_data, on_close)
        try:
            if not self._wait_open(conn):
                raise DnsError("the phone refused the DNS connection")
            self.link.send(conn, request)

            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                await_deadline = min(0.1, max(0.0, deadline - time.monotonic()))
                awaken.wait(await_deadline)
                awaken.clear()
                if len(received) >= 2:
                    expected = struct.unpack("!H", bytes(received[:2]))[0]
                    if len(received) >= 2 + expected:
                        packet = bytes(received[2:2 + expected])
                        self._check_rcode(packet)
                        address = parse_first_a(packet)
                        if address is None:
                            raise DnsError(f"{server} had no A record for {name}")
                        return address
                if closed.is_set():
                    break
            raise DnsError(
                "no answer in time" if not closed.is_set()
                else "the phone closed the DNS connection"
            )
        finally:
            self.link.close_stream(conn)

    def _wait_open(self, conn: int) -> bool:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            stream = self.link.stream_state(conn)
            if stream is None or stream.failed:
                return False
            if stream.opened:
                return True
            time.sleep(0.01)
        return False

    @staticmethod
    def _check_rcode(packet: bytes) -> None:
        if len(packet) < 4:
            raise DnsError("short DNS answer")
        rcode = packet[3] & 0x0F
        if rcode == 0:
            return
        names = {1: "form error", 2: "server failure", 3: "no such name",
                 4: "not implemented", 5: "refused"}
        raise DnsError(names.get(rcode, f"rcode {rcode}"))


def resolve_for_phone(host: str, resolver: TunnelResolver | None = None) -> str:
    """Turn ``host`` into an address the phone can dial.

    A literal address is returned unchanged.  Otherwise the tunnel resolver is
    asked first; the desktop resolver is only a last resort, and an answer
    from a fake-IP block is refused rather than handed to the phone -- dialling
    a placeholder is what makes a working tunnel look broken.
    """
    try:
        ipaddress.IPv4Address(host)
        return host
    except ValueError:
        pass

    if resolver is not None:
        try:
            return resolver.resolve(host)
        except (DnsError, OSError):
            pass

    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET)
    except OSError as exc:
        raise DnsError(f"cannot resolve {host}: {exc}") from exc

    fallback: str | None = None
    for info in infos:
        address = info[4][0]
        if not is_fake_ip(address):
            return address
        fallback = address
    if fallback is not None:
        raise DnsError(
            f"{host} resolved to {fallback}, which is a fake-IP placeholder "
            "handed out by a local DNS proxy -- the phone cannot connect to "
            "it. Resolution over the tunnel must have failed."
        )
    raise DnsError(f"cannot resolve {host}")
