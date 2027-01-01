"""The codecs better than H.264 (agent_nexus/vnc_h264.py BETTER, docs/design.md §22): how a key picture is told, which
ones are offered, and what the session does with the viewer's choice."""
import asyncio
import json
import struct
import subprocess
import time

import pytest

from agent_nexus import cli, vnc, vnc_h264

HEVC_KEY = b"\0\0\0\1\x40\1\x0c" + b"\0\0\0\1\x42\1\1" + b"\0\0\0\1\x44\1\xc0" + b"\0\0\1\x28\1\xaf"
AV1_KEY = b"\x12\x00\x0a\x03abc\x32\x02xy"


def test_key_pictures():
    hevc, av1 = vnc_h264.hevc_starts_key, vnc_h264.av1_starts_key
    assert hevc(HEVC_KEY) is True
    assert hevc(b"\0\0\0\1\x4e\1\5" + b"\0\0\0\1\x02\1\xd0") is False  # an SEI, then an ordinary slice
    assert hevc(HEVC_KEY[:14]) is None and hevc(b"") is None  # headers only
    assert av1(AV1_KEY) is True
    assert av1(b"\x12\x00\x32\x02xy") is False
    assert av1(b"\x12\x00") is None and av1(b"") is None
    long = bytes([0x2a, 0x80 | 5, 1]) + b"m" * 133  # metadata with a two-byte length before the frame
    assert av1(b"\x12\x00" + long + b"\x32\x01x") is False and av1(b"\x12\x00" + long + b"\x0a\x01s") is True


@pytest.mark.parametrize("codec", sorted(vnc_h264.BETTER))
def test_a_real_one_begins_with_a_key_picture_and_makes_one_when_asked(codec):
    """On a machine whose graphics card encodes it (a Mac: HEVC); not run elsewhere."""
    pytest.importorskip("av")
    if codec not in vnc_h264.better_codecs():
        pytest.skip(f"this computer does not encode {codec}")
    encoder = vnc_h264.BETTER[codec](320, 240, 2_000_000)
    starts = []
    try:
        for n in range(6):
            data = encoder.encode(bytes([n * 20, 90, 200, 255]) * (320 * 240), (320, 240), keyframe=n in (0, 4))
            starts.append((encoder.reset, encoder.starts_key(data)) if data else None)
    finally:
        encoder.close()
    told = [s for s in starts if s]
    assert told[0] == (True, True) and told.count((True, True)) == 2
    assert all(reset == bool(key) for reset, key in told)


def test_the_colours_are_hd_ones(monkeypatch):
    """BT.709, as viewers take an HD picture to be; swscale's own BT.601 turned a full green into 216."""
    av = pytest.importorskip("av")
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    monkeypatch.setattr(vnc_h264.H264Encoder, "working", None)
    monkeypatch.setattr(vnc_h264.H264Encoder, "_working_variant", None)
    encoder = vnc_h264.H264Encoder(320, 240, 8_000_000)
    decoder, seen = av.CodecContext.create("h264", "r"), []
    try:
        data = b"".join(encoder.encode(bytes([0, 255, 0, 255]) * (320 * 240), (320, 240), n == 0) for n in range(4))
    finally:
        encoder.close()
    for packet in decoder.parse(data) + decoder.parse(b""):
        seen += decoder.decode(packet)
    assert int(seen[0].colorspace) == vnc_h264.BT709
    y, u, v = (bytes(plane)[50] for plane in seen[0].planes)
    assert abs(y - 173) <= 3 and abs(u - 42) <= 3 and abs(v - 26) <= 3  # BT.601: 145, 54, 34


def test_only_what_opens_is_offered(monkeypatch, capsys):
    class Here:
        def __init__(self, width, height, bitrate):
            pass

        def close(self):
            pass

    def missing(*_):
        raise RuntimeError("no such encoder")

    monkeypatch.setattr(vnc_h264, "BETTER", {"av1": missing, "hevc": Here})
    assert cli.main(["__encoders"]) == 0
    assert json.loads(capsys.readouterr().out) == ["hevc"]


def test_they_are_tried_out_once_in_a_process_that_ends(monkeypatch):
    runs, answers = [], [b"[]", b'["av1", "vp9"]']

    def run(argv, **options):
        runs.append(argv[-1])
        time.sleep(0.05)
        return subprocess.CompletedProcess(argv, 0, stdout=answers.pop(0))

    monkeypatch.setattr(vnc_h264, "_better", ())
    monkeypatch.setattr(vnc_h264, "gpu_vendors", lambda: ())
    monkeypatch.setattr(vnc_h264.subprocess, "run", run)
    assert vnc_h264.better_codecs(wait=False) == () and not runs, "asked at a session's start: no time to try"
    assert vnc_h264.better_codecs() == (), "nothing (the driver is not up yet): asked again at the next session"
    vnc_h264.warm()
    assert vnc_h264.better_codecs() == ("av1",) and runs == ["__encoders"] * 2, "one at a time"
    assert vnc_h264.better_codecs(wait=False) == ("av1",)


def test_no_process_for_a_card_that_has_none(monkeypatch):
    monkeypatch.setattr(vnc_h264, "_better", ())
    monkeypatch.setattr(vnc_h264.sys, "platform", "win32")
    monkeypatch.setattr(vnc_h264, "gpu_vendors", lambda: (0x8086,))
    monkeypatch.setattr(vnc_h264.subprocess, "run", lambda *a, **k: pytest.fail("started"))
    assert vnc_h264.better_codecs() == ()


