"""Remote desktop video (H.264, the pointer's shape, continuous updates) and Ubuntu in-app updates."""
from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import sys
import time

import pytest


class FakeScreen:
    left = top = 0
    width, height = 64, 48

    def __init__(self):
        self.frames = [b"\x10" * (64 * 48 * 4), b"\x20" * (64 * 48 * 4)]

    def grab_raw(self):
        return (self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]), (64, 48)

    def grab(self):
        from PIL import Image
        return Image.new("RGB", (64, 48))

    def cursor(self, known=None):
        from PIL import Image
        if known == 7:
            return 7, None, None
        image = Image.new("RGBA", (4, 2), (255, 255, 255, 255))
        image.putpixel((3, 1), (0, 0, 0, 0))
        return 7, (1, 0), image

    def close(self):
        pass


class FakeEncoder:
    name = "fake"

    def __init__(self, width, height, bitrate):
        self.width, self.height = width, height
        self.bitrate = bitrate
        self.frames = []

    def encode(self, raw, size, keyframe=False):
        self.frames.append(keyframe)
        return b"\x00\x00\x00\x01" + (b"\x65" if keyframe else b"\x41") + b"data"

    def set_bitrate(self, bitrate):
        self.bitrate = bitrate
        return True

    def close(self):
        pass


async def _handshake(reader, writer):
    await reader.readexactly(12)
    writer.write(b"RFB 003.008\n")
    await reader.readexactly(2)
    writer.write(b"\x01")
    await reader.readexactly(4)
    writer.write(b"\x01")
    await reader.readexactly(20)
    await reader.readexactly(struct.unpack(">I", await reader.readexactly(4))[0])


def test_h264_frames_carry_the_pointer_shape_and_are_pushed(monkeypatch):
    vnc = _push_session(monkeypatch, FakeScreen)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.TIGHT, vnc.CURSOR, vnc.CONTINUOUS_UPDATES]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        assert await asyncio.wait_for(reader.readexactly(1), 5) == b"\x96"  # EndOfContinuousUpdates
        writer.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))  # EnableContinuousUpdates
        frames = []
        for _ in range(2):  # pushed without a further request
            head = await asyncio.wait_for(reader.readexactly(4), 5)
            count = struct.unpack(">H", head[2:])[0]
            rects = []
            for _ in range(count):
                x, y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
                if encoding == vnc.H264:
                    length, flags = struct.unpack(">II", await reader.readexactly(8))
                    rects.append(("h264", flags, await reader.readexactly(length)))
                elif encoding == vnc.CURSOR:
                    pixels = await reader.readexactly(w * h * 4)
                    mask = await reader.readexactly(((w + 7) // 8) * h)
                    rects.append(("cursor", (x, y, w, h), mask))
            frames.append(rects)
        assert frames[0][0][:2] == ("h264", 1) and frames[0][0][2][4] == 0x65  # a key frame first
        assert frames[0][1] == ("cursor", (1, 0, 4, 2), bytes([0xF0, 0xE0]))  # hotspot, size, mask
        assert frames[1] == [("h264", 0, b"\x00\x00\x00\x01\x41data")]  # the cursor is sent once
        writer.close()
        server.close()

    asyncio.run(scenario())


class BufferingEncoder(FakeEncoder):
    """Like Media Foundation: a frame comes out one encode() call later."""

    def __init__(self, *args):
        super().__init__(*args)
        self.held = None

    def encode(self, raw, size, keyframe=False):
        out, self.held = self.held, raw[:3]
        return b"" if out is None else b"\x00\x00\x00\x01\x41" + bytes(out)


def test_a_buffering_encoder_still_delivers_the_last_change(monkeypatch):
    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", BufferingEncoder)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        assert await asyncio.wait_for(reader.readexactly(1), 5) == b"\x96"
        writer.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))
        payloads = []
        while b"\x20\x20\x20" not in b"".join(payloads):  # the second (last) picture, held by the encoder
            head = await asyncio.wait_for(reader.readexactly(4), 5)
            for _ in range(struct.unpack(">H", head[2:])[0]):
                _x, _y, _w, _h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
                length, _flags = struct.unpack(">II", await reader.readexactly(8))
                payloads.append(await reader.readexactly(length))
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_delayed_key_is_flagged_on_the_wire_only_when_it_arrives(monkeypatch):
    from agent_nexus import vnc

    class Delayed(FakeEncoder):
        holds = True

        def encode(self, raw, size, keyframe=False):
            self.reset = bool(self.frames and self.frames[-1])
            self.frames.append(keyframe)
            if len(self.frames) == 1:
                return b""
            return b"\0\0\1\x65I" if self.reset else b"\0\0\1\x41D"

    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")
    monkeypatch.setattr(vnc, "Screen", FakeScreen)
    monkeypatch.setattr(vnc, "make_input", lambda screen: None)
    monkeypatch.setattr(vnc, "H264Encoder", Delayed)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES])
        try:
            head = await asyncio.wait_for(reader.readexactly(24), 3)
            length, flags = struct.unpack(">II", head[16:])
            assert flags == 1 and await reader.readexactly(length) == b"\0\0\1\x65I"
        finally:
            writer.close()
            server.close()

    asyncio.run(scenario())


def test_lane_switch_during_still_capture_and_generation_change():
    from types import SimpleNamespace
    from agent_nexus import vnc

    async def scenario():
        markers, frames = [], []
        writer = SimpleNamespace(write=lambda data: markers.append(json.loads(data[8:])))
        session = vnc.Session(None, writer, "test")
        session.ext, session.encodings = True, [vnc.H264]
        session.full, session.screen = False, FakeScreen()
        session.encoder = FakeEncoder(64, 48, 100000)
        session.lane = SimpleNamespace(usable=False, gen=1, sender=SimpleNamespace(frame=0),
                                       submit=lambda data, key, ts: frames.append(key))

        async def grab(raw, wait):
            session.lane.usable = True  # becomes usable during an idle wait (no screen changes)
            return bytes(64 * 48 * 4), (64, 48), False

        async def no_wait(*args, **kwargs):
            return None

        async def still_wait():
            pytest.fail("missed the lane switch and waited for another repaint")

        session._pace, session._grab, session._idle_wait = no_wait, grab, still_wait
        session._cursor_rect = no_wait
        try:
            await session._h264_update()
            assert markers == [{"t": "lane-video", "on": True, "gen": 1, "frame": 0}]
            assert frames == [True]
            session.lane.gen = 2  # close and reconnect between two captures
            session._lane_switch()
            assert session.full and markers[-1]["gen"] == 2
            session.encoder_failed = True
            session._lane_switch()
            assert not markers[-1]["on"]
        finally:
            session.capture.shutdown()
            session.encoding.shutdown()
            session.injecting.shutdown()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- Ubuntu updates

class Response:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_ubuntu_update_check_and_manual_install(tmp_path, monkeypatch):
    import httpx

    from agent_nexus import __version__, linux_update
    monkeypatch.setattr(linux_update, "WINDOWS", False)  # the Ubuntu package, wherever the test runs
    monkeypatch.setattr(linux_update, "_gateway", lambda root: "https://hub.example.test")
    deb = {"id": "linux-deb", "version": "99.0.0", "filename": "agent-nexus_99.0.0_amd64.deb",
           "url": "https://cdn.example.test/agent-nexus_99.0.0_amd64.deb", "sha256": "0" * 64}
    monkeypatch.setattr(httpx, "get", lambda url, **_: Response({"items": [deb]}))
    found = linux_update.check(tmp_path)
    assert found["available"] and found["version"] == "99.0.0"
    from agent_nexus import desktop
    assert desktop.read_update(tmp_path)["version"] == "99.0.0"

    monkeypatch.setattr(httpx, "get", lambda url, **_: Response({"items": [{**deb, "version": __version__}]}))
    assert linux_update.check(tmp_path)["available"] is False
    monkeypatch.setattr(httpx, "get", lambda url, **_: Response({"items": [deb]}))
    linux_update.check(tmp_path)

    # a download that does not match the published SHA-256 is refused
    class Stream:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_bytes(self, size):
            yield b"not the package"

    monkeypatch.setattr(httpx, "stream", Stream)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    with pytest.raises(linux_update.UpdateError):
        linux_update.apply(tmp_path)

    import hashlib
    monkeypatch.setattr(httpx, "get", lambda url, **_: Response({"items": [{**deb, "sha256": hashlib.sha256(b"not the package").hexdigest()}]}))
    linux_update.check(tmp_path)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    # no root, no passwordless sudo (CI runners have one), no desktop session: the command to run
    monkeypatch.setattr(linux_update, "_privileged", lambda unattended: None)
    result = linux_update.apply(tmp_path)
    assert result["installed"] is False and "apt install" in result["manual"]
    assert (tmp_path / "cache" / "agent-nexus" / "agent-nexus_99.0.0_amd64.deb").read_bytes() == b"not the package"


