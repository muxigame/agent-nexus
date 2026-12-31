"""The remote desktop's clipboard on the host: text, images and file lists, both ways (docs/design.md §22.6).

The viewer and :mod:`agent_nexus.vnc` exchange clipboard contents as the Agent Nexus RFB extension's
``clip`` messages (``vnc.ANX_EXT``); this module puts them on the OS clipboard and watches it for copies
made on the host. Everything here runs on one clipboard thread of its own (:class:`ClipBridge`), never on
the RFB reader or the capture thread: a clipboard another program holds open, or a slow pasteboard,
never stalls the picture.

Backends (:func:`open_clipboard`), chosen per OS, all with the same small interface -- ``features``,
``counter()``, ``read()``, ``write_text`` / ``write_image`` / ``write_files``, ``close()``:

- Windows (:class:`WindowsClipboard`, ctypes): ``CF_UNICODETEXT``; images as the registered ``PNG``
  format plus ``CF_DIB`` (what older programs read); file lists as ``CF_HDROP`` (a ``DROPFILES`` block)
  with ``Preferred DropEffect`` = copy. The change counter is ``GetClipboardSequenceNumber``. The clipboard
  is opened with retries (another program may hold it), owned by a message-only window of this thread.
- macOS (:class:`MacClipboard`): ``NSPasteboard`` through pyobjc (AppKit ships with pystray there);
  ``changeCount`` is the counter. Without AppKit (:class:`MacScriptClipboard`): pbcopy / pbpaste for text,
  osascript for images («class PNGf») and file lists (POSIX file); reading back only text.
- Linux (:class:`LinuxClipboard`): ``wl-copy`` / ``wl-paste`` on Wayland, else ``xclip``; no counter there,
  so the clipboard's offered types and contents are hashed (polled every second). Neither tool: no
  clipboard features at all.

The pure helpers (:func:`dropfiles`, :func:`parse_dropfiles`, :func:`dib_from_image`, :func:`png_from_dib`,
:class:`ClipDir`'s path check, :class:`ClipBridge`'s echo suppression) run anywhere; the tests drive them
on Linux.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import logging
import os
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from . import paths

log = logging.getLogger(__name__)

#: an image larger than this (decoded) is not put on / taken off the clipboard: the extension frame's
#: cap (vnc.EXT_MAX, 24 MiB) holds its base64 with room to spare
MAX_IMAGE = 16 * 1024 * 1024
#: text longer than this (UTF-8 bytes) is not sent to the viewer (it is "omitted")
MAX_TEXT = 8 * 1024 * 1024
#: at most this many paths in one file list
MAX_FILES = 4096
#: how often the host clipboard is looked at for a copy made there (seconds)
POLL_S = 0.5
#: Linux has no change counter: the contents are read and hashed, so less often
POLL_S_HASHED = 1.0
#: opening the Windows clipboard: tries and the pause between them (another program may hold it)
OPEN_TRIES = 20
OPEN_PAUSE = 0.025
#: a copy whose contents fail to read is tried again on this many polls, then let go
READ_TRIES = 5

FEATURES = ("clip-text", "clip-image", "clip-files")


class ClipError(Exception):
    """A clipboard operation failed: the message is the short Chinese reason the viewer shows."""


# --------------------------------------------------------------------------- pure helpers

def dropfiles(paths: list[str]) -> bytes:
    """A ``DROPFILES`` block (CF_HDROP) for ``paths``: the 20-byte header (``pFiles`` = 20, no point,
    ``fNC`` = 0, ``fWide`` = 1), then each path in UTF-16-LE ending in NUL, then one more NUL."""
    body = b"".join(str(p).encode("utf-16-le") + b"\0\0" for p in paths) + b"\0\0"
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + body


def parse_dropfiles(data: bytes) -> list[str]:
    """The paths in a ``DROPFILES`` block (wide or ANSI)."""
    if len(data) < 20:
        return []
    offset, _x, _y, _nc, wide = struct.unpack_from("<IiiII", data)
    if offset >= len(data):
        return []
    body = data[offset:]
    if wide:
        text = body.decode("utf-16-le", "replace")
    else:
        text = body.decode("mbcs" if sys.platform == "win32" else "latin-1", "replace")
    paths = []
    for item in text.split("\0"):
        if not item:
            break
        paths.append(item)
    return paths


def _image(data: bytes):
    from PIL import Image
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def to_png(data: bytes) -> bytes:
    """Any image PIL reads (PNG, JPEG, TIFF, BMP) as PNG bytes (PNG stays as it is)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data
    image = _image(data)
    if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
        image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def dib_from_image(data: bytes) -> bytes:
    """A ``CF_DIB`` (a BMP file without its 14-byte file header) of an image: 32 bits a pixel with an
    alpha channel, else 24."""
    image = _image(data)
    image = image.convert("RGBA" if "A" in image.getbands() or image.mode == "P" else "RGB")
    out = io.BytesIO()
    image.save(out, "BMP")
    return out.getvalue()[14:]


