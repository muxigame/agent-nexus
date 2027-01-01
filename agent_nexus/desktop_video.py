"""The browser's video socket for a remote desktop whose video arrives over the UDP lane (lane.py).

Without it the viewer core splices lane frames back into the browser's RFB stream (rfb_splice.py) and
noVNC decodes them in its render queue, in line with everything else on that socket. With it the browser
opens a second WebSocket (web.py ``GET /api/remote/devices/{id}/desktop/video?sid=``) and gets one binary
message per access unit, which desktop-video.js feeds straight to its WebCodecs decoder and draws newest
first -- no RFB parsing, no render queue, and a backlog is dropped here, in the core, instead of being
queued behind a slow browser.

Negotiation: the viewer core adds ``"lane_ws": <sid>`` to the host's extension hello on its way to the
browser, only when it runs a lane for the session (``remote.udp_lane`` lan / on and a host that offers
lane/1). A browser without desktop-video.js ignores the field and keeps getting spliced frames; a browser
that cannot decode, or whose socket closes, falls back to the same -- the session never depends on it.

The app draws the picture itself (desktop/picture): its page asks for the session with a ``picture``
of its own choosing in the address, which is then this socket's sid. *Every* picture goes here from the start, those in
the host's RFB stream too, and they wait (:data:`HOLD`) until the app's socket is there.

Message, both big-endian: ``u8 ver (1), u8 flags (1 key, 2 reset the decoder), u32 frame_no, u32 cap_ts
(the host's capture clock, ms), u16 width, u16 height, AU`` (14 bytes, then the Annex B access unit); a picture
out of the RFB stream has no number (0) and no capture time. The browser sends ``{"t":"kf"}`` as text: a key frame now, which becomes the lane's PLI; and
``{"t":"drawn","f":[[frame_no, ms], ...]}``: when it drew those frames, after it got them -- the browser's part
of the frame age (lane_metrics.py; an older browser never sends it, an older core ignores it).
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import struct
import time
from collections import deque

log = logging.getLogger(__name__)

VERSION = 1
F_KEY, F_RESET = 1, 2
HEADER = struct.Struct(">BBIIHH")
#: frames waiting for the socket (queued plus the one being written) beyond which deltas are dropped
BACKLOG_FRAMES = 2
#: the same for the app, whose own queue takes them at once, and for pictures whose socket is not there yet
HOLD = 240
#: a key frame is asked for at most this often while one is awaited (the lane's PLI throttles too)
KEY_GAP_S = 0.3
#: the longest text message read from the browser (a drawn report of DRAWN_MAX frames fits)
TEXT_MAX = 8192


def pack(frame_no: int, cap_ts: int, width: int, height: int, au: bytes, *, key: bool, reset: bool) -> bytes:
    flags = (F_KEY if key else 0) | (F_RESET if reset else 0)
    return HEADER.pack(VERSION, flags, frame_no & 0xFFFFFFFF, cap_ts & 0xFFFFFFFF, width & 0xFFFF,
                       height & 0xFFFF) + au


def unpack(data: bytes) -> dict | None:
    """The header's fields and the AU (tests; the browser has its own: desktop-video.js parseVideoMessage)."""
    if len(data) < HEADER.size:
        return None
    ver, flags, frame_no, cap_ts, width, height = HEADER.unpack_from(data)
    if ver != VERSION:
        return None
    return {"key": bool(flags & F_KEY), "reset": bool(flags & F_RESET), "frame": frame_no, "cap_ts": cap_ts,
            "width": width, "height": height, "au": data[HEADER.size:]}


