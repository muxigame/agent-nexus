"""Opt-in timing at the manager's two desktop bridges, never frame contents."""
from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import time

log = logging.getLogger(__name__)


class BridgeMeter:
    POLL = 0.100
    SLOW = 0.250
    REPORT = 10.0

    @staticmethod
    def enabled():
        return os.environ.get("ANX_DESKTOP_BRIDGE_CADENCE") == "1"

    @classmethod
    def open(cls, role: int):
        if not cls.enabled():
            return None
        return cls(role)

    def __init__(self, role: int):
        self.loop = asyncio.get_running_loop()
        self.now = self.loop.time
        self.started = self.now()
        self.wall0 = round(time.time() * 1000)
        self.role = role   # 0 viewer browser bridge, 1 host login-helper bridge
        self.waits = deque(maxlen=8)
        self.loop_gaps = deque(maxlen=8)
        self.next_report = self.started + self.REPORT
        self.due = self.started + self.POLL
        self.timer = self.loop.call_at(self.due, self._tick)
        self.count = [0, 0]  # successful ingress deliveries, capped
        self.open_waits = [None, None]
        self.window_at = self.started
        self.last_ingress = [None, None]
        self.ingress_gap = deque(maxlen=8)
        self.egress_wait = deque(maxlen=8)

    def mark(self, direction: int, phase: int) -> float:
        start = self.now()
        self.open_waits[direction] = (phase, start)
        return start

    def observe(self, direction: int, phase: int, start: float, *, active=True):
        self.open_waits[direction] = None
        end = self.now()
        if active and phase == 0:
            self.count[direction] = min(1000000, self.count[direction] + 1)
            previous = self.last_ingress[direction]
            self.last_ingress[direction] = end
            if previous is not None and end - previous >= self.SLOW:
                self.ingress_gap.append([direction, self._at(previous), self._at(end), self._at(start)])
        if end - start >= self.SLOW:
            # Slow ingress is silence, not evidence of a queue: the peer can be idle.
            (self.egress_wait if phase == 1 else self.waits).append(
                [direction, phase, self._at(start), self._at(end)-self._at(start)])

    def _at(self, at: float):
        return round((at - self.started) * 1000)

    def _late(self, now: float):
        if now - self.due >= self.SLOW:
            self.loop_gaps.append([self._at(self.due), self._at(now)-self._at(self.due)])

    def _tick(self):
        now = self.now()
        self._late(now)
        self.due = now + self.POLL
        self.timer = self.loop.call_at(self.due, self._tick)
        if now >= self.next_report:
            self.next_report = now + self.REPORT
            self._report()

    def _report(self):
        now = self.now()
        pending = [[direction, phase, self._at(start), self._at(now)-self._at(start)]
                   for direction, entry in enumerate(self.open_waits) if entry is not None
                   for phase, start in [entry] if phase == 1 and now-start >= self.SLOW]
        # A clean, active window is evidence; silence alone must not masquerade as a healthy bridge.
        if not any(self.count) and not self.loop_gaps and not pending and not self.egress_wait and not self.ingress_gap:
            return
        body = {"role": self.role, "base_wall_ms": self.wall0,
                "base_mono_ms": round(self.started * 1000), "ingress_count": self.count,
                "window": [self._at(self.window_at), self._at(now)],
                "loop_gap": list(self.loop_gaps), "bridge_wait": list(self.egress_wait),
                "ingress_wait": list(self.waits), "ingress_gap": list(self.ingress_gap),
                "open_egress": pending}
        log.info("remote desktop manager bridge: %s", json.dumps(body, separators=(",", ":")))
        self.count = [0, 0]
        self.window_at = now
        self.waits.clear()
        self.ingress_gap.clear()
        self.egress_wait.clear()
        self.loop_gaps.clear()

    def close(self):
        self.timer.cancel()
        self._late(self.now())
        self._report()
