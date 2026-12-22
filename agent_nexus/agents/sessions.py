"""Session discovery and management for the agent CLIs (docs/agent-chat.md §3, §4, §13).

Runs on the runner device, against the run-as user's HOME (``home``) and environment (``env``):

* Claude Code -- ``~/.claude/projects/<mangled cwd>/<id>.jsonl`` (``$CLAUDE_CONFIG_DIR`` wins). ``cwd`` comes from the
  records; the title is the ``custom-title`` / ``summary`` record, else the first real user message.
* Codex -- ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`` (``$CODEX_HOME`` wins) plus ``archived_sessions/``. The
  ``session_meta`` record gives ``id`` / ``cwd``; titles come from ``session_index.jsonl`` (``thread_name``) first,
  then the first prompt (after the fork point for forked / sub-agent threads). Sub-agent threads (``parent_thread_id``)
  fold into their parent's ``subagents`` count; several rollouts of one thread id are one session.
* DeepSeek Harness (dsh) -- the index ``~/.dsh/storages/session_projcache/sessions/<id>.json`` (``$DSH_HOME`` wins)
  for listing, ``sessions/<encoded cwd>/<id>/session.v4.jsonl.zstd`` for history (zstd is optional). Plain
  ``*.jsonl`` / ``*.json`` files under ``sessions/`` or ``profiles/*/sessions/`` are listed too, parsed leniently.
* Gemini CLI -- ``~/.gemini/tmp/<project>/chats/*.json`` (and ``logs.json``, the per-project prompt log).
* Any other kind (``agents.custom``) -- its ``session_globs``, parsed leniently (``*.jsonl`` / ``*.json``).

Reads are bounded (whole file up to :data:`FULL_SCAN_BYTES`, else head + tail) and summaries are cached by
``(path, mtime, size)``. :func:`read` normalizes a transcript into the unified events of §4. :class:`SessionMeta`
keeps the console's own metadata (alias, pin, archive, hide) in ``<root>/.anx/agents/sessions.json``; the CLI's
files are never modified, and :func:`delete_files` only removes files that the discovery globs matched.

``defs`` is ``{kind: AgentDef}`` from ``registry.definitions()`` -- only ``kind``, ``label`` and ``session_globs`` are
used -- or ``{kind: [glob, ...]}``, or ``None`` for the built-in defaults (:data:`DEFAULT_GLOBS`).
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat as stat_mod
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: Listing: a file up to this size is parsed whole; a larger one only its head and tail.
FULL_SCAN_BYTES = 2 * 1024 * 1024
#: Listing: files not yet in the cache are parsed for at most this long per call; the rest are listed from their
#: names for now (and parsed by a later call), so a first listing of a huge history never hangs the sidebar.
PARSE_BUDGET_S = 5.0
HEAD_BYTES = 512 * 1024
TAIL_BYTES = 256 * 1024
#: History: at most this much of a transcript is read (the newest part when larger).
READ_BYTES = 32 * 1024 * 1024
#: A JSON (not JSONL) session file larger than this is not parsed for the listing.
JSON_MAX_BYTES = 16 * 1024 * 1024
INDEX_MAX_BYTES = 8 * 1024 * 1024
CACHE_SIZE = 4000
TITLE_MAX = 80
TEXT_MAX = 20000
OUTPUT_MAX = 4000
INPUT_STR_MAX = 2000
DIFF_MAX = 8000
META_MAX_ENTRIES = 5000
ALIAS_MAX = 200

DEFAULT_LABELS = {"claude": "Claude Code", "codex": "Codex", "dsh": "DeepSeek Harness", "gemini": "Gemini CLI"}
KIND_ORDER = ("claude", "codex", "dsh", "gemini")

#: Built-in discovery globs, relative to HOME (same shape as ``AgentDef.session_globs``).
DEFAULT_GLOBS: dict[str, list[str]] = {
    "claude": [".claude/projects/*/*.jsonl"],
    "codex": [".codex/sessions/*/*/*/rollout-*.jsonl"],
    "dsh": [".dsh/sessions/*/*/session.v*.jsonl.zstd", ".dsh/storages/session_projcache/sessions/*.json"],
    "gemini": [".gemini/tmp/*/chats/*.json", ".gemini/tmp/*/logs.json"],
}
#: Always searched for these kinds in addition to the registry's globs (archived Codex rollouts; the lenient dsh
#: layouts of other versions and profiles).
EXTRA_GLOBS: dict[str, list[str]] = {
    "codex": [".codex/archived_sessions/rollout-*.jsonl", ".codex/archived_sessions/*/*/*/rollout-*.jsonl"],
    "dsh": [".dsh/sessions/*/*/session.v*.jsonl", ".dsh/sessions/*.jsonl", ".dsh/sessions/*/*.jsonl",
            ".dsh/profiles/*/sessions/*.jsonl", ".dsh/profiles/*/sessions/*/*.jsonl",
            ".dsh/profiles/*/sessions/*/*/session.v*.jsonl.zstd"],
    "gemini": [".gemini/tmp/*/chats/*.jsonl"],
}
#: A leading HOME-relative folder that an environment variable relocates.
HOME_VARS = {".claude": "CLAUDE_CONFIG_DIR", ".codex": "CODEX_HOME", ".dsh": "DSH_HOME", ".gemini": "GEMINI_CLI_HOME"}

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TEMPLATE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}")
_COMMAND = re.compile(r"<command-name>\s*([^<]*?)\s*</command-name>(?:.*?<command-args>\s*([^<]*?)\s*</command-args>)?",
                      re.DOTALL)
_GENERIC_NAMES = re.compile(r"^(session|rollout|chat|history|transcript|logs?|index|meta)([._-].*)?$", re.IGNORECASE)


# ============================================================================================ small helpers

def _ts(value: Any) -> float | None:
    """Epoch seconds from an ISO string, epoch seconds or epoch milliseconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        return number / 1000.0 if number > 1e11 else number
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return _ts(float(text))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


def _clip(text: Any, limit: int) -> str:
    text = text if isinstance(text, str) else ("" if text is None else str(text))
    return text if len(text) <= limit else text[:limit] + f"…（已截断，共 {len(text)} 字）"


