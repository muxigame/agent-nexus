"""One root's Supervisor ownership across Windows process entry points."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path


class RootOwnerUnavailable(RuntimeError):
    """Root ownership is busy or could not be proved; do not act offline."""


def _refuse_live_legacy(state: Path) -> None:
    """One-way compatibility check for an unleased older Manager's PID record."""
    import psutil

    try:
        record = json.loads((state / "run" / "anx-manager.state").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise RootOwnerUnavailable("the previous Manager's ownership could not be checked") from exc
    try:
        pid = record["pid"]
        if type(pid) is not int or pid <= 0:
            raise ValueError("invalid Manager PID")
        if pid == os.getpid():
            return
        proc = psutil.Process(pid)
        born = record.get("create_time")
        if born is not None and abs(proc.create_time() - float(born)) >= 1:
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
