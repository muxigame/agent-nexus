"""Opt-in 1080p60 RFB loopback: python -m pytest -q -s tests/desktop_loopback.py

No user desktop, GPU, input injection, relay or peer is involved. The normal Session handles
RFB, capture pacing, input queuing, fences and encoding. The viewer decodes in PyAV instead
of a browser. The printed latencies stop at decode, NOT at display. No machine-specific
speed thresholds in CI; check integrity, independent restarts and response to input.
"""
from __future__ import annotations

import asyncio
import json
import statistics
import struct
import time

import av
from PIL import Image, ImageDraw
from test_desktop_video import _session_pair

from agent_nexus import vnc


class _Pattern:
    width, height, refresh_hz = 1920, 1080, 60
    left = top = 0

    def __init__(self):
        self.n = 0
        self.on = False
        self.image = Image.new("RGBA", (self.width, self.height), "white")
        self.draw = ImageDraw.Draw(self.image)
        for y in range(96, 1050, 24):
            self.draw.text((20, y), "Remote desktop 1080p 0123456789 abcdef / ABCDEF; " * 7, fill="black")
        for x in range(256, 512, 2):
            self.draw.line((x, 0, x, 63), fill="black")

    def pointer(self, mask, x, y):
        self.on = bool(x % 2)

    def grab_raw(self):
        # All pixels are grayscale so RGBA and BGRA match.
        self.n += 1
        self.draw.rectangle((0, 0, 63, 63), fill="white" if self.on else "black")
        x = 640 + (self.n * 9) % 760
        self.draw.rectangle((620, 120, 1870, 890), fill="#151515")
        self.draw.rectangle((x, 230, x + 430, 690), fill="#bbbbbb")
        self.draw.text((x + 18, 244), f"Window {self.n}", fill="black")
        return self.image.tobytes(), (self.width, self.height), True

    def cursor(self, known=None):
        return None

    def close(self):
        pass


def _p95(values):
    return round(statistics.quantiles(values, n=100, method="inclusive")[94], 2)


async def _measure(reader, writer):
    decoder = None
    times, lags, contrasts, resets = [], [], [], []
    expected, sent = False, None
    while len(times) < 181:
        kind = (await reader.readexactly(1))[0]
        if kind == 248:
            _, length = struct.unpack(">xxxIB", await reader.readexactly(8))
            writer.write(struct.pack(">BxxxIB", 248, 0, length) + await reader.readexactly(length))
            continue
        assert kind == 0
        count = struct.unpack(">xH", await reader.readexactly(3))[0]
        for _ in range(count):
            _, _, width, height, enc = struct.unpack(">HHHHi", await reader.readexactly(12))
            assert (enc, width, height) == (vnc.H264, 1920, 1080)
            length, flags = struct.unpack(">II", await reader.readexactly(8))
            payload = await reader.readexactly(length)
            if flags & 1:
                resets.append(len(times))
                decoder = av.CodecContext.create("h264", "r")
                decoder.thread_count = 1
            assert decoder is not None
            frames = await asyncio.to_thread(decoder.decode, av.Packet(payload))
            assert len(frames) == 1 and not frames[0].is_corrupt
            frame = frames[0]
            assert (frame.width, frame.height) == (1920, 1080)
            now = time.perf_counter()
            times.append(now)
            plane = frame.planes[0]
            luma, i = memoryview(plane), 32 * plane.line_size
            contrasts.append((sum(luma[i + 257:i + 512:2]) - sum(luma[i + 256:i + 512:2])) / 128)
            if sent is not None and (luma[i + 32] > 128) == expected:
                lags.append(1000 * (now - sent))
                sent = None
            if len(times) % 8 == 3 and sent is None and len(times) < 175:
                expected = not expected
                sent = time.perf_counter()
                writer.write(struct.pack(">BBHH", 5, 0, 20 + int(expected), 40))
            if len(times) in (63, 124):
                writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, 1920, 1080))
    assert len(resets) >= 3 and len(lags) >= 2 and sent is None
    gaps = [1000 * (b - a) for a, b in zip(times, times[1:])]
    return {"frames": len(times), "fps": round(len(gaps) / (times[-1] - times[0]), 2),
            "gap_p95_ms": _p95(gaps), "max_gap_ms": round(max(gaps), 2), "over_50_ms": sum(g > 50 for g in gaps),
            "input_samples": len(lags), "input_median_ms": round(statistics.median(lags), 2),
            "input_p95_ms": _p95(lags), "stripe_luma_contrast": round(statistics.mean(contrasts), 2),
            "decoder_restarts": resets}


def test_synthetic_loopback(monkeypatch):
    monkeypatch.setenv("ANX_DESKTOP_ENCODER", "libx264")
    monkeypatch.setattr(vnc, "open_screen", lambda *a, **kw: _Pattern())
    monkeypatch.setattr(vnc, "make_input", lambda screen: screen)

    async def run():
        holder = {}
        encodings = [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.QUALITY_BASE + 8, vnc.ANX_VIDEO,
                     vnc.ANX_FPS_BASE - 60, vnc.FENCE]
        server, reader, writer = await _session_pair(vnc, encodings, holder=holder)
        try:
            result = await asyncio.wait_for(_measure(reader, writer), 30)
            result["codec"] = holder["session"].encoder.name
            print(json.dumps(result))
        finally:
            writer.close()
            server.close()
            await writer.wait_closed()
            holder["session"].writer.close()
            await server.wait_closed()

    asyncio.run(run())
