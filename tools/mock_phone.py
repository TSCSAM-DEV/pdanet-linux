"""A stand-in for the phone, for testing without a device attached.

This implements the phone's side of the protocol exactly as
``com.pdanet.d.run()``, ``com.pdanet.a.f`` and ``com.pdanet.a.e`` do, so the
desktop's codec can be exercised without hardware:

* read a 32-byte big-endian header, then ``length`` payload bytes,
* require the first frame to be ``CMD_HELLO``,
* ``CMD_OPEN``  -> connect a real socket, reply ``EV_OPEN_OK`` (aux 0/1),
* ``CMD_DATA``  -> write to that socket,
* ``CMD_CLOSE`` -> close it,
* bytes arriving on the socket -> ``EV_DATA`` frames, little-endian.

It can also answer DNS on port 53, which is what the real phone's network does
for the desktop: the link resolves names *through the phone*, because a
desktop running a fake-IP proxy would otherwise hand the phone an address it
cannot reach.  ``dns_answers`` maps a name to the address to hand back.

Run it, point the app at ``127.0.0.1:18739``, and the whole link works.
"""

from __future__ import annotations

import socket
import struct
import sys
import threading

HEADER = 32
CMD_HELLO, CMD_OPEN, CMD_DATA, CMD_CLOSE, CMD_ACK = 15, 10, 11, 12, 22
EV_OPEN_OK, EV_DATA, EV_CLOSED = 20, 22, 23
MAX_PAYLOAD = 10240

#: The port the link asks for when it resolves a name through the phone.
DNS_PORT = 53


def build_dns_answer(query: bytes, address: str) -> bytes:
    """Answer ``query`` with an A record for ``address``.

    Only what the link's resolver needs: the question is echoed verbatim and a
    single A record is appended.  A resolver is free to add a CNAME chain, and
    the client is expected to walk it, but this mock keeps the answer minimal
    so a parsing mistake is obvious.
    """
    if len(query) < 12:
        return b""
    ident = query[:2]
    offset = 12
    while offset < len(query) and query[offset] != 0:
        offset += 1 + query[offset]
    end = offset + 5
    if end > len(query):
        return b""
    question = query[12:end]
    header = (
        ident
        + b"\x81\x80"
        + b"\x00\x01" + b"\x00\x01"
        + b"\x00\x00\x00\x00"
    )
    answer = (
        b"\xc0\x0c"
        + b"\x00\x01\x00\x01"
        + struct.pack("!I", 60)
        + b"\x00\x04"
        + socket.inet_aton(address)
    )
    return header + question + answer


def _swap16(value: int) -> int:
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


def _query_name(query: bytes) -> str:
    """Read the question name out of a DNS query."""
    if len(query) < 12:
        return ""
    labels: list[str] = []
    offset = 12
    while offset < len(query) and query[offset] != 0:
        length = query[offset]
        if length > 63:
            break
        offset += 1
        labels.append(query[offset:offset + length].decode("latin-1"))
        offset += length
    return ".".join(labels)


def _ip_to_str(value: int) -> str:
    return ".".join(str((value >> (8 * i)) & 0xFF) for i in range(4))