def _title(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= TITLE_MAX else text[:TITLE_MAX - 1].rstrip() + "…"


def _shrink(value: Any, depth: int = 0) -> Any:
    """A tool input with long strings cut, for the event stream."""
    if isinstance(value, str):
        return _clip(value, INPUT_STR_MAX)
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {str(k): _shrink(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_shrink(v, depth + 1) for v in value[:100]]
    return value


def _text_of(content: Any) -> str:
    """Plain text of a message content: a string, or a list of ``{type: text|input_text|output_text, text}``."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("text", "content", "value"):
            if isinstance(content.get(key), str):
                return content[key]
            if isinstance(content.get(key), (list, dict)):
                return _text_of(content[key])
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in (None, "text", "input_text", "output_text", "summary_text", "markdown") \
                        and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif kind in ("image", "input_image", "image_url"):
                    parts.append("[图片]")
                elif kind is None and isinstance(item.get("content"), (str, list)):
                    parts.append(_text_of(item["content"]))
        return "\n".join(p for p in parts if p)
    return ""


def _json_loads(line: bytes | str) -> Any:
    try:
        return json.loads(line)
    except (ValueError, TypeError, RecursionError):
        return None


def _records(data: bytes, *, skip_first: bool = False) -> list[dict]:
    lines = data.split(b"\n")
    if skip_first and lines:
        lines = lines[1:]
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        record = _json_loads(line)
        if isinstance(record, dict):
            out.append(record)
    return out


def _read_jsonl(path: Path, size: int) -> tuple[list[dict], list[dict], bool]:
    """``(head, tail, complete)``: the whole file when small, else whole lines from its head and its tail."""
    with path.open("rb") as handle:
        if size <= FULL_SCAN_BYTES:
            return _records(handle.read(FULL_SCAN_BYTES + 1)), [], True
        head = handle.read(HEAD_BYTES)
        cut = head.rfind(b"\n")
        head = head[:cut] if cut > 0 else head
        handle.seek(max(0, size - TAIL_BYTES))
        tail = handle.read(TAIL_BYTES)
    return _records(head), _records(tail, skip_first=True), False


def _first_line(path: Path, limit: int = 4 * 1024 * 1024) -> dict | None:
    try:
        with path.open("rb") as handle:
            record = _json_loads(handle.readline(limit))
    except OSError:
        return None
    return record if isinstance(record, dict) else None


def _zstd_decompress(path: Path, limit: int) -> bytes | None:
    """Up to ``limit`` bytes of a zstd file: the ``zstandard`` module, ``compression.zstd`` (3.14) or the ``zstd``
    program; ``None`` when none is available. Raises ``ValueError`` for a damaged file."""
    try:
        import zstandard  # type: ignore[import-not-found]
        with path.open("rb") as handle:
            reader = zstandard.ZstdDecompressor().stream_reader(handle)
            chunks, total = [], 0
            while total < limit:
                chunk = reader.read(min(1 << 20, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return b"".join(chunks)
    except ImportError:
        pass
    except OSError:
        raise
    except Exception as error:
        raise ValueError(str(error)) from error
    try:
        from compression import zstd as _zstd  # type: ignore[import-not-found]
        with _zstd.open(path, "rb") as handle:
            return handle.read(limit)
    except ImportError:
        pass
    except OSError:
        raise
    except Exception as error:
        raise ValueError(str(error)) from error
    program = shutil.which("zstd")
    if not program:
        return None
    try:
        process = subprocess.run([program, "-dc", "--", str(path)], capture_output=True, timeout=30, check=False,
                                 creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if process.returncode != 0:
        raise ValueError(process.stderr.decode("utf-8", "replace").strip() or "zstd failed")
    return process.stdout[:limit]


# ============================================================================================ globs

def _labels(defs: Any) -> dict[str, str]:
    labels = dict(DEFAULT_LABELS)
    if isinstance(defs, Mapping):
        for kind, value in defs.items():
            label = getattr(value, "label", None)
            if isinstance(label, str) and label:
                labels[kind] = label
    return labels


def kind_globs(defs: Any) -> dict[str, list[str]]:
    """``{kind: [glob, ...]}`` from ``defs`` (``AgentDef`` objects, glob lists, or ``None``) plus :data:`EXTRA_GLOBS`."""
    if defs is None:
        source: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_GLOBS.items()}
    else:
        source = {}
        for kind, value in dict(defs).items():
            if isinstance(value, (list, tuple)):
                globs = [g for g in value if isinstance(g, str)]
            else:
                globs = [g for g in (getattr(value, "session_globs", None) or []) if isinstance(g, str)]
            if not globs and kind in DEFAULT_GLOBS and not hasattr(value, "session_globs"):
                globs = list(DEFAULT_GLOBS[kind])
            source[str(kind)] = globs
    out = {}
    for kind, globs in source.items():
        merged = list(globs)
        if globs or kind in DEFAULT_GLOBS:
            merged += [g for g in EXTRA_GLOBS.get(kind, []) if g not in merged]
        out[kind] = merged
    return out


def _expand(pattern: str, home: Path, env: Mapping[str, str]) -> tuple[Path, str] | None:
    """``(base, relative glob)``: templates ``{VAR:default}`` resolved, ``.codex`` etc. moved by their variable."""
    pattern = pattern.replace("\\", "/").strip()
    if not pattern or ".." in pattern.split("/"):
        return None

    def template(match: re.Match) -> str:
        value = env.get(match.group(1))
        if value:
            return value.replace("\\", "/")
        if match.group(2) is not None:
            return match.group(2)
        return match.group(0)
    pattern = _TEMPLATE.sub(template, pattern)
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    if not parts:
        return None
    drive = re.match(r"^([A-Za-z]:)", pattern)
    if drive:
        base, parts = Path(drive.group(1) + "/"), parts[1:]
    elif pattern.startswith("/"):
        base = Path("/")
    else:
        base = home
        variable = HOME_VARS.get(parts[0])
        relocated = env.get(variable, "") if variable else ""
        if relocated:
            base, parts = Path(relocated).expanduser(), parts[1:]
    literal = []
    for part in parts:
        if any(ch in part for ch in "*?["):
            break
        literal.append(part)
    rest = parts[len(literal):]
    base = base.joinpath(*literal) if literal else base
    if not rest:
        return base.parent, base.name
    return base, "/".join(rest)


def required_owner(home: Path) -> int | None:
    """The uid every session file must belong to, or None when no check is needed.

    The core may run as root (the Ubuntu system service) while sessions are the run-as account's: then
    discovery, reading and deleting follow symlinks the account controls (``~/.claude/projects/x -> /root``),
    so only files that account owns count. Running as that account itself, there is nothing to escalate."""
    if os.name == "nt" or not hasattr(os, "geteuid"):
        return None
    try:
        if os.geteuid() != 0:
            return None
        uid = os.stat(home).st_uid
    except OSError:
        return None
    return uid if uid != 0 else None


def _owned(path: Path, owner: int | None) -> bool:
    """A regular file (not a symlink) belonging to ``owner`` (any owner when None)."""
    if owner is None:
        return True
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat_mod.S_ISREG(info.st_mode) and info.st_uid == owner


def _scan(globs: Iterable[str], home: Path, env: Mapping[str, str]) -> dict[str, tuple[Path, os.stat_result]]:
    found: dict[str, tuple[Path, os.stat_result]] = {}
    owner = required_owner(home)
    for pattern in globs:
        expanded = _expand(pattern, home, env)
        if not expanded:
            continue
        base, rest = expanded
        try:
            if not base.is_dir():
                continue
            matches = base.glob(rest)
            for path in matches:
                key = str(path)
                if key in found:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if not os.path.isfile(path) or not _owned(path, owner):
                    continue
                found[key] = (path, stat)
        except (OSError, ValueError, NotImplementedError):
            continue
    return found


def _matches_globs(path: Path, globs: Iterable[str], home: Path, env: Mapping[str, str]) -> bool:
    for pattern in globs:
        expanded = _expand(pattern, home, env)
        if not expanded:
            continue
        base, rest = expanded
        try:
            relative = path.relative_to(base).as_posix()
        except ValueError:
            continue
        if ".." in relative.split("/"):
            continue
        if len(relative.split("/")) == len(rest.split("/")) and fnmatch.fnmatchcase(relative, rest):
            return True
    return False


def _guess_id(kind: str, path: Path) -> str:
    """The session id a file most likely belongs to, without opening it."""
    name = path.name
    if kind == "codex":
        match = _UUID.search(name)
        return match.group(0) if match else path.stem
    if name.startswith("session.") or name in ("meta.json", "session.json"):
        return path.parent.name
    for suffix in (".jsonl.zstd", ".jsonl", ".json"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return path.stem


# ============================================================================================ summaries (listing)

class _Cache:
    def __init__(self, size: int = CACHE_SIZE):
        self.size = size
        self.lock = threading.Lock()
        self.items: OrderedDict[tuple, Any] = OrderedDict()

    def get(self, key: tuple) -> Any:
        with self.lock:
            if key in self.items:
                self.items.move_to_end(key)
                return self.items[key]
        return None

    def put(self, key: tuple, value: Any) -> None:
        with self.lock:
            self.items[key] = value
            self.items.move_to_end(key)
            while len(self.items) > self.size:
                self.items.popitem(last=False)

    def clear(self) -> None:
        with self.lock:
            self.items.clear()


_CACHE = _Cache()


def clear_cache() -> None:
    _CACHE.clear()


def _summary(**fields: Any) -> dict:
    base = {"id": None, "title": "", "title_rank": 0, "cwd": None, "created_at": None, "updated_at": None,
            "messages": None, "blank": False, "primary": False, "shared": False, "cli_archived": False}
    base.update(fields)
    return base


# --- Claude Code ---------------------------------------------------------------------------------------------

def _claude_user_text(record: dict) -> str | None:
    """The text a person typed, or ``None`` for meta records, tool results and command output."""
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list) and any(isinstance(i, dict) and i.get("type") == "tool_result" for i in content):
        return None
    text = _text_of(content).strip()
    if not text:
        return None
    command = _COMMAND.search(text)
    if command:
        return " ".join(p for p in command.groups() if p).strip() or None
    if text.startswith(("<", "Caveat:", "[Request interrupted")):
        return None
    return text


def _claude_turn(record: dict) -> tuple[str, str] | None:
    """Only main-chat turns can witness copied history. parentUuid is a *message*, not a session."""
    if record.get("type") not in ("user", "assistant") or record.get("isSidechain") or record.get("isMeta"):
        return None
    sid, uid = record.get("sessionId"), record.get("uuid")
    if isinstance(sid, str) and _UUID.fullmatch(sid) and isinstance(uid, str) and 0 < len(uid) <= 128:
        return sid, uid
    return None


def _claude_boundary(path: Path, size: int) -> list[dict]:
    """Locate the last copied and first own turn inside a large legacy branch's unsampled middle.

    The head may name a grandparent. Bisect the copied-prefix/own-suffix boundary using complete JSONL
    records only. Bound total extra input even with giant attachments; leave an uncertain link unset.
    """
    lo, hi, budget = 0, size, 2 * 1024 * 1024
    before = after = None
    linear = False
    with path.open("rb") as handle:
        while lo < hi and budget > 0:
            pivot = lo if linear or hi - lo <= 64 * 1024 else (lo + hi) // 2
            handle.seek(pivot)
            if pivot != lo:
                budget -= len(handle.readline(min(hi - pivot, budget + 1)))  # skip a partial record
            while handle.tell() < hi and budget > 0:
                pos = handle.tell()
                line = handle.readline(min(hi - pos, budget + 1))
                budget -= len(line)
                if not line or budget < 0:
                    return []
                record = _json_loads(line)
                if not isinstance(record, dict):
                    return []
                turn = _claude_turn(record)
                if not turn:
                    continue
                if turn[0] == path.stem:
                    after, hi = record, pos
                    if pivot == lo:
                        return [before, after] if before else []
                else:
                    before, lo = record, handle.tell()
                    if linear:
                        continue
                break
            else:
                if budget <= 0:
                    return []
                if pivot == lo:
                    break
                # The pivot landed in the last record before hi. Finish this interval sequentially.
                linear = True
    return [before, after] if before and after else []


def _claude_legacy(path: Path, size: int, head: list[dict], tail: list[dict], out: dict) -> None:
    """Older Claude branches preserve the original sessionId and uuid on every copied turn.

    Cache *evidence* only. Verification against the other file is per listing, so moving or replacing it
    invalidates even a previously cached child's link. The private fields never survive _merge().
    """
    if not _UUID.fullmatch(path.stem):
        return
    turns = [turn for row in head if (turn := _claude_turn(row))]
    end = [turn for row in tail if (turn := _claude_turn(row))]
    own = path.stem
    if turns and end and turns[-1][0] != own and end[0][0] == own:
        boundary = _claude_boundary(path, size)
        if not boundary:
            return
        turns.extend(turn for r in boundary if (turn := _claude_turn(r)))
        if boundary[1].get("type") == "user":
            out["_branch_prompt"] = _title(_claude_user_text(boundary[1]) or "")
    turns.extend(end)
    if not turns or turns[-1][0] != own:
        return
    first = next(i for i, turn in enumerate(turns) if turn[0] == own)
    if any(sid != own for sid, _ in turns[first:]):
        return  # interleaved sessions, not an inherited prefix
    out["_own_turns"] = frozenset(uid for _, uid in turns[first:first + 8] + turns[max(first, len(turns) - 8):])
    if first:
        source = turns[first - 1][0]
        ids = [uid for sid, uid in turns[:first] if sid == source]
        out["_copied"] = (source, frozenset(ids[:8] + ids[-8:]))


def _claude_summary(path: Path, stat: os.stat_result) -> list[dict]:
    head, tail, complete = _read_jsonl(path, stat.st_size)
    records = head + tail
    out = _summary(id=path.stem, primary=True)
    _claude_legacy(path, stat.st_size, head, tail, out)
    from .sidebar import origin_source
    for record in head:
        if not record.get("isSidechain") and record.get("sessionId") in (None, out["id"]):
            source = origin_source(record.get("entrypoint"), None, claude=True)
            if source:
                out["native_origin"] = source
                break
    first_user, first_inherited, forked_from = out.pop("_branch_prompt", None), None, None
    custom, summary = None, None
    messages, seen_assistant = 0, set()
    for record in records:
        kind = record.get("type")
        # Modern Claude explicitly stamps copied records. Never adopt a sub-agent's link.
        inherited = record.get("forkedFrom") if isinstance(record.get("forkedFrom"), dict) else None
        source = inherited.get("sessionId") if inherited else None
        if (not record.get("isSidechain") and not forked_from and isinstance(source, str)
                and source.strip() and source != out["id"]):
            forked_from = source
        legacy_copy = out.get("_copied") and record.get("sessionId") not in (None, out["id"])
        if isinstance(record.get("cwd"), str) and record["cwd"]:
            # the last folder it ran in (a resume from another folder stamps its records with that one, §19)
            out["first_cwd"] = out.get("first_cwd") or record["cwd"]
            out["cwd"] = record["cwd"]
        if isinstance(record.get("sessionId"), str) and record.get("sessionId") and out["id"] == path.stem \
                and not _UUID.fullmatch(path.stem):
            out["id"] = record["sessionId"]
        stamp = _ts(record.get("timestamp"))
        if stamp and (out["created_at"] is None or stamp < out["created_at"]):
            out["created_at"] = stamp
        if (inherited or legacy_copy) and kind in ("summary", "custom-title"):
            continue
        if kind == "summary" and isinstance(record.get("summary"), str):
            summary = record["summary"]
        elif kind == "custom-title" and isinstance(record.get("customTitle"), str):
            custom = record["customTitle"]
        elif kind == "user":
            text = _claude_user_text(record)
            if text is not None:
                messages += 1
                # the fork's own title is its own first prompt, not the parent's copied one
                if inherited or legacy_copy:
                    first_inherited = first_inherited or text
                elif first_user is None:
                    first_user = text
        elif kind == "assistant" and not record.get("isSidechain"):
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            key = message.get("id") or record.get("uuid")
            if key not in seen_assistant and _text_of(message.get("content")).strip():
                seen_assistant.add(key)
                messages += 1
    if custom:
        out["title"], out["title_rank"] = _title(custom), 3
    elif summary:
        out["title"], out["title_rank"] = _title(summary), 2
    elif first_user or first_inherited:
        out["title"], out["title_rank"] = _title(first_user or first_inherited), 1
    if forked_from and forked_from != out["id"]:
        out["forked_from"] = forked_from
    out["messages"] = messages if complete else None
    out["blank"] = complete and first_user is None and first_inherited is None and not seen_assistant
    return [out]


# --- Codex ---------------------------------------------------------------------------------------------------

def _codex_payload(record: dict) -> tuple[str | None, dict]:
    payload = record.get("payload")
    if isinstance(payload, dict):
        return record.get("type"), payload
    return record.get("type"), record


def _codex_user_text(payload: dict) -> str | None:
    if payload.get("type") != "message" or payload.get("role") != "user":
        return None
    parts = []
    for item in payload.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            text = item["text"].strip()
            if text and not text.startswith("<") and not text.startswith("# AGENTS.md"):
                parts.append(text)
    return "\n".join(parts) or None


def _codex_compacted_user(payload: dict) -> str | None:
    """The first plain user text kept in a ``compacted`` record's ``replacement_history``."""
    for item in payload.get("replacement_history") or []:
        if isinstance(item, dict):
            text = _codex_user_text({"type": "message", **item}) if item.get("role") == "user" else None
            if text:
                return text
    return None


#: ``session_meta`` keys (also looked up in ``source.subagent.thread_spawn``) that give the number of history items a
#: forked or spawned thread inherited; the first one that is an integer wins.
_CODEX_FORK_KEYS = ("subagent_history_start_ordinal", "forked_from_ordinal_exclusive", "history_base",
                    "history_start_ordinal", "fork_ordinal")


def _codex_ordinal(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, dict):
        for key in ("ordinal", "ordinal_exclusive", "len", "count", "items"):
            found = _codex_ordinal(value.get(key))
            if found is not None:
                return found
    return None


def _codex_lineage(payload: dict) -> dict:
    """What ``session_meta`` says about where the thread came from: ``{parent_id, nickname, ordinal, forked_from}``.

    A sub-agent thread (multi-agent Codex) has ``source: {subagent: {thread_spawn: {parent_thread_id, ...}}}`` and
    usually a top-level ``parent_thread_id``; a forked thread has ``forked_from_id``. Both start with a copy of the
    other thread's history, the first ``ordinal`` history (``response_item``) records."""
    source = payload.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    spawn = sub.get("thread_spawn") if isinstance(sub, dict) and isinstance(sub.get("thread_spawn"), dict) else {}
    if not spawn and isinstance(sub, dict):
        spawn = sub

    def pick(*keys: str) -> Any:
        for where in (payload, spawn):
            for key in keys:
                value = where.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None
    ordinal = None
    if isinstance(payload.get("history_base"), dict):
        # Seen in real rollouts (Codex desktop 0.171): a fork with ``history_base`` {thread_id, end_ordinal_exclusive,
        # end_byte_offset} does not copy the parent's history, it points into the parent's file; its own records
        # (first prompt at the top) follow at once, and ``forked_from_ordinal_exclusive`` counts in the parent.
        return {"parent_id": pick("parent_thread_id"), "nickname": pick("agent_nickname", "agent_path"),
                "ordinal": None, "forked_from": pick("forked_from_id")}
    for where in (payload, spawn):
        for key in _CODEX_FORK_KEYS:
            ordinal = _codex_ordinal(where.get(key))
            if ordinal is not None:
                break
        if ordinal is not None:
            break
    return {"parent_id": pick("parent_thread_id"), "nickname": pick("agent_nickname", "agent_path"),
            "ordinal": ordinal, "forked_from": pick("forked_from_id")}


def _codex_scan_title(path: Path, compacted_user: str | None,
                      ordinal: int | None = None) -> tuple[str | None, str | None]:
    """``(first own user text, first compacted user text)`` found by streaming the file line by line (at most
    ``READ_BYTES``); used only when the head and the tail held no prompt. With ``ordinal`` (a fork / sub-agent),
    only a prompt after the first ``ordinal`` inherited ``response_item`` records counts. The summary cache keeps
    the result."""
    read = 0
    items = 0
    try:
        with path.open("rb") as handle:
            for raw in handle:
                read += len(raw)
                if read > READ_BYTES:
                    break
                start = raw[:400]
                if ordinal is not None and b'"response_item"' in start:
                    items += 1
                    if items <= ordinal:
                        continue
                elif ordinal is not None and (items < ordinal or (items == ordinal and b'"event_msg"' in start)):
                    # Codex writes a prompt's ``event_msg`` right after its ``response_item``: until an item past
                    # the fork point shows up, an event still echoes the inherited history.
                    continue
                if b'"compacted"' in start:
                    if compacted_user is None:
                        record = _json_loads(raw)
                        if isinstance(record, dict):
                            compacted_user = _codex_compacted_user(_codex_payload(record)[1])
                    continue
                if b'"user"' not in raw[:2000] and b'"user_message"' not in raw[:2000]:
                    continue
                record = _json_loads(raw)
                if not isinstance(record, dict):
                    continue
                kind, payload = _codex_payload(record)
                if kind == "event_msg" and payload.get("type") == "user_message":
                    text = str(payload.get("message") or "").strip()
                    if text and not text.startswith("<"):
                        return text, compacted_user
                elif kind in ("response_item", None):
                    text = _codex_user_text(payload)
                    if text:
                        return text, compacted_user
    except OSError:
        pass
    return None, compacted_user


def _codex_summary(path: Path, stat: os.stat_result) -> list[dict]:
    match = _UUID.search(path.name)
    out = _summary(id=match.group(0) if match else path.stem, primary=True,
                   cli_archived="archived_sessions" in path.parts)
    first = _first_line(path)
    lineage = {"parent_id": None, "nickname": None, "ordinal": None, "forked_from": None}
    if first:
        kind, payload = _codex_payload(first)
        if kind in ("session_meta", None) or "cwd" in payload or "instructions" in payload:
            if isinstance(payload.get("id"), str) and payload["id"]:
                out["id"] = payload["id"]
            if isinstance(payload.get("cwd"), str):
                out["cwd"] = payload["cwd"]
            out["created_at"] = _ts(payload.get("timestamp")) or _ts(first.get("timestamp"))
            lineage = _codex_lineage(payload)
            from .sidebar import origin_source
            source = origin_source(payload.get("originator"), payload.get("source"))
            if source:
                out["native_origin"] = source
    if lineage["parent_id"] and lineage["parent_id"] != out["id"]:
        out["parent_id"] = lineage["parent_id"]
        if lineage["nickname"]:
            out["agent_nickname"] = lineage["nickname"]
    if lineage["forked_from"]:
        out["forked_from"] = lineage["forked_from"]
    ordinal = lineage["ordinal"]
    head, tail, complete = _read_jsonl(path, stat.st_size)
    first_user, messages, event_user = None, 0, None
    own_user, own_event = None, None  # the first prompts after the fork point (``ordinal``)
    items = 0  # response_item records seen in the head (the ordinal counts those)
    own_seen = False  # a response_item past the fork point was seen: later event_msg records are the thread's own
    for number, record in enumerate(head + tail):
        kind, payload = _codex_payload(record)
        in_head = number < len(head)
        past = ordinal is None or items >= ordinal  # tail records are past the fork point iff the head reached it
        if ordinal is not None and not in_head and past:
            own_seen = True
        if kind == "turn_context" and isinstance(payload.get("cwd"), str) and payload["cwd"]:
            # the folder of the latest turn: `exec resume -C <other>` moves the thread (§19)
            out["first_cwd"] = out.get("first_cwd") or out["cwd"] or payload["cwd"]
            out["cwd"] = payload["cwd"]
        if kind == "event_msg" and payload.get("type") == "user_message":
            text = str(payload.get("message") or "").strip()
            if text and not text.startswith("<"):
                event_user = event_user or text
                # Codex writes a prompt's event right AFTER its response_item: the event of the last inherited
                # prompt sits at the fork point, so only an event after an own item counts.
                if (ordinal is None or own_seen) and own_event is None:
                    own_event = text
        if kind in ("response_item", None):
            if kind == "response_item" and in_head:
                past = ordinal is None or items >= ordinal
                own_seen = own_seen or (ordinal is not None and past)
                items += 1
            text = _codex_user_text(payload)
            if text:
                messages += 1
                first_user = first_user or text
                if past and own_user is None:
                    own_user = text
            elif payload.get("type") == "message" and payload.get("role") == "assistant" \
                    and _text_of(payload.get("content")).strip():
                messages += 1
    compacted_user = None
    for record in head:
        kind, payload = _codex_payload(record)
        if kind == "compacted" and compacted_user is None:
            compacted_user = _codex_compacted_user(payload)
    title = None
    if ordinal is not None:
        # A fork / sub-agent starts with a copy of another thread's history: its own first prompt (after the fork
        # point) names it; the inherited one would give every fork of a thread the same title.
        title = own_user or own_event
        if not title and not complete and not out.get("parent_id"):
            # Only for top-level forks: sub-agents (many per prompt, each a copy of the parent's history) are
            # folded into their parent and their titles are not listed, so a scan to their own prompt is wasted.
            title, compacted_user = _codex_scan_title(path, compacted_user, ordinal)
    title = title or event_user or first_user
    if not title and not complete:
        # The Codex desktop app writes a multi-megabyte ``compacted`` record near the top of a forked / resumed
        # session, so the first prompt of the session itself sits past the head (seen on a real Windows device).
        title, compacted_user = _codex_scan_title(path, compacted_user)
    title = title or compacted_user
    if title:
        out["title"], out["title_rank"] = _title(title), 1
    out["messages"] = messages if complete else None
    out["blank"] = complete and not title and messages == 0
    return [out]


def _codex_index(home: Path, env: Mapping[str, str]) -> dict[str, dict]:
    """``session_index.jsonl``: ``{id: {thread_name, updated_at}}``, the newest line per id."""
    root = Path(env["CODEX_HOME"]).expanduser() if env.get("CODEX_HOME") else home / ".codex"
    path = root / "session_index.jsonl"
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = ("codex-index", str(path), stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with path.open("rb") as handle:
            if stat.st_size > INDEX_MAX_BYTES:
                handle.seek(stat.st_size - INDEX_MAX_BYTES)
                records = _records(handle.read(), skip_first=True)
            else:
                records = _records(handle.read())
    except OSError:
        return {}
    index: dict[str, dict] = {}
    for record in records:
        session_id = record.get("id")
        if isinstance(session_id, str) and session_id:
            index[session_id] = {**index.get(session_id, {}), **record}
    _CACHE.put(key, index)
    return index


# --- DeepSeek Harness ------------------------------------------------------------------------------------------

def _row(rows: dict, name: str) -> Any:
    value = rows.get(name)
    return value.get("val") if isinstance(value, dict) and "val" in value else value


def _dsh_index_summary(path: Path, stat: os.stat_result) -> list[dict]:
    if stat.st_size > INDEX_MAX_BYTES:
        return [_summary(id=path.stem)]
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return [_summary(id=path.stem)]
    record = data.get("record") if isinstance(data, dict) and isinstance(data.get("record"), dict) else data
    if not isinstance(record, dict):
        return [_summary(id=path.stem)]
    identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
    rows = record.get("rows") if isinstance(record.get("rows"), dict) else {}
    out = _summary(id=str(identity.get("id") or identity.get("sessionId") or path.stem))
    out["created_at"] = _ts(identity.get("createdAt"))
    cwd = identity.get("cwd") or _row(rows, "workingDirectory")
    out["cwd"] = cwd if isinstance(cwd, str) and cwd else None
    title = _row(rows, "title")
    title_input = _row(rows, "titleInput")
    if isinstance(title, str) and title.strip():
        out["title"], out["title_rank"] = _title(title), 3
    elif isinstance(title_input, dict) and isinstance(title_input.get("first"), str) and title_input["first"].strip():
        out["title"], out["title_rank"] = _title(title_input["first"]), 2
    meta = _row(rows, "sessionListMetadata")
    if isinstance(meta, dict):
        out["blank"] = bool(meta.get("blank"))
        out["updated_at"] = _ts(meta.get("lastPromptAt"))
    stats = _row(rows, "sessionStats")
    if isinstance(stats, dict):
        count = stats.get("messages") if isinstance(stats.get("messages"), int) else stats.get("turns")
        out["messages"] = count if isinstance(count, int) else None
    return [out]


def _generic_summary(kind: str, path: Path, stat: os.stat_result) -> list[dict]:
    """Any JSONL / JSON transcript: id from the records or the file name, title from the first user text."""
    out = _summary(id=_guess_id(kind, path), primary=True)
    name = path.name
    if name.endswith((".zstd", ".zst")):
        return [out]  # listed from the index; decompressing every file is not worth it
    records: list[dict] = []
    complete = True
    try:
        if name.endswith(".json"):
            if stat.st_size > JSON_MAX_BYTES:
                return [out]
            data = json.loads(path.read_bytes())
            records, meta = _json_records(data)
            _apply_meta_fields(out, meta)
        else:
            head, tail, complete = _read_jsonl(path, stat.st_size)
            records = head + tail
            if records:
                _apply_meta_fields(out, records[0])
    except (OSError, ValueError):
        return [out]
    builder = _Builder()
    _generic_feed(builder, records)
    users = [e for e in builder.events if e["type"] == "user" and e.get("text", "").strip()]
    if users and out["title_rank"] < 1:
        out["title"], out["title_rank"] = _title(users[0]["text"]), 1
    stamps = [e["t"] for e in builder.events if e.get("t")]
    if stamps and out["created_at"] is None:
        out["created_at"] = min(stamps)
    count = sum(1 for e in builder.events if e["type"] in ("user", "message"))
    out["messages"] = count if complete else None
    out["blank"] = complete and count == 0 and not records
    return [out]


def _json_records(data: Any) -> tuple[list[dict], dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)], {}
    if isinstance(data, dict):
        for key in ("messages", "history", "events", "items", "turns", "records"):
            if isinstance(data.get(key), list):
                return [r for r in data[key] if isinstance(r, dict)], data
        return [data], data
    return [], {}


def _apply_meta_fields(out: dict, meta: dict) -> None:
    if not isinstance(meta, dict):
        return
    for key in ("sessionId", "session_id", "id"):
        value = meta.get(key)
        if isinstance(value, str) and value and (key != "id" or _UUID.fullmatch(value)):
            out["id"] = value
            break
    for key in ("cwd", "workdir", "workingDirectory", "projectRoot", "project_root"):
        if isinstance(meta.get(key), str) and meta[key]:
            out["cwd"] = meta[key]
            break
    for key in ("title", "summary", "name", "thread_name"):
        if isinstance(meta.get(key), str) and meta[key].strip():
            out["title"], out["title_rank"] = _title(meta[key]), 2
            break
    created = _ts(meta.get("startTime") or meta.get("createdAt") or meta.get("created_at"))
    if created:
        out["created_at"] = created
    updated = _ts(meta.get("lastUpdated") or meta.get("updatedAt") or meta.get("updated_at"))
    if updated:
        out["updated_at"] = updated


# --- Gemini CLI ------------------------------------------------------------------------------------------------

def _gemini_project_root(folder: Path) -> str | None:
    for name in (".project_root", "project_root"):
        try:
            text = (folder / name).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            return text.splitlines()[0]
    return None


def _gemini_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text_of(p) if not isinstance(p, str) else p for p in content if p)
    if isinstance(message.get("parts"), list):
        return _text_of(message["parts"])
    return _text_of(content) if content else str(message.get("message") or "")


def _gemini_summary(path: Path, stat: os.stat_result) -> list[dict]:
    project = path.parent.parent if path.parent.name == "chats" else path.parent
    cwd = _gemini_project_root(project)
    if path.name == "logs.json":
        return _gemini_logs_summary(path, stat, cwd)
    if path.suffix == ".jsonl":
        out = _generic_summary("gemini", path, stat)
        for item in out:
            item["cwd"] = item["cwd"] or cwd
            item["project_hash"] = project.name
        return out
    out = _summary(id=_guess_id("gemini", path), primary=True, cwd=cwd, project_hash=project.name)
    if stat.st_size > JSON_MAX_BYTES:
        return [out]
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return [out]
    if not isinstance(data, dict):
        return [out]
    if isinstance(data.get("sessionId"), str) and data["sessionId"]:
        out["id"] = data["sessionId"]
    out["created_at"] = _ts(data.get("startTime"))
    out["updated_at"] = _ts(data.get("lastUpdated"))
    for key in ("projectRoot", "cwd", "workingDirectory"):
        if isinstance(data.get(key), str) and data[key]:
            out["cwd"] = data[key]
    if isinstance(data.get("summary"), str) and data["summary"].strip():
        out["title"], out["title_rank"] = _title(data["summary"]), 2
    messages = [m for m in data.get("messages") or [] if isinstance(m, dict)]
    count = 0
    for message in messages:
        if message.get("type") in ("user", "gemini", "model", "assistant"):
            count += 1
        if message.get("type") == "user" and out["title_rank"] < 1:
            text = _gemini_text(message).strip()
            if text and not text.startswith("/"):
                out["title"], out["title_rank"] = _title(text), 1
    out["messages"] = count
    out["blank"] = count == 0
    return [out]


def _gemini_logs_summary(path: Path, stat: os.stat_result, cwd: str | None) -> list[dict]:
    if stat.st_size > JSON_MAX_BYTES:
        return []
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return []
    sessions: dict[str, dict] = {}
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("sessionId"), str):
            continue
        item = sessions.setdefault(entry["sessionId"], _summary(id=entry["sessionId"], cwd=cwd, shared=True,
                                                                 messages=0, project_hash=path.parent.name))
        text = str(entry.get("message") or "").strip()
        stamp = _ts(entry.get("timestamp"))
        if stamp:
            item["created_at"] = min(item["created_at"] or stamp, stamp)
            item["updated_at"] = max(item["updated_at"] or stamp, stamp)
        if entry.get("type", "user") == "user" and text:
            item["messages"] += 1
            if not item["title"] and not text.startswith("/"):
                item["title"], item["title_rank"] = _title(text), 1
    return list(sessions.values())


