"""The remote desktop's H.264 encoder (agent_nexus/vnc_h264.py): input format, the probe's ``holds``,
the rate-control buffer, the macOS candidates and GPU-vendor ordering. The hardware encoders are faked
(a CodecContext stand-in); libx264 runs for real."""
from __future__ import annotations

import os
import sys
import types

import pytest

from agent_nexus.vnc_h264 import (
    gpu_vendors as real_gpu_vendors,  # before the fixture stands in for it
)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """No encoder remembered from another test, no real GPU lookup, no pinned encoder."""
    from agent_nexus import vnc_h264
    monkeypatch.setattr(vnc_h264.H264Encoder, "working", None)
    monkeypatch.setattr(vnc_h264.H264Encoder, "_working_variant", None)
    monkeypatch.setattr(vnc_h264.H264Encoder, "_failed_formats", set())
    monkeypatch.delenv("ANX_DESKTOP_VBV_FRAMES", raising=False)
    monkeypatch.setattr(vnc_h264, "gpu_vendors", lambda *a, **k: ())
    monkeypatch.delenv("ANX_DESKTOP_ENCODER", raising=False)
    monkeypatch.delenv("ANX_DESKTOP_RGB_INPUT", raising=False)


class FakeContext:
    """An FFmpeg encoder that 'opens' per the fake's rules and records what it was given."""

    opened: list = []
    refuse: set = set()  # (name, pix_fmt) pairs, or bare names, that fail to open
    holds: set = set()  # names that give nothing back for a frame
    fail: set = set()  # names whose encode() raises

    def __init__(self, name):
        self.name = name
        self.options = {}
        self.frames = []
        self.rc_buffer_size = None
        self.max_bit_rate = None

    @classmethod
    def create(cls, name, mode):
        assert mode == "w"
        return cls(name)

    def open(self):
        if self.name in self.refuse or (self.name, self.pix_fmt) in self.refuse:
            raise OSError("no device")
        if any((self.name, option) in self.refuse for option in self.options):
            raise OSError("bad option")
        type(self).opened.append((self.name, self.pix_fmt, dict(self.options)))

    def encode(self, frame):
        if self.name in self.fail:
            raise OSError("device lost")
        self.frames.append((frame, frame.format.name, getattr(frame, "pict_type", None)))
        return [] if self.name in self.holds else [b"\x00\x00\x00\x01\x65"]


@pytest.fixture
def fake_av(monkeypatch):
    import av
    FakeContext.opened, FakeContext.refuse, FakeContext.holds, FakeContext.fail = [], set(), set(), set()
    fake = types.SimpleNamespace(CodecContext=FakeContext, VideoFrame=av.VideoFrame, video=av.video)
    monkeypatch.setitem(sys.modules, "av", fake)
    return FakeContext


def _platform(monkeypatch, name):
    from agent_nexus import vnc_h264
    monkeypatch.setattr(vnc_h264.sys, "platform", name)


# --------------------------------------------------------------------------- NVENC and BGRA input

def test_nvenc_gets_nv12_by_default(monkeypatch, fake_av):
    """bgr0 input measured slower on a Windows test machine (13.7 ms vs 1.8 + 6.8 ms a 1440p frame): opt-in only."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.delenv("ANX_DESKTOP_RGB_INPUT", raising=False)
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_nvenc" and encoder.context.pix_fmt == "nv12"
    assert fake_av.opened[-1][2]["intra-refresh"] == "1"
    encoder.encode(bytes(64 * 48 * 4), (64, 48))
    assert encoder.context.frames[0][1] == "nv12"


def test_nvenc_is_fed_the_screen_bgra_without_conversion(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_RGB_INPUT", "1")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_nvenc" and encoder.context.pix_fmt == "bgr0"
    assert fake_av.opened[-1][2]["intra-refresh"] == "1" and fake_av.opened[-1][2]["forced-idr"] == "1"
    raw = bytes(range(256)) * (64 * 48 * 4 // 256)
    encoder.encode(raw, (64, 48))
    encoder.encode(raw, (64, 48))
    first, second = encoder.context.frames
    assert first[0] is second[0] is encoder._source, "the reused frame itself: no reformat pass"
    assert first[1] == "bgr0" and bytes(first[0].planes[0])[:8] == raw[:8]


def test_nvenc_scales_in_bgr0_when_the_picture_is_smaller(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_RGB_INPUT", "1")
    encoder = vnc_h264.H264Encoder(32, 24, 3_000_000)
    encoder.encode(bytes(64 * 48 * 4), (64, 48))
    frame, fmt, _ = encoder.context.frames[0]
    assert fmt == "bgr0" and (frame.width, frame.height) == (32, 24) and frame is not encoder._source


def test_other_encoders_still_get_nv12_or_yuv420p(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    fake_av.refuse = {"h264_nvenc", "h264_qsv", "h264_amf"}
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_mf" and encoder.context.pix_fmt == "nv12"
    encoder.encode(bytes(64 * 48 * 4), (64, 48))
    assert encoder.context.frames[0][1] == "nv12"


def test_nvenc_falls_back_to_nv12_without_intra_refresh(monkeypatch, fake_av):
    """An older driver/FFmpeg that refuses bgr0 (or intra-refresh) still gets NVENC, the plain way."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_RGB_INPUT", "1")
    fake_av.refuse = {("h264_nvenc", "bgr0")}
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_nvenc" and encoder.context.pix_fmt == "nv12"
    assert "intra-refresh" not in fake_av.opened[-1][2] and fake_av.opened[-1][2]["forced-idr"] == "1"
    # remembered: the next session opens that variant at once, no probe, no failed bgr0 try
    fake_av.opened.clear()
    again = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert again.context.pix_fmt == "nv12" and len(fake_av.opened) == 1


