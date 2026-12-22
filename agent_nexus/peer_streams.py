"""Transport adapters for the established remote desktop, terminal and files protocols.

Only registered and individually granted services are accepted. Port mapping delegates
to the existing expiring loopback-only protocol. No arbitrary destination, command
RPC or absolute remote filesystem path is exposed by this module.
"""
from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path, PurePosixPath

from . import peer_trust as trust
from . import remote_hub as rh
from .file_share import FileShare, FileShareError, STREAM_CHUNK, _is_link_info, invalid_name, open_read

STREAMS = frozenset({"desktop", "terminal", "files.read", "files.write"})
MAX_FILE = 64 * 1024 * 1024
MAX_LIST = 1000
MAX_SESSION = 4 * 3600


class PeerFiles(FileShare):
    """One owner-managed directory per peer. Public paths are virtual POSIX paths."""

    def __init__(self, root: Path):
        super().__init__()
        self.root = root

    def local(self, path: str = "") -> Path:
        if not isinstance(path, str) or len(path) > 1024 or "\\" in path or (path and not path.startswith("/")):
            raise FileShareError("无效的分享路径", "path")
        raw = path.strip("/")
        parts = raw.split("/") if raw else []
        if any(invalid_name(part, windows=True) or part.startswith(".") for part in parts):
            raise FileShareError("不允许通过此分享路径访问", "path")
        root = self.root
        for base in [root, root.parent]:
            if _is_link_info(base.lstat()):
                raise FileShareError("不允许分享链接目录", "path")
        target = root.joinpath(*parts)
        rel = list(target.relative_to(root).parts)
        self._check_links(root, rel)
        if not target.resolve().is_relative_to(root):
            raise FileShareError("路径超出分享范围", "path")
        return target

    def simple_list(self, path: str) -> dict:
        folder = self.local(path)
        virtual = "/" + folder.relative_to(self.root).as_posix().strip("./") if folder != self.root else "/"
        if not folder.is_dir():
            raise FileShareError("不是分享文件夹", "path")
        entries = []
        with os.scandir(folder) as scan:
            for item in scan:
                if len(entries) >= MAX_LIST:
                    break
                if item.name.startswith(".") or invalid_name(item.name, windows=True):
                    continue
                try:
                    info = os.lstat(item.path)  # Windows DirEntry.stat().st_nlink is not populated
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                if _is_link_info(info) or not (is_dir or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                    continue
                entries.append({"name": item.name, "dir": is_dir, "size": 0 if is_dir else info.st_size,
                                "mtime": int(info.st_mtime)})
        entries.sort(key=lambda row: (not row["dir"], row["name"].casefold()))
        return {"path": virtual, "parent": str(PurePosixPath(virtual).parent) if virtual != "/" else "",
                "home": "/", "downloads": "/", "roots": ["/"], "sep": "/", "entries": entries,
                "truncated": len(entries) >= MAX_LIST}

    def reader(self, path: str):
        target = self.local(path)
        handle = open_read(target, True)
        try:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE:
                raise FileShareError("文件不在分享限额内", "path")
            return handle, {"size": info.st_size, "name": target.name}
        except BaseException:
            handle.close()
            raise

    def begin_peer(self, directory, name, size):
        folder = self.local(directory)
        if not folder.is_dir() or invalid_name(name, windows=True) or name.startswith("."):
            raise FileShareError("无效的分享目录或文件名", "name")
        if type(size) is not int or not 0 <= size <= MAX_FILE:
            raise FileShareError("分享单文件限制为 64 MiB", "size")
        # Only normal files in the designated directory. Existing files are
        # never replaced by a peer upload; generated temp files are hidden.
        return self.begin({"dir": str(folder), "name": name, "size": size, "on_exists": "error"})


def nonprivileged_terminal(root, legacy):
    """Use the existing PTY backend, refuse elevated fallback at each open."""
    if legacy is None:
        return None
    from . import accounts, terminal

    def account():
        if accounts.switching_supported():
            configured = accounts.effective(root, "terminal")
            if configured is None or (not accounts.WINDOWS and configured.uid == 0):
                raise trust.PeerError("独立终端需要配置非特权执行账户")
            return configured
        if sys.platform == "win32":
            import ctypes
            if ctypes.windll.shell32.IsUserAnAdmin():
                raise trust.PeerError("独立终端不能由提升权限的进程直接启动")
        elif hasattr(os, "geteuid") and os.geteuid() == 0:
            raise trust.PeerError("独立终端不能以 root 启动")
        return None

    return terminal.Terminals(account=account)


class RemoteStreams:
    def __init__(self, root, terminals=None, desktop=None, *, files=False, ports=None):
        self.root = Path(root).resolve() / ".anx" / "peer-share"
        self.hub = rh.RemoteHub(terminals, desktop=desktop)
        self.files = files
        self.ports = ports
        self._shares = {}

    def blank_share(self, network: str, peer: str) -> PeerFiles:
        if not all(isinstance(i, str) and len(i) == 64 and all(c in "0123456789abcdef" for c in i) for i in (network, peer)):
            raise trust.PeerError("invalid peer share identity")
        key = (network, peer)
        if key not in self._shares:
            directory = self.root / network / peer
            for path in (self.root, directory.parent, directory):
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
                if _is_link_info(path.lstat()):
                    raise trust.PeerError("分享目录不能是链接")
            if directory.resolve() != directory:
                raise trust.PeerError("分享目录不能跨路径")
            self._shares[key] = PeerFiles(directory)
        return self._shares[key]

    @property
    def services(self) -> set[str]:
        result = set()
        if self.hub.desktop is not None:
            result.add("desktop")
        if self.hub.terminals is not None:
            result.add("terminal")
        if self.files:
            result.update(("files.read", "files.write"))
        if self.ports:
            result.add("ports")
        return result

    def select(self, service, options):
        if not isinstance(service, str) or service not in self.services or not isinstance(options, dict):
            raise trust.PeerError("peer stream unavailable")
        op = options.get("op")
        if service == "ports" and not options:
            return {}
        if service == "desktop":
            screen = options.get("screen")
            if screen is not None and (type(screen) is not int or not 0 <= screen < 64):
                raise trust.PeerError("invalid screen")
            return {"screen": screen}
        if service == "terminal":
            shell = options.get("shell", "")
            if not isinstance(shell, str) or len(shell) > 80:
                raise trust.PeerError("invalid terminal shell")
            cols, rows = options.get("cols", 120), options.get("rows", 32)
            if type(cols) is not int or type(rows) is not int:
                raise trust.PeerError("invalid terminal dimensions")
            return {"shell": shell, "cols": max(20, min(500, cols)), "rows": max(5, min(200, rows))}
        if service == "files.read" and op in ("list", "get"):
            return {"op": op, "path": options.get("path", "")}
        if service == "files.write" and op == "put":
            return {"op": op, "dir": options.get("dir", ""), "name": options.get("name"), "size": options.get("size")}
        raise trust.PeerError("peer stream operation not granted")

    async def serve(self, service, network, source, options, reader, writer):
        try:
            async with asyncio.timeout(MAX_SESSION):
                if service == "terminal":
                    await self.hub._terminal(options, reader, writer)
                elif service == "desktop":
                    await self.hub.desktop.serve(options, reader, writer)
                elif service == "ports":
                    await self.ports.serve(network, source, reader, writer)
                else:
                    share = await asyncio.to_thread(self.blank_share, network, trust.peer_id(source))
                    await self._files(share, options, reader, writer)
        except (FileShareError, OSError, trust.PeerError, ValueError, TimeoutError) as exc:
            # Never return the underlying host filesystem path or shell invocation details.
            writer.write(rh.frame(rh.ERROR, {"error": "独立组网服务或分享路径不可用",
                                             "code": "peer_file_denied" if service.startswith("files.") else "peer_unavailable"}))
            await writer.drain()

    @staticmethod
    async def _files(share, options, reader, writer):
        op = options["op"]
        if op == "list":
            result = await asyncio.to_thread(share.simple_list, options["path"])
            writer.write(rh.frame(rh.READY, result))
            await writer.drain()
        elif op == "get":
            handle, meta = await asyncio.to_thread(share.reader, options["path"])
            try:
                writer.write(rh.frame(rh.READY, meta))
                await writer.drain()
                while part := await asyncio.to_thread(handle.read, STREAM_CHUNK):
                    writer.write(rh.frame(rh.DATA, part))
                    await writer.drain()
                writer.write(rh.frame(rh.EXIT, {"code": 0}))
                await writer.drain()
            finally:
                handle.close()
        elif op == "put":
            opened = await asyncio.to_thread(share.begin_peer, options["dir"], options["name"], options["size"])
            upload = {"id": opened["id"]}
            remaining = options["size"]
            try:
                writer.write(rh.frame(rh.READY, {"accepted": True}))
                await writer.drain()
                while True:
                    kind, data = await asyncio.wait_for(rh.read_frame(reader), 30)
                    if kind == rh.DATA and 0 < len(data) <= remaining:
                        remaining -= len(data)
                        await asyncio.to_thread(share.write_bytes, upload, data)
                    elif kind == rh.EXIT and remaining == 0:
                        result = await asyncio.to_thread(share.finish, upload)
                        writer.write(rh.frame(rh.EXIT, {"code": 0, "name": options["name"], "size": result["size"]}))
                        await writer.drain()
                        return
                    else:
                        raise trust.PeerError("invalid share upload")
            finally:
                share.abort(upload)

class PeerPath(rh.Path):
    """Legacy browser bridges can use this path with the ordinary VNC, PTY and file frames."""

    def __init__(self, service, network: str, peer: str):
        super().__init__(0, target=peer, label="独立组网")
        self.peer_service = service
        self.network = network

    async def open(self, service: str, _ticket: str, **options):
        if service == "files":
            service = "files.write" if options.get("op") == "put" else "files.read"
        return await self.peer_service.stream(self.network, self.target, service, options)
