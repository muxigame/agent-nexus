"""Copies a server desktop's page asks this computer for: what the clipboard holds (``clip_share.py``) into a folder of
its server, from this computer or any other one.

The bytes go the way ``file_copy`` sends them (``file_copy.py``, ``file_copy_device.LinkEndpoint``: the tunnel, a relay
device, else the gateway), through this computer.
"""
from __future__ import annotations

import asyncio
import posixpath
import secrets
import time
from typing import Any, Callable

from .clip_source import named
from .file_copy import CopyError, CopyJob, Endpoint, LocalEndpoint
from .file_copy_device import LinkEndpoint, Links
from .file_share import FileShare

#: every device with a server desktop has these
PEER_FEATURES = ("files/1", "files/2")
MAX_PATHS = 2000
MAX_RUNNING = 6
KEPT = 40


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
        self.job: CopyJob | None = None
        self.done_bytes = self.done_files = self.skipped = 0
        self.task: asyncio.Task | None = None
        self.ended: float | None = None

    def snapshot(self) -> dict:
        now = self.job.snapshot() if self.job is not None else {"bytes": {"done": 0, "total": 0}, "files": {"done": 0}, "rate_bps": 0}
        return {"id": self.id, "state": self.state, "message": self.message, "made": self.made,
                "paths": len(self.paths), "bytes": self.done_bytes + now["bytes"]["done"],
                "total": self.done_bytes + now["bytes"]["total"], "files": self.done_files + now["files"]["done"],
                "skipped": self.skipped, "rate": now["rate_bps"]}


class ServerCopies:
    def __init__(self, links: Links, client: Callable[[str], Any], share: FileShare | None):
        """``client(device)``: the gateway's relay for one device; ``share``: this computer's own files."""
        self.links, self.client, self.share = links, client, share
        self.copies: dict[str, Copy] = {}

    def running(self) -> int:
        return sum(1 for copy in self.copies.values() if copy.state == "running")

    def start(self, body: dict) -> dict:
        """``{"from": {"device" ("": this computer), "paths"}, "to": {"device", "path"}}``"""
        source, target = body.get("from"), body.get("to")
        paths = source.get("paths") if isinstance(source, dict) else None
        if not isinstance(paths, list) or not 0 < len(paths) <= MAX_PATHS or not all(
                isinstance(path, str) and "\0" not in path and path.strip("/\\") for path in paths):
            raise CopyError("没有选中文件", "bad_request")
        device = source.get("device")
        if not isinstance(device, str) or not device and self.share is None or not (
                isinstance(target, dict) and isinstance(target.get("device"), str) and target["device"]
                and isinstance(target.get("path"), str) and target["path"].startswith("/")):
            raise CopyError("请求无效", "bad_request")
        if self.running() >= MAX_RUNNING:
            raise CopyError(f"同时进行的复制太多（最多 {MAX_RUNNING} 个）", "busy")
        copy = Copy(device, target["device"], paths)
        self.copies[copy.id] = copy
        for old in [c.id for c in self.copies.values() if c.state != "running"][:-KEPT]:
            del self.copies[old]
        copy.task = asyncio.create_task(self._run(copy, target["path"]))
        return copy.snapshot()

    def _end(self, device: str) -> Endpoint:
        return LinkEndpoint(device, PEER_FEATURES, self.links, self.client(device)) if device else LocalEndpoint(self.share)

    async def _run(self, copy: Copy, folder: str) -> None:
        try:
            taken: set[str] = set()
            for name, path in named(copy.paths).items():
                source, target = self._end(copy.source), self._end(copy.target)
                name = await free_name(target, folder, name, taken)
                taken.add(name)
                into = posixpath.join(folder, name)
                copy.job = CopyJob({"src_device": copy.source or "here", "src_path": path, "dst_device": copy.target, "dst_path": into}, source, target)
                await asyncio.wait({copy.job.start()})
                ended = copy.job.snapshot()
                if ended["state"] != "completed":
                    raise CopyError(ended["errors"][0]["error"] if ended["errors"] else ended["message"] or "复制中断", ended["state"])
                copy.done_bytes += ended["bytes"]["done"]
                copy.done_files += ended["files"]["done"]
                copy.skipped += len(ended["skipped"])
                copy.job = None
                copy.made.append(into)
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
