"""The viewer core's view of a remote desktop's RFB streams, for the UDP media lane (lane.py).

The browser (noVNC) and the host's VNC (vnc.py) speak RFB through the viewer's core, which so far
only piped bytes. With a lane the core has to (a) take the host's ``lane-*`` extension messages out of
the stream to the browser, (b) put its own ``lane-*`` messages into the stream to the host, and (c) put
the access units that arrive over UDP into the stream to the browser as ordinary H.264 rectangles --
each only *between* two RFB messages. So both directions are parsed just enough to know where every
message ends (the message types the host's VNC sends and takes; ``Unsupported`` for anything else,
after which the splice passes bytes through untouched and the lane stays off).

Ordering: the host writes ``{"t":"lane-video","on":true,"gen","frame"}`` into the RFB stream where its
video leaves it, and ``"on":false`` where it comes back (followed by a key frame there). The splice
injects lane frames only between those two markers, starting at the first key frame not older than
``frame``; frames that arrive over UDP before the marker do over TCP wait for it.

With the browser's video socket attached (desktop_video, ``set_sink``) the same admitted frames go there
instead of into the RFB stream; the marker and size rules are the same. For the app, which draws the picture itself
(``take_pictures``), the pictures the host writes into the RFB stream go there as well: the page gets none.
"""
from __future__ import annotations

import json
import logging
import struct
from collections import deque

from . import lane_wire as lw
from .vnc_h264 import starts_key

log = logging.getLogger(__name__)

RAW, TIGHT, H264 = 0, 7, 50
CURSOR, DESKTOP_SIZE, LAST_RECT, EXT_DESKTOP_SIZE = -239, -223, -224, -308
ANX_EXT, ANX_EXT_ALT = -1095976960, -0x41530000
EXT_TYPE = 251
#: lane frames held while waiting for the ``lane-video`` marker
HOLD_FRAMES = 120
#: extension messages the splice reads (the lane's and the hello); bigger ones (clipboard) are passed on
EXT_PEEK = 64 * 1024


class Unsupported(Exception):
    pass


def _compact(buf, pos):
    """(length, bytes used) of a Tight compact length at ``pos``, or None if incomplete."""
    value = 0
    for i in range(3):
        if pos + i >= len(buf):
            return None
        byte = buf[pos + i]
        value |= (byte & (0x7F if i < 2 else 0xFF)) << (7 * i)
        if i < 2 and not byte & 0x80:
            return value, i + 1
    return value, 3


