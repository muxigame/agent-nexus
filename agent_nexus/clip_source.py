"""Copied files as something to read from: a list of what was copied, its folders, and any piece of any file.

A clipboard never carries contents here (docs/design.md §22.6). It holds paths on the computer a program pastes on, and
those are served (``clip_shelf.py``) from one of these sources: this computer's own disk, the computer the files were
copied on over a stream, or that computer through the gateway.

The stream (``files`` service, ops ``clip-read`` and ``clip-lend``; ``clip/1``) is the same in both directions, only who
opens it differs. The reading side sends begin frames ``{"id", "op": "list" | "read", "rel", "offset", "length"}``, as
many at once as it likes; the answers come in any order: result frames ``{"id", "entries", "more"}`` for a folder,
data frames (the id, whether it is the last part, then bytes) for a piece, a result ``{"id", "error"}`` for a refusal.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ntpath
import struct
from typing import Any, Callable, NamedTuple

from . import remote_hub as rh
from .file_share import FileShare, FileShareError

log = logging.getLogger(__name__)
#: one piece of a file: what is asked for, answered and kept as one
BLOCK = 256 * 1024
#: pieces one stream reads from the disk at the same time
AT_ONCE = 16
ANSWER_S = 60.0
_LISTED = 2000
_PART = struct.Struct(">I?")


class SourceError(OSError):
    """What was copied cannot be read (any more); the message says why, in Chinese."""


class Entry(NamedTuple):
    name: str
    dir: bool
    size: int
    mtime: float
    #: a program (its copy must run as well)
    run: bool = False


class Source:
    """``rel`` is the path below the copied selection: the name of a copied thing, then names inside it."""

    async def list(self, rel: list[str]) -> list[Entry]:
        raise NotImplementedError

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        """At most :data:`BLOCK` bytes; fewer than asked for only at the end of the file."""
        raise NotImplementedError

    async def close(self) -> None:
        pass


def distinct(name: str, taken: Any, *, fold: bool = False) -> str:
    """``name``, or ``name (2)`` … when ``taken`` has it (things copied from a search lie in different folders)."""
    stem, dot, suffix = name.rpartition(".")
    if not stem:
        stem, dot, suffix = name, "", ""
    n, choice = 2, name
    while (choice.casefold() if fold else choice) in taken:
        choice, n = f"{stem} ({n}){dot}{suffix}", n + 1
    return choice


def named(paths: list[str]) -> dict[str, str]:
    """The copied paths by the name each is pasted under. Paths of any system: a drive's root has no name of its own."""
    out: dict[str, str] = {}
    for path in paths:
        flat = path.rstrip("/\\") or path
        name = ntpath.basename(flat) if "\\" in path else flat.rsplit("/", 1)[-1]
        out[distinct(name or flat.strip(":/\\") or "文件", out)] = path
    return out


class DiskSource(Source):
    """Paths on this computer, read with the rights the files service has (``FileShare``). Links inside are left out."""

    def __init__(self, share: FileShare, paths: list[str]):
        self.share, self.tops = share, named(paths)

    def _at(self, rel: list[str]) -> dict:
        if not rel or not all(isinstance(part, str) for part in rel) or rel[0] not in self.tops:
            raise SourceError("没有这个文件")
        return {"base": self.tops[rel[0]], "rel": list(rel[1:])}

    async def list(self, rel: list[str]) -> list[Entry]:
        try:
            if rel:
                return [Entry(*found) for found in await asyncio.to_thread(self.share.children, self._at(rel))]
            return await asyncio.to_thread(self._tops)
        except FileShareError as exc:
            raise SourceError(str(exc)) from None

    def _tops(self) -> list[Entry]:
        out = []
        for name, path in self.tops.items():
            with contextlib.suppress(OSError, FileShareError):
                out.append(Entry(name, *self.share.facts({"path": path})))
        return out

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        try:
            return (await asyncio.to_thread(self.share.piece, {**self._at(rel), "offset": offset, "length": length}))[0]
        except FileShareError as exc:
            raise SourceError(str(exc)) from None


class PartSource(Source):
    """Some of the things another source has."""

    def __init__(self, source: Source, names: list[str]):
        self.source, self.names = source, set(names)

    async def list(self, rel: list[str]) -> list[Entry]:
        found = await self.source.list(rel)
        return found if rel else [entry for entry in found if entry.name in self.names]

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        return await self.source.read(rel, offset, length)


class RelaySource(Source):
    """Paths on another computer through the gateway: no stream gets there, or its version has none."""

    def __init__(self, client: Any, paths: list[str]):
        self.client, self.tops = client, named(paths)

    def _path(self, rel: list[str]) -> str:
        top = self.tops[rel[0]]
        sep = "\\" if "\\" in top else "/"
        return sep.join([top.rstrip(sep) or "", *rel[1:]]) if len(rel) > 1 else top

    async def list(self, rel: list[str]) -> list[Entry]:
        from .remote import RemoteError
        try:
            if rel:
                found = (await self.client.rpc("fx_list", {"path": self._path(rel)})).get("entries") or []
                return [Entry(e["name"], bool(e["dir"]), int(e["size"]), float(e["mtime"])) for e in found]
            return [await self._top(name) for name in self.tops]
        except RemoteError as exc:
            raise SourceError(exc.message) from None

    async def _top(self, name: str) -> Entry:
        from .remote import RemoteError
        try:
            meta = (await self.client.read({"path": self.tops[name], "offset": 0, "length": 1}))[1]
            return Entry(name, False, meta["size"], meta.get("mtime_ns", 0) / 1e9)
        except RemoteError as exc:
            if exc.status != 422:
                raise
            return Entry(name, True, 0, 0)  # not a file: opening it as a folder says what else it is

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        from .remote import RemoteError
        try:
            return (await self.client.read({"path": self._path(rel), "offset": offset, "length": length}))[0]
        except RemoteError as exc:
            raise SourceError(exc.message) from None

    async def close(self) -> None:
        await self.client.close()