def png_from_dib(dib: bytes) -> bytes:
    """A ``CF_DIB`` / ``CF_DIBV5`` as PNG: the BMP file header put back in front, read with PIL."""
    if len(dib) < 40:
        raise ValueError("DIB too short")
    header_size, = struct.unpack_from("<I", dib, 0)
    bits, compression = struct.unpack_from("<HI", dib, 14)
    used, = struct.unpack_from("<I", dib, 32)
    colors = used or (1 << bits if bits <= 8 else 0)
    masks = 12 if compression == 3 and header_size == 40 else 0  # BI_BITFIELDS after a plain header
    offset = 14 + header_size + masks + colors * 4
    head = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, offset)
    image = _image(head + dib)
    if image.mode == "RGBA" and image.getchannel("A").getextrema() == (0, 0):
        image = image.convert("RGB")  # a 32-bit bitmap with no alpha (its bytes 0): opaque, not invisible
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def trim_png(data: bytes) -> bytes:
    """A PNG read off a clipboard handle (GlobalSize may round up): cut after its IEND chunk."""
    end = data.rfind(b"IEND")
    return data[:end + 8] if end >= 12 and data[:8] == b"\x89PNG\r\n\x1a\n" else data


def file_uris(paths: list[str]) -> list[str]:
    return ["file://" + quote(str(Path(p).as_posix())) for p in paths]


def paths_from_uris(text: str) -> list[str]:
    """``text/uri-list`` (or GNOME's ``x-special/gnome-copied-files``: "copy" first) -> local paths."""
    paths = []
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line in ("copy", "cut"):
            continue
        parsed = urlparse(line)
        if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
            paths.append(unquote(parsed.path))
    return paths


def describe_files(paths: list[str]) -> list[dict]:
    """The host's copied files for the viewer: path, name, size and whether a folder."""
    out = []
    for path in paths[:MAX_FILES]:
        try:
            info = os.stat(path)
        except OSError:
            continue
        is_dir = os.path.isdir(path)
        out.append({"path": str(path), "name": os.path.basename(os.path.normpath(str(path))) or str(path),
                    "size": 0 if is_dir else int(info.st_size), "dir": is_dir})
    return out


def digest(item: dict | None) -> str | None:
    """A short fingerprint of clipboard contents (``read()``'s dict): echo suppression compares them."""
    if not item:
        return None
    h = hashlib.sha256(item.get("kind", "").encode())
    if item.get("kind") == "text":
        h.update(item.get("text", "").replace("\r\n", "\n").encode("utf-8", "replace"))
    elif item.get("kind") == "image":
        h.update(item.get("data") or b"")
    elif item.get("kind") == "files":
        h.update("\0".join(os.path.normcase(os.path.normpath(p)) for p in item.get("paths", [])).encode("utf-8", "replace"))
    return h.hexdigest()


# --------------------------------------------------------------------------- the paste folder

def _is_link(path: str) -> bool:
    """A symlink, or (Windows) a junction / any reparse point."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    import stat
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _shared_windows_temp(path: str) -> bool:
    """``path`` lies in the Windows folder's own Temp (writable for every user)."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or "C:\\Windows"
    shared = os.path.normcase(os.path.normpath(os.path.join(root, "Temp")))
    target = os.path.normcase(os.path.normpath(path))
    return target == shared or target.startswith(shared + os.sep)


def _pid_alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        return True  # unknown: leave it


