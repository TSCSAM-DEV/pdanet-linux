"""Wire format of the PdaNet tethering protocol (phone ports 8739 / 8740).

The phone does **not** speak SOCKS on the USB port.  What it speaks is a small
binary multiplexing protocol: a fixed 32-byte header followed by an optional
payload, carrying open/data/close commands for individual TCP connections.
The phone terminates those connections itself, so the desktop never needs a
TCP stack of its own -- but it does need this codec.

This module is a transcription of the phone's own implementation, recovered by
decompiling ``PdaNet.apk``.  The classes that matter:

``com.pdanet.g``
    Accepts the link and binds TCP 8739 (USB) or 8740 (WiFi).
``com.pdanet.d``
    Per-link state machine; parses every header and dispatches on the command.
``com.pdanet.b.e``
    The 32-byte header itself.
``com.pdanet.a.f``
    Opens a real ``java.net.Socket`` on the phone for a cmd 10 request.

Two details are easy to get wrong and are therefore encoded here rather than
left to the caller:

**The two directions use different layouts.**  ``com.pdanet.b.e`` has four
codec methods and they do not agree on where a field lives:

===================  ====================  ==============================
method               used for              layout (offset: field)
===================  ====================  ==============================
``e.b(byte[])``      PC -> phone, reading  cmd@0 conn@4 seq@8 len@12
                                           addr@16 port@20 g@24 flags@28
``e.c(byte[])``      phone -> PC, writing  cmd@0 j@4 conn@8 seq@12
                                           len@16 flags@20 k@24 l@28
===================  ====================  ==============================

So the connection id sits at offset 4 in one direction and offset 8 in the
other.  :class:`Request` and :class:`Event` keep the two codecs apart so this
cannot be got wrong by accident.

**The two directions use different byte orders.**  The phone's USB reader
(``com.pdanet.d.run()``) calls ``readInt()`` on a ``DataInputStream``, i.e.
big-endian; its writers call ``com.pdanet.c.a(byte[], int, int)``, i.e.
little-endian.  The desktop must therefore *write* big-endian and *read*
little-endian.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

HEADER_SIZE = 32

# -- commands the desktop sends ---------------------------------------------

CMD_HELLO = 15          # must be the first frame on the link
CMD_OPEN = 10           # open a TCP connection through the phone
CMD_DATA = 11           # payload belongs to an open connection
CMD_CLOSE = 12          # we are done with a connection
CMD_UDP_SEND = 13       # send a UDP datagram (raw-IP mode only)
CMD_RESOLVE = 14        # ask the phone to resolve a hostname (raw-IP mode)
CMD_PING = 17           # keepalive
CMD_ACK = 22            # flow-control credit for a connection
CMD_RAW_IP = 64         # switch the session into raw-IP mode
CMD_STATS = 301         # ask for counters
CMD_PEER_TEXT = 302     # UTF-16LE text to show on the phone

# -- events the phone sends -------------------------------------------------

EV_OPEN_OK = 20         # status 0 = connected, 1 = failed
EV_DATA = 22            # payload is data for an open connection
EV_CLOSED = 23          # connection finished
EV_UDP_RECV = 24        # a UDP datagram arrived (raw-IP mode)
EV_RESOLVED = 25        # answer to CMD_RESOLVE (raw-IP mode)
EV_PEER_PING = 27       # idle notice / keepalive
EV_CLOSE_REQ = 29       # phone wants the connection closed
EV_PROGRESS = 30        # progress report
EV_MESSAGE = 31         # human-readable status text
EV_DISCONNECT = 16      # phone asks us to disconnect
# Flags in CMD_HELLO's ``flags`` word.  ``com.pdanet.d.run()`` maps them onto
# ``this.k``, which selects the transport variant it believes we are using.
# Variant 2 means "raw IP", which switches the whole link into a different
# protocol -- we must never ask for it.
HELLO_VARIANT_1 = 0x100
HELLO_VARIANT_3 = 0x040
HELLO_VARIANT_4 = 0x080
HELLO_VARIANT_5 = 0x200
HELLO_COMPRESS = 0x001

#: Build number reported in CMD_HELLO.  The phone compares it against 500 to
#: decide whether it is talking to a modern client (``com.pdanet.d.run()``).
CLIENT_BUILD = 5232

#: Commands whose frame is followed by ``length`` payload bytes.  The phone's
#: ``com.pdanet.a.e`` sends data as cmd 22 and ``com.pdanet.d`` sends text as
#: cmd 31; every other frame is exactly 32 bytes even though its length slot
#: may hold a byte count (the cmd-21 ack does exactly that).  Reading a
#: payload for those frames would desynchronise the stream.
PAYLOAD_COMMANDS = frozenset({EV_DATA, EV_UDP_RECV, EV_MESSAGE, EV_RESOLVED})


class ProtocolError(RuntimeError):
    """Raised when the phone sends something that cannot be understood."""


def _swap16(value: int) -> int:
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


@dataclass
class Request:
    """A frame the desktop sends (big-endian, ``com.pdanet.b.e.b()``)."""

    cmd: int
    conn: int = 0
    seq: int = 0
    payload: bytes = b""
    addr: int = 0
    port: int = 0
    extra: int = 0
    flags: int = 0

    def encode(self) -> bytes:
        header = struct.pack(
            ">8I",
            self.cmd & 0xFFFFFFFF,
            self.conn & 0xFFFFFFFF,
            self.seq & 0xFFFFFFFF,
            len(self.payload) & 0xFFFFFFFF,
            self.addr & 0xFFFFFFFF,
            self.port & 0xFFFFFFFF,
            self.extra & 0xFFFFFFFF,
            self.flags & 0xFFFFFFFF,
        )
        return header + self.payload

    # -- constructors for the frames we actually send ---------------------

    @classmethod
    def hello(cls, build: int = CLIENT_BUILD, flags: int = HELLO_VARIANT_1) -> "Request":
        # ``com.pdanet.d.run()`` reads the build number out of ``b3.b``, i.e.
        # offset 4 -- the same slot that carries the connection id elsewhere.
        return cls(cmd=CMD_HELLO, conn=build, flags=flags)

    @classmethod
    def open(cls, conn: int, address: str, port: int) -> "Request":
        # The phone's ``com.pdanet.a.f`` constructor does
        # ``this.d = com.pdanet.c.a(eVar.f)``, a 16-bit byte swap, and
        # ``com.pdanet.c.a(int)`` is exactly that swap.  Sending the port with
        # the halves exchanged makes that swap a no-op.
        return cls(
            cmd=CMD_OPEN,
            conn=conn,
            addr=ip_to_int(address),
            port=_swap16(port),
        )

    @classmethod
    def data(cls, conn: int, payload: bytes, seq: int = 0) -> "Request":
        # ``com.pdanet.a.f.run()`` reads the byte count out of ``b3.h``
        # (offset 28) and uses it when acknowledging, while ``com.pdanet.d``
        # reads the payload length out of ``b3.d`` (offset 12).
        return cls(
            cmd=CMD_DATA,
            conn=conn,
            seq=seq,
            payload=payload,
            flags=len(payload),
        )

    @classmethod
    def close(cls, conn: int) -> "Request":
        return cls(cmd=CMD_CLOSE, conn=conn)

    @classmethod
    def ack(cls, conn: int, credit: int) -> "Request":
        # ``com.pdanet.d.run()`` assigns ``b6.g.a = b3.h`` for cmd 22, so the
        # credit travels in the flags word.
        return cls(cmd=CMD_ACK, conn=conn, flags=credit)

    @classmethod
    def ping(cls) -> "Request":
        return cls(cmd=CMD_PING)


@dataclass
class Event:
    """A frame the phone sent (little-endian, ``com.pdanet.b.e.c()``)."""

    cmd: int
    aux: int = 0
    conn: int = 0
    seq: int = 0
    length: int = 0
    flags: int = 0
    extra1: int = 0
    extra2: int = 0
    payload: bytes = b""
    raw: bytes = field(default=b"", repr=False)

    @classmethod
    def decode(cls, header: bytes, payload: bytes = b"") -> "Event":
        if len(header) < HEADER_SIZE:
            raise ProtocolError(
                f"short header: {len(header)} bytes, expected {HEADER_SIZE}"
            )
        cmd, aux, conn, seq, length, flags, extra1, extra2 = struct.unpack(
            "<8I", header[:HEADER_SIZE]
        )
        return cls(
            cmd=cmd,
            aux=aux,
            conn=conn,
            seq=seq,
            length=length,
            flags=flags,
            extra1=extra1,
            extra2=extra2,
            payload=payload,
            raw=header[:HEADER_SIZE],
        )

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", "replace")

    @property
    def is_ok(self) -> bool:
        return self.aux == 0

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Event(cmd={self.cmd}, conn={self.conn}, seq={self.seq}, "
            f"aux={self.aux}, len={len(self.payload)})"
        )


def ip_to_int(address: str) -> int:
    """Encode a dotted quad the way the phone stores addresses.

    ``com.pdanet.c.c(String)`` builds this integer from ``InetAddress`` bytes
    and ``com.pdanet.c.e(int)`` turns it back into a dotted quad, so the first
    octet is the least significant byte.
    """
    parts = address.split(".")
    if len(parts) != 4:
        raise ValueError(f"not an IPv4 address: {address!r}")
    value = 0
    for index, part in enumerate(parts):
        octet = int(part)
        if not 0 <= octet <= 255:
            raise ValueError(f"not an IPv4 address: {address!r}")
        value |= octet << (8 * index)
    return value


def int_to_ip(value: int) -> str:
    """Inverse of :func:`ip_to_int`."""
    return ".".join(str((value >> (8 * index)) & 0xFF) for index in range(4))
