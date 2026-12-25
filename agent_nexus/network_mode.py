"""Persistent network membership and one mutation lease per installation root."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from . import peer_trust


class NetworkModeError(ValueError):
    pass


class NetworkModeBusy(NetworkModeError):
    pass


def peer_bound(root: Path, *, networks=None) -> bool:
    path = root / ".anx" / "peer-transport.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError("oversize configuration")
        transport = peer_trust.load_json(raw)
        if type(transport.get("enabled")) is not bool:
            raise ValueError("invalid enabled value")
    except FileNotFoundError:
        transport = {}
    except (OSError, ValueError) as exc:
        raise NetworkModeError("无法确认设备网络登记状态") from exc
    if transport.get("enabled"):
        return True
    if transport.get("detached") is True:
        return False
    try:
        return bool(peer_trust.PeerStore(root).status()["networks"] if networks is None else networks)
    except (OSError, ValueError) as exc:
        raise NetworkModeError("无法确认设备网络登记状态") from exc


def mode(root: Path, *, networks=None) -> str:
    from .join import joined

    root = Path(root)
    try:
        gateway = joined(root)
    except (OSError, ValueError) as exc:
        raise NetworkModeError("无法确认网关登记状态") from exc
    peer = peer_bound(root, networks=networks)
    return "conflict" if gateway and peer else "gateway" if gateway else "peer" if peer else "none"


@contextmanager
def change(root: Path):
    """Try a cross-process lease; a concurrent caller can retry once state refreshes.

    Never remove the file: an unlinked file would allow two independent leases.
    """
    try:
        directory = Path(root).resolve() / ".anx"
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / "network-mode.lock").open("a+b")
    except OSError as exc:
        raise NetworkModeBusy("无法确认组网操作的独占权限") from exc
    with handle:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise NetworkModeBusy("另一项组网操作正在进行，请稍后重试") from exc
        yield
