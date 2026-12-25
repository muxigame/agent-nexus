"""Bounded anonymous received-byte correlation for desktop diagnostics only."""
from collections import deque
from ipaddress import ip_address

def loopback_source_port(writer):
    try:
        peer = writer.get_extra_info("peername")
        if ip_address(peer[0]).is_loopback and isinstance(peer[1], int) and 0 < peer[1] <= 65535:
            return peer[1]
    except (AttributeError, IndexError, TypeError, ValueError):
        pass
    return None

class WireRanges:
    def __init__(self):
        self.rows = deque(maxlen=4096)
        self.fed = 0

    def append(self, n, wire_start, wire_end, raw_ns, auth_ns, generation=0, exact=True, port=None, accepted_ns=None):
        start = self.fed
        self.fed += n
        self.rows.append((start, self.fed, wire_start, wire_end, raw_ns, auth_ns, generation, exact, port, accepted_ns))

    def cover(self, start, end, limit=32):
        """Bounded app-span coverage; wire spans may have ACK gaps or partial boundaries."""
        if start < 0 or end <= start:
            return None
        rows=[]
        for r in reversed(self.rows):
            if r[1] <= start:
                break
            if r[0] < end:
                if len(rows) >= limit:
                    return None
                rows.append(r)
        rows.reverse()
        if not rows or rows[0][0] > start or rows[-1][1] < end:
            return None
        if any(a[1] != b[0] for a,b in zip(rows,rows[1:])):
            return None
        return rows

    def find(self, start, end):
        rows = []
        for r in reversed(self.rows):
            if r[1] <= start:
                break
            if r[0] < end:
                rows.append(r)
        rows.reverse()
        if not rows or rows[0][0] > start or rows[-1][1] < end:
            return None
        if any(a[1] != b[0] or a[6] != b[6] or a[8] != b[8] or a[3] != b[2] for a,b in zip(rows, rows[1:])):
            return None
        if any(r[2] is None or r[3] is None for r in rows):
            return None
        exact = rows[0][0] == start and rows[-1][1] == end and all(r[7] for r in rows)
        return (rows[0][2], rows[-1][3], rows[-1][4], rows[-1][5], rows[0][6], exact, rows[0][8])

def consumed(reader):
    mapping = getattr(reader, "_wire_ranges", None)
    return mapping.fed - len(reader._buffer) if mapping is not None else None

def receipt(reader, length, zero):
    end = consumed(reader)
    result = reader._wire_ranges.find(end-length, end) if end is not None else None
    if result is None:
        return {"wire_mapping": "unavailable"}
    start,end,raw,auth,gen,exact,port = result
    return {"wire_start":start, "wire_end":end, "wire_generation":gen,
            "wire_mapping":"exact" if exact else "ambiguous", "loopback_source_port":port,
            "wire_raw_complete":raw-zero, "wire_auth_complete":auth-zero}