class ClipDir:
    """The folder the viewer uploads files into before it pastes them here (the hello's ``clip_dir``).

    ``<temp>/agent-nexus-clip[-<uid>]/<pid>-<random>``: one per session, created by :meth:`create`, removed
    by :meth:`remove` (session end); :meth:`create` first removes what earlier sessions left (their process
    is gone, or this process no longer has them open). :meth:`check` accepts only paths inside it, with no
    symlink or junction on the way. ``base`` is for tests."""

    #: the session folders this process has open (another session of this process keeps its own)
    open_dirs: set[str] = set()
    _lock = threading.Lock()

    def __init__(self, base: str | Path | None = None):
        if base is None:
            name = "agent-nexus-clip" + (f"-{os.getuid()}" if hasattr(os, "getuid") else "")
            # Windows: the user's own temp (its ACL keeps other users out), never a shared one (see create).
            # When running as LocalSystem service (no user LOCALAPPDATA, temp points to C:\Windows\Temp),
            # use Agent Nexus's own protected data directory instead of disabling file paste.
            local = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
            candidate = (Path(local) / "Temp" if local else Path(tempfile.gettempdir())) / name
            if sys.platform == "win32" and _shared_windows_temp(str(candidate)):
                candidate = paths.default_root() / "clip-tmp"
            base = candidate
        self.base = Path(base)
        self.path: Path | None = None

    def _sweep(self) -> None:
        """What earlier sessions left: decided and removed under the lock, so that a folder another session
        of this process is creating (in ``open_dirs`` before it exists) is never taken for a left one."""
        with self._lock:
            try:
                entries = list(os.scandir(self.base))
            except OSError:
                return
            for entry in entries:
                full = os.path.join(self.base, entry.name)
                pid_text = entry.name.split("-", 1)[0]
                if not pid_text.isdigit():
                    continue
                pid = int(pid_text)
                mine = pid == os.getpid()
                if mine and full in self.open_dirs:
                    continue
                if mine or not _pid_alive(pid):
                    _remove(full)

    def create(self) -> Path:
        base = str(self.base)
        if sys.platform == "win32" and _shared_windows_temp(base):
            # C:\Windows\Temp (a session running as LocalSystem): any user may create folders there, with an
            # ACL of their own, and swap what is uploaded; files are not pasted rather than risk that
            raise ClipError("没有受保护的临时文件夹（系统账户）")
        if _is_link(base):
            raise ClipError("剪贴板临时文件夹是符号链接，已拒绝")
        os.makedirs(base, mode=0o700, exist_ok=True)
        if hasattr(os, "getuid"):
            info = os.lstat(base)
            if info.st_uid != os.getuid():
                raise ClipError("剪贴板临时文件夹属于别的用户，已拒绝")
        self._sweep()
        path = os.path.join(base, f"{os.getpid()}-{secrets.token_hex(4)}")
        with self._lock:
            self.open_dirs.add(path)  # before it exists: another session's sweep leaves it alone
        try:
            os.mkdir(path, 0o700)
        except BaseException:
            with self._lock:
                self.open_dirs.discard(path)
            raise
        _let_login_read(path)
        self.path = Path(path)
        return self.path

    def remove(self) -> None:
        if self.path is None:
            return
        path, self.path = str(self.path), None
        with self._lock:
            self.open_dirs.discard(path)
        _remove(path)

    def check(self, path: str) -> str:
        """``path`` when it lies inside this session's folder and exists, with no link on the way; else
        :class:`ClipError`."""
        if self.path is None:
            raise ClipError("没有剪贴板临时文件夹")
        if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
            raise ClipError("路径无效")
        base = os.path.normpath(str(self.path))
        target = os.path.normpath(path)
        try:
            common = os.path.commonpath([os.path.normcase(base), os.path.normcase(target)])
        except ValueError:
            common = ""
        if common != os.path.normcase(base) or os.path.normcase(target) == os.path.normcase(base):
            raise ClipError("只能粘贴上传到剪贴板文件夹里的文件")
        rel = os.path.relpath(target, base)
        current = base
        for part in rel.split(os.sep):
            if part in ("", ".", ".."):
                raise ClipError("路径无效")
            current = os.path.join(current, part)
            if _is_link(current):
                raise ClipError("路径中有符号链接，已拒绝")
        if not os.path.exists(target):
            raise ClipError("文件不存在（上传未完成？）")
        return target


def _let_login_read(path: str) -> None:
    """A folder LocalSystem made in someone's session is closed to them (mode 0700 there: SYSTEM and administrators),
    and it is their file manager that copies the files out: they may read it."""
    if sys.platform != "win32":
        return
    from . import winsession
    if not winsession.is_system():
        return
    try:
        domain, user = winsession.session_user(winsession.process_session(os.getpid()))
        if user:
            _run(["icacls", path, "/grant", f"{domain}\\{user}:(OI)(CI)RX" if domain else f"{user}:(OI)(CI)RX"], timeout=15)
    except (OSError, ClipError, subprocess.SubprocessError) as exc:
        log.warning("remote desktop: the login may not be able to read pasted files (%s)", exc)


def _remove(path: str) -> None:
    """Remove a folder (a link is unlinked, never followed: rmtree does not follow links inside)."""
    with contextlib.suppress(OSError):
        if _is_link(path):
            os.unlink(path)
            return
        shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------- backends

