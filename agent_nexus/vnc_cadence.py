"""Fixed-size numeric cadence observations; this module never owns a media action."""

from collections import deque

CADENCE_MESSAGE = "remote desktop cadence: %s"
DURATION_LIMIT_MS = 600_000
COUNT_LIMIT = 1_000_000
LONG_GAP = 1.0
STILL_EDGE = 0.25
CREDIT_REPORT = 0.10
FENCE_ROWS_CAP = 64

VIEWER_LIMITS = {"outGapMs": DURATION_LIMIT_MS, "residenceMs": DURATION_LIMIT_MS,
                 "decodeTimeouts": COUNT_LIMIT, "firstBlocked": COUNT_LIMIT, "keyRequests": COUNT_LIMIT}


def ms(seconds):
    return min(DURATION_LIMIT_MS, max(0, round(1000 * seconds)))


def valid_commit_report(v):
    return (type(v) is list and len(v) == 3 and all(type(x) is int for x in v[:2])
            and 0 <= v[0] < COUNT_LIMIT and 0 <= v[1] <= COUNT_LIMIT
            and type(v[2]) is list and len(v[2]) <= min(8, v[1]) and all(
                type(row) is list and len(row) == 3 and all(type(x) is int for x in row)
                and 1000 <= row[0] <= DURATION_LIMIT_MS and -1 <= row[1] <= DURATION_LIMIT_MS
                and row[2] in (0, 1, 2) for row in v[2]))


class SendCadence:
    """Classify silence only from an observed change or dense unchanged observations."""

    __slots__ = ("last", "dirty", "still_start", "still_last", "counts", "maxima", "boundaries",
                 "viewer", "viewer_at", "paint_window", "paint_count", "paint_rows")

    def __init__(self):
        self.last = self.dirty = self.still_start = self.still_last = None
        self.counts = [0, 0, 0]
        self.maxima = [0, 0, 0]
        self.boundaries = 0
        self.paint_window = None
        self.paint_count = 0
        self.paint_rows = deque(maxlen=8)
        self.viewer = self.viewer_at = None

    def boundary(self):
        self.boundaries = min(COUNT_LIMIT, self.boundaries + 1)
        self.paint_window = None
        self.paint_count = 0
        self.paint_rows.clear()
        self.last = self.dirty = self.still_start = self.still_last = None
        self.viewer = self.viewer_at = None

    def observed(self, changed, now):
        if self.last is None:
            return
        if changed:
            if self.dirty is None:
                self.dirty = now
        elif self.dirty is None:
            if self.still_last is None or now - self.still_last > STILL_EDGE:
                self.still_start = now
            self.still_last = now

    def _kind(self, now):
        if self.dirty is not None and now - self.dirty >= LONG_GAP:
            return 0
        if (self.still_start is not None and self.still_start - self.last <= STILL_EDGE
                and (now if self.dirty is None else self.dirty) - self.still_last <= STILL_EDGE):
            return 1
        return 2

    def sent(self, now):
        if self.last is not None and now - self.last >= LONG_GAP:
            kind = self._kind(now)
            self.counts[kind] = min(COUNT_LIMIT, 1 + self.counts[kind])
            self.maxima[kind] = max(self.maxima[kind], ms(now - self.last))
        self.last = now
        self.dirty = self.still_start = self.still_last = None

    def commit_report(self, value):
        if not valid_commit_report(value):
            return
        window, n, rows = value
        if window != self.paint_window:
            self.paint_window = window
            self.paint_count = 0
            self.paint_rows.clear()
        self.paint_count = min(COUNT_LIMIT, self.paint_count + n)
        self.paint_rows.extend(rows)

    def viewer_report(self, values, now):
        # Optional old-compatible data only, never affects quality/credit choices.
        if not isinstance(values, dict) or values.keys() != VIEWER_LIMITS.keys():
            return
        if any(type(v) is not int or not 0 <= v <= VIEWER_LIMITS[k] for k, v in values.items()):
            return
        if self.viewer is None:
            self.viewer = dict.fromkeys(VIEWER_LIMITS, 0)
        for key, value in values.items():
            if key.endswith("Ms"):
                self.viewer[key] = max(self.viewer[key], value)
            else:
                self.viewer[key] = min(COUNT_LIMIT, self.viewer[key] + value)
        self.viewer_at = now

    def report(self, now):
        names = ("observed_pending_change", "observed_still", "unknown")
        return {
            **({"viewer_canvas": [self.paint_window, self.paint_count, list(self.paint_rows)]} if self.paint_window is not None else {}),
            "send_gaps": {name: [self.counts[i], self.maxima[i]] for i, name in enumerate(names)},
            "open_send_gap": ({"state": names[self._kind(now)], "at_least_ms": ms(now - self.last)}
                              if self.last is not None and now - self.last >= LONG_GAP else None),
            "boundaries": self.boundaries,
            "viewer": ({**self.viewer, "age_ms": ms(now - self.viewer_at)} if self.viewer_at is not None else None),
        }


