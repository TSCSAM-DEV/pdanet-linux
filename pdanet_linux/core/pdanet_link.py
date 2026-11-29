"""The PdaNet link: a multiplexed TCP tunnel over the phone's port 8739.

This is the Linux counterpart of the network stack inside ``PdaNetPC.exe``.
On Windows that program owns a virtual NDIS adapter and terminates IP packets
itself; on Linux we can do something much smaller, because the phone already
opens real sockets on its own side.  All the desktop has to do is:

1. connect to the forwarded port and send a ``CMD_HELLO`` frame,
2. for each connection the local SOCKS server accepts, send a ``CMD_OPEN``
   naming the destination,
3. shovel payload both ways with ``CMD_DATA`` and finish with ``CMD_CLOSE``.

The phone then does ``new Socket(host, port)`` and relays the bytes to the
real internet, over its own WiFi or cellular link.

Everything here runs on two threads: a reader that parses frames off the
socket and a per-connection delivery callback.  Writes are serialised by a
lock because several SOCKS clients share the one link.
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .dns import DnsError, TunnelResolver, is_fake_ip
from .pdanet_proto import (
    CMD_ACK,
    CMD_CLOSE,
    CMD_DATA,
    CMD_HELLO,
    CMD_OPEN,
    CMD_PING,
    EV_CLOSE_REQ,
    EV_CLOSED,
    EV_DATA,
    EV_DISCONNECT,
    EV_MESSAGE,
    EV_OPEN_OK,
    EV_PEER_PING,
    EV_PROGRESS,
    HEADER_SIZE,
    PAYLOAD_COMMANDS,
    Event,
    ProtocolError,
    Request,
)

#: The phone rejects any frame whose payload is longer than this
#: (``com.pdanet.d.run()`` bails when ``b3.d > 10240``).
MAX_PAYLOAD = 10240

#: The phone throttles its own reader in units of 16 KiB: ``com.pdanet.a.e``
#: computes ``j >> 14`` and compares it against the credit we last sent.
CREDIT_UNIT = 16384


class LinkError(RuntimeError):
    """Raised when the link cannot be established or has died."""


def _desktop_lookup(host: str) -> list[str]:
    """Ask the desktop's resolver for IPv4 addresses of ``host``.

    Kept behind its own function so a test can stand in for the desktop's
    resolver without patching ``socket.getaddrinfo`` globally -- that would
    also redirect the link's own connection to the phone.
    """
    return [info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)]


def _resolve(host: str) -> str:
    """Turn ``host`` into a dotted quad using the desktop's resolver.

    Prefer :meth:`PdanetLink.resolve`, which asks a resolver through the
    phone.  This function is the last resort, and it refuses a fake-IP answer
    rather than handing the phone an address it cannot reach.
    """
    try:
        ipaddress.IPv4Address(host)
        return host
    except ValueError:
        pass
    try:
        addresses = _desktop_lookup(host)
    except OSError as exc:
        raise LinkError(f"cannot resolve {host}: {exc}") from exc
    real: list[str] = []
    placeholders: list[str] = []
    for address in addresses:
        (placeholders if is_fake_ip(address) else real).append(address)
    if real:
        return real[0]
    if placeholders:
        raise LinkError(
            f"{host} resolved to {placeholders[0]}, a fake-IP placeholder from "
            "a local DNS proxy. The phone cannot connect to it, so name "
            "resolution has to go through the tunnel."
        )
    raise LinkError(f"cannot resolve {host}")


@dataclass
class LinkStats:
    connections: int = 0
    bytes_up: int = 0
    bytes_down: int = 0
    failures: int = 0
    opens: int = 0
    closes: int = 0


@dataclass
class Stream:
    """One multiplexed connection on the link."""

    conn: int
    on_data: Callable[[bytes], None]
    on_close: Callable[[bool], None]
    opened: bool = False
    failed: bool = False
    closed: bool = False
    pending: list[bytes] = field(default_factory=list)
    sent: int = 0
    received: int = 0
    credited: int = 0


class PdanetLink:
    """A multiplexing client for the phone's tethering protocol."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8739,
        *,
        build: int = 5232,
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = port
        self.build = build
        self.timeout = timeout

        self.stats = LinkStats()
        self.device_message = ""

        self._sock: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._writer_lock = threading.Lock()
        self._streams: dict[int, Stream] = {}
        self._streams_lock = threading.Lock()
        self._next_conn = 1
        self._stop = threading.Event()
        self._alive = False
        self._hello_ack = threading.Event()
        self._saw_frame = threading.Event()
        self._error: str | None = None
        #: When the phone last sent a frame, on the monotonic clock.  Every
        #: frame is proof that the phone is still there and still answering:
        #: a stream it opened, a byte it sent back, a stream it closed.  The
        #: health check reads this before it sends a probe of its own.
        self._last_frame = 0.0

        #: Filled in by :meth:`start` once the link is alive.  Resolution goes
        #: through the phone, because the desktop's resolver may be a fake-IP
        #: proxy whose answers the phone cannot use.
        self.resolver: TunnelResolver | None = None

    # -- lifecycle --------------------------------------------------------

    @property
    def is_alive(self) -> bool:
        return self._alive and self._sock is not None

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def seconds_since_frame(self) -> float:
        """How long ago the phone last sent a frame.

        The phone only sends a frame when it has something to say, so a quiet
        link says nothing either way; what this tells the health check is
        that the link is *known* to be alive when the number is small.
        """
        return time.monotonic() - self._last_frame

    def start(self) -> None:
        """Connect, greet the phone, and start the reader thread."""
        if self.is_alive:
            return
        self._stop.clear()
        self._error = None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise LinkError(f"cannot reach the phone on port {self.port}: {exc}") from exc

        sock.settimeout(self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock

        try:
            self._write(Request.hello(build=self.build))
            sock.settimeout(None)
        except OSError as exc:
            self._teardown()
            raise LinkError(f"the phone closed the link during the handshake: {exc}") from exc

        self._alive = True
        self._reader = threading.Thread(
            target=self._read_loop, name="pdanet-link-reader", daemon=True
        )
        self._reader.start()
        # Resolution has to go through the phone: the desktop's resolver may be
        # a fake-IP proxy, and the phone cannot connect to those placeholders.
        if self.resolver is None:
            self.resolver = TunnelResolver(self)

    def handshake(self, timeout: float = 8.0) -> bool:
        """Prove the far end really speaks this protocol.

        Connecting a TCP socket is not enough: ``adb forward`` accepts the
        connection even when nothing is listening on the phone, and then the
        link sits there silently.  The phone answers ``CMD_HELLO`` with a
        progress frame, so waiting for *any* well-formed frame tells the two
        cases apart.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._saw_frame.is_set():
                return True
            if not self.is_alive:
                return False
            time.sleep(0.05)
        return self._saw_frame.is_set()

    def stop(self) -> None:
        """Close every stream and drop the link."""
        self._stop.set()
        with self._streams_lock:
            streams = list(self._streams.values())
            self._streams.clear()
        for stream in streams:
            if not stream.closed:
                stream.closed = True
                try:
                    stream.on_close(True)
                except Exception:
                    pass
        self._teardown()

    def _teardown(self) -> None:
        self._alive = False
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    # -- writing ----------------------------------------------------------

    def _write(self, request: Request) -> None:
        sock = self._sock
        if sock is None:
            raise LinkError("the link is not open")
        payload = request.encode()
        with self._writer_lock:
            try:
                sock.sendall(payload)
            except OSError as exc:
                self._fail(f"write failed: {exc}")
                raise LinkError(f"cannot write to the phone: {exc}") from exc

    def _fail(self, reason: str) -> None:
        if self._error is None:
            self._error = reason
        self._teardown()

    # -- reading ----------------------------------------------------------

    def _read_exactly(self, count: int) -> bytes:
        sock = self._sock
        if sock is None:
            raise LinkError("the link is not open")
        chunks: list[bytes] = []
        remaining = count
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                raise LinkError("the phone closed the link")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                header = self._read_exactly(HEADER_SIZE)
                cmd, aux, _conn, _seq, length, _flags, _e1, _e2 = struct.unpack(
                    "<8I", header
                )
                # Only some commands carry a payload.  The phone's ack frames
                # (cmd 21) put the byte count in the length slot but send no
                # bytes after it, so trusting ``length`` there desynchronises
                # the stream and the next read starts inside the header.
                if cmd in PAYLOAD_COMMANDS:
                    if length > MAX_PAYLOAD:
                        raise ProtocolError(
                            f"phone announced a {length}-byte payload, "
                            f"limit is {MAX_PAYLOAD}"
                        )
                    payload = self._read_exactly(length) if length else b""
                else:
                    payload = b""
                event = Event.decode(header, payload)
                self._dispatch(event)
        except (LinkError, ProtocolError, OSError) as exc:
            if not self._stop.is_set():
                self._fail(str(exc))
        finally:
            self._alive = False
            self._close_all_streams()

    def _close_all_streams(self) -> None:
        with self._streams_lock:
            streams = list(self._streams.values())
            self._streams.clear()
        for stream in streams:
            if not stream.closed:
                stream.closed = True
                try:
                    stream.on_close(False)
                except Exception:
                    pass

    def _dispatch(self, event: Event) -> None:
        self._saw_frame.set()
        self._last_frame = time.monotonic()
        cmd = event.cmd
        if cmd == EV_OPEN_OK:
            self._on_open_result(event)
        elif cmd == EV_DATA:
            self._on_data(event)
        elif cmd == EV_CLOSED:
            self._on_closed(event)
        elif cmd == EV_CLOSE_REQ:
            self._on_close_request(event)
        elif cmd == EV_MESSAGE:
            self.device_message = event.text
        elif cmd in (EV_PEER_PING, EV_PROGRESS):
            # Informational; nothing to do.
            pass
        elif cmd == EV_DISCONNECT:
            self._fail("the phone asked the computer to disconnect")
        # Unknown commands are ignored: the phone has more than one client
        # build and may send things this version does not use.

    # -- stream events ----------------------------------------------------

    def _lookup(self, conn: int) -> Stream | None:
        with self._streams_lock:
            return self._streams.get(conn)

    def _on_open_result(self, event: Event) -> None:
        stream = self._lookup(event.conn)
        if stream is None:
            return
        if event.aux != 0:
            stream.failed = True
            stream.closed = True
            with self._streams_lock:
                self._streams.pop(event.conn, None)
            self.stats.failures += 1
            try:
                stream.on_close(True)
            except Exception:
                pass
            return
        stream.opened = True
        self.stats.opens += 1
        # Flush anything the caller wrote before the phone confirmed.
        for chunk in stream.pending:
            self._send_chunk(stream, chunk)
        stream.pending.clear()

    def _on_data(self, event: Event) -> None:
        stream = self._lookup(event.conn)
        if stream is None:
            return
        if event.payload:
            stream.received += len(event.payload)
            self.stats.bytes_down += len(event.payload)
            try:
                stream.on_data(event.payload)
            except Exception:
                self.close_stream(event.conn)
                return
        # Tell the phone how much we have consumed, in 16 KiB units, so its
        # reader thread keeps reading.  ``com.pdanet.a.e`` blocks once it is
        # more than ten units ahead of the last credit we granted.
        credit = stream.received // CREDIT_UNIT
        if credit > stream.credited:
            stream.credited = credit
            try:
                self._write(Request.ack(event.conn, credit))
            except LinkError:
                pass

    def _on_closed(self, event: Event) -> None:
        stream = self._lookup(event.conn)
        if stream is None:
            return
        stream.closed = True
        with self._streams_lock:
            self._streams.pop(event.conn, None)
        self.stats.closes += 1
        try:
            stream.on_close(event.aux != 0)
        except Exception:
            pass

    def _on_close_request(self, event: Event) -> None:
        # The phone wants this connection gone; it may carry a reason.
        if event.payload:
            self.device_message = event.text
        self.close_stream(event.conn)

    # -- public stream API ------------------------------------------------

    def resolve(self, host: str) -> str:
        """Return an address for ``host`` that the phone can actually dial.

        A literal address is returned unchanged.  A name is resolved through
        the tunnel first, because the desktop's resolver may be a fake-IP
        proxy: its answers name nothing the phone can reach.
        """
        try:
            ipaddress.IPv4Address(host)
            return host
        except ValueError:
            pass

        if self.resolver is not None:
            try:
                return self.resolver.resolve(host)
            except DnsError:
                pass
        return _resolve(host)

    def open_stream(
        self,
        host: str,
        port: int,
        on_data: Callable[[bytes], None],
        on_close: Callable[[bool], None],
    ) -> int:
        """Ask the phone to connect to ``host:port``.

        ``CMD_OPEN`` carries a four-byte address, so a hostname has to be
        turned into one first.  See :meth:`resolve` for why that happens
        through the phone rather than on the desktop.

        Returns the connection id.  ``on_close`` receives ``True`` for an
        abnormal end (refused, reset) and ``False`` for a clean finish.
        """
        if not self.is_alive:
            raise LinkError(self._error or "the link is not open")
        address = self.resolve(host)
        with self._streams_lock:
            conn = self._next_conn
            self._next_conn += 1
            stream = Stream(conn=conn, on_data=on_data, on_close=on_close)
            self._streams[conn] = stream
        self.stats.connections += 1
        try:
            self._write(Request.open(conn, address, port))
        except LinkError:
            with self._streams_lock:
                self._streams.pop(conn, None)
            raise
        return conn

    def send(self, conn: int, data: bytes) -> None:
        """Send payload for an open stream, chunked to the phone's limit."""
        stream = self._lookup(conn)
        if stream is None or stream.closed:
            return
        if not stream.opened:
            # The phone only accepts data once it has reported the connect
            # result; buffer until then.
            stream.pending.append(bytes(data))
            return
        for start in range(0, len(data), MAX_PAYLOAD):
            self._send_chunk(stream, data[start : start + MAX_PAYLOAD])

    def _send_chunk(self, stream: Stream, chunk: bytes) -> None:
        if not chunk:
            return
        try:
            self._write(Request.data(stream.conn, bytes(chunk), seq=stream.sent))
        except LinkError:
            return
        stream.sent += len(chunk)
        self.stats.bytes_up += len(chunk)

    def close_stream(self, conn: int) -> None:
        stream = self._lookup(conn)
        if stream is None:
            return
        stream.closed = True
        with self._streams_lock:
            self._streams.pop(conn, None)
        try:
            self._write(Request.close(conn))
        except LinkError:
            pass
        try:
            stream.on_close(False)
        except Exception:
            pass

    def ping(self) -> None:
        if self.is_alive:
            try:
                self._write(Request.ping())
            except LinkError:
                pass

    # -- introspection ----------------------------------------------------

    @property
    def active_streams(self) -> int:
        with self._streams_lock:
            return len(self._streams)

    def stream_state(self, conn: int) -> "Stream | None":
        """Return the live state of ``conn``, or ``None`` once it is gone.

        The SOCKS front end uses this to wait for the phone's connect result
        without having to be called back from the reader thread.
        """
        return self._lookup(conn)