def test_a_key_frame_request_does_not_stick_to_the_reused_frame(monkeypatch, fake_av):
    import av

    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_RGB_INPUT", "1")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    encoder.encode(bytes(64 * 48 * 4), (64, 48), keyframe=True)
    assert encoder.context.frames[0][2] == av.video.frame.PictureType.I
    assert encoder._source.pict_type == av.video.frame.PictureType.NONE


def test_delayed_idr_is_the_reset_not_the_old_delta_returned_when_requested(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    raw, size = bytes(64 * 48 * 4), (64, 48)
    delta = b"\x00\x00\x01\x41D"
    idr = b"\x00\x00\x00\x01\x67S\x00\x00\x01\x68P\x00\x00\x01\x65I"
    # A driver can hold, then return a pre-request delta, then the actual IDR.
    results = iter([[idr], [delta], [], [idr], [delta]])
    encoder.context.encode = lambda frame: next(results)
    assert encoder.encode(raw, size, True) == idr
    assert encoder.encode(raw, size, True) == b""
    assert encoder.encode(raw, size) == b""
    assert encoder.encode(raw, size) == idr and encoder.reset
    assert encoder.encode(raw, size) == delta and not encoder.reset
    # A coalesced return can include the old delta, then the IDR headers in their own packet.
    encoder.context.encode = lambda frame: [delta, idr[:-5], idr[-5:]]
    assert encoder.encode(raw, size, True) == idr and encoder.reset


def test_an_encoder_ignoring_a_forced_idr_cannot_leave_the_session_waiting_forever(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    encoder.context.encode = lambda frame: [b"\x00\x00\x01\x41D"]
    with pytest.raises(RuntimeError, match="no IDR"):
        for n in range(5):
            assert not encoder.encode(bytes(64 * 48 * 4), (64, 48), n == 0)


# --------------------------------------------------------------------------- holds, from the probe

def test_the_probe_says_whether_an_encoder_holds_frames(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    assert vnc_h264.H264Encoder(64, 48, 3_000_000).holds is False  # NVENC: frame in, frame out
    vnc_h264.H264Encoder.working = vnc_h264.H264Encoder._working_variant = None
    _platform(monkeypatch, "linux")
    fake_av.refuse = {"h264_nvenc"}
    fake_av.holds = {"h264_vaapi"}
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_vaapi" and encoder.holds is True
    # the next session takes the remembered answer (no probe: a probe would cost the stream's IDR)
    fake_av.holds = set()
    assert vnc_h264.H264Encoder(64, 48, 3_000_000).holds is True


@pytest.mark.parametrize("name", ["h264_mf", "h264_qsv", "h264_amf"])
def test_asynchronous_hardware_encoders_always_count_as_holding(monkeypatch, fake_av, name):
    """Their output comes back on the same call or not depending on timing: a fast blank probe frame
    proves nothing about a 1440p frame under load, so the session always gets settle frames out of them."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    fake_av.refuse = {n for n in vnc_h264.H264Encoder.CANDIDATES["win32"] if n != name}
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == name and encoder.holds is True


def test_an_encoder_that_keeps_a_frame_later_counts_as_holding(monkeypatch, fake_av):
    """The probe said "frame in, frame out"; a real frame that stays in turns ``holds`` on (the session
    reads it each frame and sends settle frames), and the next encoder remembers it."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_nvenc" and encoder.holds is False
    assert encoder.encode(bytes(64 * 48 * 4), (64, 48))
    assert encoder.holds is False
    fake_av.holds = {"h264_nvenc"}
    assert encoder.encode(bytes(64 * 48 * 4), (64, 48)) == b""
    assert encoder.holds is True
    assert vnc_h264.H264Encoder._working_variant[2] is True
    fake_av.holds = set()
    assert vnc_h264.H264Encoder(64, 48, 3_000_000).holds is True


def test_a_failure_mid_stream_forgets_the_variant_and_its_rgb_input(monkeypatch, fake_av):
    """bgr0 opens and probes fine but fails mid-stream: the next encoder probes again and takes NV12
    (bgr0 would otherwise be the first variant every time, until the session gave up on H.264)."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_RGB_INPUT", "1")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.context.pix_fmt == "bgr0"
    fake_av.fail = {"h264_nvenc"}
    with pytest.raises(OSError):
        encoder.encode(bytes(64 * 48 * 4), (64, 48))
    assert vnc_h264.H264Encoder.working is None and vnc_h264.H264Encoder._working_variant is None
    fake_av.fail = set()
    again = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert again.name == "h264_nvenc" and again.context.pix_fmt == "nv12"
    assert "intra-refresh" in fake_av.opened[-1][2], "the plain format with every option first"


def test_real_x264_does_not_hold(monkeypatch):
    from agent_nexus import vnc_h264
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    encoder = vnc_h264.H264Encoder(64, 48, 1_000_000)
    assert encoder.name == "libx264" and encoder.holds is False
    encoder.close()


# --------------------------------------------------------------------------- the rate-control buffer

def test_the_vbv_buffer_is_half_a_second_whatever_the_frame_rate(monkeypatch):
    """0.5 s of the bit rate (a tighter one leaves text blurry at rest: measured); a new frame rate does
    not touch it (no reconfiguration), a new bit rate scales it."""
    from agent_nexus import vnc_h264
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    width, height = 64, 48
    slow = vnc_h264.H264Encoder(width, height, 3_000_000, fps=30)
    fast = vnc_h264.H264Encoder(width, height, 3_000_000, fps=60)
    assert slow.context.rc_buffer_size == fast.context.rc_buffer_size == 1_500_000
    assert slow.context.framerate == 30 and fast.context.framerate == 60
    for encoder in (slow, fast):
        encoder.encode(os.urandom(width * height * 4), (width, height))
    assert slow.context.rc_buffer_size == fast.context.rc_buffer_size == 1_500_000
    assert fast.set_fps(120) and fast.fps == 120 and fast.context.rc_buffer_size == 1_500_000
    assert fast.set_bitrate(6_000_000) and fast.context.rc_buffer_size == 3_000_000
    for encoder in (slow, fast):
        encoder.close()


def test_the_vbv_buffer_in_frames_when_asked_and_x264_starts_with_room(monkeypatch):
    from agent_nexus import vnc_h264
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    monkeypatch.setenv("ANX_DESKTOP_VBV_FRAMES", "1.5")
    width, height = 64, 48
    slow = vnc_h264.H264Encoder(width, height, 3_000_000, fps=30)
    fast = vnc_h264.H264Encoder(width, height, 3_000_000, fps=60)
    # the first frame (the picture a viewer starts from) has room; the frames' buffer after it
    assert slow.context.rc_buffer_size == fast.context.rc_buffer_size == 1_500_000
    for encoder in (slow, fast):
        encoder.encode(os.urandom(width * height * 4), (width, height))
    assert slow.context.rc_buffer_size == 150_000 and fast.context.rc_buffer_size == 75_000
    assert fast.set_fps(120) and fast.context.rc_buffer_size == 37_500
    assert fast.set_bitrate(6_000_000) and fast.context.rc_buffer_size == 75_000
    for encoder in (slow, fast):
        encoder.close()


def test_real_x264_keeps_to_the_tightened_buffer_after_the_first_frame(monkeypatch):
    """Not just the attribute: after the roomy first frame x264 really reconfigures. The second busy frame
    stays within the frames' buffer (1.5 frames at 2 Mbit/s, 30 fps: 12.5 KB); the same encoder left on
    the first frame's 0.5 s spends ~43 KB on it."""
    import random

    from agent_nexus import vnc_h264
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    monkeypatch.setenv("ANX_DESKTOP_VBV_FRAMES", "1.5")
    width, height, rate, fps = 320, 240, 2_000_000, 30
    clock = [100.0]
    monkeypatch.setattr(vnc_h264.time, "monotonic", lambda: clock[0])
    rng = random.Random(1)
    frames = [rng.randbytes(width * height * 4) for _ in range(3)]

    def sizes(tighten: bool) -> list[int]:
        encoder = vnc_h264.H264Encoder(width, height, rate, fps=fps)
        if not tighten:
            encoder._set_vbv = lambda bits: None
        out = []
        for raw in frames:
            out.append(len(encoder.encode(raw, (width, height))))
            clock[0] += 1 / fps
        encoder.close()
        return out
    budget = rate / fps * 1.5 / 8  # bytes
    tight, roomy = sizes(True), sizes(False)
    assert tight[0] > 3 * budget, tight  # the first frame had its room
    assert tight[1] < 1.2 * budget, tight
    assert roomy[1] > 2 * budget, roomy  # (what the test would see without the reconfiguration)


class _Watched(FakeContext):
    """Counts rate-control assignments after open(): each is an NVENC reconfiguration (a forced IDR)."""

    def __setattr__(self, key, value):
        if key == "rc_buffer_size" and getattr(self, "is_open", False):
            self.vbv_changes = getattr(self, "vbv_changes", 0) + 1
        super().__setattr__(key, value)

    def open(self):
        super().open()
        self.is_open = True


@pytest.mark.parametrize("frames", ["", "1.5"])
def test_nvenc_buffer_never_changes_by_itself(monkeypatch, fake_av, frames):
    """No roomy first frame for NVENC, and no rewrite of an unchanged buffer: any change is a
    reconfiguration, which FFmpeg does with a forced IDR (measured), so it would cost an extra key frame."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("ANX_DESKTOP_VBV_FRAMES", frames)
    fake_av.opened = []
    monkeypatch.setattr(sys.modules["av"], "CodecContext", _Watched)
    encoder = vnc_h264.H264Encoder(64, 48, 6_000_000, fps=60)
    vbv = 150_000 if frames else 3_000_000
    assert encoder.context.rc_buffer_size == vbv and encoder.context.max_bit_rate == 6_000_000
    for _ in range(3):
        encoder.encode(bytes(64 * 48 * 4), (64, 48))
    assert encoder.set_fps(60) and encoder.set_bitrate(6_000_000)
    assert encoder.context.rc_buffer_size == vbv and getattr(encoder.context, "vbv_changes", 0) == 0
    assert encoder.set_fps(30)
    assert encoder.context.rc_buffer_size == (300_000 if frames else vbv)


def test_a_forced_key_frame_is_still_an_idr_with_intra_refresh(monkeypatch):
    """x264 with intra-refresh keeps the stream's first IDR and gives one when the viewer asks (a reset)."""
    from agent_nexus import vnc_h264
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    width, height = 64, 48

    def nal_types(data):
        found, i = set(), 0
        while (i := data.find(b"\x00\x00\x01", i)) >= 0:
            found.add(data[i + 3] & 31)
            i += 3
        return found
    encoder = vnc_h264.H264Encoder(width, height, 1_000_000)
    assert 5 in nal_types(encoder.encode(os.urandom(width * height * 4), (width, height)))
    assert 5 not in nal_types(encoder.encode(os.urandom(width * height * 4), (width, height)))
    assert 5 in nal_types(encoder.encode(os.urandom(width * height * 4), (width, height), keyframe=True))
    assert 5 not in nal_types(encoder.encode(os.urandom(width * height * 4), (width, height)))
    encoder.close()


# --------------------------------------------------------------------------- macOS: VideoToolbox

def test_darwin_tries_videotoolbox_then_x264(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "darwin")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000, fps=60)
    assert encoder.name == "h264_videotoolbox" and encoder.context.pix_fmt == "nv12"
    options = fake_av.opened[-1][2]
    assert options == {"realtime": "1", "prio_speed": "1", "allow_sw": "0", "profile": "high", "flags": "+low_delay"}
    assert encoder.context.bit_rate == 3_000_000  # required for low-latency rate control
    assert encoder.context.max_b_frames == 0 and encoder.context.framerate == 60
    # Older FFmpeg may ignore the low_delay flag: retain the settle frames.
    assert encoder.holds is True
    assert encoder.set_bitrate(4_000_000) is False  # no run-time reconfiguration: reopened
    vnc_h264.H264Encoder.working = vnc_h264.H264Encoder._working_variant = None
    fake_av.refuse = {"h264_videotoolbox"}
    assert vnc_h264.H264Encoder(64, 48, 3_000_000).name == "libx264"


@pytest.mark.parametrize("unsupported", [("prio_speed",), ("flags",), ("flags", "prio_speed")])
def test_videotoolbox_retries_hardware_and_remembers_the_working_options(monkeypatch, fake_av, unsupported):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "darwin")
    name = "h264_videotoolbox"
    fake_av.refuse = {(name, option) for option in unsupported}
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == name
    options = encoder.context.options
    assert options["allow_sw"] == "0" and options["realtime"] == "1"
    assert ("flags" in options) == ("flags" not in unsupported)
    assert ("prio_speed" in options) == ("prio_speed" not in unsupported)
    fake_av.opened.clear()
    again = vnc_h264.H264Encoder(64, 48, 1_000_000)
    assert again.name == name and fake_av.opened == [(name, "nv12", options)]


def test_videotoolbox_can_reject_low_delay_on_the_first_encode(monkeypatch, fake_av):
    """Opening a hardware session alone is not a capability test."""
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "darwin")
    encode = fake_av.encode

    def reject(self, frame):
        if "flags" in self.options:
            raise OSError("unsupported low latency session")
        return encode(self, frame)

    monkeypatch.setattr(fake_av, "encode", reject)
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_videotoolbox"
    assert encoder.context.options == {"realtime": "1", "prio_speed": "1", "allow_sw": "0", "profile": "high"}
    assert encoder.encode(bytes(64 * 48 * 4), (64, 48), keyframe=True) and encoder.reset