class WindowsClipboard:
    """The Windows clipboard through ctypes (see the module docstring). Every call on one thread."""

    features = FEATURES
    hashed = False

    CF_UNICODETEXT, CF_DIB, CF_HDROP, CF_DIBV5 = 13, 8, 15, 17
    GMEM_MOVEABLE = 0x0002

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        k = self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        H, UINT, BOOL = wintypes.HANDLE, wintypes.UINT, wintypes.BOOL
        for fn, args, res in (
            (u.OpenClipboard, [wintypes.HWND], BOOL), (u.CloseClipboard, [], BOOL), (u.EmptyClipboard, [], BOOL),
            (u.GetClipboardData, [UINT], H), (u.SetClipboardData, [UINT, H], H),
            (u.IsClipboardFormatAvailable, [UINT], BOOL), (u.RegisterClipboardFormatW, [wintypes.LPCWSTR], UINT),
            (u.GetClipboardSequenceNumber, [], wintypes.DWORD),
            (u.CreateWindowExW, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                 wintypes.HINSTANCE, wintypes.LPVOID], wintypes.HWND),
            (u.DestroyWindow, [wintypes.HWND], BOOL),
            (k.GlobalAlloc, [UINT, ctypes.c_size_t], H), (k.GlobalLock, [H], ctypes.c_void_p),
            (k.GlobalUnlock, [H], BOOL), (k.GlobalSize, [H], ctypes.c_size_t), (k.GlobalFree, [H], H),
        ):
            fn.argtypes, fn.restype = args, res
        self.CF_PNG = u.RegisterClipboardFormatW("PNG")
        self.CF_DROPEFFECT = u.RegisterClipboardFormatW("Preferred DropEffect")
        self.HWND_MESSAGE = wintypes.HWND(-3)

    def close(self) -> None:
        pass

    def counter(self):
        self._sync_desktop()
        return int(self.user32.GetClipboardSequenceNumber())

    @staticmethod
    def _sync_desktop() -> None:
        """Keep the clipboard worker thread attached to the active input desktop (Windows service / lock-unlock)."""
        try:
            from . import winsession
            winsession.sync_input_desktop()
        except Exception:
            pass

    @contextlib.contextmanager
    def _open(self, hwnd=None):
        self._sync_desktop()
        for _ in range(OPEN_TRIES):
            if self.user32.OpenClipboard(hwnd):
                break
            time.sleep(OPEN_PAUSE)
        else:
            raise ClipError("剪贴板被其他程序占用")
        try:
            yield
        finally:
            self.user32.CloseClipboard()

    def _put(self, fmt: int, data: bytes) -> None:
        k = self.kernel32
        handle = k.GlobalAlloc(self.GMEM_MOVEABLE, max(1, len(data)))
        if not handle:
            raise ClipError("内存不足")
        pointer = k.GlobalLock(handle)
        if not pointer:
            k.GlobalFree(handle)
            raise ClipError("内存不足")
        try:
            self.ctypes.memmove(pointer, data, len(data))
        finally:
            k.GlobalUnlock(handle)
        if not self.user32.SetClipboardData(fmt, handle):
            k.GlobalFree(handle)  # still ours: the clipboard did not take it
            raise ClipError("写入剪贴板失败")

    def _get(self, fmt: int) -> bytes | None:
        handle = self.user32.GetClipboardData(fmt)
        if not handle:
            return None
        k = self.kernel32
        size = k.GlobalSize(handle)
        pointer = k.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return self.ctypes.string_at(pointer, size)
        finally:
            k.GlobalUnlock(handle)

    def _replace(self, items: list[tuple[int, bytes]]) -> None:
        # EmptyClipboard makes the window that opened the clipboard its owner (with none, SetClipboardData may
        # fail). This thread pumps no messages, so a window kept alive would stall the next program that empties
        # the clipboard (WM_DESTROYCLIPBOARD is sent to the owner): a message-only window just for this write,
        # destroyed right after (the data stays: nothing here is delay-rendered)
        u = self.user32
        hwnd = u.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, self.HWND_MESSAGE, None, None, None)
        if not hwnd:
            raise ClipError("无法打开剪贴板")
        try:
            with self._open(hwnd):
                if not u.EmptyClipboard():
                    raise ClipError("清空剪贴板失败")
                for fmt, data in items:
                    self._put(fmt, data)
        finally:
            u.DestroyWindow(hwnd)

    def write_text(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        self._replace([(self.CF_UNICODETEXT, text.encode("utf-16-le") + b"\0\0")])

    def write_image(self, png: bytes) -> None:
        self._replace([(self.CF_PNG, png), (self.CF_DIB, dib_from_image(png))])

    def write_files(self, paths: list[str]) -> None:
        self._replace([(self.CF_HDROP, dropfiles(paths)), (self.CF_DROPEFFECT, struct.pack("<I", 1))])

    def read(self) -> dict | None:
        avail = self.user32.IsClipboardFormatAvailable
        with self._open():
            if avail(self.CF_HDROP):
                data = self._get(self.CF_HDROP)
                if data:
                    return {"kind": "files", "paths": parse_dropfiles(data)}
            if avail(self.CF_UNICODETEXT):
                data = self._get(self.CF_UNICODETEXT)
                if data is not None:
                    text = data.decode("utf-16-le", "replace").split("\0", 1)[0]
                    return {"kind": "text", "text": text.replace("\r\n", "\n")}
            if avail(self.CF_PNG):
                data = self._get(self.CF_PNG)
                if data:
                    return {"kind": "image", "data": trim_png(data)}
            # CF_DIB first: the DIBV5 Windows makes from a 32-bit bitmap has an alpha mask over alpha bytes of 0
            for fmt in (self.CF_DIB, self.CF_DIBV5):
                if avail(fmt):
                    data = self._get(fmt)
                    if data:
                        return {"kind": "image", "dib": data}
        return None


class MacClipboard:
    """``NSPasteboard`` (pyobjc AppKit)."""

    features = FEATURES
    hashed = False

    def __init__(self):
        import AppKit
        import objc
        self.AppKit, self.objc = AppKit, objc
        self.board = AppKit.NSPasteboard.generalPasteboard()

    def close(self) -> None:
        pass

    def counter(self):
        return int(self.board.changeCount())

    def write_text(self, text: str) -> None:
        with self.objc.autorelease_pool():
            self.board.clearContents()
            if not self.board.setString_forType_(text, self.AppKit.NSPasteboardTypeString):
                raise ClipError("写入剪贴板失败")

    def write_image(self, png: bytes) -> None:
        from Foundation import NSData
        tiff = io.BytesIO()
        _image(png).save(tiff, "TIFF")
        with self.objc.autorelease_pool():
            self.board.clearContents()
            self.board.setData_forType_(NSData.dataWithBytes_length_(png, len(png)), self.AppKit.NSPasteboardTypePNG)
            raw = tiff.getvalue()
            self.board.setData_forType_(NSData.dataWithBytes_length_(raw, len(raw)), self.AppKit.NSPasteboardTypeTIFF)

    def write_files(self, paths: list[str]) -> None:
        with self.objc.autorelease_pool():
            self.board.clearContents()
            if not self.board.writeObjects_([self.AppKit.NSURL.fileURLWithPath_(p) for p in paths]):
                raise ClipError("写入剪贴板失败")

    def read(self) -> dict | None:
        from .vnc_mac import data_bytes
        AppKit = self.AppKit
        with self.objc.autorelease_pool():
            urls = self.board.readObjectsForClasses_options_(
                [AppKit.NSURL], {"NSPasteboardURLReadingFileURLsOnlyKey": True})
            if urls:
                return {"kind": "files", "paths": [str(u.path()) for u in urls]}
            text = self.board.stringForType_(AppKit.NSPasteboardTypeString)
            if text is not None:
                return {"kind": "text", "text": str(text)}
            for kind in (AppKit.NSPasteboardTypePNG, AppKit.NSPasteboardTypeTIFF):
                data = self.board.dataForType_(kind)
                if data is not None:
                    return {"kind": "image", "data": data_bytes(data)}
        return None


def _run(argv: list[str], data: bytes | None = None, timeout: float = 5.0, env=None) -> bytes:
    done = subprocess.run(argv, input=data, stdout=subprocess.PIPE if data is None else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=timeout, env=env, check=False)
    if done.returncode != 0:
        raise ClipError("剪贴板工具出错")
    return done.stdout or b""


def _applescript_text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class MacScriptClipboard:
    """macOS without pyobjc: pbcopy / pbpaste / osascript. Reads back only text; the counter is a hash."""

    features = FEATURES
    hashed = True
    ENV = {**paths.clean_env(), "LANG": "en_US.UTF-8", "LC_CTYPE": "UTF-8"}

    def close(self) -> None:
        pass

    def counter(self):
        try:
            info = _run(["osascript", "-e", "clipboard info"], env=self.ENV)
            text = _run(["pbpaste"], env=self.ENV)
        except Exception:
            return None
        return hashlib.sha256(info + b"\0" + text).hexdigest()

    def write_text(self, text: str) -> None:
        _run(["pbcopy"], text.encode("utf-8"), env=self.ENV)

    def write_image(self, png: bytes) -> None:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
            handle.write(png)
        try:
            script = f"set the clipboard to (read (POSIX file {_applescript_text(handle.name)}) as «class PNGf»)"
            _run(["osascript", "-e", script])
        finally:
            with contextlib.suppress(OSError):
                os.unlink(handle.name)

    def write_files(self, paths: list[str]) -> None:
        items = ", ".join(f"POSIX file {_applescript_text(p)}" for p in paths)
        _run(["osascript", "-e", f"set the clipboard to {{{items}}}"])

    def read(self) -> dict | None:
        try:
            return {"kind": "text", "text": _run(["pbpaste"], env=self.ENV).decode("utf-8", "replace")}
        except Exception:
            return None


TEXT_TYPES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "STRING", "TEXT")
FILE_TYPES = ("x-special/gnome-copied-files", "text/uri-list")


