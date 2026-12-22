"""Experimental fail-closed installation interlock, not a rollback routine.

All calls require the root's exclusive Supervisor lease. Pending or untrusted
state is a maintenance condition: never infer that a crashed job is safe to
retry or start its service. No default runtime entry point calls this module.
"""
import json
import os
from pathlib import Path
import re
import stat
import threading
import uuid


_ID = re.compile(r"[a-f0-9]{32}")
_PLUGIN = re.compile(r"[a-z][a-z0-9_-]{0,63}")


class InstallRecoveryRequired(RuntimeError):
    pass


def _path(root: Path):
    root = Path(root)
    if os.name != "nt" or not root.is_absolute() or root != root.resolve():
        raise InstallRecoveryRequired("cannot validate install root")
    parent = root / ".anx"
    for node in (root, parent):
        try:
            meta = node.lstat()
        except OSError as exc:
            raise InstallRecoveryRequired("cannot validate install state") from exc
        if not stat.S_ISDIR(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
            raise InstallRecoveryRequired("cannot validate install state")
    return parent / "install-pending-v1.json"


def require_clear(root: Path):
    """Call before Supervisor construction, rescan, or resume at every writer."""
    marker = _path(root)
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise InstallRecoveryRequired("cannot read installation interlock") from exc
    # Even a zero-length or unknown marker is not evidence of completion.
    raise InstallRecoveryRequired("previous installation has unknown outcome")


def begin(root: Path, nonce: str, plugin: str):
    if not _ID.fullmatch(nonce) or not _PLUGIN.fullmatch(plugin):
        raise InstallRecoveryRequired("invalid transaction identity")
    marker = _path(root)
    # Always precedes destructive effects (including stopping the prior service).
    # Partial/torn marker is a maintenance condition until explicit review.
    try:
        with marker.open("x", encoding="ascii") as out:
            json.dump({"nonce": nonce, "plugin": plugin}, out, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
    except OSError as exc:
        raise InstallRecoveryRequired("cannot persist installation interlock") from exc


def finish_verified(root: Path, nonce: str, plugin: str):
    """Called only after an independently verified terminal outcome.

    The token is transaction identity, not proof of outcome. No command result
    or caught Installer error is automatically a verified rollback.
    """
    if not _ID.fullmatch(nonce) or not _PLUGIN.fullmatch(plugin):
        raise InstallRecoveryRequired("invalid transaction identity")
    marker = _path(root)
    if _read_marker(root) != {"nonce": nonce, "plugin": plugin}:
        raise InstallRecoveryRequired("installation transaction marker changed")
    try:
        marker.unlink()
    except OSError as exc:
        raise InstallRecoveryRequired("cannot resolve installation interlock") from exc


def _unique_fields(pairs):
    out = {}
    for name, value in pairs:
        if name in out:
            raise ValueError("duplicate installation field")
        out[name] = value
    return out


def _read_marker(root: Path):
    marker = _path(root)
    try:
        meta = marker.lstat()
        if (not stat.S_ISREG(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400
                or meta.st_size > 160):
            raise ValueError("invalid install marker")
        return json.loads(marker.read_text(encoding="ascii"), object_pairs_hook=_unique_fields)
    except (OSError, ValueError) as exc:
        raise InstallRecoveryRequired("cannot read installation transaction marker") from exc

class TransactionFence:
    """Only its original installer thread may continue while its marker exists."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._local = threading.local()

    def assert_available(self):
        active = getattr(self._local, "active", None)
        if active is None:
            require_clear(self.root)
        elif _read_marker(self.root) != {"nonce": active[0], "plugin": active[1]}:
            raise InstallRecoveryRequired("installation transaction marker changed")

    def start(self, name: str):
        if getattr(self._local, "active", None) is not None:
            raise InstallRecoveryRequired("installation transaction is already active")
        token = uuid.uuid4().hex
        begin(self.root, token, name)
        self._local.active = (token, name)

    def commit_verified(self):
        self.assert_available()
        active = getattr(self._local, "active", None)
        if active is None:
            raise InstallRecoveryRequired("installation transaction is not active")
        finish_verified(self.root, *active)
        self._local.active = None

    def leave(self):
        # End transient authority, not the persistent marker. An incomplete
        # rollback remains under maintenance even when the owner stays alive.
        self._local.active = None
