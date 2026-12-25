"""Network prompt templates: explicit publication, exact revisions and trusted rendering."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import secrets
from pathlib import Path

from . import prompts

MAX_DOCUMENT = 72 * 1024  # below the bounded peer/1 frame with signature and nesting
PROTECTED = frozenset({"workdir", "nexus_mcp", "gateway", "devices_cli", "project_team"})
_HEX = re.compile(r"[a-f0-9]{64}")
_SECRET = re.compile(
    r"(?im)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{25,}|AKIA[A-Z0-9]{16})\b|"
    r"(?:api[_ -]?key|authorization|password|bearer|refresh[_ -]?token|private[_ -]?key)"
    r"\s*[:= ]\s*[\"']?[A-Za-z0-9+/_.-]{16,}|"
    r"(?:^|[\s=\"'`(])(?:[A-Z]:[\\/]|\\\\[^\\]|/(?:Users|home|root|mnt|var/private)/)[^\s\"'`<>]+)"
)


class LibraryError(ValueError):
    def __init__(self, text: str, code="invalid_library"):
        super().__init__(text)
        self.code = code


def bytes_of(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def safe_document(raw):
    if not isinstance(raw, dict) or set(raw) - {"version", "fragments", "presets"} or not isinstance(raw.get("fragments"), list) \
            or not isinstance(raw.get("presets"), list):
        raise LibraryError("只可发布提示词片段和预设配置")
    for collection, string_fields in (("fragments", ("id", "title", "text", "scope")),
                                       ("presets", ("id", "name"))):
        if any(not isinstance(row, dict) or any(key in row and not isinstance(row[key], str)
                   for key in string_fields) for row in raw[collection]):
            raise LibraryError("片段和预设的名称与内容必须是模板文字")
    try:
        out = prompts.normalize(raw, strict=True)
    except (prompts.PromptError, ValueError, TypeError):
        raise LibraryError("提示词模板格式不正确") from None
    for index, fragment in enumerate(out["fragments"]):
        if fragment["id"] in PROTECTED:
            out["fragments"][index] = prompts._builtin_copy(fragment["id"])
        elif _SECRET.search(fragment["title"]) or _SECRET.search(fragment["text"]):
            raise LibraryError("模板中疑似包含密钥或设备私有路径。请删除，或使用未展开的模板变量。", "private_content")
    for preset in out["presets"]:
        if _SECRET.search(preset["name"]):
            raise LibraryError("预设名称中疑似包含私密信息", "private_content")
        preset["enabled"].update({k: True for k in PROTECTED})
    if len(bytes_of(out)) > MAX_DOCUMENT:
        raise LibraryError("共享的提示词库过大", "too_large")
    return out


def document_id(doc):
    return hashlib.sha256(bytes_of(doc)).hexdigest()


def public_view(record, *, writable=False, stale=False):
    return {**copy.deepcopy(record["doc"]), "scope": record["scope"], "revision": record["revision"],
            **({"authority": record["authority"]} if "authority" in record else {}),
            "digest": record["digest"], "writable": writable, "stale": stale,
            "variables": [{"name": name, "description": description} for name, description in prompts.VARIABLES]}


def resolve(view, expected, preset="default"):
    if not isinstance(view, dict) or view.get("error"):
        raise LibraryError("对应网络的提示词库不可用；未使用其他库", "prompt_library_unavailable")
    if not isinstance(expected, dict) or type(expected.get("revision")) is not int or not isinstance(expected.get("digest"), str) \
            or expected["revision"] != view.get("revision") or expected["digest"] != view.get("digest") \
            or expected.get("scope", view.get("scope")) != view.get("scope") \
            or expected.get("authority", view.get("authority")) != view.get("authority"):
        raise LibraryError("提示词库已更新或在另一台设备上尚未同步，请重新选择预设", "prompt_revision_changed")
    if not isinstance(preset, str) or not any(p["id"] == preset for p in view.get("presets", [])):
        raise LibraryError("所选预设不存在；没有改用其他预设", "prompt_preset_missing")
    return safe_document({k: copy.deepcopy(view[k]) for k in ("version", "fragments", "presets")})


def check_reference(value, scope, *, gateway=False):
    fields = {"scope", "revision", "digest", "preset", *(("authority",) if gateway else ())}
    if not isinstance(value, dict) or set(value) != fields or value.get("scope") != scope or \
            type(value.get("revision")) is not int or not 1 <= value["revision"] < 2**53 or \
            not isinstance(value.get("digest"), str) or not _HEX.fullmatch(value["digest"]) or \
            not isinstance(value.get("preset"), str) or not prompts._ID.fullmatch(value["preset"]) or \
            (gateway and (not isinstance(value.get("authority"), str) or not _HEX.fullmatch(value["authority"]))):
        raise LibraryError("所选提示词范围或版本不正确", "prompt_scope")


def ref(view, preset):
    return {"scope": view["scope"], "revision": view["revision"], "digest": view["digest"], "preset": preset,
            **({"authority": view["authority"]} if "authority" in view else {})}


class Book:
    """Single writer compare-and-swap. A replica stores only verified owner-signed documents."""

    def __init__(self, scope, path: Path | None = None, *, sign=None, verify=None):
        self.scope, self.path = scope, path
        self.sign, self.verify = sign, verify
        self.lock = threading.RLock()
        self._memory = None

    def _record(self, value):
        if self.verify:
            value = self.verify(value)
        if not isinstance(value, dict) or not {"scope", "revision", "digest", "doc"}.issubset(value) \
                or value["scope"] != self.scope or type(value["revision"]) is not int or not 1 <= value["revision"] < 2**53 \
                or not isinstance(value["digest"], str) or not _HEX.fullmatch(value["digest"]) \
                or not isinstance(value.get("doc"), dict) or value["doc"].get("version") != 1 \
                or (self.scope == "gateway" and not _HEX.fullmatch(str(value.get("authority", "")))) \
                or len(bytes_of(value["doc"])) > MAX_DOCUMENT or document_id(value["doc"]) != value["digest"]:
            raise LibraryError("提示词库校验失败", "invalid_library")
        safe_document(value["doc"])  # validate the template fields even for owner-signed snapshots
        return value

    def _load(self):
        if not self.path:
            return self._memory
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(MAX_DOCUMENT + 1800)
            if len(raw) >= MAX_DOCUMENT + 1800:
                raise LibraryError("提示词库过大", "too_large")
            return json.loads(raw)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise LibraryError("无法读取安全的提示词库", "prompt_library_unavailable") from None

    def _write(self, value):
        if self.path:
            from ..peer_trust import _replace
            _replace(self.path, bytes_of(value))
        else:
            self._memory = value

    def _new(self, doc, revision, authority=None):
        item = {"scope": self.scope, "revision": revision, "digest": document_id(doc), "doc": doc}
        if self.scope == "gateway":
            item["authority"] = authority or secrets.token_hex(32)
        encoded = self.sign(item) if self.sign else item
        return item, encoded

    def exact(self, *, initialize=False):
        with self.lock:
            stored = self._load()
            if stored is not None:
                return stored
            if not initialize:
                return None
            doc = safe_document({"fragments": [], "presets": []})
            _, encoded = self._new(doc, 1)
            self._record(encoded)
            self._write(encoded)
            return encoded

    def read(self, *, writable=False, stale=False, initialize=False):
        stored = self.exact(initialize=initialize)
        if stored is None:
            raise LibraryError("尚未收到该网络的提示词库；请连接网络所有者或邀请设备", "prompt_library_unavailable")
        return public_view(self._record(stored), writable=writable, stale=stale)

    def save(self, body, *, allowed=None):
        if self.verify and not self.sign:
            raise LibraryError("只有网络所有者可编辑此库", "forbidden")
        fields = {"revision", "digest", "doc", *(("authority",) if self.scope == "gateway" else ())}
        if not isinstance(body, dict) or set(body) != fields:
            raise LibraryError("保存必须包含打开时的范围、版本和完整模板")
        with self.lock:
            if allowed is not None and not allowed():
                raise LibraryError("网关连接或权限已改变", "forbidden")
            current = self._record(self.exact(initialize=True))
            resolve(public_view(current), body)
            doc = safe_document(body["doc"])
            if doc == current["doc"]:
                return public_view(current, writable=True)
            record, encoded = self._new(doc, current["revision"] + 1, current.get("authority"))
            self._record(encoded)
            if allowed is not None and not allowed():
                raise LibraryError("网关连接或权限已改变", "forbidden")
            self._write(encoded)
            return public_view(record, writable=True)

    def accept(self, signed):
        with self.lock:
            incoming = self._record(signed)
            prior = self.exact()
            if prior is not None:
                known = self._record(prior)
                if incoming["revision"] < known["revision"] or \
                        incoming["revision"] == known["revision"] and incoming["digest"] != known["digest"]:
                    raise LibraryError("网络提示词库版本回退或冲突", "prompt_revision_changed")
                if incoming["revision"] == known["revision"]:
                    return
            self._write(signed)


async def request_body(request):
    from ..peer_trust import load_json
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_DOCUMENT + 1800:
            raise LibraryError("提示词请求过大", "too_large")
    try:
        return load_json(bytes(data))
    except (TypeError, ValueError):
        raise LibraryError("提示词请求格式无效") from None


def preview(body):
    context = body.get("context") if isinstance(body.get("context"), dict) else {}
    clean = safe_document(body.get("doc"))
    preset = body.get("preset")
    if not isinstance(preset, str) or not any(p["id"] == preset for p in clean["presets"]):
        raise LibraryError("所选预设不存在", "prompt_preset_missing")
    return prompts.render_doc(clean, preset, {k: context[k] for k in ("mode", "kind") if isinstance(context.get(k), str)},
                              placeholders=True)