def test_check_without_a_gateway_records_the_reason(tmp_path, monkeypatch):
    from agent_nexus import linux_update
    monkeypatch.setattr(linux_update, "_gateway", lambda root: None)
    result = linux_update.check(tmp_path)
    assert result["available"] is False and "网关" in result["error"]
    assert json.loads((tmp_path / ".anx" / "desktop-update.json").read_text(encoding="utf-8"))["error"]


def test_windows_system_update_picks_the_installer_and_schedules_it(tmp_path, monkeypatch):
    import httpx

    from agent_nexus import linux_update
    monkeypatch.setattr(linux_update, "WINDOWS", True)
    monkeypatch.setattr(linux_update, "_gateway", lambda root: "https://hub.example.test")
    items = [{"id": "linux-deb", "version": "99.0.0", "filename": "agent-nexus_99.0.0_amd64.deb", "url": "u1"},
             {"id": "windows-x64", "version": "99.0.0", "filename": "agent-nexus_99.0.0_x64-setup.exe", "url": "u2",
              "sha256": "0" * 64}]
    monkeypatch.setattr(httpx, "get", lambda url, **_: Response({"items": items}))
    found = linux_update.check(tmp_path)
    assert found["available"] and found["deb"]["filename"].endswith("_x64-setup.exe")
    package = tmp_path / "agent-nexus_99.0.0_x64-setup.exe"
    package.write_bytes(b"MZ")
    monkeypatch.setattr(linux_update, "_download", lambda deb: package)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        import subprocess
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(linux_update.subprocess, "run", run)
    result = linux_update.apply(tmp_path)
    assert result == {"installed": True, "version": "99.0.0", "restart": "system"}
    create = next(c for c in calls if "/Create" in c)
    assert create[create.index("/RU") + 1] == "SYSTEM"
    assert "/S /UPDATE" in create[create.index("/TR") + 1]
    assert any("/Run" in c for c in calls)


# --------------------------------------------------------------------------- rate, pacing, quality

def test_libx264_follows_a_new_bit_rate(monkeypatch):
    """x264 takes a new rate at run time only with VBV on from the start."""
    pytest.importorskip("av")
    import os
    import time as _time

    from agent_nexus import vnc
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    width, height = 320, 240

    def rate(encoder, seconds=1.2):
        start, total = _time.monotonic(), 0
        while _time.monotonic() - start < seconds:
            total += len(encoder.encode(os.urandom(width * height * 4), (width, height)))
            _time.sleep(1 / 30)
        return total * 8 / (_time.monotonic() - start)

    encoder = vnc.H264Encoder(width, height, 4_000_000)
    rate(encoder, 0.6)
    high = rate(encoder)
    assert encoder.set_bitrate(500_000)
    rate(encoder, 0.6)
    low = rate(encoder)
    assert low < high / 3, (high, low)
    encoder.close()


class NoisyScreen(FakeScreen):
    """Changes on every capture, instantly."""

    def __init__(self):
        self.n = 0

    def grab_raw(self):
        self.n += 1
        return bytes([self.n % 256]) * (64 * 48 * 4), (64, 48)

    def cursor(self, known=None):
        return None


def _push_session(monkeypatch, screen):
    from agent_nexus import vnc
    monkeypatch.setattr(vnc, "Screen", screen)
    # DXGI is the Windows default: pin the Screen path the fake replaces (else a runner captures for real)
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")
    monkeypatch.setattr(vnc, "make_input", lambda screen: None)
    monkeypatch.setattr(vnc, "H264Encoder", FakeEncoder)
    monkeypatch.setattr(vnc, "h264_available", lambda: (True, ""))
    return vnc


async def _frames(reader, seconds):
    """Count FramebufferUpdates for ``seconds`` (answering nothing else)."""
    import time as _time
    count, end = 0, _time.monotonic() + seconds
    while _time.monotonic() < end:
        try:
            head = await asyncio.wait_for(reader.readexactly(4), max(0.01, end - _time.monotonic()))
        except asyncio.TimeoutError:
            break
        for _ in range(struct.unpack(">H", head[2:])[0]):
            _x, _y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
            if encoding == 50:
                length, _flags = struct.unpack(">II", await reader.readexactly(8))
                await reader.readexactly(length)
        count += 1
    return count


def test_frames_keep_to_the_frame_interval_with_the_prefetch(monkeypatch):
    vnc = _push_session(monkeypatch, NoisyScreen)
    monkeypatch.setattr(vnc, "FRAME_INTERVAL", 1 / 20)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9]  # no fences: the cap, 60 fps rule
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        assert await asyncio.wait_for(reader.readexactly(1), 5) == b"\x96"
        writer.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))
        await _frames(reader, 0.3)
        count = await _frames(reader, 1.0)
        assert 12 <= count <= 23, count  # about 20 a second, not twice that
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_a_timer_that_fires_early_does_not_shorten_the_frame_interval(monkeypatch):
    """Windows before Python 3.13: any message wakes the loop, and a timer due within 15.6 ms runs with it. A drag then
    gave 150 pictures a second at a limit of 60."""
    from types import SimpleNamespace

    from agent_nexus import vnc
    real = asyncio.sleep

    async def scenario():
        async def nothing():
            pass

        host = SimpleNamespace(pending=asyncio.Event(), flow=SimpleNamespace(wait=nothing), _control=lambda: None, rerate=False,
                               _interval=lambda: 0.05, last_capture=vnc.time.monotonic(), on_lane=False, lane=None, switch_to=None,
                               relayout=False, screen=SimpleNamespace(width=64, height=48), _screen_size=(64, 48))
        host.pending.set()
        monkeypatch.setattr(asyncio, "sleep", lambda delay, *a: real(min(delay, 0.002), *a))
        await vnc.Session._pace(host)
        assert vnc.time.monotonic() - host.last_capture >= 0.05

    asyncio.run(scenario())


def test_a_new_quality_takes_effect_on_a_still_screen(monkeypatch):
    class Big(FakeScreen):
        width, height = 2560, 1440

        def grab_raw(self):
            return b"\x10" * (2560 * 1440 * 4), (2560, 1440)

        def cursor(self, known=None):
            return None

    vnc = _push_session(monkeypatch, Big)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await reader.readexactly(12)
        writer.write(b"RFB 003.008\n")
        await reader.readexactly(2)
        writer.write(b"\x01")
        await reader.readexactly(4)
        writer.write(b"\x01")
        width, height = struct.unpack(">HH", await reader.readexactly(4))
        assert (width, height) == vnc.encoded_size(2560, 1440, vnc.DEFAULT_QUALITY) != (2560, 1440)
        await reader.readexactly(16)
        await reader.readexactly(struct.unpack(">I", await reader.readexactly(4))[0])
        encodings = [vnc.H264, vnc.DESKTOP_SIZE, vnc.QUALITY_BASE + 6]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
        await _frames(reader, 0.5)  # the first (key) frame; then the screen stands still
        encodings[-1] = vnc.QUALITY_BASE + 9  # 原画
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        writer.write(struct.pack(">BBHHHH", 3, 1, 0, 0, width, height))
        head = await asyncio.wait_for(reader.readexactly(4), 3)
        assert struct.unpack(">H", head[2:])[0] == 1
        x, y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
        assert (encoding, w, h) == (vnc.DESKTOP_SIZE, 2560, 1440)
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_a_new_quality_of_the_same_size_resends_the_picture_at_its_rate(monkeypatch):
    """Still screen, viewer without fences (an older one): 均衡 -> 极省 shows at once, at 极省's rate."""
    encoders = []

    class Recording(FakeEncoder):
        def __init__(self, *args):
            super().__init__(*args)
            encoders.append(self)

    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Recording)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.DESKTOP_SIZE, vnc.QUALITY_BASE + 6]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, 64, 48))
        await _frames(reader, 0.6)  # the picture, then a still screen
        assert encoders[-1].bitrate == vnc.H264_BITRATE[6]
        encodings[-1] = vnc.QUALITY_BASE + 1
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        writer.write(struct.pack(">BBHHHH", 3, 1, 0, 0, 64, 48))
        assert await _frames(reader, 1.0) >= 1, "the still picture comes again"
        assert encoders[-1].bitrate == vnc.H264_BITRATE[1]
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_a_fixed_rate_encoder_climbs_back_to_the_ceiling_after_a_dip(monkeypatch):
    from agent_nexus import vnc

    class Fixed(FakeEncoder):
        def set_bitrate(self, bitrate):
            return False  # like Media Foundation / Quick Sync: reopen for a new rate

    clock = [1000.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session.quality, session.video = 8, True  # 自动 from a viewer of this release (ANX_VIDEO)
    session.flow.enabled = True
    cap = vnc.H264_BITRATE[8]
    session.encoder = Fixed(64, 48, vnc.START_BITRATE)

    def second(congested=False, rate_bps=None):
        clock[0] += 1.0
        flow = session.flow
        flow.rtts.clear()
        flow.rtts.append((clock[0], 0.05))
        flow.acked.clear()
        if rate_bps:
            for i in range(5):
                flow.acked.append((clock[0] - 1 + i * 0.25, int(rate_bps / 8 / 4)))
        flow.blocked = 0.6 if congested else 0.0
        session._control()
        if session.encoder is None:  # reopened on the next frame
            session.encoder = Fixed(64, 48, session._bitrate())

    for _ in range(40):
        second()
    assert session.encoder.bitrate == cap
    second(congested=True, rate_bps=9_000_000)  # a hiccup
    assert session.encoder.bitrate < cap * 0.6
    for _ in range(40):
        second()
    assert session.encoder.bitrate == cap, "back at the ceiling once the link is clear"


# --------------------------------------------------------------------------- capture/input backends, refusal codes, protocol

def test_the_encoder_module_is_re_exported():
    from agent_nexus import vnc, vnc_h264
    assert vnc.H264Encoder is vnc_h264.H264Encoder
    assert vnc.h264_available is vnc_h264.h264_available and vnc.encoded_size is vnc_h264.encoded_size


def _fake_backend(monkeypatch, name, **attrs):
    import sys
    import types
    module = types.ModuleType(f"agent_nexus.{name}")
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, f"agent_nexus.{name}", module)
    return module


