"""Opt-in desktop upstream bridge timings; no payload, identities, or absolute clock."""
from collections import deque
from time import perf_counter_ns

class BridgeTiming:
    def __init__(self, clock=perf_counter_ns, limit=256, wire_enabled=False):
        self.clock = clock
        self.wire_enabled = wire_enabled
        self.zero = clock()
        self.rows = deque(maxlen=limit)
        self.slow_other = deque(maxlen=64)
        self.count = self.pointer_count = 0
        self.overflow = self.slow_overflow = 0

    def now(self):
        return self.clock() - self.zero

    def begin(self, ready, data):
        self.count += 1
        row = {"ordinal": self.count, "await_receive": ready, "receive": self.now()}
        # Only a complete normal stock-pointer-sized WS message is a candidate.
        # No payload is retained; framing/count ambiguity is handled by QA join.
        if len(data) == 6 and data[0] == 5 and not data[1] & 128:
            self.pointer_count += 1
            row["pointer_candidate"] = self.pointer_count
            if self.wire_enabled:
                row["wire_mapping"] = "ambiguous"
        return row

    def mark(self, row, phase):
        row[phase] = self.now()

    def snapshot(self, row, prefix, stream, writer):
        if stream is not None:
            # No session id or peer identity.
            row[prefix+"_state"] = stream.state
            row[prefix+"_unacked"] = max(0, stream.tx-stream.peer_acked)
            row[prefix+"_swaps"] = stream.swaps
            writer = stream._writer
        # SecureWriter wraps an asyncio StreamWriter. Buffer is local asyncio
        # transport buffering, not remote delivery or native connector queues.
        try:
            raw = getattr(writer, "_writer", writer)
            buf = raw.transport.get_write_buffer_size()
            if isinstance(buf, int) and 0 <= buf:
                row[prefix+"_buffer"] = buf
        except (AttributeError, OSError, RuntimeError):
            pass

    def wire_begin(self, row, stream):
        """Capture only immediately appended direct encrypted DATA; no bytes retained."""
        if not self.wire_enabled or "pointer_candidate" not in row:
            return None
        raw = stream._writer if stream is not None else None
        cursor = getattr(raw, "wire_cursor", None)
        if type(cursor) is not int:
            row["wire_mapping"] = "unavailable"
            return None
        # A frozen/deferred chunk may be replayed on a different native stream.
        if not row.get("unchanged") or stream.state != "attached":
            return None
        return raw, cursor, stream.tx, stream.swaps

    def wire_written(self, row, stream, before):
        if before is None:
            return
        raw, cursor, app, generation = before
        end = getattr(raw, "wire_cursor", None)
        # Normal complete 6-byte pointer -> one resume DATA frame (5-byte header)
        # -> one e2e record (4-byte length, 16-byte AEAD tag). No await occurs between
        # snapshots. Other cases are not an exact range, even if eventually replayed.
        if (stream._writer is raw and stream.state == "attached" and stream.swaps == generation
                and stream.tx == app + 6 and end == cursor + 31):
            port = getattr(raw, "wire_loopback_source_port", None)
            valid_port = type(port) is int and 1 <= port <= 65535
            row.update(wire_mapping="exact" if valid_port else "ambiguous",
                       wire_start=cursor, wire_end=end, wire_generation=generation,
                       app_start=app, app_end=app + 6)
            if valid_port:
                row["loopback_source_port"] = port

    def wire_confirm(self, row, stream, before):
        # Exact means appended on this writer, not delivered. If transport moved while
        # draining, the new path may have replayed this DATA; retain the observed range
        # but explicitly disallow a unique field join.
        if before is not None and row.get("wire_mapping") == "exact":
            raw, _, _, generation = before
            if stream._writer is not raw or stream.swaps != generation or stream.state != "attached":
                row["wire_mapping"] = "ambiguous"

    def accumulate(self, row, phase, begin):
        row[phase+"_ns"] = row.get(phase+"_ns", 0) + self.now() - begin
        row[phase+"_count"] = row.get(phase+"_count", 0) + 1

    def finish(self, row):
        if row.get("wire_mapping") == "exact" and "drain_end" not in row:
            row["wire_mapping"] = "ambiguous"
        self.mark(row, "finish")
        if "pointer_candidate" in row:
            if len(self.rows) == self.rows.maxlen:
                self.overflow += 1
            self.rows.append(row)
        elif row["finish"]-row["receive"] >= 50_000_000:
            if len(self.slow_other) == self.slow_other.maxlen:
                self.slow_overflow += 1
            self.slow_other.append(row)

    def summary(self):
        return {"version": 1, "unit": "ns", "rows": list(self.rows), "slow_other": list(self.slow_other),
                "count": self.count, "pointer_candidates": self.pointer_count,
                "overflow": self.overflow, "slow_overflow": self.slow_overflow}