# -- the stream ---------------------------------------------------------------------------------------------------

async def serve(source: Source, reader: Any, writer: Any, idle_s: Callable[[], float], heard: Callable[[dict], None] | None = None) -> bool:
    """The side that has the files: answer until the other one is done, or has asked nothing for ``idle_s()``; False when
    the connection was lost instead. ``heard``: told what the other side reports (ready and error frames)."""
    from .file_transfer import bulk_pacer
    tasks: set[asyncio.Task] = set()
    sending = asyncio.Lock()

    async def send(kind: int, body: Any) -> None:
        async with sending:
            if kind == rh.DATA:
                await bulk_pacer.pace(len(body))
            writer.write(rh.frame(kind, body))
            await writer.drain()

    async def answer(ask: dict) -> None:
        number = ask.get("id")
        try:
            rel = ask["rel"]
            if ask.get("op") == "list":
                entries = await source.list(rel)
                for start in range(0, len(entries) or 1, _LISTED):
                    await send(rh.RESULT, {"id": number, "entries": entries[start:start + _LISTED], "more": start + _LISTED < len(entries)})
            else:
                data = memoryview(await source.read(rel, max(0, int(ask["offset"])), min(BLOCK, max(0, int(ask["length"])))))
                step = bulk_pacer.chunk_size(BLOCK)
                for start in range(0, len(data) or 1, step):
                    await send(rh.DATA, _PART.pack(number, start + step >= len(data)) + data[start:start + step])
        except ConnectionError:
            raise
        except (OSError, KeyError, TypeError, ValueError) as exc:
            await send(rh.RESULT, {"id": number, "error": str(exc) if isinstance(exc, SourceError) else "读取失败"})
    clock = asyncio.get_running_loop().time
    frame = asyncio.create_task(rh.read_frame(reader))
    try:
        while True:
            since = clock()
            while not (await asyncio.wait({frame}, timeout=min(idle_s(), 10)))[0]:
                if not tasks and clock() - since >= idle_s():
                    return True
            kind, payload = frame.result()
            frame = asyncio.create_task(rh.read_frame(reader))
            if kind in (rh.READY, rh.ERROR) and heard is not None:
                heard(json.loads(payload))
                continue
            if kind != rh.BEGIN:
                return True
            while len(tasks) >= AT_ONCE:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            task = asyncio.create_task(answer(json.loads(payload)))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
    except (ConnectionError, asyncio.IncompleteReadError):
        return False
    finally:
        frame.add_done_callback(lambda done: done.cancelled() or done.exception())
        for task in (frame, *tasks):
            task.cancel()


class StreamSource(Source):
    """The reading side of a stream that is open."""

    def __init__(self, reader: Any, writer: Any):
        self.reader, self.writer = reader, writer
        self.waiting: dict[int, tuple[asyncio.Future, list]] = {}
        self.number = 0
        self.alive = True
        self.used = asyncio.get_running_loop().time()
        self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                kind, payload = await rh.read_frame(self.reader)
                if kind == rh.DATA:
                    number, last = _PART.unpack_from(payload)
                    body, error = payload[_PART.size:], None
                elif kind == rh.RESULT:
                    answer = json.loads(payload)
                    number, last, error = answer.get("id"), not answer.get("more"), answer.get("error")
                    body = answer.get("entries")
                else:
                    break
                future, parts = self.waiting.get(number, (None, []))
                if future is None or future.done():
                    continue
                if error is not None:
                    future.set_exception(SourceError(str(error)))
                    continue
                parts.append(body)
                if last:
                    future.set_result(parts)
        except (ConnectionError, OSError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self.alive = False
            self.writer.close()
            for future, _parts in self.waiting.values():
                if not future.done():
                    future.set_exception(ConnectionError("连接已断开"))

    async def _ask(self, **ask: Any) -> list:
        if not self.alive:
            raise ConnectionError("连接已断开")
        self.number = number = (self.number + 1) & 0xFFFFFFFF
        future = asyncio.get_running_loop().create_future()
        self.waiting[number] = (future, [])
        self.used = future.get_loop().time()
        try:
            self.writer.write(rh.frame(rh.BEGIN, {"id": number, **ask}))
            await self.writer.drain()
            return await asyncio.wait_for(future, ANSWER_S)
        except asyncio.TimeoutError:
            await self.close()
            raise ConnectionError("对方很久没有回应") from None
        finally:
            self.used = future.get_loop().time()
            del self.waiting[number]

    async def list(self, rel: list[str]) -> list[Entry]:
        return [Entry(str(name), bool(is_dir), int(size), float(mtime), bool(run))
                for part in await self._ask(op="list", rel=rel) for name, is_dir, size, mtime, run in part]

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        return b"".join(await self._ask(op="read", rel=rel, offset=offset, length=length))

    async def close(self) -> None:
        if self.alive:
            self.alive = False
            with contextlib.suppress(ConnectionError):
                self.writer.write(rh.frame(rh.EXIT, {"end": True}))
        self.task.cancel()
        self.writer.close()