def test_open_screen_falls_back_to_the_mss_screen(monkeypatch):
    import sys
    from agent_nexus import vnc

    class Gdi(FakeScreen):
        pass

    monkeypatch.setattr(vnc, "Screen", Gdi)
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE", raising=False)
    # no backend module shipped (an import of it fails): the mss capture on every platform
    for name in ("vnc_mac", "vnc_dxgi"):
        monkeypatch.setitem(sys.modules, f"agent_nexus.{name}", None)
    for platform in ("linux", "darwin", "win32"):
        assert type(vnc.open_screen(platform)) is Gdi

    class Mac(FakeScreen):
        pass

    class Broken:
        def __init__(self):
            raise OSError("no duplication on this desktop")

    _fake_backend(monkeypatch, "vnc_mac", MacScreen=Mac)
    assert type(vnc.open_screen("darwin")) is Mac
    assert type(vnc.open_screen("linux")) is Gdi
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")  # pinned
    assert type(vnc.open_screen("darwin")) is Gdi
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE")

    class Dxgi(FakeScreen):
        pass

    dxgi = _fake_backend(monkeypatch, "vnc_dxgi", DxgiScreen=Dxgi)
    assert type(vnc.open_screen("win32")) is Gdi  # not on by default (until measured)
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "dxgi")
    assert type(vnc.open_screen("win32")) is Dxgi
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE")
    dxgi.DEFAULT = True
    assert type(vnc.open_screen("win32")) is Dxgi
    dxgi.DxgiScreen = Broken  # it does not open here: GDI for this session
    assert type(vnc.open_screen("win32")) is Gdi


def test_make_input_dispatches_to_the_mac_backend(monkeypatch):
    import sys
    from agent_nexus import vnc
    monkeypatch.setitem(sys.modules, "agent_nexus.vnc_mac", None)
    assert vnc.make_input(FakeScreen(), "darwin") is None  # view only, as before

    class MacInput:
        def __init__(self, screen):
            self.screen = screen

    _fake_backend(monkeypatch, "vnc_mac", MacInput=MacInput)
    screen = FakeScreen()
    made = vnc.make_input(screen, "darwin")
    assert isinstance(made, MacInput) and made.screen is screen


def test_available_gives_a_code_and_macos_delegates(monkeypatch):
    from agent_nexus import vnc
    monkeypatch.setattr(vnc.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    assert vnc.available()[::2] == (False, "no_display")
    monkeypatch.setattr(vnc.sys, "platform", "darwin")
    _fake_backend(monkeypatch, "vnc_mac", available=lambda: (False, "macOS 未授予屏幕录制权限", "mac_screen_permission"))
    ok, why, code = vnc.available()
    assert (ok, code) == (False, "mac_screen_permission") and code in vnc.GRANTABLE


def test_the_refusal_carries_its_code_and_fits_the_close_reason(monkeypatch):
    from agent_nexus import remote, remote_hub as rh, vnc
    monkeypatch.setattr(vnc, "available", lambda: (False, "macOS 未授予屏幕录制权限", "mac_screen_permission"))

    class Writer:
        def __init__(self):
            self.data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

    async def scenario():
        writer = Writer()
        await vnc.DesktopService("host").serve({}, None, writer)
        reader = asyncio.StreamReader()
        reader.feed_data(writer.data)
        reader.feed_eof()
        return await rh.read_frame(reader)

    kind, payload = asyncio.run(scenario())
    body = json.loads(payload)
    assert kind == rh.ERROR and body["code"] == "mac_screen_permission" and "屏幕录制" in body["error"]
    reason = remote.desktop_close_reason(body["error"] * 20, body["code"])
    assert reason.startswith("code:mac_screen_permission ") and len(reason.encode()) <= 123
    assert remote.desktop_close_reason("拒绝" * 100).encode() == ("拒绝" * 100).encode()[:123 // 3 * 3]
    assert remote.desktop_close_reason("no", "bad code;é") == "code:badcode no"


def test_the_local_cores_own_desktop_failures_close_with_a_code_within_123_bytes(tmp_path):
    """desktop_process.py: the tunnel / gateway failing closes the page's socket with 4404 too, so the reason carries
    the error's code (the viewer reconnects on those, desktop-protocol.js closeOutcome) and is cut by UTF-8
    bytes -- a Chinese message cut by characters went past 123 bytes and failed the close (1006, no reason)."""
    from parts import desktop_socket
    from starlette.testclient import TestClient
    from websockets.exceptions import ConnectionClosed

    from agent_nexus import features, remote
    from agent_nexus.desktop_process import Viewing
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app

    sup = Supervisor(tmp_path)
    app = build_app(sup)
    desktop = app.app.state.desktop
    with TestClient(app, base_url=sup.cfg.base_url) as client:
        def close():
            with pytest.raises(ConnectionClosed) as info:
                with desktop_socket(app.app, client.portal.call(desktop.offer, Viewing("pc-x"))) as ws:
                    ws.recv()
            return info.value.rcvd.code, info.value.rcvd.reason

        code, reason = close()  # no gateway: a RoutingError
        assert code == 4404 and reason.startswith("code:routing ")

        async def failing(message):
            assert message["method"] == "hub_call"
            assert message["params"] == {"op": "remote_ticket", "args": {"device_id": "pc-x", "service": "desktop"}}
            raise remote.RemoteError(502, "无法直连：" + "对方的网络不允许打洞" * 20, "p2p_failed")

        # Attach the real control-link object to a synthetic transport; no socket opens.
        app.app.state.hub.attach(failing, {"features": [features.HUB_CALL]})
        code, reason = close()
        assert code == 4404 and reason.startswith("code:p2p_failed 无法直连：") and len(reason.encode()) <= 123
        assert desktop.viewings == {}


def test_the_frame_rate_and_keepalive_pseudo_encodings_are_parsed(monkeypatch):
    vnc = _push_session(monkeypatch, FakeScreen)
    seen = {}

    async def scenario():
        async def serve(reader, writer):
            session = vnc.Session(reader, writer, "host")
            seen["session"] = session
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await session.run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)

        async def send(encodings):
            writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
            await writer.drain()
            await asyncio.sleep(0.2)
            return seen["session"]

        session = await send([vnc.H264, vnc.QUALITY_BASE + 6, vnc.ANX_FPS_BASE - 120, vnc.ANX_KEEPALIVE])
        assert (session.fps, session.keepalive, session.quality) == (120, True, 6)
        session = await send([vnc.H264, vnc.QUALITY_BASE + 6, vnc.ANX_FPS_BASE])  # 自动
        assert (session.fps, session.keepalive) == (0, False)
        session = await send([vnc.H264, vnc.QUALITY_BASE + 3])  # an older viewer
        assert (session.fps, session.keepalive, session.quality) == (0, False, 3)
        writer.close()
        server.close()

    asyncio.run(scenario())


class HintScreen(FakeScreen):
    """A backend that knows whether the screen changed (grab_raw's third item)."""

    def __init__(self, changed, noisy):
        self.n, self.changed, self.noisy = 0, changed, noisy

    def grab_raw(self):
        self.n += 1
        return bytes([self.n % 256 if self.noisy else 1]) * (64 * 48 * 4), (64, 48), self.changed

    def cursor(self, known=None):
        return None


@pytest.mark.parametrize("changed,noisy,moving", [(True, False, True), (False, True, False), (None, True, True)])
def test_the_backends_changed_flag_replaces_the_byte_compare(monkeypatch, changed, noisy, moving):
    vnc = _push_session(monkeypatch, lambda: HintScreen(changed, noisy))
    monkeypatch.setattr(vnc, "FRAME_INTERVAL", 1 / 30)

    async def scenario():
        async def serve(reader, writer):
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                await vnc.Session(reader, writer, "host").run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        assert await asyncio.wait_for(reader.readexactly(1), 5) == b"\x96"
        writer.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))
        await _frames(reader, 0.5)  # the key frame and the settle frames
        count = await _frames(reader, 0.6)
        assert count >= 8 if moving else count == 0, count
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_the_refresh_rate_comes_from_the_display(monkeypatch):
    from agent_nexus import vnc

    class User32:
        def GetDC(self, _):
            return 5

        def ReleaseDC(self, *_):
            self.released = True

    class Gdi32:
        def __init__(self, hz):
            self.hz = hz

        def GetDeviceCaps(self, dc, index):
            assert (dc, index) == (5, 116)
            return self.hz

    user32 = User32()
    assert vnc._refresh_hz(user32, Gdi32(144)) == 144 and user32.released
    assert vnc._refresh_hz(User32(), Gdi32(1)) == vnc.DEFAULT_REFRESH_HZ  # "the hardware default"
    monkeypatch.setattr(vnc.sys, "platform", "linux")
    assert vnc._refresh_hz() == vnc.DEFAULT_REFRESH_HZ