def test_one_pinned_encoder_is_the_only_one(monkeypatch):
    monkeypatch.setattr(vnc_h264, "gpu_vendors", lambda: ())
    opened = []
    monkeypatch.setattr(vnc_h264.H264Encoder, "_first_open", lambda self, name: opened.append(name) or 1 / 0)
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    pytest.importorskip("av")
    for encoder in vnc_h264.BETTER.values():
        with pytest.raises(RuntimeError):
            encoder(64, 48, 1_000_000)
    assert opened == []


class Fake:
    """An encoder of one codec (BETTER / H264Encoder stand-in)."""

    def __init__(self, codec, fails=False):
        self.codec, self.fails, self.made = codec, fails, []

    def __call__(self, width, height, bitrate, fps=60):
        if self.fails:
            raise RuntimeError("the driver refuses")
        encoder = type("Encoder", (), {"codec": self.codec, "chroma": "420", "name": self.codec + "_fake", "holds": False,
                                       "close": lambda s: setattr(s, "closed", True), "closed": False,
                                       "set_bitrate": lambda s, rate: True})()
        encoder.width, encoder.height, encoder.bitrate, encoder.fps = width, height, bitrate, fps
        self.made.append(encoder)
        return encoder


class Writer:
    data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass


def session_with(monkeypatch, *encodes, known=True, fails=()):
    h264, better = Fake("h264"), {codec: Fake(codec, codec in fails) for codec in vnc_h264.BETTER}
    monkeypatch.setattr(vnc, "H264Encoder", h264)
    monkeypatch.setattr(vnc, "BETTER", better)
    monkeypatch.setattr(vnc, "better_codecs", lambda wait=True: encodes if wait or known else ())
    session = vnc.Session(None, Writer(), "host")
    session.screen = type("Monitor", (), {"width": 1920, "height": 1080, "refresh_hz": 60})()
    session.fb = (1920, 1080)
    session.quality, session.video, session.ext = 9, True, True
    return session, h264, better


def ask(session, **message):
    session._ext_message(json.dumps(message).encode())


async def want(session, *codecs, quality=9):
    """The viewer's SetEncodings."""
    numbers = {name: number for number, name in vnc.ANX_CODECS.items()}
    values = [50, vnc.QUALITY_BASE + quality, vnc.ANX_VIDEO, *(numbers[codec] for codec in codecs)]
    session.reader = asyncio.StreamReader()
    session.reader.feed_data(struct.pack(f">BxH{len(values)}i", 2, len(values), *values))
    session.reader.feed_eof()
    with pytest.raises(asyncio.IncompleteReadError):
        await session._messages()


def test_the_first_picture_is_in_the_best_codec_of_both(monkeypatch):
    async def scenario():
        session, h264, better = session_with(monkeypatch, "av1", "hevc")
        await want(session, "av1", "hevc")
        first = await session._encoder()
        assert first.codec == "av1" and not h264.made and session._cap() == 30_000_000, "the same picture takes fewer bits"
        session._apply_rate()
        await session._offer_codecs()
        assert b'{"t":"codecs","encodes":["av1","hevc"]}' in session.writer.data.replace(b" ", b"")
        await want(session, "av1", "hevc")
        session._apply_rate()
        assert session.encoder is first, "nothing changed"
        ask(session, t="chroma", mode="444")
        assert session._codec() == "h264" and session._cap() == 50_000_000, "4:4:4 is H.264's alone"
        ask(session, t="chroma", mode="420")
        await want(session)  # H.264 by hand
        session._apply_rate()
        assert session.encoder is None and session.full, "a new stream, from a key picture"
        second = await session._encoder()
        assert second.codec == "h264" and session._cap() == 50_000_000
        await want(session, "hevc", "av1", quality=6)
        session._apply_rate()
        assert (await session._encoder()).codec == "hevc", "the viewer's order"
        assert session._cap() == vnc.H264_BITRATE[6], "the lower qualities keep their bits"
        session.encoding.shutdown(wait=True)
        assert first.closed and second.closed

    asyncio.run(scenario())


def test_a_session_before_they_are_known_begins_with_h264(monkeypatch):
    async def scenario():
        session, _, _ = session_with(monkeypatch, "hevc", known=False)
        await want(session, "av1", "hevc")
        assert (await session._encoder()).codec == "h264"
        session._apply_rate()
        await session._offer_codecs()
        session._apply_rate()
        assert (await session._encoder()).codec == "hevc"
        session.encoding.shutdown(wait=True)

    asyncio.run(scenario())


def test_a_host_without_any_says_nothing(monkeypatch):
    async def scenario():
        session, _, _ = session_with(monkeypatch)
        await want(session, "av1", "hevc")
        await session._offer_codecs()
        assert session.writer.data == b"" and session._codec() == "h264" and not session.reopen

    asyncio.run(scenario())


def test_one_that_does_not_open_after_all_is_followed_by_the_next(monkeypatch):
    async def scenario():
        session, _, better = session_with(monkeypatch, "av1", "hevc", fails=("av1",))
        await want(session, "av1", "hevc")
        assert (await session._encoder()).codec == "hevc" and session.codecs == ("hevc",), "not tried again"
        session.encoder, better["hevc"].fails = None, True
        assert (await session._encoder()).codec == "h264" and session.codecs == ()
        session.encoding.shutdown(wait=True)

    asyncio.run(scenario())
