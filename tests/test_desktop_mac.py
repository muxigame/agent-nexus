"""The macOS remote desktop (agent_nexus/vnc_mac.py): the permission gate and its backstop, asking macOS
once per version, Retina points vs pixels, and Quartz input -- all with fakes, on any platform."""
from __future__ import annotations

import asyncio
import json
import struct
import threading

import pytest

from test_desktop_video import FakeEncoder, _handshake

W, H = 64, 48  # a "Retina" panel of 32x24 points


class FakeQuartz:
    """CoreGraphics as MacScreen calls it: a 2x panel at (100, 50) in the global space."""

    def __init__(self, frames=None, pixels=(W, H), points=(W // 2, H // 2), hz=120.0, fails=False, blank=0):
        # fails: a pixel format the session cannot take; blank: that many captures give no image (asleep)
        self.pixels, self.points, self.hz, self.fails, self.blank = pixels, points, hz, fails, blank
        self.frames = frames or [bytes(range(256)) * (W * H * 4 // 256)]
        self.captures = 0

    def main_display(self):
        return 7

    def bounds(self, display):
        assert display == 7
        return 100.0, 50.0, float(self.points[0]), float(self.points[1])

    def mode(self, display):
        return self.pixels[0], self.pixels[1], self.hz

    def capture(self, display):
        from agent_nexus import vnc_mac
        if self.fails:
            raise vnc_mac.Unsupported("unsupported display pixel format (64 bpp)")
        if self.blank:
            self.blank -= 1
            raise OSError("CGDisplayCreateImage returned no image")
        self.captures += 1
        frame = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        return frame, self.pixels


class FakeEvents:
    def __init__(self):
        self.calls = []

    def mouse(self, kind, x, y, button, flags, clicks=0):
        self.calls.append(("mouse", kind, x, y, button, flags, clicks))

    def scroll(self, vertical, horizontal, flags):
        self.calls.append(("scroll", vertical, horizontal, flags))

    def key(self, code, down, flags, text=None):
        self.calls.append(("key", code, down, flags, text))


def flat_frame(value=0x30):
    return bytes([value]) * (W * H * 4)


# ------------------------------------------------------------------ the permission gate

def test_a_missing_screen_permission_refuses_with_its_code(monkeypatch):
    from agent_nexus import vnc, vnc_mac
    monkeypatch.setattr(vnc.sys, "platform", "darwin")
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: False)
    ok, why, code = vnc.available()  # mss + Pillow, then vnc_mac decides
    assert (ok, code) == (False, "mac_screen_permission") and "屏幕录制" in why and code in vnc.GRANTABLE
    assert vnc_mac.ACCESSIBILITY_CODE in vnc.GRANTABLE
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: True)
    assert vnc.available() == (True, "", "")
    # not macOS (the tests' own platform): nothing answers, nothing is refused
    monkeypatch.undo()
    assert vnc_mac.screen_permission() in (None, True, False)
    if vnc.sys.platform != "darwin":
        assert vnc_mac.permissions() == {"screen": None, "accessibility": None, "flat": False}


class Writer:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass


def _serve(monkeypatch, *, preflight):
    """DesktopService.serve on a "Mac" whose preflight says ``preflight``: (the first frame's kind and
    body, whether a session ran, the kinds asked for). The picture is never looked at before a session."""
    from agent_nexus import remote_hub as rh, vnc, vnc_mac
    monkeypatch.setattr(vnc.sys, "platform", "darwin")
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: preflight)
    asked, ran = [], []
    monkeypatch.setattr(vnc_mac, "request_once", lambda kind, root=None: asked.append(kind) or True)

    class Session:
        def __init__(self, reader, writer, name):
            pass

        async def run(self):
            ran.append(True)

    monkeypatch.setattr(vnc, "Session", Session)

    async def scenario():
        writer = Writer()
        await vnc.DesktopService("mac").serve({}, None, writer)
        await asyncio.sleep(0.05)  # the request runs in an executor
        reader = asyncio.StreamReader()
        reader.feed_data(writer.data)
        reader.feed_eof()
        return await rh.read_frame(reader)

    kind, payload = asyncio.run(scenario())
    return kind, json.loads(payload), bool(ran), asked


def test_the_refusal_reaches_the_viewer_ends_the_session_and_asks_macos(monkeypatch, caplog):
    from agent_nexus import remote, remote_hub as rh
    caplog.set_level("WARNING")
    kind, body, ran, asked = _serve(monkeypatch, preflight=False)
    assert kind == rh.ERROR and body["code"] == "mac_screen_permission" and "屏幕录制" in body["error"]
    assert not ran, "no session: nothing is streamed"
    assert asked == ["screen"]
    assert any("mac_screen_permission" in record.getMessage() for record in caplog.records)
    assert remote.desktop_close_reason(body["error"], body["code"]).startswith("code:mac_screen_permission ")


def test_one_colour_frames_are_a_hint_never_a_refusal(monkeypatch):
    from agent_nexus import remote_hub as rh, vnc_mac
    # no answer from macOS (before 10.15: no such permission there) or a yes: served, never second-guessed
    # by the picture (a sleeping panel is black too)
    for preflight in (None, True):
        kind, _, ran, asked = _serve(monkeypatch, preflight=preflight)
        assert (kind, ran, asked) == (rh.READY, True, []), preflight
    # a session whose first frames are all one colour although macOS said yes: the "flat" hint (a stale
    # grant after an ad-hoc signed update), until a real picture comes
    monkeypatch.setattr(vnc_mac, "flat_seen", False)
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: True)
    monkeypatch.setattr(vnc_mac, "accessibility_permission", lambda: True)
    quartz = FakeQuartz(frames=[flat_frame()])
    screen = vnc_mac.MacScreen(quartz)
    for _ in range(vnc_mac.FLAT_FRAMES - 1):
        screen.grab_raw()
        assert not vnc_mac.permissions()["flat"]
    screen.grab_raw()
    assert vnc_mac.permissions() == {"screen": True, "accessibility": True, "flat": True}
    quartz.frames = [bytes(range(256)) * (W * H * 4 // 256)]
    screen.grab_raw()
    assert not vnc_mac.permissions()["flat"], "the display woke: the hint goes"
    # a new session showing a picture at once clears it too; a "no" never carries it
    monkeypatch.setattr(vnc_mac, "flat_seen", True)
    vnc_mac.MacScreen(FakeQuartz()).grab_raw()
    assert vnc_mac.flat_seen is False
    monkeypatch.setattr(vnc_mac, "flat_seen", True)
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: False)
    assert vnc_mac.permissions()["flat"] is False


def test_flat_tells_a_placeholder_from_a_picture():
    from agent_nexus import vnc_mac
    assert vnc_mac.flat(flat_frame(), (W, H))
    noisy = bytearray(flat_frame())
    noisy[::40] = b"\xff" * len(noisy[::40])
    assert not vnc_mac.flat(bytes(noisy), (W, H))
    # a variance under 2 (one step of noise) still counts as one colour
    almost = bytearray(flat_frame(0x30))
    almost[::8] = b"\x31" * len(almost[::8])
    assert vnc_mac.flat(bytes(almost), (W, H))
    assert vnc_mac.flat(b"", (0, 0))


def test_macos_is_asked_once_per_version(tmp_path, monkeypatch):
    from agent_nexus import vnc_mac
    asked = []
    assert vnc_mac.request_once("screen", tmp_path, version="1.0", ask=asked.append)
    assert not vnc_mac.request_once("screen", tmp_path, version="1.0", ask=asked.append)
    assert vnc_mac.request_once("accessibility", tmp_path, version="1.0", ask=asked.append)
    state = json.loads((tmp_path / ".anx" / "mac-permissions.json").read_text())
    assert state["version"] == "1.0" and {"screen", "accessibility"} <= set(state)
    # an update (a new signature: the grants may be gone) asks again, once
    assert vnc_mac.request_once("screen", tmp_path, version="1.1", ask=asked.append)
    assert not vnc_mac.request_once("screen", tmp_path, version="1.1", ask=asked.append)
    assert asked == ["screen", "accessibility", "screen"]
    # no data directory: remembered for the process
    monkeypatch.setattr(vnc_mac, "state_root", None)
    monkeypatch.delenv("ANX_ROOT", raising=False)
    monkeypatch.delenv("MCPM_ROOT", raising=False)
    monkeypatch.setattr(vnc_mac, "_asked_here", set())
    assert vnc_mac.request_once("screen", version="2.0", ask=asked.append)
    assert not vnc_mac.request_once("screen", version="2.0", ask=asked.append)
    # an ask that fails is logged, not raised
    assert vnc_mac.request_once("accessibility", version="2.0", ask=lambda kind: 1 / 0)


def test_the_request_goes_through_the_desktop_app_else_this_process(monkeypatch):
    from agent_nexus import desktop, vnc_mac
    verbs = []
    monkeypatch.setattr(desktop, "desktop_app", lambda: "/Applications/Agent Nexus.app/Contents/MacOS/agent-nexus")
    monkeypatch.setattr(desktop, "run_verb", lambda *args: verbs.append(args) or True)
    assert vnc_mac.request("screen") == "app" and vnc_mac.request("all") == "app"
    assert verbs == [("--mac-permissions=request_screen",), ("--mac-permissions=request",)]
    # no app (a core started from a terminal): nothing to ask with off macOS
    monkeypatch.setattr(desktop, "desktop_app", lambda: None)
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: None)
    monkeypatch.setattr(vnc_mac, "accessibility_permission", lambda: None)
    assert vnc_mac.request("all") == ""
    # a Mac where nothing asked for is missing: nothing to ask, and that is not a failure
    monkeypatch.setattr(vnc_mac, "screen_permission", lambda: True)
    monkeypatch.setattr(vnc_mac, "accessibility_permission", lambda: True)
    assert vnc_mac.request("all") == "none" and vnc_mac.request("screen") == "none"


