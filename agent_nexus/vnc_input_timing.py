"""Opt-in host input timing: anonymous local clock, no input values."""
from collections import deque
from threading import Lock
from time import perf_counter_ns

class InputTiming:
    def __init__(self, clock=perf_counter_ns, limit=256):
        self.clock = clock
        self.zero = clock()
        self.lock = Lock()
        self.rows = deque(maxlen=limit)
        self.ticks = deque(maxlen=64)
        self.pending = {}
        self.sequence = 0

    def now(self):
        return self.clock() - self.zero

    def begin(self, header=None, wire=None):
        with self.lock:
            self.sequence += 1
            row = {"seq": self.sequence, "rx": self.now()}
            if header is not None:
                row["header"] = header
            if wire is not None:
                row.update(wire)
            self.rows.append(row)
            return row

    def mark(self, row, phase):
        with self.lock:
            row[phase] = self.now()

    def admit(self, entry, row):
        self.pending[id(entry)] = row
        self.mark(row, "queued")

    def remove(self, entry, reason):
        row = self.pending.pop(id(entry), None)
        if row is not None:
            self.mark(row, reason)
        return row

    def invoke(self, row, target, *args):
        self.mark(row, "worker_enter")
        try:
            return target(*args)
        finally:
            self.mark(row, "worker_exit")

    def tick(self, lag):
        if lag >= 0.05:
            with self.lock:
                self.ticks.append({"at": self.now(), "lag_ns": round(lag*1e9)})

    def summary(self):
        with self.lock:
            return {"version": 1, "unit": "ns", "rows": [dict(r) for r in self.rows],
                    "loop_late": list(self.ticks), "sequence": self.sequence}
