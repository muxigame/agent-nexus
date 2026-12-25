"""Local device storage settings and scoped filesystem policy.

Configuration is a per-Manager boot snapshot. The settings endpoint saves
the next snapshot but never claims to have constrained an already-running
external process or to have changed an OS user's filesystem privileges.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

KEYS = ("work_directory", "cache_directory")
CUSTOM_PREFIX = ".anx-session-cache-"
WRITE_LOCK = threading.RLock()
DENIED = "访问范围由本机存储设置约束；这个工具目前没有可验证的目录隔离"


class StorageError(ValueError):
    pass


def _reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _local_path(text, *, cwd=None):
    if not isinstance(text, str) or not text or "\0" in text or len(text) > 4096:
        raise StorageError("目录必须是有效的本机路径")
    if os.name == "nt":
        # Deny UNC/device namespaces, rooted current-drive and drive-relative
        # paths, alternate data streams, DOS normalization aliases and devices.
        if text.startswith(("//", "\\\\")):
            raise StorageError("受限存储仅支持本机文件系统")
        path = Path(text)
        if path.anchor and not re.fullmatch(r"[A-Za-z]:[\\/]", path.anchor):
            raise StorageError("必须指定完整的本机盘符和目录")
        for part in path.parts[bool(path.anchor):]:
            if part in (".", "..") or part.endswith((".", " ")) or ":" in part or Path(part).is_reserved():
                raise StorageError("不支持路径穿越、Windows 设备名或备用数据流")
    else:
        if text.startswith("//"):
            raise StorageError("受限存储仅支持明确的本机文件路径")
        path = Path(text)
        if ".." in path.parts:
            raise StorageError("不允许路径穿越")
    if not path.is_absolute():
        if cwd is None or path.anchor:
            raise StorageError("请输入本机绝对目录")
        path = cwd / path
    return path


def _check_plain_path(path, *, directory=False):
    """Refuse any symlink/junction/reparse ancestor before canonicalization."""
    for part in (*reversed(path.parents), path):
        # POSIX / and Windows drive root are checked as well.
        info = part.lstat()
        if _reparse(info) or (part != path and not stat.S_ISDIR(info.st_mode)):
            raise StorageError("路径包含符号链接、联接点或不安全的父目录")
        if directory and part == path and not stat.S_ISDIR(info.st_mode):
            raise StorageError("请选择已存在的本机目录")
    return path.resolve(strict=True)


def directory_value(value):
    if not isinstance(value, str):
        raise StorageError("目录设置必须是文字，清空请使用空字符串")
    value = value.strip()
    if not value:
        return ""
    try:
        return str(_check_plain_path(_local_path(value), directory=True))
    except OSError as exc:
        raise StorageError("无法访问这个目录，请检查路径及权限") from exc


def _inside(target, base):
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def _canonical_inside(target, base):
    # Path's Windows comparisons ignore case, even on case-sensitive NTFS
    # directories. Inputs here already have their actual spelling resolved.
    return (_inside(target, base) and
            (os.name != "nt" or target.parts[1:len(base.parts)] == base.parts[1:]))


@dataclass(frozen=True)
class Settings:
    work_directory: str = ""
    cache_directory: str = ""
    invalid: bool = False
    identities: tuple = (None, None)

    @property
    def restricted(self):
        return self.invalid or bool(self.work_directory)

    def public(self):
        return {key: getattr(self, key) for key in KEYS}


class Storage:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / ".anx" / "storage.json"
        self.lock = threading.Lock()
        self.active = self._load()
        self.work_identity, self.cache_identity = self.active.identities

    def _load(self):
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                raw = handle.read(16385)
            if len(raw) > 16384:
                raise StorageError("保存的存储配置过大")
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("version") != 1:
                raise StorageError("无法识别保存的存储配置")
            result = self._validate({key: data.get(key, "") for key in KEYS})
            if data.get("identities") != [list(value) if value else None for value in result.identities]:
                raise StorageError("已有存储目录与保存的文件系统身份不一致")
            return result
        except FileNotFoundError:
            return Settings()
        except (OSError, ValueError):
            return Settings(invalid=True)

    def _validate(self, values):
        result = {key: directory_value(values[key]) for key in KEYS}
        private = (self.root / ".anx", self.root / ".mcp-manager", self.root / "plugin-data")
        for value in (item for item in result.values() if item):
            p = Path(value)
            if any(_inside(p, directory) for directory in private) or any(
                    _private_name(part)
                    for part in p.parts[1:]):
                raise StorageError("不能将 Agent Nexus 自身的私有状态目录用作存储设置")
        identities = tuple(_identity(Path(result[key]).stat()) if result[key] else None for key in KEYS)
        return Settings(**result, identities=identities)

    def save(self, body):
        if not isinstance(body, dict) or not body or set(body) - set(KEYS):
            raise StorageError("只接受 work_directory 和 cache_directory")
        with self.lock:
            previous = self._load()
            if previous.invalid and set(body) != set(KEYS):
                raise StorageError("已保存的目录不可验证，请同时明确重填或清空两项设置")
            updated = self._validate({**previous.public(), **body})
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, staging = tempfile.mkstemp(dir=self.path.parent, prefix=".storage-", suffix=".tmp")
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as out:
                    json.dump({"version": 1, "identities": updated.identities, **updated.public()}, out, ensure_ascii=False)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(staging, self.path)
            finally:
                if os.path.exists(staging):
                    os.unlink(staging)
        return updated

    def cache_home(self, home, account=None):
        if self.active.invalid:
            raise StorageError("存储配置无效，请重新保存并重启")
        if not self.active.cache_directory:
            return Path(home)
        identity = str(getattr(account, "uid", "")) + "|" + os.path.normcase(str(Path(home)))
        key = hashlib.sha256(identity.encode()).hexdigest()[:24]
        configured = Path(self.active.cache_directory)
        try:
            _check_plain_path(configured, directory=True)
            if _identity(configured.stat()) != self.cache_identity:
                raise StorageError("已配置缓存目录的实体已改变")
        except OSError as exc:
            raise StorageError("已配置的缓存目录不可验证") from exc
        target = configured / (CUSTOM_PREFIX + key)
        if os.path.lexists(target):
            try:
                _check_plain_path(target, directory=True)
            except OSError as exc:
                raise StorageError("自定义会话缓存目录不可验证") from exc
        return target

    def view(self, home, account=None):
        selected = self._load()
        try:
            cache = str(self.cache_home(home, account) / ".agent-nexus" / "chats")
        except StorageError:
            cache = ""
        return {**selected.public(), "effective_cache_directory": cache, "restricted": self.active.restricted,
                "restart_required": self.active != selected, "invalid": selected.invalid}



def _plain_member(path):
    info = path.lstat()
    if _reparse(info) or not (stat.S_ISDIR(info.st_mode) or
                             (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise StorageError("受限存储不跟随链接或特殊文件")
    return info


def _private_name(name):
    name = name.lower()
    return name in {".anx", ".agent-nexus", ".mcp-manager", "plugin-data", "agent-nexus.json", "mcp-manager.json", ".anx-workspace-cache"} or name.startswith((CUSTOM_PREFIX, ".anx-owned-copy-"))


def _scope_target(path, roots, cwd, deny):
    target = _local_path(path or ".", cwd=cwd)
    # More specific roots are not inherited from a generic cache parent: only
    # the exact directory a trusted internal run was issued can remove its own
    # protected prefix, and .anx remains hidden under that directory.
    matches = [root for root in roots if _inside(target, root)]
    if not matches or any(_inside(target, path) for path in deny):
        raise StorageError("路径不在本机允许的目录内")
    base = max(matches, key=lambda root: len(root.parts))
    if any(_private_name(name) for name in target.relative_to(base).parts):
        raise StorageError("应用私有状态和其他会话的缓存不可访问")
    return target


def _identity(info):
    return info.st_dev, info.st_ino


def _mount_id(fd):
    if not sys.platform.startswith("linux"):
        return None
    with open(f"/proc/self/fdinfo/{fd}", "r", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise StorageError("无法验证 Linux 挂载点")


class _PosixFile:
    def __init__(self, path, root=None):
        self.path = path
        self.root = root
        self.fd = None
        if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd or not hasattr(os, "O_NOFOLLOW"):
            raise StorageError(DENIED)

    def __enter__(self):
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self.fd = os.dup(self.root.fd) if self.root else os.open(self.path.anchor, directory)
        parts = self.path.relative_to(self.root.path).parts if self.root else self.path.parts[1:]
        try:
            for i, part in enumerate(parts):
                flags = directory if i + 1 < len(parts) else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                child = os.open(part, flags, dir_fd=self.fd)
                os.close(self.fd)
                self.fd = child
                if self.root and (_identity(os.fstat(child))[0] != self.root.info.st_dev
                                  or _mount_id(child) != self.root.mount):
                    raise StorageError("受限存储不跨文件系统或挂载点")
            self.info = os.fstat(self.fd)
            self.mount = _mount_id(self.fd)
            if not (stat.S_ISDIR(self.info.st_mode) or
                    (stat.S_ISREG(self.info.st_mode) and self.info.st_nlink == 1)):
                raise StorageError("受限存储不跟随硬链接或特殊文件")
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def entries(self):
        return os.scandir(self.fd)

    def read(self, n):
        with os.fdopen(os.dup(self.fd), "rb") as handle:
            return handle.read(n)


class _WindowsFile:
    def __init__(self, path, root=None):
        self.path = path
        self.root = root
        self.handles = []

    def __enter__(self):
        import ctypes as C
        from ctypes import wintypes as W
        from ctypes import WinDLL
        api = WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = (W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE)
        api.CreateFileW.restype = W.HANDLE
        api.CloseHandle.argtypes = (W.HANDLE,)
        api.GetDriveTypeW.argtypes = (W.LPCWSTR,)
        self.close = api.CloseHandle
        if api.GetDriveTypeW(self.path.anchor) != 3:  # No network-mapped/removable paths in restricted reads.
            raise StorageError("受限存储只读本机固定磁盘")
        try:
            for part in (*reversed(self.path.parents), self.path):
                # For each actual directory, hold a handle that excludes other
                # write/delete handles before accepting its lstat. This pins
                # both name and reparse state until the I/O completes. A
                # conflicting open fails closed instead of following a link.
                h = api.CreateFileW(str(part), 0x80, 1, None, 3, 0x02200000, None)
                if h == C.c_void_p(-1).value or h is None:
                    raise C.WinError(C.get_last_error())
                self.handles.append(h)
                info = _plain_member(part)
                if part != self.path and not stat.S_ISDIR(info.st_mode):
                    raise StorageError("无法证明父目录在配置的范围内")
            self.info = info
            if self.root and self.info.st_dev != self.root.info.st_dev:
                raise StorageError("受限存储不跨本机卷")
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        for handle in reversed(self.handles):
            self.close(handle)
        self.handles.clear()

    def entries(self):
        return os.scandir(self.path)

    def read(self, n):
        with self.path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (
                    self.info.st_dev, self.info.st_ino) != (info.st_dev, info.st_ino):
                raise StorageError("打开后文件身份或类型发生改变，已拒绝")
            return handle.read(n)


def _write_existing_parent(path, payload, mode, safe_canonical, lease, *, replacement=None, preserve_existing=False):
    if path.parent == path:
        raise StorageError("必须指定文件")
    opened = _WindowsFile if os.name == "nt" else _PosixFile
    with opened(path.parent, lease) as parent:
        if not stat.S_ISDIR(parent.info.st_mode):
            raise StorageError("请先创建目标文件的父目录")
        safe_canonical(path.parent.resolve(strict=True))
        if os.name == "nt":
            import ctypes as C
            import msvcrt
            from ctypes import wintypes as W
            kernel = C.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = (W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE)
            kernel.CreateFileW.restype = W.HANDLE
            kernel.CloseHandle.argtypes = (W.HANDLE,)
            new, existing = 1, 3  # CREATE_NEW / OPEN_EXISTING; no truncation on open.
            invalid = C.c_void_p(-1).value
            access = 0x40000080  # GENERIC_WRITE | FILE_READ_ATTRIBUTES
            if replacement is not None:
                access |= 0x80000000  # also GENERIC_READ for the exact same file handle
            def win_open(disposition):
                return kernel.CreateFileW(str(path), access, 1, None, disposition, 0x00200000, None)
            handle = win_open(existing if replacement is not None else new)
            created = replacement is None and handle != invalid
            if replacement is not None and handle == invalid:
                raise C.WinError(C.get_last_error())
            if not created and replacement is None:
                if C.get_last_error() not in (80, 183) or mode == "create":
                    raise C.WinError(C.get_last_error())
                handle = win_open(existing)
                if handle == invalid:
                    raise C.WinError(C.get_last_error())
            try:
                # During this check the leaf and all parents cannot be
                # renamed/deleted or rewritten by another writable handle.
                before = _plain_member(path)
                safe_canonical(path.resolve(strict=True))
                fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if replacement is not None else os.O_WRONLY) | os.O_BINARY)
            except BaseException:
                kernel.CloseHandle(handle)
                raise
        else:
            flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if replacement is not None:
                fd = os.open(path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent.fd)
                created = False
            else:
                try:
                    fd = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent.fd)
                    created = True
                except FileExistsError:
                    if mode == "create":
                        raise
                    fd = os.open(path.name, flags, dir_fd=parent.fd)
                    created = False
            before = None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != lease.info.st_dev
                    or os.name != "nt" and _mount_id(fd) != lease.mount
                    or before is not None and (before.st_ino, before.st_dev) != (info.st_ino, info.st_dev)):
                raise StorageError("不能写入链接或特殊文件")
            if replacement is not None:
                if info.st_size > 1024 * 1024:
                    raise StorageError("只支持精确替换不超过 1 MiB 的 UTF-8 文本")
                with os.fdopen(os.dup(fd), "rb") as reader:
                    original = reader.read(1024 * 1024 + 1)
                if b"\0" in original or len(original) > 1024 * 1024:
                    raise StorageError("只支持精确替换不超过 1 MiB 的 UTF-8 文本")
                bom = original[:3] == b"\xef\xbb\xbf"
                text = original.decode("utf-8-sig")
                old, new, multiple = replacement
                if "\r\n" in text:
                    old, new = (part.replace("\r\n", "\n").replace("\n", "\r\n") for part in (old, new))
                hits = text.count(old)
                if hits == 0 or (hits != 1 and not multiple):
                    raise StorageError("未找到唯一匹配的原文")
                payload = text.replace(old, new).encode("utf-8-sig" if bom else "utf-8")
                if preserve_existing and not payload.removeprefix(b"\xef\xbb\xbf"):
                    raise StorageError("未选工作区时不能清空文件")
                if len(payload) > 1024 * 1024:
                    raise StorageError("编辑后的文件超出 1 MiB 限制")
                os.lseek(fd, 0, os.SEEK_SET)
            if mode == "append":
                if info.st_size + len(payload) > 4 * 1024 * 1024:
                    raise StorageError("追加后的文件超出 4 MiB 限制")
                os.lseek(fd, 0, os.SEEK_END)
            elif replacement is None:
                os.ftruncate(fd, 0)
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
            if replacement is not None:
                os.ftruncate(fd, len(payload))
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
    return {"status": "ok", "path": str(path), "mode": mode, "created": created, "size": size}


class ScopedRead:
    """Limited text and directory I/O against pinned filesystem handles."""

    def __init__(self, roots, cwd, *, deny=(), identities=None):
        self.roots = tuple(Path(root) for root in roots if root)
        self.cwd = Path(cwd)
        self.deny = tuple(Path(path) for path in deny if path)
        self.identities = dict(identities or {})
        for root in self.roots:
            if root not in self.identities:
                try:
                    self.identities[root] = _identity(_check_plain_path(root, directory=True).stat())
                except (OSError, StorageError):
                    self.identities[root] = None

    def call(self, name, params, *, preserve_existing=False):
        import fnmatch
        if name not in FILE_TOOLS:
            raise StorageError(DENIED)
        path = _scope_target(params.get("path"), self.roots, self.cwd, self.deny)
        # Null path is only the list cwd, never an implicit file read.
        if name != "file_list" and not params.get("path"):
            raise StorageError("需要明确的文件路径")
        opened = _WindowsFile if os.name == "nt" else _PosixFile
        def validate(canonical):
            value = _scope_target(str(canonical), self.roots, self.cwd, self.deny)
            if not _canonical_inside(value, base):
                raise StorageError("真实路径不在本机允许的目录内")
            return value
        base = max((root for root in self.roots if _inside(path, root)), key=lambda root: len(root.parts))
        try:
            with opened(base) as lease:
                if not stat.S_ISDIR(lease.info.st_mode) or _identity(lease.info) != self.identities[base]:
                    raise StorageError("已配置目录的实体已改变")
                if name == "file_write":
                    raw, mode = params.get("content"), params.get("mode", "overwrite")
                    if not isinstance(raw, str) or mode not in ("overwrite", "append", "create"):
                        raise StorageError("需要文本内容及正确的写入模式")
                    if len(raw) > 1024 * 1024 or len(payload := raw.encode("utf-8")) > 1024 * 1024:
                        raise StorageError("单次写入最多 1 MiB")
                    with WRITE_LOCK:
                        return _write_existing_parent(path, payload, mode, validate, lease)
                if name == "edit_file":
                    old, new = params.get("old_string"), params.get("new_string")
                    if not isinstance(old, str) or not old or not isinstance(new, str) or max(len(old), len(new)) > 1024 * 1024:
                        raise StorageError("需要要替换的原文与新文本")
                    with WRITE_LOCK:
                        return _write_existing_parent(path, b"", "edit", validate, lease,
                                                      replacement=(old, new, params.get("replace_all") is True),
                                                      preserve_existing=preserve_existing)
                with opened(path, lease) as f:
                    if os.name == "nt":
                        validate(path.resolve(strict=True))
                    if name == "file_stat":
                        return {"status": "ok", "path": str(path), "exists": True,
                                "type": "dir" if stat.S_ISDIR(f.info.st_mode) else "file",
                                "size": f.info.st_size, "readonly": not bool(f.info.st_mode & stat.S_IWUSR)}
                    if name == "file_list":
                        if not stat.S_ISDIR(f.info.st_mode):
                            raise StorageError("此路径不是目录")
                        limit = _count(params.get("limit"), 200, 1, 1000)
                        pattern = params.get("pattern") or "*"
                        if not isinstance(pattern, str) or len(pattern) > 256:
                            raise StorageError("目录过滤格式无效")
                        entries = []
                        with f.entries() as scan:
                            for entry in scan:
                                if _private_name(entry.name) or not fnmatch.fnmatch(entry.name, pattern):
                                    continue
                                try:
                                    info = (os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False))
                                except OSError:
                                    continue
                                if _reparse(info) or not (stat.S_ISDIR(info.st_mode) or
                                        (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                                    continue
                                entries.append({"name": entry.name,
                                                "type": "dir" if stat.S_ISDIR(info.st_mode) else "file",
                                                "size": info.st_size})
                                if len(entries) > limit:
                                    break
                        return {"status": "ok", "path": str(path), "entries": entries[:limit],
                                "total": len(entries), "truncated": len(entries) > limit}
                    if not stat.S_ISREG(f.info.st_mode) or f.info.st_size > 4 * 1024 * 1024:
                        raise StorageError("受限存储只读不超过 4 MiB 的普通文本")
                    data = f.read(4 * 1024 * 1024 + 1)
                    if b"\0" in data or len(data) > 4 * 1024 * 1024:
                        raise StorageError("受限存储只读不超过 4 MiB 的普通文本")
                    try:
                        text = data.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        text = data.decode("gb18030")
                    lines = text.replace("\r\n", "\n").splitlines(keepends=True)
                    off = _count(params.get("offset"), 0, 0, len(lines))
                    limit = _count(params.get("limit"), 2000, 1, 2000)
                    chars = _count(params.get("max_chars"), 20000, 1, 100000)
                    picked = lines[off:off+limit]
                    out = []
                    left = chars
                    for i, line in enumerate(picked, off + 1):
                        formatted = f"{i:>6}\t{line}" if params.get("line_numbers") is True else line
                        out.append(formatted[:left])
                        left -= len(out[-1])
                        if not left:
                            break
                    next_offset = off + len(out)
                    return {"status": "ok", "path": str(path), "content": "".join(out), "offset": off,
                            "lines": len(out), "total_lines": len(lines), "truncated": next_offset < len(lines) or not left,
                            "next_offset": next_offset if next_offset < len(lines) else None}
        except FileNotFoundError:
            if name == "file_stat":
                return {"status": "ok", "path": str(path), "exists": False}
            raise StorageError("目录或文件不存在") from None
        except (OSError, UnicodeError) as exc:
            raise StorageError("无法安全地读取此路径") from exc


def _count(value, fallback, low, high):
    return min(max(value, low), high) if type(value) is int else min(max(fallback, low), high)


FILE_TOOLS = {
    "file_list": ("列出受限工作目录内的文件", {"path": "string", "pattern": "string", "limit": "integer"}),
    "file_read": ("读取受限工作目录内的普通文本", {"path": "string", "offset": "integer", "limit": "integer",
                                                      "max_chars": "integer", "line_numbers": "boolean"}),
    "file_stat": ("查看受限工作目录内的文件状态", {"path": "string"}),
    "edit_file": ("精确替换普通 UTF-8 文本里的原文", {"path": "string", "old_string": "string",
                                                          "new_string": "string", "replace_all": "boolean"}),
    "file_write": ("在已存在的受限目录下写入普通文本", {"path": "string", "content": "string", "mode": "string"}),
}


def mcp_tools():
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": {key: {"type": kind} for key, kind in fields.items()}},
             "annotations": {"readOnlyHint": name not in ("file_write", "edit_file")}}
            for name, (description, fields) in FILE_TOOLS.items()]


def mcp_result(value=None, *, error=""):
    result = {"content": [{"type": "text", "text": error or json.dumps(value, ensure_ascii=False)}],
              "isError": bool(error)}
    if not error:
        result["structuredContent"] = value
    return result


def _workspace_dirs(base, parts, identity=None, *, private=False, return_identity=False, checked_anchor=None):
    """Create only requested child directories, beneath a verified local base."""
    opener = _WindowsFile if os.name == "nt" else _PosixFile
    with opener(base) as root:
        if not stat.S_ISDIR(root.info.st_mode) or identity and _identity(root.info) != tuple(identity):
            raise StorageError("已配置目录的实体已改变")
        parent, node_identity = base, _identity(root.info)
        for part in parts:
            if not part or part in (".", "..") or not part == Path(part).name:
                raise StorageError("目录名称不可验证")
            child = parent / part
            with opener(parent, root) as anchor:
                if checked_anchor and parent == checked_anchor[0] and _identity(anchor.info) != tuple(checked_anchor[1]):
                    raise StorageError("工作区父目录的实体已改变")
                try:
                    if checked_anchor and _inside(checked_anchor[0], child):
                        # Never recreate an ancestor the plugin had approved.
                        pass
                    elif os.name == "nt":
                        os.mkdir(child, 0o700)
                    else:
                        os.mkdir(part, 0o700, dir_fd=anchor.fd)
                except FileExistsError:
                    pass
                with opener(child, root) as created:
                    if (not stat.S_ISDIR(created.info.st_mode)
                            or created.info.st_dev != root.info.st_dev):
                        raise StorageError("不允许链接或跨卷目录")
                    if private and os.name != "nt" and (created.info.st_uid != os.geteuid()
                            or created.info.st_mode & 0o077):
                        raise StorageError("已有缓存子目录不属于当前账户或权限太宽")
                    node_identity = _identity(created.info)
                    if checked_anchor and child == checked_anchor[0] and node_identity != tuple(checked_anchor[1]):
                        raise StorageError("工作区父目录的实体已改变")
            parent = child
    return (parent, node_identity) if return_identity else parent


def _workspace_plan(request):
    work = _local_path(request["workdir"])
    home = _check_plain_path(_local_path(request["home"]), directory=True)
    limit = _local_path(request["limit"]) if request["limit"] else None
    if work.parent == work or work == home:
        raise StorageError("不能选择磁盘根或执行账户主目录，请选择其中的子文件夹")
    if limit and not _inside(work, limit):
        raise StorageError("请选择设置中的工作目录或其子文件夹")
    anchor = work
    while True:
        try:
            canonical = _check_plain_path(anchor, directory=True)
            break
        except FileNotFoundError:
            if anchor == anchor.parent or anchor == limit:
                raise StorageError("无法验证工作区的已存在父目录") from None
            anchor = anchor.parent
    target = canonical.joinpath(*work.relative_to(anchor).parts)
    if target == home or target.parent == target:
        raise StorageError("不能选择磁盘根或执行账户主目录，请选择其中的子文件夹")
    if any(_private_name(part) for part in target.parts[1:]):
        raise StorageError("应用内部状态或其他会话缓存不能作为工作区")
    if limit and not _canonical_inside(target, limit):
        raise StorageError("请选择设置中的工作目录或其子文件夹")
    opener = _WindowsFile if os.name == "nt" else _PosixFile
    if limit:
        with opener(limit) as root:
            if _identity(root.info) != tuple(request["limit_identity"] or ()):
                raise StorageError("已配置目录的实体已改变")
            with opener(canonical, root) as pinned:
                if not stat.S_ISDIR(pinned.info.st_mode):
                    raise StorageError("请选择本机目录")
                identity = _identity(pinned.info)
    else:
        with opener(canonical) as pinned:
            if not stat.S_ISDIR(pinned.info.st_mode):
                raise StorageError("请选择本机目录")
            identity = _identity(pinned.info)
    return {"workdir": str(target), "anchor": str(canonical), "anchor_id": identity}



def workspace_worker(request):
    """Same-account routine (or a standard-library standalone delegated child)."""
    if os.name != "nt" and request.get("uid") != os.geteuid():
        raise StorageError("文件进程没有使用设备配置的执行账户")
    if request["op"] == "verify_workspace":
        work = _local_path(request["workdir"])
        opener = _WindowsFile if os.name == "nt" else _PosixFile
        with opener(work) as pinned:
            if not stat.S_ISDIR(pinned.info.st_mode) or _identity(pinned.info) != tuple(request["identity"]):
                raise StorageError("工作区目录的实体已改变，请重新选择")
        return {"ok": True}
    if request["op"] in ("inspect", "prepare"):
        plan = _workspace_plan(request)
        if request["op"] == "inspect":
            return plan
        prior = request["plan"]
        if (plan["workdir"] != prior["workdir"] or plan["anchor"] != prior["anchor"]
                or plan["anchor_id"] != tuple(prior["anchor_id"])):
            raise StorageError("工作区的父目录已改变，请重新选择")
        work, anchor = Path(plan["workdir"]), Path(plan["anchor"])
        base = _check_plain_path(_local_path(request["cache_base"]), directory=True)
        expected_work_id = plan["anchor_id"]
        if work != anchor:
            limit = Path(request["limit"]) if request["limit"] else anchor
            limit_id = request["limit_identity"] if request["limit"] else plan["anchor_id"]
            _, expected_work_id = _workspace_dirs(limit, work.relative_to(limit).parts, limit_id,
                                                  checked_anchor=(anchor, plan["anchor_id"]), return_identity=True)
        opener = _WindowsFile if os.name == "nt" else _PosixFile
        with opener(work) as pinned:
            if not stat.S_ISDIR(pinned.info.st_mode) or _identity(pinned.info) != expected_work_id:
                raise StorageError("工作区目录的实体已改变")
            work_id = _identity(pinned.info)
            # This key names storage, not authorization. The independent
            # lease is random and bound to the current connection.
            key = json.dumps(
                ["workspace-cache/1", request["namespace"], request["account"],
                 os.path.normcase(str(work)), work_id], separators=(",", ":"), ensure_ascii=True,
            ).encode("ascii")
            name = hashlib.sha256(key).hexdigest()
            cache, cache_id = _workspace_dirs(base, [".anx-workspace-cache", name],
                                              request.get("cache_base_identity"), private=True, return_identity=True)
            if _identity(work.lstat()) != work_id:
                raise StorageError("工作区目录的实体已改变")
        return {"workdir": str(work), "cache_dir": str(cache),
                "identities": {str(work): work_id, str(cache): cache_id},
                "broad_workspace": work.parent == work or (
                    os.name != "nt" and str(work) in {"/etc", "/usr", "/var", "/home", "/root", "/System", "/Library"}
                ) or (os.name == "nt" and len(work.parts) == 2 and work.name.casefold() in
                      {"windows", "users", "program files", "program files (x86)", "programdata"})}
    if request["op"] == "edit_existing":
        path = _local_path(request["path"])
        try:
            parent = _check_plain_path(path.parent, directory=True)
            path.lstat()
        except FileNotFoundError:
            raise StorageError("文件尚不存在；新建请先选择工作区") from None
        if any(_private_name(part) for part in path.parts[1:]):
            raise StorageError("应用私有状态和其他会话的缓存不可访问")
        scope = ScopedRead([parent], parent, deny=request["deny"])
        args = request["args"]
        old, new = args.get("old_string"), args.get("new_string")
        if (not isinstance(old, str) or not old or not isinstance(new, str) or max(
                len(old.encode("utf-8")), len(new.encode("utf-8"))) > 16 * 1024 or args.get("replace_all")):
            raise StorageError("未选工作区时只可对已有文件进行单处小文本修改")
        return scope.call("edit_file", {**args, "path": str(path)}, preserve_existing=True)
    if request["op"] != "write" or request.get("tool") not in ("file_write", "edit_file"):
        raise StorageError(DENIED)
    roots = [Path(request["workdir"]), Path(request["cache_dir"])]
    identities = {Path(path): tuple(value) for path, value in request["identities"].items()}
    if set(identities) != set(roots):
        raise StorageError("没有工作区根身份")
    scope = ScopedRead(roots, request["cwd"], deny=request["deny"], identities=identities)
    if request["tool"] == "file_write":
        path = _scope_target(request["args"].get("path"), roots, scope.cwd, scope.deny)
        root = max((r for r in roots if _inside(path, r)), key=lambda r: len(r.parts))
        mode = request["args"].get("mode", "overwrite")
        content = request["args"].get("content")
        if (not isinstance(content, str) or mode not in ("overwrite", "append", "create")
                or len(content) > 1024 * 1024 or len(content.encode("utf-8")) > 1024 * 1024):
            raise StorageError("写入模式或文本大小不受支持")
        if path != root and path.parent != root:
            _workspace_dirs(root, path.parent.relative_to(root).parts, identities[root])
    return scope.call(request["tool"], request["args"])


def standalone_workspace_worker():
    try:
        data = sys.stdin.buffer.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise StorageError("工作区请求过大")
        reply = {"result": workspace_worker(json.loads(data))}
    except (StorageError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        reply = {"error": str(exc) if isinstance(exc, StorageError) else "无法安全操作此路径"}
    print(json.dumps(reply, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(standalone_workspace_worker())
