"""What the viewer core measures about its remote desktop sessions, for ``links_report`` (``lane-metrics/1``).

The UDP media lane (lane.py) is rolled out in steps (docs/relay-mesh.md "上线步骤"): ``lan`` on the owner's
devices, then ``on``, then on by default -- each step only once the lane does not freeze or fall back more
than the inline video (the H.264 in the RFB stream) did. These are the numbers that decide it. The viewer
core is the one place that sees both: the lane's frames and the host's RFB stream to the browser
(rfb_splice.py), so each desktop session gets a :class:`SessionTelemetry` there.

Per session (``lanes`` in ``links_report``, one entry per host, kept RECENT_S after the session ends):

* ``state`` / ``candidate`` / ``rtt_ms`` / ``loss`` -- the lane now (lane.LaneLink.summary), or ``off`` /
  ``inline`` / ``fallback``;
* ``freezes`` / ``frozen_ms`` -- lane freezes: a frame given up while frames were flowing (every later delta
  is dropped until a key frame), plus a lane that fell silent while it carried the video;
* ``stalls`` -- per source (``lane`` / ``inline``), pictures that stopped for STALL_GAP..STALL_MAX after a
  busy second (BUSY_FPS): the same rule for both, so the two compare;
* ``age_p95_ms`` -- the 95th percentile of the frame age, capture to picture on the screen: the core's part
  from the lane frame's ``cap_ts`` (the host's clock, aligned by the smallest delay seen in AGE_WINDOW plus
  half the round trip), plus the browser's own part (receive to draw) when its video socket reports it
  (desktop_video.py ``{"t":"drawn"}``); ``age_src`` says which (``core`` / ``browser``);
* ``fallbacks`` -- why the lane went away or never came, counted (no-pair, silent, no-offer, host:off, ...).

Totals (``lane_totals``): the same counters summed over every session since this process started, with a
random ``boot`` id -- the gateway adds up the differences (lane_rollout.py), so a lost report loses nothing
and a restart is no double count.

Breaker (hardening): a host whose lane failed in BREAKER_FAILS sessions in a row (it never carried the video,
or fell back silent) is asked for no lane for BREAKER_S -- its sessions stay inline instead of probing for
seconds each time and flapping. One session in which the lane carries the video resets it.
"""
from __future__ import annotations

import math
import secrets
import time
from collections import Counter, OrderedDict, deque

#: a picture that comes STALL_GAP..STALL_MAX after the previous one, when the second before that had at least
#: BUSY_FPS pictures, is a stall (longer: the screen went still, and that is no stall)
STALL_GAP = 0.3
STALL_MAX = 3.0
BUSY_FPS = 10
#: video time: gaps up to this long count as time the video was running (the denominator of the rates)
VIDEO_GAP = 1.0
#: the frame-age window: the clock offset is the smallest capture-to-arrival delay seen in it
AGE_WINDOW = 10.0
AGE_SAMPLES = 2048
#: a frame number waits this long for the browser's report of when it was drawn
DRAWN_KEEP = 512
#: ended sessions stay in the report this long
RECENT_S = 600.0
MAX_TARGETS = 64
#: lane reasons that are not a fallback (the session or the negotiation ended on purpose)
#: ("bye": the host ended it, e.g. with its session; a host that gives up says why in lane-close: "host:...")
NOT_FALLBACK = frozenset({"closed", "replaced", "host", "viewer", "bye"})
#: lane reasons that mean video was lost while the lane carried it
SILENT = frozenset({"silent", "error", "host:silent", "host:error"})
BREAKER_FAILS = 3
BREAKER_S = 3600.0
_U32 = 0xFFFFFFFF


def p95(values) -> float | None:
    data = sorted(values)
    if not data:
        return None
    return data[min(len(data) - 1, max(0, math.ceil(0.95 * len(data)) - 1))]


