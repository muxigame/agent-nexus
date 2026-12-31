"""Copies a server desktop's page asks this computer for: from one server into another's folder, or here, onto this
computer's own clipboard.

A page alone can neither put files on the system's clipboard nor carry a folder between two servers. The bytes go the
way ``file_copy`` sends them (``file_copy.py``, ``file_copy_device.LinkEndpoint``: the tunnel, a relay device, else the
gateway), through this computer. What is copied to the clipboard lies in a folder of the login at the screen
(``desktop_clipboard.FetchedFiles``), which the next copies clear.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import posixpath
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .desktop_clipboard import text_sha256
from .file_copy import CopyError, CopyJob, Endpoint, LocalEndpoint
from .file_copy_device import LinkEndpoint, Links
from .file_share import FileShare

#: every device with a server desktop has these
PEER_FEATURES = ("files/1", "files/2")
MAX_PATHS = 2000
MAX_RUNNING = 6
KEPT = 40


def _folder_owner(folder: str) -> Any:
    """Files written by a root core into a person's clipboard folder are given to them."""
    if os.name != "posix" or os.geteuid() != 0:
        return None
    import pwd
    from . import accounts
    with contextlib.suppress(KeyError, OSError):
        return accounts.lookup(pwd.getpwuid(os.stat(folder).st_uid).pw_name)
    return None


async def free_name(endpoint: Endpoint, folder: str, name: str, taken: set[str]) -> str:
    """``name``, or ``name (2)`` … when the folder has one already."""
    stem, dot, suffix = name.rpartition(".")
    if not stem:
        stem, dot, suffix = name, "", ""
    choices = [name] + [f"{stem} ({n}){dot}{suffix}" for n in range(2, 200)]
    found = (await endpoint.stat_many(folder, [[choice] for choice in choices[:20]], [None] * 20)).get("items") or []
    if len(found) == 20 and all(item.get("exists") for item in found):
        found += (await endpoint.stat_many(folder, [[choice] for choice in choices[20:]], [None] * len(choices[20:]))).get("items") or []
    for choice, item in zip(choices, found):
        if not item.get("exists") and choice not in taken:
            return choice
    raise CopyError(f"目标位置有太多同名文件：{name}")


class Copy:
    """One request: its paths one after the other, each a :class:`CopyJob`."""

    def __init__(self, source: str, target: str, paths: list[str]):
        self.id = secrets.token_urlsafe(9)
        self.source, self.target, self.paths = source, target, paths
        self.state = "running"
        self.message = ""
        self.made: list[str] = []
        self.kept = False
        self.job: CopyJob | None = None
        self.done_bytes = self.done_files = self.skipped = 0
        self.task: asyncio.Task | None = None
        self.ended: float | None = None

    def snapshot(self) -> dict:
        now = self.job.snapshot() if self.job is not None else {"bytes": {"done": 0, "total": 0}, "files": {"done": 0}, "rate_bps": 0}
        return {"id": self.id, "state": self.state, "message": self.message, "made": self.made, "kept": self.kept,
                "paths": len(self.paths), "bytes": self.done_bytes + now["bytes"]["done"],
                "total": self.done_bytes + now["bytes"]["total"], "files": self.done_files + now["files"]["done"],
                "skipped": self.skipped, "rate": now["rate_bps"]}


class ServerCopies:
    def __init__(self, links: Links, client: Callable[[str], Any], clip: Callable[..., Awaitable[Any]]):
        """``client(device)``: the gateway's relay for one device; ``clip(do, **args)``: this login's clipboard."""
        self.links, self.client, self.clip = links, client, clip
        self.copies: dict[str, Copy] = {}

    def running(self) -> int:
        return sum(1 for copy in self.copies.values() if copy.state == "running")

    def start(self, body: dict) -> dict:
        """``{"from": {"device", "paths"}, "to": {"device", "path"} | "clipboard", "expect": text}``"""
        source, target = body.get("from"), body.get("to")
        paths = source.get("paths") if isinstance(source, dict) else None
        if not isinstance(paths, list) or not 0 < len(paths) <= MAX_PATHS or not all(
                isinstance(path, str) and path.startswith("/") and "\0" not in path and path.strip("/") for path in paths):
            raise CopyError("没有选中文件", "bad_request")
        device = source.get("device")
        here = target == "clipboard"
        if not isinstance(device, str) or not device or not here and not (
                isinstance(target, dict) and isinstance(target.get("device"), str) and target["device"]
                and isinstance(target.get("path"), str) and target["path"].startswith("/")):
            raise CopyError("请求无效", "bad_request")
        if self.running() >= MAX_RUNNING:
            raise CopyError(f"同时进行的复制太多（最多 {MAX_RUNNING} 个）", "busy")
        copy = Copy(device, "" if here else target["device"], [posixpath.normpath(path) for path in paths])
        self.copies[copy.id] = copy
        for old in [c.id for c in self.copies.values() if c.state != "running"][:-KEPT]:
            del self.copies[old]
        copy.task = asyncio.create_task(self._run(copy, "" if here else target["path"], str(body.get("expect") or "")))
        return copy.snapshot()

    async def _run(self, copy: Copy, folder: str, expect: str) -> None:
        try:
            here = not copy.target
            if here:
                folder = await self.clip("folder")
            share = FileShare(account=lambda: _folder_owner(folder)) if here else None
            taken: set[str] = set()
            for path in copy.paths:
                source = LinkEndpoint(copy.source, PEER_FEATURES, self.links, self.client(copy.source))
                target = LocalEndpoint(share) if share is not None else LinkEndpoint(copy.target, PEER_FEATURES, self.links, self.client(copy.target))
                name = await free_name(target, folder, posixpath.basename(path), taken)
                taken.add(name)
                into = str(Path(folder) / name) if here else posixpath.join(folder, name)
                copy.job = CopyJob({"src_device": copy.source, "src_path": path, "dst_device": copy.target or "here", "dst_path": into}, source, target)
                await asyncio.wait({copy.job.start()})
                ended = copy.job.snapshot()
                if ended["state"] != "completed":
                    raise CopyError(ended["errors"][0]["error"] if ended["errors"] else ended["message"] or "复制中断", ended["state"])
                copy.done_bytes += ended["bytes"]["done"]
                copy.done_files += ended["files"]["done"]
                copy.skipped += len(ended["skipped"])
                copy.job = None
                copy.made.append(into)
            if here:
                copy.kept = bool((await self.clip("put", folder=folder, expect=text_sha256(expect) if expect else "")).get("kept"))
            copy.state = "done"
            copy.message = f"有 {copy.skipped} 个链接或特殊文件没有复制" if copy.skipped else ""
        except asyncio.CancelledError:
            copy.state, copy.message = "stopped", "已停止"
            if copy.job is not None:
                await copy.job.cancel()
        except Exception as exc:
            copy.state, copy.message = "failed", str(exc) or type(exc).__name__
        finally:
            copy.ended = time.time()

    async def status(self, ident: str, wait: float = 0) -> dict | None:
        copy = self.copies.get(ident)
        if copy is None:
            return None
        if wait and copy.task is not None and not copy.task.done():
            await asyncio.wait({copy.task}, timeout=min(wait, 5.0))
        return copy.snapshot()

    def stop(self, ident: str) -> bool:
        copy = self.copies.get(ident)
        if copy is None or copy.task is None or copy.task.done():
            return False
        copy.task.cancel()
        return True

    async def close(self) -> None:
        tasks = [copy.task for copy in self.copies.values() if copy.task is not None and not copy.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)
