"""One root's Supervisor ownership across Windows process entry points."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path


class RootOwnerUnavailable(RuntimeError):
    """Root ownership is busy or could not be proved; do not act offline."""


def _win_process_create_time(pid: int) -> float | None:
    """Query a Windows process's creation time with PROCESS_QUERY_LIMITED_INFORMATION (works on most non-PPL SYSTEM processes)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            ct, et, kt, ut = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            ft = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
            # Windows FILETIME (100ns since 1601-01-01) -> Unix epoch seconds
            return (ft / 10_000_000.0) - 11644473600.0
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _refuse_live_legacy(state: Path) -> None:
    """One-way compatibility check for an unleased older Manager's PID record."""
    import psutil

    state_file = state / "run" / "anx-manager.state"
    try:
        raw = state_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RootOwnerUnavailable("the previous Manager's ownership could not be checked") from exc
    try:
        record = json.loads(raw)
        if not isinstance(record, dict):
            return
    except ValueError:
        # Empty or truncated legacy PID record after a hard crash/power loss (we already hold supervisor-owner.lock).
        return
    try:
        pid = record["pid"]
        if type(pid) is not int or pid <= 0:
            return
        if pid == os.getpid():
            return
        born = record.get("create_time")
        if born is not None:
            try:
                if float(born) < psutil.boot_time() - 5.0:
                    return  # recorded before the current OS boot: guaranteed dead, PID was recycled
            except Exception:
                pass
        proc = psutil.Process(pid)
        try:
            actual_born = proc.create_time()
        except psutil.AccessDenied:
            actual_born = _win_process_create_time(pid)
            if actual_born is None:
                # A PPL/protected OS process that refuses even PROCESS_QUERY_LIMITED_INFORMATION
                # cannot be a legacy Agent Nexus Manager; treat the PID as recycled.
                return
        if born is not None and abs(actual_born - float(born)) >= 1:
            return  # an unrelated reuse of the recorded PID is not the legacy owner
    except psutil.NoSuchProcess:
        return
    except (psutil.Error, TypeError, ValueError, KeyError) as exc:
        raise RootOwnerUnavailable("the previous Manager's ownership could not be checked") from exc
    raise RootOwnerUnavailable("the previous Manager may still own this root; wait for it to exit")


@contextmanager
def exclusive_root(root: Path):
    """Acquire the existing Windows advisory byte lease, without waiting.

    The file stays in place after release so all cooperating processes lock
    the same object. This is not an ACL, a PID recovery heuristic or an API
    liveness probe. Keep it for the entire mutable Supervisor lifetime.
    """
    if os.name != "nt":
        yield
        return
    import msvcrt

    try:
        state = Path(root).resolve() / ".anx"
        state.mkdir(parents=True, exist_ok=True)
        handle = (state / "supervisor-owner.lock").open("a+b")
    except OSError as exc:
        raise RootOwnerUnavailable("cannot establish Supervisor ownership for this root") from exc
    # Closing the handle releases the OS byte lock, including process death.
    with handle:
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RootOwnerUnavailable("Supervisor ownership unavailable; no offline action taken") from exc
        _refuse_live_legacy(state)
        from .plugins import install_interlock
        try:
            install_interlock.require_clear(state.parent)
        except install_interlock.InstallRecoveryRequired as exc:
            raise RootOwnerUnavailable("installation maintenance required; Supervisor left unchanged") from exc
        yield