class LinuxClipboard:
    """wl-copy / wl-paste (Wayland) or xclip (X11). No change counter: contents are hashed."""

    features = FEATURES
    hashed = True

    def __init__(self, tool: str):
        self.tool = tool
        self.last = None

    def close(self) -> None:
        pass

    def _types(self) -> list[str]:
        if self.tool == "wl":
            out = _run(["wl-paste", "--list-types"])
        elif self.tool == "xsel":
            return ["UTF8_STRING"]
        else:
            out = _run(["xclip", "-selection", "clipboard", "-o", "-t", "TARGETS"])
        return [line.strip() for line in out.decode("utf-8", "replace").splitlines() if line.strip()]

    def _get(self, kind: str) -> bytes:
        if self.tool == "wl":
            return _run(["wl-paste", "--no-newline", "--type", kind], timeout=10)
        if self.tool == "xsel":
            return _run(["xsel", "--clipboard", "--output"], timeout=10)
        return _run(["xclip", "-selection", "clipboard", "-o", "-t", kind], timeout=10)

    def _set(self, kind: str, data: bytes) -> None:
        if self.tool == "wl":
            _run(["wl-copy", "--type", kind], data)
        elif self.tool == "xsel":
            _run(["xsel", "--clipboard", "--input"], data)
        else:
            _run(["xclip", "-selection", "clipboard", "-t", kind, "-i"], data)

    def counter(self):
        """A fingerprint of the contents (read whole: there is no counter); they stay in ``last`` for the
        poll that follows, so they are not read twice."""
        try:
            self.last = self.read()
        except Exception:
            self.last = None
            return None
        return digest(self.last) or ""

    def write_text(self, text: str) -> None:
        self._set("text/plain;charset=utf-8" if self.tool == "wl" else "UTF8_STRING", text.encode("utf-8"))

    def write_image(self, png: bytes) -> None:
        self._set("image/png", png)

    def write_files(self, paths: list[str]) -> None:
        uris = file_uris(paths)
        if "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
            self._set("x-special/gnome-copied-files", ("copy\n" + "\n".join(uris)).encode("utf-8"))
        else:
            self._set("text/uri-list", ("\r\n".join(uris) + "\r\n").encode("utf-8"))

    def read(self) -> dict | None:
        try:
            types = self._types()
        except Exception:
            return None
        for kind in FILE_TYPES:
            if kind in types:
                paths = paths_from_uris(self._get(kind).decode("utf-8", "replace"))
                if paths:
                    return {"kind": "files", "paths": paths}
        for kind in TEXT_TYPES:
            if kind in types:
                return {"kind": "text", "text": self._get(kind).decode("utf-8", "replace")}
        if "image/png" in types:
            return {"kind": "image", "data": self._get("image/png")}
        return None