# ------------------------------------------------------------------ capture: points vs pixels

def test_the_mac_screen_encodes_pixels_and_maps_input_in_points(caplog):
    from agent_nexus import vnc_mac
    caplog.set_level("WARNING")
    quartz = FakeQuartz(frames=[flat_frame()])
    screen = vnc_mac.MacScreen(quartz)
    assert (screen.width, screen.height) == (W, H), "the encoder gets the pixels"
    assert (screen.left, screen.top, screen.point_scale, screen.refresh_hz) == (100, 50, 2.0, 120)
    raw, size, changed = screen.grab_raw()
    assert size == (W, H) and len(raw) == W * H * 4 and changed is None
    for _ in range(4):
        screen.grab_raw()
    assert sum("one flat colour" in r.getMessage() for r in caplog.records) == 1  # a warning, once
    assert screen.grab().size == (W, H)
    # a new resolution: the scale follows
    quartz.pixels, quartz.points = (W // 2, H // 2), (W // 2, H // 2)
    quartz.frames = [bytes(W * H)]
    screen.grab_raw()
    assert screen.point_scale == 1.0 and (screen.width, screen.height) == (W // 2, H // 2)
    assert vnc_mac.MacScreen(FakeQuartz(hz=0.0)).refresh_hz == 60  # a built-in panel says 0


def test_rows_lose_their_padding():
    from agent_nexus import vnc_mac
    rows = b"".join(bytes([y]) * 8 + b"PADPADPA" for y in range(3))  # 2 pixels a row, 16-byte stride
    assert vnc_mac.unpad(rows, 2, 3, 16) == b"".join(bytes([y]) * 8 for y in range(3))
    assert vnc_mac.unpad(b"x" * 24, 2, 3, 8) == b"x" * 24


def test_an_unusable_display_capture_falls_back_to_mss(monkeypatch):
    from agent_nexus import vnc, vnc_mac

    class Mss:
        def __init__(self):
            self.closed = False

        def grab_raw(self):
            return bytes(32 * 24 * 4), (32, 24), None  # mss at the nominal (point) resolution

        def close(self):
            self.closed = True

    monkeypatch.setattr(vnc, "Screen", Mss)
    screen = vnc_mac.MacScreen(FakeQuartz(fails=True))
    assert screen.fallback is not None and screen.point_scale == 1.0 and (screen.width, screen.height) == (32, 24)
    assert screen.retry_at == 0.0, "a pixel format it cannot take: mss for good"
    assert screen.grab_raw()[1] == (32, 24)
    screen.close()
    assert screen.fallback.closed


def test_a_display_without_an_image_is_retried_and_input_follows_the_new_screen(monkeypatch):
    """A NULL CGDisplayCreateImage (asleep, reconfiguring) is temporary: mss meanwhile, Quartz again after
    RETRY_S. And when the session reopens its capture, the input maps clicks with the open screen's scale."""
    from agent_nexus import vnc, vnc_mac

    class Mss:
        closed = False

        def grab_raw(self):
            return bytes(32 * 24 * 4), (32, 24), None

        def close(self):
            self.closed = True

    monkeypatch.setattr(vnc, "Screen", Mss)
    monkeypatch.setattr(vnc_mac, "_screens", __import__("weakref").WeakSet())  # none from other tests
    clock = [1000.0]
    monkeypatch.setattr(vnc_mac.time, "monotonic", lambda: clock[0])
    quartz = FakeQuartz(blank=2)
    screen = vnc_mac.MacScreen(quartz)  # the first capture gives nothing: mss meanwhile
    mss = screen.fallback
    assert mss is not None and screen.point_scale == 1.0 and screen.retry_at == 1000.0 + vnc_mac.RETRY_S
    assert screen.grab_raw()[1] == (32, 24)
    clock[0] += vnc_mac.RETRY_S
    assert screen.grab_raw()[1] == (32, 24), "still nothing: mss again"
    assert screen.retry_at == clock[0] + vnc_mac.RETRY_S
    clock[0] += vnc_mac.RETRY_S
    assert screen.grab_raw()[1] == (W, H), "the display is back: pixels again"
    assert screen.fallback is None and mss.closed and screen.point_scale == 2.0

    # the input was made for a screen the session then closed (vnc.Session._recapture): it follows the
    # one open now instead of the closed one's scale
    old = vnc_mac.MacScreen(FakeQuartz())
    events = FakeEvents()
    mouse = vnc_mac.MacInput(old, events=events)
    assert mouse.point(40, 20) == (120.0, 60.0)
    old.close()
    screen.close()
    flat = vnc_mac.MacScreen(FakeQuartz(pixels=(W // 2, H // 2)))  # 1 pixel a point now
    assert mouse.point(40, 20) == (140.0, 70.0) and mouse.screen is flat
    flat.close()


def test_the_display_image_format_is_checked_and_copied_once():
    """Quartz.capture with fake CoreGraphics: only 8-bit BGRA is taken (a 10-bit packed wide-gamut image is
    32 bpp too), and padded rows come out as exact rows."""
    import ctypes

    from agent_nexus import vnc_mac
    width, height, stride = 2, 2, 12
    store = ctypes.create_string_buffer(b"".join(bytes([y]) * 8 + b"PADP" for y in range(height)), stride * height)
    released = []

    class CG:
        info, bits, component = 0x2000 | 2, 32, 8

        def CGDisplayCreateImage(self, display): return 11
        def CGImageGetWidth(self, image): return width
        def CGImageGetHeight(self, image): return height
        def CGImageGetBitmapInfo(self, image): return self.info
        def CGImageGetBitsPerPixel(self, image): return self.bits
        def CGImageGetBitsPerComponent(self, image): return self.component
        def CGImageGetBytesPerRow(self, image): return stride
        def CGImageGetDataProvider(self, image): return 12
        def CGDataProviderCopyData(self, provider): return 13

    class CF:
        def CFDataGetBytePtr(self, data): return ctypes.addressof(store)
        def CFDataGetLength(self, data): return stride * height
        def CFRelease(self, thing): released.append(thing)

    quartz = object.__new__(vnc_mac.Quartz)
    quartz.cg, quartz.cf = CG(), CF()
    raw, size = quartz.capture(7)
    assert (raw, size) == (b"\x00" * 8 + b"\x01" * 8, (2, 2)) and isinstance(raw, bytes)
    assert sorted(released) == [11, 13]
    for name, value in (("info", 0x2000 | 2 | 0x50000), ("component", 10), ("bits", 64), ("info", 0x1000 | 2)):
        bad = CG()
        setattr(bad, name, value)
        quartz.cg = bad
        with pytest.raises(vnc_mac.Unsupported):
            quartz.capture(7)


def test_the_pointer_shape_is_looked_at_cheaply_in_an_autorelease_pool(monkeypatch):
    """MacScreen.cursor with a fake AppKit: every call inside an autorelease pool, at most every
    CURSOR_EVERY_S, and the TIFF made only for a cursor object not seen last time."""
    import contextlib
    import io
    import sys
    import types

    from PIL import Image

    from agent_nexus import vnc_mac
    buffer = io.BytesIO()
    Image.new("RGBA", (16, 16), (255, 0, 0, 255)).save(buffer, "TIFF")
    tiff = buffer.getvalue()
    pools, tiffs = [], []

    class Size:
        width = height = 16

    class Hot:
        x, y = 3.0, 4.0

    class Picture:
        def TIFFRepresentation(self):
            tiffs.append(1)
            return tiff

        def size(self):
            return Size()

    class Cursor:
        def image(self):
            return Picture()

        def hotSpot(self):
            return Hot()

    arrow, beam = Cursor(), Cursor()
    showing = [arrow]

    @contextlib.contextmanager
    def pool():
        pools.append(1)
        yield

    monkeypatch.setitem(sys.modules, "objc", types.SimpleNamespace(autorelease_pool=pool))
    monkeypatch.setitem(sys.modules, "AppKit", types.SimpleNamespace(
        NSCursor=types.SimpleNamespace(currentSystemCursor=lambda: showing[0])))
    clock = [50.0]
    monkeypatch.setattr(vnc_mac.time, "monotonic", lambda: clock[0])
    screen = vnc_mac.MacScreen(FakeQuartz())
    key, hot, picture = screen.cursor(None)
    assert hot == (6, 8) and picture.size == (32, 32) and len(tiffs) == 1 and pools == [1]
    assert screen.cursor(key) == (key, None, None) and pools == [1], "within CURSOR_EVERY_S: not looked at"
    clock[0] += vnc_mac.CURSOR_EVERY_S
    assert screen.cursor(key) == (key, None, None) and len(pools) == 2 and len(tiffs) == 1, "the same object"
    showing[0] = beam  # another cursor object: its TIFF, the same picture -> the same key
    clock[0] += vnc_mac.CURSOR_EVERY_S
    assert screen.cursor(key) == (key, None, None) and len(tiffs) == 2


def test_reading_an_nsdata_lets_go_of_it():
    """bytes(NSData) kept every one of them: the pointer's TIFF, ten times a second, 2 GB in six minutes."""
    objc = pytest.importorskip("objc")
    foundation = pytest.importorskip("Foundation")
    from agent_nexus import vnc_mac
    with objc.autorelease_pool():
        data = foundation.NSMutableData.dataWithLength_(4096)
        held = objc.WeakRef(data)
        assert vnc_mac.data_bytes(data) == bytes(4096)
        del data
    assert held() is None


def test_a_retina_session_streams_pixels_and_clicks_in_points(monkeypatch):
    """End to end: the framebuffer is the panel's pixel size and a viewer click lands at the point."""
    from agent_nexus import vnc, vnc_mac
    events = FakeEvents()
    monkeypatch.setattr(vnc, "open_screen", lambda: vnc_mac.MacScreen(FakeQuartz()))
    monkeypatch.setattr(vnc, "make_input", lambda screen: vnc_mac.MacInput(screen, events=events))
    monkeypatch.setattr(vnc, "H264Encoder", FakeEncoder)
    monkeypatch.setattr(vnc, "h264_available", lambda: (False, "no PyAV in this test"))

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "mac").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await reader.readexactly(12)
        writer.write(b"RFB 003.008\n")
        await reader.readexactly(2)
        writer.write(b"\x01")
        await reader.readexactly(4)
        writer.write(b"\x01")
        init = await reader.readexactly(24)
        await reader.readexactly(struct.unpack(">I", init[20:24])[0])
        fb = struct.unpack(">HH", init[:4])
        writer.write(struct.pack(">BBHH", 5, 1, 40, 20) + struct.pack(">BBHH", 5, 0, 40, 20))  # click at (40, 20)
        await writer.drain()
        for _ in range(50):
            if len(events.calls) >= 3:
                break
            await asyncio.sleep(0.02)
        writer.close()
        server.close()
        return fb

    assert asyncio.run(scenario()) == (W, H)
    assert [call[:4] for call in events.calls] == [("mouse", vnc_mac.MOUSE_MOVED, 120.0, 60.0),
                                                   ("mouse", vnc_mac.DOWN[vnc_mac.LEFT], 120.0, 60.0),
                                                   ("mouse", vnc_mac.UP[vnc_mac.LEFT], 120.0, 60.0)]


# ------------------------------------------------------------------ input

class Retina:
    left, top, point_scale = 100, 50, 2.0


def test_mac_input_moves_drags_clicks_and_scrolls_in_points():
    from agent_nexus import vnc_mac as m
    events = FakeEvents()
    mouse = m.MacInput(Retina(), events=events)
    mouse.pointer(0, 10, 20)  # a move: pixels / 2 + the display's origin
    mouse.pointer(1, 10, 20)  # left down
    mouse.pointer(1, 30, 20)  # a drag
    mouse.pointer(0, 30, 20)  # left up
    mouse.pointer(1, 30, 20)
    mouse.pointer(0, 30, 20)  # a click where the drag ended: a new place, a single click
    mouse.pointer(1, 30, 20)
    mouse.pointer(0, 30, 20)  # again right after, in the same place: a double click
    mouse.pointer(4, 30, 20)
    mouse.pointer(0, 30, 20)  # right click
    mouse.pointer(2, 30, 20)
    mouse.pointer(6, 30, 20)  # middle held, then right too
    mouse.pointer(0, 30, 20)
    mouse.pointer(8, 30, 20)
    mouse.pointer(8, 30, 20)  # the wheel bit held: no second notch
    mouse.pointer(16 | 64, 30, 20)
    assert events.calls == [
        ("mouse", m.MOUSE_MOVED, 105.0, 60.0, m.LEFT, 0, 0),
        ("mouse", m.DOWN[m.LEFT], 105.0, 60.0, m.LEFT, 0, 1),
        ("mouse", m.DRAGGED[m.LEFT], 115.0, 60.0, m.LEFT, 0, 0),
        ("mouse", m.UP[m.LEFT], 115.0, 60.0, m.LEFT, 0, 1),
        ("mouse", m.DOWN[m.LEFT], 115.0, 60.0, m.LEFT, 0, 1),
        ("mouse", m.UP[m.LEFT], 115.0, 60.0, m.LEFT, 0, 1),
        ("mouse", m.DOWN[m.LEFT], 115.0, 60.0, m.LEFT, 0, 2),
        ("mouse", m.UP[m.LEFT], 115.0, 60.0, m.LEFT, 0, 2),
        ("mouse", m.DOWN[m.RIGHT], 115.0, 60.0, m.RIGHT, 0, 1),
        ("mouse", m.UP[m.RIGHT], 115.0, 60.0, m.RIGHT, 0, 1),
        ("mouse", m.DOWN[m.CENTER], 115.0, 60.0, m.CENTER, 0, 1),
        ("mouse", m.DOWN[m.RIGHT], 115.0, 60.0, m.RIGHT, 0, 2),  # counted per button
        ("mouse", m.UP[m.RIGHT], 115.0, 60.0, m.RIGHT, 0, 2),
        ("mouse", m.UP[m.CENTER], 115.0, 60.0, m.CENTER, 0, 1),
        ("scroll", m.WHEEL_LINES, 0, 0),
        ("scroll", -m.WHEEL_LINES, 0, 0),
        ("scroll", 0, -m.WHEEL_LINES, 0),
    ]


def test_mac_input_keys_modifiers_and_text():
    from agent_nexus import vnc_mac as m
    events = FakeEvents()
    keys = m.MacInput(Retina(), events=events)
    keys.key(True, 0xFFEB)  # the Windows key: Command
    keys.key(True, ord("c"))
    keys.key(False, ord("c"))
    keys.key(False, 0xFFEB)
    keys.key(True, 0xFFE1)  # Shift + "!" is Shift + the 1 key
    keys.key(True, ord("!"))
    keys.key(True, ord("A"))
    keys.key(False, 0xFFE1)
    keys.key(True, 0xFF0D)  # Return
    keys.key(True, 0xE9)  # é: not on the US layout -> typed as text
    keys.key(True, 0x01004E2D)  # 中
    keys.key(True, 0xFFE5)  # Caps Lock toggles on a press only
    keys.key(False, 0xFFE5)
    keys.key(True, 0xFFC9)  # F12
    keys.key(True, 0xFE50)  # a dead key nothing maps: ignored
    keys.key(False, 0xFFE5)
    keys.key(True, 0xFFE5)  # Caps Lock off again
    keys.key(False, 0xFFE5)
    assert events.calls == [
        ("key", 0x37, True, m.FLAG_COMMAND, None), ("key", 0x08, True, m.FLAG_COMMAND, None),
        ("key", 0x08, False, m.FLAG_COMMAND, None), ("key", 0x37, False, 0, None),
        ("key", 0x38, True, m.FLAG_SHIFT, None), ("key", 0x12, True, m.FLAG_SHIFT, None),
        ("key", 0x00, True, m.FLAG_SHIFT, None), ("key", 0x38, False, 0, None),
        ("key", 0x24, True, 0, None), ("key", 0, True, 0, "é"), ("key", 0, True, 0, "中"),
        ("key", 0x39, True, m.FLAG_CAPS, None), ("key", 0x39, False, m.FLAG_CAPS, None),
        ("key", 0x6F, True, m.FLAG_CAPS, None),
        ("key", 0x39, False, m.FLAG_CAPS, None), ("key", 0x39, True, 0, None), ("key", 0x39, False, 0, None),
    ]
    # left and right modifiers apart: Left Shift held, Right Shift pressed and let go -- still shifted
    events.calls.clear()
    keys.key(True, 0xFFE1)
    keys.key(True, 0xFFE2)
    keys.key(False, 0xFFE2)
    keys.key(True, ord("a"))
    keys.key(False, 0xFFE1)
    keys.key(True, ord("a"))
    assert [call[3] for call in events.calls] == [m.FLAG_SHIFT] * 4 + [0, 0]
    # every US character has a key
    for char in "abcdefghijklmnopqrstuvwxyz0123456789-=[]\\;',./`!@#$%^&*()_+{}|:\"<>?~":
        assert m.keysym_key(ord(char)) is not None, char


def test_without_accessibility_the_session_is_view_only_and_macos_is_asked(monkeypatch):
    from agent_nexus import vnc, vnc_mac
    asked = []
    monkeypatch.setattr(vnc_mac, "accessibility_permission", lambda: False)
    monkeypatch.setattr(vnc_mac, "request_once", lambda kind, root=None: asked.append(kind) or True)
    with pytest.raises(PermissionError, match="辅助功能"):
        vnc_mac.MacInput(Retina())
    assert vnc.make_input(Retina(), "darwin") is None
    # asked on a thread of its own (MacInput opens on the session's event loop)
    for thread in [t for t in threading.enumerate() if t.name == "anx-mac-permission"]:
        thread.join(2)
    assert asked == ["accessibility", "accessibility"]


# ------------------------------------------------------------------ what the console sees

def test_the_device_block_and_the_device_list_carry_the_permissions(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from agent_nexus import agent as agent_mod, vnc_mac
    from agent_nexus.cloud import build_cloud_app
    from agent_nexus.devices import _mac_permissions
    from test_console_m16 import ORIGIN, SERVER_TOKEN, bearer_config

    monkeypatch.setattr(agent_mod.sys, "platform", "darwin")
    monkeypatch.setattr(vnc_mac, "permissions", lambda: {"screen": False, "accessibility": True})
    block = agent_mod.LocalGateway.device_descriptor.__get__(type("G", (), {
        "cloud": {"hostname": "mac"}, "root": tmp_path, "resolve_mcp": lambda self, name: name})())()
    assert block["desktop_permissions"] == {"screen": False, "accessibility": True}
    assert block["desktop_hz"] == 60  # vnc.capture_hz: no CoreGraphics here, the default
    monkeypatch.undo()
    assert _mac_permissions({"screen": True, "accessibility": "yes"}) == {"screen": True, "accessibility": None,
                                                                          "flat": False}
    assert _mac_permissions({"screen": True, "accessibility": True, "flat": True})["flat"] is True
    assert _mac_permissions(None) is None

    auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
    with TestClient(build_cloud_app(bearer_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        ws = client.websocket_connect("/ingress/pc-main", headers={"Authorization": "Bearer " + "a" * 40}).__enter__()
        try:
            ws.send_json({"protocol": 1, "agent_id": "pc-main",
                          "catalog": {"workspaces": {}, "mcps": {}, "device": {**block, "id": "pc-main"}},
                          "anx": {"version": "0.8.40", "features": ["remote-hub/1", "desktop/1", "desktop/3"]}})
            assert ws.receive_json()["method"] == "ready"
            listed = client.get("/api/devices", headers=auth).json()["devices"][0]
            assert listed["desktop_mac_permissions"] == {"screen": False, "accessibility": True,
                                                         "flat": False}
            assert listed["desktop_hz"] == 60  # the viewer's 主机上限 N fps
        finally:
            ws.__exit__(None, None, None)


def test_the_console_reads_and_asks_through_the_local_api(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from agent_nexus import vnc_mac, web
    from agent_nexus.supervisor import Supervisor
    headers = {"X-ANX": "1"}
    client = TestClient(web.build_app(Supervisor(tmp_path)), base_url="http://127.0.0.1:8399")
    monkeypatch.setattr(web.sys, "platform", "linux")
    assert client.get("/api/desktop/permissions", headers=headers).json() == {"supported": False}
    monkeypatch.setattr(web.sys, "platform", "darwin")
    state = {"screen": False, "accessibility": True}
    asked = []
    monkeypatch.setattr(vnc_mac, "permissions", lambda: dict(state))
    monkeypatch.setattr(vnc_mac, "request", lambda kind: asked.append(kind) or "app")
    monkeypatch.setattr(vnc_mac, "open_pane", lambda kind: asked.append("open " + kind) or True)
    got = client.get("/api/desktop/permissions", headers=headers).json()
    assert got["supported"] and got["screen"] is False and got["accessibility"] is True and "desktop_app" in got
    for action in ("request", "request_screen", "request_accessibility", "open_screen", "open_accessibility"):
        answer = client.post("/api/desktop/permissions", headers=headers, json={"action": action})
        assert answer.status_code == 200 and answer.json()["via"] in ("app", "pane"), action
    assert asked == ["all", "screen", "accessibility", "open screen", "open accessibility"]
    assert client.post("/api/desktop/permissions", headers=headers, json={"action": "grant"}).status_code == 400
    monkeypatch.setattr(vnc_mac, "request", lambda kind: "none")  # granted already: not an error
    answer = client.post("/api/desktop/permissions", headers=headers, json={"action": "request"})
    assert answer.status_code == 200 and answer.json()["via"] == "none"
    monkeypatch.setattr(vnc_mac, "request", lambda kind: "")
    assert client.post("/api/desktop/permissions", headers=headers, json={"action": "request"}).status_code == 409