def test_videotoolbox_low_rate_is_per_stream_and_follows_pixel_count(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "darwin")
    for width, height, rate, low_delay in [
        (1920, 1080, 6_000_000, True), (1920, 1080, 400_000, False),
        (1920, 1080, 1_000_000, False), (1920, 1080, 3_000_000, True),
        (2560, 1440, 3_000_000, False), (1280, 720, 3_000_000, True),
    ]:
        encoder = vnc_h264.H264Encoder(width, height, rate)
        assert encoder.name == "h264_videotoolbox" and encoder.context.bit_rate == rate
        assert encoder.context.options["allow_sw"] == "0"
        assert ("flags" in encoder.context.options) == low_delay
        encoder.close()


def test_videotoolbox_retries_a_starved_final_change_once_in_ordinary_mode(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "darwin")
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    raw, size = bytes(64 * 48 * 4), (64, 48)
    assert encoder.encode(raw, size, keyframe=True) and encoder.reset
    fast = encoder.context
    fast.encode = lambda frame: []
    assert not encoder.encode(raw, size)
    assert not encoder.encode(raw, size)
    assert encoder.encode(raw, size) and encoder.reset
    fallback = encoder.context
    assert fallback is not fast and fallback.name == fast.name
    assert "flags" not in fallback.options and fallback.options["allow_sw"] == "0"
    assert fallback.frames[0][2] == encoder.av.video.frame.PictureType.I
    fallback.encode = lambda frame: []
    for _ in range(4):
        assert not encoder.encode(raw, size)
    assert encoder.context is fallback  # no reopen loop


