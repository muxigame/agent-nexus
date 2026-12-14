"""UDP media lane: the packet layer (pure; no sockets, no clocks, no asyncio).

The lane carries remote-desktop video between two cores over UDP (direct, or through a
cloud relay's sid-routed forwarder). This module only turns messages into datagrams and
back; the endpoint, punching and congestion control live elsewhere.

Datagram::

    header (14 bytes, also the AEAD associated data)
        u8  0xA0 | type     MEDIA 1, FEC 2, NACK 3, FB 4, PLI 5, PROBE 6, PONG 7, BYE 8, BIND 0xF
        u8  dir             0 host->viewer (h2v), 1 viewer->host (v2h)
        u64 sid             lane session id (the relay routes on it without decrypting)
        u32 pseq            per-direction packet sequence, never reused under one key
    body: ChaCha20-Poly1305(key[dir], nonce = dir | space | 00 | u64 pseq, aad = header)

Two pseq spaces per direction: the connectivity checks (PROBE, PONG: ``space`` 1) count apart from
everything else (``space`` 0), so a probe to a candidate that never answers leaves no gap in the
sequence the receiver measures loss, NACKs and feedback on. The type is in the header, so the
receiver knows the space before it decrypts.

A datagram is at most ``MAX_PACKET`` (1200) bytes. BIND is the one unsealed type: it goes to
the relay, which holds no lane key; its pseq field is an expiry and its body an HMAC token
(see ``pack_bind``).

Inner bodies (all big endian):

    MEDIA  u8 flags, u8 gen, u32 frame, u32 cap_ts_ms, u16 idx, u16 count, payload
    FEC    u8 flags, u8 gen, u32 frame, u32 cap_ts_ms, u16 count, u16 base, u16 span,
           u8 stride, u8 j, u16 len_xor, parity
           -- XOR of the fragments i in [base, base+span) with (i - base) % stride == j,
              each zero-padded to the longest; len_xor is the XOR of their lengths.
    NACK   u16 n, n x (u32 pseq, u16 bitmask of the 16 pseqs after it)
    FB     u16 jb_ms, u16 decode_ms, u32 recv_bytes, u32 recv_pkts, u32 lost_pkts, u8 n,
           n x (u32 pseq, u32 arrival_ms)   -- counters are cumulative, modulo 2**32
    PLI    u32 req, u32 last_frame
    PROBE  u8 gen, u16 pair, u32 token, u64 ts_us, padding
    PONG   u8 gen, u16 pair, u32 token, u64 echo_ts_us, u32 hold_us
    BYE    u8 reason

MEDIA flags: KEY (an IDR access unit), RESET_CTX (the decoder must be reset first: new
encoder or resolution), RTX (a retransmission; it has a new pseq). ``gen`` is the lane
negotiation generation, so a receiver can drop media from an older negotiation.

Keys: each side makes an X25519 key per lane; the public keys travel inside the E2E stream.
``keys(shared, ticket_digest(ticket))`` = HKDF-SHA256(salt=sha256(ticket), info="anx-lane/1
h2v" / "anx-lane/1 v2h").

Parsers return None for anything malformed and never raise on input from the network.
"""
from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass, replace

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# --------------------------------------------------------------------------- constants

MAGIC = 0xA0
MEDIA, FEC, NACK, FB, PLI, PROBE, PONG, BYE, BIND = 1, 2, 3, 4, 5, 6, 7, 8, 0xF
TYPES = frozenset((MEDIA, FEC, NACK, FB, PLI, PROBE, PONG, BYE, BIND))
H2V, V2H = 0, 1
HOST, VIEWER = "host", "viewer"

HEADER = struct.Struct(">BBQI")
HEADER_LEN = HEADER.size  # 14
TAG_LEN = 16
MAX_PACKET = 1200
MAX_BODY = MAX_PACKET - HEADER_LEN - TAG_LEN  # 1170
MAX_PSEQ = 0xFFFFFFFF

F_KEY, F_RESET_CTX, F_RTX = 0x01, 0x02, 0x04
_FRAME_FLAGS = F_KEY | F_RESET_CTX

