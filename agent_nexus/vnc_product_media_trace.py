"""Short, explicitly enabled, host-only timing for the inline H.264 writer."""

from time import perf_counter_ns

from .vnc_media_trace import MediaEvent, MediaTrace

NS = 1_000_000_000
LONG_NS = NS
# Include the upper edge of the legacy <1 s bucket only when motion is observed.
ACTIVE_NS = 950_000_000
NEAR_NS = NS // 4
CONTEXT_NS = 8 * NS
REPORT_GAP_NS = 4 * NS
JUMP_NS = 10 * 60 * NS
# Keep all exported numbers exactly representable even for JS log readers.
MAX_NUMBER = (1 << 53) - 1
MAX_ROWS = 64
ACTIVE_REPORTS = 6
STILL_REPORTS = 2
HANDOFF_NS = NS // 10
HANDOFF_REPORTS = 6
HANDOFF_REPORT_GAP_NS = NS
# These operations are preceding pace context, not part of the AU's handoff.
_RATE_PHASES = frozenset("""
    rate_idr_held rate_reopen_held rate_set_begin rate_set_end
    rate_explicit_begin rate_explicit_end rate_close_begin rate_close_end
    codec_open_queued codec_open_worker_begin codec_open_worker_end codec_open_resume
""".split())

_PHASES = frozenset("""
    flow_wait_begin flow_wait_end candidate_wait_begin candidate_wait_end candidate_age_ns
    candidate_limit_ns capture_selected capture_replaced_old candidate_no_picture
    capture_queued_fresh capture_no_picture screen_grab_begin screen_grab_end
    capture_worker_begin capture_worker_end capture_queued_ahead changed_observed still_observed
    lookahead_change_carried encode_queued encode_worker_begin encode_worker_end encode_resume
    pixel_prepare_begin pixel_prepare_end source_copy_begin source_copy_end reformat_begin reformat_end
    codec_api_begin codec_api_end codec_api_packets codec_retry_api_begin codec_retry_api_end
    codec_retry_api_packets packet_bytes_end cursor_wait_begin cursor_wait_end inline_au_assembly_begin
    message_assembly_begin message_body_ready writer_enter writer_return drain_return inline_sent
    encode_ready_callback cursor_future_done cursor_pack_begin cursor_pack_end
    clock_reset backend_boundary
""".split()) | _RATE_PHASES
# The harness uses the related slot on capture events for an input counter. The
# product diagnostic never retains that counter, or the RFB fence sequence.
_LOCAL_ONLY = frozenset(("capture_worker_begin", "capture_worker_end",
                         "writer_enter", "writer_return", "drain_return"))