class StallMeter:
    """Pictures of one source in, stalls and video time out (see the module's ``stalls``)."""

    def __init__(self):
        self.times: deque = deque()
        self.last: float | None = None
        self.stalls = 0
        self.stalled_s = 0.0
        self.video_s = 0.0
        self.pictures = 0

    def picture(self, now: float, count: int = 1) -> None:
        if count <= 0:
            return
        last = self.last
        if last is not None:
            gap = now - last
            if gap <= VIDEO_GAP:
                self.video_s += max(0.0, gap)
            busy = sum(1 for t in self.times if last - 1.0 <= t <= last)
            if STALL_GAP <= gap <= STALL_MAX and busy >= BUSY_FPS:
                self.stalls += 1
                self.stalled_s += gap
        self.pictures += count
        self.last = now
        for _ in range(min(count, 240)):
            self.times.append(now)
        while self.times and self.times[0] < now - 1.0:
            self.times.popleft()
        while len(self.times) > 480:
            self.times.popleft()


class FrameAge:
    """Capture-to-screen ages of lane frames (ms): the core's part from ``cap_ts`` (another clock: aligned by
    the smallest delay in AGE_WINDOW, plus half the round trip), the browser's from its reports."""

    def __init__(self):
        self.window: deque = deque()  # (at, delay ms)
        self.pending: OrderedDict[int, float] = OrderedDict()  # frame -> the core's part (ms)
        self.ages: deque = deque(maxlen=AGE_SAMPLES)
        self.browser = 0

    def arrived(self, frame: int, cap_ts: int, now: float, rtt: float) -> float:
        """A lane frame reached the core at ``now`` (monotonic s); the core's part of its age (ms)."""
        delay = ((int(now * 1000) & _U32) - cap_ts) & _U32
        if delay >= 1 << 31:
            delay -= 1 << 32  # the host's clock ahead of ours: only differences count
        self.window.append((now, delay))
        while self.window and self.window[0][0] < now - AGE_WINDOW:
            self.window.popleft()
        base = min(d for _, d in self.window)
        age = max(0.0, delay - base) + max(0.0, rtt) * 500
        self.pending[frame & _U32] = age
        while len(self.pending) > DRAWN_KEEP:
            self.pending.popitem(last=False)
            self.ages.append(age)  # never drawn as far as we hear: the core's part alone
        return age

    def drawn(self, frame: int, delay_ms) -> bool:
        """The browser drew ``frame`` ``delay_ms`` after it got it (its video socket's report)."""
        if not isinstance(frame, int) or isinstance(frame, bool) or not isinstance(delay_ms, (int, float)) \
                or isinstance(delay_ms, bool) or not 0 <= delay_ms < 60000:
            return False
        core = self.pending.pop(frame & _U32, None)
        if core is None:
            return False
        self.ages.append(core + float(delay_ms))
        self.browser += 1
        return True

    def flush(self) -> None:
        """Frames the browser never reported (no video socket: spliced inline): their core part."""
        self.ages.extend(self.pending.values())
        self.pending.clear()

    def p95(self) -> float | None:
        values = list(self.ages) + list(self.pending.values())
        value = p95(values)
        return round(value, 1) if value is not None else None


