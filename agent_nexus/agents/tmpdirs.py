"""Per-session folders of the agent chat (docs/agent-chat.md §8).

Every chat session gets ONE folder in the run-as account's HOME, ``~/.agent-nexus/chats/<key>/`` (``.agent-nexus``,
never ``.anx``: that is the name of Agent Nexus' own protected state folder). ``<key>`` is made when the session is
first opened (a run, or the attachment stage of a new chat), before the CLI has a session id of its own, and the
session metadata maps the CLI's id to it afterwards (``chat`` in sessions.json), so every later run and resume of the
session uses the same folder -- Claude Code keys its transcripts by the working directory.

* ``<key>/`` itself is the session's scratch folder (``$tmpdir``): the CLI's working directory when no project
  folder was chosen or the project is on another device (gateway mode), else only where drafts go.
* ``<key>/.anx/`` holds our internal files: the private ``anx`` (``.bin/``), Claude's approval ``--mcp-config``,
  the attachments (``attachments/``). The model is told not to touch it.

The folders are created for the run-as account (root serving another account: made one level at a time from HOME
with ``O_NOFOLLOW`` and handed over, so a link planted in HOME never makes root create folders elsewhere; Windows
session accounts are granted modify rights). An index in Agent Nexus' own state, ``<root>/.anx/agents/chats.json``,
remembers each folder's CLI, session id and when it was created and last closed.

Cleaning never touches a folder a live run uses (``active()`` -- supplied by the run manager -- names their keys):

* :meth:`TmpDirs.clean` -- one folder, or every folder idle for more than N days;
* :meth:`TmpDirs.clean_session` -- the folders of a deleted session;
* :meth:`TmpDirs.sweep` -- the automatic pass: folders idle for more than 7 days since their last run closed, then
  the oldest ones while the total is over 2 GB, plus ``.anx/wake/*.log`` older than 14 days and the old per-run
  folders (``<root>/.anx/agents/tmp``) 7 days after their run closed. A folder whose session still exists
  (``alive()``, supplied by the hub: the session metadata still lists it) is never swept: it is that session's
  workspace and goes when the session is deleted. A swept folder (its session gone or unknown) is made again at the
  same path if the session is resumed after all.

The age of a folder is its last activity: the newest of its close time and the newest modification inside it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

WINDOWS = sys.platform == "win32"
DAY = 86400.0
KEEP_DAYS = 7
CAP_BYTES = 2 * 1024 ** 3
WAKE_LOG_DAYS = 14
#: A size walk stops counting after this many entries (the size is then a lower bound, ``partial``).
WALK_MAX = 200_000
#: ``~/<HOME_DIR>/chats/<key>``; never ".anx" (Agent Nexus' protected state folder has that name)
HOME_DIR = ".agent-nexus"
CHATS = "chats"
#: our own files inside a session folder: the anx shim, the approval config, the attachments
INTERNAL = ".anx"
_RID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FD_WALK = not WINDOWS and bool(_O_NOFOLLOW) and os.mkdir in getattr(os, "supports_dir_fd", set())


def valid_rid(rid: Any) -> bool:
    return isinstance(rid, str) and bool(_RID.fullmatch(rid)) and rid not in (".", "..")


valid_key = valid_rid


def new_key() -> str:
    """A fresh session folder key (12 hex digits, like a run id)."""
    import secrets
    return secrets.token_hex(6)


def chats_base(home: str | os.PathLike) -> Path:
    """``<home>/.agent-nexus/chats``."""
    return Path(home) / HOME_DIR / CHATS


def key_of(path: Any, base: str | os.PathLike) -> str | None:
    """The key when ``path`` is exactly a session folder ``<base>/<key>`` (no link resolution), else None."""
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        rel = os.path.relpath(os.path.abspath(os.path.expanduser(path.strip())), os.path.abspath(str(base)))
    except ValueError:  # another drive (Windows)
        return None
    parts = Path(rel).parts
    return parts[0] if len(parts) == 1 and valid_key(parts[0]) else None


def account_owner(account: Any) -> tuple[int, int] | None:
    """``(uid, gid)`` the folders are handed to: only when this process is root serving another POSIX account."""
    if account is None or WINDOWS or getattr(account, "session", None) is not None:
        return None
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    uid, gid = getattr(account, "uid", None), getattr(account, "gid", None)
    if not isinstance(uid, int) or not isinstance(gid, int) or uid == 0:
        return None
    return uid, gid


def make_dirs(home: Path, parts: Iterable[str], owner: tuple[int, int] | None = None) -> Path:
    """Create ``home/<parts...>`` (each 0700). With ``owner`` (root serving another account) one level at a time
    from ``home`` with ``O_NOFOLLOW`` directory descriptors: a link anywhere below HOME is refused (OSError), a new
    folder is handed to ``owner``, an existing one must already be the owner's (or root's)."""
    parts = list(parts)
    path = Path(home).joinpath(*parts)
    if owner is None or not _FD_WALK:
        path.mkdir(parents=True, exist_ok=True)
        if not WINDOWS:
            for depth in range(1, len(parts) + 1):
                try:
                    os.chmod(Path(home).joinpath(*parts[:depth]), 0o700)
                except OSError:
                    pass
        return path
    fd = os.open(str(home), os.O_RDONLY | _O_DIR)
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
                created = True
            except FileExistsError:
                created = False
            child = os.open(part, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if created:
                os.fchown(fd, *owner)
            elif os.fstat(fd).st_uid not in (owner[0], 0):
                raise PermissionError(f"{part} 不属于执行账户")
    finally:
        os.close(fd)
    return path


def open_dir(path: str | os.PathLike, sub: Iterable[str] = (), owner: tuple[int, int] | None = None, *,
             create: bool = True, protect_start: bool = False) -> int | None:
    """A directory descriptor for ``path/<sub...>`` opened without following links (POSIX; None on Windows, where
    callers use plain paths). When ``path`` is a session folder (``<home>/.agent-nexus/chats/<key>``) the walk starts
    at that HOME, so neither ``.agent-nexus``, ``chats`` nor the key may be a link; else at ``path`` itself. Missing
    levels are made (0700, handed to ``owner``) when ``create``; an existing one must be ``owner``'s or root's. A
    path below a session folder (its ``.anx``) is walked from that HOME as well."""
    if not _FD_WALK:
        return None
    path = Path(os.path.abspath(path))
    start, parts, made = path, list(sub), False
    below: list[str] = []
    for folder in (path, *list(path.parents)[:2]):  # the session folder itself, or its .anx / .anx/.bin
        if folder.parent.name == CHATS and folder.parent.parent.name == HOME_DIR and valid_key(folder.name):
            start, parts = folder.parent.parent.parent, [HOME_DIR, CHATS, folder.name, *below, *sub]
            break
        below.insert(0, folder.name)
    else:
        if create:  # not a session folder (a run's own tmpdir): the start itself is made as before
            os.makedirs(start, exist_ok=True)
    fd = os.open(str(start), os.O_RDONLY | _O_DIR | (_O_NOFOLLOW if protect_start else 0))
    try:
        for part in parts:
            made = False
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    made = True
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if owner is not None:
                if made:
                    os.fchown(fd, *owner)
                elif os.fstat(fd).st_uid not in (owner[0], 0):
                    raise PermissionError(f"{part} 不属于执行账户")
        result, fd = fd, -1
        return result
    finally:
        if fd >= 0:
            os.close(fd)


def write_at(dir_fd: int | None, folder: str | os.PathLike, name: str, data: bytes, mode: int = 0o600,
             owner: tuple[int, int] | None = None) -> str:
    """Write ``data`` as ``<folder>/<name>`` (a new file: whatever has that name -- a link, a planted file -- is
    unlinked first, the file is made with ``O_EXCL | O_NOFOLLOW`` relative to ``dir_fd``, its mode and owner set on
    the open descriptor). ``dir_fd`` None (Windows): a plain path write. Returns the file's path."""
    target = os.path.join(str(folder), name)
    if dir_fd is None:
        if os.path.islink(target):
            os.unlink(target)
        with open(target, "wb") as handle:
            handle.write(data)
        if not WINDOWS:
            os.chmod(target, mode)
        return target
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, mode, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchmod(fd, mode)
        if owner is not None:
            os.fchown(fd, *owner)
    finally:
        os.close(fd)
    return target


