"""The clipboard's folder on Windows: placeholders of the Cloud Files API (Windows 10 1709 and later), the files of a
cloud drive that are fetched when something opens them.

They are real paths for every program, and the program that serves them may be another account's than the one that reads
(the LocalSystem service for the login at the screen). A file is fetched whole and in order, a folder when it is opened.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import subprocess
from ctypes import wintypes as w
from typing import Any

log = logging.getLogger(__name__)
PIECE = 1024 * 1024
#: STATUS_CLOUD_FILE_UNSUCCESSFUL: the program that reads gets an error it can show
FAILED = -1073688776  # 0xC000CEF8
_ENTRIES = 256
i64 = ctypes.c_longlong
u32 = ctypes.c_uint32


class _Registration(ctypes.Structure):
    _fields_ = [("StructSize", u32), ("ProviderName", w.LPCWSTR), ("ProviderVersion", w.LPCWSTR), ("Identity", ctypes.c_void_p),
                ("IdentityLength", u32), ("FileIdentity", ctypes.c_void_p), ("FileIdentityLength", u32), ("ProviderId", ctypes.c_byte * 16)]


class _Policies(ctypes.Structure):
    _fields_ = [("StructSize", u32), ("Hydration", ctypes.c_uint16), ("HydrationModifier", ctypes.c_uint16), ("Population", ctypes.c_uint16),
                ("PopulationModifier", ctypes.c_uint16), ("InSync", u32), ("HardLink", u32), ("Placeholders", u32)]


class _Info(ctypes.Structure):
    _fields_ = [("StructSize", u32), ("ConnectionKey", i64), ("Context", ctypes.c_void_p), ("VolumeGuidName", w.LPCWSTR),
                ("VolumeDosName", w.LPCWSTR), ("VolumeSerial", u32), ("RootFileId", i64), ("RootIdentity", ctypes.c_void_p),
                ("RootIdentityLength", u32), ("FileId", i64), ("FileSize", i64), ("FileIdentity", ctypes.c_void_p),
                ("FileIdentityLength", u32), ("NormalizedPath", w.LPCWSTR), ("TransferKey", i64), ("Priority", ctypes.c_ubyte),
                ("Correlation", ctypes.c_void_p), ("ProcessInfo", ctypes.c_void_p), ("RequestKey", i64)]


class _Asked(ctypes.Structure):
    """CF_CALLBACK_PARAMETERS of a fetch, and of its cancelling (then ``offset`` / ``length``)."""
    _fields_ = [("ParamSize", u32), ("_pad", u32), ("Flags", u32), ("_pad2", u32), ("Offset", i64), ("Length", i64)]


class _Operation(ctypes.Structure):
    _fields_ = [("StructSize", u32), ("Type", u32), ("ConnectionKey", i64), ("TransferKey", i64), ("Correlation", ctypes.c_void_p),
                ("SyncStatus", ctypes.c_void_p), ("RequestKey", i64)]


class _Data(ctypes.Structure):
    _fields_ = [("ParamSize", u32), ("_pad", u32), ("Flags", u32), ("Status", ctypes.c_int32), ("Buffer", ctypes.c_void_p), ("Offset", i64),
                ("Length", i64)]


class _Placeholder(ctypes.Structure):
    _fields_ = [("Name", w.LPCWSTR), ("Created", i64), ("Accessed", i64), ("Written", i64), ("Changed", i64), ("Attributes", u32), ("_pad", u32),
                ("Size", i64), ("Identity", ctypes.c_void_p), ("IdentityLength", u32), ("Flags", u32), ("Result", ctypes.c_int32), ("Usn", i64)]


class _Names(ctypes.Structure):
    _fields_ = [("ParamSize", u32), ("_pad", u32), ("Flags", u32), ("Status", ctypes.c_int32), ("Total", i64), ("Array", ctypes.c_void_p),
                ("Count", u32), ("Processed", u32)]


_Callback = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(None, ctypes.POINTER(_Info), ctypes.POINTER(_Asked))


class _Row(ctypes.Structure):
    _fields_ = [("Type", u32), ("Callback", ctypes.c_void_p)]


def _filetime(seconds: float) -> int:
    return max(1, int((seconds + 11644473600) * 10_000_000))


class CloudFolder:
    def __init__(self, shelf: Any):
        self.shelf = shelf
        self.base = shelf.root / "clip"
        self.key = i64()
        self.connected = False
        self.fetching: dict[tuple[int, int], asyncio.Task] = {}
        self.loop: asyncio.AbstractEventLoop | None = None

    def _call(self, name: str, *args: Any) -> None:
        code = getattr(self.api, name)(*args)
        if code < 0:
            raise OSError(f"{name}: 0x{code & 0xFFFFFFFF:08X}")

    # -- the folder
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._start)

    def _start(self) -> None:
        self.api = ctypes.WinDLL("cldapi")
        self.api.CfConnectSyncRoot.argtypes = [w.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, u32, ctypes.c_void_p]
        self.api.CfDisconnectSyncRoot.argtypes = [i64]
        base = str(self.base)
        os.makedirs(base, exist_ok=True)
        if self.shelf.owner:  # the service's folder: only the login at the screen reads it (and SYSTEM, administrators)
            subprocess.run(["icacls", base, "/inheritance:r", "/grant", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                            f"{self.shelf.owner}:(OI)(CI)RX"], capture_output=True, timeout=30, creationflags=0x08000000, check=False)
        identity = ctypes.create_string_buffer(b"agent-nexus-clip")
        registration = _Registration(ctypes.sizeof(_Registration), "Agent Nexus", "1", ctypes.addressof(identity), 16, None, 0,
                                     (ctypes.c_byte * 16)(*b"AgentNexusClip01"))
        # a file whole and in order (2); a folder when it is opened (2)
        policies = _Policies(ctypes.sizeof(_Policies), 2, 0, 2, 0, 0, 0, 0)
        self._call("CfRegisterSyncRoot", w.LPCWSTR(base), ctypes.byref(registration), ctypes.byref(policies), u32(1 | 2))
        self.callbacks = [(0, _Callback(self._on_data)), (2, _Callback(self._on_cancel)), (3, _Callback(self._on_names))]
        table = (_Row * 4)(*[_Row(kind, ctypes.cast(fn, ctypes.c_void_p)) for kind, fn in self.callbacks], _Row(0xFFFFFFFF, None))
        self._call("CfConnectSyncRoot", base, ctypes.byref(table), None, 0, ctypes.byref(self.key))
        self.connected = True
        for name in os.listdir(base):  # what an earlier process left
            self._delete(os.path.join(base, name))

    async def added(self, tree: Any) -> None:
        nodes = await self.shelf.list(tree.root)
        await asyncio.to_thread(self._create, tree, nodes)

    def _create(self, tree: Any, nodes: list[Any]) -> None:
        folder = os.path.join(str(self.base), tree.id)
        os.mkdir(folder)
        for start in range(0, len(nodes), _ENTRIES):
            array, _keep = self._placeholders(nodes[start:start + _ENTRIES])
            self._call("CfCreatePlaceholders", w.LPCWSTR(folder), array, u32(len(array)), u32(0), None)

    @staticmethod
    def _placeholders(nodes: list[Any]) -> tuple[Any, list]:
        keep = [ctypes.create_string_buffer(str(node.id).encode()) for node in nodes]
        array = (_Placeholder * len(nodes))()
        for row, node, identity in zip(array, nodes, keep):
            row.Name = node.name
            row.Created = row.Accessed = row.Written = row.Changed = _filetime(node.mtime)
            row.Attributes, row.Size = (0x10, 0) if node.dir else (0x80, node.size)
            row.Identity, row.IdentityLength = ctypes.addressof(identity), len(identity) - 1
            row.Flags = 2 | (8 if not node.dir and not node.size else 0)  # in sync; an empty file has nothing to fetch
        return array, keep

    async def dropped(self, tree: Any) -> None:
        await asyncio.to_thread(self._delete, os.path.join(str(self.base), tree.id))

    @staticmethod
    def _delete(path: str) -> None:
        import shutil
        shutil.rmtree(path, ignore_errors=True)

    async def stop(self) -> None:
        await asyncio.to_thread(self._stop)

    def _stop(self) -> None:
        if self.connected:
            self.connected = False
            self.api.CfDisconnectSyncRoot(self.key)
        self.api.CfUnregisterSyncRoot(w.LPCWSTR(str(self.base)))

    # -- what the system asks for, on threads of its own
    def _begin(self, info: Any, work: Any, *rest: Any) -> None:
        info = info.contents
        with contextlib.suppress(Exception):  # nothing may leave a callback
            ident = int(ctypes.string_at(info.FileIdentity, info.FileIdentityLength) or 0) if info.FileIdentity else 0
            operation = _Operation(ctypes.sizeof(_Operation), 0, info.ConnectionKey, info.TransferKey, None, None, info.RequestKey)
            self.loop.call_soon_threadsafe(self._spawn, work, ident, operation, rest)

    def _spawn(self, work: Any, ident: int, operation: _Operation, rest: tuple) -> None:
        key = (operation.TransferKey, operation.RequestKey)
        task = self.fetching[key] = asyncio.ensure_future(work(self.shelf.nodes.get(ident), operation, *rest))
        task.add_done_callback(lambda done: (self.fetching.pop(key, None), done.cancelled() or done.exception()))

    def _on_data(self, info: Any, asked: Any) -> None:
        self._begin(info, self._data, asked.contents.Offset, asked.contents.Length)

    def _on_names(self, info: Any, _asked: Any) -> None:
        self._begin(info, self._names)

    def _on_cancel(self, info: Any, _asked: Any) -> None:
        with contextlib.suppress(Exception):
            self.loop.call_soon_threadsafe(self._cancel, info.contents.TransferKey)

    def _cancel(self, transfer: int) -> None:
        for key, task in list(self.fetching.items()):
            if key[0] == transfer:
                task.cancel()

    async def _data(self, node: Any, operation: _Operation, offset: int, length: int) -> None:
        end = offset + length
        try:
            while offset < end:
                if node is None:
                    raise OSError("gone")
                data = await self.shelf.read(node, offset, min(PIECE, end - offset))
                if not data:
                    raise OSError("shorter than it was")
                await asyncio.to_thread(self._transfer, operation, data, offset)
                offset += len(data)
        except OSError as exc:
            log.info("clipboard folder: %s cannot be read (%s)", getattr(node, "name", "?"), exc)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self._transfer, operation, None, offset, end - offset)

    def _transfer(self, operation: _Operation, data: bytes | None, offset: int, length: int = 0) -> None:
        body = _Data(ctypes.sizeof(_Data), 0, 0, 0 if data is not None else FAILED,
                     ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p) if data is not None else None, offset, len(data) if data is not None else length)
        self._call("CfExecute", ctypes.byref(operation), ctypes.byref(body))

    async def _names(self, node: Any, operation: _Operation) -> None:
        operation.Type = 4  # placeholders
        try:
            nodes = await self.shelf.list(node) if node is not None else []  # gone: empty, so that it can be deleted
        except OSError as exc:
            log.info("clipboard folder: %s cannot be listed (%s)", node.name, exc)
            await asyncio.to_thread(self._transfer_names, operation, [], 0, FAILED)
            return
        await asyncio.to_thread(self._transfer_names, operation, nodes, len(nodes))

    def _transfer_names(self, operation: _Operation, nodes: list[Any], total: int, status: int = 0) -> None:
        for start in range(0, len(nodes) or 1, _ENTRIES):
            some = nodes[start:start + _ENTRIES]
            array, _keep = self._placeholders(some) if some else (None, None)
            last = start + _ENTRIES >= len(nodes)
            body = _Names(ctypes.sizeof(_Names), 0, 2 if last and not status else 0, status, total,
                          ctypes.cast(array, ctypes.c_void_p) if array is not None else None, len(some), 0)
            self._call("CfExecute", ctypes.byref(operation), ctypes.byref(body))
