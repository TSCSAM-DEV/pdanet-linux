"""The local SOCKS5 front end that applications and the tunnel dial into.

There are two consumers of this module:

* :class:`Socks5Server` -- a SOCKS5 listener on ``127.0.0.1`` that relays every
  CONNECT through a :class:`~.pdanet_link.PdanetLink`, i.e. through the phone.
  The TUN bridge dials this server, so anything routed into the virtual
  interface ends up on the phone.
* :class:`Socks5Client` and :func:`probe` -- used to verify that the phone is
  answering before the UI claims to be connected.

The SOCKS5 handshake itself is standard (RFC 1928); the interesting part of
this file is that the relay no longer needs a second SOCKS hop, because
:class:`Socks5Server` talks to the phone's own protocol directly.
"""

from __future__ import annotations

import ipaddress
import queue
import select
import selectors
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .pdanet_link import LinkError, PdanetLink

# SOCKS5 constants (RFC 1928)
SOCKS_VERSION = 0x05
AUTH_VERSION = 0x01

METHOD_NO_AUTH = 0x00
METHOD_GSSAPI = 0x01
METHOD_USERPASS = 0x02
METHOD_NO_ACCEPTABLE = 0xFF

CMD_CONNECT = 0x01
CMD_BIND = 0x02
CMD_UDP_ASSOCIATE = 0x03

ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04

REP_SUCCESS = 0x00
REP_GENERAL_FAILURE = 0x01
REP_NOT_ALLOWED = 0x02
REP_NETWORK_UNREACHABLE = 0x03
REP_HOST_UNREACHABLE = 0x04
REP_CONNECTION_REFUSED = 0x05
REP_TTL_EXPIRED = 0x06
REP_COMMAND_NOT_SUPPORTED = 0x07
REP_ADDRESS_NOT_SUPPORTED = 0x08

_REP_MESSAGES = {
    REP_SUCCESS: "succeeded",
    REP_GENERAL_FAILURE: "general SOCKS server failure",
    REP_NOT_ALLOWED: "connection not allowed by ruleset",
    REP_NETWORK_UNREACHABLE: "network unreachable",
    REP_HOST_UNREACHABLE: "host unreachable",
    REP_CONNECTION_REFUSED: "connection refused",
    REP_TTL_EXPIRED: "TTL expired",
    REP_COMMAND_NOT_SUPPORTED: "command not supported",
    REP_ADDRESS_NOT_SUPPORTED: "address type not supported",
}


class SocksError(RuntimeError):
    """Raised when the SOCKS negotiation fails."""


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    """Read exactly ``count`` bytes or raise."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise SocksError("connection closed during SOCKS negotiation")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send_all(sock: socket.socket, data: bytes, timeout: float = 120.0) -> bool:
    """Write every byte of ``data``, waiting while the peer is behind.

    On a non-blocking socket ``sendall`` gives up at the first full buffer,
    which is how a download used to lose its tail.  This waits for
    writability instead, but only up to ``timeout``: it runs on the link's
    reader thread, so a client that stops reading altogether must not be able
    to hold up every other connection for ever.  Returns ``False`` when the
    deadline passed with bytes still unwritten, or when the peer closed.
    """
    view = memoryview(data)
    deadline = time.monotonic() + timeout
    while view:
        try:
            sent = sock.send(view)
        except (BlockingIOError, InterruptedError):
            sent = 0
        except OSError:
            return False
        if sent:
            view = view[sent:]
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            _, writable, _ = select.select([], [sock], [], min(remaining, 1.0))
        except (OSError, ValueError):
            return False
        if not writable:
            continue
    return True


def encode_address(host: str, port: int) -> bytes:
    """Encode a destination as an ATYP-prefixed SOCKS5 address."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raw = host.encode("idna")
        if len(raw) > 255:
            raise SocksError("hostname too long for SOCKS5") from None
        return struct.pack("!BB", ATYP_DOMAIN, len(raw)) + raw + struct.pack("!H", port)

    if isinstance(ip, ipaddress.IPv4Address):
        return struct.pack("!B", ATYP_IPV4) + ip.packed + struct.pack("!H", port)
    return struct.pack("!B", ATYP_IPV6) + ip.packed + struct.pack("!H", port)