def test_the_capture_limit_the_viewer_shows(monkeypatch):
    """vnc.capture_hz -> the device block's desktop_hz -> /api/devices (主机上限 N fps), without a capture."""
    from agent_nexus import vnc, vnc_mac
    from agent_nexus.devices import _desktop_hz
    monkeypatch.setattr(vnc, "_refresh_hz", lambda: 144)
    assert vnc.capture_hz("win32") == 144
    assert vnc.capture_hz("linux") == vnc.DEFAULT_REFRESH_HZ

    class Quartz:
        def main_display(self):
            return 7

        def mode(self, display):
            assert display == 7
            return 3024, 1964, self.hz

    for hz, want in ((120.0, 120), (0.0, vnc.DEFAULT_REFRESH_HZ)):  # 0: the panel does not say
        Quartz.hz = hz
        monkeypatch.setattr(vnc_mac, "Quartz", Quartz)
        assert vnc.capture_hz("darwin") == want
    monkeypatch.setattr(vnc_mac, "Quartz", lambda: (_ for _ in ()).throw(OSError("no CoreGraphics")))
    assert vnc.capture_hz("darwin") == vnc.DEFAULT_REFRESH_HZ
    assert [_desktop_hz(v) for v in (144, 60, 0, 1, True, "60", None, 5000)] == [144, 60, None, None, None, None, None, None]


def test_desktop_3_is_announced_and_described(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from agent_nexus.cloud import build_cloud_app
    from agent_nexus.features import AGENT_OPTIONAL_FEATURES, agent_anx
    from test_console_m16 import ORIGIN, SERVER_TOKEN, bearer_config
    from test_terminal import connect_device
    assert "desktop/3" in AGENT_OPTIONAL_FEATURES and "desktop/3" in agent_anx(("desktop/3",))["features"]
    auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
    for n, (features, fps) in enumerate(((["remote-hub/1", "desktop/1", "desktop/2"], False),
                                         (["remote-hub/1", "desktop/1", "desktop/2", "desktop/3"], True))):
        root = tmp_path / str(n)
        root.mkdir()
        with TestClient(build_cloud_app(bearer_config(root, monkeypatch), root), base_url=ORIGIN) as client:
            ws = connect_device(client, features)
            try:
                listed = client.get("/api/devices", headers=auth).json()["devices"][0]
                assert (listed["desktop"], listed["desktop_auto"], listed["desktop_fps"]) == (True, True, fps)
            finally:
                ws.__exit__(None, None, None)


# --------------------------------------------------------------------------- host loop (Track C): input, keep-warm, frame rate

async def _session_pair(vnc, encodings, *, holder=None):
    """A served session and a viewer connected to it, past the handshake and SetEncodings."""
    async def serve(reader, writer):
        session = vnc.Session(reader, writer, "host")
        if holder is not None:
            holder["session"] = session
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await session.run()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    await _handshake(reader, writer)
    writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
    if vnc.CONTINUOUS_UPDATES in encodings:
        assert await asyncio.wait_for(reader.readexactly(1), 5) == b"\x96"
        writer.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))
    return server, reader, writer


async def _messages(reader, writer, seconds, log=None):
    """Read server messages for ``seconds``, answering fences: (FramebufferUpdates, fences) and, in
    ``log``, (time, kind, payload sizes) of each."""
    import time as _time
    updates = fences = 0
    end = _time.monotonic() + seconds
    while _time.monotonic() < end:
        try:
            kind = (await asyncio.wait_for(reader.readexactly(1), max(0.01, end - _time.monotonic())))[0]
        except TimeoutError:
            break
        if kind == 0:
            sizes = []
            for _ in range(struct.unpack(">xH", await reader.readexactly(3))[0]):
                _x, _y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
                if encoding == 50:
                    length, _flags = struct.unpack(">II", await reader.readexactly(8))
                    sizes.append(len(await reader.readexactly(length)))
                elif encoding == -239:
                    await reader.readexactly(w * h * 4 + ((w + 7) // 8) * h)
            updates += 1
            if log is not None:
                log.append((_time.monotonic(), "update", sizes))
        elif kind == 248:
            _flags, length = struct.unpack(">xxxIB", await reader.readexactly(8))
            payload = await reader.readexactly(length)
            writer.write(struct.pack(">BxxxIB", 248, 0, len(payload)) + payload)  # the answer
            fences += 1
            if log is not None:
                log.append((_time.monotonic(), "fence", []))
        else:
            raise AssertionError(f"unexpected message {kind}")
    return updates, fences


class TouchScreen(FakeScreen):
    """Still until an input event; the app then repaints ``repaint`` seconds later."""

    def __init__(self, repaint=0.0):
        self.n, self.touched, self.repaint, self.grabs = 0, None, repaint, 0

    def grab_raw(self):
        import time as _time
        self.grabs += 1
        if self.touched is not None and _time.monotonic() - self.touched >= self.repaint:
            self.touched, self.n = None, self.n + 1
        return bytes([self.n % 256]) * (64 * 48 * 4), (64, 48)

    def cursor(self, known=None):
        return None


class TouchInput:
    def __init__(self, screen):
        self.screen = screen

    def pointer(self, mask, x, y):
        import time as _time
        self.screen.touched = _time.monotonic()

    def key(self, down, keysym):
        self.pointer(0, 0, 0)


@pytest.mark.parametrize("repaint", [0.0, 0.010])
def test_input_after_a_long_still_screen_is_seen_at_once(monkeypatch, repaint):
    """The first move after a pause: the input wakes the look at the screen (a 1 s still poll here) and
    a slow repaint is caught by the re-checks after it."""
    import time as _time
    screens = []
    vnc = _push_session(monkeypatch, lambda: screens.append(TouchScreen(repaint)) or screens[-1])
    monkeypatch.setattr(vnc, "make_input", TouchInput)
    monkeypatch.setattr(vnc, "IDLE_POLL_STILL", 1.0)
    monkeypatch.setattr(vnc, "HOT_SECONDS", 0.2)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9])
        await _messages(reader, writer, 1.5)  # the key frame, its settle frames; then still (polled each 1 s)
        latencies = []
        for _ in range(3):
            sent = _time.monotonic()
            writer.write(struct.pack(">BBHH", 5, 0, 10, 10))  # PointerEvent
            log = []
            await _messages(reader, writer, 0.3, log)
            assert log, "no frame after the input"
            latencies.append(log[0][0] - sent)
            await _messages(reader, writer, 0.5)  # settle; still again
        assert max(latencies) < 0.15, latencies  # not the 1 s poll
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_the_idle_poll_and_the_rechecks_after_input(monkeypatch):
    from agent_nexus import vnc
    clock = [1000.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session.changed_at = clock[0] - 3.0  # still for 3 s
    session.last_capture = session.looked_at = clock[0] - 0.01
    assert vnc.IDLE_POLL_STILL <= 0.033 and session._idle_poll() == vnc.IDLE_POLL_STILL
    assert session._recheck() is None
    session._touched()  # an input event
    assert session.poke.is_set() and session._idle_poll() == vnc.IDLE_POLL
    assert session._recheck() == pytest.approx(clock[0] + vnc.INPUT_RECHECKS[0])
    session.last_capture = clock[0] + 0.02  # a pipelined capture's slot is not a look: still the first
    assert session._recheck() == pytest.approx(clock[0] + vnc.INPUT_RECHECKS[0])
    session.looked_at = clock[0] + 0.005  # looked once (nothing yet): the next re-check
    assert session._recheck() == pytest.approx(clock[0] + vnc.INPUT_RECHECKS[1])
    session.looked_at = clock[0] + 0.03
    assert session._recheck() is None
    clock[0] += vnc.HOT_SECONDS + 0.1
    assert session._idle_poll() == vnc.IDLE_POLL_STILL


def test_the_jpeg_path_polls_a_still_screen_slowly_again_after_input(monkeypatch):
    """No H.264 (JPEG/Raw): after an input and HOT_SECONDS, a still screen is looked at about once per
    IDLE_POLL_STILL again -- not in a busy loop (the re-checks count from the last real look)."""
    import time as _time
    grabs = []

    class Counted(FakeScreen):
        def grab(self):
            grabs.append(_time.monotonic())
            return super().grab()

    class Input:
        def __init__(self, screen):
            pass

        def pointer(self, mask, x, y):
            pass

        def key(self, down, keysym):
            pass

    vnc = _push_session(monkeypatch, Counted)
    monkeypatch.setattr(vnc, "make_input", Input)
    monkeypatch.setattr(vnc, "HOT_SECONDS", 0.2)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.TIGHT, vnc.CONTINUOUS_UPDATES])

        async def drain():
            while await reader.read(65536):
                pass

        draining = asyncio.ensure_future(drain())
        await asyncio.sleep(0.5)
        writer.write(struct.pack(">BBHH", 5, 0, 10, 10))  # PointerEvent
        await asyncio.sleep(0.5)  # past HOT_SECONDS
        start = _time.monotonic()
        await asyncio.sleep(1.0)
        draining.cancel()
        writer.close()
        server.close()
        return sum(1 for t in grabs if t >= start)

    looks = asyncio.run(scenario())
    assert 10 <= looks <= 1.5 / vnc.IDLE_POLL_STILL, looks


