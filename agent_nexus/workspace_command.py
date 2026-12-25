"""A deliberately incomplete warning for common shell file creation.

This is product guidance for the external native Device command tool, not
a shell parser, permission boundary, or substitute for an OS sandbox.
"""
from __future__ import annotations

import re

_TOKEN = re.compile(
    r"""'(?:[^'\r\n]|'')*'|"(?:[^"\r\n]|"")*"|\r?\n|(?:\d+|\*)?>>?&[0-9-]+|"""
    r"""(?:\d+|\*)?>>?|&&|\|\||[;&|()]|[^\s'";&|()><]+|\S"""
)
_REDIRECT = re.compile(r"(?:\d+|\*)?>>?")
_BOUNDARY = {";", "&", "&&", "||", "|", "(", ")", "\n", "\r\n"}
_CREATORS = frozenset({
    "mkdir", "md", "touch", "new-item", "ni", "cp", "copy", "copy-item", "cpi",
    "xcopy", "robocopy", "tee", "tee-object", "out-file", "set-content", "sc",
    "add-content", "ac", "install", "mktemp",
})
_SINKS = {"/dev/null", "nul", "nul:", "$null"}


def _name(token: str) -> str:
    return re.split(r"[/\\]", token.strip("\"'"))[-1].casefold().removesuffix(".exe")


def needs_workspace(command: str) -> bool:
    """Recognize familiar command heads and unquoted output redirection."""
    tokens = iter(_TOKEN.findall(command))
    at_head = True
    git = False
    for token in tokens:
        if _REDIRECT.fullmatch(token):
            if next(tokens, "").strip("\"'").casefold() not in _SINKS:
                return True
            continue
        if token in _BOUNDARY:
            at_head, git = True, False
        elif at_head:
            head = _name(token)
            if head in _CREATORS:
                return True
            git = head == "git"
            at_head = False
        elif git:
            if token.casefold() == "clone":
                return True
            git = False
    return False