def _valid_fence_row(row):
    return (type(row) is list and len(row) == 5 and all(type(v) is int for v in row)
            and 0 <= row[0] <= 0xffffffff
            and all(0 <= row[i] <= DURATION_LIMIT_MS for i in (1, 2, 4))
            and row[3] in (0, 1, 2, 3) and row[4] <= row[1] and bool(row[3]) == bool(row[4]))


def _outer_pair_candidate(anchor, peak):
    """Filter incompatible ordered-stream stamps; an accepted delta is still uncalibrated."""
    t, ha, va, ea, aa = anchor
    s, h, v, e, a = peak
    if t == s or h > a or v > e or ha > aa or va > ea:
        return None
    ahead = h > ha or (h == ha and a >= aa)
    if (a < aa or v < va or e < ea) if ahead else (a > aa or v > va or e > ea):
        return None
    span = max(abs(h-ha), abs(v-va), abs(e-ea), abs(a-aa), e-v, ea-va)
    if span > 10000:
        return None
    eps = 2 + (span * 1002 + 999999) // 1000000
    base = (aa-ha) - (ea-va)
    outer = (a-h) - (e-v)
    if not 0 <= base <= 100 or outer < -eps:
        return None
    forward, backward = (v-va)-(h-ha), (a-aa)-(e-ea)
    for delta in (forward, backward):
        low = max(0, delta-eps)
        high = min(outer+eps, delta+base+2*eps)
        if high < low:
            return None
    return base, span, t, forward, backward