def test_a_poke_cuts_the_idle_wait_short(monkeypatch):
    import time as _time

    from agent_nexus import vnc
    monkeypatch.setattr(vnc, "IDLE_POLL_STILL", 5.0)

    async def scenario():
        session = vnc.Session(None, None, "host")
        session.screen = FakeScreen()
        session.last_capture = _time.monotonic()
        waiting = asyncio.ensure_future(session._idle_wait())
        await asyncio.sleep(0.05)
        assert not waiting.done()
        started = _time.monotonic()
        session._touched()
        assert await asyncio.wait_for(waiting, 1) == 0.0
        return _time.monotonic() - started

    assert asyncio.run(scenario()) < 0.1


@pytest.mark.parametrize("keepalive", [True, False])
def test_heartbeat_fences_while_still_only_when_offered(monkeypatch, keepalive):
    vnc = _push_session(monkeypatch, FakeScreen)

    async def scenario():
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.QUALITY_BASE + 6]
        if keepalive:
            encodings.append(vnc.ANX_KEEPALIVE)
        server, reader, writer = await _session_pair(vnc, encodings)
        await _messages(reader, writer, 0.8)  # the pictures and their settle frames
        updates, fences = await _messages(reader, writer, 1.0)
        writer.close()
        server.close()
        return updates, fences

    updates, fences = asyncio.run(scenario())
    assert updates == 0
    assert 3 <= fences <= 7 if keepalive else fences == 0, fences


def test_keep_warm_repeats_stop_when_they_are_not_cheap(monkeypatch):
    sizes = {"n": 10}

    class Sized(FakeEncoder):
        def encode(self, raw, size, keyframe=False):
            return b"\x00\x00\x00\x01\x41" + b"x" * sizes["n"]

    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Sized)
    monkeypatch.setattr(vnc, "REPEAT_HZ", 10)
    monkeypatch.setattr(vnc, "REPEAT_AFTER", 0.2)

    async def scenario():
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.ANX_KEEPALIVE, vnc.QUALITY_BASE + 6]
        server, reader, writer = await _session_pair(vnc, encodings)
        await _messages(reader, writer, 0.8)
        cheap, _ = await _messages(reader, writer, 1.0)
        sizes["n"] = 4000  # a repeat that costs: no more of them until the screen changes
        await _messages(reader, writer, 0.3)
        costly, _ = await _messages(reader, writer, 1.0)
        writer.close()
        server.close()
        return cheap, costly

    cheap, costly = asyncio.run(scenario())
    assert 6 <= cheap <= 12 and costly == 0, (cheap, costly)


def test_the_viewers_frame_rate_sets_the_interval_the_ceiling_and_the_encoder(monkeypatch):
    from agent_nexus import vnc
    monkeypatch.setattr(vnc, "h264_available", lambda: (True, ""))

    class Monitor:
        refresh_hz = 144

    session = vnc.Session(None, None, "host")
    session.screen, session.encodings, session.quality = Monitor(), [vnc.H264], 6
    cap = vnc.H264_BITRATE[6]
    assert (session._interval(), session._cap()) == (vnc.FRAME_INTERVAL, cap)  # 自动: as before
    session.fps = 30
    assert session._interval() == pytest.approx(1 / 30) and session._cap() == cap // 2
    session.fps = 120
    assert session._interval() == pytest.approx(1 / 120) and session._cap() == cap * 2
    assert session._encoder_fps() == 120
    session.fps = 240  # above the monitor: held to it (the ceiling still doubles, no more)
    assert session._interval() == pytest.approx(1 / 144) and session._cap() == cap * 2
    Monitor.refresh_hz = 60
    session.fps = 120
    assert session._interval() == pytest.approx(1 / 60) and session._encoder_fps() == 60

    # 自动 on a 144 Hz monitor: above 60 only after FAST_AFTER clean control steps, back after FAST_DROP
    # unclean ones -- and the encoder is told the rate the frames are paced at
    Monitor.refresh_hz = 144
    session.fps = 0
    clean = [True]
    session._clean = lambda: clean[0]
    for _ in range(vnc.FAST_AFTER - 1):
        session._follow_fast()
        assert session._interval() == pytest.approx(1 / 60) and session._encoder_fps() == 60
    session._follow_fast()
    assert session._interval() == pytest.approx(1 / 144) and session._encoder_fps() == 144
    clean[0] = False
    session._follow_fast()
    clean[0] = True
    session._follow_fast()  # one unclean step in between: stays
    assert session._encoder_fps() == 144
    clean[0] = False
    for _ in range(vnc.FAST_DROP):
        session._follow_fast()
    assert session._interval() == pytest.approx(1 / 60) and session._encoder_fps() == 60
    session.flow.enabled, session.target = True, 1_500_000  # a thin link: 30 fps, and the encoder is told 30
    assert session._interval() == pytest.approx(1 / 30) and session._encoder_fps() == 30

    # end to end: the encoder is opened at the scaled ceiling and told the frame rate
    encoders = []

    class Rated(FakeEncoder):
        def __init__(self, width, height, bitrate, fps=60):
            super().__init__(width, height, bitrate)
            self.fps = fps
            encoders.append(self)

    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Rated)

    async def scenario():
        encodings = [vnc.H264, vnc.QUALITY_BASE + 6, vnc.ANX_FPS_BASE - 30]
        server, reader, writer = await _session_pair(vnc, encodings)
        writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, 64, 48))
        await _messages(reader, writer, 0.6)
        writer.close()
        server.close()

    asyncio.run(scenario())
    assert (encoders[-1].fps, encoders[-1].bitrate) == (30, vnc.H264_BITRATE[6] // 2)


def test_the_warm_encoder_takes_the_viewers_frame_rate_in_place(monkeypatch):
    """Opened during the handshake at 自动's 60: one with set_fps takes the viewer's 30 (no second open)."""
    encoders = []

    class Rated(FakeEncoder):
        def __init__(self, width, height, bitrate, fps=60):
            super().__init__(width, height, bitrate)
            self.fps, self.closed = fps, False
            encoders.append(self)

        def set_fps(self, fps):
            self.fps = fps
            return True

        def close(self):
            self.closed = True

    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Rated)

    async def scenario():
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 6, vnc.ANX_FPS_BASE - 30]
        server, reader, writer = await _session_pair(vnc, encodings)
        await _messages(reader, writer, 0.6)
        writer.close()
        server.close()

    asyncio.run(scenario())
    assert len(encoders) == 1 and encoders[0].fps == 30  # (closed when the session ends)


def test_settle_frames_refine_until_the_output_is_small(monkeypatch):
    """An encoder that holds nothing (NVENC, x264): after a big change the same picture again until an
    output is small (the refinement the tight VBV leaves to the next frames), at most SETTLE_FRAMES."""
    sizes = []
    plan = [6000, 6000, 3000, 100, 50, 50]  # key frame, the change, two refinements, then small

    class Shrinking(FakeEncoder):
        holds = False

        def encode(self, raw, size, keyframe=False):
            n = plan.pop(0) if plan else 50
            sizes.append(n)
            return b"\x00\x00\x00\x01\x41" + b"x" * n

    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Shrinking)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9])
        updates, _ = await _messages(reader, writer, 1.0)
        writer.close()
        server.close()
        return updates

    # key frame (6000: refined by the next, also the change, 6000), 3000, 100: small -- stop
    assert asyncio.run(scenario()) == 4 and sizes == [6000, 6000, 3000, 100]


