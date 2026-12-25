"""Display-only input; never a tool instruction or a general PII filter."""
import re

MARKER = "anx/intent"
DESCRIPTION = "Optional short Chinese purpose for display only. Do not include secrets, paths, URLs or personal data."
SCHEMA = {"type":"string", "description":DESCRIPTION}
_ALLOWED = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff \u3001\u3002\uff0c\uff1b\uff1a\uff08\uff09]+\Z")
_PRIVATE = re.compile(
    r"\u5bc6\u7801|\u5bc6\u94a5|\u53e3\u4ee4|\u4ee4\u724c|\u9a8c\u8bc1\u7801|"
    r"\u79c1\u94a5|\u52a9\u8bb0\u8bcd|\u8eab\u4efd\u8bc1|\u624b\u673a\u53f7|"
    r"\u7535\u8bdd\u53f7|\u90ae\u7bb1|\u5bb6\u5ead\u4f4f\u5740|\u771f\u5b9e\u59d3\u540d|"
    r"\u8d26\u53f7|\u94f6\u884c\u5361|\u51ed\u636e|\u4fdd\u5bc6|\u8d26\u6237\u4f59\u989d")
_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def visible_intent(value):
    if not isinstance(value, str) or not 2 <= len(value) <= 120 or not _ALLOWED.fullmatch(value):
        return None
    text = " ".join(value.split())
    return text if len(_CHINESE.findall(text)) >= 2 and not _PRIVATE.search(text) else None
