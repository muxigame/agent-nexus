"""The picture on a computer's desktop, for its page in the other computers' device list (docs/ui-spec.md §4.1).

A device makes a small JPEG of the wallpaper its person has set (:func:`picture`) and gives it as a file of its own
name (:data:`PATH`) over the file service every device has; a console keeps the last one it got of each
(:class:`Wallpapers`), so the page has it at once and still has it when the device is off. It is the wallpaper only,
never what is on the screen.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .child import NO_WINDOW

#: what the file service gives the picture for; no path of a file (those are absolute)
PATH = "anx:wallpaper"
#: a page shows it 600 px wide, on a screen with two pixels to one
WIDTH = 1280
QUALITY = 82
#: a console asks a device again this long after it last did
FRESH_S = 600.0
MAX_BYTES = 4 * 1024 * 1024
MAX_SOURCE = 100 * 1024 * 1024

_making = threading.Lock()


class NoWallpaper(OSError):
    """This computer shows no picture: a plain colour, nobody logged in, or a desktop this does not know."""


# -- this computer's own
def _run(argv: list[str], **options) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW, **options)
    except subprocess.SubprocessError as exc:
        raise NoWallpaper(str(exc)) from None
    if done.returncode:
        raise NoWallpaper((done.stderr or done.stdout).strip()[:200])
    return done.stdout


def _windows() -> Path:
    import winreg

    from . import winsession
    appdata, hive, prefix = os.environ.get("APPDATA", ""), winreg.HKEY_CURRENT_USER, ""
    if winsession.is_system():  # the service: the one who is logged on
        session = winsession.user_session()
        scope = winsession.session_logon_scope(session["uid"]) if session else None
        if scope is None:
            raise NoWallpaper("nobody is logged on")
        appdata, hive, prefix = winsession.environment(session["uid"]).get("APPDATA", ""), winreg.HKEY_USERS, f"{scope[0]}\\"
    with winreg.OpenKey(hive, prefix + r"Control Panel\Desktop") as key:
        chosen = winreg.QueryValueEx(key, "WallPaper")[0]
    if not chosen:
        raise NoWallpaper("a plain colour")
    # what Windows itself draws: the slide of a slide show, the picture of the day, a file that is gone since
    drawn = Path(appdata) / r"Microsoft\Windows\Themes\TranscodedWallpaper"
    return drawn if appdata and drawn.is_file() else Path(chosen)


def _mac() -> Path:
    from AppKit import NSScreen, NSWorkspace
    screens = NSScreen.screens()
    url = NSWorkspace.sharedWorkspace().desktopImageURLForScreen_(screens[0]) if screens else None
    if url is None or not url.isFileURL():
        raise NoWallpaper("no picture")
    return Path(url.path())


def _linux() -> Path:
    """GNOME's, asked as the person at the screen (a service runs as root)."""
    from .session_helper import active_session, session_environment
    active = active_session()
    if active is None:
        raise NoWallpaper("nobody is logged in at the screen")
    options: dict = {}
    if active["uid"] != os.geteuid():
        import pwd
        entry = pwd.getpwuid(active["uid"])
        options = {"user": entry.pw_uid, "group": entry.pw_gid, "extra_groups": [], "cwd": "/"}
        env = {"HOME": entry.pw_dir, "USER": entry.pw_name, "PATH": "/usr/bin:/bin"}
    else:
        env = dict(os.environ)
    runtime = f"/run/user/{active['uid']}"
    env |= {"XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"} | (session_environment(active) or {})

    def setting(schema: str, key: str) -> str:
        return _run(["gsettings", "get", schema, key], env=env, **options).strip().strip("'")
    dark = "dark" in setting("org.gnome.desktop.interface", "color-scheme")
    background = "org.gnome.desktop.background"
    if setting(background, "picture-options") == "none":
        raise NoWallpaper("a plain colour")
    chosen = setting(background, "picture-uri-dark" if dark else "picture-uri")
    file = Path(unquote(urlsplit(chosen).path) if chosen.startswith("file:") else chosen)
    if file.suffix == ".xml" and file.is_file():  # several pictures by the time of day: the first
        named = re.search(r">\s*(/[^<]+?)\s*<", file.read_text("utf-8", "replace"))
        file = Path(named[1]) if named else file
    return file


def _shrink(source: Path, target: Path) -> None:
    if sys.platform == "darwin":  # knows HEIC, and decodes outside this process
        _run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", str(QUALITY), "--resampleWidth", str(WIDTH),
              str(source), "--out", str(target)])
        return
    from PIL import Image, UnidentifiedImageError
    try:
        with Image.open(source) as image:
            image.draft("RGB", (WIDTH, WIDTH))
            image = image.convert("RGB")
            image.thumbnail((WIDTH, WIDTH))
            image.save(target, "JPEG", quality=QUALITY)
    except (UnidentifiedImageError, Image.DecompressionBombError, ValueError) as exc:
        raise NoWallpaper(str(exc)) from None


def picture(root: Path) -> Path:
    """This computer's wallpaper as a JPEG under ``root``; made again when another is set. Raises OSError."""
    source = _windows() if sys.platform == "win32" else _mac() if sys.platform == "darwin" else _linux()
    if not source.is_file():
        raise NoWallpaper(f"no such file: {source}")
    info = source.stat()
    if info.st_size > MAX_SOURCE:
        raise NoWallpaper("too big")
    key = hashlib.sha256(f"{source}\0{info.st_mtime_ns}\0{info.st_size}".encode()).hexdigest()[:16]
    folder = Path(root) / "cache" / "wallpaper"
    target = folder / f"own-{key}.jpg"
    with _making:
        if not target.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            part = folder / "own.part.jpg"
            _shrink(source, part)
            for old in folder.glob("own-*.jpg"):
                old.unlink(missing_ok=True)
            part.replace(target)
    return target


# -- the other computers'
class Wallpapers:
    """The last picture this console got of each device. ``fetch(device id)``: its bytes, or None when the device
    has none to show (or is too old to say); raises while it cannot be asked."""

    def __init__(self, root: Path, fetch: Callable[[str], Awaitable[bytes | None]]):
        self.folder = Path(root) / "cache" / "wallpaper"
        self.fetch = fetch
        self.asked: dict[str, float] = {}
        self.asking: dict[str, asyncio.Task] = {}

    def _file(self, device_id: str) -> Path:
        return self.folder / f"{hashlib.sha256(device_id.encode()).hexdigest()[:24]}.jpg"

    async def _ask(self, device_id: str) -> None:
        data = await self.fetch(device_id)
        self.asked[device_id] = time.monotonic()
        file = self._file(device_id)
        if not data or len(data) > MAX_BYTES or not data.startswith(b"\xff\xd8"):
            file.unlink(missing_ok=True)
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        part = file.with_suffix(".part")
        part.write_bytes(data)
        part.replace(file)

    async def get(self, device_id: str) -> Path | None:
        """The picture at once when there is one (a newer one is fetched behind it), else the device's answer."""
        if time.monotonic() - self.asked.get(device_id, float("-inf")) > FRESH_S and device_id not in self.asking:
            task = self.asking[device_id] = asyncio.ensure_future(self._ask(device_id))

            def done(task: asyncio.Task) -> None:
                self.asking.pop(device_id, None)
                task.cancelled() or task.exception()  # it is asked again the next time
            task.add_done_callback(done)
        file = self._file(device_id)
        if not file.is_file() and device_id in self.asking:
            await asyncio.wait([self.asking[device_id]])
        return file if file.is_file() else None
