"""One clipboard for the computers a person works on at once (docs/design.md §22.6): what is copied on one is pasted on
another, files and folders of any size included.

Files travel when they are pasted. What a copy moves is only the list of what was copied: the other computer puts it on
its shelf (``clip_shelf.py``) and the paths there on its system's clipboard. Whoever has the remote window in front moves
it -- its console calls :meth:`ClipShare.take` when something was copied over there and :meth:`ClipShare.give` before a
paste over there. A selection taken from one computer can be given to the next: it is read through this one.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import remote_hub as rh
from .clip_shelf import Shelf, Tree
from .clip_source import DiskSource, Entry, PartSource, RelaySource, Source, SourceError, StreamSource, named, serve
from .features import CLIP
from .file_copy_device import Links
from .file_share import FileShare
from .remote import RemoteError

log = logging.getLogger(__name__)
MAX_PATHS = 4096
#: a stream to a computer whose files lie here closes after this long without a read; the next read opens another
IDLE_S = 60.0
#: what was given to another computer can be read there this long after the last time
LEND_IDLE_S = 1800.0
#: ... and this long once something else was copied
OLD_IDLE_S = 60.0
#: a lost connection is tried again this long
LOST_S = 600.0
PLACE_S = 20.0
_LOST = (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError)


class RemoteSource(Source):
    """Files copied on another computer: over a stream to it, else through the gateway."""

    def __init__(self, share: "ClipShare", device: str, paths: list[str]):
        self.share, self.device, self.paths = share, device, paths
        self.stream: StreamSource | None = None
        self.relay: RelaySource | None = None
        self.relay_until = 0.0
        self.lock = asyncio.Lock()
        self.watcher: asyncio.Task | None = None

    async def _source(self) -> Source:
        if self.stream is not None and self.stream.alive:
            return self.stream
        async with self.lock:
            if self.stream is not None and self.stream.alive:
                return self.stream
            if time.monotonic() >= self.relay_until and CLIP in await self.share.features(self.device):
                link = (await self.share.links.link(self.device))[0]
                if link is not None:
                    reader, writer = await rh.as_path(link[0]).open("files", link[2], op="clip-read")
                    try:
                        writer.write(rh.frame(rh.BEGIN, {"paths": self.paths}))
                        kind, _payload = await asyncio.wait_for(rh.read_frame(reader), 30)
                        if kind != rh.READY:
                            raise ConnectionError("refused")
                    except BaseException:
                        writer.close()
                        raise
                    self.stream = StreamSource(reader, writer)
                    self.watcher = asyncio.create_task(self._watch(self.stream))
                    return self.stream
            if self.relay is None:
                self.relay = RelaySource(self.share.client(self.device), self.paths)
            return self.relay

    async def _watch(self, stream: StreamSource) -> None:
        """Keeps the tunnel while the stream is used, and closes it after."""
        with self.share.links.hold(self.device):
            clock = asyncio.get_running_loop().time
            while stream.alive and (stream.waiting or clock() - stream.used < IDLE_S):
                await asyncio.sleep(5)
            await stream.close()

    async def _do(self, call: Callable[[Source], Awaitable[Any]]) -> Any:
        for attempt in range(3):
            try:
                return await call(await self._source())
            except _LOST as exc:
                log.info("clipboard files of %s: connection lost (%s)", self.device, exc or type(exc).__name__)
                if attempt == 1:
                    self.relay_until = time.monotonic() + 30
            except RemoteError as exc:
                raise SourceError(exc.message) from None
        raise SourceError("连不上复制文件的那台电脑")

    async def list(self, rel: list[str]) -> list[Entry]:
        return await self._do(lambda source: source.list(rel))

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        return await self._do(lambda source: source.read(rel, offset, length))

    async def close(self) -> None:
        if self.watcher is not None:
            self.watcher.cancel()
        for source in (self.stream, self.relay):
            if source is not None:
                await source.close()


class LentSource(Source):
    """Files of the computer that views this one: over the stream it opened, and opens again when it was lost."""

    def __init__(self, stream: StreamSource, ended: Callable[[], None]):
        self.stream, self.ended = stream, ended
        self.back = asyncio.Event()
        self.tree = ""

    def attach(self, stream: StreamSource) -> None:
        self.stream = stream
        self.back.set()

    async def _do(self, call: Callable[[Source], Awaitable[Any]]) -> Any:
        for _attempt in range(3):
            if not self.stream.alive:
                self.back.clear()
                try:
                    await asyncio.wait_for(self.back.wait(), PLACE_S)
                except asyncio.TimeoutError:
                    break
            with contextlib.suppress(*_LOST):
                return await call(self.stream)
        raise SourceError("复制文件的那台电脑已断开")

    async def list(self, rel: list[str]) -> list[Entry]:
        return await self._do(lambda source: source.list(rel))

    async def read(self, rel: list[str], offset: int, length: int) -> bytes:
        return await self._do(lambda source: source.read(rel, offset, length))

    async def close(self) -> None:
        self.ended()
        await self.stream.close()


class Lending:
    """What this computer's clipboard gave to another one, read there from here."""

    def __init__(self, share: "ClipShare", device: str, mark: Any, source: Source, note: dict, tree: Tree | None):
        """``mark``: which copy it is (the clipboard's counter)."""
        self.share, self.device, self.mark, self.source, self.note, self.tree = share, device, mark, source, note, tree
        self.id = secrets.token_urlsafe(12)
        self.placed: asyncio.Future = asyncio.get_running_loop().create_future()
        self.placed.add_done_callback(lambda done: done.cancelled() or done.exception())
        self.task = asyncio.create_task(self._run())

    def _heard(self, answer: dict) -> None:
        if self.placed.done():
            return
        if answer.get("error"):
            self.placed.set_exception(SourceError(str(answer["error"])))
        else:
            if answer.get("tree"):
                self.share.placed[str(answer["tree"])] = self.device
            self.placed.set_result(True)

    def _idle(self) -> float:
        return LEND_IDLE_S if self.share.lending.get(self.device) is self else OLD_IDLE_S

    async def _run(self) -> None:
        if self.tree is not None:
            self.tree.lent += 1
        try:
            lost, pause = time.monotonic(), 0.5
            while time.monotonic() - lost < (LOST_S if self.placed.done() else 5):
                done = False
                with contextlib.suppress(*_LOST, RemoteError):
                    link = (await self.share.links.link(self.device))[0]
                    if link is None and not self.placed.done():
                        return  # the page sends the files another way at once
                    if link is None:
                        raise ConnectionError("no way there")
                    with self.share.links.hold(self.device):
                        reader, writer = await rh.as_path(link[0]).open("files", link[2], op="clip-lend", id=self.id)
                        try:
                            writer.write(rh.frame(rh.BEGIN, self.note))
                            done = await serve(self.source, reader, writer, self._idle, self._heard)
                        finally:
                            writer.close()
                    if self.placed.done() and not self.placed.exception():
                        lost, pause = time.monotonic(), 0.5  # it had been up
                if done or self.placed.done() and self.placed.exception():
                    return
                await asyncio.sleep(pause)
                pause = min(pause * 2, 15)
        finally:
            if self.tree is not None:
                self.tree.lent -= 1
            if not self.placed.done():
                self.placed.set_exception(SourceError("连不上那台电脑"))
            if self.share.lending.get(self.device) is self:
                del self.share.lending[self.device]