class FenceCadence:
    """Separate confirmation receipt, outstanding debt and local credit waiting."""

    __slots__ = ("last_ack", "ack_count", "max_rtt", "open_at", "long_wait", "wait_max", "byte_s", "frame_s",
                 "receipts", "viewer_seen", "viewer_missing", "viewer_best", "rtt_peak", "peak_pending", "host_edges", "peer_epoch", "paired", "outer_pair")

    def __init__(self):
        self.last_ack = self.open_at = None
        self.ack_count = self.max_rtt = self.long_wait = self.wait_max = 0
        self.byte_s = self.frame_s = 0.0
        self.receipts = deque(maxlen=256)
        self.host_edges = deque(maxlen=256)
        self.paired = deque(maxlen=256)
        self.peer_epoch = self.outer_pair = None
        self.viewer_seen = self.viewer_missing = 0
        self.viewer_best = self.rtt_peak = None
        self.peak_pending = False

    def boundary(self):
        self.last_ack = self.open_at = None
        self.receipts.clear()
        self.host_edges.clear()
        self.paired.clear()
        self.peer_epoch = self.outer_pair = None
        self.peak_pending = False
        self.viewer_seen = self.viewer_missing = 0
        self.viewer_best = None

    def confirmed(self, now, round_trip, seq=None):
        rtt = ms(round_trip)
        if seq is not None:
            self.receipts.append((seq, rtt))
            self.host_edges.append((seq, round((now - round_trip) * 1000), round(now * 1000)))
        if not self.ack_count or rtt > self.max_rtt:
            self.rtt_peak = [seq, rtt, None] if seq is not None else None
            self.peak_pending = self.rtt_peak is not None
            self.outer_pair = None
        self.last_ack = now
        self.ack_count = min(COUNT_LIMIT, self.ack_count + 1)
        self.max_rtt = max(self.max_rtt, rtt)

    def viewer_probe(self, sample):
        # Optional feedback from instrumented viewers only; never a flow-control input.
        if type(sample) is not list or len(sample) != 3:
            return
        n, missing, row = sample
        if type(n) is not int or type(missing) is not int or not 1 <= n <= COUNT_LIMIT or not 0 <= missing <= n:
            return
        if row is None:
            if n != missing:
                return
        elif missing == n or not _valid_fence_row(row):
            return
        self.viewer_seen = min(COUNT_LIMIT, self.viewer_seen + n)
        self.viewer_missing = min(COUNT_LIMIT, self.viewer_missing + missing)
        if row is not None and (self.viewer_best is None or sum(row[1:3]) > sum(self.viewer_best[1:3])):
            rtt = next((v for s, v in reversed(self.receipts) if s == row[0]), None)
            self.viewer_best = [*row, rtt]

    def viewer_rows(self, rows):
        """Attach browser timings only to the host's actual peak ACK in this route."""
        if not self.peak_pending or type(rows) is not list or not 1 <= len(rows) <= FENCE_ROWS_CAP:
            return
        seq, rtt, _ = self.rtt_peak
        if (seq, rtt) not in self.receipts:
            self.peak_pending = False
            return
        found = [row for row in rows if type(row) is list and row and
                 type(row[0]) is int and row[0] == seq]
        if len(found) == 1 and _valid_fence_row(found[0]):
            self.rtt_peak = [seq, rtt, found[0][1:]]
            self.peak_pending = False

    def clock_edges(self, message):
        # Keeps same-stream evidence only. Synchronised clocks and a stable physical
        # route are not claimed; log differences, not purported network one-way RTT.
        if type(message) is not list or len(message) != 2:
            return
        epoch, rows = message
        if type(epoch) is not int or not 0 <= epoch < COUNT_LIMIT or type(rows) is not list or not 1 <= len(rows) <= 64:
            return
        if not all(type(r) is list and len(r) == 3 and all(type(v) is int for v in r)
                   and 0 <= r[0] <= 0xffffffff and 0 <= r[1] <= r[2] <= 0x7fffffff for r in rows):
            return
        if len({r[0] for r in rows}) != len(rows):
            return
        if self.peer_epoch != epoch:
            self.paired.clear()
            self.outer_pair = None
            self.peer_epoch = epoch
        host = {s: (start, end) for s, start, end in self.host_edges}
        for s, v, e in rows:
            if s in host:
                h, a = host[s]
                self.paired.append((s, h, v, e, a))
        if self.outer_pair is not None or self.rtt_peak is None or self.max_rtt < 100:
            return
        peak = next((r for r in reversed(self.paired) if r[0] == self.rtt_peak[0]), None)
        if peak is None:
            return
        s = peak[0]
        picks = [p for anchor in self.paired if (p := _outer_pair_candidate(anchor, peak)) is not None]
        if picks:
            base, span, t, f, b = min(picks)
            # peak sequence, anchor sequence, anchor external ms, span ms,
            # forward and reverse excess (signed ms); no absolute clock values.
            self.outer_pair = [s, t, base, span, f, b]

    def pressure(self, by_bytes, duration):
        attr = "byte_s" if by_bytes else "frame_s"
        setattr(self, attr, min(DURATION_LIMIT_MS / 1000, getattr(self, attr) + max(0, duration)))

    def close_wait(self, duration):
        self.open_at = None
        self.wait_max = max(self.wait_max, ms(duration))
        if duration >= CREDIT_REPORT:
            self.long_wait = min(COUNT_LIMIT, self.long_wait + 1)

    def report(self, now, oldest_inflight=None):
        extra = ({"viewer_fence": {"seen": self.viewer_seen, "unknown_tail": self.viewer_missing,
                                   "max_local_example": self.viewer_best}} if self.viewer_seen else {})
        if self.outer_pair is not None:
            extra["viewer_outer_pair"] = self.outer_pair
        if self.rtt_peak is not None:
            extra["viewer_fence_peak"] = self.rtt_peak
        return {**extra, "acks": self.ack_count, "max_rtt_ms": self.max_rtt,
                "ack_age_ms": ms(now - self.last_ack) if self.last_ack is not None else None,
                "oldest_inflight_ms": ms(now - oldest_inflight) if oldest_inflight is not None else None,
                "wait_ge_100ms": self.long_wait, "wait_max_ms": self.wait_max,
                "wait_open_ms": ms(now - self.open_at) if self.open_at is not None else None,
                "byte_wait_ms": ms(self.byte_s), "frame_wait_ms": ms(self.frame_s)}