@pytest.mark.parametrize("holds,expected", [(False, 2), (True, 2 + 2)])
def test_settle_frames_only_for_an_encoder_that_holds_frames(monkeypatch, holds, expected):
    class Encoder(FakeEncoder):
        pass

    Encoder.holds = holds
    vnc = _push_session(monkeypatch, FakeScreen)
    monkeypatch.setattr(vnc, "H264Encoder", Encoder)
    assert vnc.SETTLE_OUTPUTS == 2

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9])
        updates, _ = await _messages(reader, writer, 1.0)  # the first picture, the change, (settle frames)
        writer.close()
        server.close()
        return updates

    assert asyncio.run(scenario()) == expected


def test_the_picture_is_compared_once_per_capture_off_the_event_loop(monkeypatch):
    import threading
    calls = {"compares": 0, "grabs": 0, "threads": set()}

    class Counted(bytes):
        def __ne__(self, other):
            calls["compares"] += 1
            calls["threads"].add(threading.current_thread().name)
            return bytes.__ne__(self, other)

        __eq__ = None  # only != is used

    class Screen(NoisyScreen):
        def grab_raw(self):
            calls["grabs"] += 1
            self.n += 1
            return Counted(bytes([self.n // 3 % 256]) * (64 * 48 * 4)), (64, 48)  # changes every 3rd capture

    vnc = _push_session(monkeypatch, Screen)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9])
        updates, _ = await _messages(reader, writer, 1.0)
        writer.close()
        server.close()
        return updates

    assert asyncio.run(scenario()) >= 5
    assert 0 < calls["compares"] <= calls["grabs"], calls
    assert calls["threads"] and all(name.startswith("anx-vnc") for name in calls["threads"]), calls["threads"]


def test_a_backend_that_waits_for_changes_is_not_polled(monkeypatch):
    import threading
    import time as _time
    state = {"grabs": 0, "waits": 0, "change": threading.Event()}

    class Waiting(FakeScreen):
        def __init__(self):
            self.n = 0

        def wait_change(self, timeout):
            state["waits"] += 1
            if state["change"].wait(timeout):
                state["change"].clear()
                return True
            return False

        def grab_raw(self):
            state["grabs"] += 1
            return bytes([self.n]) * (64 * 48 * 4), (64, 48), state["grabs"] <= 1 or self.n > 0

        def cursor(self, known=None):
            return None

    screens = []
    vnc = _push_session(monkeypatch, lambda: screens.append(Waiting()) or screens[-1])

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 9])
        await _messages(reader, writer, 0.6)
        grabs = state["grabs"]
        await _messages(reader, writer, 0.5)  # still: waited on, not captured
        assert state["grabs"] == grabs and state["waits"] >= 5, state
        screens[0].n = 1
        sent = _time.monotonic()
        state["change"].set()
        log = []
        await _messages(reader, writer, 0.3, log)
        assert log and log[0][0] - sent < 0.1
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_stale_round_trips_do_not_raise_the_bit_rate(monkeypatch):
    from agent_nexus import vnc
    clock = [1000.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session.flow.enabled = True
    session.target = 4_000_000
    session.flow.rtts.append((clock[0] - 5.0, 0.02))  # the last answer: 5 s ago (an idle screen)
    clock[0] += 1.0
    session._control()
    assert session.target == 4_000_000
    clock[0] += vnc.RTT_WINDOW  # samples past their window are forgotten without a new answer
    assert session.flow.rtt_min() == 0.1 and not session.flow.rtts
    session.flow.rtts.append((clock[0], 0.02))  # a fresh one (a heartbeat's answer)
    clock[0] += 1.0
    session._control()
    assert session.target == 6_000_000


def test_heartbeat_answers_are_no_delivery_rate_samples(monkeypatch):
    from agent_nexus import vnc
    flow = vnc.Flow()
    fence = flow.fence(0)
    flow.ack(fence[9:])
    assert len(flow.rtts) == 1 and not flow.acked


def test_one_millisecond_timers_on_windows_for_the_session(monkeypatch):
    from agent_nexus import vnc

    class Winmm:
        def __init__(self, result=0):
            self.calls, self.result = [], result

        def timeBeginPeriod(self, ms):
            self.calls.append(("begin", ms))
            return self.result

        def timeEndPeriod(self, ms):
            self.calls.append(("end", ms))
            return 0

    winmm = Winmm()
    with vnc._timer_resolution("win32", winmm) as took:
        assert took and winmm.calls == [("begin", 1)]
    assert winmm.calls == [("begin", 1), ("end", 1)]
    refused = Winmm(result=97)  # TIMERR_NOCANDO: nothing to undo
    with vnc._timer_resolution("win32", refused) as took:
        assert not took
    assert refused.calls == [("begin", 1)]
    with vnc._timer_resolution("linux", winmm) as took:
        assert not took
    assert len(winmm.calls) == 2


def test_a_reopened_capture_takes_the_input_with_it(monkeypatch):
    """Session._recapture: the input backend maps onto the new screen (its origin, a Retina scale)."""
    from agent_nexus import vnc

    class Old:
        def close(self):
            self.closed = True

    new = object()
    monkeypatch.setattr(vnc, "open_screen", lambda: new)

    async def go():
        session = vnc.Session(None, None, "host")
        session.screen = Old()
        session.input = type("In", (), {"screen": session.screen})()
        real_sleep = asyncio.sleep
        monkeypatch.setattr(vnc.asyncio, "sleep", lambda s: real_sleep(0))
        await session._recapture(OSError("secure desktop"))
        assert session.screen is new and session.input.screen is new and session.full
        session.capture.shutdown(wait=False)
        session.encoding.shutdown(wait=False)

    asyncio.run(go())


def test_the_session_clock_is_fine_grained_on_windows_before_3_13(monkeypatch):
    """GetTickCount64 (monotonic on Windows before 3.13) moves in 15.6 ms steps: too coarse for the input
    re-checks at 4/12/25 ms. vnc then reads perf_counter; elsewhere the plain module is used."""
    import importlib
    import sys as _sys
    import time as _time
    from agent_nexus import vnc
    monkeypatch.setattr(_sys, "platform", "win32")
    monkeypatch.setattr(_sys, "version_info", (3, 12, 9, "final", 0))
    try:
        reloaded = importlib.reload(vnc)
        assert reloaded.time.monotonic is _time.perf_counter
        assert reloaded.time.sleep is _time.sleep  # the rest is the time module
    finally:
        monkeypatch.undo()
        importlib.reload(vnc)
    fine = _sys.platform == "win32" and _sys.version_info < (3, 13)
    assert (vnc.time.monotonic is _time.perf_counter) if fine else (vnc.time is _time)


# --------------------------------------------------------------------------- the browser's video socket (WP6)

def _lane_frame(number: int, key: bool, width: int = 64, height: int = 48, gen: int = 1):
    from agent_nexus import lane_wire as lw
    flags = (lw.F_KEY | lw.F_RESET_CTX) if key else 0
    au = b"\x00\x00\x00\x01" + (b"\x65" if key else b"\x41") + number.to_bytes(4, "big")
    return lw.Frame(frame=number, cap_ts=1000 + number, data=struct.pack(">HH", width, height) + au,
                    flags=flags, gen=gen)


def test_the_video_message_carries_the_header_and_the_access_unit():
    from agent_nexus import desktop_video as dv
    data = dv.pack(7, 123456, 1920, 1080, b"\x00\x00\x00\x01\x65AU", key=True, reset=True)
    assert len(data) == dv.HEADER.size + 7 and dv.HEADER.size == 14
    assert data[:2] == b"\x01\x03"
    assert dv.unpack(data) == {"key": True, "reset": True, "frame": 7, "cap_ts": 123456, "width": 1920,
                               "height": 1080, "au": b"\x00\x00\x00\x01\x65AU"}
    assert dv.unpack(b"\x02" + data[1:]) is None and dv.unpack(data[:13]) is None


def test_the_sink_starts_at_a_key_frame_and_drops_deltas_behind_a_backlog():
    """Core-side drop: more than two frames waiting for the socket -> deltas stop, a key frame is asked for
    (once per KEY_GAP_S), and the key frame that comes drops the frames still waiting before it."""
    from agent_nexus import desktop_video as dv
    clock = [0.0]
    keys = []
    sink = dv.VideoSink(None, lambda: keys.append(clock[0]), clock=lambda: clock[0])
    sink.offer(_lane_frame(1, False), 64, 48, b"d")  # no key frame yet
    assert not sink.queue and keys == [0.0]
    sink.offer(_lane_frame(2, True), 64, 48, b"k")
    for n in (3, 4):
        sink.offer(_lane_frame(n, False), 64, 48, b"d")
    assert [dv.unpack(m)["frame"] for m in sink.queue] == [2, 3, 4]
    sink.offer(_lane_frame(5, False), 64, 48, b"d")  # three waiting: behind
    assert sink.await_key and len(sink.queue) == 3 and sink.stats["backlogs"] == 1
    assert keys == [0.0], "throttled: within KEY_GAP_S of the last ask"
    clock[0] = 1.0
    sink.offer(_lane_frame(6, False), 64, 48, b"d")
    assert keys == [0.0, 1.0] and len(sink.queue) == 3
    sink.offer(_lane_frame(7, True), 64, 48, b"k")
    assert [dv.unpack(m)["frame"] for m in sink.queue] == [7], "the key frame replaces what still waited"
    assert sink.stats["dropped"] == 1 + 2 + 3
    sink.close()
    sink.offer(_lane_frame(8, True), 64, 48, b"k")
    assert not sink.queue


def test_serve_drops_deltas_while_the_socket_is_stalled_and_resumes_at_a_key_frame():
    """desktop_video.serve with a socket whose sends stall (a browser that does not keep up): frames from a
    fake lane go on arriving, deltas are dropped in the core, a key frame is asked for, and once the socket
    drains the next thing the browser gets is a key frame; {"t":"kf"} from the browser is a PLI."""
    from agent_nexus import desktop_video as dv

    class StallingSocket:
        def __init__(self):
            self.sent = []
            self.gate = asyncio.Event()
            self.gate.set()
            self.inbox: asyncio.Queue = asyncio.Queue()
            self.closed = None

        async def send_bytes(self, data):
            await self.gate.wait()
            self.sent.append(dv.unpack(data))

        async def receive(self):
            return await self.inbox.get()

        async def close(self, code=1000, reason=""):
            self.closed = code

    class FakeSession:
        def __init__(self):
            self.keys = 0
            self.sink = None

        def request_lane_key(self):
            self.keys += 1

        def attach_video(self, sink):
            self.sink = sink
            return True

        def detach_video(self, sink):
            self.sink = None

    async def scenario():
        socket, session = StallingSocket(), FakeSession()
        serving = asyncio.create_task(dv.serve(socket, session))
        await asyncio.sleep(0)
        sink = session.sink
        number = 0

        async def frames(count, key_first=False):
            nonlocal number
            for i in range(count):
                number += 1
                sink.offer(_lane_frame(number, key_first and i == 0), 64, 48, b"x" * 100)
                await asyncio.sleep(0.005)

        await frames(5, key_first=True)
        assert [f["frame"] for f in socket.sent] == [1, 2, 3, 4, 5] and socket.sent[0]["key"]
        socket.gate.clear()  # the browser stops reading
        await frames(10)
        assert session.keys >= 1 and sink.await_key and sink.stats["dropped"] >= 6
        socket.gate.set()
        await asyncio.sleep(0.02)
        before = len(socket.sent)
        await frames(3)  # deltas still: dropped until the key frame
        assert len(socket.sent) == before
        await frames(3, key_first=True)
        after = socket.sent[before:]
        assert after[0]["key"] and [f["frame"] for f in after] == list(range(after[0]["frame"], number + 1))
        await asyncio.sleep(dv.KEY_GAP_S + 0.05)  # (asks are throttled to one per KEY_GAP_S)
        keys = session.keys
        socket.inbox.put_nowait({"type": "websocket.receive", "text": '{"t":"kf"}'})
        await asyncio.sleep(0.01)
        assert session.keys == keys + 1
        socket.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(serving, 2)
        assert session.sink is None and sink.closed

    asyncio.run(scenario())


def test_the_video_route_streams_lane_frames_from_a_fake_lane(tmp_path):
    """desktop_part.py /desktop/video?sid=: a live session's sid attaches the socket -- the splice's admitted frames
    go there (from a key frame, the RFB stream gets none), {"t":"kf"} reaches the lane, and closing the socket
    puts the frames back into the RFB stream; a wrong sid is closed with 4404."""
    from starlette.testclient import TestClient
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    from agent_nexus import desktop_video as dv
    from agent_nexus import remote, rfb_splice
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app

    class FakeLane:
        """The viewer lane's interface the session uses (request_key), frames fed by the test."""
        def __init__(self):
            self.keys = 0

        def request_key(self):
            self.keys += 1

    sup = Supervisor(tmp_path)
    app = build_app(sup)
    session = remote.DesktopSession(None, "the ticket", lane_mode="on")
    session.lane = FakeLane()
    splice = session.splice = rfb_splice.Splice(request_key=session.request_lane_key)
    splice.client.phase = splice.server.phase = "msgs"
    splice.server.size = (64, 48)
    splice._marker({"t": "lane-video", "on": True, "gen": 1, "frame": 0})
    produced = []

    async def feed(numbers, key_at=()):
        for n in numbers:
            data = splice.frame(_lane_frame(n, n in key_at))
            produced.append(data)
            await asyncio.sleep(0.02)  # a frame interval: the socket keeps up (no core-side drop)

    client = TestClient(app, base_url=sup.cfg.base_url)
    with client:
        child = app.app.state.desktop.child
        port = client.portal.call(child.up)["socket"]
        child.part.sessions["token"] = session

        def video(sid):
            return connect(f"ws://127.0.0.1:{port}/desktop/video?sid={sid}", origin=sup.cfg.base_url, proxy=None)
        with pytest.raises(ConnectionClosed) as info:
            with video("nope") as ws:
                ws.recv()
        assert info.value.rcvd.code == 4404
        with video(session.video_sid) as ws:
            deadline = time.monotonic() + 3
            while session.video is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert session.video is not None and session.lane.keys == 1, "attached: a key frame asked for"
            client.portal.call(feed, [1, 2, 3, 4, 5, 6], (3,))
            got = [dv.unpack(ws.recv()) for _ in range(4)]
            assert [g["frame"] for g in got] == [3, 4, 5, 6] and got[0]["key"] and got[0]["reset"]
            assert (got[0]["width"], got[0]["height"]) == (64, 48) and got[0]["au"].startswith(b"\x00\x00\x00\x01\x65")
            assert produced == [None] * 6 and splice.injected == 0, "the RFB stream got none of them"
            keys = session.lane.keys
            ws.send(json.dumps({"t": "kf"}))
            deadline = time.monotonic() + 3
            while session.lane.keys == keys and time.monotonic() < deadline:
                time.sleep(0.01)
            assert session.lane.keys > keys
        deadline = time.monotonic() + 3
        while session.video is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session.video is None and splice.sink is None
        client.portal.call(feed, [7, 8], (8,))
        assert produced[-2] is None and produced[-1] is not None, "back inline from the next key frame"
        assert splice.injected == 1


def test_the_lane_video_reaches_the_browsers_video_socket_end_to_end(monkeypatch):
    """A real host VNC with the lane and a viewer core asking for it (test_lane's harness): the hello the
    browser gets carries lane_ws (the host's own does not), the video socket attached by that sid gets the
    lane's frames starting with a key frame, and the RFB stream stops carrying them."""
    from test_lane import Browser, FakePath, _browser, _desktop_env

    from agent_nexus import desktop_video as dv
    from agent_nexus import lane, remote
    from agent_nexus import lane_wire as wire
    from agent_nexus import remote_hub as rh
    vnc = _desktop_env(monkeypatch)
    host_lane = {"digest": wire.ticket_digest("the ticket").hex(), "mode": "lan"}
    received = []

    async def send(data):
        received.append(dv.unpack(data))

    async def until(predicate, timeout):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            assert asyncio.get_running_loop().time() < deadline, "timed out"
            await asyncio.sleep(0.01)

    async def scenario():
        async def serve(reader, writer):
            writer.write(rh.frame(rh.READY, {"service": "desktop"}))
            await writer.drain()
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                await vnc.Session(reader, writer, "host", lane=host_lane).run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        viewer = remote.DesktopSession(FakePath(server.sockets[0].getsockname()[1]), "the ticket", lane_mode="lan")
        browser, log = Browser(), []
        running = asyncio.create_task(viewer.run(browser))
        reading = asyncio.create_task(_browser(browser, log, lambda: False))
        sink = dv.VideoSink(send, viewer.request_lane_key)
        writing = asyncio.create_task(sink.run())
        try:
            await until(lambda: viewer.lane is not None and viewer.lane.usable and viewer.splice.injected > 0, 8)
            injected = viewer.splice.injected
            assert viewer.attach_video(sink) and viewer.video is sink
            await until(lambda: len(received) >= 20, 8)
            exts = [m for kind, m, *_ in log if kind == "ext"]
            hello = next(m for m in exts if m.get("t") == "hello")
            assert hello["lane_ws"] == viewer.video_sid and "lane" in hello["video"]
            assert received[0]["key"] and received[0]["reset"] and received[0]["au"].startswith(b"\x00\x00\x00\x01\x65")
            assert (received[0]["width"], received[0]["height"]) == (64, 48)
            for previous, current in zip(received, received[1:]):
                assert current["key"] or current["frame"] == previous["frame"] + 1
            # at most a frame or two already on its way into the RFB stream when the socket attached
            assert viewer.splice.injected <= injected + 2
        finally:
            browser.leave()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(running, 5)
            for task in (reading, writing):
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            server.close()
            for endpoint in [e for e in lane.LaneEndpoint._shared.values() if isinstance(e, lane.LaneEndpoint)]:
                endpoint.close()
        assert viewer.video is None and sink.closed, "the session's end closes the video socket"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["off", "lan"])
