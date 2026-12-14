"""A lane's sender and receiver over a simulated, seeded, impaired link in virtual time (for
test_lane.py and test_rate_controller.py): deterministic, and seconds of video in milliseconds."""
from __future__ import annotations

import struct

from net_impair import Impairment, SimNet

from agent_nexus import lane
from agent_nexus import lane_wire as lw


class Sim:
    def __init__(self, h2v: Impairment, v2h: Impairment | None = None, *, rate: float = 4_000_000,
                 fps: int | None = None, srtt: float = 0.04, rttvar: float = 0.002, key_bytes: int = 60_000,
                 fixed_size: int | None = None):
        keys = lw.keys(b"\x07" * 32, lw.ticket_digest("ticket"))
        self.hc = lw.LaneCipher(7, lw.HOST, *keys)
        self.vc = lw.LaneCipher(7, lw.VIEWER, *keys)
        self.net = SimNet()
        self.h2v, self.v2h = h2v, v2h or Impairment(99)
        self.want_key = True
        self.key_asks: list[float] = []
        self.sender = lane.LaneSender(self.hc, rate=rate, now=0.0, on_key=self._key)
        self.receiver = lane.LaneReceiver(self.vc, now=0.0)
        self.sender.set_rtt(srtt)
        self.receiver.set_rtt(srtt, rttvar)
        self.fps = fps
        self.key_bytes = key_bytes
        self.fixed_size = fixed_size
        self.submitted: dict[int, tuple[bytes, bool, float]] = {}
        self.delivered: list[tuple[int, bytes, bool, float]] = []
        self.plis: list[float] = []
        self.nack_packets = 0
        self.next_frame = 0.0
        self.rates: list[tuple[float, int, int]] = []
        self.skipped = 0

    def _key(self):
        self.want_key = True
        self.key_asks.append(self.net.now)

    def _au(self, frame: int, size: int) -> bytes:
        seed = (frame * 2654435761) & 0xFFFFFFFF
        body = (struct.pack(">I", seed) * (size // 4 + 1))[:max(0, size - 4)]
        return struct.pack(">I", frame) + body

    def encode(self, now: float) -> None:
        if self.sender.backlog(now) > 1 / (self.fps or self.sender.fps):
            self.skipped += 1  # the pre-encode skip (vnc.Session._pace)
            return
        key = self.want_key
        self.want_key = False
        fps = self.fps or self.sender.fps
        delta = self.fixed_size or int(self.sender.media_rate() / fps / 8)
        size = min(self.key_bytes, max(8000, 6 * delta)) if key else delta  # an IDR: some deltas' worth
        frame = self.sender.frame
        au = self._au(frame, max(64, size))
        self.submitted[frame] = (au, key, now)
        self.sender.submit(au, key, int(now * 1000), now=now)

    def _to_viewer(self, packet: bytes) -> None:
        opened = self.vc.open_msg(packet)
        if opened is not None:
            self.receiver.on_packet(opened[0], opened[1], len(packet), self.net.now)
            self._collect()

    def _to_host(self, packet: bytes) -> None:
        opened = self.hc.open_msg(packet)
        if opened is not None:
            if isinstance(opened[1], lw.Pli):
                self.plis.append(self.net.now)
            if isinstance(opened[1], lw.Nack):
                self.nack_packets += 1
            self.sender.on_message(opened[1], self.net.now)

    def _collect(self) -> None:
        for frame in self.receiver.pop_frames():
            self.delivered.append((frame.frame, frame.data, frame.key, self.net.now))

    def run(self, until: float, tick: float = 0.001, hook=None) -> None:
        t = self.net.now
        while t < until:
            t = round(t + tick, 6)
            self.net.run_until(t)
            if hook is not None:
                hook(self, t)
            if t >= self.next_frame:
                self.encode(t)
                self.next_frame = t + 1 / (self.fps or self.sender.fps)
            for packet in self.sender.poll(t):
                for when in self.h2v.schedule(len(packet), t):
                    self.net.at(when, self._to_viewer, packet)
            for packet in self.receiver.poll(t):
                for when in self.v2h.schedule(len(packet), t):
                    self.net.at(when, self._to_host, packet)
            self._collect()
            self.rates.append((t, self.sender.rate, self.sender.fps))

    # -- checks
    def check_integrity(self) -> None:
        """Every delivered frame is exactly what was submitted, the first is a key frame, and every delta
        follows the frame before it (nothing undecodable reaches the decoder)."""
        previous = None
        for frame, data, key, _ in self.delivered:
            assert data == self.submitted[frame][0], f"frame {frame} corrupted"
            assert key == self.submitted[frame][1]
            if previous is None:
                assert key, "the first frame passed on must be a key frame"
            else:
                assert key or frame == previous + 1, f"delta {frame} after {previous}: a corrupt delta passed on"
            previous = frame

    def on_time(self, start: float = 0.0, end: float | None = None) -> float:
        """The share of frames submitted in [start, end) that were delivered."""
        sent = [f for f, (_, _, at) in self.submitted.items() if at >= start and (end is None or at < end)]
        got = {f for f, *_ in self.delivered}
        return sum(1 for f in sent if f in got) / max(1, len(sent))
