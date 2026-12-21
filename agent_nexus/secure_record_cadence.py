"""Opt-in, local byte-position ledger. No payload, ticket, wall time, or disk I/O."""
from collections import deque
from time import monotonic_ns

_PROCESS_START = monotonic_ns()


class SecureRecordCadence:
    def __init__(self, scope, prefix_bytes):
        self.scope = scope  # opaque, process-local connection-and-direction identity
        self.raw = prefix_bytes if type(prefix_bytes) is int and prefix_bytes >= 0 else None
        self.plain = 0
        self.deadline = None
        self.finish = None
        self.rows = deque(maxlen=128)
        self._start = monotonic_ns()

    def add(self, plain_n, raw_n):
        if self.raw is None or (self.deadline is not None and monotonic_ns() >= self.deadline):
            return
        try:
            self.rows.append((self.plain, self.plain + plain_n,
                              self.raw, self.raw + raw_n,
                              (monotonic_ns() - self._start) // 1_000_000))
            self.plain += plain_n
            self.raw += raw_n
        except Exception:
            self.raw = None
            self.rows.clear()

    def cover(self, scope, lo, hi):
        """Return the covering raw record spans, or None for unknown."""
        if self.raw is None or scope is not self.scope or type(lo) is not int or type(hi) is not int or not 0 <= lo < hi:
            return None
        hits = tuple(r for r in self.rows if lo < r[1] and r[0] < hi)
        if not hits or hits[0][0] > lo or hits[-1][1] < hi:
            return None
        if any(a[1] != b[0] or a[3] != b[2] for a, b in zip(hits, hits[1:])):
            return None
        return tuple((r[2], r[3], r[4]) for r in hits)


def bind_native(local_span, rows, *, role):
    """Same Windows host only. Require unique reversed loopback tuple + overlap.
    local_span is the Manager tuple and its local perf_counter millisecond lifetime.
    Discard rows from any other host before calling; ambiguity means unknown.
    """
    if (len(local_span) != 4 or any(type(x) is not int for x in local_span)
            or local_span[2] >= local_span[3]):
        return None
    p, q, start, end = local_span
    matches = []
    for row in rows:
        v = row.get('local_span')
        if row.get('role') != role or not isinstance(v, list) or len(v) != 4:
            continue
        if any(type(x) is not int for x in v) or v[:2] != [q, p] or v[2] >= v[3]:
            continue
        if min(end, v[3]) - max(start, v[2]) >= 2:
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def runtime_factory(role):
    """Explicit startup opt-in, diagnostic lifetime capped at five minutes."""
    import ipaddress
    import json
    import logging
    import os
    import sys
    from time import perf_counter_ns
    if sys.platform != "win32" or os.environ.get("ANX_SECURE_TCP_CADENCE") != "1":
        return None
    end = _PROCESS_START + 300_000_000_000

    def create(writer, rx_prefix, tx_prefix):
        if monotonic_ns() >= end:
            return None, None
        try:
            a, b = writer.get_extra_info("sockname"), writer.get_extra_info("peername")
            if not all(ipaddress.ip_address(x[0]).is_loopback for x in (a,b)):
                return None, None
            start = perf_counter_ns() // 1_000_000
            scope = object()
            r, w = SecureRecordCadence(scope, rx_prefix), SecureRecordCadence(scope, tx_prefix)
            r.deadline = w.deadline = end
            def emit():
                log = logging.getLogger(__name__)
                log.info("desktop secure tcp cadence: %s", json.dumps({
                    "role": role, "local_span": [a[1], b[1], start, perf_counter_ns() // 1_000_000],
                    "rx": list(r.rows), "tx": list(w.rows)}, separators=(",", ":")))
            w.finish = emit
            return r, w
        except (AttributeError, IndexError, OSError, TypeError, ValueError):
            return None, None
    return create
