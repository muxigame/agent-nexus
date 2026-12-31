"""Low-latency, loss-resilient interactive channel for remote terminals (``term-fast/1``).

On high-loss cross-border links (e.g. 12.7% packet loss + 220ms RTT), a single reliable TCP/QUIC
stream stalls interactive keystrokes and echoes for 500-900ms whenever a single packet drops and
waits for PTO retransmission.

This module rides over the existing non-HoL ``muxi-p2p`` datagram bridge (``LaneEndpoint``) using
the session's ticket-derived ChaCha20-Poly1305 keys (``lane_wire.LaneCipher``):
- Every datagram carries ``ack_seq`` + up to 3 consecutive unacked chunks (piggyback redundancy).
- Interactive small chunks (<= 320 bytes) are sent with 2-3 redundant copies (0.2%-1.6% loss rate
  under 12.7% link loss, < 5 KB/s bandwidth overhead), pinning keystroke echo P95 to physical RTT.
- Unacked chunks are retransmitted on a timer so delivery is strictly ordered and 100% reliable.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
import struct
import time
from collections import OrderedDict

from . import lane_wire as lw

log = logging.getLogger(__name__)

MAX_CHUNK = 320
MAX_PIGGYBACK = 3
HEADER = struct.Struct(">IB")  # ack_seq, count
ITEM = struct.Struct(">IH")    # seq, length
RTX_INTERVAL = 0.12
#: the caller says hello until it hears the host: after HELLO_S, then twice as long each time, at most HELLO_MAX_S
HELLO_S, HELLO_MAX_S = 0.25, 5.0


def derive_keys(ticket: str) -> tuple[bytes, bytes]:
    """Derive (h2v, v2h) 32-byte ChaCha20-Poly1305 keys from the per-session terminal ticket."""
    digest = lw.ticket_digest(ticket)
    salt = hashlib.sha256(b"anx-term-fast/1:" + digest).digest()
    return lw.keys(salt, digest)


class TermFastCore:
    """Pure sans-IO ordered reliable redundant datagram state machine (easy to benchmark & unit test)."""

    def __init__(self, cipher: lw.LaneCipher, *, copies: int = 2, rtx_interval: float = RTX_INTERVAL):
        self.cipher = cipher
        self.copies = max(1, min(3, copies))
        self.rtx_interval = rtx_interval
        self.next_tx_seq = 1
        self.tx_unacked: OrderedDict[int, tuple[bytes, float]] = OrderedDict()  # seq -> (data, last_sent)
        self.next_rx_seq = 1
        self.rx_buf: dict[int, bytes] = {}
        self.ack_dirty = False
        self.stats = {"tx_pkts": 0, "tx_bytes": 0, "rx_pkts": 0, "rx_dups": 0, "rtx": 0}

    def send(self, data: bytes, now: float) -> list[bytes]:
        """Queue ``data`` (split into <= MAX_CHUNK pieces) and return sealed redundant datagrams to transmit."""
        out: list[bytes] = []
        for off in range(0, len(data), MAX_CHUNK):
            piece = data[off:off + MAX_CHUNK]
            seq = self.next_tx_seq
            self.next_tx_seq += 1
            self.tx_unacked[seq] = (piece, now)
            out.extend(self._pack_tail(now, copies=self.copies))
        return out

    def _pack_tail(self, now: float, *, copies: int = 1) -> list[bytes]:
        items = list(self.tx_unacked.items())[-MAX_PIGGYBACK:]
        for seq, (piece, _) in items:
            self.tx_unacked[seq] = (piece, now)
        body = bytearray(HEADER.pack(self.next_rx_seq - 1, len(items)))
        for seq, (piece, _) in items:
            body.extend(ITEM.pack(seq, len(piece)))
            body.extend(piece)
        self.ack_dirty = False
        packets = []
        raw = bytes(body)
        for _ in range(copies):
            pkt = self.cipher.seal(lw.MEDIA, raw)
            self.stats["tx_pkts"] += 1
            self.stats["tx_bytes"] += len(pkt)
            packets.append(pkt)
        return packets

    def on_datagram(self, packet: bytes, now: float) -> tuple[list[bytes], list[bytes]]:
        """Process one incoming datagram. Returns ``(ordered_payloads, immediate_ack_packets)``."""
        opened = self.cipher.open(packet)
        if opened is None:
            return [], []
        ptype, _pseq, body = opened
        if ptype != lw.MEDIA or len(body) < HEADER.size:
            return [], []
        self.stats["rx_pkts"] += 1
        ack_seq, count = HEADER.unpack_from(body, 0)
        # Drop all sent chunks confirmed by peer's cumulative ack_seq
        for seq in [s for s in self.tx_unacked if s <= ack_seq]:
            del self.tx_unacked[seq]
        off = HEADER.size
        got_new = False
        for _ in range(min(count, MAX_PIGGYBACK)):
            if off + ITEM.size > len(body):
                break
            seq, length = ITEM.unpack_from(body, off)
            off += ITEM.size
            if off + length > len(body):
                break
            chunk = bytes(body[off:off + length])
            off += length
            if seq < self.next_rx_seq or seq in self.rx_buf:
                self.stats["rx_dups"] += 1
            else:
                self.rx_buf[seq] = chunk
                got_new = True
        delivered = self._in_order()
        if count > 0 or got_new:
            self.ack_dirty = True
        acks = self._pack_ack(now) if got_new and not self.tx_unacked else []
        return delivered, acks

    def _in_order(self) -> list[bytes]:
        delivered: list[bytes] = []
        while self.next_rx_seq in self.rx_buf:
            delivered.append(self.rx_buf.pop(self.next_rx_seq))
            self.next_rx_seq += 1
        return delivered

    def hand_over(self) -> bytes:
        """What the peer has not confirmed, numbered, for a reliable stream to deliver (:meth:`take`); the core
        is done with it."""
        body = b"".join(ITEM.pack(seq, len(piece)) + piece for seq, (piece, _) in self.tx_unacked.items())
        self.tx_unacked.clear()
        return body

    def take(self, body: bytes) -> list[bytes]:
        """The peer's :meth:`hand_over`: what of it had not arrived, in order."""
        off = 0
        while off + ITEM.size <= len(body):
            seq, length = ITEM.unpack_from(body, off)
            off += ITEM.size + length
            if seq >= self.next_rx_seq:
                self.rx_buf.setdefault(seq, bytes(body[off - length:off]))
        return self._in_order()

    def _pack_ack(self, now: float) -> list[bytes]:
        self.ack_dirty = False
        pkt = self.cipher.seal(lw.MEDIA, HEADER.pack(self.next_rx_seq - 1, 0))
        self.stats["tx_pkts"] += 1
        self.stats["tx_bytes"] += len(pkt)
        return [pkt]

    def poll(self, now: float) -> list[bytes]:
        """Retransmit any unacked chunks whose timer expired, or flush a pending ACK."""
        out: list[bytes] = []
        due = [seq for seq, (_, sent_at) in self.tx_unacked.items() if now - sent_at >= self.rtx_interval]
        if due:
            batch = list(self.tx_unacked.items())[:MAX_PIGGYBACK]
            for seq, (piece, _) in batch:
                self.tx_unacked[seq] = (piece, now)
            body = bytearray(HEADER.pack(self.next_rx_seq - 1, len(batch)))
            for seq, (piece, _) in batch:
                body.extend(ITEM.pack(seq, len(piece)))
                body.extend(piece)
            pkt = self.cipher.seal(lw.MEDIA, bytes(body))
            self.stats["tx_pkts"] += 1
            self.stats["tx_bytes"] += len(pkt)
            self.stats["rtx"] += 1
            self.ack_dirty = False
            out.append(pkt)
        elif self.ack_dirty:
            out.extend(self._pack_ack(now))
        return out


