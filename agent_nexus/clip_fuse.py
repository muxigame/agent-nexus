"""The clipboard's folder on Linux: a FUSE file system of our own, spoken straight over ``/dev/fuse``.

A person's program mounts it with ``fusermount3`` (part of every desktop: the file manager's own mounts use it), a root
service with ``mount(2)`` for the login at the screen: nobody else, not even root, can look into it then. Read-only; what
it has is ``clip_shelf.py``'s. The messages are those of ``linux/fuse.h``, version 7.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import logging
import os
import shutil
import socket
import struct
import subprocess
from typing import Any

log = logging.getLogger(__name__)
_IN = struct.Struct("<IIQQIIII")
_ATTR = struct.Struct("<6Q10I")
READ_MAX = 1024 * 1024
#: names and facts never change once they were asked for
VALID_S = 86400
_ASYNC_READ, _READDIRPLUS, _READDIRPLUS_AUTO, _PARALLEL_DIROPS, _MAX_PAGES = 1, 1 << 13, 1 << 14, 1 << 18, 1 << 22
LOOKUP, FORGET, GETATTR, OPEN, READ, STATFS, RELEASE, FLUSH, INIT, OPENDIR, READDIR, RELEASEDIR, ACCESS, INTERRUPT, DESTROY, \
    BATCH_FORGET, READDIRPLUS = 1, 2, 3, 14, 15, 17, 18, 25, 26, 27, 28, 29, 34, 36, 38, 42, 44
#: requests that would change something
_CHANGES = {4, 6, 8, 9, 10, 11, 12, 13, 16, 21, 24, 35, 43, 45}


class FuseFolder:
    def __init__(self, shelf: Any):
        self.shelf = shelf
        self.base = shelf.root / "clip"
        self.uid, self.gid = shelf.owner or (os.getuid(), os.getgid())
        self.fd = -1
        self.tasks: set[asyncio.Task] = set()

    # -- mounting
    async def start(self) -> None:
        self.fd = await asyncio.to_thread(self._mount)
        os.set_blocking(self.fd, False)
        asyncio.get_running_loop().add_reader(self.fd, self._readable)

    def _mount(self) -> int:
        self._unmount()  # what a killed process left
        os.makedirs(self.base, 0o755, exist_ok=True)
        if os.geteuid() == 0:
            fd = os.open("/dev/fuse", os.O_RDWR | os.O_CLOEXEC)
            data = f"fd={fd},rootmode=40000,user_id={self.uid},group_id={self.gid}".encode()
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.mount(b"agent-nexus", os.fsencode(self.base), b"fuse.agent-nexus", 1 | 2 | 4, data):  # ro, nosuid, nodev
                code = ctypes.get_errno()
                os.close(fd)
                raise OSError(code, f"mount: {os.strerror(code)}")
            return fd
        tool = shutil.which("fusermount3") or shutil.which("fusermount")
        if tool is None:
            raise OSError("fusermount3 is not installed")
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with ours, theirs:
            done = subprocess.run([tool, "-o", "ro,nosuid,nodev,fsname=agent-nexus,subtype=agent-nexus", "--", str(self.base)],
                                  env={**os.environ, "_FUSE_COMMFD": str(theirs.fileno())}, pass_fds=(theirs.fileno(),),
                                  capture_output=True, text=True, timeout=30)
            if done.returncode:
                raise OSError(f"fusermount: {done.stderr.strip() or done.returncode}")
            ours.settimeout(10)
            _data, fds, _flags, _address = socket.recv_fds(ours, 1, 1)
        if not fds:
            raise OSError("fusermount gave no descriptor")
        return fds[0]

    def _unmount(self) -> None:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
            if not any(line.split(" ")[4] == str(self.base) for line in mounts):
                return
        if os.geteuid() == 0:
            ctypes.CDLL(None).umount2(os.fsencode(self.base), 2)  # MNT_DETACH: a program may still be in it
        else:
            tool = shutil.which("fusermount3") or shutil.which("fusermount")
            subprocess.run([tool, "-u", "-z", "--", str(self.base)], capture_output=True, timeout=30)

    async def added(self, tree: Any) -> None:
        pass

    async def dropped(self, tree: Any) -> None:
        pass

    async def stop(self) -> None:
        await asyncio.to_thread(self._unmount)
        self._gone()

    def _gone(self) -> None:
        if self.fd >= 0:
            asyncio.get_running_loop().remove_reader(self.fd)
            os.close(self.fd)
            self.fd = -1

    # -- requests
    def _readable(self) -> None:
        try:
            request = os.read(self.fd, READ_MAX + 65536)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.EINTR):  # ENODEV: unmounted
                self._gone()
            return
        task = asyncio.ensure_future(self._answer(request))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())

    async def _answer(self, request: bytes) -> None:
        _size, op, unique, ident, *_rest = _IN.unpack_from(request)
        if op in (FORGET, BATCH_FORGET, INTERRUPT):
            return
        try:
            body = await self._do(op, ident, request[_IN.size:])
            code = 0
        except OSError as exc:
            body, code = b"", exc.errno or errno.EIO
            if code == errno.EIO:
                log.info("clipboard folder: cannot be read (%s)", exc)
        if self.fd >= 0:
            with contextlib.suppress(OSError):  # the program gave up meanwhile
                os.write(self.fd, struct.pack("<IiQ", 16 + len(body), -code, unique) + body)

    def _attr(self, node: Any) -> bytes:
        seconds, nanos = max(0, int(node.mtime)), int(node.mtime % 1 * 1e9) if node.mtime > 0 else 0
        return _ATTR.pack(self._ident(node), node.size, (node.size + 511) // 512, seconds, seconds, seconds, nanos, nanos, nanos,
                          (0o40000 if node.dir else 0o100000) | node.mode, 1, self.uid, self.gid, 0, 4096, 0)

    def _ident(self, node: Any) -> int:
        return 1 if node is self.shelf.top else node.id + 1

    def _entry(self, node: Any) -> bytes:
        valid = 0 if node.parent is self.shelf.top else VALID_S
        return struct.pack("<4Q2I", self._ident(node), 0, valid, valid, 0, 0) + self._attr(node)

    async def _do(self, op: int, ident: int, body: bytes) -> bytes:
        if op == INIT:
            _major, _minor, ahead, flags = struct.unpack_from("<4I", body)
            flags &= _ASYNC_READ | _READDIRPLUS | _READDIRPLUS_AUTO | _PARALLEL_DIROPS | _MAX_PAGES
            return struct.pack("<4I2H2I2HI28x", 7, 31, ahead, flags, 64, 48, 65536, 1, READ_MAX // 4096, 0, 0)
        if op == DESTROY:
            return b""
        if op == STATFS:
            return struct.pack("<5Q4I24x", 0, 0, 0, 0, 0, 4096, 255, 4096, 0)
        if op in _CHANGES:
            raise OSError(errno.EROFS, "read-only")
        node = self.shelf.top if ident == 1 else self.shelf.nodes.get(ident - 1)
        if node is None:
            raise OSError(errno.ESTALE, "gone")
        if op == LOOKUP:
            found = await self.shelf.lookup(node, os.fsdecode(body.rstrip(b"\0"))) if node.dir else None
            if found is None:
                raise OSError(errno.ENOENT, "no such file")
            return self._entry(found)
        if op == GETATTR:
            return struct.pack("<QII", VALID_S, 0, 0) + self._attr(node)
        if op in (OPEN, OPENDIR):
            return struct.pack("<QII", 0, 2, 0)  # what the system has of it is still good
        if op == READ:
            _handle, offset, size = struct.unpack_from("<QQI", body)
            return await self.shelf.read(node, offset, size)
        if op in (READDIR, READDIRPLUS):
            _handle, offset, size = struct.unpack_from("<QQI", body)
            return await self._entries(node, offset, size, plus=op == READDIRPLUS)
        if op in (RELEASE, RELEASEDIR, FLUSH, ACCESS):
            return b""
        raise OSError(errno.ENOSYS, "not supported")

    async def _entries(self, node: Any, offset: int, room: int, plus: bool) -> bytes:
        every = [(".", node), ("..", node.parent or node), *((child.name, child) for child in await self.shelf.list(node))]
        out, size = [], 0
        for at, (name, child) in enumerate(every[offset:], offset + 1):
            raw = os.fsencode(name)
            entry = struct.pack("<QQII", self._ident(child), at, len(raw), 4 if child.dir else 8) + raw + b"\0" * (-len(raw) % 8)
            if plus:
                entry = (self._entry(child) if at > 2 else b"\0" * 128) + entry
            if size + len(entry) > room:
                break
            out.append(entry)
            size += len(entry)
        return b"".join(out)