def open_clipboard(platform: str | None = None):
    """This OS's clipboard backend, or None (no clipboard here: the hello offers no clip-* feature).
    Called on the clipboard thread."""
    platform = platform or sys.platform
    try:
        if platform == "win32":
            return WindowsClipboard()
        if platform == "darwin":
            try:
                return MacClipboard()
            except ImportError:
                return MacScriptClipboard() if shutil.which("pbcopy") else None
        # xclip first, through XWayland too: on a compositor without the data-control protocol (GNOME) every
        # wl-paste needs focus, and the poll would make a surface flash on the host every second
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            return LinuxClipboard("xclip")
        if os.environ.get("DISPLAY") and shutil.which("xsel"):
            return LinuxClipboard("xsel")
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy") and shutil.which("wl-paste"):
            return LinuxClipboard("wl")
    except Exception as exc:
        log.warning("remote desktop: no clipboard here (%s)", exc)
    return None


# --------------------------------------------------------------------------- the session's bridge

class ClipBridge:
    """One session's clipboard: a thread of its own, the paste folder, echo suppression.

    ``opener`` (a backend factory, run on the clipboard thread) and ``clip_dir`` are for tests.
    :meth:`start` opens the backend (and the folder when ``with_dir``); :meth:`apply` carries out a viewer's
    ``clip`` message; :meth:`poll` returns the host's new clipboard contents as a ``clip`` message, or None --
    never the contents this session itself just put there (the counter right after its own write, and the
    fingerprint of what it wrote, are both remembered)."""

    def __init__(self, opener=None, clip_dir: ClipDir | None = None):
        self._opener = opener or open_clipboard
        self.thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anx-vnc-clip")
        self.backend = None
        self.clip_dir = clip_dir
        self.started = False
        self.dir_ok = False
        self.seen = None
        self.read_fails = 0
        self.own = None
        self.own_digest = None
        self._start_lock = asyncio.Lock()

    @property
    def features(self) -> list[str]:
        if self.backend is None:
            return []
        out = [f for f in getattr(self.backend, "features", FEATURES)]
        if "clip-files" in out and not self.dir_ok:
            out.remove("clip-files")
        return out

    @property
    def interval(self) -> float:
        return POLL_S_HASHED if getattr(self.backend, "hashed", False) else POLL_S

    async def _call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.thread, fn, *args)

    async def start(self, with_dir: bool = True) -> None:
        async with self._start_lock:
            if not self.started:
                self.started = True
                self.backend = await self._call(self._opener)
                if self.backend is not None:
                    with contextlib.suppress(Exception):
                        self.seen = await self._call(self.backend.counter)
            if with_dir and not self.dir_ok and self.backend is not None:
                if self.clip_dir is None:
                    self.clip_dir = ClipDir()
                try:
                    await self._call(self.clip_dir.create)
                    self.dir_ok = True
                except Exception as exc:
                    log.warning("remote desktop: no paste folder (%s); pasting files is off", exc)

    def _write(self, kind: str, value) -> None:
        backend = self.backend
        getattr(backend, f"write_{kind}")(value)
        self.own_digest = digest({"kind": kind, "text": value} if kind == "text" else
                                 {"kind": kind, "data": value} if kind == "image" else
                                 {"kind": kind, "paths": value})
        with contextlib.suppress(Exception):
            self.own = self.seen = backend.counter()

    async def set_text(self, text: str) -> None:
        """Legacy ClientCutText (no extension): the text on the clipboard, errors only logged."""
        await self.start(with_dir=False)
        if self.backend is None:
            return
        try:
            await self._call(self._write, "text", text)
        except Exception as exc:
            log.info("remote desktop: clipboard text not set (%s)", exc)

    async def apply(self, message: dict) -> dict:
        """A viewer's ``clip`` -> ``clip-ok`` / ``clip-error`` (with its id)."""
        ident = message.get("id")
        try:
            await self.start()
            if self.backend is None:
                raise ClipError("这台设备的剪贴板不可用")
            kind = message.get("kind")
            if kind == "text":
                text = message.get("text")
                if not isinstance(text, str):
                    raise ClipError("内容无效")
                await self._call(self._write, "text", text)
            elif kind == "image":
                if message.get("mime") not in ("image/png", "image/jpeg"):
                    raise ClipError("只支持 PNG 和 JPEG 图片")
                try:
                    data = base64.b64decode(message.get("data") or "", validate=True)
                except Exception:
                    raise ClipError("图片数据无效") from None
                if not data or len(data) > MAX_IMAGE:
                    raise ClipError("图片太大（上限 16 MB）" if data else "图片数据无效")
                try:
                    png = await self._call(to_png, data)
                except Exception:
                    raise ClipError("图片无法解码") from None
                await self._call(self._write, "image", png)
            elif kind == "files":
                if not self.dir_ok:
                    raise ClipError("这台设备不能粘贴文件")
                paths = message.get("paths")
                if not isinstance(paths, list) or not paths or len(paths) > MAX_FILES:
                    raise ClipError("文件列表无效")
                checked = await self._call(lambda: [self.clip_dir.check(p) for p in paths])
                await self._call(self._write, "files", checked)
            else:
                raise ClipError("不支持的剪贴板内容")
        except ClipError as exc:
            return {"t": "clip-error", "id": ident, "error": str(exc)}
        except Exception as exc:
            log.warning("remote desktop: clipboard write failed (%s)", exc)
            return {"t": "clip-error", "id": ident, "error": "写入剪贴板失败"}
        return {"t": "clip-ok", "id": ident}

    def _poll(self) -> dict | None:
        backend = self.backend
        count = backend.counter()
        if count is None or count == self.seen:
            return None
        if count == self.own:
            self.seen = count
            return None  # the session's own write
        try:
            item = backend.last if getattr(backend, "hashed", False) and hasattr(backend, "last") else backend.read()
        except Exception:
            # right after a copy the copying program may still hold the clipboard: the next tick reads again
            # (a few times: contents that never read are let go)
            self.read_fails += 1
            if self.read_fails >= READ_TRIES:
                self.seen, self.read_fails = count, 0
            raise
        self.seen, self.read_fails = count, 0
        if not item or digest(item) == self.own_digest:
            return None
        self.own_digest = None  # a copy made here since: the same contents again count as new
        return self._message(item)

    @staticmethod
    def _message(item: dict) -> dict | None:
        kind = item.get("kind")
        if kind == "text":
            text = item.get("text") or ""
            size = len(text.encode("utf-8", "replace"))
            if size > MAX_TEXT:
                return {"t": "clip", "kind": "text", "omitted": True, "bytes": size}
            return {"t": "clip", "kind": "text", "text": text}
        if kind == "image":
            data = item.get("data")
            if data is None and item.get("dib"):
                try:
                    data = png_from_dib(item["dib"])
                except Exception:
                    return None
            if not data:
                return None
            if data[:8] != b"\x89PNG\r\n\x1a\n":
                try:
                    data = to_png(data)
                except Exception:
                    return None
            if len(data) > MAX_IMAGE:
                return {"t": "clip", "kind": "image", "omitted": True, "bytes": len(data)}
            return {"t": "clip", "kind": "image", "mime": "image/png", "data": base64.b64encode(data).decode("ascii")}
        if kind == "files":
            files = describe_files(item.get("paths") or [])
            return {"t": "clip", "kind": "files", "files": files} if files else None
        return None

    async def poll(self) -> dict | None:
        if self.backend is None:
            return None
        try:
            return await self._call(self._poll)
        except Exception as exc:
            log.debug("remote desktop: clipboard read failed (%s)", exc)
            return None

    def close(self) -> None:
        """Session end: the paste folder removed, the backend closed (on its thread, after what runs there)."""
        backend, clip_dir = self.backend, self.clip_dir

        def finish():
            if backend is not None:
                with contextlib.suppress(Exception):
                    backend.close()
            if clip_dir is not None:
                clip_dir.remove()
        try:
            self.thread.submit(finish)
        except RuntimeError:
            finish()
        self.thread.shutdown(wait=False)


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8", "replace")).hexdigest()