def _walk_at(fd: int, limit: int, counts: list) -> bool:
    """Size walk below an open directory (links counted, never followed); False when ``limit`` was hit."""
    try:
        entries = list(os.scandir(fd))
    except OSError:
        return True
    for entry in entries:
        counts[3] += 1
        if counts[3] > limit:
            return False
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        counts[2] = max(counts[2], info.st_mtime)
        if stat.S_ISDIR(info.st_mode):
            try:
                child = os.open(entry.name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=fd)
            except OSError:
                continue
            try:
                if not _walk_at(child, limit, counts):
                    return False
            finally:
                os.close(child)
        else:
            counts[1] += 1
            counts[0] += info.st_size
    return True


def measure_at(dir_fd: int, name: str, *, limit: int = WALK_MAX) -> dict:
    """:func:`measure` of ``name`` below an open directory, never through a link (the folder swapped for one in
    between counts as a 0-byte entry)."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return {"size": 0, "files": 0, "updated_at": None, "partial": False}
    if not stat.S_ISDIR(info.st_mode):
        return {"size": info.st_size, "files": 1, "updated_at": info.st_mtime, "partial": False}
    counts = [0, 0, info.st_mtime, 0]
    try:
        fd = os.open(name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return {"size": 0, "files": 0, "updated_at": info.st_mtime, "partial": False}
    try:
        whole = _walk_at(fd, limit, counts)
    finally:
        os.close(fd)
    return {"size": counts[0], "files": counts[1], "updated_at": counts[2], "partial": not whole}


def remove_at(dir_fd: int, name: str) -> bool:
    """Delete ``name`` below an open directory: a link or file is unlinked, a folder removed with
    ``rmtree(dir_fd=...)`` (never follows a link swapped in anywhere below). True when it is gone."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        if stat.S_ISDIR(info.st_mode):
            try:
                shutil.rmtree(name, dir_fd=dir_fd)
            except OSError:  # a read-only folder inside (Go's module cache): writable again, then once more
                _unlock_at(dir_fd, name)
                shutil.rmtree(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _unlock_at(dir_fd: int, name: str, depth: int = 0) -> None:
    """Make the folders of a tree writable again (0700), through descriptors only."""
    if depth > 64:
        return
    try:
        fd = os.open(name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return
    try:
        os.fchmod(fd, 0o700)
        for entry in list(os.scandir(fd)):
            if entry.is_dir(follow_symlinks=False):
                _unlock_at(fd, entry.name, depth + 1)
    except OSError:
        pass
    finally:
        os.close(fd)


#: removal and listing of session folders through descriptors (POSIX with rmtree's dir_fd support)
_FD_REMOVE = _FD_WALK and bool(getattr(shutil.rmtree, "avoids_symlink_attacks", False)) \
    and os.scandir in getattr(os, "supports_fd", set())


def measure(path: Path, *, limit: int = WALK_MAX) -> dict:
    """``{size, files, updated_at, partial}`` of a tree; symlinks are counted, never followed."""
    size = files = seen = 0
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return {"size": 0, "files": 0, "updated_at": None, "partial": False}
    stack = [str(path)]
    partial = False
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    seen += 1
                    if seen > limit:
                        partial = True
                        stack.clear()
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest = max(newest, info.st_mtime)
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(entry.path)
                    else:
                        files += 1
                        size += info.st_size
        except OSError:
            continue
    return {"size": size, "files": files, "updated_at": newest, "partial": partial}


def _force_remove(function: Callable, path: str, _excinfo: Any) -> None:
    """rmtree helper: clear the read-only bit (Windows, git objects) and try once more."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if os.path.isdir(path) else 0))
        function(path)
    except OSError:
        pass


def remove_tree(path: Path) -> bool:
    """Delete ``path`` (a link is unlinked, never followed). True when it is gone."""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_force_remove)
            else:  # pragma: no cover - 3.11
                shutil.rmtree(path, onerror=_force_remove)
    except OSError:
        pass
    return not os.path.lexists(path)


class TmpDirs:
    """``root``: the anx root (the index lives in its ``.anx/agents``). ``home``: the run-as account's HOME (a path,
    or a callable returning it; default ``root``), where the session folders are. ``active()``: the keys live runs
    use."""

    def __init__(self, root: Path, *, home: Path | str | Callable[[], Any] | None = None,
                 active: Callable[[], Iterable[str]] | None = None,
                 alive: Callable[[dict], bool] | None = None,
                 keep_days: float = KEEP_DAYS, cap_bytes: int = CAP_BYTES, wake_log_days: float = WAKE_LOG_DAYS,
                 cache_home: Callable[[], Path] | None = None):
        self.root = Path(root)
        self._home = home
        self._cache_home = cache_home
        #: the per-run folders of 0.8.34 and before (removed by the sweep)
        self.legacy = self.root / ".anx" / "agents" / "tmp"
        self.active = active
        #: (a listed folder) -> True while the session it belongs to still exists: never swept then (§8)
        self.alive = alive
        self.keep_days, self.cap_bytes, self.wake_log_days = keep_days, cap_bytes, wake_log_days
        self.lock = threading.RLock()

    # -- where
    def home(self) -> Path:
        if self._cache_home is not None:
            return self._cache_home()
        value = self._home() if callable(self._home) else self._home
        return Path(value) if value else self.root

    @property
    def index_path(self) -> Path:
        filename = "chats.json"
        if self._cache_home is not None:
            from hashlib import sha256
            loc = os.path.normcase(str(self.home())).encode()
            filename = "chats-" + sha256(loc).hexdigest()[:24] + ".json"
        return self.root / ".anx" / "agents" / filename

    @property
    def base(self) -> Path:
        """``<home>/.agent-nexus/chats``."""
        return chats_base(self.home())

    def path(self, key: str) -> Path:
        if not valid_key(key):
            raise ValueError(f"invalid session folder key: {key!r}")
        return self.base / key

    def internal(self, key: str) -> Path:
        """``<key>/.anx``: our own files (shim, approval config, attachments)."""
        return self.path(key) / INTERNAL

    def key_of(self, path: Any) -> str | None:
        return key_of(path, self.base)

    def _chats_fd(self) -> int | None:
        """``~/.agent-nexus/chats`` opened without following links (None: Windows, or it is missing / a link)."""
        if not _FD_REMOVE:
            return None
        try:
            return open_dir(self.home(), [HOME_DIR, CHATS], create=False, protect_start=self._cache_home is not None)
        except OSError:
            return None

    def _base_safe(self) -> bool:
        """Neither ``~/.agent-nexus`` nor its ``chats`` is a link (removal never reaches through one)."""
        home = self.home()
        def linked(p):
            try:
                info = p.lstat()
                return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
            except FileNotFoundError:
                return False
            except OSError:
                return True
        return not any(linked(p) for p in (home, home / HOME_DIR, home / HOME_DIR / CHATS))

    # -- index
    def _load(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        chats = raw.get("chats") if isinstance(raw, dict) else None
        return {k: dict(v) for k, v in (chats or {}).items() if isinstance(v, dict) and valid_key(k)}

    def _save(self, chats: dict[str, dict]) -> None:
        try:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.index_path.with_name(f".chats.json.{os.getpid()}.{threading.get_ident()}.tmp")
            temporary.write_text(json.dumps({"version": 2, "chats": chats}, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
            os.replace(temporary, self.index_path)
        except OSError:
            pass

    def _active(self) -> set[str]:
        if not self.active:
            return set()
        try:
            return {str(key) for key in self.active() or ()}
        except Exception:  # noqa: BLE001 - an unknown state means "nothing is known to be active"
            return set()

    def entry(self, key: str) -> dict:
        with self.lock:
            return dict(self._load().get(key, {}))

    def key_for(self, session: str, kind: str | None = None) -> str | None:
        """The folder the index remembers for ``session`` (the newest one), or None."""
        if not isinstance(session, str) or not session:
            return None
        with self.lock:
            chats = self._load()
        found = [(meta.get("created_at") or 0, key) for key, meta in chats.items() if meta.get("session") == session
                 and (not kind or not meta.get("kind") or meta.get("kind") == kind)]
        return max(found)[1] if found else None

    # -- folders
    def create(self, key: str, account: Any = None, *, kind: str | None = None, session: str | None = None,
               internal: bool = True, remote: str | None = None) -> Path:
        """Create (or reuse) the session folder ``key`` (and its ``.anx`` unless ``internal`` is False), owned by
        ``account`` (an ``accounts.Account``; ``None`` = this process's user). ``remote``: made for a session that
        runs on another device (gateway mode, §8). Raises ``ValueError`` for a bad key and ``OSError`` when it
        cannot be created."""
        path = self.path(key)
        parts = [HOME_DIR, CHATS, key] + ([INTERNAL] if internal else [])
        with self.lock:
            cache_home = self.home()
            if self._cache_home is not None:
                if not self._base_safe():
                    raise OSError("自定义缓存包含链接或联接点")
                make_dirs(cache_home.parent, [cache_home.name], account_owner(account))
                if not self._base_safe() or any(
                    os.path.islink(p) or bool(getattr(p.lstat(), "st_file_attributes", 0) & 0x400)
                    for p in (path, path / INTERNAL) if os.path.lexists(p)
                ):
                    raise OSError("自定义缓存包含链接或联接点")
            make_dirs(cache_home, parts, account_owner(account))
            if account is not None and getattr(account, "session", None) is not None:
                from .. import accounts
                accounts.hand_over(account, path)
            chats = self._load()
            entry = chats.get(key, {})
            entry.update(created_at=entry.get("created_at") or time.time(), closed_at=None)
            if kind:
                entry["kind"] = kind
            if session:
                entry["session"] = session
            if remote:
                entry["remote"] = remote
            chats[key] = entry
            self._save(chats)
        return path

    def update(self, key: str, **fields: Any) -> None:
        """Remember a folder's ``session`` / ``kind`` once they are known."""
        if not valid_key(key):
            return
        with self.lock:
            chats = self._load()
            entry = chats.setdefault(key, {"created_at": time.time(), "closed_at": None})
            entry.update({k: v for k, v in fields.items() if k in ("session", "kind") and v})
            self._save(chats)

    def close(self, key: str, *, now: float | None = None) -> None:
        """A run of the session ended: its folder is kept for :data:`KEEP_DAYS` days of idleness from now."""
        if not valid_key(key):
            return
        with self.lock:
            chats = self._load()
            if key in chats or os.path.lexists(self.base / key):
                chats.setdefault(key, {"created_at": None})["closed_at"] = time.time() if now is None else now
                self._save(chats)

    # -- listing
    def list(self) -> dict:
        """``{items: [{key, rid, path, size, files, updated_at, created_at, closed_at, session, kind, active}], total}``,
        newest first (``rid``: the same as ``key``, for consoles of 0.8.34)."""
        with self.lock:
            chats = self._load()
        active = self._active()
        items: list[dict] = []
        base = self.base
        fd = self._chats_fd()
        try:
            if fd is not None:
                entries = list(os.scandir(fd))
            else:
                entries = list(os.scandir(base)) if not _FD_REMOVE and self._base_safe() else []
        except OSError:
            entries = []
        try:
            for entry in entries:
                if valid_key(entry.name):
                    items.append(self._item(entry, fd, base, chats.get(entry.name, {}), active))
        finally:
            if fd is not None:
                os.close(fd)
        items.sort(key=lambda item: item["updated_at"] or 0, reverse=True)
        return {"items": items, "total": sum(item["size"] for item in items), "path": str(base)}

    @staticmethod
    def _item(entry: os.DirEntry, fd: int | None, base: Path, meta: dict, active: set[str]) -> dict:
        path = base / entry.name
        if fd is not None:
            measured = measure_at(fd, entry.name)
            if not entry.is_dir(follow_symlinks=False):
                measured = {"size": 0, "files": 0, "updated_at": None, "partial": False}
        else:
            measured = measure(path) if entry.is_dir(follow_symlinks=False) else {"size": 0, "files": 0,
                                                                                    "updated_at": None, "partial": False}
        updated = max(filter(None, (measured["updated_at"], meta.get("closed_at"))), default=None)
        return {"key": entry.name, "rid": entry.name, "path": str(path), "size": measured["size"],
                "files": measured["files"], "partial": measured["partial"], "updated_at": updated,
                "created_at": meta.get("created_at"), "closed_at": meta.get("closed_at"),
                "session": meta.get("session") or "", "kind": meta.get("kind") or "",
                "remote": meta.get("remote") or "", "active": entry.name in active}

    # -- cleaning
    def _remove(self, keys: Iterable[str]) -> list[str]:
        removed: list[str] = []
        with self.lock:
            keys = [k for k in keys if valid_key(k)]
            if keys and _FD_REMOVE:
                # one descriptor of ~/.agent-nexus/chats for the whole pass: a link swapped in for it (or any
                # level) afterwards never redirects the removal (§8)
                fd = self._chats_fd()
                if fd is None:
                    if not os.path.lexists(self.base):
                        removed = keys  # nothing there: only the index is cleaned
                    keys = []
                try:
                    for key in keys:
                        if remove_at(fd, key):
                            removed.append(key)
                finally:
                    if fd is not None:
                        os.close(fd)
            elif keys:
                if not self._base_safe():
                    return []
                base = self.base
                for key in keys:
                    if remove_tree(base / key):
                        removed.append(key)
            if removed:
                chats = self._load()
                for key in removed:
                    chats.pop(key, None)
                self._save(chats)
        return removed

    def remove(self, key: str) -> bool:
        """Delete one session folder unless a live run uses it. True when it is gone."""
        if not valid_key(key) or key in self._active():
            return False
        return bool(self._remove([key]))

    def clean(self, rid: str | None = None, older_than_days: float | None = None, *, now: float | None = None) -> dict:
        """Remove one session folder (``rid``: its key), or every inactive folder idle for more than
        ``older_than_days`` days. ``{removed, freed, rids}`` or an error dict; never raises."""
        try:
            if rid is not None:
                if not valid_key(rid):
                    return {"error": "临时目录的编号不对", "code": "bad_request"}
                if rid in self._active():
                    return {"error": "这个对话还在进行，结束后才能清理它的文件夹", "code": "active"}
                if not os.path.lexists(self.base / rid):
                    self._remove([])
                    return {"error": "这个文件夹已经不存在了", "code": "not_found"}
                size = measure(self.base / rid)["size"]
                removed = self._remove([rid])
                if not removed:
                    return {"error": "文件夹没有删干净，可能有文件正被占用，稍后再试", "code": "busy"}
                return {"removed": 1, "freed": size, "rids": removed}
            if older_than_days is None:
                return {"error": "要指定要清理的文件夹，或清理多少天前的", "code": "bad_request"}
            try:
                days = float(older_than_days)
            except (TypeError, ValueError):
                return {"error": "天数要是数字", "code": "bad_request"}
            if days < 0:
                return {"error": "天数不能是负数", "code": "bad_request"}
            cutoff = (time.time() if now is None else now) - days * DAY
            victims = [item for item in self.list()["items"]
                       if not item["active"] and (item["updated_at"] or 0) < cutoff]
            removed = self._remove(item["key"] for item in victims)
            freed = sum(item["size"] for item in victims if item["key"] in removed)
            return {"removed": len(removed), "freed": freed, "rids": removed}
        except Exception as error:  # noqa: BLE001
            return {"error": f"清理失败：{error}", "code": "failed"}

    def clean_session(self, session: str, kind: str | None = None, keys: Iterable[str] = ()) -> list[str]:
        """Remove the inactive folders of ``session`` (the index's, plus ``keys`` -- the one its metadata names):
        deleting a session takes its folder, attachments and temp files with it (§8, §18). Returns the removed
        keys; never raises."""
        try:
            with self.lock:
                chats = self._load()
            active = self._active()
            victims = [key for key, meta in chats.items() if isinstance(session, str) and session
                       and meta.get("session") == session and key not in active
                       and (not kind or not meta.get("kind") or meta.get("kind") == kind)]
            victims += [k for k in keys if valid_key(k) and k not in active and k not in victims
                        and os.path.lexists(self.base / k)]
            return self._remove(victims)
        except Exception:  # noqa: BLE001
            return []

    def sweep(self, *, now: float | None = None) -> dict:
        """The automatic pass (§8). ``{removed, freed, rids, logs}``; never raises."""
        now = time.time() if now is None else now
        try:
            items = self.list()["items"]
            victims: list[dict] = []
            keep: list[dict] = []
            for item in items:
                if item["active"]:
                    keep.append(item)
                    continue
                if self._alive(item):
                    continue  # its session is still listed: the folder is its workspace, deleted with it (§8)
                # last activity: the close time, or (never closed: a crash, an unknown folder) the newest write
                stale = (item["updated_at"] or 0) < now - self.keep_days * DAY
                (victims if stale else keep).append(item)
            total = sum(item["size"] for item in keep)
            if total > self.cap_bytes:
                for item in sorted((i for i in keep if not i["active"]), key=lambda i: i["updated_at"] or 0):
                    if total <= self.cap_bytes:
                        break
                    victims.append(item)
                    total -= item["size"]
            removed = self._remove(item["key"] for item in victims)
            freed = sum(item["size"] for item in victims if item["key"] in removed)
            self._prune_index()
            legacy = self._sweep_legacy(now)
            return {"removed": len(removed), "freed": freed, "rids": removed, "logs": self.prune_wake_logs(now=now),
                    "legacy": legacy}
        except Exception as error:  # noqa: BLE001
            return {"error": f"自动清理失败：{error}", "code": "failed"}

    def _alive(self, item: dict) -> bool:
        if not self.alive or not item.get("session") or item.get("remote") or item.get("kind") == "remote":
            return False
        try:
            return bool(self.alive(item))
        except Exception:  # noqa: BLE001 - unknown: swept by the usual rules
            return False

    def _sweep_legacy(self, now: float) -> int:
        """The per-run folders of 0.8.34 and before (``<root>/.anx/agents/tmp/<rid>``, index ``tmp.json``): the same
        rule as then -- removed :data:`KEEP_DAYS` days after their run closed (or their newest write); the index and
        the folder go once nothing is left. Returns how many were removed."""
        index = self.root / ".anx" / "agents" / "tmp.json"
        if not os.path.lexists(self.legacy):
            try:
                index.unlink(missing_ok=True)
            except OSError:
                pass
            return 0
        if os.path.islink(self.legacy) or not os.path.isdir(self.legacy):
            remove_tree(self.legacy)
            return 0
        try:
            raw = json.loads(index.read_text(encoding="utf-8"))
            runs = raw.get("runs") if isinstance(raw, dict) and isinstance(raw.get("runs"), dict) else {}
        except (OSError, ValueError):
            runs = {}
        cutoff = now - self.keep_days * DAY
        count = 0
        try:
            entries = list(os.scandir(self.legacy))
        except OSError:
            return 0
        for entry in entries:
            meta = runs.get(entry.name) if isinstance(runs.get(entry.name), dict) else {}
            measured = measure(Path(entry.path)) if entry.is_dir(follow_symlinks=False) else {"updated_at": None}
            closed = meta.get("closed_at") if isinstance(meta.get("closed_at"), (int, float)) else None
            last = max(filter(None, (measured.get("updated_at"), closed)), default=0)
            if last < cutoff and remove_tree(Path(entry.path)):
                count += 1
                runs.pop(entry.name, None)
        try:
            empty = not os.listdir(self.legacy)
        except OSError:
            empty = False
        try:
            if empty:
                os.rmdir(self.legacy)
                index.unlink(missing_ok=True)
            elif count and os.path.exists(index):
                temporary = index.with_name(f".tmp.json.{os.getpid()}.tmp")
                temporary.write_text(json.dumps({"version": 1, "runs": runs}, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
                os.replace(temporary, index)
        except OSError:
            pass
        return count

    def _prune_index(self) -> None:
        """Forget folders that are gone and not active."""
        with self.lock:
            chats = self._load()
            active = self._active()
            base = self.base
            kept = {key: meta for key, meta in chats.items() if key in active or os.path.lexists(base / key)}
            if len(kept) != len(chats):
                self._save(kept)

    def prune_wake_logs(self, *, now: float | None = None) -> int:
        """Delete ``.anx/wake/*.log`` not written for :data:`WAKE_LOG_DAYS` days. Returns how many."""
        cutoff = (time.time() if now is None else now) - self.wake_log_days * DAY
        count = 0
        try:
            entries = list(os.scandir(self.root / ".anx" / "wake"))
        except OSError:
            return 0
        for entry in entries:
            if not entry.name.endswith(".log"):
                continue
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
                    count += 1
            except OSError:
                continue
        return count

    # -- RPC ops (never raise)
    def op_list(self, params: dict | None = None) -> dict:
        try:
            return self.list()
        except Exception as error:  # noqa: BLE001
            return {"error": f"读取会话文件夹失败：{error}", "code": "failed"}

    def op_clean(self, params: dict | None = None) -> dict:
        params = params if isinstance(params, dict) else {}
        key = params.get("key") or params.get("rid")
        return self.clean(str(key) if key else None, params.get("older_than_days"))