# --- dispatch ----------------------------------------------------------------------------------------------------

def _parse(kind: str, path: Path, stat: os.stat_result) -> list[dict]:
    if kind == "claude" and path.suffix == ".jsonl":
        return _claude_summary(path, stat)
    if kind == "codex" and path.suffix == ".jsonl":
        return _codex_summary(path, stat)
    if kind == "dsh" and path.suffix == ".json" and "session_projcache" in path.parts:
        return _dsh_index_summary(path, stat)
    if kind == "gemini":
        return _gemini_summary(path, stat)
    return _generic_summary(kind, path, stat)


def _summaries(kind: str, path: Path, stat: os.stat_result, deadline: float | None = None) -> list[dict]:
    # Past ``deadline`` a file gets a quick, unparsed summary (id from the file name only). For Codex that has no
    # ``parent_id``, so sub-agent rollouts left unparsed show up as separate untitled sessions in that one
    # response; the next listing parses them (they are not cached) and folds them in again.
    key = (kind, str(path), stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    if deadline is not None and time.monotonic() > deadline:
        quick = _summary(id=_guess_id(kind, path), primary=not (kind == "dsh" and path.suffix == ".json"))
        quick.update(file=str(path), mtime=stat.st_mtime, fsize=stat.st_size, shared=path.name == "logs.json")
        return [] if quick["shared"] else [quick]  # not cached: parsed properly next time
    try:
        found = _parse(kind, path, stat)
    except Exception:  # noqa: BLE001 - one odd file never breaks the listing
        found = [_summary(id=_guess_id(kind, path), primary=True)]
    for item in found:
        item["file"] = str(path)
        item["mtime"] = stat.st_mtime
        item["fsize"] = stat.st_size
    _CACHE.put(key, found)
    return found


def _merge(kind: str, parts: list[dict], label: str) -> dict:
    """One session from every file that names it: metadata from the best-titled part, history from the primary."""
    primary = [p for p in parts if p.get("primary")]
    if kind == "codex":
        # Codex can write one thread id into several rollouts (a resumed / continued thread gets a new dated file):
        # the newest one is the live file (resume, context usage); history reads join them all, see _codex_join.
        reader = max(primary, key=lambda p: (p["mtime"], p["fsize"]), default=None)
    else:
        reader = max(primary, key=lambda p: (p["file"].endswith(".zstd"), p["fsize"]), default=None)
    if kind == "codex":
        # Equal titles: the oldest rollout of the thread holds its original prompt (a continuation may start with
        # only the new turns), so it names the session.
        best = max(parts, key=lambda p: (p["title_rank"], p.get("primary", False),
                                         -(p.get("created_at") or p.get("mtime") or 0)))
    else:
        best = max(parts, key=lambda p: (p["title_rank"], p.get("primary", False)))
    session_id = str(best.get("id") or parts[0]["id"])

    def first(key: str) -> Any:
        for part in [best] + parts:
            if part.get(key) is not None and part.get(key) != "":
                return part[key]
        return None
    # the folder of the most recently written part: a Claude session continued in another folder has its copy
    # there (relocate_claude), a Codex thread its newest rollout (§19)
    with_cwd = [p for p in parts if p.get("cwd")]
    cwd = max(with_cwd, key=lambda p: (p.get("mtime") or 0, p.get("updated_at") or 0))["cwd"] if with_cwd else None
    cwds = list(dict.fromkeys(c for p in parts for c in (p.get("cwd"), p.get("first_cwd")) if c))
    updated = max((p["updated_at"] or 0) for p in parts) or None
    mtime = max(p["mtime"] for p in parts)
    title = best["title"] or ""
    if not title:
        stem = Path(reader["file"]).name.split(".")[0] if reader else ""
        title = stem if stem and not _GENERIC_NAMES.match(stem) and stem != session_id else ""
    counts = [p["messages"] for p in parts if isinstance(p.get("messages"), int)]
    origins = {p["native_origin"] for p in parts if p.get("native_origin") in ("cli", "desktop")}
    created = [p["created_at"] for p in parts if p.get("created_at")]
    return {
        "kind": kind, "id": session_id, "title": title, "cwd": cwd,
        **({"cwds": cwds} if len(cwds) > 1 else {}),
        "updated_at": round(max(updated or 0, mtime), 3), "created_at": round(min(created), 3) if created else None,
        "messages": max(counts) if counts else None, "size": sum(p["fsize"] for p in parts if not p.get("shared")),
        "source": "disk", "managed": False, "pinned": False, "archived": any(p.get("cli_archived") for p in parts),
        "alias": None, "hidden": False, "blank": all(p.get("blank") for p in parts),
        "label": label, "file": reader["file"] if reader else None,
        "files": sorted({p["file"] for p in parts}),
        "own_files": sorted({p["file"] for p in parts if not p.get("shared")}),
        "readable": bool(reader) or any(p.get("shared") for p in parts),
        **({"project_hash": first("project_hash")} if first("project_hash") else {}),
        **{key: first(key) for key in ("parent_id", "agent_nickname", "forked_from") if first(key)},
        **({"native_origin": next(iter(origins))} if len(origins) == 1 else {}),
    }


def _claude_forks(groups: dict[str, list[dict]], older: list, add: Callable, links: dict[str, str]) -> None:
    """Follow only already-scanned files (never resolve a path supplied by a transcript)."""
    by_id: dict[str, list] = {}
    for path, stat in older:
        if path.stem not in groups:
            by_id.setdefault(path.stem, []).append((path, stat))
    pending = list(groups)
    seen = set()
    remaining = 200  # hard cap on extra files per listing, in addition to the shared parse deadline
    # A native forkedFrom or the console's recorded link takes precedence over an older copied prefix.
    while pending:
        child = pending.pop()
        if child in seen:
            continue
        seen.add(child)
        for part in groups.get(child, ()):
            copied = part.get("_copied")
            source = part.get("forked_from") or links.get(child) or (copied and copied[0])
            if source in by_id and remaining:
                for path, stat in by_id.pop(source)[:remaining]:
                    add(path, stat)
                    remaining -= 1
                pending.append(source)
    parents = dict(links)
    for child, parts in groups.items():
        for part in parts:
            if part.get("forked_from"):
                parents[child] = part["forked_from"]
    inferred = {}
    for child, parts in groups.items():
        if child in parents:
            continue
        matches = set()
        for part in parts:
            if not part.get("_copied"):
                continue
            source, ids = part["_copied"]
            for origin in groups.get(source, ()):
                if (Path(origin["file"]).parent == Path(part["file"]).parent
                        and not ids.isdisjoint(origin.get("_own_turns", ()))):
                    matches.add(source)
        if len(matches) != 1:
            continue
        inferred[child] = matches.pop()
    parents.update(inferred)
    for child, source in inferred.items():
        ancestor, visited = source, {child}
        while ancestor and ancestor not in visited:
            visited.add(ancestor)
            ancestor = parents.get(ancestor)
        if not ancestor:
            groups[child][0]["forked_from"] = source  # _discover_kind copies cached parts before linking


def _claude_ancestors(items: list[dict], selected: list[dict]) -> None:
    """A recent fork must not lose its parent at the page boundary. Never unhide or unfilter a row."""
    visible = {s["id"]: s for s in items}
    seen = {s["id"] for s in selected}
    for child in selected:  # appended parents can themselves be branches
        parent = visible.get(child.get("forked_from"))
        if (parent and parent["id"] not in seen and not child.get("detached") and not child["pinned"]
                and parent["archived"] == child["archived"]):
            selected.append(parent)
            seen.add(parent["id"])


def _discover_kind(kind: str, globs: list[str], home: Path, env: Mapping[str, str], limit: int,
                   want: set[str], label: str, deadline: float, links: dict[str, str], only_ids=None) -> list[dict]:
    files = _scan(globs, home, env)
    # Gemini's current session filename ends with a shortened UUID. Its contents must still match the
    # complete ID below; do not open the all-sessions logs.json or unrelated transcripts for "mine".
    gemini_short = {sid[:8].lower() for sid in only_ids if _UUID.fullmatch(sid)} if kind == "gemini" and only_ids else set()

    def candidate(path: Path) -> bool:
        if only_ids is None or _guess_id(kind, path) in only_ids:
            return True
        if gemini_short and path.name.startswith("session-"):
            full = _UUID.search(path.stem)
            return full.group(0) in only_ids if full else path.stem.rsplit("-", 1)[-1].lower() in gemini_short
        return False

    ordered = sorted((item for item in files.values() if candidate(item[0])), key=lambda item: item[1].st_mtime, reverse=True)
    # Newest first, a little past the limit: blank and hidden sessions are dropped later, and dsh keeps two files
    # (index + transcript) per session.
    window = limit * 2 + 20 if kind == "dsh" else limit + 20
    groups: dict[str, list[dict]] = {}

    def add(path: Path, stat: os.stat_result) -> list[dict]:
        parts = [part for part in _summaries(kind, path, stat, deadline) if part.get("id")
                 and (only_ids is None or part["id"] in only_ids)]
        for part in parts:
            groups.setdefault(str(part["id"]), []).append(dict(part))
        return parts
    if kind == "codex":
        # Sub-agent threads (one rollout each, often many per prompt) and extra rollouts of one thread do not
        # count towards the window: it holds ``window`` distinct top-level threads.
        top: set[str] = set()
        rest = []
        for number, (path, stat) in enumerate(ordered):
            if len(top) >= window:
                rest = ordered[number:]
                break
            top.update(str(part["id"]) for part in add(path, stat) if not part.get("parent_id"))
    else:
        rest = ordered[window:]
        for path, stat in ordered[:window]:
            add(path, stat)
    for path, stat in rest:
        if _guess_id(kind, path) in want:
            add(path, stat)
    if kind == "claude":
        _claude_forks(groups, rest, add, links)
    sessions = [_merge(kind, parts, label) for parts in groups.values()]
    if kind == "codex":
        _codex_fold_subagents(sessions)
        index = _codex_index(home, env)
        for session in sessions:
            entry = index.get(session["id"])
            if entry and isinstance(entry.get("thread_name"), str) and entry["thread_name"].strip():
                session["title"] = _title(entry["thread_name"])
    return sessions


def _codex_fold_subagents(sessions: list[dict]) -> None:
    """Sub-agent threads are not sessions of their own in the list: each top-level thread gets ``subagents`` -- the
    number of (nested) sub-agent threads found under it. The sub-agents keep ``parent_id`` (and stay readable by
    id); :func:`discover` leaves them out unless asked. A sub-agent whose parent is not on the list (deleted, or
    older than the listing window) is an ``orphan``: it is listed as a session, with its own sub-agents folded in.
    ``source: {subagent: "review"}`` style threads (no parent id) are not recognised as sub-agents and stay listed."""
    by_id = {s["id"]: s for s in sessions}
    for session in sessions:
        if not session.get("parent_id"):
            continue
        root, seen = session, {session["id"]}
        while root.get("parent_id") in by_id and root["parent_id"] not in seen:
            seen.add(root["parent_id"])
            root = by_id[root["parent_id"]]
        if root is session:
            session["orphan"] = True
        else:
            root["subagents"] = root.get("subagents", 0) + 1


def _resolve_gemini_cwds(sessions: list[dict], known_dirs: Iterable[str]) -> None:
    """Gemini names its project folder ``sha256(cwd)``: match it against the directories we already know."""
    pending = [s for s in sessions if s["kind"] == "gemini" and not s.get("cwd") and s.get("project_hash")]
    if not pending:
        return
    hashes: dict[str, str] = {}
    for directory in known_dirs:
        if isinstance(directory, str) and directory:
            hashes.setdefault(hashlib.sha256(directory.encode("utf-8")).hexdigest(), directory)
    for session in pending:
        if session["project_hash"] in hashes:
            session["cwd"] = hashes[session["project_hash"]]


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def discover(defs: Any, home: Path, *, kind: str | None = None, limit: int = 200, env: Mapping[str, str] | None = None,
             meta: SessionMeta | None = None, include_hidden: bool = False, include_blank: bool = False,
             query: str | None = None, known_dirs: Iterable[str] = (), include_subagents: bool = False,
             only_keys: set[str] | None = None) -> list[dict]:
    """Sessions on disk: per kind every pinned one plus the ``limit`` most recent others (renamed or console-started
    ones and visible Claude ancestors are kept beyond that), sorted pinned first, then by ``updated_at`` (newest first).

    Each: ``{kind, id, title, cwd, updated_at, created_at, messages, size, source, managed, pinned, archived, alias,
    hidden, label, file, files}`` (Codex adds ``subagents``, ``parent_id``, ``agent_nickname`` when known; Codex
    and Claude Code a ``forked_from`` from their files, the metadata one for other forks, plus ``detached``). Hidden (removed from the list), blank (never prompted) and sub-agent (``parent_id``, folded into the
    parent's ``subagents`` count) sessions are left out unless asked for. Never raises for unreadable files; ``kind`` that is unknown gives ``[]``."""
    home = Path(home)
    env = _env(env)
    limit = max(1, min(int(limit or 200), 5000))
    globs = kind_globs(defs)
    labels = _labels(defs)
    kinds = [kind] if kind else sorted(globs, key=lambda k: (KIND_ORDER.index(k) if k in KIND_ORDER else 99, k))
    entries = meta.all() if meta else {}
    found: dict[str, list[dict]] = {}
    deadline = time.monotonic() + PARSE_BUDGET_S
    for name in kinds:
        if name not in globs:
            continue
        want = {key.split(":", 1)[1] for key, value in entries.items()
                if key.startswith(f"{name}:") and (value.get("pinned") or value.get("alias") or value.get("managed"))}
        links = {key.split(":", 1)[1]: v["forked_from"] for key, v in entries.items()
                 if key.startswith("claude:") and isinstance(v.get("forked_from"), str)} if name == "claude" else {}
        prefix = name + ":"
        ids = {key[len(prefix):] for key in only_keys if key.startswith(prefix)} if only_keys is not None else None
        if ids is not None and not ids:
            continue
        found[name] = _discover_kind(name, globs[name], home, env, limit, ids if ids is not None else want,
                                     labels.get(name, name), deadline, links, ids)
    every = [s for items in found.values() for s in items]
    _resolve_gemini_cwds(every, list(known_dirs) + [s["cwd"] for s in every if s.get("cwd")])
    if meta:
        meta.apply(every)
    needle = (query or "").strip().casefold()
    out: list[dict] = []
    for items in found.values():
        if not include_hidden:
            items = [s for s in items if not s["hidden"]]
        if not include_blank:
            items = [s for s in items if not s["blank"] or s["pinned"] or s["alias"] or s["managed"]]
        if not include_subagents:
            items = [s for s in items if not s.get("parent_id") or s.get("orphan") or s["pinned"] or s["alias"]]
        if needle:
            items = [s for s in items if any(needle in str(s.get(k) or "").casefold()
                                             for k in ("alias", "title", "cwd", "id"))]
        items.sort(key=lambda s: -(s["updated_at"] or 0))
        rest = [s for s in items if not s["pinned"]]
        # pinned sessions never take the place of recent ones; renamed / console-started ones are never cut off
        selected = [s for s in items if s["pinned"]] + rest[:limit] + [s for s in rest[limit:] if s["alias"] or s["managed"]]
        if selected and selected[0]["kind"] == "claude":
            _claude_ancestors(items, selected)
        out += selected
    out.sort(key=lambda s: (not s["pinned"], -(s["updated_at"] or 0)))
    return out


def grouped(sessions: list[dict], defs: Any = None) -> list[dict]:
    """``[{kind, label, count, sessions}]`` in the console's CLI order (the order inside each group is kept)."""
    labels = _labels(defs)
    groups: dict[str, list[dict]] = {}
    for session in sessions:
        groups.setdefault(session["kind"], []).append(session)
    order = sorted(groups, key=lambda k: (KIND_ORDER.index(k) if k in KIND_ORDER else 99, k))
    return [{"kind": k, "label": labels.get(k, k), "count": len(groups[k]), "sessions": groups[k]} for k in order]


def find(defs: Any, home: Path, kind: str, session_id: str, *, env: Mapping[str, str] | None = None) -> dict | None:
    """The discovered session ``kind`` / ``session_id`` (hidden and blank ones included), or ``None``."""
    if not isinstance(session_id, str) or not session_id:
        return None
    for session in discover(defs, home, kind=kind, limit=5000, env=env, include_hidden=True, include_blank=True,
                            include_subagents=True):
        if session["id"] == session_id:
            return session
    return None


# ============================================================================================ context usage (§16.3)

#: Context windows by model-name prefix (longest prefix wins) when the CLI does not report one.
MODEL_WINDOWS: dict[str, int] = {
    "claude": 200_000,
    "gpt-5": 272_000,
    "gpt-4.1": 1_047_576,
    "gpt-4o": 128_000,
    "o3": 200_000,
    "o4-mini": 200_000,
    "codex-mini": 200_000,
}
#: A Codex rollout is read only this far from its end for its latest ``token_count``.
ROLLOUT_TAIL_BYTES = 256 * 1024


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def context_window(model: Any, used: int | None = None) -> int | None:
    """The built-in context window of ``model`` (None when unknown). A ``[1m]`` model, or a Claude context that
    already holds more than 200K tokens, has the 1M window."""
    if not isinstance(model, str) or not model.strip():
        return None
    name = model.strip().lower()
    if name.endswith("[1m]"):
        return 1_000_000
    name = name.split("/")[-1]
    best = max((prefix for prefix in MODEL_WINDOWS if name.startswith(prefix)), key=len, default=None)
    if best is None:
        return None
    window = MODEL_WINDOWS[best]
    if best == "claude" and used and used > window:
        return 1_000_000
    return window


def usage_event(used: int | None, limit: int | None, model: Any = None, turn: dict | None = None) -> dict:
    """The §16.3 ``usage`` event."""
    event: dict[str, Any] = {"type": "usage", "context": {
        "used": int(used) if used is not None else None, "limit": int(limit) if limit else None,
        "model": str(model) if isinstance(model, str) and model else None}}
    if turn:
        event["turn"] = dict(turn)
    return event


def claude_context_used(usage: Any) -> int:
    """What an assistant message's ``usage`` says the context holds: input + cache read + cache creation + output."""
    usage = usage if isinstance(usage, dict) else {}
    return sum(_int(usage.get(key)) for key in ("input_tokens", "cache_read_input_tokens",
                                                "cache_creation_input_tokens", "output_tokens"))


def codex_token_info(info: Any) -> dict | None:
    """``{used, limit, turn}`` from a Codex ``token_count`` ``info`` (None when it carries nothing)."""
    if not isinstance(info, dict):
        return None
    last = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
    limit = _int(info.get("model_context_window")) or None
    out: dict[str, Any] = {"limit": limit, "used": None, "turn": None}
    if last is not None:
        out["used"] = _int(last.get("input_tokens")) + _int(last.get("output_tokens"))
        turn = {"input": _int(last.get("input_tokens")), "output": _int(last.get("output_tokens"))}
        if _int(last.get("cached_input_tokens")):
            turn["cached"] = _int(last.get("cached_input_tokens"))
        out["turn"] = turn
    if out["used"] is None and limit is None:
        return None
    return out


def codex_rollout(home: Path, env: Mapping[str, str] | None, session_id: str) -> Path | None:
    """The rollout file of Codex thread ``session_id`` (the newest when several match), or None."""
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{7,127}", session_id):
        return None
    env = _env(env)
    globs = [g.replace("rollout-*.jsonl", f"rollout-*{session_id}.jsonl") for g in kind_globs(None)["codex"]]
    found = _scan(globs, Path(home), env)
    if not found:
        return None
    return max(found.values(), key=lambda item: item[1].st_mtime)[0]


def codex_context_file(path: Path) -> dict | None:
    """The latest context figures in a Codex rollout file (see :func:`codex_rollout`), read from its tail only:
    ``{used, limit, model, turn}`` (fields None when unknown), or None when there are no figures."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > ROLLOUT_TAIL_BYTES:
                handle.seek(size - ROLLOUT_TAIL_BYTES)
            data = handle.read(ROLLOUT_TAIL_BYTES)
    except OSError:
        return None
    return _codex_context_of(_records(data, skip_first=size > ROLLOUT_TAIL_BYTES))


def _codex_context_of(records: list[dict]) -> dict | None:
    info: dict | None = None
    model = None
    for record in records:
        kind, payload = _codex_payload(record)
        if kind == "turn_context" and isinstance(payload.get("model"), str):
            model = payload["model"]
        elif kind == "event_msg" and payload.get("type") == "token_count":
            found = codex_token_info(payload.get("info"))
            if found is not None:
                info = found
    if info is None:
        return None
    return {**info, "model": model}


# ============================================================================================ unified events (read)

class _Builder:
    """Collects §4 events; tool results update their call in place, streamed chunks are joined."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.tools: dict[str, dict] = {}
        #: gateway file-edit calls waiting for their result: call id -> (name, full arguments) (contract B)
        self.calls: dict[str, tuple[str, Any]] = {}
        self.usage: dict[str, int] = {}
        #: the latest context figures (§16.3): ``{used, limit, model, turn}``; one ``usage`` event at the end
        self.context: dict | None = None

    def add(self, event: dict, t: float | None = None, *, join: bool = False) -> dict | None:
        if event.get("type") in ("user", "message", "thinking") and not str(event.get("text") or "").strip() \
                and not join:
            return None
        if join and self.events:
            last = self.events[-1]
            if last["type"] == event["type"] and last.get("role") == event.get("role") and last.get("_join"):
                last["text"] = last.get("text", "") + str(event.get("text") or "")
                return last
        if t:
            event["t"] = round(t, 3)
        if join:
            event["_join"] = True
        if "text" in event:
            event["text"] = str(event["text"])
        self.events.append(event)
        return event

    def tool(self, call_id: str | None, t: float | None = None, **fields: Any) -> dict:
        key = str(call_id) if call_id else f"tool_{len(self.events)}"
        existing = self.tools.get(key)
        clean = {k: v for k, v in fields.items() if v is not None}
        if existing is not None:
            existing.update(clean)
            return existing
        event = {"type": "tool", "id": key, "name": clean.pop("name", "tool"), "title": "", "status": "running"}
        event.update(clean)
        if t:
            event["t"] = round(t, 3)
        self.events.append(event)
        self.tools[key] = event
        return event

    def count(self, **usage: int | None) -> None:
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                self.usage[key] = self.usage.get(key, 0) + int(value)

    def finish(self, session_id: str, *, max_events: int, dropped: int = 0, usage: dict | None = None) -> list[dict]:
        events = []
        for event in self.events:
            event.pop("_join", None)
            if event["type"] in ("user", "message", "thinking"):
                event["text"] = _clip(event.get("text", "").strip("\n"), TEXT_MAX)
                if not event["text"].strip():
                    continue
            if event["type"] == "tool":
                if event.get("status") == "running":
                    event["status"] = "ok"  # a finished transcript: no call is still running
                if "output" in event:
                    event["output"] = _clip(event["output"], OUTPUT_MAX)
            events.append(event)
        max_events = max(1, int(max_events or 2000))
        _cap_history_images(events)
        tail: list[dict] = []
        if self.context and (self.context.get("used") is not None or self.context.get("limit")) and max_events > 1:
            tail.append(usage_event(self.context.get("used"), self.context.get("limit"), self.context.get("model"),
                                    self.context.get("turn")))
        keep = max_events - 1 - len(tail)
        if len(events) > keep:
            dropped += len(events) - keep
            events = events[-keep:] if keep else []
        stamps = [e["t"] for e in events if e.get("t")]
        if tail and stamps:
            tail[0]["t"] = max(stamps)
        events += tail
        status: dict[str, Any] = {"type": "status", "state": "idle", "session_id": session_id}
        usage = usage if usage is not None else self.usage
        if usage:
            status["usage"] = {"input": int(usage.get("input", 0)), "output": int(usage.get("output", 0)),
                               "cost_usd": usage.get("cost_usd", 0)}
        if dropped:
            status["dropped"] = dropped
        if stamps:
            status["t"] = max(stamps)
        events.append(status)
        for seq, event in enumerate(events, 1):
            event["seq"] = seq
        return events


def map_handle_devices(events: list[dict], handles: Any) -> None:
    """Remote ``file_change`` events name the call's ``workspace_id`` as ``device`` (contract B): for the handles a
    console run had (``[{handle, device, name?}]``), the device's gateway id instead, plus ``device_name`` and the
    original ``workspace_id``. In place; other events and unknown handles stay as they are."""
    table = {h["handle"]: h for h in handles or [] if isinstance(h, dict) and isinstance(h.get("handle"), str)
             and h.get("handle") and isinstance(h.get("device"), str) and h.get("device")}
    if not table:
        return
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "file_change" or event.get("remote") is not True:
            continue
        known = table.get(event.get("device")) if isinstance(event.get("device"), str) else None
        if known is None:
            continue
        event["workspace_id"] = event["device"]
        event["device"] = known["device"]
        if known.get("name"):
            event["device_name"] = known["name"]


def _cap_history_images(events: list[dict], count: int | None = None, budget: int | None = None) -> None:
    """Only the newest :data:`HISTORY_IMAGES_MAX` images, together at most :data:`HISTORY_IMAGES_CHARS` characters
    of base64, keep their data; older ones become omitted stubs (``reason: "history"``). One history read then stays
    well under the federation message limit (``MAX_MESSAGE_BYTES``) of a remote device's reply."""
    count = HISTORY_IMAGES_MAX if count is None else count
    budget = HISTORY_IMAGES_CHARS if budget is None else budget
    kept = 0
    used = 0
    for event in reversed(events):
        images = event.get("images") if isinstance(event, dict) and event.get("type") == "tool" else None
        if not isinstance(images, list):
            continue
        for index in range(len(images) - 1, -1, -1):
            image = images[index]
            if not isinstance(image, dict) or not isinstance(image.get("data"), str):
                continue
            size = len(image["data"])
            if kept < count and used + size <= budget:
                kept += 1
                used += size
            else:
                images[index] = {"mime": image.get("mime"), "omitted": True, "bytes": _b64_bytes(image["data"]),
                                 "reason": "history"}


def _read_bytes(path: Path) -> tuple[bytes, int]:
    """``(data, dropped_bytes)``: the whole file, or its newest :data:`READ_BYTES` (starting on a whole line)."""
    if path.name.endswith(".zstd") or path.name.endswith(".zst"):
        data = _zstd_decompress(path, READ_BYTES * 4)
        if data is None:
            raise LookupError("zstd")
        if len(data) > READ_BYTES:
            cut = data.find(b"\n", len(data) - READ_BYTES)
            return data[cut + 1:], cut + 1
        return data, 0
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size <= READ_BYTES:
            return handle.read(), 0
        handle.seek(size - READ_BYTES)
        data = handle.read()
    cut = data.find(b"\n")
    return data[cut + 1:], size - READ_BYTES + cut + 1


def _title_for_tool(name: str, data: Any) -> str:
    if not isinstance(data, dict):
        return _title(str(data)) if isinstance(data, str) else ""
    for key in ("command", "cmd", "description", "file_path", "path", "pattern", "url", "query", "prompt", "notebook_path"):
        value = data.get(key)
        if isinstance(value, list):
            value = _shell_command(value)
        if isinstance(value, str) and value.strip():
            return _title(value)
    return ""


def _shell_command(argv: list) -> str:
    parts = [str(p) for p in argv]
    if len(parts) >= 3 and parts[1] in ("-lc", "-c") and os.path.basename(parts[0]) in ("bash", "sh", "zsh"):
        return parts[2]
    if len(parts) >= 3 and parts[0].lower().endswith(("powershell", "powershell.exe", "pwsh", "pwsh.exe")) \
            and parts[-2].lower() == "-command":
        return parts[-1]
    return " ".join(parts)


def _diff(path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile=path, tofile=path,
                                 lineterm="", n=2)
    return _clip("\n".join(lines), DIFF_MAX)


# --- tool media: images in tool results, diffs of the gateway's file tools (docs/agent-chat.md §4) -----------------

#: At most this many images on one ``tool`` event; each base64 string at most :data:`IMAGE_DATA_MAX` characters
#: (a larger one becomes ``{mime, omitted: true, bytes}``).
IMAGES_PER_TOOL = 4
IMAGE_DATA_MAX = 1_500_000
#: History: only the newest this many images of a transcript keep their data; older ones become omitted stubs.
HISTORY_IMAGES_MAX = 40
#: History: and all the kept images together at most this many base64 characters (newest first).
HISTORY_IMAGES_CHARS = 12_000_000
_IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/avif")
_BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")
_DATA_URL = re.compile(r"^data:([\w.+/-]+);base64,(.*)$", re.DOTALL)


def _b64_bytes(data: str) -> int:
    return max(0, len(data) * 3 // 4 - (len(data) - len(data.rstrip("="))))


def image_entry(mime: Any, data: Any) -> dict | None:
    """One ``images`` entry: ``{mime, data}`` (standard base64; URL-safe ``-`` / ``_`` are translated), or
    ``{mime, omitted: true, bytes, reason}`` when the base64 is over :data:`IMAGE_DATA_MAX` (``size``), the type is
    not a plain raster image (``type``) or the data is not base64 (``invalid``). None when there is no data at all."""
    if not isinstance(data, str) or not data:
        return None
    mime = str(mime or "image/png").strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if "\n" in data or " " in data or "\r" in data or "\t" in data:
        data = "".join(data.split())
    if "-" in data or "_" in data:
        data = data.replace("-", "+").replace("_", "/")
    if "=" not in data and len(data) % 4:
        data += "=" * (-len(data) % 4)
    reason = ("size" if len(data) > IMAGE_DATA_MAX else "type" if mime not in _IMAGE_MIMES
              else "invalid" if not _BASE64.fullmatch(data) or len(data) % 4 == 1 else "")
    if reason:
        return {"mime": mime[:100], "omitted": True, "bytes": _b64_bytes(data), "reason": reason}
    return {"mime": mime, "data": data}


def _image_of(item: dict) -> dict | None:
    """Claude ``{type: image, source: {type: base64, media_type, data}}``, MCP ``{type: image, data, mimeType}``,
    an OpenAI-style ``{type: input_image, image_url: "data:…"}``."""
    kind = item.get("type")
    if kind == "image":
        source = item.get("source")
        if isinstance(source, dict):
            if source.get("type") not in (None, "base64"):
                return None
            return image_entry(source.get("media_type") or source.get("mediaType"), source.get("data"))
        return image_entry(item.get("mimeType") or item.get("mime_type") or item.get("media_type"), item.get("data"))
    if kind in ("input_image", "image_url"):
        url = item.get("image_url")
        if isinstance(url, dict):
            url = url.get("url")
        match = _DATA_URL.match(url) if isinstance(url, str) else None
        return image_entry(match.group(1), match.group(2)) if match else None
    return None


def tool_images(content: Any, limit: int = IMAGES_PER_TOOL) -> list[dict]:
    """The images in a tool result's content (a list of blocks, a ``{content: [...]}`` result, ACP's
    ``{type: content, content: {...}}`` wrappers), at most ``limit``."""
    found: list[dict] = []

    def walk(value: Any, depth: int) -> None:
        if len(found) >= limit or depth > 4:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, dict):
            entry = _image_of(value)
            if entry is not None:
                found.append(entry)
            elif value.get("type") in (None, "content", "tool_result", "mcp_tool_call_result") or "Ok" in value:
                for key in ("content", "Ok", "result"):
                    if isinstance(value.get(key), (list, dict)):
                        walk(value[key], depth + 1)

    walk(content, 0)
    return found[:limit]


def _gateway_base(name: str, bare: bool) -> str | None:
    """``edit_file`` from ``mcp__<server>__edit_file`` (Claude), ``<server>.edit_file`` (Codex), ``<server>__edit_file``
    (Codex rollouts); a bare name only when the caller knows it is the gateway's (``bare``)."""
    name = str(name or "")
    if name.startswith("mcp__") and "__" in name[5:]:
        return name.rsplit("__", 1)[1]
    if "__" in name:
        return name.rsplit("__", 1)[1]
    if "." in name:
        return name.rsplit(".", 1)[1]
    if bare:
        return name.removeprefix("nx_")
    return None


def _json_arg(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        parsed = _json_loads(value)
        return parsed if isinstance(parsed, dict) else value
    return value


def gateway_call(name: str, args: Any, *, bare: bool = False) -> tuple[str, dict, str | None] | None:
    """``(tool, arguments, device)`` when ``name(args)`` is a call of an Agent Nexus file-editing device tool,
    directly or through ``tooluse(tool=…, arguments=…)``; None otherwise. ``device`` is the ``workspace_id`` (or the
    device named in tooluse's ``mcp_id`` / ``"<device>.tool"``) when the call names one."""
    base = _gateway_base(name, bare)
    args = _json_arg(args)
    if not base or not isinstance(args, dict):
        return None
    device = args.get("workspace_id") if isinstance(args.get("workspace_id"), str) else None
    if base == "tooluse":
        tool = str(args.get("tool") or args.get("name") or "")
        inner = _json_arg(args.get("arguments"))
        if not isinstance(inner, dict):
            return None
        hint = None
        if "." in tool:
            hint, tool = tool.rsplit(".", 1)
        mcp_id = args.get("mcp_id") if isinstance(args.get("mcp_id"), str) else hint
        if mcp_id and "/" in mcp_id:
            mcp_id = mcp_id.split("/", 1)[0]
        if mcp_id in ("nexus", "device", "workspace"):
            mcp_id = None
        device = inner.get("workspace_id") if isinstance(inner.get("workspace_id"), str) else device or mcp_id
        base, args = tool, inner
    if base == "edit_file" and isinstance(args.get("path"), str) and isinstance(args.get("old_string"), str) \
            and isinstance(args.get("new_string"), str):
        return base, args, device
    if base == "file_write" and isinstance(args.get("path"), str) and isinstance(args.get("content"), str):
        return base, args, device
    if base == "patch_file" and isinstance(args.get("patch"), str):
        return base, args, device
    return None


def _result_failed(output: Any) -> bool:
    """A device tool answered with an error (``{"status": "error"}``, ``isError``, an ``error`` field)."""
    parsed = _json_arg(output) if isinstance(output, str) else output
    if not isinstance(parsed, dict):
        return False
    if parsed.get("isError") is True or parsed.get("is_error") is True or parsed.get("ok") is False:
        return True
    status = parsed.get("status")
    if isinstance(status, str) and status.lower() in ("error", "failed", "denied"):
        return True
    return bool(parsed.get("error")) and status != "ok"


def _udiff(path: str, old: str, new: str, limit: int) -> str:
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile=f"a/{path}", tofile=f"b/{path}", n=2)
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return _clip(text, limit)


def _patch_header_path(raw: str) -> str | None:
    value = raw.split("\t", 1)[0].strip().strip('"')
    if value == "/dev/null" or not value:
        return None
    return value[2:] if value[:2] in ("a/", "b/") else value


def unified_patch_files(patch: str, limit: int = DIFF_MAX) -> list[dict]:
    """``[{path, kind, diff}]`` per file section of a unified diff (``---``/``+++`` headers)."""
    out: list[dict] = []
    lines = patch.replace("\r\n", "\n").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
            old, new = _patch_header_path(line[4:]), _patch_header_path(lines[index + 1][4:])
            body = [line, lines[index + 1]]
            index += 2
            while index < len(lines) and not (lines[index].startswith("--- ") and index + 1 < len(lines)
                                              and lines[index + 1].startswith("+++ ")) \
                    and not lines[index].startswith("diff --git "):
                body.append(lines[index])
                index += 1
            while body and not body[-1].strip():
                body.pop()
            path = new or old
            if path:
                out.append({"path": path, "kind": "add" if old is None else "delete" if new is None else "edit",
                            "diff": _clip("\n".join(body) + "\n", limit)})
            continue
        index += 1
    return out


def gateway_file_changes(name: str, args: Any, *, output: Any = "", failed: bool = False, bare: bool = False,
                         device: str | None = None, diff_max: int = DIFF_MAX) -> list[dict]:
    """The ``file_change`` events (contract B) of a finished gateway file-edit call: ``{type: file_change, path,
    kind, diff, remote: true, device?}``. Nothing for other tools, failed calls and ``dry_run``."""
    if failed:
        return []
    call = gateway_call(name, args, bare=bare)
    if call is None or _result_failed(output):
        return []
    tool, data, named = call
    extra: dict[str, Any] = {"remote": True}
    if named or device:
        extra["device"] = named or device
    path = data.get("path")
    if tool == "edit_file":
        return [{"type": "file_change", "path": path, "kind": "edit",
                 "diff": _udiff(path, data["old_string"], data["new_string"], diff_max), **extra}]
    if tool == "file_write":
        mode = str(data.get("mode") or "overwrite")
        return [{"type": "file_change", "path": path, "kind": "edit" if mode == "append" else "add",
                 "diff": _udiff(path, "", data["content"], diff_max), **extra}]
    if data.get("dry_run") in (True, "true", 1):
        return []
    return [{"type": "file_change", **change, **extra} for change in unified_patch_files(data["patch"], diff_max)]


# --- Claude ------------------------------------------------------------------------------------------------------

def _claude_feed(builder: _Builder, records: list[dict]) -> None:
    seen_usage: set[str] = set()
    for record in records:
        kind = record.get("type")
        if record.get("isSidechain") or kind not in ("user", "assistant"):
            continue
        t = _ts(record.get("timestamp"))
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        content = message.get("content")
        if kind == "user":
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "tool_result":
                        output = item.get("content")
                        images = tool_images(output)
                        output = output if isinstance(output, str) else _text_of(output)
                        failed = bool(item.get("is_error"))
                        builder.tool(item.get("tool_use_id"), t, output=output, images=images or None,
                                     status="error" if failed else "ok")
                        call = builder.calls.pop(str(item.get("tool_use_id") or ""), None)
                        if call is not None:
                            for change in gateway_file_changes(call[0], call[1], output=output, failed=failed):
                                builder.add(change, t)
            text = _claude_user_text(record)
            if text is not None:
                builder.add({"type": "user", "text": text}, t)
            continue
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
        key = message.get("id") or record.get("uuid")
        if usage and claude_context_used(usage) and message.get("model") != "<synthetic>":
            used = claude_context_used(usage)
            model = message.get("model") if isinstance(message.get("model"), str) and message["model"] else \
                (builder.context or {}).get("model")
            turn = {"input": sum(_int(usage.get(k)) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                "output": _int(usage.get("output_tokens"))}
            if _int(usage.get("cache_read_input_tokens")):
                turn["cached"] = _int(usage.get("cache_read_input_tokens"))
            builder.context = {"used": used, "limit": context_window(model, used), "model": model, "turn": turn}
        if usage and key not in seen_usage:
            seen_usage.add(key)
            builder.count(input=sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                output=usage.get("output_tokens"))
        if isinstance(content, str):
            builder.add({"type": "message", "role": "assistant", "text": content}, t)
            continue
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                builder.add({"type": "message", "role": "assistant", "text": item.get("text") or ""}, t)
            elif itype in ("thinking", "redacted_thinking"):
                builder.add({"type": "thinking", "text": item.get("thinking") or ""}, t)
            elif itype in ("tool_use", "server_tool_use"):
                name = str(item.get("name") or "tool")
                data = item.get("input") if isinstance(item.get("input"), dict) else {}
                builder.tool(item.get("id"), t, name=name, title=_title_for_tool(name, data), input=_shrink(data))
                _claude_file_change(builder, name, data, t)
                if item.get("id") and gateway_call(name, data) is not None:
                    builder.calls[str(item["id"])] = (name, data)


def _claude_file_change(builder: _Builder, name: str, data: dict, t: float | None) -> None:
    path = data.get("file_path") or data.get("notebook_path")
    if not isinstance(path, str) or not path:
        return
    if name == "Edit":
        diff = _diff(path, str(data.get("old_string") or ""), str(data.get("new_string") or ""))
        builder.add({"type": "file_change", "path": path, "kind": "edit", "diff": diff}, t)
    elif name == "MultiEdit":
        diffs = [_diff(path, str(e.get("old_string") or ""), str(e.get("new_string") or ""))
                 for e in data.get("edits") or [] if isinstance(e, dict)]
        builder.add({"type": "file_change", "path": path, "kind": "edit", "diff": _clip("\n".join(diffs), DIFF_MAX)}, t)
    elif name == "Write":
        diff = _diff(path, "", str(data.get("content") or ""))
        builder.add({"type": "file_change", "path": path, "kind": "add", "diff": diff}, t)
    elif name == "NotebookEdit":
        builder.add({"type": "file_change", "path": path, "kind": "edit", "diff": ""}, t)


# --- Codex -------------------------------------------------------------------------------------------------------

def _patch_changes(patch: str) -> list[dict]:
    """``apply_patch`` envelopes: ``*** Add File: / *** Update File: / *** Delete File:`` blocks."""
    changes: list[dict] = []
    current: dict | None = None
    for line in patch.splitlines():
        match = re.match(r"^\*\*\* (Add|Update|Delete) File: (.+)$", line)
        if match:
            current = {"type": "file_change", "path": match.group(2).strip(),
                       "kind": {"Add": "add", "Update": "edit", "Delete": "delete"}[match.group(1)], "diff": []}
            changes.append(current)
            continue
        if line.startswith("*** Move to: ") and current:
            current["path"] = line[len("*** Move to: "):].strip()
            continue
        if line.startswith("*** ") or current is None:
            continue
        current["diff"].append(line)
    for change in changes:
        change["diff"] = _clip("\n".join(change["diff"]), DIFF_MAX)
    return changes


def _codex_args(raw: Any) -> Any:
    if isinstance(raw, str):
        parsed = _json_loads(raw)
        return parsed if parsed is not None else raw
    return raw


def _codex_output(raw: Any) -> tuple[str, bool]:
    """``(text, failed)`` of a ``function_call_output`` / ``custom_tool_call_output``."""
    failed = False
    if isinstance(raw, str):
        parsed = _json_loads(raw) if raw.lstrip().startswith("{") else None
        if isinstance(parsed, dict):
            raw = parsed
        else:
            return raw, False
    if isinstance(raw, dict):
        if raw.get("success") is False:
            failed = True
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        code = meta.get("exit_code", raw.get("exit_code"))
        if isinstance(code, int) and code != 0:
            failed = True
        text = raw.get("output", raw.get("content"))
        return (text if isinstance(text, str) else _text_of(text) or json.dumps(raw, ensure_ascii=False)), failed
    if isinstance(raw, list):
        return _text_of(raw), False
    return "" if raw is None else str(raw), False


def _codex_feed(builder: _Builder, records: list[dict]) -> dict:
    usage: dict = {}
    model = None
    for record in records:
        kind, payload = _codex_payload(record)
        t = _ts(record.get("timestamp"))
        if kind == "turn_context" and isinstance(payload.get("model"), str):
            model = payload["model"]
            if builder.context is not None:
                builder.context["model"] = model
            continue
        if kind == "event_msg":
            if payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                total = payload["info"].get("total_token_usage")
                if isinstance(total, dict):
                    usage = {"input": int(total.get("input_tokens") or 0), "output": int(total.get("output_tokens") or 0)}
                found = codex_token_info(payload["info"])
                if found is not None:
                    limit = found["limit"] or (builder.context or {}).get("limit") or context_window(model)
                    builder.context = {**found, "limit": limit, "model": model}
            elif payload.get("type") == "error" and payload.get("message"):
                builder.add({"type": "error", "text": str(payload["message"])}, t)
            elif payload.get("type") == "mcp_tool_call_end" and payload.get("call_id"):
                # the MCP result in full (the response item may carry only its text): its images
                tool = builder.tools.get(str(payload["call_id"]))
                images = tool_images(payload.get("result"))
                if tool is not None and images and not tool.get("images"):
                    tool["images"] = images
            continue
        if kind not in ("response_item", None):
            continue
        ptype = payload.get("type")
        if ptype == "message":
            role = payload.get("role")
            if role == "user":
                text = _codex_user_text(payload)
                if text:
                    builder.add({"type": "user", "text": text}, t)
                last = builder.events[-1] if builder.events else None
                if not text and last is not None and last.get("type") == "tool" and last.get("name") == "view_image" \
                        and not last.get("images"):
                    # view_image: Codex hands the picture to the model as a user message right after the call
                    images = tool_images(payload.get("content"))
                    if images:
                        last["images"] = images
            elif role == "assistant":
                builder.add({"type": "message", "role": "assistant", "text": _text_of(payload.get("content"))}, t)
        elif ptype == "reasoning":
            text = _text_of(payload.get("summary")) or _text_of(payload.get("content"))
            builder.add({"type": "thinking", "text": text}, t)
        elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
            name = str(payload.get("name") or ("shell" if ptype == "local_shell_call" else "tool"))
            data = _codex_args(payload.get("arguments") if ptype == "function_call" else payload.get("input"))
            if ptype == "local_shell_call":
                data = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            call_id = payload.get("call_id") or payload.get("id")
            patch = None
            if name == "apply_patch":
                patch = data if isinstance(data, str) else (data.get("input") if isinstance(data, dict) else None)
                title = ", ".join(c["path"] for c in _patch_changes(patch or ""))[:TITLE_MAX] or "apply_patch"
            elif isinstance(data, dict) and isinstance(data.get("command"), list):
                argv = data["command"]
                if argv[:1] == ["apply_patch"] and len(argv) > 1:
                    patch = str(argv[1])
                title = _title(_shell_command(argv))
            else:
                title = _title_for_tool(name, data)
            status = None
            if payload.get("status") in ("completed", "failed", "incomplete"):
                status = "error" if payload["status"] == "failed" else None
            builder.tool(call_id, t, name=name, title=title,
                         input=_shrink(data if isinstance(data, dict) else {"input": data}), status=status)
            for change in _patch_changes(patch or ""):
                builder.add(change, t)
            if call_id and gateway_call(name, data) is not None:
                builder.calls[str(call_id)] = (name, data)
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            raw = payload.get("output")
            images = tool_images(_json_arg(raw) if isinstance(raw, str) else raw)
            text, failed = _codex_output(raw)
            builder.tool(payload.get("call_id"), t, output=text, status="error" if failed else "ok",
                         images=images or None)
            call = builder.calls.pop(str(payload.get("call_id") or ""), None)
            if call is not None:
                parsed = _json_arg(raw) if isinstance(raw, str) else raw
                failed = failed or (isinstance(parsed, dict) and _result_failed(parsed))
                for change in gateway_file_changes(call[0], call[1], output=text, failed=failed):
                    builder.add(change, t)
        elif ptype == "web_search_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            builder.tool(payload.get("id"), t, name="web_search", title=_title(str(action.get("query") or "")),
                         input=_shrink(action), status="error" if payload.get("status") == "failed" else "ok")
    if builder.context is not None and not builder.context.get("limit"):
        builder.context["limit"] = context_window(builder.context.get("model"))
    return usage


# --- Gemini ------------------------------------------------------------------------------------------------------

def _gemini_feed(builder: _Builder, records: list[dict]) -> None:
    for message in records:
        mtype = message.get("type") or message.get("role")
        t = _ts(message.get("timestamp"))
        if mtype == "user":
            text = _gemini_text(message)
            builder.add({"type": "user", "text": text}, t)
        elif mtype in ("gemini", "model", "assistant"):
            for thought in message.get("thoughts") or []:
                if isinstance(thought, dict):
                    subject, body = thought.get("subject"), thought.get("description")
                    text = f"**{subject}**\n{body}" if subject and body else (subject or body or "")
                    builder.add({"type": "thinking", "text": text}, _ts(thought.get("timestamp")) or t)
            text = _gemini_text(message)
            builder.add({"type": "message", "role": "assistant", "text": text}, t)
            for call in message.get("toolCalls") or []:
                if not isinstance(call, dict):
                    continue
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                status = str(call.get("status") or "").lower()
                output = call.get("resultDisplay")
                if not isinstance(output, str):
                    output = _gemini_result(call.get("result"))
                builder.tool(call.get("id"), _ts(call.get("timestamp")) or t, name=str(call.get("name") or "tool"),
                             title=_title(str(call.get("description") or "")) or _title_for_tool("", args),
                             input=_shrink(args), output=output,
                             status="error" if status in ("error", "failed", "cancelled") else "ok")
            tokens = message.get("tokens") if isinstance(message.get("tokens"), dict) else {}
            builder.count(input=tokens.get("input"), output=tokens.get("output"))
        elif mtype == "error":
            builder.add({"type": "error", "text": _gemini_text(message)}, t)


def _gemini_result(result: Any) -> str:
    texts = []
    for part in result if isinstance(result, list) else [result]:
        if isinstance(part, dict):
            response = part.get("functionResponse", {}).get("response") if isinstance(
                part.get("functionResponse"), dict) else None
            if isinstance(response, dict):
                value = response.get("output", response.get("content", response.get("error")))
                texts.append(value if isinstance(value, str) else json.dumps(response, ensure_ascii=False))
            elif isinstance(part.get("text"), str):
                texts.append(part["text"])
        elif isinstance(part, str):
            texts.append(part)
    return "\n".join(texts)


# --- lenient (dsh / custom / ACP-shaped) ---------------------------------------------------------------------------

_ACP_STATUS = {"pending": "running", "in_progress": "running", "completed": "ok", "failed": "error"}
_USER_TYPES = ("user", "user_message", "human", "prompt", "input")
_ASSISTANT_TYPES = ("assistant", "assistant_message", "agent_message", "ai", "model", "response", "output")


def _generic_feed(builder: _Builder, records: list[dict]) -> None:
    for record in records:
        try:
            _generic_one(builder, record)
        except (TypeError, ValueError, AttributeError):
            continue


def _dsh_text(content: Any) -> str:
    """Only the ``text`` blocks: an embedded ``resource`` (the console's system prompt) is not the user's words."""
    if isinstance(content, str):
        return content
    return "".join(str(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _dsh_v4_one(builder: _Builder, record: dict) -> bool:
    """DeepSeek Harness ``session.v4`` records (checked on a real device): ``user/message`` (only ``source.kind ==
    "user"`` is the person; runtime-context / skill-catalog are injected), ``assistant/message`` with ``reasoning`` /
    ``text`` / ``tool-call`` blocks, ``tool/result`` and ``turn/end``. Returns False for anything else."""
    rtype = record.get("type")
    data = record.get("data")
    if not isinstance(rtype, str) or "/" not in rtype or not isinstance(data, dict):
        return False
    t = _ts(record.get("time"))
    if rtype == "user/message":
        if (data.get("source") or {}).get("kind") == "user":
            text = _dsh_text(data.get("content")).strip()
            if text:
                builder.add({"type": "user", "text": text}, t)
        return True
    if rtype == "assistant/message":
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "reasoning" and str(block.get("text") or "").strip():
                builder.add({"type": "thinking", "text": block["text"]}, t)
            elif kind == "text" and str(block.get("text") or "").strip():
                builder.add({"type": "message", "role": "assistant", "text": block["text"]}, t)
            elif kind == "tool-call":
                name = str(block.get("name") or "tool")
                args = _codex_args(block.get("arguments"))
                builder.tool(block.get("id"), t, name=name, title=_title_for_tool(name, args),
                             input=_shrink(args if isinstance(args, dict) else {"input": args}))
        return True
    if rtype == "tool/result":
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        builder.tool(message.get("toolCallId") or (message.get("source") or {}).get("callId"), t,
                     output=_text_of(message.get("content")), status="error" if message.get("isError") else "ok")
        return True
    if rtype == "turn/end":
        reason = str((data.get("reason") or {}).get("kind") or "")
        if reason and reason != "completed":
            builder.add({"type": "status", "state": "stopped" if "cancel" in reason or "interrupt" in reason
                         else "failed", "reason": reason}, t)
        return True
    return rtype in ("tool/call", "session/title", "turn/start", "step/start", "step/end", "system/message",
                     "agent/inbox/spliced", "request/header", "request/context", "permission/preset", "sandbox/mode",
                     "approval/policy") or rtype.startswith("session-log-")


def _generic_one(builder: _Builder, record: dict) -> None:
    if _dsh_v4_one(builder, record):
        return
    t = _ts(record.get("timestamp") or record.get("ts") or record.get("time") or record.get("createdAt"))
    for key in ("payload", "data", "event", "record"):
        inner = record.get(key)
        if isinstance(inner, dict) and ("type" in inner or "role" in inner or "sessionUpdate" in inner):
            t = t or _ts(inner.get("timestamp"))
            record = inner
            break
    params = record.get("params") if isinstance(record.get("params"), dict) else None
    update = record.get("update") if isinstance(record.get("update"), dict) else (
        params.get("update") if params and isinstance(params.get("update"), dict) else None)
    if update is None and "sessionUpdate" in record:
        update = record
    if update is not None:
        _acp_update(builder, update, t)
        return
    message = record.get("message") if isinstance(record.get("message"), dict) else record
    role = str(message.get("role") or "").lower()
    rtype = str(record.get("type") or message.get("type") or "").lower()
    content = message.get("content", message.get("text", message.get("parts")))
    if isinstance(message.get("message"), str):
        content = message["message"]
    if rtype in ("thinking", "reasoning", "thought"):
        builder.add({"type": "thinking", "text": _text_of(content) or str(record.get("text") or "")}, t)
        return
    if rtype in ("tool_call", "tool_use", "function_call", "tool"):
        name = str(record.get("name") or record.get("tool") or "tool")
        data = _codex_args(record.get("input", record.get("arguments", record.get("args"))))
        builder.tool(record.get("id") or record.get("call_id") or record.get("toolCallId"), t, name=name,
                     title=_title(str(record.get("title") or "")) or _title_for_tool(name, data),
                     input=_shrink(data if isinstance(data, dict) else {"input": data}),
                     **({"output": _text_of(record["output"]) if not isinstance(record["output"], str) else record["output"]}
                        if "output" in record else {}))
        return
    if rtype in ("tool_result", "function_call_output", "tool_output"):
        output = record.get("output", record.get("content", record.get("result")))
        builder.tool(record.get("tool_use_id") or record.get("call_id") or record.get("id"), t,
                     output=output if isinstance(output, str) else _text_of(output),
                     status="error" if record.get("is_error") or record.get("error") else "ok")
        return
    if rtype == "error":
        builder.add({"type": "error", "text": str(record.get("message") or record.get("text") or "出错了")}, t)
        return
    if role in ("user", "human") or (not role and rtype in _USER_TYPES):
        text = _text_of(content)
        if text and not text.lstrip().startswith("<"):
            builder.add({"type": "user", "text": text}, t)
    elif role in ("assistant", "model", "ai", "agent") or (not role and rtype in _ASSISTANT_TYPES):
        for key in ("reasoning", "thinking", "reasoning_content"):
            if isinstance(message.get(key), str):
                builder.add({"type": "thinking", "text": message[key]}, t)
        builder.add({"type": "message", "role": "assistant", "text": _text_of(content)}, t)


def _acp_update(builder: _Builder, update: dict, t: float | None) -> None:
    kind = update.get("sessionUpdate")
    content = update.get("content")
    if kind == "agent_message_chunk":
        builder.add({"type": "message", "role": "assistant", "text": _text_of(content)}, t, join=True)
    elif kind == "user_message_chunk":
        builder.add({"type": "user", "text": _text_of(content)}, t, join=True)
    elif kind == "agent_thought_chunk":
        builder.add({"type": "thinking", "text": _text_of(content)}, t, join=True)
    elif kind in ("tool_call", "tool_call_update"):
        output, changes = None, []
        if isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "diff" and isinstance(item.get("path"), str):
                    changes.append({"type": "file_change", "path": item["path"],
                                    "kind": "add" if item.get("oldText") in (None, "") else "edit",
                                    "diff": _diff(item["path"], str(item.get("oldText") or ""),
                                                  str(item.get("newText") or ""))})
                else:
                    texts.append(_text_of(item.get("content") if isinstance(item, dict) else item))
            output = "\n".join(x for x in texts if x) or None
        raw = update.get("rawInput")
        images = tool_images(content) if isinstance(content, list) else []
        builder.tool(update.get("toolCallId"), t, name=str(update.get("kind") or "tool") if kind == "tool_call" else None,
                     title=_title(str(update.get("title") or "")) or None,
                     input=_shrink(raw) if isinstance(raw, dict) else None, output=output,
                     status=_ACP_STATUS.get(str(update.get("status") or ""), None), images=images or None)
        for change in changes:
            builder.add(change, t)


# --- read --------------------------------------------------------------------------------------------------------

def read(defs: Any, home: Path, kind: str, session_id: str, *, max_events: int = 2000,
         env: Mapping[str, str] | None = None) -> list[dict]:
    """The session's transcript as §4 events (``seq`` from 1, ``t`` in epoch seconds), oldest first, ending with a
    ``status`` event (``state: idle``, ``session_id``, ``usage`` when known, ``dropped`` when older records were left
    out). Raises ``LookupError`` when the session does not exist; unreadable content gives an ``error`` event."""
    session = find(defs, Path(home), kind, session_id, env=env)
    if session is None:
        raise LookupError(f"找不到会话 {session_id}")
    return read_session(session, max_events=max_events)


def read_session(session: dict, *, max_events: int = 2000) -> list[dict]:
    """:func:`read` for a session dict from :func:`discover`."""
    kind, session_id = session["kind"], session["id"]
    builder = _Builder()
    path = Path(session["file"]) if session.get("file") else None
    if path is None:
        logs = [Path(f) for f in session.get("files") or [] if f.endswith("logs.json")]
        if kind == "gemini" and logs:
            _gemini_logs_feed(builder, logs[0], session_id)
            return builder.finish(session_id, max_events=max_events)
        builder.add({"type": "error", "text": "这个会话只有索引信息，没有找到记录文件，无法显示历史；仍然可以发消息续接。"})
        return builder.finish(session_id, max_events=max_events)
    try:
        if kind == "codex" and len(session.get("own_files") or []) > 1:
            data, dropped_bytes = _codex_join([Path(f) for f in session["own_files"]])
        else:
            data, dropped_bytes = _read_bytes(path)
    except LookupError:
        builder.add({"type": "error", "text": "会话记录是 zstd 压缩的，这台设备缺少解压支持（安装 Python 包 zstandard 或 zstd "
                                                 "命令后可显示），暂时只能显示会话信息；仍然可以发消息续接。"})
        return builder.finish(session_id, max_events=max_events)
    except ValueError:
        builder.add({"type": "error", "text": "会话记录文件已损坏或格式不受支持，无法显示历史；仍然可以发消息续接。"})
        return builder.finish(session_id, max_events=max_events)
    except OSError as error:
        builder.add({"type": "error", "text": f"读取会话记录失败：{error.strerror or error}"})
        return builder.finish(session_id, max_events=max_events)
    dropped = 1 if dropped_bytes else 0
    usage = None
    if path.suffix == ".json":
        parsed = _json_loads(data)
        records, _meta = _json_records(parsed)
        if kind == "gemini":
            _gemini_feed(builder, records)
        else:
            _generic_feed(builder, records)
    else:
        records = _records(data)
        if kind == "claude":
            _claude_feed(builder, records)
        elif kind == "codex":
            usage = _codex_feed(builder, records) or None
        else:
            _generic_feed(builder, records)
    if not builder.events and not records and data.strip():
        builder.add({"type": "error", "text": "无法识别这个会话文件的格式，只能显示会话信息；仍然可以发消息续接。"})
    return builder.finish(session_id, max_events=max_events, dropped=dropped, usage=usage)


def _codex_line_key(line: bytes) -> bytes:
    """A rollout line compared by content: Codex stamps every line with the time it wrote it, so a copy of the
    history in a newer rollout differs from the original only in ``timestamp``."""
    record = _json_loads(line)
    if not isinstance(record, dict):
        return line
    record = {k: v for k, v in record.items() if k != "timestamp"}
    return json.dumps(record, sort_keys=True, ensure_ascii=False).encode("utf-8", "replace")


def _codex_line(line: bytes) -> tuple[str | None, dict]:
    record = _json_loads(line)
    return _codex_payload(record) if isinstance(record, dict) else (None, {})


def _codex_is_meta(line: bytes) -> bool:
    return b'"session_meta"' in line[:400] and _codex_line(line)[0] == "session_meta"


def _codex_join(paths: list[Path]) -> tuple[bytes, int]:
    """The history of a Codex thread written to several rollouts, oldest first (by mtime -- the newest is the one
    Codex kept appending to). A newer rollout either starts with a copy of the history before it (compared by
    content, ignoring ``timestamp``) -- the copied prefix is skipped -- or holds only the new turns, which are
    appended; one that holds the older history's first prompt anywhere else replaces it. Real repeats inside a
    file stay. A rollout whose start was cut off (bigger than ``READ_BYTES``) drops the older ones, so the only gap
    is at the start, and the joined data is bounded by ``READ_BYTES``. ``(data, dropped_bytes)`` as
    :func:`_read_bytes`."""
    dated = []
    for path in paths:
        try:
            dated.append((path.stat().st_mtime, str(path), path))
        except OSError:
            continue
    lines: list[bytes] = []
    keys: list[bytes] = []
    dropped = 0
    for _mtime, _name, path in sorted(dated):
        data, lost = _read_bytes(path)
        new = [line.strip() for line in data.splitlines() if line.strip()]
        new_keys = [_codex_line_key(line) for line in new]
        if lost or not lines:
            dropped += lost + sum(len(line) + 1 for line in lines)
            lines, keys = new, new_keys
            continue
        start = 0
        while start < len(new) and _codex_is_meta(new[start]):
            start += 1  # the newer rollout's own session_meta: the older one already opens the history
        base = 0
        while base < len(lines) and _codex_is_meta(lines[base]):
            base += 1
        same = 0
        while base + same < len(keys) and start + same < len(new_keys) and keys[base + same] == new_keys[start + same]:
            same += 1
        if same == 0:
            first_prompt = next((key for line, key in zip(lines, keys)
                                 if _codex_user_text(_codex_line(line)[1])), None)
            if first_prompt is not None and first_prompt in new_keys:
                # a self-contained newer rollout (the history copied in some other shape): read it alone
                dropped += sum(len(line) + 1 for line in lines)
                lines, keys = new, new_keys
                continue
        lines += new[start + same:]
        keys += new_keys[start + same:]
    total = sum(len(line) + 1 for line in lines)
    cut = 0
    while total > READ_BYTES and cut < len(lines):
        total -= len(lines[cut]) + 1
        dropped += len(lines[cut]) + 1
        cut += 1
    return b"\n".join(lines[cut:]) + b"\n", dropped


def _gemini_logs_feed(builder: _Builder, path: Path, session_id: str) -> None:
    try:
        data = json.loads(path.read_bytes()) if path.stat().st_size <= JSON_MAX_BYTES else []
    except (OSError, ValueError):
        data = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and entry.get("sessionId") == session_id and entry.get("type", "user") == "user":
            builder.add({"type": "user", "text": str(entry.get("message") or "")}, _ts(entry.get("timestamp")))


# ============================================================================================ deleting files

def delete_files(defs: Any, home: Path, kind: str, session_id: str, *,
                 env: Mapping[str, str] | None = None) -> list[str]:
    """Delete the session's own files -- only those the discovery globs match, never a file shared with other
    sessions (Gemini's ``logs.json``). Returns the deleted paths; raises ``LookupError`` when the session is unknown,
    ``OSError`` when a file could not be removed."""
    home = Path(home)
    env = _env(env)
    session = find(defs, home, kind, session_id, env=env)
    if session is None:
        raise LookupError(f"找不到会话 {session_id}")
    globs = kind_globs(defs).get(kind, [])
    owner = required_owner(home)
    deleted = []
    for name in session.get("own_files") or []:
        path = Path(name)
        if not _matches_globs(path, globs, home, env) or not _owned(path, owner):
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        deleted.append(str(path))
        if path.parent.name == session_id:
            try:
                path.parent.rmdir()  # dsh keeps one folder per session; only when nothing else is left in it
            except OSError:
                pass
    clear_cache()
    return deleted


# ============================================================================================ moving a session (§19)

#: Claude Code cuts a project folder name to this many characters and adds a hash of the path.
CLAUDE_DIR_MAX = 200
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _java_hash(text: str) -> int:
    """JavaScript's ``h = (h << 5) - h + charCodeAt(i) | 0`` over UTF-16 code units (Claude Code's folder hash)."""
    h = 0
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        h = (h * 31 + (data[i] | data[i + 1] << 8)) & 0xFFFFFFFF
    return h - (1 << 32) if h >= 1 << 31 else h


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if not n:
            return out


def claude_project_name(cwd: str) -> str:
    """The folder under ``~/.claude/projects`` Claude Code keeps a working folder's sessions in: every character
    but ``[A-Za-z0-9]`` becomes ``-``; past 200 characters the name is cut and ``-<base36 |hash|>`` added."""
    import unicodedata
    cwd = unicodedata.normalize("NFC", cwd)
    # JavaScript replaces UTF-16 code units: a character outside the BMP becomes two dashes
    name = "".join(c if c.isascii() and c.isalnum() else "--" if ord(c) > 0xFFFF else "-" for c in cwd)
    if len(name) <= CLAUDE_DIR_MAX:
        return name
    return f"{name[:CLAUDE_DIR_MAX]}-{_base36(abs(_java_hash(cwd)))}"


def claude_config_dir(home: Path, env: Mapping[str, str] | None = None) -> Path:
    value = _env(env).get("CLAUDE_CONFIG_DIR")
    return Path(os.path.expanduser(value)) if value else Path(home) / ".claude"


def claude_project_dir(home: Path, cwd: str, env: Mapping[str, str] | None = None) -> Path:
    return claude_config_dir(home, env) / "projects" / claude_project_name(cwd)


class _Walk:
    """Root copying into a run-as account's folders (POSIX): every folder opened from ``/`` without following
    links, so a link the account planted never points the copy elsewhere; everything created is handed over."""

    def __init__(self, owner: int | None, group: int | None) -> None:
        self.owner, self.group = owner, group

    def open_dir(self, path: Path, *, create: bool = False) -> int:
        real = os.path.realpath(path) if not create else None
        parts = Path(real or os.path.abspath(path)).parts
        fd = os.open("/", os.O_RDONLY | _O_DIR)
        try:
            for depth, part in enumerate(parts[1:], 1):
                try:
                    child = os.open(part, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o700, dir_fd=fd)
                    child = os.open(part, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=fd)
                    self.give(child)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def give(self, fd: int) -> None:
        if self.owner is not None:
            try:
                os.fchown(fd, self.owner, self.group if self.group is not None else -1)
            except OSError:
                pass

    def copy_file(self, src_dir: int, name: str, dst_dir: int, target: str) -> None:
        src = os.open(name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=src_dir)
        try:
            info = os.fstat(src)
            if not stat_mod.S_ISREG(info.st_mode) or (self.owner is not None and info.st_uid != self.owner):
                raise PermissionError(f"不是这个账户自己的文件：{name}")
            temporary = f".{target}.anx-{os.getpid()}.tmp"
            dst = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600, dir_fd=dst_dir)
            try:
                self.give(dst)
                while True:
                    chunk = os.read(src, 1 << 20)
                    if not chunk:
                        break
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(dst, view):]
                os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
            finally:
                os.close(dst)
            os.replace(temporary, target, src_dir_fd=dst_dir, dst_dir_fd=dst_dir)
        finally:
            os.close(src)

    def copy_tree(self, src_dir: int, dst_dir: int, depth: int = 0) -> None:
        if depth > 8:
            return
        with os.scandir(src_dir) as entries:
            items = list(entries)
        for entry in items:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                try:
                    os.mkdir(entry.name, 0o700, dir_fd=dst_dir)
                except FileExistsError:
                    pass
                child_src = os.open(entry.name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=src_dir)
                try:
                    child_dst = os.open(entry.name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=dst_dir)
                    try:
                        self.give(child_dst)
                        self.copy_tree(child_src, child_dst, depth + 1)
                    finally:
                        os.close(child_dst)
                finally:
                    os.close(child_src)
            elif entry.is_file(follow_symlinks=False):
                try:
                    os.stat(entry.name, dir_fd=dst_dir, follow_symlinks=False)
                    continue  # already there (a second move into the same folder)
                except FileNotFoundError:
                    pass
                self.copy_file(src_dir, entry.name, dst_dir, entry.name)


def relocate_claude(home: Path, session: Mapping[str, Any], new_cwd: str, *,
                    env: Mapping[str, str] | None = None) -> Path | None:
    """Continue a Claude Code session in ``new_cwd`` (§19): copy its transcript ``<id>.jsonl`` and its ``<id>/``
    folder (sub-agents, tool results) into the project folder Claude Code uses for ``new_cwd``, so a plain
    ``--resume <id>`` there finds it and appends to the copy -- the original stays byte for byte as it was (a link
    would not: the CLI appends). Nothing is done when the copy already exists. Returns the transcript Claude will
    use, or None when the session has no transcript file. Raises OSError / PermissionError when it cannot copy."""
    source = session.get("file")
    session_id = str(session.get("id") or "")
    if not source or not session_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", session_id):
        return None
    source = Path(source)
    if source.suffix != ".jsonl":
        return None
    if not WINDOWS:
        # Claude Code (Node) names the project folder after process.cwd(), the physical path: a folder reached
        # through a link (macOS /tmp -> /private/tmp, a linked home or projects folder) must be resolved here too,
        # or the copy lands in a project folder ``--resume`` never reads. (On Windows Node keeps a junction's path.)
        new_cwd = os.path.realpath(new_cwd)
    target_dir = claude_project_dir(home, new_cwd, env)
    target = target_dir / f"{session_id}.jsonl"
    if os.path.lexists(target):
        return target
    if os.path.realpath(source.parent) == os.path.realpath(target_dir):
        return source
    owner = required_owner(home)
    if owner is None or WINDOWS or not hasattr(os, "fchown"):
        # this process is the account (or Windows): its own files, a plain copy
        target_dir.mkdir(parents=True, exist_ok=True)
        temporary = target_dir / f".{target.name}.anx-{os.getpid()}.tmp"
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
        extra = source.parent / session_id
        if extra.is_dir() and not extra.is_symlink():
            shutil.copytree(extra, target_dir / session_id, symlinks=True, dirs_exist_ok=True)
        return target
    # root serving the run-as account: only the account's own files, never through a link it planted
    try:
        group = os.stat(home).st_gid
    except OSError:
        group = None
    walk = _Walk(owner, group)
    config = claude_config_dir(home, env)
    config_fd = walk.open_dir(config)
    try:
        if os.fstat(config_fd).st_uid != owner:
            raise PermissionError(f"{config} 不属于执行账户")
        try:
            os.mkdir("projects", 0o700, dir_fd=config_fd)
            created = True
        except FileExistsError:
            created = False
        projects = os.open("projects", os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=config_fd)
    finally:
        os.close(config_fd)
    try:
        if created:
            walk.give(projects)
        try:
            os.mkdir(target_dir.name, 0o700, dir_fd=projects)
            fresh = True
        except FileExistsError:
            fresh = False
        dst = os.open(target_dir.name, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=projects)
    finally:
        os.close(projects)
    try:
        if fresh:
            walk.give(dst)
        src = walk.open_dir(source.parent)
        try:
            walk.copy_file(src, source.name, dst, target.name)
            try:
                extra = os.open(session_id, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=src)
            except OSError:
                extra = None
            if extra is not None:
                try:
                    try:
                        os.mkdir(session_id, 0o700, dir_fd=dst)
                    except FileExistsError:
                        pass
                    extra_dst = os.open(session_id, os.O_RDONLY | _O_DIR | _O_NOFOLLOW, dir_fd=dst)
                    try:
                        walk.give(extra_dst)
                        walk.copy_tree(extra, extra_dst)
                    finally:
                        os.close(extra_dst)
                finally:
                    os.close(extra)
        finally:
            os.close(src)
    finally:
        os.close(dst)
    clear_cache()
    return target


def same_dir(a: str | None, b: str | None) -> bool:
    """Two folder paths name the same folder (as the CLIs compare them: normalized, case-insensitive on Windows
    and macOS, links resolved when they exist)."""
    if not a or not b:
        return False

    def key(path: str) -> str:
        try:
            path = os.path.realpath(path) if os.path.exists(path) else os.path.abspath(path)
        except (OSError, ValueError):
            path = os.path.abspath(path)
        path = os.path.normpath(path)
        return path.casefold() if WINDOWS or sys.platform == "darwin" else path
    return key(a) == key(b)


# ============================================================================================ SessionMeta

_PROJECT_ID = re.compile(r"p_[0-9a-f]{12}")
_MEMBER_ID = re.compile(r"m_[0-9a-f]{12}")
#: the largest project snapshot a session's metadata keeps (JSON characters)
PROJECT_SNAPSHOT_MAX = 64 * 1024


def project_pointer(value: Any) -> dict | None:
    """A session's project pointer ``{id, member_id, name, member_name, rev}`` cleaned (None when it is not one):
    the ids in their formats, the names one line and bounded."""
    if not isinstance(value, dict):
        return None
    pid, mid = value.get("id"), value.get("member_id")
    if not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid) or not isinstance(mid, str) \
            or not _MEMBER_ID.fullmatch(mid):
        return None
    try:
        rev = max(0, int(value.get("rev") or 0))
    except (TypeError, ValueError):
        rev = 0
    return {"id": pid, "member_id": mid, "name": " ".join(str(value.get("name") or "").split())[:64],
            "member_name": " ".join(str(value.get("member_name") or "").split())[:32], "rev": rev}


