"""Remote desktop quality and rate control (agent_nexus/vnc.py, vnc_h264.py): 自动 at the native size up to
2560x1600, a higher start and ceilings, the viewer's feedback driving the bit rate between control steps,
in-place / reopen rate changes spaced out, 4:4:4 where the encoder takes it, the JPEG path's dirty hint, and
the console's WebSocket without permessage-deflate."""
import asyncio
import socket
import threading
import time

import pytest

from agent_nexus import vnc, vnc_h264


# --------------------------------------------------------------------------- sizes and rates

def test_auto_sends_the_native_size_up_to_2560x1600_and_scales_only_above():
    assert vnc.encoded_size(2560, 1440, 8) == (2560, 1440)
    assert vnc.encoded_size(2560, 1600, 8) == (2560, 1600)
    assert vnc.encoded_size(1920, 1080, 8) == (1920, 1080)
    width, height = vnc.encoded_size(3840, 2160, 8)
    assert width * height <= vnc_h264.MAX_AUTO_PIXELS and abs(width / height - 16 / 9) < 0.01
    assert vnc.encoded_size(3840, 2160, 9) == (3840, 2160)  # 原画: always the screen's own
    assert vnc.encoded_size(2560, 1440, 6) != (2560, 1440)  # 均衡 and below: about 1920x1200, as before
    assert vnc_h264.SCALE_FILTER in ("AREA", "LANCZOS")


def test_start_bitrate_and_ceilings():
    assert vnc.H264_BITRATE[8] == 30_000_000 and vnc.H264_BITRATE[9] == 50_000_000
    assert vnc.start_bitrate(8, (1920, 1080)) == 6_000_000
    assert vnc.start_bitrate(8, (2560, 1440)) == int(6_000_000 * 2560 * 1440 / (1920 * 1080))
    assert vnc.start_bitrate(9, (3840, 2160)) == 12_000_000  # twice at most
    assert vnc.start_bitrate(8, (640, 360)) == 3_000_000  # half at least
    assert vnc.start_bitrate(6, (2560, 1440)) == vnc.START_BITRATE
    assert vnc.start_bitrate(1, (2560, 1440)) == vnc.H264_BITRATE[1]  # never above the ceiling


def test_a_new_quality_starts_at_its_own_rate():
    class Monitor:
        width, height, refresh_hz = 2560, 1440, 60

    session = vnc.Session(None, None, "host")
    session.screen, session.quality, session.video = Monitor(), 8, True
    assert session._start_target() == vnc.start_bitrate(8, (2560, 1440))
    session.video = False  # an older viewer's 自动: the old start
    assert session._start_target() == vnc.START_BITRATE


# --------------------------------------------------------------------------- the viewer's feedback

def test_feedback_reports_are_checked_and_say_when_the_viewer_lags():
    feedback = vnc.Feedback()
    assert not feedback.fresh()
    assert not feedback.update({"rx": -1})
    assert not feedback.update({"rx": True})
    assert feedback.update({"rx": 1_000_000, "q": 1, "rq": 0, "dec": 5, "fps": 60}, now=10.0)
    assert feedback.fresh(10.5) and not feedback.fresh(10.0 + vnc.FEEDBACK_FRESH + 0.1)
    assert feedback.rx == 1_000_000 and feedback.skip == 0
    assert not feedback.behind(1 / 60)
    feedback.update({"q": vnc.BACKLOG_FRAMES})
    assert feedback.behind(1 / 60)
    feedback.update({"rq": vnc.BACKLOG_FRAMES})
    assert feedback.behind(1 / 60)
    feedback.update({"dec": 80})  # decoding takes longer than two frame intervals (and 50 ms)
    assert feedback.behind(1 / 60) and not feedback.behind(1 / 10)


class Encoder:
    """An encoder whose rate follows in place (x264-like); ``name`` picks the cost (h264_nvenc: a key frame)."""

    def __init__(self, bitrate, name="libx264", in_place=True):
        self.bitrate, self.name, self.in_place = bitrate, name, in_place
        self.changes, self.closed = [], False

    def set_bitrate(self, bitrate):
        if not self.in_place:
            return False
        self.bitrate = bitrate
        self.changes.append(bitrate)
        return True

    def close(self):
        self.closed = True