class ProductMediaTrace(MediaTrace):
    """Per-session ring and bounded reports at *completed* inline writes.

    A returned AU is linked to its encode invocation, not claimed to depict the
    invocation's raw capture (a codec can retain pictures). Only observed dirty
    captures support 'pending-change'. A late first change after observed still
    captures is separate; absent evidence is 'unknown', never assumed static.
    """
    def __init__(self, *, clock=perf_counter_ns):
        super().__init__(limit=1024)
        self._clock = clock
        self._last_clock = self._zero = clock()
        self._last_send = None
        self._last_observed = None
        self._last_changed = False
        self._first_dirty = self._first_still = self._last_still = None
        self._last_report = None
        self._active_reports = self._still_reports = 0
        self._handoff_reports = 0
        self._last_handoff_report = None
        self._codec_edge = self._worker_edge = self._writer_edge = None
        self._completed = {state: [0, 0] for state in ("pending-change", "observed-still", "unknown")}

    @staticmethod
    def _classify(now, previous, dirty, first_still, last_still):
        if previous is None:
            return None, None
        pending = None if dirty is None else now - dirty
        if pending is not None and pending >= ACTIVE_NS:
            return "pending-change", pending
        if now - previous < LONG_NS:
            return None, pending
        if (first_still is not None and first_still - previous <= NEAR_NS
                and (now if dirty is None else dirty) - last_still <= NEAR_NS):
            return "observed-still", pending
        return "unknown", pending

    def _clear_interval(self):
        self._first_dirty = self._first_still = self._last_still = None

    def _boundary(self):
        self._codec_edge = self._worker_edge = self._writer_edge = None
        self._last_send = self._last_observed = None
        self._last_changed = False
        self._clear_interval()

    def _sample(self):
        # Called under the same lock by workers and the loop, so collection order
        # cannot turn thread scheduling into a false backwards clock.
        raw = self._clock()
        if (raw < self._last_clock or raw - self._last_clock > JUMP_NS
                or raw - self._zero > MAX_NUMBER):
            self._zero = raw
            self._events.clear()
            self._boundary()
            self._last_report = self._last_handoff_report = None
            self._events.append(MediaEvent("clock_reset", 0, 0, 0, 0))
        self._last_clock = raw
        return raw - self._zero

    def stamp(self, kind, job, related=0, value=0):
        if kind not in _PHASES:
            return
        with self._lock:
            ns = self._sample()
            if kind in _LOCAL_ONLY:
                related = 0
            self._events.append(MediaEvent(kind, ns, job, related, value))
            if kind in ("codec_api_end", "codec_retry_api_end"):
                self._codec_edge = job, ns
            elif kind == "encode_worker_end":
                self._worker_edge = job, ns
            elif kind == "writer_enter":
                self._writer_edge = job, ns

    def handoff_report(self, au, encode, pace):
        """One slow post-codec handoff, independent of frame gaps and drain."""
        with self._lock:
            writer = self._writer_edge
            if writer is None or writer[0] != au or self._handoff_reports >= HANDOFF_REPORTS:
                return None
            worker, codec = self._worker_edge, self._codec_edge
            if worker is None or worker[0] != encode:
                return None
            has_codec = codec is not None and codec[0] == encode
            start = codec[1] if has_codec else worker[1]
            at = writer[1]
            if at - start < HANDOFF_NS or (self._last_handoff_report is not None
                                           and at - self._last_handoff_report < HANDOFF_REPORT_GAP_NS):
                return None
            rows = tuple(e for e in self._events if e.ns <= at and e.job in (encode, au))
            if not any(e.kind == "inline_au_assembly_begin" and e.job == au and e.related == encode for e in rows):
                return None   # an unrelated or expired link cannot assert complete attribution
            events = {(e.job, e.kind): e for e in rows}

            def delta(begin, end, first=encode, last=encode):
                a, b = events.get((first, begin)), events.get((last, end))
                return b.ns - a.ns if a is not None and b is not None and b.ns >= a.ns else None

            self._last_handoff_report = at
            self._handoff_reports += 1
            return {"v": 1, "au": au, "encode": encode, "pace": pace, "handoff_ns": at - start,
                    "anchor": "codec_api_end" if has_codec else "encode_worker_end",
                    "phase_ns": {
                        "codec_tail": worker[1] - start,
                        "worker_to_loop_callback": delta("encode_worker_end", "encode_ready_callback"),
                        "loop_callback_to_resume": delta("encode_ready_callback", "encode_resume"),
                        "worker_to_resume": delta("encode_worker_end", "encode_resume"),
                        "cursor_future": delta("cursor_wait_begin", "cursor_future_done"),
                        "cursor_pack": delta("cursor_pack_begin", "cursor_pack_end"),
                        "cursor_total": delta("cursor_wait_begin", "cursor_wait_end"),
                        "cursor_to_assembly": delta("cursor_wait_end", "inline_au_assembly_begin", last=au),
                        "rects": delta("inline_au_assembly_begin", "message_assembly_begin", au, au),
                        "body": delta("message_assembly_begin", "message_body_ready", au, au),
                        "body_to_writer": delta("message_body_ready", "writer_enter", au, au),
                    },
                    "rate_context": [e for e in self._events if e.job == pace and e.kind in _RATE_PHASES
                                     and e.ns <= start][-20:]}

    def observe_capture(self, capture, changed):
        with self._lock:
            ns = self._sample()
            self._last_observed = capture, bool(changed)
            self._events.append(MediaEvent("changed_observed" if changed else "still_observed",
                                           ns, capture, 0, 0))
            if self._last_send is None:
                return
            if changed:
                if self._first_dirty is None:
                    self._first_dirty = ns
            elif self._first_dirty is None:
                if self._first_still is None:
                    self._first_still = ns
                self._last_still = ns

    def leave_inline(self):
        """Do not span distinct backends or presentation paths with one interval."""
        with self._lock:
            if self._last_send is not None:
                ns = self._sample()
                self._events.append(MediaEvent("backend_boundary", ns, 0, 0, 0))
            self._boundary()

    def inline_sent(self, au, encode, capture, pace, ahead, changed):
        with self._lock:
            now = self._sample()
            previous, moving = self._last_send, self._last_changed
            dirty, first_still, last_still = self._first_dirty, self._first_still, self._last_still
            self._last_send, self._last_changed = now, bool(changed)
            self._clear_interval()
            self._events.append(MediaEvent("inline_sent", now, au, encode, int(bool(changed))))
            if ahead and self._last_observed == (ahead, True):
                # The worker completed the *next* picture before this write
                # drained. Its observed change is pending from this boundary.
                self._first_dirty = now
                self._events.append(MediaEvent("lookahead_change_carried", now, ahead, au, 1))
            state, pending = self._classify(now, previous, dirty, first_still, last_still)
            if state is None:
                return None
            duration = (now - previous) // 1_000_000
            tally = self._completed[state]
            tally[0] += 1
            tally[1] = max(tally[1], duration)
            if self._last_report is not None and now - self._last_report < REPORT_GAP_NS:
                return None
            if state == "observed-still":
                if self._still_reports >= STILL_REPORTS:
                    return None
                self._still_reports += 1
            else:
                if self._active_reports >= ACTIVE_REPORTS:
                    return None
                self._active_reports += 1
            self._last_report = now
            # Prioritise this AU and its local capture/encode/pace IDs; retain
            # recent context too (e.g. a different stale capture linked to pace).
            ids = {x for x in (au, encode, capture, pace) if x}
            rows = tuple(e for e in self._events if e.ns >= max(0, now - CONTEXT_NS))
            linked = [e for e in rows if e.job in ids or e.related in ids][-40:]
            kept = set(linked).union(rows[-(MAX_ROWS - len(linked)):])
            kept = list(dict.fromkeys(e for e in rows if e in kept))[-MAX_ROWS:]
            # Rows are pooled from a bounded trace and carry only local numbers,
            # or whitelisted constant names (never paths, tokens or input).
            return {"v": 1, "state": state, "gap_ms": duration,
                    "pending_ms": None if pending is None else pending // 1_000_000,
                    "prior_frame_changed": moving, "au": au, "encode": encode,
                    "capture": capture, "pace": pace, "events": kept}

    def frame_wire_receipt(self, au, encode, capture, pace, changed):
        """One AU, capture/encode *invocation* association, no picture identity claim."""
        wanted = {
            (capture, "screen_grab_begin"), (capture, "screen_grab_end"), (capture, "capture_selected"),
            (encode, "encode_queued"), (encode, "encode_worker_begin"), (encode, "encode_worker_end"),
            (encode, "codec_api_begin"), (encode, "codec_api_end"), (encode, "encode_resume"),
            (au, "message_assembly_begin"), (au, "message_body_ready"), (au, "writer_enter"),
            (au, "writer_return"), (au, "drain_return"), (pace, "flow_wait_begin"), (pace, "flow_wait_end")
        }
        with self._lock:
            row={"au":au,"encode":encode,"capture":capture,"pace":pace,
                 "changed":bool(changed),"clock_zero_ns":self._zero}
            for event in reversed(self._events):
                key=event.job,event.kind
                if key in wanted:
                    row[event.kind]=event.ns
                    wanted.remove(key)
                    if not wanted:break
            return row

    def summary(self):
        """Read-only; a live ending interval is a lower bound, never a completed frame gap."""
        with self._lock:
            raw = self._clock()
            now = raw - self._zero
            still_valid = self._last_clock <= raw <= self._last_clock + JUMP_NS and now <= MAX_NUMBER
            unrecovered = None
            if still_valid:
                state, pending = self._classify(now, self._last_send, self._first_dirty,
                                                self._first_still, self._last_still)
                if state is not None:
                    unrecovered = {"state": state, "gap_at_least_ms": (now - self._last_send) // 1_000_000,
                                   "pending_at_least_ms": None if pending is None else pending // 1_000_000}
            if unrecovered is None and not any(v[0] for v in self._completed.values()):
                return None
            return {"v": 1, "completed": {state: {"count": tally[0], "longest_ms": tally[1]}
                                         for state, tally in self._completed.items()},
                    "unrecovered": unrecovered}