class VideoSink:
    """One browser video socket: lane frames in (``offer``, from rfb_splice.Splice.sink), binary messages
    out through ``send(bytes)`` (a coroutine: the WebSocket's send_bytes) in :meth:`run`.

    Core-side drop: when more than ``backlog`` frames wait for the socket (a browser or a local link that
    does not keep up), deltas stop -- they reference each other, so the chain restarts only at a key frame --
    and a key frame is asked for (``request_key()``: the lane's PLI); the key frame that comes also drops
    whatever older frames still wait. The first frame sent is a key frame."""

    def __init__(self, send, request_key=None, *, backlog: int = BACKLOG_FRAMES, clock=time.monotonic):
        self.send = send
        self.request_key = request_key
        self.backlog = backlog
        self.clock = clock
        self.queue: deque[bytes] = deque()
        self.writing = False
        self.await_key = True
        self.closed = False
        self.wake = asyncio.Event()
        self.key_asked = -1e9
        self.stats = {"offered": 0, "sent": 0, "dropped": 0, "keys": 0, "backlogs": 0}

    def waiting(self) -> int:
        return len(self.queue) + (1 if self.writing else 0)

    def ask_key(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self.key_asked < KEY_GAP_S:
            return
        self.key_asked = now
        if self.request_key is not None:
            try:
                self.request_key()
            except Exception:  # the lane may be closing
                log.debug("desktop video: key frame request failed", exc_info=True)

    def offer(self, frame, width: int, height: int, au: bytes) -> None:
        """A lane frame the splice admitted (whole, in order, at the picture's size)."""
        if self.closed:
            return
        self.stats["offered"] += 1
        if frame.key:
            self.stats["dropped"] += len(self.queue)
            self.queue.clear()  # older than the key frame and no longer needed
            self.await_key = False
        elif self.await_key:
            self.stats["dropped"] += 1
            self.ask_key()
            return
        elif self.waiting() > self.backlog:
            self.await_key = True
            self.stats["dropped"] += 1
            self.stats["backlogs"] += 1
            self.ask_key()
            return
        if frame.key:
            self.stats["keys"] += 1
        self.queue.append(pack(frame.frame, frame.cap_ts, width, height, au, key=frame.key, reset=frame.reset))
        self.wake.set()

    def take_over(self, waiting: "VideoSink") -> None:
        """The pictures that waited for this socket, from their key frame on."""
        self.backlog = waiting.backlog
        self.queue.extend(waiting.queue)
        self.await_key = waiting.await_key
        self.wake.set()
        if self.await_key:
            self.ask_key(True)

    def close(self) -> None:
        self.closed = True
        self.queue.clear()
        self.wake.set()

    async def run(self) -> None:
        """Write the queue to the socket until :meth:`close` (or the socket fails)."""
        while not self.closed:
            if not self.queue:
                self.wake.clear()
                await self.wake.wait()
                continue
            data = self.queue.popleft()
            self.writing = True
            try:
                await self.send(data)
            finally:
                self.writing = False
            self.stats["sent"] += 1


async def answer(socket, sessions) -> None:
    """The video socket (accepted, its sid in the address) for one of the live ``sessions``."""
    sid = socket.query_params.get("sid", "").encode()
    session = next((live for live in sessions if hmac.compare_digest(live.video_sid.encode(), sid)), None)
    if session is None:
        await socket.close(code=4404, reason="code:no_session no live desktop session")
        return
    await serve(socket, session)


async def serve(socket, session) -> None:
    """The video socket (accepted) for ``session`` (remote.DesktopSession) until either side ends."""
    from starlette.websockets import WebSocketDisconnect

    sink = VideoSink(socket.send_bytes, session.request_lane_key)
    if not session.attach_video(sink):
        with contextlib.suppress(Exception):
            await socket.close(code=4409, reason="no lane video for this session")
        return

    async def receive():
        while True:
            message = await socket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            text = message.get("text")
            if text and len(text) <= TEXT_MAX:
                try:
                    body = json.loads(text)
                except ValueError:
                    continue
                if isinstance(body, dict) and body.get("t") == "kf":
                    sink.ask_key()
                elif isinstance(body, dict) and body.get("t") == "drawn":
                    drawn = getattr(session, "video_drawn", None)
                    if callable(drawn):
                        drawn(body.get("f"))

    tasks = [asyncio.create_task(sink.run()), asyncio.create_task(receive())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        session.detach_video(sink)
        sink.close()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        with contextlib.suppress(Exception, WebSocketDisconnect):
            await socket.close()
        log.info("desktop video socket closed (%s)", json.dumps(sink.stats))