def test_every_picture_of_an_app_session_goes_to_its_socket(monkeypatch, mode):
    """The app draws the picture (remote.picture_sid): what the host writes into the RFB stream and what comes over
    the lane both wait for the app's socket, from a key frame on and in order; the page gets its updates without
    them. A socket that comes back starts at a new key frame."""
    from test_lane import _desktop, _desktop_env

    from agent_nexus import desktop_video as dv
    from agent_nexus import lane_wire as wire
    from agent_nexus import remote
    vnc = _desktop_env(monkeypatch)
    viewers, tasks = [], []
    hold = remote.DesktopSession._hold_pictures
    monkeypatch.setattr(remote.DesktopSession, "_hold_pictures", lambda self: (viewers.append(self), hold(self))[1])

    async def pictures(viewer, count):
        got = []

        async def send(data):
            got.append(dv.unpack(data))
        sink = dv.VideoSink(send, viewer.request_lane_key)
        assert viewer.attach_video(sink)
        tasks.append(asyncio.create_task(sink.run()))
        while len(got) < count:
            await asyncio.sleep(0.01)
        sink.close()
        viewer.detach_video(sink)
        return got

    async def app():
        while not viewers or len(viewers[0].video.queue) < 3 or (mode == "lan" and not viewers[0].splice.video_on):
            await asyncio.sleep(0.01)
        return [await pictures(viewers[0], 12), await pictures(viewers[0], 8)]

    async def scenario():
        lane = {"digest": wire.ticket_digest("the ticket").hex(), "mode": "lan"} if mode == "lan" else None
        running = asyncio.create_task(app())
        log = []
        with contextlib.suppress(asyncio.TimeoutError):  # the page's stream is still once the lane has the video
            *_, log = await _desktop(vnc, host_lane=lane, viewer_mode=mode, until=lambda *_: running.done(), picture="a" * 22,
                                     seconds=4.0 if mode == "lan" else 8.0)
        first, second = await asyncio.wait_for(running, 1)
        assert not [item for item in log if item[0] == "h264"], "the page decodes nothing"
        for got in (first, second):
            assert got[0]["key"] and (got[0]["width"], got[0]["height"]) == (64, 48)
            numbers = [g["frame"] for g in got if g["frame"]]  # those of the lane; 0: out of the RFB stream
            assert numbers == sorted(numbers) and bool(numbers) is (mode == "lan")

    asyncio.run(scenario())


