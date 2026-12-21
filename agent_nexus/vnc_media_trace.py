"""Opt-in host-local desktop timing for private in-process diagnostics."""

from collections import deque
from threading import Lock
from time import perf_counter_ns
from typing import NamedTuple


class MediaEvent(NamedTuple):
    kind: str
    ns: int
    job: int
    related: int
    value: int


class MediaTrace:
    """Bounded numeric events on one host clock; nothing is printed, written, or sent.

    A Python harness may assign this to a session's _media_trace before starting it
    and snapshot it once workers are done. A normal session never creates one.
    """

    def __init__(self, limit: int = 1024):
        if not 1 <= limit <= 4096:
            raise ValueError("media trace limit must be 1–4096")
        self._zero = perf_counter_ns()
        self._events = deque(maxlen=limit)
        self._lock = Lock()
        self._next = 0

    def next_id(self) -> int:
        with self._lock:
            self._next += 1
            return self._next

    def stamp(self, kind: str, job: int, related: int = 0, value: int = 0) -> None:
        ns = perf_counter_ns() - self._zero
        with self._lock:
            self._events.append(MediaEvent(kind, ns, job, related, value))

    def snapshot(self) -> tuple[MediaEvent, ...]:
        with self._lock:
            captured = tuple(self._events)
        return tuple(sorted(captured, key=lambda event: event.ns))