_MEDIA = struct.Struct(">BBIIHH")
_FEC = struct.Struct(">BBIIHHHBBH")
# Fragments are sized so that a parity over them (behind the longer FEC header) still fits.
MAX_FRAG = MAX_BODY - _FEC.size  # 1150
MAX_FRAGS = 4096  # about 4.7 MB per access unit
_NACK_ITEM = struct.Struct(">IH")
_FB = struct.Struct(">HHIIIB")
_FB_SAMPLE = struct.Struct(">II")
MAX_FB_SAMPLES = 128
_PLI = struct.Struct(">II")
_PROBE = struct.Struct(">BHIQ")
_PONG = struct.Struct(">BHIQI")
BIND_TOKEN_LEN = 16
_U32 = 0xFFFFFFFF
#: the types sealed in the checks' own pseq space (see the module docstring)
CHECK_TYPES = frozenset((PROBE, PONG))


def space_of(ptype: int) -> int:
    return 1 if ptype in CHECK_TYPES else 0


# --------------------------------------------------------------------------- keys

def ticket_digest(ticket: str) -> bytes:
    """sha256 of the desktop ticket: the HKDF salt both ends can compute."""
    return hashlib.sha256(ticket.encode("utf-8")).digest()


def keys(shared: bytes, digest: bytes) -> tuple[bytes, bytes]:
    """(h2v, v2h) lane keys from the X25519 shared secret and ``ticket_digest(ticket)``."""
    out = []
    for name in (b"h2v", b"v2h"):
        out.append(HKDF(algorithm=hashes.SHA256(), length=32, salt=digest,
                        info=b"anx-lane/1 " + name).derive(shared))
    return out[0], out[1]


def keypair() -> tuple[X25519PrivateKey, bytes]:
    """A fresh X25519 key for one lane, with its raw 32-byte public key."""
    private = X25519PrivateKey.generate()
    return private, private.public_key().public_bytes_raw()


def derive(private: X25519PrivateKey, peer_public: bytes, digest: bytes) -> tuple[bytes, bytes] | None:
    """(h2v, v2h) from our private key and the peer's public key; None for a bad public key."""
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(bytes(peer_public)))
    except (ValueError, TypeError):  # wrong length, or a low-order point (all-zero secret)
        return None
    return keys(shared, digest)


# --------------------------------------------------------------------------- header / sealing

@dataclass(frozen=True)
class Header:
    ptype: int
    dir: int
    sid: int
    pseq: int


def parse_header(packet: bytes) -> Header | None:
    """The cleartext header (what a relay routes on), or None if this is not a lane packet."""
    if not isinstance(packet, (bytes, bytearray, memoryview)):
        return None
    if not HEADER_LEN <= len(packet) <= MAX_PACKET:
        return None
    first, direction, sid, pseq = HEADER.unpack_from(packet)
    ptype = first & 0x0F
    if first & 0xF0 != MAGIC or ptype not in TYPES or direction not in (H2V, V2H):
        return None
    return Header(ptype, direction, sid, pseq)


def _nonce(direction: int, pseq: int, space: int = 0) -> bytes:
    return struct.pack(">BB2xQ", direction, space, pseq)


def seal(aead: ChaCha20Poly1305, direction: int, sid: int, pseq: int, ptype: int, body: bytes) -> bytes:
    """One sealed datagram. Raises ValueError for a caller error (bad type, body too long)."""
    if ptype not in TYPES or ptype == BIND:
        raise ValueError(f"cannot seal packet type {ptype}")
    if len(body) > MAX_BODY:
        raise ValueError(f"lane body of {len(body)} bytes exceeds {MAX_BODY}")
    if not 0 <= pseq <= MAX_PSEQ:
        raise ValueError("pseq out of range")
    header = HEADER.pack(MAGIC | ptype, direction, sid, pseq)
    return header + aead.encrypt(_nonce(direction, pseq, space_of(ptype)), bytes(body), header)


def open_packet(aead: ChaCha20Poly1305, packet: bytes) -> tuple[Header, bytes] | None:
    """(header, body) of an authentic sealed datagram, or None."""
    header = parse_header(packet)
    if header is None or header.ptype == BIND or len(packet) < HEADER_LEN + TAG_LEN:
        return None
    packet = bytes(packet)
    try:
        body = aead.decrypt(_nonce(header.dir, header.pseq, space_of(header.ptype)), packet[HEADER_LEN:],
                            packet[:HEADER_LEN])
    except InvalidTag:
        return None
    return header, body