class TermFastLink:
    """Asyncio adapter wiring :class:`TermFastCore` onto a shared :class:`lane.LaneEndpoint`."""

    def __init__(self, endpoint, sid: int, role: str, ticket: str, dest: tuple[str, int] | None, *, copies: int = 3):
        self.endpoint = endpoint
        self.sid = sid
        self.role = role
        self.dest = dest
        h2v, v2h = derive_keys(ticket)
        self.cipher = lw.LaneCipher(sid, role, h2v, v2h)
        self.core = TermFastCore(self.cipher, copies=copies)
        self.rx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.ready = asyncio.Event()
        #: the tunnel under it is gone (:meth:`pause`): the stream takes everything until :meth:`go_on`
        self.paused = False
        self._hello: list[float] | None = None  # the caller, from go_on(): [when to say hello next, the wait after it]
        self.closed = False
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self.endpoint.register(self.sid, self.cipher.rx_dir, self._on_packet)
        self._task = asyncio.get_running_loop().create_task(self._rtx_loop())

    def _on_packet(self, data: bytes, addr) -> None:
        if self.closed:
            return
        now = time.monotonic()
        delivered, acks = self.core.on_datagram(data, now)
        if self.core.stats["rx_pkts"] > 0:
            known, self.dest = self.dest == (addr[0], addr[1]) and self.ready.is_set(), (addr[0], addr[1])
            if not self.paused:
                self.ready.set()
                if self.role == lw.HOST and not known:
                    self.ping()  # the caller hears that this way works
        for chunk in delivered:
            self.rx_queue.put_nowait(chunk)
        if self.dest is not None:
            for pkt in acks:
                self.endpoint.sendto(pkt, self.dest)

    def send(self, data: bytes) -> bool:
        if self.closed or self.dest is None:
            return False
        for pkt in self.core.send(data, time.monotonic()):
            self.endpoint.sendto(pkt, self.dest)
        return True

    def takes(self, data: bytes) -> bool:
        """Whether ``data`` should go this way: small, and the other side has been heard."""
        return self.ready.is_set() and len(data) <= MAX_CHUNK

    def pause(self) -> bytes:
        """Its tunnel dropped: no more datagrams until :meth:`go_on`; gives what the peer has not confirmed."""
        self.paused = True
        self.ready.clear()
        return self.core.hand_over()

    def take(self, body: bytes) -> list[bytes]:
        return self.core.take(body)

    def go_on(self, dest: tuple[str, int] | None = None) -> None:
        """There is a tunnel (again): ``dest`` its near end (the caller's side; the host learns it from what arrives)."""
        self.paused = False
        if dest is not None:
            self.dest, self._hello = dest, [0.0, HELLO_S]
            self.ping()

    def ping(self) -> None:
        """Send an empty ACK/hello packet to open the peer's return address."""
        if self.closed or self.dest is None:
            return
        for pkt in self.core._pack_ack(time.monotonic()):
            self.endpoint.sendto(pkt, self.dest)

    async def _rtx_loop(self) -> None:
        try:
            while not self.closed:
                await asyncio.sleep(0.03)
                now = time.monotonic()
                if self._hello is not None and not self.paused and not self.ready.is_set() and now >= self._hello[0]:
                    self.ping()
                    self._hello = [now + self._hello[1], min(self._hello[1] * 2, HELLO_MAX_S)]
                if self.dest is not None:
                    for pkt in self.core.poll(now):
                        self.endpoint.sendto(pkt, self.dest)
        except asyncio.CancelledError:
            pass

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.endpoint.unregister(self.sid, self.cipher.rx_dir, self._on_packet)
        if self._task is not None:
            self._task.cancel()
