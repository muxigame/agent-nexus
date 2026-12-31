"""What a call was asked and what it answered, as the active connections show it: word for word, up to a size.

The list a page asks for every second carries :func:`brief` arguments (enough for a title); the whole input and
output of one call are fetched when its card is opened.
"""
from __future__ import annotations

import json
from typing import Any

#: of one string among the arguments: in the list, and in an opened card
TITLE = 240
INPUT = 32_000
#: of one call's output
OUTPUT = 64_000


def brief(value: Any, limit: int = TITLE, depth: int = 4) -> Any:
    """A copy of a call's arguments with long texts cut (and said to be)."""
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}…（共 {len(value)} 字）"
    if isinstance(value, dict) and depth:
        return {str(key)[:80]: brief(item, limit, depth - 1) for key, item in list(value.items())[:60]}
    if isinstance(value, (list, tuple)) and depth:
        return [brief(item, limit, depth - 1) for item in value[:60]]
    return value if value is None or isinstance(value, (bool, int, float)) else brief(json.dumps(value, ensure_ascii=False, default=str), limit)


def answer(result: Any) -> str:
    """The text of a call's result; a command's own output without the fields around it, a picture as one line."""
    if not isinstance(result, dict):
        return ""
    body = result.get("structuredContent")
    if isinstance(body, dict) and isinstance(body.get("output"), str):
        text = body["output"] or str(body.get("error") or "")
    else:
        parts = []
        for item in result.get("content") or []:
            if not isinstance(item, dict):
                item = {key: getattr(item, key, None) for key in ("type", "text", "data", "mimeType")}
            if isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif item.get("data"):
                parts.append(f"[{item.get('mimeType') or item.get('type')}，{len(item['data']) * 3 // 4096} KB]")
        text = "\n".join(parts) or (json.dumps(body, ensure_ascii=False, indent=2) if body else "")
    return text if len(text) <= OUTPUT else f"{text[:OUTPUT]}\n…（共 {len(text)} 字）"
