"""Accept only the bounded numeric host diagnostic emitted by the bundled sidecar."""
import json
import os
import time

PREFIX = "tcp-data-cadence"
_LIMIT = 12_288
_WINDOW_END = time.monotonic() + 300
_ROW_LIMIT = 16
_ROW_KEYS = ("rx_tail", "tx_tail", "rx_slow", "tx_slow")
_KEYS = {"v", "role", "stream_serial", "age_ms", "local_span", "rx", "tx", "kernel_delta", *_ROW_KEYS}


def _num(n):
    return type(n) is int and 0 <= n <= 2**63-1


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate field")
        result[k] = v
    return result


def host_record(line):
    if (os.environ.get("MUXI_TCP_DATA_CADENCE") != "1"
            or os.environ.get("ANX_SECURE_TCP_CADENCE") != "1"
            or time.monotonic() >= _WINDOW_END
            or not line.startswith(PREFIX + " ") or len(line) > _LIMIT):
        return None
    try:
        v = json.loads(line[len(PREFIX)+1:], object_pairs_hook=_unique)
        if type(v) is not dict or set(v) != _KEYS:
            return None
        if not all(_num(v[k]) for k in ("v","role","stream_serial","age_ms","rx","tx")):
            return None
        if v["v"] != 1 or v["role"] != 1 or not v["stream_serial"]:
            return None
        span = v["local_span"]
        if (type(span) is not list or len(span) != 4 or not all(_num(x) for x in span)
                or not all(1 <= x <= 65535 for x in span[:2]) or span[2] > span[3]):
            return None
        kernel = v["kernel_delta"]
        if kernel is not None and (type(kernel) is not list or len(kernel) != 5
                                   or not all(x is None or _num(x) for x in kernel)):
            return None
        for k in _ROW_KEYS:
            rows = v[k]
            if type(rows) is not list or len(rows) > _ROW_LIMIT:
                return None
            for row in rows:
                if (type(row) is not list or len(row) != 4 or not all(_num(x) for x in row)
                        or not row[0] < row[1] <= v[k[:2]] or not row[3] <= row[2] <= v["age_ms"]):
                    return None
        return json.dumps(v, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        return None
