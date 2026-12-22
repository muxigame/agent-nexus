"""``ProjectService``: every project operation (docs/projects.md §3, §4.1, §6-§10).

One entry point, :meth:`ProjectService.call` (``op``, ``args``, ``via``), like ``InboxService.call``: the cloud
console (``projects_web.ProjectsWeb`` with ``call = gateway.projects.call``) and the local console (through
``hub_call project_local``) both reach the same table of operations. ``via`` says who is calling:

* ``"cloud"`` / ``"local"`` -- the owner (console); every ``OWNER_OPS`` operation;
* ``"m:<member id>"`` -- a project member's agent tool (``project_send`` / ``project_read`` /
  ``project_doc_write``), after the caller proved its identity with its workspace handle (§4.3); only
  ``MEMBER_OPS``.

Errors are :class:`ProjectError` (a ``RoutingError`` carrying a ``code``, an HTTP ``status`` and extra fields);
:meth:`ProjectError.payload` is the ``{"error", "code", ...}`` body.

Everything that talks to devices (join, open, leave, refresh, notices, leases) goes through the ``router``
(``projects/delivery.py``'s ``ProjectRouter``, §6.2). This module only decides: who a message is for, whether each
delivery is queued, held or skipped (pause, member state, hop, rate limits), what a document revision looks like
and whether a section edit merges. The rules' constants are below (§7.3: no settings page in v1).
"""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import re
import secrets
import sqlite3
import time
import unicodedata
from typing import Any, Protocol

from ..federation import RoutingError
from ..agents.api import config as api_config
from ..agents.registry import model_ok
from . import sanitize
from .store import (
    MAX_DIRS,
    MAX_DOCS,
    MAX_MEMBERS,
    MAX_PROJECT_BYTES,
    MAX_PROJECTS,
    MAX_TOTAL_BYTES,
    PENDING_STATES,
    ProjectStore,
    utf8_len,
)

log = logging.getLogger(__name__)

# -- §7.3 / §2.4 constants -------------------------------------------------------------------------------------------
HOP_LIMIT = 6
RECEIVE_LIMIT = (10, 600)          # agent messages a member receives per 10 minutes
SEND_LIMIT = (20, 600)             # messages a member sends per 10 minutes
ALL_LIMIT = (2, 600)               # an agent's @all per 10 minutes
STORM_LIMIT = (60, 3600)           # project turns opened by agent messages per hour, then auto-pause
DEVICE_TURNS = 3                   # project turns in progress per device
DOC_WRITE_LIMIT = (30, 600)        # document writes per member per 10 minutes
MAX_BODY_BYTES = 16 * 1024
MAX_DOC_BYTES = 2 * 1024 * 1024
MAX_ATTACHMENTS = 8
MAX_NAME = 64
MAX_DESCRIPTION = 2000
MAX_PROJECT_PROMPT = 8000
MAX_MEMBER_PROMPT = 4000
MAX_DIR_DESCRIPTION = 1000
MAX_DOC_TITLE = 120
MAX_NOTE = 200
MAX_PATH = 1024
DRAFT_TTL_S = 600
MAX_DRAFTS = 200
MAX_WAIT_S = 25
MESSAGES_PAGE = 200
MEMORY_REQUEST_RETRY_S = 24 * 3600

MEMBER_NAME = re.compile(r"[\w.-]{1,32}")
RESERVED_NAMES = frozenset(("all", "所有人", "owner", "主人"))
ALL_NAMES = ("all", "所有人")
OWNER_NAMES = ("owner", "主人")
SLUG = re.compile(r"[a-z0-9-]{1,48}")
KIND = re.compile(r"[a-z0-9][a-z0-9:_.-]{0,63}")
PRESET_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
STATES = ("active", "paused", "archived")
PERMISSIONS = ("ask", "edits")
DOC_OPS = ("replace", "replace_section", "append_section", "delete_section")
OWNER_VIAS = ("cloud", "local")
MEMORY_SLUG = "memory"
SECRETARY_NAME = "秘书"
DEFAULT_SETTINGS = {"full_access": True, "fallback_permission": "ask",
                    "memory": {"member_id": None, "every_messages": 80, "every_chars": 40000}}
MEMORY_TEMPLATE = ("# 项目记忆\n\n## 目标\n\n## 决定\n\n## 进行中\n\n## 约定\n\n## 待解决\n\n## 时间线摘要\n")
SECRETARY_PROMPT = (
    "你负责整理项目记忆（文档 memory）。收到整理请求时：用 project_read(what=\"messages\") 读请求里给出的那段消息，"
    "用 project_doc_write(doc=\"memory\", op=\"replace\") 更新记忆，带上读到的 base_rev 和请求里的 memory_upto。"
    "保留目标、决定（带日期）、进行中、约定和待解决的问题，删去已经完成的细节，全文控制在 12000 字以内。"
    "不要为整理结果在群聊里回复。")
MEMORY_KINDS = ("message", "reply")

OWNER_OPS = ("list", "create", "get", "update", "delete", "resume", "dir_add", "dir_update", "dir_remove",
             "member_add", "member_update", "member_remove", "messages", "send", "forward", "search", "docs",
             "doc_create", "doc_get", "doc_put", "doc_revs", "doc_revert", "doc_draft", "doc_view", "doc_delete",
             "memory_consolidate", "mentions")
MEMBER_OPS = ("member_send", "member_read", "member_doc_write")

#: Delivery reasons shown to people (the console has its own wording; these are for agents' tool results).
REASON_TEXT = {"self": "不发给自己", "hop_limit": "Agent 之间已连续转发 6 次", "rate_limit": "对方收到的消息过多（限流）",
               "left": "已移出项目", "missing": "会话已删除", "expired": "已过期", "backlog": "积压过多",
               "gone": "会话已不在项目里", "paused": "项目已暂停", "archived": "项目已归档"}


class ProjectError(RoutingError):
    """A refused project operation: ``code`` (stable, for pages and agents), an HTTP ``status`` and extra fields."""

    def __init__(self, code: str, message: str, status: int = 400, **extra: Any):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra

    def payload(self) -> dict:
        return {"error": self.message, "code": self.code, **self.extra}


def _not_found(what: str) -> ProjectError:
    return ProjectError("not_found", f"unknown {what}", 404)


class Router(Protocol):
    """What the service needs from ``ProjectRouter`` (S2, ``projects/delivery.py``). Every device call returns a dict;
    ``{"code": "device_offline"}`` means the device is not connected (the service then records a
    ``project_device_todo`` row itself and the router replays it when the device comes back)."""

    async def join(self, member: dict, snapshot: dict) -> dict: ...          # peer.call agent_project_join
    async def open(self, member: dict, snapshot: dict, params: dict) -> dict: ...  # agent_run_open + project
    async def leave(self, member: dict) -> dict: ...                         # agent_project_leave
    async def refresh(self, project_id: str) -> None: ...                    # notice refresh to every member
    def wake(self, member_ids: list[str]) -> None: ...                      # deliveries were queued for them
    def online(self, device_id: str) -> bool: ...


class NullRouter:
    """No devices reachable: joins and leaves are recorded as to-dos, nothing is delivered (tests, early start)."""

    async def join(self, member: dict, snapshot: dict) -> dict:
        return {"code": "device_offline"}

    async def open(self, member: dict, snapshot: dict, params: dict) -> dict:
        return {"code": "device_offline"}

    async def leave(self, member: dict) -> dict:
        return {"code": "device_offline"}

    async def refresh(self, project_id: str) -> None:
        return None

    def wake(self, member_ids: list[str]) -> None:
        return None

    def online(self, device_id: str) -> bool:
        return False


# -- @ mentions (§7.1; the same rules as parseMentions in static/ui/project-model.js) -----------------------------
_FENCED = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_INLINE = re.compile(r"`[^`\n]*`")