# --------------------------------------------------------------------------- GPU vendors

def test_candidates_follow_the_gpus_here():
    from agent_nexus import vnc_h264
    win = vnc_h264.H264Encoder.CANDIDATES["win32"]
    linux = vnc_h264.H264Encoder.CANDIDATES["linux"]
    nvidia, intel, amd = vnc_h264.NVIDIA, vnc_h264.INTEL, vnc_h264.AMD
    assert vnc_h264.order_candidates(win, (nvidia,)) == ["h264_nvenc", "h264_mf", "libx264"]
    assert vnc_h264.order_candidates(win, (amd,)) == ["h264_amf", "h264_mf", "libx264"]
    # an Optimus laptop (the Intel drives the display): NVENC stays first, as before
    assert vnc_h264.order_candidates(win, (intel, nvidia)) == ["h264_nvenc", "h264_qsv", "h264_mf", "libx264"]
    assert vnc_h264.order_candidates(win, ()) == list(win), "unknown GPUs: every candidate, as before"
    assert vnc_h264.order_candidates(linux, (nvidia,)) == ["h264_nvenc", "libx264"]
    assert vnc_h264.order_candidates(linux, (intel,)) == ["h264_vaapi", "h264_qsv", "libx264"]
    assert vnc_h264.order_candidates(linux, (0x1A03,)) == ["libx264"], "a GPU with no encoder of ours"
    assert vnc_h264.order_candidates(linux, (0x1A03, nvidia)) == ["h264_nvenc", "libx264"]


