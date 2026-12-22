"""Bounded, read-only Windows process ancestry for live listener monitoring."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
import time
import sys

import psutil


class AncestryUnavailable(RuntimeError):
    """The snapshot cannot establish process identity; do not claim ownership."""


class _Entry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD),
        ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
        ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
        ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
        ("flags", wintypes.DWORD), ("exe", wintypes.WCHAR * 260),
    ]


@lru_cache(maxsize=1)
def _native():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = dll.CreateToolhelp32Snapshot
    snapshot.argtypes, snapshot.restype = (wintypes.DWORD, wintypes.DWORD), wintypes.HANDLE
    first, next_ = dll.Process32FirstW, dll.Process32NextW
    for call in (first, next_):
        call.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Entry))
        call.restype = wintypes.BOOL
    close = dll.CloseHandle
    close.argtypes, close.restype = (wintypes.HANDLE,), wintypes.BOOL
    return snapshot, first, next_, close


def _table():
    try:
        snapshot, first, next_, close = _native()
        handle = snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if handle in (None, ctypes.c_void_p(-1).value):
            raise AncestryUnavailable("process snapshot failed")
        try:
            row = _Entry()
            row.size = ctypes.sizeof(row)
            found = {}
            if not first(handle, ctypes.byref(row)):
                raise AncestryUnavailable("process snapshot has no rows")
            while True:
                if row.pid in found or len(found) >= 65536:
                    raise AncestryUnavailable("invalid process snapshot rows")
                found[row.pid] = row.parent
                if not next_(handle, ctypes.byref(row)):
                    if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                        raise AncestryUnavailable("process snapshot enumeration failed")
                    return found
        finally:
            close(handle)
    except (OSError, AttributeError, ctypes.ArgumentError) as exc:
        raise AncestryUnavailable("Windows process snapshot unavailable") from exc


def _birth(pid: int) -> float:
    # Re-open each PID; do not reuse a process object's cached creation time.
    try:
        p = psutil.Process(pid)
        born = p.create_time()
        if p.is_running():
            return born
    except psutil.Error:
        pass
    raise AncestryUnavailable("process epoch inaccessible or no longer live")


@lru_cache(maxsize=1)
def _precise_call():
    dll=ctypes.WinDLL("kernel32",use_last_error=True)
    read=dll.GetSystemTimePreciseAsFileTime
    read.argtypes=(ctypes.POINTER(wintypes.FILETIME),)
    read.restype=None
    return read


def _wall_time():
    if sys.platform != "win32":
        return time.time()
    stamp=wintypes.FILETIME()
    _precise_call()(ctypes.byref(stamp))
    ticks=(stamp.dwHighDateTime << 32) | stamp.dwLowDateTime
    return (ticks-116444736000000000)/10_000_000


class ListenerAncestry:
    """One lazy snapshot per listener observation tick, never used to kill/start."""

    def __init__(self, clock=None, monotonic=time.perf_counter, table=_table, birth=_birth):
        self._clock, self._monotonic = clock or _wall_time, monotonic
        self._sample_error = None
        try:
            self._wall, self._mono = self._sample()  # precedes listener enumeration
        except (AncestryUnavailable, AttributeError, OSError) as exc:
            self._sample_error = exc
        self._read, self._born = table, birth
        self._rows = self._error = None

    def _epoch(self, pid):
        born = self._born(pid)
        # A process born since the listener snapshot may be the PID's new owner.
        if not 0 < born < self._wall:
            raise AncestryUnavailable("process epoch overlaps listener snapshot")
        return born

    def owns(self, root, recorded_birth, owner):
        if self._sample_error is not None:
            raise AncestryUnavailable("initial wall clock sample unavailable") from self._sample_error
        if not root or not owner or recorded_birth is None:
            raise AncestryUnavailable("process epoch not recorded")
        if self._epoch(root) != recorded_birth:
            raise AncestryUnavailable("root process identity changed")
        if owner == root:
            # Exact epoch verified after listener scan; no process snapshot needed.
            return self._check_clock(True)
        if self._rows is None and self._error is None:
            try:
                self._rows = self._read()
            except AncestryUnavailable as exc:
                self._error = str(exc)
        if self._error is not None:
            raise AncestryUnavailable(self._error)
        if root not in self._rows:
            raise AncestryUnavailable("root missing from process snapshot")

        chain = [owner]
        cur = owner
        while cur != root:
            parent = self._rows.get(cur)
            if parent is None:
                raise AncestryUnavailable("process missing from ancestry snapshot")
            if parent == 0:
                return self._check_clock(False)
            if parent in chain or len(chain) >= 64:
                raise AncestryUnavailable("invalid process ancestry")
            chain.append(parent)
            cur = parent
        births = [self._epoch(pid) for pid in chain]
        if any(parent >= child for child, parent in zip(births, births[1:])):
            raise AncestryUnavailable("parent epoch does not precede child")
        if births[-1] != recorded_birth or any(self._epoch(pid) != born for pid, born in zip(chain, births)):
            raise AncestryUnavailable("ancestry process identity changed")
        return self._check_clock(True)

    def _sample(self):
        before=self._monotonic()
        wall=self._clock()
        after=self._monotonic()
        if not 0 <= after-before <= .005:
            raise AncestryUnavailable("wall clock sample interrupted")
        return wall, (before+after)/2

    def _check_clock(self, result):
        wall,mono=self._sample()
        age=mono-self._mono
        if not 0 <= age <= 5 or abs((wall-self._wall) - age) > .01:
            raise AncestryUnavailable("wall clock changed during listener snapshot")
        return result
