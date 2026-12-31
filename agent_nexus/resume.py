"""Resumable session streams (``resume/1``): a remote-hub session that survives a change of transport.

A desktop or terminal session starts on whatever path was ready first (often a relay) and should move to the
direct tunnel once the punch gets through, without the viewer reconnecting; a relay that dies
mid-session should cost a re-dial through the next one, not the session. ``ResumableStream`` sits on
top of the end-to-end reader/writer (``e2e.py``) and below the service, which sees an ordinary
reader/writer pair (:attr:`ResumableStream.reader`, :attr:`ResumableStream.writer`).

Wire format, inside the sealed records::

    u8 type | u32 length (big endian) | body
    type 0 DATA   -- service bytes
    type 1 ACK    -- u64: the bytes of DATA received so far (sent every ACK_BYTES or ACK_DELAY)
    type 2 RESUME -- reserved (the resume handshake is the new stream's hello line, see below)
    type 3 END    -- the service closed its side: the session is over, nothing to resume

Each side keeps what it wrote and the peer has not acknowledged (the replay buffer, at most
REPLAY_MAX bytes: older bytes are dropped, and a resume that would need them is refused -- the
session then stays on the transport it has).

Moving to another transport (remote.DesktopSession.migrate): the caller takes a *fresh* ticket from
the gateway (single use: the gateway's policy applies to the move as to the first stream) and opens::

    ANX-REMOTE/2 {"service": "resume", "tid": <digest of the new ticket>, "sid": ..., "rx": ...,
                  "proof": HMAC-SHA256(key "resume" of the session's current ticket, "resume|" sid "|" rx)}

The target checks the ticket (one of its own, unused, issued to this same caller for the session's
service), that the sid is a live session of that caller and the proof, and answers READY ``{"rx"}``
(sealed with the new ticket's keys, so no nonce is ever reused). Both sides then send what the
other has not received and carry on on the new transport; the old one is closed after DRAIN_S.

A transport that drops (not END) leaves the session detached: the target waits DETACH_WAIT_S (a terminal:
TERMINAL_HOLD_S) for a resume before it ends the session; the caller re-dials meanwhile (remote.ResumableSession).

The sid is a random 128-bit value the target sends in its first sealed record (READY ``{"sid"}``).
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import hmac
import logging
import secrets
import struct
from typing import Callable

from . import e2e

log = logging.getLogger(__name__)
FEATURE = "resume/1"
DATA, ACK, RESUME, END = 0, 1, 2, 3
ACK_BYTES = 64 * 1024
ACK_DELAY = 0.2
REPLAY_MAX = 4 * 1024 * 1024
#: drain() waits for acknowledgements while more than this share of REPLAY_MAX is unacknowledged
UNACKED_SHARE = 0.75
#: service bytes per DATA frame (a bigger write goes as several)
CHUNK = 256 * 1024
FRAME_MAX = CHUNK + 64
#: the pump stops reading the transport while the service has more than this unread and is not waiting
#: for more (the peer's writes then back up on the transport, as on a plain stream: acknowledgements never
#: run further ahead of the service than this, or than the one message it is reading)
RX_BUFFER_MAX = 1024 * 1024
#: how long a detached session waits for a resume before it ends
DETACH_WAIT_S = 15.0
#: a terminal's shell waits longer: what runs in it may be an installation (remote.TerminalSession)
TERMINAL_HOLD_S = 300.0
#: how long the old transport stays open after a move (what it still carries is replayed anyway)
DRAIN_S = 2.0

ATTACHED, FROZEN, DETACHED, CLOSED = "attached", "frozen", "detached", "closed"


def new_sid() -> str:
    return secrets.token_hex(16)


def valid_sid(sid) -> bool:
    return isinstance(sid, str) and len(sid) == 32 and all(c in "0123456789abcdef" for c in sid)


def proof(ticket: str, sid: str, rx: int) -> str:
    """The caller's proof that it holds the session's ticket: HMAC under a key of its own label (not an AEAD
    key of the stream)."""
    return hmac.new(e2e.key(ticket, b"resume"), f"resume|{sid}|{int(rx)}".encode("ascii"), hashlib.sha256).hexdigest()


def check_proof(ticket: str, sid: str, rx: int, given) -> bool:
    return isinstance(given, str) and hmac.compare_digest(proof(ticket, sid, rx), given)


class _Reader(asyncio.StreamReader):
    """What the service reads: DATA bodies, in order, across transports. ``resume_hooks``: callables run
    after every move to a new transport (vnc.Session asks for a key frame there)."""

    def __init__(self):
        super().__init__(limit=FRAME_MAX * 4)
        self.resume_hooks: list[Callable[[], None]] = []
        #: set when the service read some of what is buffered (the pump waits on it: RX_BUFFER_MAX)
        self.consumed = asyncio.Event()

    def buffered(self) -> int:
        return len(getattr(self, "_buffer", b""))

    def waiting(self) -> bool:
        """The service waits for more than is buffered (a readexactly of a big message): feed it on."""
        return getattr(self, "_waiter", None) is not None

    def _maybe_resume_transport(self):  # asyncio calls this after every read that took bytes
        super()._maybe_resume_transport()
        self.consumed.set()

    async def _wait_for_data(self, func_name):  # asyncio: a read needs more than is buffered
        self.consumed.set()
        await super()._wait_for_data(func_name)


class _Writer:
    """What the service writes to: the asyncio StreamWriter subset the remote-hub services use."""

    def __init__(self, stream: "ResumableStream"):
        self._stream = stream

    def write(self, data: bytes) -> None:
        self._stream._write(data)

    async def drain(self) -> None:
        await self._stream._drain()

    async def drain_timed(self, timing, row) -> None:
        await self._stream._drain(timing, row)

    def close(self) -> None:
        self._stream.close()

    async def wait_closed(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self._stream.state == CLOSED

    def get_extra_info(self, name, default=None):
        writer = self._stream._writer
        return writer.get_extra_info(name, default) if writer is not None else default

    def can_write_eof(self) -> bool:
        return False


class ResumableStream:
    """One session's byte stream over a replaceable transport (see the module doc).

    ``reader``/``writer``: the transport (end-to-end reader/writer); ``sid``: the session id; ``role``:
    e2e.CALLER or e2e.TARGET. ``on_detach(stream)``: called when the transport drops (not END) -- the
    target just waits (``detach_wait``), the caller re-dials. After ``detach_wait`` without a resume the
    session ends: the service reads EOF, its writes fail."""

    def __init__(self, reader, writer, sid: str, role: str, *, replay_max: int = REPLAY_MAX,
                 detach_wait: float = DETACH_WAIT_S, on_detach: Callable[["ResumableStream"], None] | None = None):
        self.sid, self.role = sid, role
        self.replay_max = replay_max
        self.detach_wait = detach_wait
        self.on_detach = on_detach
        self.reader = _Reader()
        if getattr(reader, "_wire_ranges", None) is not None:
            from .host_wire_timing import WireRanges
            self.reader._wire_ranges = WireRanges()
        self.writer = _Writer(self)
        #: service bytes written (``tx``) / received (``rx``); the replay buffer holds [base, tx)
        self.tx = self.rx = 0
        self.base = 0
        self.replay: collections.deque[bytes] = collections.deque()
        self.replay_size = 0
        #: bytes sent on the current transport; the peer's last acknowledgement; our last one
        self.sent = 0
        self.peer_acked = 0
        self.rx_acked = 0
        self.state = ATTACHED
        self.ended = False
        self.swaps = 0
        self._reader = reader
        self._writer = writer
        self._attached = asyncio.Event()
        self._attached.set()
        self._closed = asyncio.Event()
        self._acked = asyncio.Event()
        self._thaw = asyncio.Event()
        self._dead_while_frozen = False
        self._ack_timer: asyncio.TimerHandle | None = None
        self._teardown: asyncio.TimerHandle | None = None
        self._done: dict[int, asyncio.Future] = {}
        self._pump_task = self._start_pump(reader)

    # -- the transport
    def _start_pump(self, reader) -> asyncio.Task:
        loop = asyncio.get_running_loop()
        self._done[id(reader)] = loop.create_future()
        return loop.create_task(self._pump(reader))

    def transport_done(self, reader) -> asyncio.Future:
        """Resolves when this stream no longer uses the transport read by ``reader`` (moved on, dropped,
        or the session ended): the hub keeps that transport's connection open until then."""
        future = self._done.get(id(reader))
        if future is None:
            future = asyncio.get_running_loop().create_future()
            future.set_result(None)
        return future

    async def _pump(self, reader) -> None:
        try:
            while True:
                head = await reader.readexactly(5)
                kind, size = struct.unpack(">BI", head)
                if size > FRAME_MAX:
                    raise ValueError("resume frame too large")
                body = await reader.readexactly(size)
                while self.state == FROZEN and self._reader is reader:
                    # a move is being negotiated: what this transport still brings is replayed on the
                    # new one -- held here, and taken only if the move fails (thaw)
                    await self._thaw.wait()
                if self._reader is not reader or self.state == CLOSED:
                    return
                mapping = getattr(self.reader, "_wire_ranges", None)
                if mapping is not None and kind == DATA and body:
                    from .host_wire_timing import consumed
                    from time import perf_counter_ns
                    endpoint = consumed(reader)
                    matched = reader._wire_ranges.find(endpoint-5-size, endpoint) if endpoint is not None else None
                    if matched is None:
                        mapping.append(size, None, None, None, None, self.swaps, False, accepted_ns=perf_counter_ns())
                    else:
                        start, end, raw, auth, _, exact, port = matched
                        mapping.append(size, start, end, raw, auth, self.swaps, exact, port, accepted_ns=perf_counter_ns())
                self._frame(kind, body)
                if kind == END:
                    return
                while self.reader.buffered() > RX_BUFFER_MAX and not self.reader.waiting() \
                        and self._reader is reader and self.state not in (CLOSED, FROZEN):
                    # the service is not reading: stop taking more (no unbounded buffer behind it)
                    self.reader.consumed.clear()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.reader.consumed.wait(), 1.0)
        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError, struct.error):
            pass
        finally:
            done = self._done.pop(id(reader), None)
            if done is not None and not done.done():
                done.set_result(None)
        if self._reader is reader:
            self._lost()

    def _frame(self, kind: int, body: bytes) -> None:
        if kind == DATA:
            if not body:
                return
            self.reader.feed_data(body)
            self.rx += len(body)
            if self.rx - self.rx_acked >= ACK_BYTES:
                self._send_ack()
            elif self._ack_timer is None:
                self._ack_timer = asyncio.get_running_loop().call_later(ACK_DELAY, self._send_ack)
        elif kind == ACK and len(body) == 8:
            (acked,) = struct.unpack(">Q", body)
            if self.peer_acked < acked <= self.tx:
                self.peer_acked = acked
                self._trim(acked)
                self._acked.set()
        elif kind == END:
            self.ended = True
            self.reader.feed_eof()

    def _send_ack(self) -> None:
        if self._ack_timer is not None:
            self._ack_timer.cancel()
            self._ack_timer = None
        if self.state != ATTACHED or self.rx == self.rx_acked:
            return
        self.rx_acked = self.rx
        self._raw(ACK, struct.pack(">Q", self.rx))

    def _raw(self, kind: int, body: bytes) -> None:
        try:
            self._writer.write(struct.pack(">BI", kind, len(body)) + body)
        except Exception:  # noqa: BLE001 -- a broken transport shows up on the reading side
            pass

    def _trim(self, upto: int) -> None:
        """Drop replay bytes below ``upto`` (the peer has them)."""
        while self.replay and self.base < upto:
            chunk = self.replay[0]
            if self.base + len(chunk) <= upto:
                self.replay.popleft()
                self.base += len(chunk)
                self.replay_size -= len(chunk)
            else:
                cut = upto - self.base
                self.replay[0] = chunk[cut:]
                self.base += cut
                self.replay_size -= cut
        if not self.replay:
            self.base = max(self.base, min(upto, self.tx))

    def _replay_from(self, offset: int):
        """The replay bytes from ``offset`` (base <= offset <= tx), in chunks."""
        at = self.base
        for chunk in self.replay:
            end = at + len(chunk)
            if end > offset:
                yield chunk[max(0, offset - at):]
            at = end

    def can_resume(self, peer_rx) -> bool:
        """The peer, having received ``peer_rx`` bytes, can be given the rest from the replay buffer."""
        return isinstance(peer_rx, int) and not isinstance(peer_rx, bool) and self.base <= peer_rx <= self.tx \
            and self.state != CLOSED and not self.ended

    def can_migrate(self) -> bool:
        """Whatever the peer has received, it is at least what it acknowledged: a move can only be
        refused for want of replay bytes when those are gone already."""
        return self.state in (ATTACHED, DETACHED) and not self.ended and self.base <= self.peer_acked

    # -- the service's side
    def _write(self, data: bytes) -> None:
        if self.state == CLOSED or not data:
            return
        data = bytes(data)
        for start in range(0, len(data), CHUNK):
            chunk = data[start:start + CHUNK]
            self.replay.append(chunk)
            self.replay_size += len(chunk)
            self.tx += len(chunk)
            if self.state == ATTACHED:
                self._raw(DATA, chunk)
                self.sent = self.tx
        while self.replay_size > self.replay_max and self.replay:
            chunk = self.replay.popleft()
            self.replay_size -= len(chunk)
            self.base += len(chunk)
        if self.base > self.sent and self.state != ATTACHED:
            # bytes the peer never got are gone: no resume can ever deliver them
            log.info("remote session %s: replay buffer overflowed while detached; ending it", self.sid[:8])
            self.abort()

    async def _drain(self, timing=None, row=None) -> None:
        while True:
            if self.state == CLOSED:
                raise ConnectionResetError("the session ended")
            if self.state == ATTACHED:
                writer = self._writer
                try:
                    started = timing.now() if timing is not None else None
                    try:
                        await writer.drain()
                    finally:
                        if timing is not None:
                            timing.accumulate(row, "transport_drain", started)
                except (ConnectionError, OSError):
                    if self._writer is writer and self.state == ATTACHED:
                        await asyncio.sleep(0)  # the pump sees the drop and detaches
                        if self._writer is writer and self.state == ATTACHED:
                            raise
                    continue
                if self.tx - self.peer_acked <= self.replay_max * UNACKED_SHARE:
                    return
                # more on the way than the replay buffer should hold: wait for the peer's
                # acknowledgements, so a move stays possible (a writer that never drains can still
                # overflow it, and then a move is refused)
                self._acked.clear()
                acked = asyncio.ensure_future(self._acked.wait())
                closed = asyncio.ensure_future(self._closed.wait())
                started = timing.now() if timing is not None else None
                try:
                    await asyncio.wait({acked, closed}, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if timing is not None:
                        timing.accumulate(row, "ack_wait", started)
                    acked.cancel()
                    closed.cancel()
                continue
            attached = asyncio.ensure_future(self._attached.wait())
            closed = asyncio.ensure_future(self._closed.wait())
            started = timing.now() if timing is not None else None
            try:
                await asyncio.wait({attached, closed}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if timing is not None:
                    timing.accumulate(row, "attach_wait", started)
                attached.cancel()
                closed.cancel()

    def close(self) -> None:
        """The service is done: END to the peer (no resume of this session), the transport closed."""
        if self.state == CLOSED:
            return
        if self.state == ATTACHED and not self.ended:
            self._raw(END, b"")
        self._finish()

    def abort(self) -> None:
        """End the session without END (a detached session nobody resumed)."""
        if self.state != CLOSED:
            self._finish()

    def _finish(self) -> None:
        self.state = CLOSED
        for timer in (self._ack_timer, self._teardown):
            if timer is not None:
                timer.cancel()
        self._ack_timer = self._teardown = None
        self._attached.clear()
        self._closed.set()
        self._thaw.set()
        if self._exception_free():
            self.reader.feed_eof()
        if self._pump_task is not None and not self._pump_task.done() \
                and self._pump_task is not asyncio.current_task():
            self._pump_task.cancel()
        writer = self._writer
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
        for future in self._done.values():
            if not future.done():
                future.set_result(None)

    def _exception_free(self) -> bool:
        return self.reader.exception() is None and not self.reader.at_eof()

    # -- moving
    def _lost(self) -> None:
        """The transport dropped without END."""
        if self.state == CLOSED or self.ended:
            if self.ended and self.state != CLOSED:
                self._finish()
            return
        if self.state == FROZEN:
            self._dead_while_frozen = True  # decided when the move succeeds or fails
            return
        self.state = DETACHED
        self._attached.clear()
        log.info("remote session %s: transport dropped; waiting %.0f s for a resume", self.sid[:8], self.detach_wait)
        self._teardown = asyncio.get_running_loop().call_later(self.detach_wait, self._expire)
        if self.on_detach is not None:
            try:
                self.on_detach(self)
            except Exception:  # noqa: BLE001
                log.exception("remote session: on_detach failed")

    def _expire(self) -> None:
        self._teardown = None
        if self.state == DETACHED:
            log.info("remote session %s: no resume within %.0f s; ending it", self.sid[:8], self.detach_wait)
            self.abort()

    def freeze(self) -> None:
        """Stop using the transport for the moment (a move is being negotiated): ``rx`` stays what it is
        now, writes wait in the replay buffer, what arrives is held."""
        if self.state == ATTACHED:
            self.state = FROZEN
            self._thaw.clear()
            self._attached.clear()

    def thaw(self) -> None:
        """The move failed: back on the old transport (what was written meanwhile goes out now), or
        detached when it dropped in between."""
        if self.state != FROZEN:
            return
        self.state = ATTACHED
        self._attached.set()
        self._thaw.set()
        if self._dead_while_frozen:
            self._dead_while_frozen = False
            self._lost()
            return
        for chunk in self._replay_from(self.sent):
            self._raw(DATA, chunk)
        self.sent = self.tx

    def swap(self, reader, writer, peer_rx: int) -> None:
        """Carry on over ``reader``/``writer``: the peer has received ``peer_rx`` bytes (can_resume)."""
        if not self.can_resume(peer_rx):
            raise ValueError("cannot resume from there")
        old_reader, old_writer, old_pump = self._reader, self._writer, self._pump_task
        self._reader, self._writer = reader, writer
        if old_pump is not None and not old_pump.done():
            old_pump.cancel()
        done = self._done.pop(id(old_reader), None)
        if done is not None and not done.done():
            done.set_result(None)
        if old_writer is not None:
            loop = asyncio.get_running_loop()

            def close_old() -> None:
                with contextlib.suppress(Exception):
                    old_writer.close()
                cancel = getattr(old_reader, "cancel", None)
                if callable(cancel):
                    cancel()
            loop.call_later(DRAIN_S, close_old)
        if self._teardown is not None:
            self._teardown.cancel()
            self._teardown = None
        self._dead_while_frozen = False
        self.peer_acked = max(self.peer_acked, peer_rx)
        self._trim(peer_rx)
        self.state = ATTACHED
        self._attached.set()
        self._thaw.set()
        for chunk in self._replay_from(peer_rx):
            self._raw(DATA, chunk)
        self.sent = self.tx
        self.rx_acked = -1  # the peer learns our rx on the new transport at once
        self._send_ack()
        self.swaps += 1
        self._pump_task = self._start_pump(reader)
        for hook in list(self.reader.resume_hooks):
            try:
                hook()
            except Exception:  # noqa: BLE001
                log.exception("remote session: resume hook failed")