class ClientParser:
    """Viewer -> host. Tracks the protocol version, the pixel format's bytes per pixel, the encodings."""

    def __init__(self):
        self.buf = bytearray()
        self.phase = "version"
        self.minor = 8
        self.bpp = 4
        self.ext = False  # the viewer listed ANX_EXT: the host takes extension messages from it
        self.encodings_seen = False
        self.failed: Unsupported | None = None

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """Complete messages ((type or -1 for the handshake), bytes) in ``data`` and what was buffered."""
        self.buf += data
        out = []
        while self.failed is None:
            try:
                item = self._one()
            except Unsupported as exc:
                self.failed = exc
                break
            if item is None:
                break
            out.append(item)
        return out

    def _take(self, n: int, kind: int):
        if len(self.buf) < n:
            return None
        chunk = bytes(self.buf[:n])
        del self.buf[:n]
        return kind, chunk

    def _one(self):
        buf = self.buf
        if self.phase == "version":
            if len(buf) < 12:
                return None
            if not bytes(buf[:8]) == b"RFB 003.":
                raise Unsupported("not RFB")
            try:
                self.minor = int(bytes(buf[8:11]))
            except ValueError:
                raise Unsupported("bad version") from None
            self.phase = "security" if self.minor >= 7 else "init"
            return self._take(12, -1)
        if self.phase == "security":
            item = self._take(1, -1)
            if item is not None:
                self.phase = "init"
            return item
        if self.phase == "init":
            item = self._take(1, -1)
            if item is not None:
                self.phase = "msgs"
            return item
        if not buf:
            return None
        kind = buf[0]
        if kind == 0:
            item = self._take(20, 0)
            if item is not None:
                self.bpp = max(1, item[1][4] // 8)
            return item
        if kind == 2:
            if len(buf) < 4:
                return None
            count = struct.unpack_from(">H", buf, 2)[0]
            item = self._take(4 + 4 * count, 2)
            if item is not None:
                values = struct.unpack_from(f">{count}i", item[1], 4)
                if not self.encodings_seen:
                    self.ext = ANX_EXT in values or ANX_EXT_ALT in values
                self.encodings_seen = True
            return item
        if kind == 3 or kind == 150:
            return self._take(10, kind)
        if kind == 4:
            return self._take(8, 4)
        if kind == 5:
            return self._take(6, 5)
        if kind == 248:
            if len(buf) < 9:
                return None
            return self._take(9 + buf[8], 248)
        if kind in (6, EXT_TYPE):
            if len(buf) < 8:
                return None
            length = abs(struct.unpack_from(">i", buf, 4)[0])
            return self._take(8 + length, kind)
        raise Unsupported(f"client message {kind}")


class ServerParser:
    """Host -> viewer. Needs the client parser for the version and the pixel format."""

    def __init__(self, client: ClientParser):
        self.client = client
        self.buf = bytearray()
        self.phase = "version"
        self.size = (0, 0)
        self.failed: Unsupported | None = None
        #: framebuffer updates that carried a picture (H.264, Tight, raw): the inline video's frames
        self.pictures = 0

    def feed(self, data: bytes) -> list[tuple[int, bytes, object]]:
        self.buf += data
        out = []
        while self.failed is None:
            try:
                item = self._one()
            except Unsupported as exc:
                self.failed = exc
                break
            if item is None:
                break
            out.append(item)
        return out

    def _take(self, n: int, kind: int, info=None):
        if len(self.buf) < n:
            return None
        chunk = bytes(self.buf[:n])
        del self.buf[:n]
        return kind, chunk, info

    def _one(self):
        buf = self.buf
        minor = self.client.minor
        if self.phase == "version":
            item = self._take(12, -1)
            if item is not None:
                self.phase = "security"
            return item
        if self.phase == "security":
            if minor >= 7:
                if not buf:
                    return None
                count = buf[0]
                if count == 0:
                    raise Unsupported("refused")
                item = self._take(1 + count, -1)
            else:
                item = self._take(4, -1)
            if item is not None:
                self.phase = "result" if minor >= 8 else "init"
            return item
        if self.phase == "result":
            item = self._take(4, -1)
            if item is not None:
                if item[1] != b"\0\0\0\0":
                    raise Unsupported("security failed")
                self.phase = "init"
            return item
        if self.phase == "init":
            if len(buf) < 24:
                return None
            length = struct.unpack_from(">I", buf, 20)[0]
            item = self._take(24 + length, -1)
            if item is not None:
                self.size = struct.unpack_from(">HH", item[1], 0)
                self.phase = "msgs"
            return item
        if not buf:
            return None
        kind = buf[0]
        if kind == 0:
            return self._update()
        if kind in (2, 150):
            return self._take(1, kind)
        if kind == 3:
            if len(buf) < 8:
                return None
            return self._take(8 + abs(struct.unpack_from(">i", buf, 4)[0]), 3)
        if kind == 248:
            if len(buf) < 9:
                return None
            return self._take(9 + buf[8], 248)
        if kind == EXT_TYPE:
            if len(buf) < 8:
                return None
            return self._take(8 + struct.unpack_from(">I", buf, 4)[0], EXT_TYPE)
        raise Unsupported(f"server message {kind}")

    def _update(self):
        buf = self.buf
        if len(buf) < 4:
            return None
        count = struct.unpack_from(">H", buf, 2)[0]
        pos = 4
        bpp = self.client.bpp
        size = None
        picture = False
        rects = []  # the H.264 rectangles: (start, end, width, height)
        for _ in range(count):
            if len(buf) < pos + 12:
                return None
            _x, _y, w, h, encoding = struct.unpack_from(">HHHHi", buf, pos)
            pos += 12
            if encoding == RAW:
                pos += w * h * bpp
                picture = True
            elif encoding == H264:
                if len(buf) < pos + 8:
                    return None
                rects.append((pos - 12, pos + 8 + struct.unpack_from(">I", buf, pos)[0], w, h))
                pos = rects[-1][1]
                picture = True
            elif encoding == CURSOR:
                pos += w * h * bpp + ((w + 7) // 8) * h
            elif encoding == DESKTOP_SIZE:
                size = (w, h)
            elif encoding == LAST_RECT:
                break
            elif encoding == EXT_DESKTOP_SIZE:
                if len(buf) < pos + 4:
                    return None
                pos += 4 + 16 * buf[pos]
                size = (w, h)
            elif encoding == TIGHT:
                if len(buf) < pos + 1:
                    return None
                control = buf[pos] >> 4
                picture = True
                if control == 9:
                    compact = _compact(buf, pos + 1)
                    if compact is None:
                        return None
                    pos += 1 + compact[1] + compact[0]
                elif control == 8:
                    pos += 1 + (3 if bpp == 4 else bpp)
                else:
                    raise Unsupported("tight subencoding")
            else:
                raise Unsupported(f"encoding {encoding}")
        if len(buf) < pos:
            return None
        if size is not None:
            self.size = size
        if picture:
            self.pictures += 1
        return self._take(pos, 0, rects)


def h264_update(width: int, height: int, data: bytes, reset: bool) -> bytes:
    """A FramebufferUpdate with one H.264 rectangle, as the host's VNC writes it."""
    return (struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, width, height, H264)
            + struct.pack(">II", len(data), 1 if reset else 0) + data)


def ext_message(message: dict) -> bytes:
    data = json.dumps(message, separators=(",", ":")).encode("utf-8")
    return struct.pack(">B3xI", EXT_TYPE, len(data)) + data


class Splice:
    """Both directions of one desktop session in the viewer core.

    ``down(data)`` -> chunks for the browser (the host's lane messages taken out, held lane frames let
    in where the marker says); ``up(data)`` -> bytes for the host; ``frame(f)`` -> the bytes for a lane
    frame to go to the browser now, or None. ``on_lane(message)`` gets the host's lane messages,
    ``on_hello(video_features)`` the host's hello. After ``Unsupported`` everything passes through."""

    def __init__(self, *, on_lane=None, on_hello=None, request_key=None):
        self.client = ClientParser()
        self.server = ServerParser(self.client)
        self.passthrough = False
        self.on_lane = on_lane
        self.on_hello = on_hello
        self.request_key = request_key
        self.video_on = False
        self.video_gen = 0
        self.start_frame = 0
        self.started = False
        self.held: deque = deque(maxlen=HOLD_FRAMES)
        self.injected = 0
        #: ``sink(frame, width, height, au)``: where admitted lane frames go instead of the browser's RFB stream
        #: (the browser's video socket, desktop_video.VideoSink.offer); None -- into the RFB stream
        self.sink = None
        self.sunk = 0
        #: the sink gets the RFB stream's own pictures as well
        self.take_pictures = False
        #: ``on_picture(source)`` for every picture the browser gets: "inline" (a framebuffer update with one,
        #: from the host's RFB stream) or "lane" (a lane frame let in, or given to the sink) -- lane_metrics
        self.on_picture = None

    def _picture(self, source: str, count: int = 1) -> None:
        if self.on_picture is not None and count > 0:
            try:
                self.on_picture(source, count)
            except Exception:  # metrics never break the stream
                log.debug("remote desktop: picture callback failed", exc_info=True)

    @property
    def can_post(self) -> bool:
        """Whether a message may be put into the stream to the host (it listed ANX_EXT)."""
        return not self.passthrough and self.client.phase == "msgs" and self.client.ext

    def _give_up(self, why: str) -> None:
        if not self.passthrough:
            log.info("remote desktop: the lane is off for this session (%s)", why)
        self.passthrough = True
        self.video_on = False

    def up(self, data: bytes) -> bytes:
        if self.passthrough:
            if self.client.buf:  # a partial message held when the other direction gave up
                data, self.client.buf = bytes(self.client.buf) + data, bytearray()
            return data
        items = self.client.feed(data)
        out = b"".join(chunk for _, chunk in items)
        if self.client.failed is not None or (self.client.encodings_seen and not self.client.ext):
            self._give_up(str(self.client.failed) if self.client.failed else "the viewer has no extension")
            out += bytes(self.client.buf)
            self.client.buf = bytearray()
        return out

    def down(self, data: bytes) -> list[bytes]:
        if self.passthrough:
            if self.server.buf:
                data, self.server.buf = bytes(self.server.buf) + data, bytearray()
            return [data]
        before = self.server.pictures
        items = self.server.feed(data)
        self._picture("inline", self.server.pictures - before)
        out: list[bytes] = []
        run: list[bytes] = []
        for kind, chunk, rects in items:
            if self.take_pictures and rects:
                chunk = self._without_pictures(chunk, rects)
            if kind == EXT_TYPE and len(chunk) <= EXT_PEEK + 8:
                message = self._ext(chunk)
                if message is not None:
                    t = message.get("t")
                    if isinstance(t, str) and t.startswith("lane-"):
                        if t == "lane-video":
                            if run:
                                out.append(b"".join(run))
                                run = []
                            out.extend(self._marker(message))
                        elif self.on_lane is not None:
                            self.on_lane(message)
                        continue  # the browser never sees the lane's messages
                    if t == "hello" and self.on_hello is not None:
                        video = message.get("video")
                        extra = self.on_hello(video if isinstance(video, list) else [])
                        if isinstance(extra, dict) and extra:
                            # the viewer core's own fields for the browser (the video socket: desktop_video)
                            chunk = ext_message({**message, **extra})
            run.append(chunk)
        if self.server.failed is not None:
            self._give_up(str(self.server.failed))
            run.append(bytes(self.server.buf))
            self.server.buf = bytearray()
        if run:
            out.append(b"".join(run))
        return out

    def _without_pictures(self, update: bytes, rects: list) -> bytes:
        """A framebuffer update with its pictures given to the sink. What is left goes to the page, an update without
        a rectangle too: noVNC asks for the next one when it has read it."""
        left, at = [], 4
        for start, end, width, height in rects:
            left.append(update[at:start])
            at = end
            data = update[start + 20:end]
            if not data:
                continue
            flags = (lw.F_KEY if starts_key(data) else 0) | (lw.F_RESET_CTX if update[start + 19] else 0)
            self.sunk += 1
            self.sink(lw.Frame(0, 0, data, flags), width, height, data)
        count = struct.unpack_from(">H", update, 2)[0] - len(rects)
        return b"".join((struct.pack(">BxH", 0, count), *left, update[at:]))

    @staticmethod
    def _ext(chunk: bytes):
        try:
            message = json.loads(chunk[8:].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return message if isinstance(message, dict) else None

    def _marker(self, message: dict) -> list[bytes]:
        gen, frame = message.get("gen"), message.get("frame")
        if message.get("on") is True and isinstance(gen, int) and isinstance(frame, int):
            self.video_on, self.video_gen, self.start_frame, self.started = True, gen, frame, False
            out = []
            for held in list(self.held):
                data = self._frame(held)
                if data is not None:
                    out.append(data)
            self.held.clear()
            return out
        self.video_on = False
        self.held.clear()
        return []

    def set_sink(self, sink) -> None:
        """Lane frames to ``sink`` from the next key frame on (None: back into the RFB stream, likewise)."""
        self.sink = sink
        self.started = False  # either way the new destination starts at a key frame
        if self.video_on and self.request_key is not None:
            self.request_key()

    def frame(self, frame: lw.Frame) -> bytes | None:
        """The bytes for a lane frame (None: not now -- held for the marker, dropped, or given to the sink)."""
        if self.passthrough:
            return None
        if not self.video_on or frame.gen != self.video_gen:
            self.held.append(frame)
            return None
        return self._frame(frame)

    def _frame(self, frame: lw.Frame) -> bytes | None:
        if frame.gen != self.video_gen or (frame.frame - self.start_frame) & 0xFFFFFFFF >= 1 << 31:
            return None
        if not self.started:
            if not frame.key:
                return None
            self.started = True
        if len(frame.data) < 4:
            return None
        width, height = struct.unpack_from(">HH", frame.data)
        if (width, height) != tuple(self.server.size):
            # the picture's new size is not in the browser's stream yet (or the frame is stale): a key frame
            # again once it is
            self.started = False
            if self.request_key is not None:
                self.request_key()
            return None
        self._picture("lane")
        if self.sink is not None:
            self.sunk += 1
            self.sink(frame, width, height, frame.data[4:])
            return None
        self.injected += 1
        return h264_update(width, height, frame.data[4:], frame.reset)
