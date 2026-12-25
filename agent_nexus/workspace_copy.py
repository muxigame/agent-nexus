"""Destination half of a Gateway MCP copy; never uses the human files uploader."""
from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import os
import secrets
import stat
import sys
import time
from pathlib import Path

from .file_share import CHUNK, STAT_LIMIT, invalid_name
from .storage_policy import (
    StorageError, _canonical_inside, _identity, _inside, _local_path,
    _PosixFile, _private_name, _reparse, _scope_target, _WindowsFile, _workspace_dirs,
)

MAX_PARTS = 8
PART_IDLE = 180
PART_PREFIX = ".anx-owned-copy-"


def _windows_create(path):
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w
    api = c.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    api.CreateFileW.restype = w.HANDLE
    api.CloseHandle.argtypes = (w.HANDLE,)
    handle = api.CreateFileW(str(path), 0xC0010000, 1, None, 1, 0x00200000, None)
    if handle is None or handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise


def _windows_finish(fd, target=None, *, overwrite=False):
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w
    api = c.WinDLL("kernel32", use_last_error=True)
    api.SetFileInformationByHandle.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    api.SetFileInformationByHandle.restype = w.BOOL
    if target is None:
        data = w.BOOL(True)
        code, ptr, size = 4, c.byref(data), c.sizeof(data)  # FileDispositionInfo
    else:
        class Rename(c.Structure):
            _fields_ = [("replace", w.BOOL), ("root", w.HANDLE), ("length", w.DWORD), ("name", w.WCHAR)]
        encoded = str(target).encode("utf-16le")
        size = max(c.sizeof(Rename), Rename.name.offset + len(encoded) + 2)
        data = c.create_string_buffer(size)
        header = Rename.from_buffer(data)
        header.replace = overwrite
        header.length = len(encoded)
        c.memmove(c.addressof(data) + Rename.name.offset, encoded, len(encoded))
        code, ptr = 3, c.byref(data)  # FileRenameInfo
    if not api.SetFileInformationByHandle(msvcrt.get_osfhandle(fd), code, ptr, size):
        raise c.WinError(c.get_last_error())


def _windows_mtime(fd, ns):
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w
    ticks = ns // 100 + 116444736000000000
    if not 0 <= ticks < 1 << 64:
        return
    times = w.FILETIME(ticks & 0xffffffff, ticks >> 32)
    api = c.WinDLL("kernel32", use_last_error=True)
    api.SetFileTime.argtypes = (w.HANDLE, c.c_void_p, c.c_void_p, c.POINTER(w.FILETIME))
    api.SetFileTime(msvcrt.get_osfhandle(fd), None, None, c.byref(times))


def _opener():
    return _WindowsFile if os.name == "nt" else _PosixFile


def _relpath(base, rel, lease, deny):
    if (not isinstance(rel, list) or len(rel) > 120
            or any(invalid_name(item) or _private_name(item) for item in rel)):
        raise StorageError("复制路径包含不安全的文件名")
    roots = tuple(Path(path) for path in (lease.workdir, lease.cache_dir))
    start = _local_path(base, cwd=roots[0])
    path = _scope_target(str(start.joinpath(*rel)), roots, roots[0], deny)
    root = max((item for item in roots if _inside(path, item)), key=lambda item: len(item.parts))
    if root == roots[0] and _inside(path, roots[1]):
        root = roots[1]
    return root, path


def _check(root, pinned, lease):
    if not stat.S_ISDIR(pinned.info.st_mode) or _identity(pinned.info) != lease.identities[str(root)]:
        raise StorageError("工作区目录的实体已改变")


def _canonical(path, root):
    if os.name == "nt" and not _canonical_inside(path.resolve(strict=True), root):
        raise StorageError("真实路径不在此复制工作区")


def _entry(path, parent):
    if os.name == "nt":
        return path.lstat()
    return os.stat(path.name, dir_fd=parent.fd, follow_symlinks=False)


