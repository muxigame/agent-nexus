"""The clipboard's folder on macOS: an NFS version 3 server on the loopback, which the system mounts for the person who
runs this program (no administrator, no extension to install).

Read-only and only for our own mount: the server hands out the folder's handle once, and handles carry a random part.
What it has is ``clip_shelf.py``'s; the calls are RFC 1813 (NFS, MOUNT) over RFC 5531 (RPC).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import struct
import subprocess
from typing import Any

log = logging.getLogger(__name__)
MOUNT_PROG, NFS_PROG = 100005, 100003
READ_MAX = 256 * 1024
OK, NOENT, EIO, NOTDIR, ISDIR, ROFS, STALE, NOTSUPP = 0, 2, 5, 20, 21, 30, 70, 10004
#: calls that only answer how things are; every other one would change something
_ASKS = {0, 1, 3, 4, 5, 6, 16, 17, 18, 19, 20}


def _opaque(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data + b"\0" * (-len(data) % 4)


class _Args:
    def __init__(self, data: bytes, at: int = 0):
        self.data, self.at = data, at

    def u32(self) -> int:
        self.at += 4
        return struct.unpack_from(">I", self.data, self.at - 4)[0]

    def u64(self) -> int:
        self.at += 8
        return struct.unpack_from(">Q", self.data, self.at - 8)[0]

    def opaque(self) -> bytes:
        size = self.u32()
        data = self.data[self.at:self.at + size]
        self.at += size + -size % 4
        return data


class NfsFolder:
    def __init__(self, shelf: Any):
        self.shelf = shelf
        self.base = shelf.root / "clip"
        self.server: asyncio.AbstractServer | None = None
        self.secret = secrets.token_bytes(16)
        self.name = "/" + secrets.token_hex(16)
        self.given = False

    # -- mounting
    async def start(self) -> None:
        await asyncio.to_thread(self._unmount)  # what a killed process left
        await asyncio.to_thread(os.makedirs, self.base, 0o700, True)
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=1024 * 1024)
        port = self.server.sockets[0].getsockname()[1]
        options = f"vers=3,tcp,port={port},mountport={port},rdonly,soft,intr,nolocks,noresvport,nobrowse,noquota,mutejukebox," \
                  f"timeo=300,retrans=2,deadtimeout=60,rsize={READ_MAX},readahead=16,actimeo=3600"
        done = await asyncio.to_thread(subprocess.run, ["/sbin/mount_nfs", "-o", options, f"localhost:{self.name}", str(self.base)],
                                       capture_output=True, text=True, timeout=30)
        if done.returncode:
            self.server.close()
            raise OSError(f"mount_nfs: {done.stderr.strip() or done.returncode}")

    async def added(self, tree: Any) -> None:
        pass

    async def dropped(self, tree: Any) -> None:
        pass

    async def stop(self) -> None:
        await asyncio.to_thread(self._unmount)
        if self.server is not None:
            self.server.close()

    def _unmount(self) -> None:
        if os.path.ismount(self.base):
            subprocess.run(["/sbin/umount", "-f", str(self.base)], capture_output=True, timeout=30)

    # -- RPC
    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks: set[asyncio.Task] = set()
        try:
            while True:
                call, last = b"", False
                while not last:
                    head = struct.unpack(">I", await reader.readexactly(4))[0]
                    last, size = bool(head >> 31), head & 0x7FFFFFFF
                    if len(call) + size > 1024 * 1024:
                        return
                    call += await reader.readexactly(size)
                task = asyncio.create_task(self._call(call, writer))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                task.add_done_callback(lambda done: done.cancelled() or done.exception())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            writer.close()

    async def _call(self, call: bytes, writer: asyncio.StreamWriter) -> None:
        args = _Args(call)
        xid, kind, _rpc, program, version, proc = (args.u32() for _ in range(6))
        for _ in range(2):  # who asks: only this computer's own system knows a handle
            args.u32()
            args.opaque()
        state, body = 0, b""
        if kind != 0:
            return
        try:
            if version != 3 or program not in (MOUNT_PROG, NFS_PROG):
                state = 1
            elif program == MOUNT_PROG:
                body = self._mount(proc, args)
            else:
                body = await self._nfs(proc, args)
        except (struct.error, UnicodeDecodeError):
            state = 4  # garbage arguments
        reply = struct.pack(">6I", xid, 1, 0, 0, 0, state) + body
        writer.write(struct.pack(">I", 0x80000000 | len(reply)) + reply)
        with contextlib.suppress(ConnectionError):
            await writer.drain()

    def _mount(self, proc: int, args: _Args) -> bytes:
        if proc != 1:
            return struct.pack(">I", 0) if proc in (2, 5) else b""
        if self.given or args.opaque().decode() != self.name:
            return struct.pack(">I", 13)
        self.given = True
        return struct.pack(">I", OK) + _opaque(self._handle(self.shelf.top)) + struct.pack(">II", 1, 1)

    # -- NFS
    def _handle(self, node: Any) -> bytes:
        return struct.pack(">Q", node.id) + self.secret

    def _node(self, args: _Args) -> Any:
        handle = args.opaque()
        return self.shelf.nodes.get(struct.unpack_from(">Q", handle)[0]) if len(handle) == 24 and handle[8:] == self.secret else None

    @staticmethod
    def _facts(node: Any) -> bytes:
        size = 512 if node.dir else node.size
        seconds = max(0, min(int(node.mtime), 0xFFFFFFFF))
        nanos = int(node.mtime % 1 * 1e9) if node.mtime > 0 else 0
        return struct.pack(">5I6Q6I", 2 if node.dir else 1, node.mode, 1, os.getuid(), os.getgid(), size, size, 0,
                           0x636C6970, node.id, (seconds << 32) | nanos, seconds, nanos, seconds, nanos, 0, 0)[:84]

    def _post(self, node: Any) -> bytes:
        return struct.pack(">I", 1) + self._facts(node)

    async def _nfs(self, proc: int, args: _Args) -> bytes:
        if proc == 0:
            return b""
        if proc not in _ASKS:
            return struct.pack(">I", ROFS) + b"\0" * 16
        node = self._node(args)
        if node is None:
            return struct.pack(">I", STALE) + b"\0" * 4 * (proc != 1)
        try:
            return await self._asked(proc, node, args)
        except (OSError, asyncio.TimeoutError) as exc:
            log.info("clipboard folder: %s cannot be read (%s)", node.name, exc)
            return struct.pack(">I", EIO) + self._post(node)

    async def _asked(self, proc: int, node: Any, args: _Args) -> bytes:
        ok = struct.pack(">I", OK)
        if proc == 1:
            return ok + self._facts(node)
        if proc == 3:
            found = await self._lookup(node, args.opaque().decode("utf-8", "surrogateescape"))
            if found is None:
                return struct.pack(">I", NOENT) + self._post(node)
            return ok + _opaque(self._handle(found)) + self._post(found) + self._post(node)
        if proc == 4:
            return ok + self._post(node) + struct.pack(">I", args.u32() & (0x01 | 0x02 | 0x20))
        if proc == 5:
            return struct.pack(">I", NOTSUPP) + self._post(node)
        if proc == 6:
            if node.dir:
                return struct.pack(">I", ISDIR) + self._post(node)
            offset, count = args.u64(), min(args.u32(), READ_MAX)
            data = await self.shelf.read(node, offset, count)
            return ok + self._post(node) + struct.pack(">II", len(data), offset + len(data) >= node.size) + _opaque(data)
        if proc in (16, 17):
            return await self._entries(node, args, plus=proc == 17)
        if proc == 18:
            return ok + self._post(node) + struct.pack(">6QI", 1 << 50, 0, 0, 1 << 32, 0, 0, 3600)
        if proc == 19:
            return ok + self._post(node) + struct.pack(">7IQ3I", READ_MAX, READ_MAX, 4096, READ_MAX, READ_MAX, 4096, 65536, 1 << 62, 0, 1, 0x18)
        return ok + self._post(node) + struct.pack(">6I", 1, 255, 1, 1, 0, 1)

    async def _lookup(self, node: Any, name: str) -> Any:
        if name == ".":
            return node
        if name == "..":
            return node.parent or node
        return await self.shelf.lookup(node, name) if node.dir else None

    async def _entries(self, node: Any, args: _Args, plus: bool) -> bytes:
        if not node.dir:
            return struct.pack(">I", NOTDIR) + self._post(node)
        cookie, _verifier = args.u64(), args.u64()
        if plus:
            args.u32()
        room = min(args.u32(), 256 * 1024) - 256
        every = [(".", node), ("..", node.parent or node), *((child.name, child) for child in await self.shelf.list(node))]
        out = [struct.pack(">I", OK) + self._post(node) + b"\0" * 8]
        size, at = len(out[0]), cookie
        for name, child in every[cookie:]:
            at += 1
            entry = struct.pack(">IQ", 1, child.id) + _opaque(name.encode("utf-8", "surrogateescape")) + struct.pack(">Q", at)
            if plus:
                entry += self._post(child) + struct.pack(">I", 1) + _opaque(self._handle(child))
            if size + len(entry) > room:
                return b"".join(out) + struct.pack(">II", 0, 0)
            out.append(entry)
            size += len(entry)
        return b"".join(out) + struct.pack(">II", 0, 1)