class SessionMeta:
    """The console's own metadata per session in ``<root>/.anx/agents/sessions.json``:
    ``{"version": 1, "sessions": {"<kind>:<id>": {alias, pinned, archived, hidden, managed, rid, context, updated}}}``.
    ``context`` = ``{device, workdir, name?}``: the session's last console run worked on another device's folder
    through the gateway (§1 mode ``gateway``; ``name``: that device's display name); the chat restores it when the
    session is opened again. ``chat``: the key of the session's own folder (``~/.agent-nexus/chats/<key>``, §8);
    ``scratch_on``: the other devices that made a scratch folder for it (gateway mode), removed with the session.
    ``forked_from``: the session a console fork (分叉继续) came from, for CLIs whose files do not say; ``detached``:
    the owner moved the fork out from under that session in the list (移出到顶层), kept here so every device and
    viewer sees the same tree. ``project``: ``{id, member_id, name, member_name, rev}``, the project the session is a
    member of (docs/projects.md §4.2) -- only a pointer, it grants nothing; ``project_snapshot``: that project's last
    snapshot (never listed).
    Only keys that were set are stored; writes are atomic (temporary file + ``os.replace``)."""

    def __init__(self, root: Path, *, path: Path | None = None):
        self.path = Path(path) if path else Path(root) / ".anx" / "agents" / "sessions.json"
        self.lock = threading.RLock()
        self._data: dict[str, dict] | None = None
        self._stamp: tuple | None = None

    @staticmethod
    def key(kind: str, session_id: str) -> str:
        return f"{kind}:{session_id}"

    def _load(self) -> dict[str, dict]:
        try:
            stat = self.path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if self._data is not None and stamp == self._stamp:
            return self._data
        data: dict[str, dict] = {}
        if stamp is not None:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                sessions = raw.get("sessions") if isinstance(raw, dict) else None
                if isinstance(sessions, dict):
                    data = {str(k): dict(v) for k, v in sessions.items() if isinstance(v, dict)}
            except (OSError, ValueError):
                self._quarantine()
        self._data, self._stamp = data, stamp
        return data

    def _quarantine(self) -> None:
        """A damaged file is kept beside as ``sessions.json.bad`` and the store starts empty."""
        try:
            os.replace(self.path, self.path.with_name(self.path.name + ".bad"))
        except OSError:
            pass

    def _save(self, data: dict[str, dict]) -> None:
        if len(data) > META_MAX_ENTRIES:
            ordered = sorted(data.items(), key=lambda item: item[1].get("updated", 0), reverse=True)
            data = dict(ordered[:META_MAX_ENTRIES])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        body = json.dumps({"version": 1, "sessions": data}, ensure_ascii=False, indent=1, sort_keys=True)
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass
        self._data = data
        try:
            stat = self.path.stat()
            self._stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._stamp = None

    def all(self) -> dict[str, dict]:
        with self.lock:
            return {k: dict(v) for k, v in self._load().items()}

    def get(self, kind: str, session_id: str) -> dict:
        with self.lock:
            return dict(self._load().get(self.key(kind, session_id), {}))

    def set(self, kind: str, session_id: str, **patch: Any) -> dict:
        """Apply ``alias`` (text; empty clears it), ``pinned`` / ``archived`` / ``hidden`` / ``managed`` / ``detached``
        (bools; false clears; ``detached``: a fork moved to the top level), ``forked_from`` (the parent session's id;
        empty, None or the session's own id clears it), ``rid``, ``address``, ``first_prompt`` (kept once set),
        ``context`` (``{device, workdir}`` of a gateway run; None or an empty value clears it), ``handle``
        (``{handle, device, name?}``: a run's workspace handle and its device, the newest 8 kept). Unknown keys are ignored. Returns the stored entry. Raises ``ValueError`` for bad input."""
        if not isinstance(kind, str) or not kind or not isinstance(session_id, str) or not session_id:
            raise ValueError("缺少 kind 或 id")
        with self.lock:
            data = dict(self._load())
            key = self.key(kind, session_id)
            entry = dict(data.get(key, {}))
            for name, value in patch.items():
                if name == "alias":
                    if value is None:
                        entry.pop("alias", None)
                        continue
                    if not isinstance(value, str):
                        raise ValueError("名称必须是文字")
                    value = " ".join(value.split())
                    if len(value) > ALIAS_MAX:
                        raise ValueError(f"名称不能超过 {ALIAS_MAX} 个字")
                    if value:
                        entry["alias"] = value
                    else:
                        entry.pop("alias", None)
                elif name in ("pinned", "archived", "hidden", "managed", "detached"):
                    if value is None:
                        continue
                    if not isinstance(value, (bool, int)):
                        raise ValueError(f"{name} 必须是 true 或 false")
                    if name == "archived":
                        entry["archived"] = bool(value)  # an explicit false also un-archives what the CLI archived
                    elif value:
                        entry[name] = True
                    else:
                        entry.pop(name, None)
                elif name == "first_prompt" and isinstance(value, str):
                    # the first message typed in the console for a session it started: its title, since an ACP CLI
                    # (dsh) gets the system prompt in front of that message and titles the session from the mix
                    if value.strip() and "first_prompt" not in entry:
                        entry["first_prompt"] = " ".join(value.split())[:TITLE_MAX * 2]
                elif name == "author":
                    if "author" not in entry and isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
                        entry[name] = value
                elif name == "peer_model_binding":
                    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
                        entry[name] = value
                elif name == "peer_owner":
                    if isinstance(value, str) and re.fullmatch(r"peer\.[a-f0-9]{64}\.[a-f0-9]{64}", value):
                        entry[name] = value
                    else:
                        entry.pop(name, None)
                elif name == "context":
                    device = value.get("device") if isinstance(value, dict) else None
                    workdir = value.get("workdir") if isinstance(value, dict) else None
                    if isinstance(device, str) and device.strip() and isinstance(workdir, str) and workdir.strip():
                        entry["context"] = {"device": device.strip()[:200], "workdir": workdir.strip()[:1000]}
                        label = value.get("name")
                        if isinstance(label, str) and label.strip():
                            entry["context"]["name"] = label.strip()[:200]
                    else:
                        entry.pop("context", None)
                elif name == "chat" and (value is None or isinstance(value, str)):
                    # the session folder's key (tmpdirs.py): kept once set, so every run of the session shares it
                    if value and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value) and "chat" not in entry:
                        entry["chat"] = value
                elif name == "handle" and isinstance(value, dict):
                    # a run's gateway workspace handle -> its device ({handle, device, name}): file_change events
                    # name the handle (contract B), and a reopened history maps it back to the device (§4)
                    handle, device = value.get("handle"), value.get("device")
                    if isinstance(handle, str) and handle.strip() and isinstance(device, str) and device.strip():
                        known = [h for h in entry.get("handles") or []
                                 if isinstance(h, dict) and h.get("handle") != handle.strip()]
                        item = {"handle": handle.strip()[:200], "device": device.strip()[:200]}
                        if isinstance(value.get("name"), str) and value["name"].strip():
                            item["name"] = value["name"].strip()[:200]
                        entry["handles"] = (known + [item])[-8:]
                elif name == "project" and (value is None or isinstance(value, dict)):
                    # the project pointer (docs/projects.md §4.2): never a permission, only which project and member
                    pointer = project_pointer(value)
                    if pointer:
                        entry["project"] = pointer
                    else:
                        entry.pop("project", None)
                elif name == "project_snapshot" and (value is None or isinstance(value, dict)):
                    # the project's last snapshot, so a console or mail reopen renders the project's prompt; the
                    # hub cleans it before use. Bounded, and never listed (apply() leaves it out)
                    try:
                        text = json.dumps(value, ensure_ascii=False) if value else ""
                    except (TypeError, ValueError):
                        text = ""
                    if value and len(text) <= PROJECT_SNAPSHOT_MAX:
                        entry["project_snapshot"] = json.loads(text)
                    else:
                        entry.pop("project_snapshot", None)
                elif name == "scratch_on" and isinstance(value, str) and value.strip():
                    devices = [d for d in entry.get("scratch_on") or [] if isinstance(d, str) and d != value.strip()]
                    entry["scratch_on"] = (devices + [value.strip()[:200]])[-8:]
                elif name == "cwd" and (value is None or isinstance(value, str)):
                    # the folder a console run continued the session in (§19): listed until the CLI's own records say
                    if value:
                        entry["cwd"], entry["cwd_at"] = value[:2000], round(time.time(), 3)
                    else:
                        entry.pop("cwd", None)
                        entry.pop("cwd_at", None)
                elif name == "forked_from" and (value is None or isinstance(value, str)):
                    # the parent session of a fork made in the console (§3 nesting); never the session itself
                    if value and value != session_id:
                        entry["forked_from"] = value[:200]
                    else:
                        entry.pop("forked_from", None)
                elif name == "permission_remote" and (value is None or isinstance(value, bool)):
                    # the owner's permission choice was made from another device (reusing its full needs the
                    # device's gate then, docs/agent-chat.md §5)
                    if value:
                        entry[name] = True
                    else:
                        entry.pop(name, None)
                elif name in ("rid", "address", "model", "effort", "permission") and (value is None or isinstance(value, str)):
                    # rid: the console run using it; address: its mailbox address (§10), shown again on reopen;
                    # model / effort: the model and reasoning effort the console last asked for (§16.7);
                    # permission: the owner's own permission choice for the session, full trust included (§5): a
                    # reload, another window, a mail reopen (§10) and a resume go on with it
                    if value:
                        entry[name] = value[:200]
                    else:
                        entry.pop(name, None)
            fields = {k for k in entry if k != "updated"}
            if fields:
                entry["updated"] = round(time.time(), 3)
                data[key] = entry
            else:
                data.pop(key, None)
            self._save(data)
            return {k: v for k, v in entry.items()}

    def forget(self, kind: str, session_id: str) -> None:
        with self.lock:
            data = dict(self._load())
            if data.pop(self.key(kind, session_id), None) is not None:
                self._save(data)

    def apply(self, sessions: list[dict]) -> list[dict]:
        """Fill ``alias / pinned / archived / hidden / managed / detached / context`` of discovered sessions in place;
        ``forked_from`` only where the CLI's own files name no parent (theirs wins)."""
        entries = self.all()
        for session in sessions:
            entry = entries.get(self.key(session["kind"], session["id"]))
            if not entry:
                continue
            session["alias"] = entry.get("alias") or None
            session["pinned"] = bool(entry.get("pinned"))
            if "archived" in entry:
                session["archived"] = bool(entry["archived"])
            session["hidden"] = bool(entry.get("hidden"))
            session["managed"] = bool(entry.get("managed"))
            if entry.get("detached"):
                session["detached"] = True
            if entry.get("forked_from") and not session.get("forked_from") and entry["forked_from"] != session["id"]:
                session["forked_from"] = entry["forked_from"]
            if entry.get("first_prompt"):
                session["title"] = _title(entry["first_prompt"])
            if entry.get("address"):
                session["address"] = entry["address"]
            if isinstance(entry.get("context"), dict):
                session["context"] = {"mode": "gateway", **entry["context"]}
            pointer = project_pointer(entry.get("project"))
            if pointer:  # the session list's project tag (docs/projects.md §12.6)
                session["project"] = {key: pointer[key] for key in ("id", "name", "member_id", "member_name")}
            moved = entry.get("cwd")
            if isinstance(moved, str) and moved and moved != session.get("cwd") \
                    and float(entry.get("cwd_at") or 0) >= float(session.get("updated_at") or 0) - 1:
                session["cwds"] = list(dict.fromkeys([*(session.get("cwds") or []), session.get("cwd"), moved]))
                session["cwds"] = [c for c in session["cwds"] if c]
                session["cwd"] = moved
        return sessions