def decode_address(sock: socket.socket, atyp: int) -> tuple[str, int]:
    """Read an ATYP-prefixed address and port from a socket."""
    if atyp == ATYP_IPV4:
        host = socket.inet_ntoa(_recv_exact(sock, 4))
    elif atyp == ATYP_IPV6:
        host = socket.inet_ntop(socket.AF_INET6, _recv_exact(sock, 16))
    elif atyp == ATYP_DOMAIN:
        length = _recv_exact(sock, 1)[0]
        raw = _recv_exact(sock, length)
        try:
            host = raw.decode("idna")
        except (UnicodeError, UnicodeDecodeError):
            # The idna codec rejects some byte sequences that a proxy may still
            # legitimately send; fall back to a permissive decode so we do not
            # drop the connection over a cosmetic hostname issue.
            host = raw.decode("latin-1")
    else:
        raise SocksError(f"unsupported address type {atyp:#04x}")
    port = struct.unpack("!H", _recv_exact(sock, 2))[0]
    return host, port


class Socks5Client:
    """Client side of a SOCKS5 CONNECT handshake."""

    def __init__(
        self,
        proxy_host: str,
        proxy_port: int,
        *,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.proxy_host = proxy_host
        self.proxy_port = proxy_port
        self.username = username
        self.password = password
        self.timeout = timeout
        self._socket: socket.socket | None = None

    def connect(self, dest_host: str, dest_port: int) -> socket.socket:
        """Open a tunnel to ``dest_host:dest_port`` through the proxy."""
        sock = socket.create_connection(
            (self.proxy_host, self.proxy_port), timeout=self.timeout
        )
        sock.settimeout(self.timeout)
        try:
            self._negotiate_auth(sock)
            self._send_connect(sock, dest_host, dest_port)
        except Exception:
            sock.close()
            raise
        sock.settimeout(None)
        self._socket = sock
        return sock

    def _negotiate_auth(self, sock: socket.socket) -> None:
        methods = [METHOD_NO_AUTH]
        if self.username is not None:
            methods.append(METHOD_USERPASS)
        sock.sendall(bytes([SOCKS_VERSION, len(methods), *methods]))

        version, method = _recv_exact(sock, 2)
        if version != SOCKS_VERSION:
            raise SocksError(f"proxy answered with SOCKS version {version}")
        if method == METHOD_NO_ACCEPTABLE:
            raise SocksError("proxy rejected all offered authentication methods")
        if method == METHOD_USERPASS:
            if self.username is None:
                raise SocksError("proxy requires username/password")
            self._authenticate(sock)
        elif method != METHOD_NO_AUTH:
            raise SocksError(f"proxy selected unsupported auth method {method:#04x}")

    def _authenticate(self, sock: socket.socket) -> None:
        user = (self.username or "").encode()
        pwd = (self.password or "").encode()
        if len(user) > 255 or len(pwd) > 255:
            raise SocksError("username or password exceeds 255 bytes")
        sock.sendall(
            bytes([AUTH_VERSION, len(user)]) + user + bytes([len(pwd)]) + pwd
        )
        version, status = _recv_exact(sock, 2)
        if version != AUTH_VERSION:
            raise SocksError(f"unexpected auth reply version {version}")
        if status != 0:
            raise SocksError("proxy rejected the username/password")

    def _send_connect(self, sock: socket.socket, host: str, port: int) -> None:
        sock.sendall(
            bytes([SOCKS_VERSION, CMD_CONNECT, 0x00]) + encode_address(host, port)
        )
        version, reply, _reserved, atyp = _recv_exact(sock, 4)
        if version != SOCKS_VERSION:
            raise SocksError(f"unexpected reply version {version}")
        # Consume the bound address so the stream is positioned at payload.
        decode_address(sock, atyp)
        if reply != REP_SUCCESS:
            raise SocksError(
                f"SOCKS connect to {host}:{port} failed: "
                f"{_REP_MESSAGES.get(reply, hex(reply))}"
            )

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None


@dataclass
class TunnelStats:
    """Counters for the local relay, surfaced in the UI."""

    connections: int = 0
    bytes_up: int = 0
    bytes_down: int = 0
    failures: int = 0


class Socks5Server:
    """A SOCKS5 listener that relays through the phone's tethering link.

    Applications never see the phone's own protocol.  They speak ordinary
    SOCKS5 to this listener, and every CONNECT becomes a ``CMD_OPEN`` on the
    shared :class:`~.pdanet_link.PdanetLink`.
    """

    def __init__(
        self,
        link: PdanetLink,
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
    ) -> None:
        self.link = link
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.stats = TunnelStats()

        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active: set[socket.socket] = set()

    # -- lifecycle --------------------------------------------------------

    @property
    def address(self) -> tuple[str, int]:
        if self._listener is None:
            return (self.bind_host, self.bind_port)
        host, port = self._listener.getsockname()[:2]
        return (host, port)

    def start(self) -> tuple[str, int]:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((self.bind_host, self.bind_port))
        listener.listen(128)
        self._listener = listener
        self.bind_port = listener.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="socks5-accept", daemon=True
        )
        self._thread.start()
        return self.address

    def stop(self) -> None:
        self._stop.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        with self._lock:
            for sock in list(self._active):
                try:
                    sock.close()
                except OSError:
                    pass
            self._active.clear()

    # -- accept loop ------------------------------------------------------

    def _accept_loop(self) -> None:
        listener = self._listener
        if listener is None:
            return
        while not self._stop.is_set():
            try:
                client, _addr = listener.accept()
            except OSError:
                break
            threading.Thread(
                target=self._handle_client,
                args=(client,),
                name="socks5-client",
                daemon=True,
            ).start()

    # -- per-connection ---------------------------------------------------

    def _handle_client(self, client: socket.socket) -> None:
        with self._lock:
            self._active.add(client)
        conn: int | None = None
        try:
            client.settimeout(30.0)
            if self._server_negotiate_auth(client) is None:
                return
            host, port = self._server_read_request(client)
            if host is None:
                return

            ready = threading.Event()
            failed = False
            #: Bytes from the phone waiting to be written to the client.
            #: ``on_data`` runs on the link's single reader thread, which
            #: dispatches every stream in turn; writing to the client from
            #: there would let one program that stops reading hold up every
            #: other connection.  So the phone's data is queued here and one
            #: writer thread per connection drains it at whatever pace that
            #: client can take.
            outbox: queue.Queue[bytes | None] = queue.Queue(maxsize=64)

            def on_data(chunk: bytes) -> None:
                try:
                    outbox.put(bytes(chunk), timeout=60.0)
                except queue.Full:
                    # The client has not taken a byte for a minute.  Drop the
                    # stream rather than buffer without limit.
                    if conn is not None:
                        self.link.close_stream(conn)

            def writer() -> None:
                while True:
                    chunk = outbox.get()
                    if chunk is None:
                        # Everything the phone sent has been written.  Only
                        # now is it safe to close our half: doing it earlier
                        # -- which is what happened when ``on_close`` shut the
                        # socket itself -- threw away whatever was still in
                        # the queue, and the client saw a short body.
                        try:
                            client.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        break
                    if not _send_all(client, chunk, timeout=120.0):
                        if conn is not None:
                            self.link.close_stream(conn)
                        break

            def on_close(abnormal: bool) -> None:
                nonlocal failed
                failed = abnormal
                ready.set()
                # Hand the end of the stream to the writer instead of acting
                # on it here: it has to drain what the phone already sent
                # before the client may see end-of-file, and this callback
                # runs on the link's reader thread, where waiting is not
                # allowed.
                try:
                    outbox.put_nowait(None)
                except queue.Full:
                    pass

            conn = self.link.open_stream(host, port, on_data, on_close)
            with self._lock:
                self.stats.connections += 1

            # The handshake is over.  From here the link's reader thread may
            # call ``on_data`` at any moment, and the socket's mode and
            # timeout are shared by every thread that touches it, so they are
            # set once, here, before the writer starts: non-blocking (so
            # ``_send_all`` can bound its wait with ``select`` instead of
            # blocking for ever) and with no timeout (the 30-second one above
            # was for the handshake, and would otherwise fail a write on a
            # program that was merely slow).
            client.setblocking(False)

            # The phone confirms the connect asynchronously; the SOCKS client
            # is not allowed to see a success reply until it has.
            if not self._wait_for_open(conn):
                # The phone refused this destination.  Say so with the reply
                # that means it: a "general failure" makes a browser retry the
                # same address at once, and that is how one refused name
                # turned into a steady stream of requests in the user's log.
                self._send_failure(client, REP_HOST_UNREACHABLE)
                with self._lock:
                    self.stats.failures += 1
                return

            # The reply goes out *before* the writer starts.  The phone may
            # start delivering at any moment after the open, and the client
            # must see the SOCKS reply first: a payload byte written earlier
            # would sit where the reply's header belongs, and the client
            # would fail its handshake on a stream that was working.
            client.sendall(
                bytes([SOCKS_VERSION, REP_SUCCESS, 0x00])
                + encode_address("0.0.0.0", 0)
            )
            threading.Thread(
                target=writer, name="socks5-writer", daemon=True
            ).start()
            self._pump(client, conn)
        except (SocksError, LinkError, OSError) as exc:
            # ``LinkError`` is here because of the terminal, not tidiness: a
            # name that resolves only to a fake-IP placeholder raises it from
            # ``open_stream``, and without this clause it escaped the thread,
            # the client was left with no reply at all, the failure was not
            # counted, and Python printed the whole traceback for every such
            # name on the desktop.  The reply tells a refused name from a
            # broken relay, so the client does not retry the former forever.
            self._send_failure(
                client,
                REP_HOST_UNREACHABLE if isinstance(exc, LinkError) else REP_GENERAL_FAILURE,
            )
            with self._lock:
                self.stats.failures += 1
        except Exception:
            # A last resort, for the same reason as ``LinkError`` above: any
            # exception that escapes this thread leaves the client with no
            # reply at all and prints a traceback over the user's terminal.
            # ``open_stream`` is reached from the link, the resolver and the
            # protocol codec, so the set of things it can raise is not this
            # module's to enumerate.  A counted, answered failure is always
            # better than an escaped one.
            self._send_failure(client, REP_GENERAL_FAILURE)
            with self._lock:
                self.stats.failures += 1
        finally:
            if conn is not None:
                self.link.close_stream(conn)
            try:
                client.close()
            except OSError:
                pass
            with self._lock:
                self._active.discard(client)

    def _wait_for_open(self, conn: int, timeout: float = 20.0) -> bool:
        """Block until the phone reports the connect result for ``conn``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            stream = self.link.stream_state(conn)
            if stream is None:
                return False
            if stream.failed:
                return False
            if stream.opened:
                return True
            time.sleep(0.01)
        return False

    def _server_negotiate_auth(self, client: socket.socket) -> int | None:
        version, count = _recv_exact(client, 2)
        if version != SOCKS_VERSION:
            return None
        methods = _recv_exact(client, count)
        if METHOD_NO_AUTH not in methods:
            client.sendall(bytes([SOCKS_VERSION, METHOD_NO_ACCEPTABLE]))
            return None
        client.sendall(bytes([SOCKS_VERSION, METHOD_NO_AUTH]))
        return METHOD_NO_AUTH

    def _server_read_request(self, client: socket.socket) -> tuple[str | None, int]:
        version, command, _reserved, atyp = _recv_exact(client, 4)
        if version != SOCKS_VERSION:
            return None, 0
        host, port = decode_address(client, atyp)
        if command != CMD_CONNECT:
            self._send_failure(client, REP_COMMAND_NOT_SUPPORTED)
            return None, 0
        return host, port

    @staticmethod
    def _send_failure(client: socket.socket, reply: int) -> None:
        try:
            client.sendall(
                bytes([SOCKS_VERSION, reply, 0x00]) + encode_address("0.0.0.0", 0)
            )
        except OSError:
            pass

    def _pump(self, client: socket.socket, conn: int) -> None:
        """Forward the client's bytes into the link until it closes.

        The socket is non-blocking, set once before the writer thread starts,
        and the selector decides when there is something to read; reads are
        always guarded by the selector, so the non-blocking mode never turns
        a real wait into an error.  The *writes* are what needed care:
        ``on_data`` queues the phone's data and a writer thread per
        connection sends it through :func:`_send_all`, which waits for
        writability with a deadline instead of giving up at the first full
        buffer the way a plain ``sendall`` did.
        """
        selector = selectors.DefaultSelector()
        try:
            selector.register(client, selectors.EVENT_READ, data=client)
            while not self._stop.is_set():
                if not selector.select(timeout=0.5):
                    if self.link.stream_state(conn) is None:
                        return
                    continue
                try:
                    data = client.recv(65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    return
                if not data:
                    return
                try:
                    self.link.send(conn, data)
                except (LinkError, OSError):
                    return
                with self._lock:
                    self.stats.bytes_up += len(data)
        finally:
            selector.close()


#: A literal address, so a health probe costs one SOCKS round trip and no DNS.
#: A name would make the probe wait on the tunnel's resolver: that resolver
#: asks the phone, and its own timeout is longer than the probe's, so a slow
#: DNS answer would be reported as a dead tunnel.  The address never has to
#: answer -- ``EV_OPEN_OK`` proves the phone reached it -- but 1.1.1.1 is
#: anycast and almost always does.
PROBE_HOST = "1.1.1.1"
PROBE_PORT = 443


def probe(proxy_host: str, proxy_port: int, *, timeout: float = 10.0) -> bool:
    """Check that a SOCKS5 proxy is reachable and answers a handshake.

    Resolution is deliberately skipped: see :data:`PROBE_HOST`.  The point of
    the check is whether the phone still accepts and opens connections, and a
    literal address isolates exactly that.
    """
    client = Socks5Client(proxy_host, proxy_port, timeout=timeout)
    try:
        sock = client.connect(PROBE_HOST, PROBE_PORT)
    except (SocksError, OSError):
        return False
    else:
        sock.close()
        return True
    finally:
        client.close()
