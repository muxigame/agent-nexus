"""Compact conversation catalogue; provenance is supplied by trusted server entrypoints."""
from __future__ import annotations

import hashlib
import re

PAGE_SIZE = 40
MAX_INDEX = 2048
SOURCES = frozenset({"mine", "cli", "desktop", "other", "unknown"})
LOCAL_ACTOR = hashlib.sha256(b"anx local-console/v1").hexdigest()
_REMOTE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")

def gateway_actor(mark, origin):
    if not isinstance(mark, dict) or not isinstance(origin, str) or not origin:
        return None
    role, device = mark.get("role"), mark.get("device")
    if role == "owner" and device is None:
        principal = "owner"
    elif role == "device" and isinstance(device, str) and _REMOTE_ID.fullmatch(device):
        principal = "device:" + device
    else:
        return None
    return hashlib.sha256(("anx gateway-console/v1\0" + origin.rstrip("/") + "\0" + principal).encode()).hexdigest()

def origin_source(originator, source, *, claude=False):
    if claude:
        return "cli" if originator in ("cli", "claude-code") else "desktop" if originator in ("claude-desktop", "desktop") else None
    if originator in ("Codex Desktop", "codex_desktop") or source == "desktop":
        return "desktop"
    if originator == "codex_cli_rs" and source in ("cli", "exec", None):
        return "cli"
    return None

def page(rows, facts, request, *, actor=None, peer_owner=None, can_read_external=False):
    scope = request.get("source", "mine")
    cursor = request.get("cursor", 0)
    if not isinstance(scope, str) or scope not in SOURCES or type(cursor) is not int or not 0 <= cursor <= MAX_INDEX:
        return {"error": "无效的会话筛选", "code": "bad_sidebar_filter"}
    if not actor and not peer_owner:
        return {"sessions": [], "next": None, "available": False}
    if scope != "mine" and not can_read_external:
        return {"sessions": [], "next": None, "available": True}
    selected = []
    for item in rows:
        if item.get("hidden"):
            continue
        kind, sid = item["kind"], item["id"]
        fact = facts.get((kind, sid), {})
        marked = fact.get("author")
        paired = fact.get("peer_owner")
        if paired:
            if paired != peer_owner:
                continue  # a group member never gets another member's independent sessions
            classified = "mine"
        elif peer_owner:
            continue
        elif isinstance(marked, str):
            classified = "mine" if marked == actor else "other"
        else:
            source = item.get("native_origin")
            classified = source if source in ("cli", "desktop") and not fact.get("managed") else "unknown"
        if classified != scope:
            continue
        selected.append({**{k: item[k] for k in ("id", "kind", "label", "title", "alias", "pinned", "archived", "detached",
              "forked_from", "updated_at", "created_at", "subagents", "running", "run_state", "project") if k in item},
              "ownership": classified, **({"rid": item["rid"]} if classified == "mine" and item.get("rid") else {})})
    remaining = cursor + PAGE_SIZE
    return {"sessions": selected[cursor:remaining], "next": remaining if remaining < min(len(selected), MAX_INDEX) else None,
            "available": True}


CATALOGUE_SOURCES = frozenset({"agent-nexus", "external", "all"})
CATALOGUE_FIELDS = ("id", "kind", "label", "title", "alias", "pinned", "archived",
                    "detached", "forked_from", "updated_at", "created_at", "subagents",
                    "running", "run_state", "rid")


def catalogue_source(item, facts):
    # Managed alone is mutable and applied when resuming external sessions.
    # Authorship and first_prompt are provenance from an actual fresh start.
    kind = item.get("kind")
    if ((isinstance(kind, str) and (kind == "api" or kind.startswith("api:")))
            or isinstance(facts.get("author"), str) and re.fullmatch("[a-f0-9]{64}", facts["author"])
            or bool(facts.get("first_prompt"))):
        return "agent-nexus"
    if item.get("native_origin") in {"cli", "desktop"}:
        return "external"
    return None


def catalogue_page(rows, facts, request):
    scope, cursor = request.get("source", "agent-nexus"), request.get("cursor", 0)
    size = request.get("page_size", PAGE_SIZE)
    if (not isinstance(scope, str) or scope not in CATALOGUE_SOURCES
            or type(cursor) is not int or not 0 <= cursor <= MAX_INDEX
            or type(size) is not int or not 1 <= size <= 160):
        return {"error": "invalid conversation filter", "code": "bad_sidebar_filter"}
    items = []
    for row in rows:
        fact = facts.get((row["kind"], row["id"]), {})
        # Group-member activity retains its existing separate consent boundary.
        if row.get("hidden") or fact.get("hidden") or fact.get("peer_owner"):
            continue
        source = catalogue_source(row, fact)
        if scope != "all" and scope != source:
            continue
        items.append({**{field: row[field] for field in CATALOGUE_FIELDS if field in row},
                      "source": source})
    end = cursor + size
    return {"sessions": items[cursor:end], "next": end if end < min(len(items), MAX_INDEX) else None,
            "available": True}