def _ascii_word(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")


def parse_mentions(text: str, names: list[str]) -> dict:
    """``{"names": [...], "all": bool, "owner": bool}`` for the @ mentions in ``text``.

    The character before ``@`` must not be a letter or digit (``a@b.c`` is no mention); after it the longest known
    name matches, case-insensitively, without needing a space after it (``@后端把…``) -- except that a name ending
    in an ASCII letter or digit must not run on into another one (``@allen`` is not ``@all``). Code (fenced and
    inline) is ignored. Names come back in their own spelling, first mention first, once each."""
    if not isinstance(text, str):
        return {"names": [], "all": False, "owner": False}
    text = _INLINE.sub(lambda m: " " * len(m.group(0)), _FENCED.sub(lambda m: " " * len(m.group(0)), text))
    candidates = sorted({*names, *ALL_NAMES, *OWNER_NAMES}, key=len, reverse=True)
    found: list[str] = []
    everyone = owner = False
    index = text.find("@")
    while index >= 0:
        if index == 0 or not text[index - 1].isalnum():
            rest = text[index + 1:]
            lowered = rest.lower()
            for candidate in candidates:
                if not candidate or not lowered.startswith(candidate.lower()):
                    continue
                after = rest[len(candidate):len(candidate) + 1]
                if _ascii_word(candidate[-1]) and after and _ascii_word(after):
                    continue
                if candidate in ALL_NAMES:
                    everyone = True
                elif candidate in OWNER_NAMES:
                    owner = True
                elif candidate not in found:
                    found.append(candidate)
                break
        index = text.find("@", index + 1)
    return {"names": found, "all": everyone, "owner": owner}


# -- small helpers -----------------------------------------------------------------------------------------------------
def _text(args: dict, key: str, limit: int, *, required: bool = False, label: str | None = None,
          strip: bool = True) -> str | None:
    value = args.get(key)
    if value is None or (value == "" and not required):
        if required:
            raise ProjectError("bad_request", f"{label or key} is required")
        return None
    if not isinstance(value, str):
        raise ProjectError("bad_request", f"{label or key} must be a string")
    if strip:
        value = value.strip()
    if required and not value:
        raise ProjectError("bad_request", f"{label or key} is required")
    if len(value) > limit:
        raise ProjectError("too_long", f"{label or key} must be at most {limit} characters")
    return value


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return default


def _norm_path(path: str) -> tuple[str, bool]:
    """``(normalized, case_insensitive)``: forward slashes, no trailing slash; Windows paths compare caselessly."""
    windows = bool(re.match(r"^[A-Za-z]:[\\/]", path)) or path.startswith("\\\\")
    path = path.replace("\\", "/")
    while len(path) > 1 and path.endswith("/") and not re.fullmatch(r"[A-Za-z]:/", path):
        path = path[:-1]
    return (path.lower() if windows else path), windows


def path_under(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or inside it (no ``..`` segments anywhere)."""
    if not path or not root:
        return False
    if any(part == ".." for part in re.split(r"[\\/]", path)):
        return False
    path, _ = _norm_path(path)
    root, _ = _norm_path(root)
    if path == root:
        return True
    return path.startswith(root if root.endswith("/") else root + "/")


def _clock_text(at: float, now: float) -> str:
    stamp = time.strftime("%H:%M", time.localtime(at))
    age = now - at
    if age >= 3600:
        hours = int(age // 3600)
        stamp += f"（{hours // 24} 天前）" if hours >= 48 else f"（{hours} 小时前）"
    return stamp


class ProjectService:
    def __init__(self, store: Any, mailbox: Any = None, router: Router | None = None, *, prompt_book=None):
        """``store``: the gateway's :class:`~agent_nexus.store.GatewayStore` (or a ready :class:`ProjectStore`)."""
        self.db = store if isinstance(store, ProjectStore) else ProjectStore(store)
        self.store = self.db.store
        self.mailbox = mailbox
        self.router: Router = router or NullRouter()
        self.prompt_book = prompt_book
        self._drafts: dict[str, dict] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._ticks: dict[str, int] = {}

    @property
    def clock(self):
        return self.db.clock

    # -- the dispatch table ----------------------------------------------------------------------------------------
    async def call(self, op: Any, args: Any, *, via: str = "cloud") -> dict:
        args = args if isinstance(args, dict) else {}
        if isinstance(via, str) and via.startswith("m:"):
            if op not in MEMBER_OPS:
                raise ProjectError("forbidden", f"members cannot call {op!r}", 403)
            member = self.db.member(via[2:])
            if member is None or member["state"] != "active":
                raise ProjectError("not_member", "这个会话不在任何项目里", 403)
            return await getattr(self, "_op_" + op)(member, args)
        if op not in OWNER_OPS:
            raise ProjectError("bad_request", f"unsupported projects op {op!r}")
        if via not in OWNER_VIAS:
            raise ProjectError("forbidden", "only the owner's consoles may call this", 403)
        result = getattr(self, "_op_" + op)(args)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    # -- change notification (the timeline's long poll) --------------------------------------------------------------
    def changed(self, project_id: str) -> None:
        """Something in the project changed (a message, a delivery, a member): wake long polls. ``ProjectRouter``
        calls this too when deliveries move."""
        self._ticks[project_id] = self._ticks.get(project_id, 0) + 1
        event = self._events.pop(project_id, None)
        if event is not None:
            event.set()

    async def _wait_change(self, project_id: str, timeout: float) -> None:
        event = self._events.get(project_id)
        if event is None:
            event = self._events[project_id] = asyncio.Event()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(event.wait(), timeout)

    # -- lookups -------------------------------------------------------------------------------------------------------
    def _project(self, args: dict, *, writable: bool = False) -> dict:
        project = self.db.project(args.get("project_id"))
        if project is None:
            raise _not_found("project")
        if writable and project["state"] == "archived":
            raise ProjectError("archived", "项目已归档：先恢复它才能修改", 409)
        return project

    def _member_of(self, project: dict, member_id: Any, *, states=("active", "missing")) -> dict:
        member = self.db.member(member_id)
        if member is None or member["project_id"] != project["id"] or (states and member["state"] not in states):
            raise _not_found("member")
        return member

    def device_name(self, device_id: str) -> str:
        device = self.store.device(device_id) if hasattr(self.store, "device") else None
        if device:
            return device.get("alias") or device.get("hostname") or device_id
        return device_id

    def _online(self, device_id: str) -> bool:
        try:
            return bool(self.router.online(device_id))
        except Exception:
            device = self.store.device(device_id) if hasattr(self.store, "device") else None
            return bool(device and device.get("online"))

    def _names(self, project_id: str) -> dict[str, str]:
        return {member["id"]: member["name"] for member in self.db.members(project_id, states=None)}

    @staticmethod
    def _settings(project: dict) -> dict:
        settings = {**DEFAULT_SETTINGS, **(project.get("settings") or {})}
        settings["memory"] = {**DEFAULT_SETTINGS["memory"], **(settings.get("memory") or {})}
        return settings

    def snapshot(self, project_id: str, member_id: str) -> dict:
        """The project as a member's device sees it (§4.2): pointers and text for the prompt, never a permission
        by itself (``full`` is only an input to the device's own §8.1 calculation)."""
        project = self.db.project(project_id)
        member = self.db.member(member_id)
        if project is None or member is None:
            raise _not_found("member")
        settings = self._settings(project)
        others = [{"name": item["name"], "kind": item["kind"], "device": self.device_name(item["device_id"])}
                  for item in self.db.members(project_id, states=("active",)) if item["id"] != member_id]
        runtime = self._runtime_view(member)
        return {**({"runtime": runtime} if runtime else {}), "id": project["id"], "name": project["name"], "rev": project["rev"], "prompt": project["prompt"],
                "member_id": member["id"], "member_name": member["name"], "member_prompt": member["prompt"],
                "full": bool(settings["full_access"]), "fallback": settings["fallback_permission"],
                "dirs": [{"device": self.device_name(item["device_id"]), "device_id": item["device_id"],
                          "path": item["path"], "description": sanitize.one_line(item["description"], 300)}
                         for item in self.db.dirs(project_id)],
                "members": others}

    @staticmethod
    def _runtime_view(member: dict) -> dict:
        config = member.get("context") or {}
        return {key: config[key] for key in ("model", "preset") if isinstance(config.get(key), str)}

    def _runtime_fields(self, args: dict, kind: str) -> dict:
        values = {}
        if "model" in args:
            model = args.get("model")
            if not isinstance(model, str) or (model and (api_config.is_api_kind(kind) or not model_ok(model))):
                raise ProjectError("bad_model", "请选择实际运行 CLI 支持的模型；API 模型由其提供条目决定")
            if not api_config.is_api_kind(kind):
                values["model"] = model
        if "preset" in args:
            preset = args.get("preset")
            if not isinstance(preset, str) or not PRESET_ID.fullmatch(preset):
                raise ProjectError("bad_preset", "提示词预设 ID 不合法")
            if self.prompt_book is not None:
                from ..agents.prompt_library import LibraryError
                try:
                    book = self.prompt_book.read(initialize=True)
                except LibraryError as exc:
                    raise ProjectError(exc.code, str(exc), 409) from None
                if not any(row["id"] == preset for row in book["presets"]):
                    raise ProjectError("prompt_preset_missing", "网关的提示词库中没有这一预设", 409)
            values["preset"] = preset
        return values

    # -- views -----------------------------------------------------------------------------------------------------------
    def _member_view(self, member: dict) -> dict:
        status: dict[str, Any] = {"turn": bool(member["turn_lease"]), "queued": self.db.pending_count(member["id"])}
        extra = getattr(self.router, "member_status", None)
        if callable(extra):
            with contextlib.suppress(Exception):
                status.update(extra(member) or {})
        return {"id": member["id"], "name": member["name"], "prompt": member["prompt"],
                "device_id": member["device_id"], "device": self.device_name(member["device_id"]),
                "kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                "workdir": member["workdir"], "dir_id": member["dir_id"], "access": member["access"],
                **self._runtime_view(member),
                "access_reason": member["access_reason"], "state": member["state"],
                "online": self._online(member["device_id"]), "status": status, "added_at": member["added_at"]}

    def _dir_view(self, item: dict) -> dict:
        return {"id": item["id"], "device_id": item["device_id"], "device": self.device_name(item["device_id"]),
                "path": item["path"], "description": item["description"], "added_at": item["added_at"]}

    @staticmethod
    def _doc_view(doc: dict) -> dict:
        return {"id": doc["id"], "slug": doc["slug"], "title": doc["title"], "format": doc["format"],
                "rev": doc["rev"], "size": doc["size"], "updated_by": doc["updated_by"],
                "updated_at": doc["updated_at"], "created_at": doc["created_at"]}

    def _project_summary(self, project: dict) -> dict:
        unread, mentions, _latest = self.db.unread(project["id"], project.get("owner_seen"))
        settings = self._settings(project)
        return {"id": project["id"], "name": project["name"], "description": project["description"],
                "state": project["state"], "paused_reason": project["paused_reason"],
                "members": len(self.db.members(project["id"], states=("active",))), "unread": unread,
                "mentions": mentions, "full_access": bool(settings["full_access"]),
                "updated_at": project["updated_at"], "created_at": project["created_at"]}

    def _memory_view(self, project: dict) -> dict:
        settings = self._settings(project)
        doc = self.db.doc(project["id"], MEMORY_SLUG)
        secretary = self.db.member(settings["memory"]["member_id"]) if settings["memory"]["member_id"] else None
        upto = doc["memory_upto"] if doc else None
        count, chars = self.db.messages_since(project["id"], upto, MEMORY_KINDS)
        due = count >= settings["memory"]["every_messages"] or chars >= settings["memory"]["every_chars"]
        request = self._open_memory_request(project["id"])
        return {"doc": MEMORY_SLUG, "rev": doc["rev"] if doc else 0, "size": doc["size"] if doc else 0,
                "upto": upto, "since": {"messages": count, "chars": chars}, "due": due,
                "secretary": None if secretary is None or secretary["state"] != "active"
                else {"id": secretary["id"], "name": secretary["name"]},
                "request": None if request is None else {"message_id": request["id"], "at": request["created_at"],
                                                          "upto": request["meta"].get("upto")},
                "long": due and (secretary is None or secretary["state"] != "active")}

    def _detail(self, project: dict) -> dict:
        project = self.db.project(project["id"]) or project
        settings = self._settings(project)
        return {**self._project_summary(project), "prompt": project["prompt"], "settings": settings,
                "rev": project["rev"], "bytes": project["bytes"], "persistent": self.db.persistent,
                "held": self.db.count_deliveries(project["id"], "held"),
                "dirs": [self._dir_view(item) for item in self.db.dirs(project["id"])],
                "members": [self._member_view(member) for member in self.db.members(project["id"])],
                "docs": [self._doc_view(doc) for doc in self.db.docs(project["id"])],
                "memory": self._memory_view(project)}

    # -- projects ----------------------------------------------------------------------------------------------------
    def _op_list(self, args: dict) -> dict:
        items = [self._project_summary(project) for project in self.db.projects()]
        return {"projects": items, "persistent": self.db.persistent,
                "storage": {"bytes": self.db.total_bytes(), "limit": MAX_TOTAL_BYTES}}

    def _validate_settings(self, project_id: str | None, raw: Any, base: dict | None = None) -> dict:
        settings = {**DEFAULT_SETTINGS, **(base or {})}
        settings["memory"] = {**DEFAULT_SETTINGS["memory"], **((base or {}).get("memory") or {})}
        if raw is None:
            return settings
        if not isinstance(raw, dict):
            raise ProjectError("bad_request", "settings must be an object")
        if "full_access" in raw:
            if not isinstance(raw["full_access"], bool):
                raise ProjectError("bad_request", "settings.full_access must be true or false")
            settings["full_access"] = raw["full_access"]
        if "fallback_permission" in raw:
            if raw["fallback_permission"] not in PERMISSIONS:
                raise ProjectError("bad_request", "settings.fallback_permission must be ask or edits")
            settings["fallback_permission"] = raw["fallback_permission"]
        memory = raw.get("memory")
        if memory is not None:
            if not isinstance(memory, dict):
                raise ProjectError("bad_request", "settings.memory must be an object")
            if "member_id" in memory:
                member_id = memory["member_id"]
                if member_id is not None:
                    member = self.db.member(member_id)
                    if project_id is None or member is None or member["project_id"] != project_id \
                            or member["state"] != "active":
                        raise ProjectError("bad_request", "settings.memory.member_id must be an active member")
                settings["memory"]["member_id"] = member_id
            if "every_messages" in memory:
                settings["memory"]["every_messages"] = _int(memory["every_messages"], 80, 10, 10_000)
            if "every_chars" in memory:
                settings["memory"]["every_chars"] = _int(memory["every_chars"], 40_000, 2_000, 1_000_000)
        return settings

    def _check_project_name(self, name: str, project_id: str | None = None) -> str:
        name = sanitize.one_line(name, 0)
        if not name:
            raise ProjectError("bad_request", "name is required")
        if len(name) > MAX_NAME:
            raise ProjectError("too_long", f"name must be at most {MAX_NAME} characters")
        other = self.db.project_by_name(name)
        if other is not None and other["id"] != project_id:
            raise ProjectError("name_taken", f"已经有名为「{other['name']}」的项目", 409)
        return name

    async def _op_create(self, args: dict) -> dict:
        if self.db.project_count() >= MAX_PROJECTS:
            raise ProjectError("too_many_projects", f"最多 {MAX_PROJECTS} 个项目", 409)
        name = self._check_project_name(_text(args, "name", MAX_NAME * 4, required=True) or "")
        description = _text(args, "description", MAX_DESCRIPTION, strip=False) or ""
        prompt = _text(args, "prompt", MAX_PROJECT_PROMPT, strip=False) or ""
        raw = args.get("settings")
        if isinstance(raw, dict) and isinstance(raw.get("memory"), dict):
            # the secretary is chosen with ``secretary`` (a new member); no member exists yet to point at
            raw = {**raw, "memory": {key: value for key, value in raw["memory"].items() if key != "member_id"}}
        settings = self._validate_settings(None, raw)
        secretary = args.get("secretary")
        if secretary is not None and (not isinstance(secretary, dict) or not isinstance(secretary.get("device_id"), str)
                                      or not isinstance(secretary.get("kind"), str)):
            raise ProjectError("bad_request", "secretary must be {device_id, kind}")
        project = self.db.insert_project(name=name, description=description.strip(), prompt=prompt.strip(),
                                         settings=settings)
        self.db.write_doc(project["id"], doc=None, slug=MEMORY_SLUG, title="项目记忆", fmt="md",
                          content=MEMORY_TEMPLATE, author="owner", note="模板", doc_id=f"{project['id']}:memory")
        result = self._detail(project)
        if secretary is not None:
            try:
                added = await self._op_member_add({**{key: secretary[key] for key in secretary
                                                     if key in ("device_id", "kind", "workdir", "context", "dir_id",
                                                                "model", "preset")},
                                                  "project_id": project["id"], "name": SECRETARY_NAME,
                                                  "prompt": SECRETARY_PROMPT}, secretary=True)
                result = {**self._detail(project), "secretary": added["member"]}
            except ProjectError as exc:
                result = {**self._detail(project), "secretary": {"error": exc.message, "code": exc.code}}
        return result

    def _op_get(self, args: dict) -> dict:
        return self._detail(self._project(args))

    async def _op_update(self, args: dict) -> dict:
        project = self._project(args)
        fields: dict[str, Any] = {}
        structural = False
        if "state" in args and args["state"] != project["state"]:
            state = args["state"]
            if state not in STATES:
                raise ProjectError("bad_request", f"state must be one of {', '.join(STATES)}")
            if state == "active":
                return await self._op_resume({"project_id": project["id"],
                                              "deliver_held": args.get("deliver_held") is True})
            if state == "paused":
                self.pause(project["id"], "owner")
            else:
                fields.update(state="archived", paused_reason=None)
                self.db.move_deliveries(project_id=project["id"], states=("queued", "held", "notified"),
                                        to_state="skipped", reason="archived")
            project = self.db.project(project["id"])
        if project["state"] == "archived" and any(key in args for key in ("name", "description", "prompt", "settings")):
            raise ProjectError("archived", "项目已归档：先恢复它才能修改", 409)
        if "name" in args:
            name = self._check_project_name(_text(args, "name", MAX_NAME * 4, required=True) or "", project["id"])
            if name != project["name"]:
                fields["name"], structural = name, True
        if "description" in args:
            description = (_text(args, "description", MAX_DESCRIPTION, strip=False) or "").strip()
            if description != project["description"]:
                fields["description"], structural = description, True
        if "prompt" in args:
            prompt = (_text(args, "prompt", MAX_PROJECT_PROMPT, strip=False) or "").strip()
            if prompt != project["prompt"]:
                fields["prompt"], structural = prompt, True
        if "settings" in args:
            settings = self._validate_settings(project["id"], args["settings"], self._settings(project))
            if settings != self._settings(project):
                fields["settings"], structural = settings, True
        if fields:
            self.db.update_project(project["id"], **fields)
        if structural:
            await self._structure_changed(project["id"])
        self.changed(project["id"])
        return self._detail(project)

    async def _structure_changed(self, project_id: str) -> None:
        """``rev+1`` and a refresh notice to every member's device (§5.4)."""
        self.db.bump_rev(project_id)
        try:
            await self.router.refresh(project_id)
        except Exception:   # a refresh is best effort: project_take carries snapshot_rev and catches up
            log.exception("projects: refresh of %s failed", project_id)

    def pause(self, project_id: str, reason: str = "owner") -> None:
        """Pause: messages are still recorded, new deliveries are ``held`` (§7.3). ``reason``: owner | storm."""
        project = self.db.project(project_id)
        if project is None or project["state"] != "active":
            return
        self.db.update_project(project_id, state="paused", paused_reason=reason)
        # notified but not taken yet are held too: the router tells nobody while the project is paused, so they
        # would otherwise wait as 已通知 and go out on resume even after 「恢复，不送达」 (a device that takes its
        # copy meanwhile gets ``paused``, or nothing once they were skipped)
        self.db.move_deliveries(project_id=project_id, states=("queued", "notified"), to_state="held", reason=None)
        if reason == "storm":
            self.post_system(project_id, "项目已自动暂停：Agent 之间消息过多。恢复后才会继续送达。",
                             meta={"event": "paused", "reason": "storm"})
        self.changed(project_id)

    async def _op_resume(self, args: dict) -> dict:
        project = self._project(args)
        deliver = args.get("deliver_held") is True
        if project["state"] == "active":
            return self._detail(project)
        self.db.update_project(project["id"], state="active", paused_reason=None)
        if deliver:
            moved = self.db.move_deliveries(project_id=project["id"], states=("held",), to_state="queued", reason=None)
            if moved:
                self._wake_pending(project["id"])
        else:
            self.db.move_deliveries(project_id=project["id"], states=("held",), to_state="skipped", reason="paused")
        self.changed(project["id"])
        return self._detail(project)

    def _wake_pending(self, project_id: str) -> None:
        members = [member["id"] for member in self.db.members(project_id, states=("active",))
                   if self.db.pending_count(member["id"])]
        if members:
            with contextlib.suppress(Exception):
                self.router.wake(members)

    async def _op_delete(self, args: dict) -> dict:
        project = self._project(args)
        if args.get("confirm") not in (True, project["name"], project["id"]):
            raise ProjectError("confirm_required", "删除项目需要确认（confirm）", 400)
        for member in self.db.members(project["id"]):
            await self._leave(member)
        self.db.delete_project(project["id"])
        self._events.pop(project["id"], None)
        self._ticks.pop(project["id"], None)
        self._drafts = {key: value for key, value in self._drafts.items() if value["project_id"] != project["id"]}
        return {"deleted": project["id"]}

    async def _leave(self, member: dict) -> None:
        """Tell the member's device it left (or remember to, §5.5); the member row is not touched here."""
        if not member["session_id"] and not member["rid"]:
            return
        args = {"kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                "project_id": member["project_id"], "member_id": member["id"]}
        try:
            result = await self.router.leave(member)
        except Exception as exc:
            log.warning("projects: leave of %s failed: %s", member["id"], exc)
            result = {"code": "device_offline"}
        if isinstance(result, dict) and result.get("code") == "device_offline":
            self.db.add_todo(member["device_id"], "leave", args)

    # -- directories -------------------------------------------------------------------------------------------------
    def _check_device(self, device_id: Any) -> str:
        if not isinstance(device_id, str) or not device_id:
            raise ProjectError("bad_request", "device_id is required")
        if device_id.startswith("peer."):
            raise ProjectError("unsupported_network", "独立网络尚无项目调度；请选择该网关已登记的设备", 409)
        if hasattr(self.store, "device") and self.store.device(device_id) is None:
            raise ProjectError("unknown_device", f"unknown device {device_id!r}", 404)
        return device_id

    @staticmethod
    def _check_path(path: Any) -> str:
        if not isinstance(path, str) or not path.strip():
            raise ProjectError("bad_request", "path is required")
        path = path.strip()
        if len(path) > MAX_PATH or any(ord(ch) < 32 for ch in path):
            raise ProjectError("bad_request", "path is too long or has control characters")
        if not (path.startswith(("/", "~", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", path)):
            raise ProjectError("bad_request", "path must be absolute")
        return path

    async def _op_dir_add(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        if len(self.db.dirs(project["id"])) >= MAX_DIRS:
            raise ProjectError("too_many_dirs", f"每个项目最多 {MAX_DIRS} 个目录", 409)
        device_id = self._check_device(args.get("device_id"))
        path = self._check_path(args.get("path"))
        description = (_text(args, "description", MAX_DIR_DESCRIPTION, strip=False) or "").strip()
        try:
            item = self.db.insert_dir(project["id"], device_id, path, description)
        except sqlite3.IntegrityError:
            raise ProjectError("dir_exists", "这个目录已经在项目里", 409) from None
        await self._structure_changed(project["id"])
        self.changed(project["id"])
        return {"dir": self._dir_view(item)}

    async def _op_dir_update(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        item = self.db.dir(project["id"], args.get("dir_id"))
        if item is None:
            raise _not_found("directory")
        fields: dict[str, Any] = {}
        if "path" in args:
            fields["path"] = self._check_path(args.get("path"))
        if "description" in args:
            fields["description"] = (_text(args, "description", MAX_DIR_DESCRIPTION, strip=False) or "").strip()
        if "position" in args:
            fields["position"] = _int(args.get("position"), item["position"], 0, 10_000)
        fields = {key: value for key, value in fields.items() if item.get(key) != value}
        if fields:
            try:
                item = self.db.update_dir(project["id"], item["id"], **fields)
            except sqlite3.IntegrityError:
                raise ProjectError("dir_exists", "这个目录已经在项目里", 409) from None
            await self._structure_changed(project["id"])
            self.changed(project["id"])
        return {"dir": self._dir_view(item)}

    async def _op_dir_remove(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        if not self.db.delete_dir(project["id"], args.get("dir_id")):
            raise _not_found("directory")
        await self._structure_changed(project["id"])
        self.changed(project["id"])
        return {"deleted": args.get("dir_id")}

    # -- members -------------------------------------------------------------------------------------------------------
    def _check_member_name(self, project_id: str, name: Any, member_id: str | None = None) -> str:
        if not isinstance(name, str):
            raise ProjectError("bad_request", "name is required")
        name = name.strip().lstrip("@")
        if not MEMBER_NAME.fullmatch(name):
            raise ProjectError("bad_name", "成员名称只能包含文字、数字、点、下划线和连字符，最多 32 个字符")
        if name.lower() in RESERVED_NAMES:
            raise ProjectError("bad_name", f"「{name}」是保留的名称")
        for other in self.db.members(project_id):
            if other["id"] != member_id and other["name"].lower() == name.lower():
                raise ProjectError("name_taken", f"项目里已经有成员叫「{other['name']}」", 409)
        return name

    def _in_project_error(self, device_id: str, kind: str, session_id: str) -> ProjectError | None:
        other = self.db.member_by_session(device_id, kind, session_id)
        if other is None:
            return None
        project = self.db.project(other["project_id"])
        name = project["name"] if project else other["project_id"]
        return ProjectError("in_other_project", f"这个会话已经在项目「{name}」里", 409,
                            project={"id": other["project_id"], "name": name})

    async def _op_member_add(self, args: dict, *, secretary: bool = False) -> dict:
        project = self._project(args, writable=True)
        if len(self.db.members(project["id"], states=("active", "missing"))) >= MAX_MEMBERS:
            raise ProjectError("too_many_members", f"每个项目最多 {MAX_MEMBERS} 个成员", 409)
        device_id = self._check_device(args.get("device_id"))
        kind = args.get("kind")
        if not isinstance(kind, str) or (api_config.parse_kind(kind) is None and
                                         (api_config.is_api_kind(kind) or not KIND.fullmatch(kind))):
            raise ProjectError("bad_request", "kind is required (claude, codex, dsh, gemini, api:<provider> …)")
        name = self._check_member_name(project["id"], args.get("name"))
        prompt = (_text(args, "prompt", MAX_MEMBER_PROMPT, strip=False) or "").strip()
        session_id = _text(args, "session_id", 256)
        dir_item = None
        if args.get("dir_id"):
            dir_item = self.db.dir(project["id"], args["dir_id"])
            if dir_item is None:
                raise _not_found("directory")
        workdir = _text(args, "workdir", MAX_PATH)
        context = args.get("context") if isinstance(args.get("context"), dict) else None
        if context is not None:
            placed = self._check_device(context.get("device_id") or context.get("device"))
            path = self._check_path(context.get("path") or context.get("workdir"))
            context = {"device_id": placed, "path": path}
        if workdir is not None:
            workdir = self._check_path(workdir)
        if session_id is None and workdir is None and context is None:
            if dir_item is not None and dir_item["device_id"] == device_id:
                workdir = dir_item["path"]
            elif dir_item is not None:
                # the gateway mode of agent-chat.md §1: the run works in a directory on another device
                context = {"device_id": dir_item["device_id"], "path": dir_item["path"]}
            else:
                own = [item for item in self.db.dirs(project["id"]) if item["device_id"] == device_id]
                workdir = own[0]["path"] if own else None
        runtime = self._runtime_fields(args, kind)
        if session_id is not None:
            refused = self._in_project_error(device_id, kind, session_id)
            if refused is not None:
                raise refused
        try:
            member = self.db.insert_member(project["id"], name=name, prompt=prompt, device_id=device_id, kind=kind,
                                           session_id=session_id, workdir=workdir,
                                           context={**({"context": context} if context else {}), **runtime} or None,
                                           dir_id=dir_item["id"] if dir_item else None)
        except sqlite3.IntegrityError:
            raise self._in_project_error(device_id, kind, session_id or "") or ProjectError(
                "in_other_project", "这个会话已经在别的项目里", 409) from None
        if secretary:
            settings = self._settings(project)
            settings["memory"]["member_id"] = member["id"]
            self.db.update_project(project["id"], settings=settings)
        member = await self._connect_member(member)
        self.changed(project["id"])
        return {"member": self._member_view(member)}

    async def _connect_member(self, member: dict, *, fresh: bool = True) -> dict:
        """Have the gateway itself call the member's device (§5.1 join / §5.2 open), write the answer back, and
        refresh the other members. A refusal that means the member cannot exist removes a ``fresh`` row again
        (a retried member keeps its row, marked ``pending`` with the reason)."""
        snapshot = self.snapshot(member["project_id"], member["id"])
        joining = bool(member["session_id"])
        try:
            if joining:
                result = await self.router.join(member, snapshot)
            else:
                stored = member.get("context") or {}
                params = {"kind": member["kind"], "workdir": member["workdir"], "context": stored.get("context"),
                          **self._runtime_view(member), "name": member["name"]}
                result = await self.router.open(member, snapshot, params)
        except Exception as exc:
            log.warning("projects: connecting member %s failed: %s", member["id"], exc)
            result = {"code": "device_error", "error": str(exc)[:200]}
        result = result if isinstance(result, dict) else {}
        code = result.get("code")
        if code in ("in_other_project", "agents_remote_off", "no_session") or (joining and code == "gone"):
            if fresh:
                self.db.delete_member_row(member["id"])
                self._forget_secretary(member)
            else:
                self.db.update_member(member["id"], access="pending", access_reason=code)
            messages = {"in_other_project": "这个会话已经在别的项目里",
                        "agents_remote_off": "这台设备关闭了远程使用 Agent（agents.remote），不能当项目成员",
                        "no_session": "设备上没有这个会话", "gone": "设备上没有这个会话"}
            extra = {key: result[key] for key in ("project",) if key in result}
            raise ProjectError(code, result.get("error") or messages[code], 409 if code != "no_session" else 404,
                               **extra)
        if code == "device_offline":
            self.db.add_todo(member["device_id"], "join" if joining else "open",
                             {"project_id": member["project_id"], "member_id": member["id"]})
            member = self.db.update_member(member["id"], access="pending", access_reason="device_offline")
        elif code:
            member = self.db.update_member(member["id"], access="pending", access_reason=code)
        else:
            fields: dict[str, Any] = {}
            if result.get("access") in ("full", "ask", "edits", "pending", "refused"):
                fields["access"] = result["access"]
            fields["access_reason"] = result.get("reason") if isinstance(result.get("reason"), str) else None
            for key in ("session_id", "rid", "handle"):
                if isinstance(result.get(key), str) and result[key]:
                    fields[key] = result[key]
            try:
                member = self.db.update_member(member["id"], **fields)
            except sqlite3.IntegrityError:
                if fresh:
                    self.db.delete_member_row(member["id"])
                raise ProjectError("in_other_project", "这个会话已经在别的项目里", 409) from None
            if joining:
                self.post_system(member["project_id"], f"@{member['name']} 已加入",
                                 meta={"event": "joined", "member_id": member["id"]})
        await self._structure_changed(member["project_id"])
        return self.db.member(member["id"]) or member

    def _forget_secretary(self, member: dict) -> None:
        project = self.db.project(member["project_id"])
        if project is None:
            return
        settings = self._settings(project)
        if settings["memory"]["member_id"] == member["id"]:
            settings["memory"]["member_id"] = None
            self.db.update_project(project["id"], settings=settings)

    async def _op_member_update(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        member = self._member_of(project, args.get("member_id"))
        fields: dict[str, Any] = {}
        if "name" in args:
            name = self._check_member_name(project["id"], args.get("name"), member["id"])
            if name != member["name"]:
                fields["name"] = name
        if "prompt" in args:
            prompt = (_text(args, "prompt", MAX_MEMBER_PROMPT, strip=False) or "").strip()
            if prompt != member["prompt"]:
                fields["prompt"] = prompt
        if any(key in args and args[key] != member.get(key) for key in ("device_id", "kind", "workdir", "dir_id")):
            raise ProjectError("member_binding_locked", "现有成员不能迁移设备、CLI 或目录。要更换，请明确新建成员会话。", 409)
        runtime = self._runtime_fields(args, member["kind"])
        stored = member.get("context") or {}
        if any(stored.get(key) != value for key, value in runtime.items()):
            fields["context"] = {**stored, **runtime}
        if fields:
            old_name = member["name"]
            member = self.db.update_member(member["id"], **fields)
            if "name" in fields:
                self.post_system(project["id"], f"@{old_name} 改名为 @{member['name']}",
                                 meta={"event": "renamed", "member_id": member["id"]})
            await self._structure_changed(project["id"])
        if args.get("retry") is True:
            if member["state"] == "missing":
                # 重新创建: a new session with the member's original settings (§5.5)
                member = self.db.update_member(member["id"], state="active", session_id=None, rid=None, handle=None,
                                               access="pending", access_reason=None, turn_lease=None, turn_hop=None)
            member = await self._connect_member(member, fresh=False)
        self.changed(project["id"])
        return {"member": self._member_view(member)}

    async def _op_member_remove(self, args: dict) -> dict:
        project = self._project(args)
        member = self._member_of(project, args.get("member_id"))
        await self._leave(member)
        self.db.update_member(member["id"], state="left", handle=None, turn_lease=None, turn_hop=None)
        self.db.move_deliveries(member_id=member["id"], states=PENDING_STATES, to_state="skipped", reason="left")
        self._forget_secretary(member)
        self.post_system(project["id"], f"@{member['name']} 已移出项目", meta={"event": "left", "member_id": member["id"]})
        await self._structure_changed(project["id"])
        self.changed(project["id"])
        return {"removed": member["id"]}

    def bind(self, device_id: str, args: dict) -> dict:
        """``hub_call project_bind`` (§4.2, §5.2, §5.5) from the member's device: a project session was opened or
        reopened (``live``), forked to a new session id (``forked``) or deleted (``gone``)."""
        member = self.db.member(args.get("member_id"))
        if member is None or member["project_id"] != args.get("project_id") or member["state"] == "left":
            return {"error": "这个会话已不在项目里", "code": "gone"}
        if member["device_id"] != device_id:
            return {"error": "只有成员的运行设备能报告它的会话", "code": "forbidden"}
        state = args.get("state")
        if state == "gone":
            self.db.update_member(member["id"], state="missing", handle=None, turn_lease=None, turn_hop=None)
            self.db.move_deliveries(member_id=member["id"], states=PENDING_STATES, to_state="skipped", reason="missing")
            self.post_system(member["project_id"], f"@{member['name']} 的会话已删除",
                             meta={"event": "missing", "member_id": member["id"]})
            self.changed(member["project_id"])
            return {"ok": True}
        if state not in ("live", "forked"):
            return {"error": "state must be live, forked or gone", "code": "bad_request"}
        fields: dict[str, Any] = {"state": "active"}
        for key in ("session_id", "rid", "handle"):
            if isinstance(args.get(key), str) and args[key]:
                fields[key] = args[key]
        first = not member["session_id"] and fields.get("session_id")
        if member["access_reason"] in ("device_offline", "too_many_runs"):
            fields["access_reason"] = None
        try:
            self.db.update_member(member["id"], **fields)
        except sqlite3.IntegrityError:
            return {"error": "这个会话已经是另一个成员", "code": "in_other_project"}
        if first:
            self.post_system(member["project_id"], f"@{member['name']} 已加入",
                             meta={"event": "joined", "member_id": member["id"]})
        self.changed(member["project_id"])
        return {"ok": True}

    # -- messages -------------------------------------------------------------------------------------------------
    def post_system(self, project_id: str, body: str, *, kind: str = "system", sender: str = "system",
                    meta: dict | None = None, to: list[str] | None = None) -> dict:
        """A timeline entry that is delivered to nobody (system / doc_change)."""
        message = self.db.insert_message(project_id, sender=sender, to=to or [], body=body, kind=kind, meta=meta)
        self.changed(project_id)
        return message

    @staticmethod
    def effective_hop(message: dict, member_id: str | None = None) -> int:
        """A message's hop for a delivery: 0 once the owner forwarded it to that member (「仍然送达」, §7.2)."""
        forwarded = (message.get("meta") or {}).get("forwarded") or {}
        if member_id is not None and member_id in forwarded:
            return 0
        return int(message.get("hop") or 0)

    def verdict(self, project: dict, member: dict, message: dict, *, at_take: bool = False,
                now: float | None = None) -> tuple[str, str | None]:
        """``(state, reason)`` for one delivery of ``message`` to ``member`` right now (§6.2, §7.2, §7.3):
        ``queued``, ``held`` (paused) or ``skipped`` with a reason. ``ProjectRouter`` calls this again at
        ``project_take`` (``at_take=True``: the receive limit was decided when the message was written; the
        per-device concurrency is the router's own check)."""
        now = self.clock() if now is None else now
        if member["state"] == "left":
            return "skipped", "left"
        if member["state"] == "missing":
            return "skipped", "missing"
        if project["state"] == "archived":
            return "skipped", "archived"
        if project["state"] == "paused":
            return "held", None
        sender = message.get("sender") or ""
        if sender.startswith("m:") and message.get("kind", "message") == "message":
            if self.effective_hop(message, member["id"]) > HOP_LIMIT:
                return "skipped", "hop_limit"
            if not at_take and self.db.received_since(member["id"], now - RECEIVE_LIMIT[1]) >= RECEIVE_LIMIT[0]:
                return "skipped", "rate_limit"
        return "queued", None

    def _recipients(self, project: dict, to: list[str], sender: str) -> tuple[list[dict], list[str]]:
        """(members to deliver to, the stored ``to`` list) for ``to`` entries ``m:<id>`` / ``all`` / ``owner``."""
        members = {member["id"]: member for member in self.db.members(project["id"], states=None)}
        targets: dict[str, dict] = {}
        stored: list[str] = []
        for entry in to:
            if entry == "all":
                stored.append("all")
                for member in members.values():
                    if member["state"] == "active" and "m:" + member["id"] != sender:
                        targets.setdefault(member["id"], member)
            elif entry == "owner":
                stored.append("owner")
            elif isinstance(entry, str) and entry.startswith("m:") and entry[2:] in members:
                stored.append(entry)
                targets.setdefault(entry[2:], members[entry[2:]])
            else:
                raise ProjectError("unknown_member", f"unknown recipient {entry!r}", 400)
        return list(targets.values()), list(dict.fromkeys(stored))

    def _check_storage(self, project: dict, extra: int) -> None:
        if self.db.total_bytes() + extra > MAX_TOTAL_BYTES or project["bytes"] + extra > MAX_PROJECT_BYTES:
            raise ProjectError("storage_full", "项目存储已满：请清理文档历史或删除不用的项目", 507)

    def _check_body(self, body: Any) -> str:
        if not isinstance(body, str) or not body.strip():
            raise ProjectError("bad_request", "body is required")
        if utf8_len(body) > MAX_BODY_BYTES:
            raise ProjectError("body_too_large", "消息正文最多 16 KiB（中文约 5000 字）", 413)
        return body

    def _attachments(self, project: dict, raw: Any, member: dict | None) -> list[dict]:
        if raw in (None, []):
            return []
        if not isinstance(raw, list) or len(raw) > MAX_ATTACHMENTS:
            raise ProjectError("bad_request", f"attachments must be a list of at most {MAX_ATTACHMENTS}")
        dirs = self.db.dirs(project["id"])
        out = []
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("device_id"), str) \
                    or not isinstance(item.get("path"), str) or not item["path"].strip():
                raise ProjectError("bad_request", "every attachment needs device_id and path")
            device_id, path = item["device_id"], item["path"].strip()
            if len(path) > MAX_PATH or len(device_id) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
                # a line break would forge a header in project_read's framed messages (§6.3)
                raise ProjectError("bad_request", f"附件路径最多 {MAX_PATH} 个字符，不能含换行或控制字符")
            roots = [entry["path"] for entry in dirs if entry["device_id"] == device_id]
            if member is not None and member["device_id"] == device_id and member.get("workdir"):
                roots.append(member["workdir"])
            if not any(path_under(path, root) for root in roots):
                raise ProjectError("attachment_outside_project",
                                   f"附件只能是项目目录或你自己工作目录下的文件：{path}", 403)
            name = item.get("name") if isinstance(item.get("name"), str) and item["name"] else \
                re.split(r"[\\/]", path.rstrip("/\\"))[-1]
            entry = {"type": "file", "device_id": device_id, "path": path, "name": sanitize.one_line(name, 200)}
            if isinstance(item.get("size"), int) and item["size"] >= 0:
                entry["size"] = item["size"]
            if isinstance(item.get("mime"), str) and len(item["mime"]) <= 100:
                entry["mime"] = item["mime"]
            out.append(entry)
        return out

    def write_message(self, project: dict, *, sender: str, to: list[str], body: str, kind: str = "message",
                      reply_to: str | None = None, hop: int = 0, meta: dict | None = None) -> tuple[dict, list]:
        """Store a message and its deliveries (each judged by :meth:`verdict`), wake the router for the queued ones.
        Returns ``(message, [(member, state, reason)])``."""
        targets, stored = self._recipients(project, to, sender)
        self._check_storage(project, utf8_len(body))
        probe = {"sender": sender, "kind": kind, "hop": hop, "meta": meta or {}}
        decided: list[tuple[dict, str, str | None]] = []
        for member in targets:
            if "m:" + member["id"] == sender:
                decided.append((member, "skipped", "self"))
                continue
            state, reason = self.verdict(project, member, probe)
            decided.append((member, state, reason))
        message = self.db.insert_message(project["id"], sender=sender, to=stored, body=body, kind=kind,
                                         reply_to=reply_to, hop=hop, meta=meta,
                                         deliveries=[(member["id"], state, reason) for member, state, reason in decided])
        queued = []
        for member, state, reason in decided:
            if reason == "rate_limit":
                self.db.update_member(member["id"], skipped_since=member["skipped_since"] + 1)
            if state in ("queued", "held"):
                self.db.trim_backlog(member["id"])
            if state == "queued":
                queued.append(member["id"])
        if queued:
            try:
                self.router.wake(queued)
            except Exception:
                log.exception("projects: waking the router failed")
        self.changed(project["id"])
        return message, decided

    def _check_reply_to(self, project: dict, reply_to: Any) -> str | None:
        if reply_to in (None, ""):
            return None
        message = self.db.message(reply_to)
        if message is None or message["project_id"] != project["id"]:
            raise _not_found("message (reply_to)")
        return reply_to

    def _op_send(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        body = self._check_body(args.get("body"))
        members = self.db.members(project["id"], states=("active",))
        if args.get("parse") is True:
            parsed = parse_mentions(body, [member["name"] for member in members])
            by_name = {member["name"]: member for member in members}
            to = ["m:" + by_name[name]["id"] for name in parsed["names"]] + (["all"] if parsed["all"] else [])
        else:
            to = args.get("to") if args.get("to") is not None else []
            if not isinstance(to, list) or not all(isinstance(item, str) for item in to) or len(to) > MAX_MEMBERS + 2:
                raise ProjectError("bad_request", "to must be a list of \"m:<member id>\" or \"all\"")
            to = [item for item in to if item != "owner"]
        meta: dict[str, Any] = {}
        attachments = self._attachments(project, args.get("attachments"), None)
        if attachments:
            meta["attachments"] = attachments
        message, _ = self.write_message(project, sender="owner", to=to, body=body,
                                        reply_to=self._check_reply_to(project, args.get("reply_to")), hop=0, meta=meta)
        self._mark_seen(project, message["id"])
        return {"message": self._message_views(project["id"], [message])[0]}

    def _op_forward(self, args: dict) -> dict:
        """「仍然送达」: the undelivered deliveries of a message go out as if the owner sent them (hop 0, §7.2)."""
        project = self._project(args, writable=True)
        message = self.db.message(args.get("message_id"))
        if message is None or message["project_id"] != project["id"]:
            raise _not_found("message")
        rows = self.db.deliveries([message["id"]])[message["id"]]
        meta = dict(message["meta"])
        forwarded = dict(meta.get("forwarded") or {})
        woken = []
        for row in rows:
            undelivered = row["state"] == "held" or (row["state"] == "skipped" and row["reason"] not in ("self", "left",
                                                                                                         "missing"))
            if not undelivered:
                continue
            member = self.db.member(row["member_id"])
            if member is None or member["state"] != "active":
                continue
            state = "held" if project["state"] == "paused" else "queued"
            self.db.set_delivery(message["id"], member["id"], state=state, reason=None, attempts=0, job_id=None,
                                 lease_id=None, lease_until=None, notified_at=None)
            forwarded[member["id"]] = self.clock()
            if state == "queued":
                woken.append(member["id"])
        if not forwarded and not woken:
            raise ProjectError("nothing_to_forward", "这条消息没有未送达的成员", 409)
        meta["forwarded"] = forwarded
        self.db.update_message_meta(message["id"], meta)
        if woken:
            with contextlib.suppress(Exception):
                self.router.wake(woken)
        self.changed(project["id"])
        return {"message": self._message_views(project["id"], [self.db.message(message["id"])])[0]}

    def _receipt(self, rows: list[dict], names: dict[str, str]) -> tuple[dict, list[dict]]:
        counts = {"taken": 0, "queued": 0, "held": 0, "skipped": 0, "total": len(rows)}
        detail = []
        for row in rows:
            bucket = "queued" if row["state"] in ("queued", "notified", "leased") else row["state"]
            counts[bucket] = counts.get(bucket, 0) + 1
            detail.append({"member_id": row["member_id"], "name": names.get(row["member_id"], "?"),
                           "state": row["state"], "reason": row["reason"]})
        return counts, detail

    def _party(self, ref: str, names: dict[str, str]) -> dict:
        if ref == "owner":
            return {"type": "owner"}
        if ref == "system":
            return {"type": "system"}
        if ref == "all":
            return {"type": "all"}
        if ref.startswith("m:"):
            return {"type": "member", "id": ref[2:], "name": names.get(ref[2:], "?")}
        return {"type": "unknown"}

    def _message_views(self, project_id: str, messages: list[dict]) -> list[dict]:
        names = self._names(project_id)
        deliveries = self.db.deliveries([message["id"] for message in messages])
        out = []
        for message in messages:
            counts, detail = self._receipt(deliveries.get(message["id"], []), names)
            meta = message["meta"]
            view = {"id": message["id"], "kind": message["kind"], "sender": self._party(message["sender"], names),
                    "to": [self._party(ref, names) for ref in message["to"]], "body": message["body"],
                    "reply_to": message["reply_to"], "hop": message["hop"], "created_at": message["created_at"],
                    "attachments": meta.get("attachments") or [], "deliveries": counts, "recipients": detail,
                    "hop_stopped": any(row["reason"] == "hop_limit" for row in detail),
                    "forwardable": any(row["state"] == "held" or (row["state"] == "skipped" and row["reason"] not in
                                                                  ("self", "left", "missing")) for row in detail)}
            for key in ("event", "doc", "rev", "sections", "diff", "upto", "forwarded"):
                if key in meta:
                    view[key] = meta[key]
            out.append(view)
        return out

    def _mark_seen(self, project: dict, message_id: str | None) -> None:
        if message_id and (project.get("owner_seen") or "") < message_id:
            self.db.update_project(project["id"], owner_seen=message_id, updated_at=project["updated_at"])

    async def _op_messages(self, args: dict) -> dict:
        project = self._project(args)
        limit = _int(args.get("limit"), 50, 1, MESSAGES_PAGE)
        before = args.get("before") if isinstance(args.get("before"), str) and args.get("before") else None
        after = args.get("after") if isinstance(args.get("after"), str) and args.get("after") else None
        wait = _int(args.get("wait"), 0, 0, MAX_WAIT_S) if after else 0
        tick = self._ticks.get(project["id"], 0)
        deadline = time.monotonic() + wait
        while True:
            messages = self.db.messages(project["id"], before=before, after=after, limit=limit + 1)
            if messages or wait <= 0:
                break
            if str(args.get("tick", "")) not in ("", str(tick)):
                break   # something changed (a receipt) since the page's last answer
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await self._wait_change(project["id"], remaining)
            new_tick = self._ticks.get(project["id"], 0)
            if new_tick == tick:
                continue
            tick = new_tick
            messages = self.db.messages(project["id"], after=after, limit=limit + 1)
            break
        has_more = len(messages) > limit
        messages = messages[:limit] if after else messages[-limit:]
        result: dict[str, Any] = {"messages": self._message_views(project["id"], messages), "has_more": has_more,
                                  "tick": self._ticks.get(project["id"], 0)}
        if after:
            recent = self.db.messages(project["id"], limit=50)
            receipts = self._message_views(project["id"], recent)
            result["receipts"] = {view["id"]: {"deliveries": view["deliveries"], "recipients": view["recipients"],
                                               "forwardable": view["forwardable"]} for view in receipts}
        if before is None and args.get("mark_read", True) not in (False, "0", "false"):
            self._mark_seen(project, self.db.newest_message_id(project["id"]))
        project = self.db.project(project["id"])
        result["owner_seen"] = project.get("owner_seen")
        result["state"] = project["state"]
        return result

    def _op_mentions(self, args: dict) -> dict:
        total = 0
        latest = None
        for project in self.db.projects():
            if project["state"] == "archived":
                continue
            _unread, mentions, newest = self.db.unread(project["id"], project.get("owner_seen"))
            total += mentions
            if newest is not None and (latest is None or newest["id"] > latest[1]["id"]):
                latest = (project, newest)
        result: dict[str, Any] = {"unread_mentions": total}
        if latest is not None:
            project, message = latest
            names = self._names(project["id"])
            result["latest"] = {"project_id": project["id"], "project": project["name"], "message_id": message["id"],
                                "from": names.get(message["sender"][2:], "?"),
                                "preview": sanitize.one_line(message["body"], 120), "at": message["created_at"]}
        return result

    def _op_search(self, args: dict) -> dict:
        project = self._project(args)
        query = _text(args, "q", 200) or _text(args, "query", 200) or ""
        return self.db.search(project["id"], query, _int(args.get("limit"), 20, 1, 50))

    # -- storm, memory requests, retention (called by the router / the retention loop) ---------------------------
    def storm_check(self, project_id: str) -> bool:
        """Pause the project when agent messages opened 60 turns within the hour (§7.3); True when it did."""
        project = self.db.project(project_id)
        if project is None or project["state"] != "active":
            return False
        if self.db.agent_turns_since(project_id, self.clock() - STORM_LIMIT[1]) >= STORM_LIMIT[0]:
            self.pause(project_id, "storm")
            return True
        return False

    def _open_memory_request(self, project_id: str) -> dict | None:
        for message in reversed(self.db.messages(project_id, kinds=("memory_request",), limit=5)):
            if message["meta"].get("state") == "open":
                return message
        return None

    def request_memory(self, project_id: str, *, force: bool = False) -> dict | None:
        """Send the secretary a ``memory_request`` (§9.2): at most one open request at a time (another after 24 h,
        or at once with ``force``). None when there is nothing to consolidate or no secretary."""
        project = self.db.project(project_id)
        if project is None or project["state"] == "archived":
            return None
        settings = self._settings(project)
        secretary = self.db.member(settings["memory"]["member_id"]) if settings["memory"]["member_id"] else None
        if secretary is None or secretary["state"] != "active":
            return None
        open_request = self._open_memory_request(project_id)
        if open_request is not None:
            if not force and self.clock() - open_request["created_at"] < MEMORY_REQUEST_RETRY_S:
                return open_request
            meta = dict(open_request["meta"], state="superseded")
            self.db.update_message_meta(open_request["id"], meta)
        doc = self.db.doc(project_id, MEMORY_SLUG)
        upto = doc["memory_upto"] if doc else None
        pending = self.db.messages(project_id, after=upto or "0", limit=1, kinds=MEMORY_KINDS)
        newest = self.db.messages(project_id, limit=1, kinds=MEMORY_KINDS)
        if not pending or not newest:
            return None
        first, last = pending[0]["id"], newest[-1]["id"]
        body = (f"请整理项目记忆：读取 #{first} 到 #{last} 之间的消息（project_read(what=\"messages\", "
                f"before=\"{last}\" 往前翻），更新 memory（project_doc_write(doc=\"memory\", op=\"replace\", "
                f"base_rev={doc['rev'] if doc else 1}, memory_upto=\"{last}\")），控制在 12000 字以内，保留决定和约定，"
                f"删去已完成的细节。")
        message, _ = self.write_message(project, sender="system", to=["m:" + secretary["id"]], body=body,
                                        kind="memory_request", hop=0,
                                        meta={"state": "open", "from": first, "upto": last})
        return message

    def maybe_request_memory(self, project_id: str) -> dict | None:
        """A ``memory_request`` when the messages since ``memory_upto`` passed the thresholds (§9.2)."""
        project = self.db.project(project_id)
        if project is None:
            return None
        if self._memory_view(project)["due"]:
            return self.request_memory(project_id)
        return None

    def _op_memory_consolidate(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        settings = self._settings(project)
        secretary = self.db.member(settings["memory"]["member_id"]) if settings["memory"]["member_id"] else None
        if secretary is None or secretary["state"] != "active":
            raise ProjectError("no_secretary", "还没有负责整理项目记忆的成员：在设置里选一个", 409)
        message = self.request_memory(project["id"], force=True)
        if message is None:
            raise ProjectError("nothing_to_consolidate", "上次整理之后还没有新消息", 409)
        return {"message_id": message["id"], "memory": self._memory_view(self.db.project(project["id"]))}

    def retention(self) -> dict:
        """The gateway's retention loop (§2.4): expire undelivered deliveries after 24 h, forget finished ones after
        30 days, trim messages over the count and byte limits (with a system message when the trim took messages
        the project memory had not covered yet)."""
        now = self.clock()
        expired = self.db.expire_deliveries(now)
        dropped = self.db.drop_old_deliveries(now)
        trimmed = 0
        for project in self.db.projects():
            doc = self.db.doc(project["id"], MEMORY_SLUG)
            deleted, uncovered = self.db.trim_messages(project["id"], memory_upto=doc["memory_upto"] if doc else None)
            if deleted:
                trimmed += deleted
                text = f"已清理 {deleted} 条较早的消息"
                if uncovered:
                    text += f"，其中 {uncovered} 条还没整理进项目记忆"
                self.post_system(project["id"], text, meta={"event": "trimmed", "deleted": deleted,
                                                            "uncovered": uncovered})
        projects = {self.db.message(message_id)["project_id"] for message_id, _ in expired
                    if self.db.message(message_id)}
        for project_id in projects:
            self.changed(project_id)
        return {"expired": len(expired), "dropped": dropped, "trimmed": trimmed}

    # -- documents ---------------------------------------------------------------------------------------------------
    def _doc(self, project: dict, slug: Any) -> dict:
        doc = self.db.doc(project["id"], slug)
        if doc is None:
            raise _not_found("document")
        return doc

    def _op_docs(self, args: dict) -> dict:
        project = self._project(args)
        return {"docs": [self._doc_view(doc) for doc in self.db.docs(project["id"])]}

    def _op_doc_get(self, args: dict) -> dict:
        project = self._project(args)
        doc = self._doc(project, args.get("doc"))
        rev = args.get("rev")
        row = self.db.doc_rev(doc["id"], None if rev in (None, "") else _int(rev, doc["rev"], 1, 1 << 30))
        if row is None:
            raise ProjectError("not_found", "这个版本已被清理", 404)
        return {"doc": self._doc_view(doc), "rev": row["rev"], "content": row["content"], "sections": row["sections"],
                "author": row["author"], "note": row["note"], "created_at": row["created_at"]}

    def _op_doc_revs(self, args: dict) -> dict:
        project = self._project(args)
        doc = self._doc(project, args.get("doc"))
        return {"doc": self._doc_view(doc), "revs": self.db.doc_revs(doc["id"])}

    def _new_slug(self, project_id: str, title: str) -> str:
        base = sanitize.ascii_slug(title, 40) or "doc"
        candidate, number = base, 2
        while candidate == MEMORY_SLUG or self.db.doc(project_id, candidate) is not None:
            candidate, number = f"{base}-{number}", number + 1
        return candidate

    def _op_doc_create(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        title = sanitize.one_line(_text(args, "title", MAX_DOC_TITLE * 4, required=True) or "", MAX_DOC_TITLE)
        fmt = args.get("format") or "html"
        if fmt not in ("html", "md"):
            raise ProjectError("bad_request", "format must be html or md")
        slug = args.get("slug")
        if slug in (None, ""):
            slug = self._new_slug(project["id"], title)
        elif not isinstance(slug, str) or not SLUG.fullmatch(slug) or slug == MEMORY_SLUG:
            raise ProjectError("bad_slug", "slug 只能是 1–48 个小写字母、数字和连字符（memory 是保留的）")
        elif self.db.doc(project["id"], slug) is not None:
            raise ProjectError("doc_exists", f"已经有文档 {slug}", 409)
        content = args.get("content") if isinstance(args.get("content"), str) else ""
        return self.write_doc(project, slug=slug, op="replace", content=content, base_rev=None, author="owner",
                              title=title, fmt=fmt, note=_text(args, "note", MAX_NOTE))

    def _op_doc_put(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        doc = self._doc(project, args.get("doc"))
        title = None
        if args.get("title"):
            title = sanitize.one_line(_text(args, "title", MAX_DOC_TITLE * 4) or "", MAX_DOC_TITLE) or None
        return self.write_doc(project, slug=doc["slug"], op=args.get("op") or "replace", content=args.get("content"),
                              base_rev=args.get("base_rev"), section=args.get("section"), author="owner",
                              title=title, note=_text(args, "note", MAX_NOTE))

    def _op_doc_revert(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        doc = self._doc(project, args.get("doc"))
        rev = _int(args.get("rev"), 0, 0, 1 << 30)
        row = self.db.doc_rev(doc["id"], rev)
        if row is None:
            raise ProjectError("not_found", "这个版本已被清理", 404)
        return self.write_doc(project, slug=doc["slug"], op="replace", content=row["content"], base_rev=doc["rev"],
                              author="owner", note=f"回滚到第 {rev} 版", revert=True)

    def _op_doc_delete(self, args: dict) -> dict:
        project = self._project(args, writable=True)
        doc = self._doc(project, args.get("doc"))
        if doc["slug"] == MEMORY_SLUG:
            raise ProjectError("forbidden", "项目记忆不能删除", 403)
        self.db.delete_doc(project["id"], doc["id"])
        self.post_system(project["id"], f"删除了文档「{doc['title']}」", kind="doc_change", sender="owner",
                         meta={"event": "doc_deleted", "doc": doc["slug"]})
        self.db.bump_rev(project["id"])
        return {"deleted": doc["slug"]}

    def _prune_drafts(self) -> None:
        now = time.monotonic()
        self._drafts = {key: value for key, value in self._drafts.items() if value["expires"] > now}
        while len(self._drafts) >= MAX_DRAFTS:
            self._drafts.pop(next(iter(self._drafts)))

    def _op_doc_draft(self, args: dict) -> dict:
        """A preview of unsaved content: sanitized and kept in memory for 10 minutes (``/view?draft=``)."""
        project = self._project(args)
        content = args.get("content")
        if not isinstance(content, str):
            raise ProjectError("bad_request", "content is required")
        if utf8_len(content) > MAX_DOC_BYTES:
            raise ProjectError("doc_too_large", "文档最多 2 MiB（含内嵌图片）", 413)
        doc = self.db.doc(project["id"], args.get("doc"))
        fmt = doc["format"] if doc else (args.get("format") if args.get("format") in ("html", "md") else "html")
        warnings: list[str] = []
        if fmt == "html":
            content, warnings = sanitize.sanitize_html(content)
        self._prune_drafts()
        draft_id = "dr_" + secrets.token_hex(10)
        self._drafts[draft_id] = {"project_id": project["id"], "doc": doc["slug"] if doc else args.get("doc"),
                                  "content": content, "format": fmt, "title": doc["title"] if doc else "预览",
                                  "expires": time.monotonic() + DRAFT_TTL_S}
        return {"draft_id": draft_id, "warnings": warnings, "expires_in": DRAFT_TTL_S}

    def _op_doc_view(self, args: dict) -> dict:
        """``{html, title}``: the complete sandboxed page (the HTTP layer adds the security headers, §10.3)."""
        project = self._project(args)
        theme = args.get("theme") if args.get("theme") in ("light", "dark") else "light"
        draft_id = args.get("draft")
        if draft_id:
            self._prune_drafts()
            draft = self._drafts.get(draft_id) if isinstance(draft_id, str) else None
            if draft is None or draft["project_id"] != project["id"]:
                raise ProjectError("not_found", "草稿已过期", 404)
            return {"html": sanitize.wrap_document(draft["content"], title=draft["title"], theme=theme,
                                                   fmt=draft["format"]), "title": draft["title"]}
        doc = self._doc(project, args.get("doc"))
        rev = args.get("rev")
        row = self.db.doc_rev(doc["id"], None if rev in (None, "") else _int(rev, doc["rev"], 1, 1 << 30))
        if row is None:
            raise ProjectError("not_found", "这个版本已被清理", 404)
        content = row["content"]
        if doc["format"] == "html":
            content, _ = sanitize.sanitize_html(content)   # stored content is sanitized; once more costs little
        return {"html": sanitize.wrap_document(content, title=doc["title"], theme=theme, fmt=doc["format"]),
                "title": doc["title"]}

    def write_doc(self, project: dict, *, slug: str, op: str, content: Any, base_rev: Any, author: str,
                  section: Any = None, title: str | None = None, fmt: str | None = None, note: str | None = None,
                  memory_upto: Any = None, revert: bool = False) -> dict:
        """One document write (§10.2) by the owner or a member: creates the document when it does not exist (only
        with ``op=replace``), otherwise needs ``base_rev``; a stale ``base_rev`` merges a section edit whose
        section did not change since, and is a ``conflict`` otherwise. Returns ``{doc, rev, sections, warnings}``."""
        if op not in DOC_OPS:
            raise ProjectError("bad_request", f"op must be one of {', '.join(DOC_OPS)}")
        if not isinstance(content, str):
            if op == "delete_section" and content is None:
                content = ""
            else:
                raise ProjectError("bad_request", "content must be a string")
        if utf8_len(content) > MAX_DOC_BYTES:
            raise ProjectError("doc_too_large", "文档最多 2 MiB（含内嵌图片）", 413)
        if section is not None and (not isinstance(section, str) or len(section) > 64):
            raise ProjectError("bad_request", "section must be a section id")
        if op in ("replace_section", "delete_section") and not section:
            raise ProjectError("bad_request", f"{op} needs section")
        doc = self.db.doc(project["id"], slug)
        warnings: list[str] = []
        if doc is None:
            if op != "replace":
                raise ProjectError("not_found", f"没有文档 {slug}；新建用 op=replace 并给出 title", 404)
            if self.db.doc_count(project["id"]) >= MAX_DOCS:
                raise ProjectError("too_many_docs", f"每个项目最多 {MAX_DOCS} 份文档", 409)
            if not title:
                raise ProjectError("bad_request", "新建文档需要 title")
            fmt = fmt or "html"
            current, rev_now = "", 0
        else:
            fmt = doc["format"]
            if base_rev is None or isinstance(base_rev, bool) or not isinstance(base_rev, int):
                raise ProjectError("bad_request", "base_rev is required (the rev you read)")
            latest = self.db.doc_rev(doc["id"])
            current, rev_now = latest["content"], doc["rev"]
            if base_rev != rev_now:
                self._merge_check(doc, latest, op, section, base_rev)
        if fmt == "md" or (doc is not None and doc["slug"] == MEMORY_SLUG):
            fmt = "md"
            try:
                new = sanitize.edit_md(current, op, section, content)
            except sanitize.SectionError as exc:
                raise ProjectError(exc.code, str(exc), 404 if exc.code == "no_section" else 409) from None
        else:
            try:
                new, warnings = sanitize.edit_html(current, op, section, content)
            except sanitize.SectionError as exc:
                raise ProjectError(exc.code, str(exc), 404 if exc.code == "no_section" else 409) from None
        if utf8_len(new) > MAX_DOC_BYTES:
            raise ProjectError("doc_too_large", "文档最多 2 MiB（含内嵌图片）", 413)
        upto_value = None
        if memory_upto not in (None, ""):
            upto_value, warning = self._check_memory_upto(project, doc, memory_upto)
            if warning:
                warnings.append(warning)
        new_title = title or (doc["title"] if doc else "")
        if doc is not None and new == current and new_title == doc["title"] and upto_value is None:
            return {"doc": self._doc_view(doc), "rev": doc["rev"], "sections": sanitize.section_infos(new, fmt),
                    "warnings": warnings, "unchanged": True}
        self._check_storage(project, utf8_len(new))
        saved = self.db.write_doc(project["id"], doc=doc, slug=slug, title=new_title, fmt=fmt, content=new,
                                  author=author, note=note, memory_upto=upto_value)
        if upto_value is not None:
            self._close_memory_request(project["id"], upto_value)
        changed_sections = self._changed_sections(current, new, fmt)
        self._doc_change_message(project, saved, author, changed_sections, current, new, created=doc is None,
                                 revert=revert)
        if doc is None or new_title != doc["title"]:
            self.db.bump_rev(project["id"])
        self.changed(project["id"])
        return {"doc": self._doc_view(saved), "rev": saved["rev"], "sections": sanitize.section_infos(new, fmt),
                "warnings": warnings}

    def _merge_check(self, doc: dict, latest: dict, op: str, section: str | None, base_rev: int) -> None:
        """A stale ``base_rev`` (§10.2): ``replace`` conflicts; a section edit merges only when the target section
        is the same now as it was at ``base_rev``; a ``base_rev`` that was trimmed away always conflicts."""
        fmt = doc["format"]
        current_sections = latest["sections"]
        if op == "replace" or base_rev > doc["rev"] or base_rev < 1:
            raise ProjectError("conflict", "文档在你读取之后被改过", 409, rev=doc["rev"], sections=current_sections)
        base = self.db.doc_rev(doc["id"], base_rev)
        if base is None:
            raise ProjectError("conflict", "你读取的版本已被清理，请重新读取", 409, rev=doc["rev"],
                               sections=current_sections)
        if op == "append_section":
            if section and any(item["id"].lower() == section.lower() for item in current_sections):
                raise ProjectError("conflict", "这一节已被别人加上了", 409, rev=doc["rev"], sections=current_sections,
                                   section={"id": section,
                                            "content": sanitize.section_text(latest["content"], fmt, section)})
            return
        then = {item["id"].lower(): item["hash"] for item in base["sections"]}
        now = {item["id"].lower(): item["hash"] for item in current_sections}
        key = (section or "").lower()
        if key in then and then.get(key) == now.get(key):
            return
        raise ProjectError("conflict", "这一节在你读取之后被改过", 409, rev=doc["rev"], sections=current_sections,
                           section={"id": section, "content": sanitize.section_text(latest["content"], fmt, section)
                                    if section else None})

    def _check_memory_upto(self, project: dict, doc: dict | None, upto: Any) -> tuple[str | None, str | None]:
        """``memory_upto`` is accepted only on the memory document, only moving forward and only up to the open
        request's #B (or the newest message when there is none); otherwise the write goes on without it."""
        if doc is None or doc["slug"] != MEMORY_SLUG:
            return None, "memory_upto 只用于 memory，已忽略"
        upto = upto.lstrip("#") if isinstance(upto, str) else None
        message = self.db.message(upto) if upto else None
        if message is None or message["project_id"] != project["id"]:
            return None, "memory_upto 不是这个项目里的消息，已忽略"
        current = doc.get("memory_upto")
        if current and upto < current:
            return None, "memory_upto 不能早于上次整理到的位置，已忽略"
        request = self._open_memory_request(project["id"])
        limit = request["meta"].get("upto") if request else self.db.newest_message_id(project["id"])
        if limit and upto > limit:
            return None, "memory_upto 超出了整理请求的范围，已忽略"
        return upto, None

    def _close_memory_request(self, project_id: str, upto: str) -> None:
        request = self._open_memory_request(project_id)
        if request is not None and upto >= (request["meta"].get("upto") or ""):
            self.db.update_message_meta(request["id"], dict(request["meta"], state="done"))

    @staticmethod
    def _changed_sections(old: str, new: str, fmt: str) -> list[str]:
        before = {item.id: item for item in sanitize.sections_of(old, fmt)} if old else {}
        after = sanitize.sections_of(new, fmt)
        titles = [item.title for item in after if item.id not in before or before[item.id].hash != item.hash]
        titles += [f"删除「{item.title}」" for key, item in before.items() if key not in {s.id for s in after}]
        return titles

    def _doc_change_message(self, project: dict, doc: dict, author: str, sections: list[str], old: str, new: str, *,
                            created: bool, revert: bool) -> None:
        if created and doc["slug"] == MEMORY_SLUG:
            return
        title = doc["title"]
        if created:
            text = f"新建了文档「{title}」"
        elif revert:
            text = f"回滚了文档「{title}」"
        else:
            text = f"更新了文档「{title}」" + (f"：{'、'.join(sections[:4])}" if sections else "")
        meta: dict[str, Any] = {"event": "doc", "doc": doc["slug"], "rev": doc["rev"], "sections": sections[:20]}
        if doc["slug"] == MEMORY_SLUG:
            meta["diff"] = _line_diff(old, new)
            meta["expanded"] = True
        self.post_system(project["id"], text, kind="doc_change", sender=author, meta=meta)

    # -- the members' agent tools (§4.3; S4 resolves the caller's handle to its member first) -----------------------
    def _member_target(self, project: dict, sender: dict, names: Any) -> list[str]:
        if not isinstance(names, list) or not names or len(names) > MAX_MEMBERS:
            raise ProjectError("bad_request", "to must list 1-24 member names, \"all\" or \"owner\"")
        members = {member["name"].lower(): member for member in self.db.members(project["id"], states=None)
                   if member["state"] != "left"}
        out: list[str] = []
        for raw in names:
            if not isinstance(raw, str):
                raise ProjectError("bad_request", "to must list names")
            name = raw.strip().lstrip("@").strip()
            if name.lower() in ALL_NAMES:
                out.append("all")
            elif name.lower() in OWNER_NAMES:
                out.append("owner")
            elif name.lower() in members:
                out.append("m:" + members[name.lower()]["id"])
            else:
                known = "、".join(member["name"] for member in members.values() if member["id"] != sender["id"])
                raise ProjectError("unknown_member", f"项目里没有成员「{name}」；成员有：{known or '（无）'}、owner")
        return list(dict.fromkeys(out))

    def _rate_check(self, project: dict, member: dict, to: list[str]) -> None:
        now = self.clock()
        sent = self.db.sent_since(project["id"], "m:" + member["id"], now - SEND_LIMIT[1])
        if len(sent) >= SEND_LIMIT[0]:
            retry = int(sent[len(sent) - SEND_LIMIT[0]] + SEND_LIMIT[1] - now) + 1
            raise ProjectError("rate_limited", f"10 分钟内最多发 {SEND_LIMIT[0]} 条，{retry} 秒后再试", 429,
                               retry_after=max(1, retry))
        if "all" in to:
            alls = self.db.sent_since(project["id"], "m:" + member["id"], now - ALL_LIMIT[1], to_all=True)
            if len(alls) >= ALL_LIMIT[0]:
                retry = int(alls[len(alls) - ALL_LIMIT[0]] + ALL_LIMIT[1] - now) + 1
                raise ProjectError("rate_limited", f"10 分钟内最多 @所有人 {ALL_LIMIT[0]} 次，{retry} 秒后再试", 429,
                                   retry_after=max(1, retry))

    async def _op_member_send(self, member: dict, args: dict) -> dict:
        project = self.db.project(member["project_id"])
        if project is None:
            raise ProjectError("not_member", "这个会话不在任何项目里", 403)
        if project["state"] == "archived":
            raise ProjectError("archived", "项目已归档", 409)
        body = self._check_body(args.get("body"))
        to = self._member_target(project, member, args.get("to"))
        self._rate_check(project, member, to)
        hop = (member["turn_hop"] or 0) + 1 if member["turn_lease"] else 1
        meta: dict[str, Any] = {}
        if member["turn_lease"]:
            meta["lease"] = member["turn_lease"]
        attachments = self._attachments(project, args.get("attachments"), member)
        if attachments:
            meta["attachments"] = attachments
        message, decided = self.write_message(project, sender="m:" + member["id"], to=to, body=body,
                                              reply_to=self._check_reply_to(project, args.get("reply_to")), hop=hop,
                                              meta=meta)
        queued = [item["name"] for item, state, _ in decided if state == "queued"]
        skipped = [{"name": item["name"], "reason": reason or "paused",
                    "text": REASON_TEXT.get(reason or "paused", reason)}
                   for item, state, reason in decided if state != "queued" and reason != "self"]
        return {"message_id": message["id"], "queued": queued, "skipped": skipped, "hop": hop,
                **({"owner": True} if "owner" in to else {})}

    def frame(self, message: dict, names: dict[str, str], now: float | None = None) -> str:
        """A message in the gateway's frame format (§6.3): a header line starting with ``── `` only the gateway
        writes, and every body line prefixed ``│ `` so a body can never pass for a header."""
        now = self.clock() if now is None else now

        def who(ref: str) -> str:
            if ref == "owner":
                return "主人"
            if ref == "system":
                return "系统"
            if ref == "all":
                return "所有人"
            return "@" + names.get(ref[2:], "?") if ref.startswith("m:") else ref

        targets = "、".join(who(ref) for ref in message["to"]) or "群聊"
        header = f"── #{message['id']} · {_clock_text(message['created_at'], now)} · 来自 {who(message['sender'])}"
        header += f" → {targets}"
        if message.get("reply_to"):
            header += f" · 回复 #{message['reply_to']}"
        header += " ──"
        lines = [header] + ["│ " + _clean_line(line) if line.strip() else "│"
                            for line in (message["body"] or "").splitlines()]
        for item in (message.get("meta") or {}).get("attachments") or []:
            lines.append(f"│ [附件] {sanitize.one_line(self.device_name(item['device_id']), 64)}:"
                         f"{sanitize.one_line(item['path'], MAX_PATH)}")
        return "\n".join(lines)

    async def _op_member_read(self, member: dict, args: dict) -> dict:
        project = self.db.project(member["project_id"])
        if project is None:
            raise ProjectError("not_member", "这个会话不在任何项目里", 403)
        what = args.get("what")
        if what == "info":
            snapshot = self.snapshot(project["id"], member["id"])
            memory = self.db.doc(project["id"], MEMORY_SLUG)
            return {"project": {"id": project["id"], "name": project["name"], "description": project["description"],
                                "prompt": project["prompt"], "state": project["state"]},
                    "you": {"name": member["name"], "prompt": member["prompt"]},
                    "members": snapshot["members"], "dirs": snapshot["dirs"],
                    "docs": [{"slug": doc["slug"], "title": doc["title"], "format": doc["format"], "rev": doc["rev"]}
                             for doc in self.db.docs(project["id"])],
                    "memory_rev": memory["rev"] if memory else None}
        if what == "messages":
            limit = _int(args.get("limit"), 20, 1, 50)
            before = args.get("before").lstrip("#") if isinstance(args.get("before"), str) and args.get("before") else None
            messages = self.db.messages(project["id"], before=before, limit=limit,
                                        kinds=("message", "reply", "system", "memory_request", "doc_change"))
            names = self._names(project["id"])
            now = self.clock()
            return {"messages": [{"id": message["id"], "from": message["sender"], "kind": message["kind"]}
                                 for message in messages],
                    "text": "\n".join(self.frame(message, names, now) for message in messages) or "（没有消息）",
                    "before": messages[0]["id"] if messages else None}
        if what == "search":
            query = _text(args, "query", 200, required=True) or ""
            return self.db.search(project["id"], query, _int(args.get("limit"), 10, 1, 50))
        if what == "doc":
            slug = args.get("doc")
            if not isinstance(slug, str) or not slug:
                raise ProjectError("bad_request", "what=doc needs doc (a slug; \"memory\" is the project memory)")
            doc = self.db.doc(project["id"], slug)
            if doc is None:
                names = "、".join(item["slug"] for item in self.db.docs(project["id"]))
                raise ProjectError("not_found", f"没有文档 {slug}；现有：{names}", 404)
            row = self.db.doc_rev(doc["id"])
            text = row["content"]
            section = args.get("section")
            if isinstance(section, str) and section:
                text = sanitize.section_text(row["content"], doc["format"], section)
                if text is None:
                    raise ProjectError("no_section", f"没有 id 为「{section}」的节", 404,
                                       sections=row["sections"])
            return {"doc": doc["slug"], "title": doc["title"], "rev": doc["rev"], "format": doc["format"],
                    "sections": row["sections"], "text": text,
                    **({"memory_upto": doc["memory_upto"]} if doc["slug"] == MEMORY_SLUG else {})}
        raise ProjectError("bad_request", "what must be info, messages, search or doc")

    async def _op_member_doc_write(self, member: dict, args: dict) -> dict:
        project = self.db.project(member["project_id"])
        if project is None:
            raise ProjectError("not_member", "这个会话不在任何项目里", 403)
        if project["state"] == "archived":
            raise ProjectError("archived", "项目已归档", 409)
        slug = args.get("doc")
        if not isinstance(slug, str) or not slug:
            raise ProjectError("bad_request", "doc (a slug) is required")
        settings = self._settings(project)
        if slug == MEMORY_SLUG and settings["memory"]["member_id"] != member["id"]:
            raise ProjectError("forbidden", "项目记忆只由秘书整理；需要记下什么，发给 @秘书", 403)
        if slug != MEMORY_SLUG and self.db.doc(project["id"], slug) is None and not SLUG.fullmatch(slug):
            raise ProjectError("bad_slug", "slug 只能是 1–48 个小写字母、数字和连字符")
        now = self.clock()
        writes = self.db.doc_writes_since(project["id"], "m:" + member["id"], now - DOC_WRITE_LIMIT[1])
        if writes >= DOC_WRITE_LIMIT[0]:
            raise ProjectError("rate_limited", f"10 分钟内最多写 {DOC_WRITE_LIMIT[0]} 次文档", 429,
                               retry_after=DOC_WRITE_LIMIT[1] // 2)
        title = sanitize.one_line(args["title"], MAX_DOC_TITLE) if isinstance(args.get("title"), str) and \
            args["title"].strip() else None
        fmt = args.get("format") if args.get("format") in ("html", "md") else None
        return self.write_doc(project, slug=slug, op=args.get("op") or "replace", content=args.get("content"),
                              base_rev=args.get("base_rev"), section=args.get("section"), author="m:" + member["id"],
                              title=title, fmt=fmt, note=sanitize.one_line(args.get("note"), MAX_NOTE) or None,
                              memory_upto=args.get("memory_upto") if slug == MEMORY_SLUG else None)


def _clean_line(line: str) -> str:
    """One body line for the frame format: control and bidi characters removed, indentation kept."""
    return "".join(" " if ch == "\t" else ch for ch in line.rstrip()
                   if ch == "\t" or (ord(ch) not in sanitize.BIDI and unicodedata.category(ch) not in ("Cc", "Cf")))


def _line_diff(old: str, new: str, limit: int = 40) -> dict:
    """A short line diff summary for the memory document's timeline entry (shown expanded, §9.2)."""
    added: list[str] = []
    removed: list[str] = []
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+") and line[1:].strip():
            added.append(sanitize.one_line(line[1:], 200))
        elif line.startswith("-") and line[1:].strip():
            removed.append(sanitize.one_line(line[1:], 200))
    return {"added": added[:limit], "removed": removed[:limit],
            "more": max(0, len(added) - limit) + max(0, len(removed) - limit)}