def test_an_nvidia_pc_does_not_probe_quick_sync_or_amf(monkeypatch, fake_av):
    from agent_nexus import vnc_h264
    _platform(monkeypatch, "win32")
    monkeypatch.setattr(vnc_h264, "gpu_vendors", lambda *a, **k: (vnc_h264.NVIDIA,))
    fake_av.refuse = {"h264_nvenc"}  # a broken driver: next is Media Foundation, not qsv/amf
    encoder = vnc_h264.H264Encoder(64, 48, 3_000_000)
    assert encoder.name == "h264_mf"
    assert {name for name, _, _ in fake_av.opened} == {"h264_mf"}


def test_windows_vendors_include_render_only_adapters():
    """DXGI lists every hardware adapter: an Intel-primary laptop's render-only NVIDIA dGPU is there (the
    display devices miss it); the Basic Render Driver (software flag) is not."""
    from agent_nexus import vnc_h264
    adapters = [(0x8086, 0), (0x10DE, 0), (0x8086, 0), (0x1414, 2)]
    assert vnc_h264._windows_vendors(adapters) == (vnc_h264.INTEL, vnc_h264.NVIDIA)
    assert vnc_h264.order_candidates(vnc_h264.H264Encoder.CANDIDATES["win32"], vnc_h264._windows_vendors(adapters)) \
        == ["h264_nvenc", "h264_qsv", "h264_mf", "libx264"]