class ReplayWindow:
    """Anti-replay over the last ``size`` (1024) sequence numbers (RFC 4303 style).

    ``check`` before decrypting (cheap reject), ``update`` only after the packet authenticated.
    """

    def __init__(self, size: int = 1024):
        self.size = size
        self.top: int | None = None
        self.mask = 0  # bit k set: top - k was seen

    def check(self, seq: int) -> bool:
        if self.top is None or seq > self.top:
            return True
        offset = self.top - seq
        return offset < self.size and not (self.mask >> offset) & 1

    def update(self, seq: int) -> bool:
        """Record ``seq``; False (and no change) if it is a replay or too old."""
        if not self.check(seq):
            return False
        if self.top is None:
            self.top, self.mask = seq, 1
        elif seq > self.top:
            shift = seq - self.top
            self.mask = ((self.mask << shift) | 1) & ((1 << self.size) - 1) if shift < self.size else 1
            self.top = seq
        else:
            self.mask |= 1 << (self.top - seq)
        return True


class LaneCipher:
    """Both directions of one lane for one side: assigns pseq, seals, opens, rejects replays.

    The pseq keeps counting when the lane switches candidate pairs, so a migration needs no
    new keys and the receiver's jitter buffer sees one sequence. The checks (PROBE / PONG) have
    their own sequence and replay window (``next_check_pseq``, ``check_replay``).
    """

    def __init__(self, sid: int, role: str, h2v: bytes, v2h: bytes, next_pseq: int = 0):
        if role not in (HOST, VIEWER):
            raise ValueError(f"unknown lane role {role!r}")
        self.sid = sid
        self.tx_dir = H2V if role == HOST else V2H
        self.rx_dir = V2H if role == HOST else H2V
        self._tx = ChaCha20Poly1305(h2v if role == HOST else v2h)
        self._rx = ChaCha20Poly1305(v2h if role == HOST else h2v)
        self.next_pseq = next_pseq
        self.replay = ReplayWindow()
        self.next_check_pseq = 0
        self.check_replay = ReplayWindow()

    def seal(self, ptype: int, body: bytes) -> bytes:
        check = ptype in CHECK_TYPES
        pseq = self.next_check_pseq if check else self.next_pseq
        if pseq > MAX_PSEQ:
            raise ValueError("lane pseq exhausted; negotiate a new lane")
        packet = seal(self._tx, self.tx_dir, self.sid, pseq, ptype, body)
        if check:
            self.next_check_pseq += 1
        else:
            self.next_pseq += 1
        return packet

    def seal_msg(self, msg) -> bytes:
        return self.seal(msg.ptype, msg.pack())

    def open(self, packet: bytes) -> tuple[int, int, bytes] | None:
        """(ptype, pseq, body), or None for a forged, foreign, misdirected or replayed packet."""
        header = parse_header(packet)
        if header is None or header.sid != self.sid or header.dir != self.rx_dir:
            return None
        replay = self.check_replay if header.ptype in CHECK_TYPES else self.replay
        if not replay.check(header.pseq):
            return None
        opened = open_packet(self._rx, packet)
        if opened is None:
            return None
        replay.update(header.pseq)
        return header.ptype, header.pseq, opened[1]

    def open_msg(self, packet: bytes):
        """(pseq, decoded message) or None."""
        opened = self.open(packet)
        if opened is None:
            return None
        msg = decode(opened[0], opened[2])
        return None if msg is None else (opened[1], msg)


# --------------------------------------------------------------------------- BIND (relay)

def bind_token(alloc_key: bytes, sid: int, role: int, expiry: int) -> bytes:
    """HMAC-SHA256(alloc_key, sid|role|expiry) truncated to 16 bytes."""
    msg = struct.pack(">QBI", sid, role, expiry)
    return hmac.new(alloc_key, msg, hashlib.sha256).digest()[:BIND_TOKEN_LEN]


def pack_bind(alloc_key: bytes, sid: int, role: int, expiry: int) -> bytes:
    """A BIND datagram for the relay; ``role`` is the sender's dir, ``expiry`` unix seconds."""
    if role not in (H2V, V2H) or not 0 <= expiry <= _U32:
        raise ValueError("bad BIND role or expiry")
    return HEADER.pack(MAGIC | BIND, role, sid, expiry) + bind_token(alloc_key, sid, role, expiry)


def verify_bind(alloc_key: bytes, packet: bytes, now: int) -> tuple[int, int] | None:
    """(sid, role) of a valid, unexpired BIND, else None."""
    header = parse_header(packet)
    if header is None or header.ptype != BIND or len(packet) != HEADER_LEN + BIND_TOKEN_LEN:
        return None
    if header.pseq < now:
        return None
    expected = bind_token(alloc_key, header.sid, header.dir, header.pseq)
    if not hmac.compare_digest(expected, bytes(packet[HEADER_LEN:])):
        return None
    return header.sid, header.dir