@pytest.fixture
def clocked(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session.quality = 8
    session.flow.enabled = True
    session.screen = type("Monitor", (), {"width": 2560, "height": 1440, "refresh_hz": 60})()
    session.encodings = [vnc.H264, vnc.ANX_VIDEO]
    session.video = True  # a viewer of this release (SetEncodings listed ANX_VIDEO)
    monkeypatch.setattr(vnc, "h264_available", lambda: (True, ""))

    def advance(seconds, rtt=0.02, rate_bps=None, sent_bps=None):
        clock[0] += seconds
        session.flow.rtts.append((clock[0], rtt))
        for log, bps in ((session.flow.acked, rate_bps), (session.flow.sent, sent_bps)):
            if bps:
                log.clear()
                for i in range(5):
                    log.append((clock[0] - 1 + i * 0.25, int(bps / 8 / 4)))
        session._control()

    return session, clock, advance


def test_route_migration_keeps_ack_debt_but_drops_cross_route_delay_and_bandwidth(clocked):
    session, clock, advance = clocked
    flow = session.flow
    advance(1, rtt=.003, rate_bps=20_000_000, sent_bps=20_000_000)
    session.feedback.update({"rx": 2_500_000, "fps": 60})
    old_ack = flow.fence(1234)[-8:]
    session.full = False
    clock[0] += .3
    session._resumed()
    assert session.full and session.pending.is_set()
    assert flow.bytes == 1234 and len(flow.inflight) == 1
    assert flow.rate() is None and flow.sent_rate() is None and session._delivered() is None
    clock[0] += .4  # a reply that includes time spent detached or replaying
    flow.ack(old_ack)
    assert flow.bytes == 0 and not flow.inflight and not flow.rtts and not flow.acked
    fresh_ack = flow.fence(456)[-8:]
    clock[0] += .065  # a new, slower path is not 62 ms of congestion on the old one
    flow.ack(fresh_ack)
    assert flow.rtt_min() == pytest.approx(.065)
    assert flow.rtt_recent() == pytest.approx(.065)
    assert list(flow.acked) == [(clock[0], 456)]


def test_the_rate_ramps_every_half_second_while_the_viewer_keeps_up(clocked):
    session, clock, advance = clocked
    session.target = 6_000_000
    session.encoder = Encoder(6_000_000)
    advance(vnc.CONTROL_PERIOD)  # the first raise: a second's worth at most (nothing raised before)
    assert session.target == pytest.approx(6_000_000 * vnc.RAMP_PER_SECOND, rel=0.01)
    advance(vnc.CONTROL_PERIOD)  # then compounded per step
    assert session.target == pytest.approx(9_000_000 * vnc.RAMP_PER_SECOND ** vnc.CONTROL_PERIOD, rel=0.01)
    for _ in range(12):
        advance(vnc.CONTROL_PERIOD)
    assert session.target == vnc.H264_BITRATE[8]  # 6 -> 30 Mbit/s within a few seconds
    assert session.encoder.bitrate == vnc.H264_BITRATE[8]


def test_a_lagging_viewer_brings_the_rate_down_between_control_steps(clocked):
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    advance(vnc.CONTROL_PERIOD)  # a control step now: the next one is CONTROL_PERIOD away
    before = session.target
    lagging = {"rx": 1_000_000, "q": 5, "rq": 0, "dec": 4, "fps": 30}
    session.feedback.update(lagging, now=clock[0])
    advance(0.02)
    assert session.target == before, "one report that lags is no backlog yet (a burst, a held frame)"
    session.feedback.update(lagging, now=clock[0])
    advance(0.02)  # the second in a row, between control steps: cut at once
    assert session.target == pytest.approx(min(before * 0.85, 8_000_000 * 0.85))
    assert session.encoder.bitrate == session.target
    cut = session.target
    for _ in range(3):  # the same report, re-read every frame for its whole freshness: one cut, not several
        advance(vnc.FAST_LOWER_GAP)
    assert session.target == cut
    session.feedback.update(lagging, now=clock[0])  # still behind: the backlog drains over a few reports
    advance(vnc.FAST_LOWER_GAP)
    assert session.target == cut, "one cut per backlog"
    # caught up: re-armed, and up again
    session.feedback.update({"rx": 1_000_000, "q": 0, "fps": 30}, now=clock[0])
    low = session.target
    advance(vnc.CONTROL_PERIOD)
    advance(vnc.CONTROL_PERIOD)
    assert session.target > low
    assert not session.backlog_cut


def test_a_lagging_viewer_on_a_light_moment_keeps_the_start_rate(clocked):
    """A viewer that lags while the content is light (a few hundred kbit/s taken in): the cut stops at the
    quality's start rate, not at 85 % of that trickle -- the next big change would be encoded starved."""
    session, clock, advance = clocked
    session.quality = 9
    session.fb = (1920, 1080)
    session.target = 50_000_000
    session.encoder = Encoder(50_000_000)
    advance(vnc.CONTROL_PERIOD)
    lagging = {"rx": 40_000, "q": 5, "rq": 0, "dec": 4, "fps": 30}
    session.feedback.update(lagging, now=clock[0])
    advance(0.02)
    session.feedback.update(lagging, now=clock[0])
    advance(0.02)
    assert session.backlog_cut
    assert session.target == pytest.approx(vnc.start_bitrate(9, (1920, 1080)))

def test_a_decoder_bound_viewer_gets_fewer_frames_not_starved_bits(clocked):
    """A decoder that cannot keep up at any bit rate (4:4:4 in software at 2560x1600, a throttled tab): one
    cut, then the frame rate comes down while the link stays calm -- the rate does not drain to the minimum."""
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    assert session._auto_fps() == 60
    for _ in range(40):  # 10 s of reports that all say it lags
        session.feedback.update({"rx": 2_500_000, "q": 6, "fps": 40}, now=clock[0])
        advance(0.25)
    assert session.target >= 20_000_000 * 0.85 * 0.85 > vnc.MIN_BITRATE * 10
    assert session.decoder_fps is not None and vnc.DECODER_FPS_MIN <= session._auto_fps() < 60
    held = session.decoder_fps
    for _ in range(int(vnc.DECODER_FPS_RECOVER / 0.25) + 2):  # it keeps up: back up step by step
        session.feedback.update({"rx": 2_500_000, "q": 0, "fps": 40}, now=clock[0])
        advance(0.25)
    assert session.decoder_fps is None or session.decoder_fps > held


def test_a_still_screens_report_is_no_delivery_sample(clocked):
    """Heartbeats only (no pictures in the report): its tiny receive rate must not drag the target down."""
    session, clock, advance = clocked
    session.target = 20_000_000
    session.feedback.update({"rx": 120, "q": 0, "fps": 0}, now=clock[0])
    assert session._delivered() is None  # no fence samples either
    for _ in range(vnc.BEHIND_REPORTS):  # and a backlog: cut by 30 %, not to 0
        session.feedback.update({"rx": 120, "q": 4, "fps": 0}, now=clock[0])
        advance(0.02)
    assert session.target == pytest.approx(20_000_000 * 0.7)


def test_round_trips_growing_cut_the_rate_at_once(clocked):
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    for _ in range(4):
        advance(0.1, rtt=0.02)
    for _ in range(4):  # frames queue on the way: the sender sent its 20, 10 got through
        advance(0.01, rtt=0.4, rate_bps=10_000_000, sent_bps=20_000_000)
    assert session.target <= 10_000_000 * 0.85


def test_a_round_trip_spike_on_content_limited_traffic_cuts_the_current_rate(clocked):
    """Scrolling at 2 of a 20 Mbit/s target: what got through is what the content needed, not the link's
    limit -- one spike takes 15 % off the target, not 90 %."""
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    for _ in range(4):
        advance(0.1, rtt=0.02)
    for _ in range(2):  # a spike (within one control step: one cut)
        advance(0.01, rtt=0.4, rate_bps=2_000_000, sent_bps=2_000_000)
    assert session.target == pytest.approx(20_000_000 * 0.85)


@pytest.mark.parametrize(("blocked", "expected"), [(0, 17_000_000), (0.4, 6_800_000)])
def test_one_link_cut_when_the_fast_and_periodic_checks_share_the_sample(clocked, blocked, expected):
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    advance(0.125, rtt=0.007)
    clock[0] += 0.375  # both checks are due at the same control boundary
    session.flow.rtts.append((clock[0], 1.350))
    session.flow.blocked = blocked
    session.feedback.update({"rx": 1_000_000, "fps": 60})
    session._control()
    assert session.fast_cuts == {"link": 1}
    assert session.target == pytest.approx(expected)
    assert session.encoder.bitrate == pytest.approx(expected)


@pytest.mark.parametrize(("sample_age", "blocked", "expected"), [
    (1.25, 0, 20_000_000),
    (1.25, 0.80, 6_800_000),  # 40% byte pressure in the two-second interval
    (0.75, 0, 17_000_000),
])
def test_periodic_rate_down_requires_fresh_rtt_or_independent_byte_pressure(clocked, sample_age, blocked, expected):
    session, clock, _ = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    clock[0] += 2
    session.flow.rtts.extend(((clock[0] - 2.0, 0.007), (clock[0] - sample_age, 1.350)))
    session.flow.blocked = blocked
    session.feedback.update({"rx": 1_000_000, "fps": 60})
    session._control()
    assert not session.fast_cuts, "the newest RTT is outside the fast path's 500 ms window"
    assert session.target == pytest.approx(expected)
    assert session.encoder.bitrate == pytest.approx(expected)


def test_an_idr_costly_encoder_changes_its_rate_seldom(clocked):
    """NVENC (a key frame per in-place change): up at most every IDR_RAISE_GAP, down every IDR_LOWER_GAP by
    IDR_LOWER_CHANGE x (smaller cuts after IDR_SMALL_LOWER_GAP) -- never two key frames a second."""
    session, clock, advance = clocked
    session.target = 6_000_000
    session.encoder = Encoder(6_000_000, name="h264_nvenc")
    for _ in range(int(6 / vnc.CONTROL_PERIOD)):
        advance(vnc.CONTROL_PERIOD)
    changes = session.encoder.changes
    assert 1 <= len(changes) <= 6 / vnc.IDR_RAISE_GAP + 1
    # x264 (free in place) follows every step
    session.target, session.encoder, session.retuned_at = 6_000_000, Encoder(6_000_000), 0.0
    for _ in range(4):
        advance(vnc.CONTROL_PERIOD)
    assert len(session.encoder.changes) == 4
    # congestion: cuts every FAST_LOWER_GAP move the target, NVENC follows at most every IDR_LOWER_GAP
    session.target, session.encoder, session.retuned_at = 20_000_000, Encoder(20_000_000, name="h264_nvenc"), 0.0
    for _ in range(4):
        advance(0.1, rtt=0.02)
    start = clock[0]
    for _ in range(40):  # 4 s of growing round trips
        advance(0.1, rtt=0.5, rate_bps=8_000_000, sent_bps=16_000_000)
    changes = session.encoder.changes
    assert 1 <= len(changes) <= (clock[0] - start) / vnc.IDR_LOWER_GAP + 1, changes


def test_old_viewers_keep_the_old_auto_profile(clocked):
    """A viewer without ANX_VIDEO (no feedback, no render-queue pruning) asking 自动: about 1920x1200, the old
    14 Mbit/s ceiling and the old climb; one of this release: the native size and 30 Mbit/s."""
    session, clock, advance = clocked
    session.video = False
    assert session._cap() == vnc.LEGACY_AUTO_BITRATE
    assert session._profile() == 7
    assert session._start_target() == vnc.START_BITRATE
    session.target, session.encoder = 6_000_000, Encoder(6_000_000)
    advance(vnc.CONTROL_PERIOD)
    assert session.target == pytest.approx(6_000_000 * vnc.LEGACY_RAMP_PER_SECOND, rel=0.01)
    session.video = True
    assert session._cap() == vnc.H264_BITRATE[8] and session._profile() == 8


def test_set_encodings_with_anx_video_picks_the_new_auto():
    import struct

    def run(*values):
        session = vnc.Session(None, None, "host")
        session.screen = type("Monitor", (), {"width": 2560, "height": 1440, "refresh_hz": 60})()
        data = bytes([2]) + struct.pack(">xH", len(values)) + struct.pack(f">{len(values)}i", *values)

        class Reader:
            async def readexactly(self, n):
                nonlocal data
                if len(data) < n:
                    raise asyncio.IncompleteReadError(b"", n)
                chunk, data = data[:n], data[n:]
                return chunk

        session.reader = Reader()
        with pytest.raises(asyncio.IncompleteReadError):
            asyncio.run(session._messages())
        return session

    old = run(vnc.H264, vnc.QUALITY_BASE + 8)
    assert old.quality == 8 and old._legacy_auto() and old.relayout
    assert old._cap() == vnc.LEGACY_AUTO_BITRATE
    new = run(vnc.H264, vnc.QUALITY_BASE + 8, vnc.ANX_VIDEO)
    assert new.quality == 8 and not new._legacy_auto() and new.relayout
    assert new._cap() == vnc.H264_BITRATE[8]
    assert new.target == vnc.start_bitrate(8, (2560, 1440))


def test_a_fixed_rate_encoder_is_never_reopened_in_a_burst(clocked):
    session, clock, advance = clocked
    session.target = 20_000_000
    reopened = []

    def fresh():
        session.encoder = Encoder(session._bitrate(), name="h264_mf", in_place=False)

    fresh()
    for _ in range(40):  # 2 s of frames from a viewer that lags all along
        session.feedback.update({"rx": 500_000, "q": 6, "fps": 30}, now=clock[0])
        advance(0.05)
        if session.encoder is None:
            reopened.append(clock[0])
            fresh()
    assert len(reopened) == 1, reopened  # REOPEN_LOWER_GAP apart at most


# --------------------------------------------------------------------------- 4:4:4

def test_libx264_encodes_4_4_4_when_asked_and_4_2_0_otherwise():
    pytest.importorskip("av")
    full = vnc_h264.H264Encoder(64, 48, 2_000_000, chroma="444")
    try:
        if full.name != "libx264":
            pytest.skip(f"{full.name} opened first here")
        assert full.chroma == "444" and full.context.pix_fmt == "yuv444p"
        data = full.encode(b"\x40" * (128 * 96 * 4), (128, 96), keyframe=True)  # scaled (SCALE_FILTER) too
        sps = data.index(b"\x00\x00\x01\x67") + 4
        assert data[sps] == 244  # profile_idc: High 4:4:4 Predictive (the viewer's avc1.f4...)
    finally:
        full.close()
    plain = vnc_h264.H264Encoder(64, 48, 2_000_000)
    try:
        assert plain.chroma == "420" and plain.context.pix_fmt == "yuv420p"
    finally:
        plain.close()


def test_an_encoder_without_4_4_4_stays_at_4_2_0(monkeypatch):
    pytest.importorskip("av")
    monkeypatch.setattr(vnc_h264.H264Encoder, "CHROMA444", {})
    encoder = vnc_h264.H264Encoder(64, 48, 2_000_000, chroma="444")
    try:
        assert encoder.chroma == "420"
    finally:
        encoder.close()


def test_the_session_reopens_at_the_asked_chroma_and_tells_the_viewer(monkeypatch):
    made = []

    class Chroma:
        name = "fake"

        def __init__(self, width, height, bitrate, fps=60, chroma="420"):
            self.width, self.height, self.bitrate, self.fps = width, height, bitrate, fps
            self.chroma = chroma
            self.closed = False
            made.append(self)

        def set_bitrate(self, bitrate):
            self.bitrate = bitrate
            return True

        def close(self):
            self.closed = True

    class Writer:
        def __init__(self):
            self.data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

    monkeypatch.setattr(vnc, "H264Encoder", Chroma)

    async def scenario():
        session = vnc.Session(None, Writer(), "host")
        session.screen = type("Monitor", (), {"width": 64, "height": 48, "refresh_hz": 60})()
        session.fb = (64, 48)
        session.ext = True
        first = await session._encoder()
        assert first.chroma == "420" and session.chroma_told is None  # not asked: nothing said
        session._ext_message(b'{"t":"chroma","mode":"444"}')
        assert session.rerate and session.chroma_reopen
        session._apply_rate()
        assert session.encoder is None and session.full
        second = await session._encoder()
        assert second.chroma == "444"
        await asyncio.sleep(0.05)
        assert b'"t":"chroma","mode":"444"' in session.writer.data
        session.encoding.shutdown(wait=True)

    asyncio.run(scenario())
    assert made[0].closed


# --------------------------------------------------------------------------- the JPEG path's dirty hint

def test_the_jpeg_compare_follows_the_captures_dirty_rectangle():
    from PIL import Image
    before = Image.new("RGB", (100, 80), (10, 10, 10))
    after = before.copy()
    after.putpixel((30, 40), (200, 0, 0))
    after.putpixel((90, 5), (0, 200, 0))
    assert vnc._changed_box(after, before) == (30, 5, 91, 41)
    assert vnc._changed_box(after, before, ()) is None  # the backend says nothing changed: no compare
    assert vnc._changed_box(after, before, (20, 30, 50, 60)) == (30, 40, 31, 41)  # only that part
    assert vnc._changed_box(after, before, (95, 70, 120, 90)) is None


# --------------------------------------------------------------------------- the console's WebSocket

def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_the_console_websocket_negotiates_no_permessage_deflate():
    """The desktop socket carries H.264 / JPEG: deflate would only cost CPU and delay (cli.server_config)."""
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from websockets.sync.client import connect

    from agent_nexus import cli

    async def echo(websocket):
        await websocket.accept()
        await websocket.send_bytes(await websocket.receive_bytes())
        await websocket.close()

    app = Starlette(routes=[WebSocketRoute("/ws", echo)])
    port = _free_port()
    config = cli.server_config(app, "127.0.0.1", port)
    assert config.ws_per_message_deflate is False
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.02)
        assert server.started
        # the client offers permessage-deflate (websockets does by default, as browsers do)
        with connect(f"ws://127.0.0.1:{port}/ws") as client:
            assert "permessage-deflate" in client.request.headers.get("Sec-WebSocket-Extensions", "")
            assert client.response.headers.get("Sec-WebSocket-Extensions") is None
            client.send(b"\x00" * 1000)
            assert client.recv() == b"\x00" * 1000
    finally:
        server.should_exit = True
        thread.join(5)


def test_fast_cuts_are_logged_once_per_reason_and_counted(clocked, caplog):
    """A smeared picture must be explainable from the host's log: the first cut of each reason says what the
    viewer reported, the later ones are counted for the session's end line."""
    session, clock, advance = clocked
    session.target = 20_000_000
    session.encoder = Encoder(20_000_000)
    advance(vnc.CONTROL_PERIOD)
    caplog.set_level("INFO", logger=vnc.log.name)
    for _ in range(2):
        for _ in range(vnc.BEHIND_REPORTS):
            session.feedback.update({"rx": 1_000_000, "q": 0, "rq": 4, "dec": 4, "fps": 60}, now=clock[0])
            advance(0.02)
        session.feedback.update({"rx": 1_000_000, "q": 0, "rq": 0, "fps": 60}, now=clock[0])  # caught up: re-armed
        advance(vnc.FAST_LOWER_GAP)
    assert session.fast_cuts == {"viewer": 2}
    lines = [r.getMessage() for r in caplog.records if "bit rate cut (viewer)" in r.getMessage()]
    assert len(lines) == 1 and "rq 4" in lines[0]