class ClipShare:
    def __init__(self, root: Path, *, share: FileShare, links: Links, client: Callable[[str], Any],
                 clip: Callable[..., Awaitable[Any]], features: Callable[[str], Awaitable[Any]]):
        """``client(device)``: the gateway's relay to one device; ``clip(do, **args)``: the clipboard of the login at this
        computer's screen (``desktop_clipboard.LoginClipboard``); ``features(device)``: what a device announces."""
        self.share, self.links, self.client, self.clip, self.features = share, links, client, clip, features
        self.shelf = Shelf(root)
        #: device -> what it has from here; the names its folders got there -> device
        self.lending: dict[str, Lending] = {}
        self.past: set[asyncio.Task] = set()
        self.placed: dict[str, str] = {}
        self.offers: dict[str, LentSource] = {}
        self.turn = 0

    # -- this computer's clipboard
    async def _put(self, source: Source, device: str, paths: dict[str, str]) -> Tree:
        """A selection onto the shelf and this clipboard; a newer one that came meanwhile wins."""
        self.turn += 1
        turn = self.turn
        self.shelf.owner = await self.clip("login")
        tree, shown = await self.shelf.put(source, device, paths)
        if turn == self.turn:
            await self.clip("files", paths=shown)
        return tree

    def _reading(self, paths: list[str]) -> tuple[Source, Tree | None, str, dict[str, str]]:
        """How the copied ``paths`` are read, their selection on the shelf, and where they really are."""
        found = self.shelf.find(paths)
        if found is None:
            source = DiskSource(self.share, paths)
            return source, None, "", source.tops
        tree, names = found
        return PartSource(tree.source, names), tree, tree.device, {name: tree.paths[name] for name in names if name in tree.paths}

    async def now(self) -> dict:
        """What the clipboard holds: ``{"kind", "n"}`` (another ``n``: something was copied since), for files with
        ``device`` (``""``: this one) and their paths there."""
        held = await self.clip("look")
        if held.get("kind") != "files":
            return {"kind": held.get("kind") or "", "n": held.get("n")}
        _source, tree, device, paths = self._reading(held["paths"])
        return {"kind": "files", "n": held.get("n"), "device": device, "paths": list(paths.values()), "id": tree.id if tree is not None else ""}

    async def take(self, device: str, paths: list[str]) -> dict:
        """``paths`` were copied on ``device``: they are on this clipboard now."""
        if not paths or len(paths) > MAX_PATHS or not all(isinstance(path, str) and path and "\0" not in path for path in paths):
            raise SourceError("没有选中文件")
        now = self.lending.get(device)
        if now is not None and not now.placed.done():
            await asyncio.wait({now.placed}, timeout=PLACE_S)  # the other clipboard may tell before the giving is over
        if any(part in self.placed for part in re.split(r"[\\/]", paths[0])):
            return {"kind": "files", "id": ""}  # ours: they lie there because they were given from here
        tree = await self._put(RemoteSource(self, device, paths), device, named(paths))
        return {"kind": "files", "id": tree.id}

    async def give(self, device: str, again: bool = False) -> dict:
        """What this clipboard holds, onto ``device``'s, when it is files. ``state``: ``ready``, ``failed`` with an
        ``error``, or ``old`` when that computer's version has nothing for it. ``again``: something else was put there
        since."""
        held = await self.clip("look")
        if held.get("kind") != "files":
            return {"kind": held.get("kind") or ""}
        now = self.lending.get(device)
        if again or now is None or now.mark != held.get("n") or now.task.done():
            if CLIP not in await self.features(device):
                return {"kind": "files", "state": "old"}
            source, tree, origin, real = self._reading(held["paths"])
            note = {"own": list(real.values())} if origin == device else {"device": origin, "paths": real}
            if now is not None:  # a paste of it may still be running over there
                self.past.add(now.task)
                now.task.add_done_callback(self.past.discard)
            now = self.lending[device] = Lending(self, device, held.get("n"), source, note, tree)
        try:
            await asyncio.wait_for(asyncio.shield(now.placed), PLACE_S + 10)
        except (SourceError, asyncio.TimeoutError) as exc:
            return {"kind": "files", "state": "failed", "error": str(exc) or "那台电脑没有回应"}
        return {"kind": "files", "state": "ready"}

    # -- the other side (remote_hub.RemoteHub, ``files``)
    async def read_for(self, reader: Any, writer: Any) -> None:
        """``clip-read``: another computer reads what was copied here."""
        paths = await self._begin(reader)
        writer.write(rh.frame(rh.READY, {}))
        _source, tree, _device, _paths = found = self._reading([str(path) for path in paths["paths"]][:MAX_PATHS])
        if tree is not None:
            tree.lent += 1
        try:
            await serve(found[0], reader, writer, lambda: IDLE_S * 3)
        finally:
            if tree is not None:
                tree.lent -= 1

    async def lent(self, ident: str, caller: str, reader: Any, writer: Any) -> None:
        """``clip-lend``: another computer gives what was copied there; it is read over this very stream."""
        note = await self._begin(reader)
        stream = None
        try:
            if note.get("own"):  # copied here, and back from there
                if (await self.clip("look")).get("paths") != note["own"]:
                    await self.clip("files", paths=note["own"])
                writer.write(rh.frame(rh.READY, {}) + rh.frame(rh.EXIT, {}))
                await writer.drain()
                return
            stream = StreamSource(reader, writer)
            source = self.offers.get(ident)
            if source is None:
                source = self.offers[ident] = LentSource(stream, lambda: self.offers.pop(ident, None))
                source.tree = (await self._put(source, note.get("device") or caller, dict(note.get("paths") or {}))).id
            else:
                source.attach(stream)
            writer.write(rh.frame(rh.READY, {"tree": source.tree}))
        except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
            log.info("the clipboard of %s was not taken: %s", caller, exc)
            self.offers.pop(ident, None)
            writer.write(rh.frame(rh.ERROR, {"error": str(exc) if isinstance(exc, SourceError) else "那台电脑的剪贴板放不了文件"}))
            with contextlib.suppress(ConnectionError):
                await writer.drain()
            if stream is not None:
                await stream.close()
            return
        await asyncio.wait({stream.task})

    @staticmethod
    async def _begin(reader: Any) -> dict:
        kind, payload = await asyncio.wait_for(rh.read_frame(reader), 30)
        body = json.loads(payload)
        if kind != rh.BEGIN or not isinstance(body, dict):
            raise ConnectionError("expected what it is about")
        return body

    def busy(self) -> int:
        """Selections being pasted from this computer's shelf right now."""
        return sum(time.monotonic() - tree.used < 20 and bool(self.shelf.readings) for tree in self.shelf.trees.values())

    async def close(self) -> None:
        for task in (*(lending.task for lending in self.lending.values()), *self.past):
            task.cancel()
        await self.shelf.close()