# --------------------------------------------------------------------------- inner bodies

@dataclass(frozen=True)
class Media:
    frame: int
    cap_ts: int
    idx: int
    count: int
    payload: bytes
    flags: int = 0
    gen: int = 0
    ptype = MEDIA

    @property
    def key(self) -> bool:
        return bool(self.flags & F_KEY)

    def pack(self) -> bytes:
        return _MEDIA.pack(self.flags, self.gen, self.frame, self.cap_ts, self.idx, self.count) + self.payload

    def rtx(self) -> "Media":
        """The same fragment marked as a retransmission (it is sealed under a new pseq)."""
        return replace(self, flags=self.flags | F_RTX)


@dataclass(frozen=True)
class Fec:
    frame: int
    cap_ts: int
    count: int
    base: int
    span: int
    stride: int
    j: int
    len_xor: int
    parity: bytes
    flags: int = 0
    gen: int = 0
    ptype = FEC

    def covers(self) -> range:
        return range(self.base + self.j, self.base + self.span, self.stride)

    def pack(self) -> bytes:
        return _FEC.pack(self.flags, self.gen, self.frame, self.cap_ts, self.count, self.base,
                         self.span, self.stride, self.j, self.len_xor) + self.parity


@dataclass(frozen=True)
class Nack:
    pseqs: tuple[int, ...]
    ptype = NACK

    def pack(self) -> bytes:
        items = []
        for pseq in sorted(set(self.pseqs)):
            if items and 0 < pseq - items[-1][0] <= 16:
                items[-1][1] |= 1 << (pseq - items[-1][0] - 1)
            else:
                items.append([pseq, 0])
        items = items[:(MAX_BODY - 2) // _NACK_ITEM.size]  # oldest first: nearest deadlines
        return struct.pack(">H", len(items)) + b"".join(_NACK_ITEM.pack(p, m) for p, m in items)


@dataclass(frozen=True)
class Feedback:
    jb_ms: int
    decode_ms: int
    recv_bytes: int
    recv_pkts: int
    lost_pkts: int
    samples: tuple[tuple[int, int], ...] = ()  # (pseq, arrival_ms) of recently received packets
    ptype = FB

    def pack(self) -> bytes:
        samples = self.samples[-MAX_FB_SAMPLES:]
        return (_FB.pack(min(self.jb_ms, 0xFFFF), min(self.decode_ms, 0xFFFF), self.recv_bytes & _U32,
                         self.recv_pkts & _U32, self.lost_pkts & _U32, len(samples))
                + b"".join(_FB_SAMPLE.pack(p & _U32, t & _U32) for p, t in samples))


@dataclass(frozen=True)
class Pli:
    req: int
    last_frame: int
    ptype = PLI

    def pack(self) -> bytes:
        return _PLI.pack(self.req, self.last_frame)


@dataclass(frozen=True)
class Probe:
    gen: int
    pair: int
    token: int
    ts_us: int
    padding: int = 0
    ptype = PROBE

    def pack(self) -> bytes:
        return _PROBE.pack(self.gen, self.pair, self.token, self.ts_us) + bytes(self.padding)


@dataclass(frozen=True)
class Pong:
    gen: int
    pair: int
    token: int
    echo_ts_us: int
    hold_us: int
    ptype = PONG

    def pack(self) -> bytes:
        return _PONG.pack(self.gen, self.pair, self.token, self.echo_ts_us, self.hold_us)


@dataclass(frozen=True)
class Bye:
    reason: int = 0
    ptype = BYE

    def pack(self) -> bytes:
        return bytes((self.reason,))


def _media(body: bytes) -> Media | None:
    if len(body) < _MEDIA.size or len(body) - _MEDIA.size > MAX_FRAG:
        return None
    flags, gen, frame, cap_ts, idx, count = _MEDIA.unpack_from(body)
    if not 0 < count <= MAX_FRAGS or idx >= count:
        return None
    return Media(frame, cap_ts, idx, count, bytes(body[_MEDIA.size:]), flags, gen)


def _fec(body: bytes) -> Fec | None:
    if len(body) < _FEC.size:
        return None
    flags, gen, frame, cap_ts, count, base, span, stride, j, len_xor = _FEC.unpack_from(body)
    if not (0 < count <= MAX_FRAGS and span > 0 and base + span <= count
            and 0 < stride and j < stride and j < span):
        return None
    return Fec(frame, cap_ts, count, base, span, stride, j, len_xor, bytes(body[_FEC.size:]), flags, gen)


def _nack(body: bytes) -> Nack | None:
    if len(body) < 2:
        return None
    (n,) = struct.unpack_from(">H", body)
    if len(body) != 2 + n * _NACK_ITEM.size:
        return None
    pseqs = []
    for k in range(n):
        pseq, mask = _NACK_ITEM.unpack_from(body, 2 + k * _NACK_ITEM.size)
        pseqs.append(pseq)
        pseqs.extend(pseq + b + 1 for b in range(16) if mask >> b & 1)
    return Nack(tuple(sorted(set(pseqs))))


def _feedback(body: bytes) -> Feedback | None:
    if len(body) < _FB.size:
        return None
    jb, decode_ms, rbytes, rpkts, lost, n = _FB.unpack_from(body)
    if len(body) != _FB.size + n * _FB_SAMPLE.size:
        return None
    samples = tuple(_FB_SAMPLE.unpack_from(body, _FB.size + k * _FB_SAMPLE.size) for k in range(n))
    return Feedback(jb, decode_ms, rbytes, rpkts, lost, samples)


def _fixed(cls, layout: struct.Struct, exact: bool = True):
    def parse(body: bytes):
        if len(body) < layout.size or (exact and len(body) != layout.size):
            return None
        fields = layout.unpack_from(body)
        if cls is Probe:
            return Probe(*fields, padding=len(body) - layout.size)
        return cls(*fields)
    return parse


_DECODERS = {
    MEDIA: _media,
    FEC: _fec,
    NACK: _nack,
    FB: _feedback,
    PLI: _fixed(Pli, _PLI),
    PROBE: _fixed(Probe, _PROBE, exact=False),
    PONG: _fixed(Pong, _PONG),
    BYE: _fixed(Bye, struct.Struct(">B")),
}


def decode(ptype: int, body: bytes):
    """The message dataclass for an opened body, or None if it is malformed."""
    parser = _DECODERS.get(ptype)
    return None if parser is None else parser(bytes(body))


# --------------------------------------------------------------------------- fragmenting / FEC

def fragment(au: bytes, frame: int, cap_ts: int, *, key: bool = False, reset: bool = False,
             gen: int = 0, max_frag: int = MAX_FRAG) -> list[Media]:
    """Split one access unit into MEDIA fragments of at most ``max_frag`` payload bytes."""
    if not 0 < max_frag <= MAX_FRAG:
        raise ValueError("bad fragment size")
    count = max(1, -(-len(au) // max_frag))
    if count > MAX_FRAGS:
        raise ValueError(f"access unit of {len(au)} bytes needs more than {MAX_FRAGS} fragments")
    flags = (F_KEY if key else 0) | (F_RESET_CTX if reset else 0)
    au = bytes(au)
    return [Media(frame & _U32, cap_ts & _U32, i, count, au[i * max_frag:(i + 1) * max_frag], flags, gen)
            for i in range(count)]


def _xor(chunks) -> bytes:
    chunks = list(chunks)
    width = max(len(c) for c in chunks)
    acc = 0
    for c in chunks:
        acc ^= int.from_bytes(c.ljust(width, b"\0"), "big")
    return acc.to_bytes(width, "big")


def fec_for(frags: list[Media], group: int = 10, parities: int = 1) -> list[Fec]:
    """Parity packets for a whole frame: per run of ``group`` fragments, ``parities``
    interleaved XOR parities (parity j covers every ``parities``-th fragment from j), so two
    parities recover a burst of two adjacent losses in a group."""
    if not frags or group < 1 or not 1 <= parities <= min(group, 255):
        raise ValueError("bad FEC parameters")
    first = frags[0]
    count = first.count
    if len(frags) != count or [f.idx for f in frags] != list(range(count)):
        raise ValueError("fec_for needs every fragment of one frame, in order")
    out = []
    for base in range(0, count, group):
        span = min(group, count - base)
        for j in range(min(parities, span)):
            covered = [frags[i] for i in range(base + j, base + span, parities)]
            len_xor = 0
            for f in covered:
                len_xor ^= len(f.payload)
            out.append(Fec(first.frame, first.cap_ts, count, base, span, parities, j, len_xor,
                           _xor(f.payload for f in covered), first.flags & _FRAME_FLAGS, first.gen))
    return out


@dataclass(frozen=True)
class Frame:
    frame: int
    cap_ts: int
    data: bytes
    flags: int = 0
    gen: int = 0
    recovered: int = 0  # fragments rebuilt from FEC

    @property
    def key(self) -> bool:
        return bool(self.flags & F_KEY)

    @property
    def reset(self) -> bool:
        return bool(self.flags & F_RESET_CTX)


class _Partial:
    __slots__ = ("count", "cap_ts", "flags", "gen", "frags", "fecs", "recovered")

    def __init__(self, count: int, cap_ts: int, flags: int, gen: int):
        self.count, self.cap_ts, self.flags, self.gen = count, cap_ts, flags & _FRAME_FLAGS, gen
        self.frags: dict[int, bytes] = {}
        self.fecs: dict[tuple[int, int, int, int], Fec] = {}
        self.recovered = 0


class Reassembler:
    """Collects MEDIA and FEC packets into whole access units, rebuilding lost fragments.

    ``push`` returns the completed ``Frame`` once (later duplicates of a finished frame are
    ignored). Packets that contradict what a frame already has (count, cap_ts, key flag) are
    dropped. At most ``max_pending`` incomplete frames are kept; the oldest go first.
    """

    def __init__(self, max_pending: int = 64, remember: int = 256):
        self.max_pending = max_pending
        self.remember = remember
        self.pending: dict[int, _Partial] = {}
        self.done: dict[int, None] = {}  # insertion-ordered set of finished/dropped frames

    def push(self, msg) -> Frame | None:
        if not isinstance(msg, (Media, Fec)) or msg.frame in self.done:
            return None
        part = self.pending.get(msg.frame)
        if part is None:
            part = _Partial(msg.count, msg.cap_ts, msg.flags, msg.gen)
            self.pending[msg.frame] = part
            while len(self.pending) > self.max_pending:
                self._finish(min(self.pending))
        elif (part.count != msg.count or part.cap_ts != msg.cap_ts
              or part.flags != msg.flags & _FRAME_FLAGS or part.gen != msg.gen):
            return None
        if msg.frame not in self.pending:  # evicted itself: it was the oldest
            return None
        if isinstance(msg, Media):
            part.frags.setdefault(msg.idx, msg.payload)
        else:
            slot = (msg.base, msg.span, msg.stride, msg.j)
            # A sender needs at most one parity per fragment; more is a broken peer.
            if slot not in part.fecs and len(part.fecs) < part.count + 16:
                part.fecs[slot] = msg
        self._recover(part)
        if len(part.frags) < part.count:
            return None
        data = b"".join(part.frags[i] for i in range(part.count))
        self._finish(msg.frame)
        return Frame(msg.frame, part.cap_ts, data, part.flags, part.gen, part.recovered)

    def _recover(self, part: _Partial) -> None:
        progress = True
        while progress and len(part.frags) < part.count:
            progress = False
            for fec in part.fecs.values():
                missing = [i for i in fec.covers() if i not in part.frags]
                if len(missing) != 1:
                    continue
                known = [part.frags[i] for i in fec.covers() if i in part.frags]
                length = fec.len_xor
                for chunk in known:
                    length ^= len(chunk)
                if length > len(fec.parity) or any(len(c) > len(fec.parity) for c in known):
                    continue  # inconsistent parity: never guess
                part.frags[missing[0]] = _xor([fec.parity, *known])[:length]
                part.recovered += 1
                progress = True

    def _finish(self, frame: int) -> None:
        self.pending.pop(frame, None)
        self.done[frame] = None
        while len(self.done) > self.remember:
            del self.done[next(iter(self.done))]

    def missing(self, frame: int) -> list[int] | None:
        """Fragment indices still missing for a pending frame (None if not pending)."""
        part = self.pending.get(frame)
        if part is None:
            return None
        return [i for i in range(part.count) if i not in part.frags]

    def drop(self, frame: int) -> None:
        """Give up on a frame (deadline missed); its late packets are then ignored."""
        self._finish(frame)

    def drop_before(self, frame: int) -> list[int]:
        """Give up on every pending frame older than ``frame``; returns the ones dropped."""
        old = sorted(f for f in self.pending if f < frame)
        for f in old:
            self._finish(f)
        return old