def test_an_update_without_its_pictures_keeps_the_rest_of_it():
    """A framebuffer update with a picture, a cursor and a new size: the sink gets the picture with its flags, the
    page the other two rectangles and the right count -- none left is an update still (noVNC then asks again)."""
    from agent_nexus import rfb_splice
    splice = rfb_splice.Splice()
    splice.client.phase = splice.server.phase = "msgs"
    got = []
    splice.take_pictures = True
    splice.set_sink(lambda frame, w, h, au: got.append((frame.key, frame.reset, w, h, au)))
    key = b"\x00\x00\x00\x01\x67sps\x00\x00\x00\x01\x65idr"
    size = struct.pack(">HHHHi", 0, 0, 64, 48, rfb_splice.DESKTOP_SIZE)
    cursor = struct.pack(">HHHHi", 0, 0, 8, 1, rfb_splice.CURSOR) + bytes(8 * 4 + 1)
    picture = rfb_splice.h264_update(64, 48, key, True)[4:]
    (left,) = splice.down(struct.pack(">BxH", 0, 3) + size + picture + cursor)
    assert left == struct.pack(">BxH", 0, 2) + size + cursor
    assert got == [(True, True, 64, 48, key)] and splice.server.size == (64, 48)
    (left,) = splice.down(rfb_splice.h264_update(64, 48, b"\x00\x00\x00\x01\x41p", False))
    assert left == struct.pack(">BxH", 0, 0) and got[1][:2] == (False, False)


@pytest.mark.parametrize("data, key", [
    (b"\0\0\0\1\x67s\0\0\0\1\x68p\0\0\0\1\x65i", True), (b"\0\0\0\1\x09\x10\0\0\0\1\x41p", False), (b"\0\0\1\x41p", False),
    (b"\0\0\0\1\x40\1v\0\0\0\1\x42\1s\0\0\0\1\x26\1i", True), (b"\0\0\0\1\x02\1p", False),
    (b"\x12\0\x0a\x01\0", True), (b"\x12\0\x32\x01\0", False), (b"", False)])
def test_a_key_picture_is_told_in_every_codec(data, key):
    from agent_nexus.vnc_h264 import starts_key
    assert starts_key(data) is key


def test_a_session_without_a_lane_refuses_the_video_socket_and_its_hello_has_no_lane_ws(monkeypatch):
    """Feature gate: a viewer core with the lane off (or a host without it) adds nothing to the hello and
    attaches no video socket -- the browser keeps the inline video."""
    from test_lane import _desktop, _desktop_env

    from agent_nexus import desktop_video as dv
    vnc = _desktop_env(monkeypatch)
    refused = []

    def until(viewer, sessions, log):
        if not refused:
            refused.append(viewer.attach_video(dv.VideoSink(None)))
        return len([item for item in log if item[0] == "h264"]) >= 5

    async def scenario():
        for host_lane, mode in ((None, "on"), ({"digest": "00" * 32, "mode": "on"}, "off")):
            refused.clear()
            _viewer, _sessions, log = await _desktop(vnc, host_lane=host_lane, viewer_mode=mode, until=until)
            hello = next(m for kind, m, *_ in log if kind == "ext" and m.get("t") == "hello")
            assert "lane_ws" not in hello and refused == [False]

    asyncio.run(scenario())


def test_a_disconnected_windows_session_is_refused_with_its_code(monkeypatch):
    """131: the only Windows session was an RDP one whose client had closed -- no picture by GDI or DXGI. The
    viewer now gets ``session_disconnected`` (its guidance, then reconnects until the session is back) instead
    of a session that never shows a first picture."""
    from agent_nexus import remote_hub as rh, vnc
    monkeypatch.setattr(vnc, "available", lambda: (True, "", ""))
    monkeypatch.setattr(vnc, "session_disconnected", lambda: True)

    class Writer:
        def __init__(self):
            self.data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

    async def scenario():
        writer = Writer()
        await vnc.DesktopService("host").serve({}, None, writer)
        reader = asyncio.StreamReader()
        reader.feed_data(writer.data)
        reader.feed_eof()
        return await rh.read_frame(reader)

    kind, payload = asyncio.run(scenario())
    assert kind == rh.ERROR and json.loads(payload)["code"] == "session_disconnected"


def test_session_disconnected_is_false_off_windows():
    from agent_nexus import vnc, winsession
    if sys.platform != "win32":
        assert vnc.session_disconnected() is False and winsession.own_session_disconnected() is False
        assert winsession.connect_state(1) is None


def test_recapture_backs_off_and_ends_in_a_disconnected_session(monkeypatch):
    """A capture that keeps failing is reopened after 0.5, 1, 2, 2 ... s (heartbeats meanwhile), not every 0.5 s
    for hours; in a disconnected Windows session it ends after DISCONNECTED_GRACE (the viewer's reconnect is
    then refused with its reason). A capture that works again starts the count afresh."""
    from agent_nexus import vnc
    clock = [1000.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr(vnc.asyncio, "sleep", sleep)
    monkeypatch.setattr(vnc, "open_screen", lambda: object())
    disconnected = [False]
    monkeypatch.setattr(vnc, "session_disconnected", lambda: disconnected[0])

    class Old:
        def close(self):
            pass

    async def go():
        session = vnc.Session(None, None, "host")
        session.screen = Old()
        try:
            waits = []
            for _ in range(4):
                before = clock[0]
                await session._recapture(OSError("BitBlt"))
                waits.append(round(clock[0] - before, 3))
            assert waits == [vnc.RECAPTURE_FIRST, 2 * vnc.RECAPTURE_FIRST, vnc.RECAPTURE_MAX, vnc.RECAPTURE_MAX]
            assert max(slept) <= vnc.KEEPALIVE_INTERVAL + 1e-9  # the heartbeat goes on while it waits
            disconnected[0] = True
            with pytest.raises(vnc._SessionDisconnected):
                await session._recapture(OSError("BitBlt"))
            session.capture_failing_since, session.recaptures = None, 0  # a capture worked (as _grab does)
            before = clock[0]
            await session._recapture(OSError("BitBlt"))  # disconnected, but not for DISCONNECTED_GRACE yet
            assert round(clock[0] - before, 3) == vnc.RECAPTURE_FIRST
        finally:
            session.capture.shutdown(wait=False)
            session.encoding.shutdown(wait=False)

    asyncio.run(go())