class FetchedFiles:
    """Files another device's desktop brought to this login (server_copies.py): a folder for them, then its clipboard."""

    def __init__(self, bridge: ClipBridge | None = None):
        self.bridge = bridge or ClipBridge()
        self.folders: list[str] = []

    async def folder(self) -> str:
        """An empty folder for the next files. The one before stays (a paste may still read it), older ones go."""
        kept = self.bridge.clip_dir
        if self.bridge.dir_ok and not (kept and kept.path and kept.path.is_dir()):
            self.bridge.dir_ok = False  # the system cleaned its temporary files
        await self.bridge.start()
        if self.bridge.backend is None or not self.bridge.dir_ok:
            raise ClipError("这台电脑的剪贴板放不了文件")
        path = os.path.join(str(self.bridge.clip_dir.path), secrets.token_hex(4))
        os.mkdir(path)  # it inherits who may read the session's folder
        self.folders.append(path)
        while len(self.folders) > 2:
            await asyncio.to_thread(_remove, self.folders.pop(0))
        return path

    async def put(self, folder: str, expect: str = "") -> dict:
        """What lies in ``folder`` (one of :meth:`folder`) on the clipboard. ``expect``: only while it holds the text with
        that SHA-256 -- not over something the person copied while the files were on their way (``{"kept": true}``)."""
        if folder not in self.folders:
            raise ClipError("路径无效")
        paths = [os.path.join(folder, name) for name in sorted(await asyncio.to_thread(os.listdir, folder))]
        if expect and self.bridge.backend is not None:
            with contextlib.suppress(Exception):
                now = await self.bridge._call(self.bridge.backend.read)
                if now and (now.get("kind") != "text" or text_sha256(now.get("text") or "") != expect):
                    return {"kept": True}
        answer = await self.bridge.apply({"kind": "files", "paths": paths})
        if answer["t"] != "clip-ok":
            raise ClipError(answer["error"])
        return {}

    async def ask(self, do: str, args: dict) -> dict:
        """``folder`` or ``put`` as a message carries them: ``{"ok": …}`` or ``{"error": …}``."""
        try:
            return {"ok": await self.folder() if do == "folder" else await self.put(str(args.get("folder")), str(args.get("expect") or ""))}
        except (ClipError, OSError) as exc:
            return {"error": str(exc)}

    def close(self) -> None:
        self.bridge.close()