class SessionTelemetry:
    """One desktop session in the viewer core (remote.DesktopSession): fed by the splice's pictures, the lane's
    frames and changes, and the browser's video socket."""

    def __init__(self, target: str, mode: str, clock=time.monotonic):
        self.target = target
        self.mode = mode
        self.clock = clock
        self.started = clock()
        self.ended: float | None = None
        self.meters = {"lane": StallMeter(), "inline": StallMeter()}
        self.age = FrameAge()
        self.lane_summary: dict | None = None
        self.lane_used = False
        self.freezes = 0
        self.frozen_ms = 0
        self.fallbacks: Counter = Counter()
        self.lane = None  # lane.ViewerLane, when the host offered one
        self.counted_history = 0
        self.receivers: dict[int, dict] = {}  # id(link) -> its freeze counters already added
        self.last_link = None

    # -- inputs
    def picture(self, source: str, count: int = 1) -> None:
        meter = self.meters.get(source)
        if meter is not None:
            meter.picture(self.clock(), count)

    def lane_frame(self, frame, rtt: float) -> None:
        self.age.arrived(frame.frame, frame.cap_ts, self.clock(), rtt)

    def drawn(self, items) -> int:
        """The browser's ``{"t":"drawn","f":[[frame, ms], ...]}``; how many matched."""
        if not isinstance(items, list):
            return 0
        matched = 0
        for item in items[:256]:
            if isinstance(item, list) and len(item) == 2 and self.age.drawn(item[0], item[1]):
                matched += 1
        return matched

    def attach_lane(self, lane) -> None:
        self.lane = lane

    def lane_changed(self) -> None:
        """The lane's state moved (ViewerLane.on_change): its counters into the session's."""
        lane = self.lane
        if lane is None:
            return
        history = list(getattr(lane, "history", []))
        for why in history[self.counted_history:]:
            reason = str(why)[:40]
            if reason not in NOT_FALLBACK:
                self.fallbacks[reason] += 1
            if reason in SILENT and self.lane_summary is not None and self.lane_summary.get("state") == "ready":
                self.freezes += 1  # the video stopped until it came back inline
        self.counted_history = len(history)
        link = getattr(lane, "link", None)
        if self.last_link is not None and self.last_link is not link:
            self._receiver(self.last_link)  # what it counted after the last look, before it closed
        self.last_link = link
        if link is not None:
            summary = link.summary()
            self.lane_summary = summary
            if summary.get("state") == "ready":
                self.lane_used = True
            self._receiver(link)
        elif self.lane_summary is not None and self.lane_summary.get("state") != "closed":
            self.lane_summary = {**self.lane_summary, "state": "closed"}

    def _receiver(self, link) -> None:
        receiver = getattr(link, "receiver", None)
        if receiver is None:
            return
        seen = self.receivers.setdefault(id(link), {"freezes": 0, "frozen_ms": 0})
        for key in ("freezes", "frozen_ms"):
            value = int(receiver.stats.get(key, 0))
            if value > seen[key]:
                if key == "freezes":
                    self.freezes += value - seen[key]
                else:
                    self.frozen_ms += value - seen[key]
                seen[key] = value

    def end(self) -> None:
        if self.ended is None:
            self.lane_changed()
            self.age.flush()
            self.ended = self.clock()

    # -- outputs
    def failed(self) -> bool | None:
        """For the breaker: True -- the lane was tried and never carried the video, or fell back silent;
        False -- it carried the video without that; None -- no lane was tried."""
        if self.lane is None and not self.fallbacks:
            return None
        silent = any(self.fallbacks.get(reason) for reason in SILENT)
        return silent or not self.lane_used

    def snapshot(self) -> dict:
        if self.lane is not None and self.ended is None:
            self.lane_changed()
        summary = self.lane_summary or {}
        lane_live = self.lane is not None and getattr(self.lane, "usable", False) and self.ended is None
        if self.mode == "off":
            state = "off"
        elif lane_live:
            state = "lane"
        elif self.fallbacks:
            state = "fallback"
        else:
            state = "inline"
        out: dict = {"state": state, "mode": self.mode, "ended": self.ended is not None,
                     "duration_s": round((self.ended or self.clock()) - self.started, 1),
                     "freezes": self.freezes, "frozen_ms": self.frozen_ms,
                     "stalls": {k: m.stalls for k, m in self.meters.items()},
                     "video_s": {k: round(m.video_s, 1) for k, m in self.meters.items()},
                     "fallbacks": dict(self.fallbacks.most_common(12))}
        for key in ("candidate", "rtt_ms", "loss"):
            if summary.get(key) is not None:
                out[key] = summary[key]
        if summary.get("on_relay"):
            out["relay"] = True
        age = self.age.p95()
        if age is not None:
            out["age_p95_ms"] = age
            out["age_src"] = "browser" if self.age.browser else "core"
        return out


