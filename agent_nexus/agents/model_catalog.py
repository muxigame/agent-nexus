"""The model catalog a CLI's account may use, kept on disk (docs/agent-chat.md §16.7).

Codex answers ``model/list`` per account *and per client version* (the server hides models a client is too old
for: codex-cli 0.164.0 does not list gpt-6.2-sol, the desktop app's 0.171 does). The last good answer is kept per
(account, kind, CLI version) in ``<root>/.anx/model-catalog.json`` so the model menu is answered at once after a
restart (stale-while-revalidate: the hub refreshes it in the background) and never falls back to an empty list
when a CLI is slow or fails once.

Also here: the explanation of a model the CLI in use does not know (:func:`unsupported_text`), used before a send
(``agent_model_check``) and for Codex's ``400 model_not_in_accessible_catalog`` (:func:`codex_model_error`).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("agent_nexus.agents")

#: catalogs kept per (account, kind): the newest CLI versions seen
KEEP_VERSIONS = 4

#: What Codex says when the account (with this client version) may not use a model: the turn's
#: ``{"status":400,"error":{"code":"model_not_found","subreason":"model_not_in_accessible_catalog"}}`` and the
#: warning before it ("Model metadata for `X` not found. Defaulting to fallback metadata ...").
_NOT_IN_CATALOG = re.compile(r"model_not_in_accessible_catalog|model is not supported when using Codex|"
                             r"model_not_found", re.IGNORECASE)
_NO_METADATA = re.compile(r"Model metadata for [`'\"]?([^`'\"\s]+)[`'\"]? not found", re.IGNORECASE)
_QUOTED_MODEL = re.compile(r"The '([^']+)' model is not supported", re.IGNORECASE)


class Catalog:
    """``{"<account>|<kind>": {"<cli version>": {models, checked_at, binary}}}`` in ``<root>/.anx/model-catalog.json``."""

    def __init__(self, root: Path):
        self.path = Path(root) / ".anx" / "model-catalog.json"
        self._lock = threading.Lock()

    @staticmethod
    def key(account: str | None, kind: str) -> str:
        return f"{account or ''}|{kind}"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(temp, self.path)
        except OSError as exc:
            log.warning("model catalog: cannot save %s: %s", self.path, exc)

    def get(self, account: str | None, kind: str, version: str | None) -> dict | None:
        """The catalog saved for exactly this CLI version (``version`` None: an unknown version, kept as "?")."""
        with self._lock:
            entry = (self._load().get(self.key(account, kind)) or {}).get(version or "?")
        return entry if isinstance(entry, dict) and isinstance(entry.get("models"), list) else None

    def latest(self, account: str | None, kind: str) -> tuple[str, dict] | None:
        """(version, catalog) last saved for any CLI version of this account and kind."""
        with self._lock:
            entries = self._load().get(self.key(account, kind)) or {}
        good = [(v, e) for v, e in entries.items() if isinstance(e, dict) and isinstance(e.get("models"), list)]
        return max(good, key=lambda item: float(item[1].get("checked_at") or 0)) if good else None

    def put(self, account: str | None, kind: str, version: str | None, models: list[dict], *,
            binary: str | None = None) -> dict:
        entry = {"models": models, "checked_at": time.time(), "binary": binary}
        with self._lock:
            data = self._load()
            entries = data.get(self.key(account, kind))
            entries = dict(entries) if isinstance(entries, dict) else {}
            entries[version or "?"] = entry
            if len(entries) > KEEP_VERSIONS:
                ordered = sorted(entries.items(), key=lambda item: float((item[1] or {}).get("checked_at") or 0))
                entries = dict(ordered[-KEEP_VERSIONS:])
            data[self.key(account, kind)] = entries
            self._save(data)
        return entry


def has_model(models: list[dict] | None, model: str) -> bool:
    """Whether ``model`` is in a catalog (ids compared without case, hidden models count)."""
    wanted = (model or "").strip().lower()
    return any(str(m.get("id") or "").lower() == wanted for m in models or [] if isinstance(m, dict))


def unsupported_text(label: str, version: str | None, model: str) -> str:
    """当前 Codex 0.164.0 不支持 gpt-6.2-sol；…: why a model the CLI in use does not list fails."""
    cli = f"{label} {version}" if version else label
    return (f"当前 {cli} 不支持 {model}：这个账户用这个版本的 {label} 能用的模型里没有它"
            f"（新模型往往只对较新版本的 {label} 开放）。")


def codex_model_error(text: str, model: str | None, version: str | None) -> dict | None:
    """Codex's "model not in the accessible catalog" failure (or its "Model metadata ... not found" warning) as
    ``{text, code: "model_unsupported", model}`` in Chinese; None for any other text."""
    if not isinstance(text, str):
        return None
    metadata = _NO_METADATA.search(text)
    if not metadata and not _NOT_IN_CATALOG.search(text):
        return None
    quoted = _QUOTED_MODEL.search(text)
    name = (quoted.group(1) if quoted else metadata.group(1) if metadata else None) or model or "这个模型"
    base = unsupported_text("Codex", version, name)
    if metadata and not _NOT_IN_CATALOG.search(text):
        # only the warning: the CLI does not know the model's metadata yet; the turn may still fail
        return {"text": f"{base}Codex 先按默认参数尝试，多半会被拒绝。", "code": "model_unsupported", "model": name,
                "level": "warn"}
    return {"text": f"{base}换一个模型，或者在模型菜单里检查是否有更新的 Codex 可用。", "code": "model_unsupported",
            "model": name}


def binary_view(detail: dict | None) -> dict[str, Any]:
    """What the console shows about the binary in use (``locate_detail``)."""
    detail = detail or {}
    return {"path": detail.get("path"), "version": detail.get("version"), "source": detail.get("source"),
            "chosen": detail.get("chosen")}