def _facts(path, parent):
    info = _entry(path, parent)
    is_dir = stat.S_ISDIR(info.st_mode)
    link = _reparse(info) or not (is_dir or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return {"exists": True, "dir": is_dir, "link": link,
            "size": 0 if is_dir else info.st_size, "mtime_ns": info.st_mtime_ns}


class Part:
    def __init__(self, root, path, lease, *, size, overwrite, mtime, mode):
        self.root, self.path, self.lease = root, path, lease
        self.size, self.overwrite, self.mtime, self.mode = size, overwrite, mtime, mode
        self.name = PART_PREFIX + secrets.token_hex(16)
        self.fd = None
        self.identity = None
        self.done = False
        self.written = 0
        self.hash = hashlib.sha256()
        self.touched = time.monotonic()
        self.stack = contextlib.ExitStack()
        try:
            opener = _opener()
            anchor = self.stack.enter_context(opener(root))
            _check(root, anchor, lease)
            self.parent = self.stack.enter_context(opener(path.parent, anchor))
            if not stat.S_ISDIR(self.parent.info.st_mode):
                raise StorageError("目标父路径不是文件夹")
            _canonical(path.parent, root)
            self.accept_target(self.parent)
            if os.name == "nt":
                self.fd = _windows_create(path.parent / self.name)
            else:
                self.fd = os.open(self.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                                  dir_fd=self.parent.fd)
            self.identity = _identity(os.fstat(self.fd))
        except BaseException:
            self.close()
            raise

    def accept_target(self, parent):
        try:
            facts = _facts(self.path, parent)
        except FileNotFoundError:
            return
        if facts["link"] or facts["dir"] or not self.overwrite:
            raise StorageError("目标已存在或是链接／特殊文件，未覆盖")

    @contextlib.contextmanager
    def verified_parent(self):
        opener = _opener()
        with opener(self.root) as anchor:
            _check(self.root, anchor, self.lease)
            with opener(self.path.parent, anchor) as current:
                _canonical(self.path.parent, self.root)
                if _identity(current.info) != _identity(self.parent.info):
                    raise StorageError("复制目标的父目录已改变")
                stage = _entry(self.path.parent / self.name, current)
                if _reparse(stage) or stage.st_nlink != 1 or _identity(stage) != self.identity:
                    raise StorageError("复制暂存文件的实体已改变")
                yield current

    def write(self, offset, encoded):
        if type(offset) is not int or offset != self.written:
            raise StorageError("数据偏移不匹配")
        if not isinstance(encoded, str) or len(encoded) > ((CHUNK + 2) // 3) * 4:
            raise StorageError("数据块过大")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise StorageError("数据块格式无效") from exc
        if len(data) > CHUNK or self.written + len(data) > self.size:
            raise StorageError("复制大小超过原文件")
        with self.verified_parent():
            remaining = memoryview(data)
            while remaining:
                remaining = remaining[os.write(self.fd, remaining):]
        self.hash.update(data)
        self.written += len(data)
        self.touched = time.monotonic()
        return {"written": self.written}

    def finish(self, expected):
        if self.written != self.size or self.hash.hexdigest() != expected:
            raise StorageError("复制数据长度或校验值不匹配")
        with self.verified_parent() as current:
            self.accept_target(current)
            os.fsync(self.fd)
            if os.name == "nt":
                if self.mtime is not None:
                    _windows_mtime(self.fd, self.mtime)
                _windows_finish(self.fd, self.path, overwrite=self.overwrite)
            else:
                if self.mode is not None:
                    os.fchmod(self.fd, 0o600 | (self.mode & 0o100))
                if self.mtime is not None:
                    with contextlib.suppress(OSError, ValueError, OverflowError):
                        os.utime(self.fd, ns=(self.mtime, self.mtime))
                if self.overwrite:
                    os.replace(self.name, self.path.name, src_dir_fd=current.fd, dst_dir_fd=current.fd)
                else:
                    os.link(self.name, self.path.name, src_dir_fd=current.fd, dst_dir_fd=current.fd,
                            follow_symlinks=False)
                    os.unlink(self.name, dir_fd=current.fd)
            self.done = True
        return {"path": str(self.path), "size": self.size, "checked": True, "sha256": expected}

    def close(self):
        try:
            if self.fd is not None:
                if not self.done:
                    with contextlib.suppress(OSError):
                        if os.name == "nt":
                            _windows_finish(self.fd)
                        elif _identity(os.stat(self.name, dir_fd=self.parent.fd, follow_symlinks=False)) == self.identity:
                            os.unlink(self.name, dir_fd=self.parent.fd)
                with contextlib.suppress(OSError):
                    os.close(self.fd)
                self.fd = None
        finally:
            self.stack.close()


class Receiver:
    def __init__(self):
        self.parts = {}

    def discard(self, upload_id):
        row = self.parts.pop(upload_id, None)
        if row:
            row[1].close()

    def sweep(self, active):
        cutoff = time.monotonic() - PART_IDLE
        for key, (token, part) in list(self.parts.items()):
            if token not in active or part.touched < cutoff:
                self.discard(key)

    def data(self, op, params, token):
        upload_id = params.get("id")
        row = self.parts.get(upload_id) if isinstance(upload_id, str) else None
        if not row or row[0] != token:
            if op == "abort":
                return {"ok": True}
            raise StorageError("复制暂存会话已失效")
        try:
            if op == "write":
                return row[1].write(params.get("offset"), params.get("data"))
            if op == "end":
                return row[1].finish(params.get("sha256"))
            return {"ok": True}
        except BaseException:
            self.discard(upload_id)
            raise
        finally:
            if op != "write":
                self.discard(upload_id)

    def metadata(self, op, params, token, lease, deny):
        base = params.get("base")
        if op == "begin":
            size, mtime, mode = (params.get(key) for key in ("size", "mtime_ns", "mode"))
            if (type(size) is not int or not 0 <= size < 1 << 63 or
                    mtime is not None and type(mtime) is not int or mode is not None and type(mode) is not int):
                raise StorageError("文件大小或属性无效")
            if params.get("on_exists") not in ("overwrite", "error") or params.get("resume"):
                raise StorageError("不允许自动改名或沿用未经授权的旧暂存")
            if len(self.parts) >= MAX_PARTS:
                raise StorageError("并行复制任务太多")
            root, path = _relpath(base, params.get("rel", []), lease, deny)
            if path == root:
                raise StorageError("不能覆盖工作区文件夹本身")
            self.mkdir(root, path.parent, lease)
            upload_id = secrets.token_urlsafe(18)
            self.parts[upload_id] = (token, Part(root, path, lease, size=size,
                                      overwrite=params["on_exists"] == "overwrite", mtime=mtime, mode=mode))
            return {"id": upload_id, "have": 0}
        rels = params.get("rels")
        if not isinstance(rels, list) or len(rels) > STAT_LIMIT:
            raise StorageError("复制文件列表大小无效")
        items = []
        for rel in rels:
            root, path = _relpath(base, rel, lease, deny)
            if op == "mkdirs":
                self.mkdir(root, path, lease)
                continue
            try:
                if path == root:
                    with _opener()(root) as anchor:
                        _check(root, anchor, lease)
                        items.append({"exists": True, "dir": True})
                else:
                    with _opener()(root) as anchor:
                        _check(root, anchor, lease)
                        with _opener()(path.parent, anchor) as parent:
                            _canonical(path.parent, root)
                            items.append(_facts(path, parent))
            except FileNotFoundError:
                items.append({"exists": False})
        return {"made": len(rels)} if op == "mkdirs" else {
            "items": items, "free": None, "base": str(_relpath(base, [], lease, deny)[1]),
            "platform": sys.platform, "sep": os.sep,
        }

    @staticmethod
    def mkdir(root, path, lease):
        _workspace_dirs(root, path.relative_to(root).parts, lease.identities[str(root)])
        _canonical(path, root)