class Session(threading.Thread):
    def __init__(self, sock: socket.socket, verbose: bool = True,
                 routes: dict[tuple[str, int], tuple[str, int]] | None = None,
                 dns_answers: dict[str, str] | None = None,
                 dns_seen: dict[str, str] | None = None) -> None:
        super().__init__(daemon=True)
        self.sock = sock
        self.verbose = verbose
        self.routes = routes or {}
        #: Name -> address, for DNS queries the link sends through the phone.
        self.dns_answers = dns_answers or {}
        #: Name -> address actually served, shared with the caller for asserts.
        self.dns_seen = dns_seen if dns_seen is not None else {}
        self.write_lock = threading.Lock()
        self.remotes: dict[int, socket.socket] = {}
        self.seen_hello = False
        self.credit: dict[int, int] = {}
        #: Connections that carry DNS-over-TCP rather than a real socket.
        self.dns_streams: set[int] = set()
        self.dns_buffers: dict[int, bytearray] = {}
        self.bytes_in = 0
        self.bytes_out = 0

    def log(self, message: str) -> None:
        if self.verbose:
            print(f"[phone] {message}", flush=True)

    def send(self, cmd: int, aux: int = 0, conn: int = 0, seq: int = 0,
             payload: bytes = b"", *, length: int | None = None) -> None:
        """Write one event frame.

        ``length`` lets a test put a byte count in the length slot without
        sending those bytes, which is what the real phone does for its cmd-21
        acks.  The desktop must not try to read a payload for those.
        """
        field = len(payload) if length is None else length
        header = struct.pack("<8I", cmd, aux, conn, seq, field, field, 0, 0)
        with self.write_lock:
            try:
                self.sock.sendall(header + payload)
            except OSError:
                pass

    def run(self) -> None:
        try:
            while True:
                header = self._read_exactly(HEADER)
                if header is None:
                    return
                # The desktop writes with com.pdanet.b.e.b(), i.e. the
                # big-endian request layout: cmd@0 conn@4 seq@8 len@12
                # addr@16 port@20 extra@24 flags@28.
                cmd, conn, seq, length, addr, port, extra, flags = struct.unpack(
                    ">8I", header
                )
                payload = b""
                if length:
                    if length > MAX_PAYLOAD:
                        self.log(f"refusing {length}-byte payload")
                        return
                    payload = self._read_exactly(length)
                    if payload is None:
                        return
                self.log(f"<- cmd={cmd} conn={conn} len={length} extra=({addr},{port},{extra},{flags})")

                if not self.seen_hello:
                    if cmd != CMD_HELLO:
                        self.log("first frame was not HELLO, dropping")
                        return
                    self.seen_hello = True
                    build = conn
                    self.log(f"HELLO build={build} flags={flags:#x}")
                    # com.pdanet.d.run() reports progress with cmd 30.
                    self.send(30, aux=9)
                    continue

                if cmd == CMD_OPEN:
                    self._open(conn, _ip_to_str(addr), _swap16(port))
                elif cmd == CMD_DATA:
                    if conn in self.dns_streams:
                        self._feed_dns(conn, payload)
                        continue
                    remote = self.remotes.get(conn)
                    if remote is not None:
                        try:
                            remote.sendall(payload)
                            self.bytes_in += len(payload)
                        except OSError:
                            self._close(conn, abnormal=True)
                elif cmd == CMD_CLOSE:
                    if conn in self.dns_streams:
                        self.dns_streams.discard(conn)
                        self.dns_buffers.pop(conn, None)
                        self.send(EV_CLOSED, aux=0, conn=conn)
                        continue
                    self._close(conn, abnormal=False)
                elif cmd == CMD_ACK:
                    self.credit[conn] = flags
                # Anything else is ignored, as the real phone does for
                # commands its build does not know.
        finally:
            for conn in list(self.remotes):
                self._close(conn, abnormal=True)
            try:
                self.sock.close()
            except OSError:
                pass

    def _read_exactly(self, count: int) -> bytes | None:
        chunks = []
        remaining = count
        while remaining > 0:
            try:
                chunk = self.sock.recv(remaining)
            except OSError:
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _open(self, conn: int, host: str, port: int) -> None:
        # A real phone reaches the internet over its own radio, so it never
        # sees this machine's routing table.  Inside a test namespace the TUN
        # would capture the phone's own connection and loop it back, so the
        # harness can pre-map destinations onto real local endpoints.
        if port == DNS_PORT and self.dns_answers:
            # Answer DNS over this stream.  The bytes arrive as CMD_DATA
            # frames, so they are handled in the read loop rather than here --
            # reading the socket from two places would race the framing.
            self.log(f"DNS stream {conn}")
            self.dns_streams.add(conn)
            self.dns_buffers[conn] = bytearray()
            self.send(EV_OPEN_OK, aux=0, conn=conn)
            return
        host, port = self.routes.get((host, port), (host, port))
        self.log(f"OPEN {host}:{port} as conn {conn}")
        try:
            remote = socket.create_connection((host, port), timeout=10)
        except OSError as exc:
            self.log(f"OPEN failed: {exc}")
            self.send(EV_OPEN_OK, aux=1, conn=conn)
            return
        remote.settimeout(None)
        self.remotes[conn] = remote
        self.send(EV_OPEN_OK, aux=0, conn=conn)
        threading.Thread(target=self._pump, args=(conn, remote), daemon=True).start()

    def _feed_dns(self, conn: int, payload: bytes) -> None:
        """Answer any complete DNS queries that arrived on ``conn``."""
        buffer = self.dns_buffers.get(conn)
        if buffer is None:
            return
        buffer.extend(payload)
        while len(buffer) >= 2:
            expected = struct.unpack("!H", bytes(buffer[:2]))[0]
            if len(buffer) < 2 + expected:
                break
            query = bytes(buffer[2:2 + expected])
            del buffer[:2 + expected]
            name = _query_name(query)
            address = self.dns_answers.get(name)
            if address is None:
                self.log(f"DNS {name}: no answer")
                self.send(EV_DATA, conn=conn, payload=b"\x00\x00")
                continue
            reply = build_dns_answer(query, address)
            self.log(f"DNS {name} -> {address}")
            self.dns_seen[name] = address
            self.send(EV_DATA, conn=conn,
                      payload=struct.pack("!H", len(reply)) + reply)

    def _pump(self, conn: int, remote: socket.socket) -> None:
        seq = 0
        try:
            while True:
                try:
                    data = remote.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                # com.pdanet.a.e reads into offset 32 and sets d = count,
                # then writes header + payload as one buffer.
                for start in range(0, len(data), MAX_PAYLOAD):
                    chunk = data[start:start + MAX_PAYLOAD]
                    self.send(EV_DATA, conn=conn, seq=seq, payload=chunk)
                    # The real phone follows every write with a cmd-21 ack
                    # whose length slot repeats the byte count but which
                    # carries no payload.  Reproduce it so a decoder that
                    # trusts the slot is caught here rather than on hardware.
                    self.send(21, conn=conn, seq=seq, length=len(chunk))
                    seq += 1
                    self.bytes_out += len(chunk)
        finally:
            self._close(conn, abnormal=False)

    def _close(self, conn: int, abnormal: bool) -> None:
        remote = self.remotes.pop(conn, None)
        if remote is not None:
            try:
                remote.close()
            except OSError:
                pass
        self.send(EV_CLOSED, aux=1 if abnormal else 0, conn=conn)


def serve(host: str = "127.0.0.1", port: int = 18739, verbose: bool = True,
          routes: dict[tuple[str, int], tuple[str, int]] | None = None,
          dns_answers: dict[str, str] | None = None,
          dns_seen: dict[str, str] | None = None) -> socket.socket:
    """Start a mock phone.

    ``dns_answers`` is the answer table for DNS-over-TCP queries the link sends
    through the phone.  ``dns_seen``, if given, is filled in with every name
    that was asked and the address that was returned, so a test can prove the
    link really resolved through the phone.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((host, port))
    listener.listen(16)

    def accept_loop() -> None:
        if verbose:
            print(f"[phone] listening on {host}:{port}", flush=True)
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            Session(client, verbose, routes, dns_answers, dns_seen).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    return listener


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18739
    listener = serve(port=port)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        listener.close()
