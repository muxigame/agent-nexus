"""The folder in which copied files of other computers lie: real paths, whose contents are fetched when a program reads
them (docs/design.md §22.6).

One :class:`Shelf` per computer. A :class:`Tree` on it is one copied selection and has a folder of its own; what is on
the system's clipboard is then an ordinary list of paths, and every program pastes them its own way. Three ways to serve
the folder, all with what the system brings along: Windows' Cloud Files (``clip_cloud.py``), FUSE on Linux
(``clip_fuse.py``), an NFS server on the loopback on macOS (``clip_nfs.py``).

This module has what the three share: the names, and reading ahead (a program reads its files one after the other and
each in small steps, and every step alone would wait for the way there and back).
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from .clip_source import BLOCK, Entry, Source, SourceError, distinct

log = logging.getLogger(__name__)
#: pieces read ahead of a program that reads straight on: 8 MB is 100 ms of 600 Mbit/s
AHEAD = 32
#: small files fetched ahead of the one a program is at
SMALL_AHEAD = 24
#: bytes kept of all files being read
KEEP = 64 * 1024 * 1024
#: a selection no longer on the clipboard stays this long after it was last read
LINGER_S = 600.0


class Node:
    """A file or folder on the shelf. ``rel``: its path in the source; ``name``: here, where a name may not be allowed."""
    __slots__ = ("id", "tree", "parent", "name", "rel", "dir", "size", "mtime", "mode", "children", "loading")

    def __init__(self, ident: int, tree: "Tree | None", parent: "Node | None", name: str, rel: list[str], entry: Entry):
        self.id, self.tree, self.parent, self.name, self.rel = ident, tree, parent, name, rel
        self.dir, self.size, self.mtime = entry.dir, entry.size, entry.mtime
        self.mode = 0o755 if entry.dir or entry.run else 0o644  # what a copy gets: the folder itself is read-only as a whole
        self.children: dict[str, Node] | None = None
        self.loading: asyncio.Task | None = None


class Tree:
    """One copied selection. ``device``: the computer it was copied on; ``paths``: its paths there, by name."""

    def __init__(self, source: Source, device: str, paths: dict[str, str]):
        self.id = secrets.token_hex(4)
        self.source, self.device, self.paths = source, device, paths
        self.root: Node = None  # type: ignore[assignment]
        self.used = time.monotonic()
        self.current = True
        #: other computers read it from here
        self.lent = 0


class Reading:
    """One file being read: the pieces around where the program is."""

    def __init__(self, node: Node):
        self.node = node
        self.blocks: dict[int, asyncio.Task] = {}
        self.front, self.window = -1, 1

    def fetch(self, index: int) -> asyncio.Task:
        task = self.blocks.get(index)
        if task is None or task.done() and (task.cancelled() or task.exception() is not None):
            size = min(BLOCK, self.node.size - index * BLOCK)
            task = self.blocks[index] = asyncio.create_task(self._fetch(index * BLOCK, size))
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return task

    async def _fetch(self, offset: int, size: int) -> bytes:
        data = await self.node.tree.source.read(self.node.rel, offset, size)
        if len(data) != size:
            raise SourceError("文件在复制期间被改动了")
        return data

    async def read(self, offset: int, length: int) -> bytes:
        end = min(offset + length, self.node.size)
        if offset >= end:
            return b""
        first, last = offset // BLOCK, (end - 1) // BLOCK
        # the system asks for several places at once, a little out of order: still straight on
        straight = first <= self.front + 1 + 8 and last >= self.front - 8
        self.window = min(self.window * 2, AHEAD) if straight and last > self.front else self.window if straight else 1
        self.front = max(self.front, last) if straight else last
        for index in range(first, min(last + self.window, (self.node.size - 1) // BLOCK) + 1):
            self.fetch(index)
        for index in [i for i in self.blocks if i < min(first, self.front - 8)]:
            self.drop(index)
        parts = [await self.blocks[index] if index in self.blocks else await self.fetch(index) for index in range(first, last + 1)]
        data = parts[0] if len(parts) == 1 else b"".join(parts)
        return data[offset - first * BLOCK:end - first * BLOCK]

    def drop(self, index: int) -> None:
        self.blocks.pop(index).cancel()

    def close(self) -> None:
        for index in list(self.blocks):
            self.drop(index)


_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?$")


def allowed(name: str, windows: bool) -> str:
    """``name`` as this system can write it."""
    if not windows:
        return name.replace("/", "_").replace("\0", "_") or "_"
    name = _BAD.sub("_", name).rstrip(". ") or "_"
    return f"_{name}" if _RESERVED.match(name) else name


class Shelf:
    def __init__(self, root: Path, *, backend: Any = None, windows: bool = sys.platform == "win32"):
        """``root``: a folder of this program's; ``backend``: a class of the three (tests)."""
        self.root = root
        #: whose programs read here, when that is not this process's account: (uid, gid), on Windows a name
        self.owner: Any = None
        self.served: Any = None
        self.known: set[str] = set()
        self.windows, self.fold = windows, windows or sys.platform == "darwin"
        self._make = backend or self._system
        self.backend: Any = None
        self.trees: dict[str, Tree] = {}
        self.nodes: dict[int, Node] = {}
        self.ids = itertools.count(1)
        self.top = self._node(None, None, "", [], Entry("", True, 0, time.time()))
        self.top.children = {}
        self.readings: dict[int, Reading] = {}
        self.lock = asyncio.Lock()
        self.sweeper: asyncio.Task | None = None

    @staticmethod
    def _system(shelf: "Shelf") -> Any:
        if sys.platform == "win32":
            from .clip_cloud import CloudFolder as Folder
        elif sys.platform == "darwin":
            from .clip_nfs import NfsFolder as Folder
        else:
            from .clip_fuse import FuseFolder as Folder
        return Folder(shelf)

    def _node(self, tree: Tree | None, parent: Node | None, name: str, rel: list[str], entry: Entry) -> Node:
        node = Node(next(self.ids), tree, parent, name, rel, entry)
        self.nodes[node.id] = node
        return node

    # -- selections
    async def put(self, source: Source, device: str, paths: dict[str, str]) -> tuple[Tree, list[str]]:
        """A selection on the shelf, and the paths for the clipboard. Those before it stay while they are read."""
        tree = Tree(source, device, paths)
        tree.root = self._node(tree, self.top, tree.id, [], Entry(tree.id, True, 0, time.time()))
        try:
            return tree, await self._place(tree)
        except BaseException:
            self.trees.pop(tree.id, None)
            self.top.children.pop(tree.id, None)
            self._forget(tree.root)
            await source.close()
            raise

    async def _place(self, tree: Tree) -> list[str]:
        tops = await self.list(tree.root)
        if not tops:
            raise SourceError("复制的文件已经不在了")
        async with self.lock:
            if self.backend is not None and self.served != self.owner:  # somebody else is at the screen now
                await self._stop()
            if self.backend is None:
                backend = self._make(self)
                #: the folder as a program may spell it. Looked up before it is served: the system asks this very loop
                self.known = {os.path.normcase(str(backend.base)), os.path.normcase(os.path.realpath(backend.base))}
                await backend.start()
                self.backend, self.served = backend, self.owner
            for other in self.trees.values():
                other.current = False
            self.trees[tree.id] = tree
            self.top.children[tree.id] = tree.root
            await self.backend.added(tree)
        if self.sweeper is None or self.sweeper.done():
            self.sweeper = asyncio.create_task(self._sweep())
        return [os.path.join(str(self.backend.base), tree.id, node.name) for node in tops]

    def find(self, paths: list[str]) -> tuple[Tree, list[str]] | None:
        """The selection that ``paths`` (from the clipboard) are of, and the names of what was taken of it."""
        if self.backend is None or not paths:
            return None
        names, found = [], None
        for path in paths:
            head, name = os.path.split(os.path.normpath(path))
            folder, ident = os.path.split(head)
            tree = self.trees.get(ident)
            if tree is None or os.path.normcase(folder) not in self.known or found not in (None, tree):
                return None
            node = (tree.root.children or {}).get(name)
            if node is None:
                return None
            found = tree
            names.append(node.rel[0])
        return found, names

    async def _sweep(self) -> None:
        while self.trees:
            await asyncio.sleep(5)
            now = time.monotonic()
            if self.readings and now - max(tree.used for tree in self.trees.values()) > 20:
                self._release(0)
            for tree in list(self.trees.values()):
                if not tree.current and not tree.lent and now - tree.used > LINGER_S:
                    await self.remove(tree)

    async def remove(self, tree: Tree) -> None:
        async with self.lock:
            await self._drop(tree)
            if not self.trees:
                await self._stop()

    async def _drop(self, tree: Tree) -> None:
        if self.trees.pop(tree.id, None) is None:
            return
        self.top.children.pop(tree.id, None)
        with contextlib.suppress(Exception):
            await self.backend.dropped(tree)
        self._forget(tree.root)
        await tree.source.close()

    async def _stop(self) -> None:
        for tree in list(self.trees.values()):
            await self._drop(tree)
        backend, self.backend = self.backend, None
        if backend is not None:
            await backend.stop()

    def _forget(self, node: Node) -> None:
        for child in (node.children or {}).values():
            self._forget(child)
        self.nodes.pop(node.id, None)
        reading = self.readings.pop(node.id, None)
        if reading is not None:
            reading.close()

    async def close(self) -> None:
        for tree in list(self.trees.values()):
            await self.remove(tree)
        if self.sweeper is not None:
            self.sweeper.cancel()

    # -- what a system asks for
    async def list(self, node: Node) -> list[Node]:
        if node.children is None:
            if node.loading is None or node.loading.done():
                node.loading = asyncio.create_task(self._load(node))
            await asyncio.shield(node.loading)
        return list(node.children.values())

    async def _load(self, node: Node) -> None:
        node.tree.used = time.monotonic()
        taken: set[str] = set()
        children: dict[str, Node] = {}
        for entry in await node.tree.source.list(node.rel):
            name = distinct(allowed(entry.name, self.windows), taken, fold=self.fold)
            taken.add(name.casefold() if self.fold else name)
            children[name] = self._node(node.tree, node, name, [*node.rel, entry.name], entry)
        node.children = children

    async def lookup(self, node: Node, name: str) -> Node | None:
        await self.list(node)
        return node.children.get(name)

    async def read(self, node: Node, offset: int, length: int) -> bytes:
        node.tree.used = time.monotonic()
        reading = self.readings.pop(node.id, None)
        if reading is None:
            reading = Reading(node)
            if node.size <= BLOCK:
                self._small(node)
        self.readings[node.id] = reading  # the last used at the end
        self._release(KEEP, node.id)
        return await reading.read(offset, length)

    def _small(self, node: Node) -> None:
        """Many small files: those behind this one are on their way before the program opens them."""
        siblings = iter((node.parent.children or {}).values())
        for other in siblings:
            if other is node:
                break
        for other in itertools.islice((n for n in siblings if not n.dir), SMALL_AHEAD):
            if 0 < other.size <= BLOCK and other.id not in self.readings:
                reading = self.readings[other.id] = Reading(other)
                reading.fetch(0)

    def _release(self, keep: int, but: int = 0) -> None:
        held = sum(min(len(r.blocks) * BLOCK, r.node.size) for r in self.readings.values())
        for ident in list(self.readings):
            if held <= keep:
                return
            if ident != but:
                reading = self.readings.pop(ident)
                held -= min(len(reading.blocks) * BLOCK, reading.node.size)
                reading.close()