# ============================================================================================ handler helpers

def public(session: dict) -> dict:
    """A session as sent to the console (internal file lists left out)."""
    return {k: v for k, v in session.items() if k not in ("files", "own_files", "project_hash", "blank")}


def meta_op(defs: Any, home: Path, meta: SessionMeta, params: Mapping[str, Any], *,
            env: Mapping[str, str] | None = None,
            busy: Callable[[str, str], bool] | None = None) -> dict:
    """``agent_session_meta``: ``{kind, id, alias?, pinned?, archived?, hidden?, detached?, delete_file?}``. Never raises.

    ``delete_file: true`` deletes the session's files (the console asks for confirmation first) and forgets its
    metadata; ``busy(kind, id)`` -- e.g. a run is using the session -- refuses it."""
    try:
        kind, session_id = params.get("kind"), params.get("id")
        if not isinstance(kind, str) or not kind or not isinstance(session_id, str) or not session_id:
            return {"error": "缺少会话的 kind 或 id", "code": "bad_request"}
        if params.get("delete_file"):
            if busy and busy(kind, session_id):
                return {"error": "这个会话正在运行，先停止再删除", "code": "busy"}
            try:
                deleted = delete_files(defs, home, kind, session_id, env=env)
            except LookupError:
                return {"error": "找不到这个会话的文件，可能已经被删除", "code": "not_found"}
            except OSError as error:
                return {"error": f"删除会话文件失败：{error.strerror or error}", "code": "io_error"}
            if not deleted:
                return {"error": "没有可以删除的会话文件", "code": "not_found"}
            meta.forget(kind, session_id)
            return {"ok": True, "deleted": len(deleted)}
        patch = {k: params[k] for k in ("alias", "pinned", "archived", "hidden", "detached") if k in params}
        if not patch:
            return {"error": "没有要修改的内容", "code": "bad_request"}
        entry = meta.set(kind, session_id, **patch)
        return {"ok": True, "kind": kind, "id": session_id, "alias": entry.get("alias"),
                "pinned": bool(entry.get("pinned")), "archived": entry.get("archived"),
                "hidden": bool(entry.get("hidden")), "detached": bool(entry.get("detached"))}
    except ValueError as error:
        return {"error": str(error), "code": "bad_request"}
    except OSError as error:
        return {"error": f"保存会话设置失败：{error.strerror or error}", "code": "io_error"}
    except Exception as error:  # noqa: BLE001 - handlers never raise
        return {"error": f"处理会话设置失败：{error}", "code": "internal"}