def _pci(root, slot, cls, vendor):
    (root / slot).mkdir(parents=True)
    (root / slot / "class").write_text(cls + "\n")
    (root / slot / "vendor").write_text(vendor + "\n")


def test_linux_vendors_come_from_the_pci_display_controllers(tmp_path):
    """Every PCI display controller (class 0x03xxxx), with or without a DRM driver: a headless server
    whose only DRM card is the ASPEED BMC still finds its NVIDIA (no nvidia-drm loaded)."""
    from agent_nexus import vnc_h264
    _pci(tmp_path, "0000_00_02.0", "0x030000", "0x8086")
    _pci(tmp_path, "0000_00_1f.3", "0x040300", "0x8086")  # audio: not a GPU
    _pci(tmp_path, "0000_01_00.0", "0x030200", "0x10de")  # 3D controller (render-only)
    _pci(tmp_path, "0000_02_00.0", "0x030000", "0x1a03")
    (tmp_path / "0000_03_00.0").mkdir()  # no class file: skipped
    assert vnc_h264._linux_vendors(str(tmp_path)) == (vnc_h264.INTEL, vnc_h264.NVIDIA, 0x1A03)
    assert vnc_h264._linux_vendors(str(tmp_path / "missing")) == ()


def test_a_headless_server_with_a_bmc_keeps_nvenc(tmp_path):
    from agent_nexus import vnc_h264
    _pci(tmp_path, "0000_02_00.0", "0x030000", "0x1a03")
    _pci(tmp_path, "0000_41_00.0", "0x030200", "0x10de")
    vendors = vnc_h264._linux_vendors(str(tmp_path))
    assert vnc_h264.order_candidates(vnc_h264.H264Encoder.CANDIDATES["linux"], vendors) == ["h264_nvenc", "libx264"]


def test_gpu_vendors_never_raises_and_macos_is_unknown(monkeypatch):
    from agent_nexus import vnc_h264
    monkeypatch.setattr(vnc_h264, "_vendors_cache", None)  # put back afterwards
    assert real_gpu_vendors("darwin") == ()

    def boom(*_):
        raise OSError("no sysfs")
    monkeypatch.setattr(vnc_h264, "_linux_vendors", boom)
    assert real_gpu_vendors("linux", refresh=True) == ()