class LaneTelemetry:
    """Every desktop session of this viewer core: per-host snapshots, the totals since start, the breaker."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.boot = secrets.token_hex(8)
        self.live: set[SessionTelemetry] = set()
        self.recent: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self.totals: dict = self._zero()
        self.fails: dict[str, int] = {}
        self.tripped: dict[str, float] = {}

    @staticmethod
    def _zero() -> dict:
        return {"sessions": 0, "lane_sessions": 0, "lane_used": 0, "freezes": 0, "frozen_ms": 0,
                "lane_s": 0.0, "inline_s": 0.0, "lane_stalls": 0, "inline_stalls": 0, "fallbacks": {}}

    def open(self, target: str, mode: str) -> SessionTelemetry:
        session = SessionTelemetry(target, mode, clock=self.clock)
        self.live.add(session)
        return session

    def close(self, session: SessionTelemetry) -> None:
        if session not in self.live:
            return
        self.live.discard(session)
        session.end()
        snap = session.snapshot()
        self.recent[session.target] = (self.clock(), snap)
        self.recent.move_to_end(session.target)
        while len(self.recent) > MAX_TARGETS:
            self.recent.popitem(last=False)
        t = self.totals
        t["sessions"] += 1
        if session.lane is not None or session.fallbacks:
            t["lane_sessions"] += 1
        if session.lane_used:
            t["lane_used"] += 1
        t["freezes"] += session.freezes
        t["frozen_ms"] += session.frozen_ms
        t["lane_s"] = round(t["lane_s"] + session.meters["lane"].video_s, 1)
        t["inline_s"] = round(t["inline_s"] + session.meters["inline"].video_s, 1)
        t["lane_stalls"] += session.meters["lane"].stalls
        t["inline_stalls"] += session.meters["inline"].stalls
        for reason, count in session.fallbacks.items():
            t["fallbacks"][reason] = t["fallbacks"].get(reason, 0) + count
        self._breaker(session)

    # -- the breaker
    def _breaker(self, session: SessionTelemetry) -> None:
        failed = session.failed()
        if failed is None:
            return
        if not failed:
            self.fails.pop(session.target, None)
            self.tripped.pop(session.target, None)
            return
        count = self.fails.get(session.target, 0) + 1
        self.fails[session.target] = count
        if count >= BREAKER_FAILS:
            self.tripped[session.target] = self.clock() + BREAKER_S
            self.fails[session.target] = 0

    def suppressed(self, target: str) -> bool:
        """No lane for ``target`` now (its lane failed BREAKER_FAILS sessions in a row, BREAKER_S ago at most)."""
        until = self.tripped.get(target)
        if until is None:
            return False
        if self.clock() >= until:
            self.tripped.pop(target, None)
            return False
        return True

    # -- the report
    def report(self) -> dict:
        """``{"lanes": [...], "lane_totals": {...}}`` for links_report: live sessions first (one per host)."""
        now = self.clock()
        for target in [t for t, (at, _) in self.recent.items() if now - at > RECENT_S]:
            self.recent.pop(target, None)
        by_target: dict[str, dict] = {target: snap for target, (_, snap) in self.recent.items()}
        for session in sorted(self.live, key=lambda s: s.started):
            by_target[session.target] = session.snapshot()
        lanes = [{"peer": target, **snap} for target, snap in list(by_target.items())[-MAX_TARGETS:]]
        for item in lanes:
            if self.suppressed(item["peer"]):
                item["breaker"] = True
        totals = {**self.totals, "fallbacks": dict(self.totals["fallbacks"]), "boot": self.boot}
        return {"lanes": lanes, "lane_totals": totals}


#: this process's sessions (the viewer core's web app)
TELEMETRY = LaneTelemetry()
