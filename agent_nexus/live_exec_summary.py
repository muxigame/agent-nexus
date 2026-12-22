"""Render only literal, reviewed display tokens from an execution prefix.

This is not a shell parser, redactor for general text, or authorization check.
Unknown values are not normalized, returned, logged, or retained.
"""
import re

_SUFFIX = " \u2026 \u53c2\u6570\u9690\u85cf"
_MAX_INSPECT = 256
_MAX_TOKENS = 12
_WORD = re.compile(r"[A-Za-z0-9_.-]+\Z", re.ASCII)
_FIELDS = re.compile(r"[ \t]+")
_GIT = {
    "status": {"--short", "--porcelain", "--branch", "-s", "-b"},
    "diff": {"--check", "--stat", "--name-only", "--name-status", "--cached", "--staged"},
    "rev-parse": {"--verify", "--short", "--show-toplevel", "--is-inside-work-tree"},
    "log": {"--oneline", "--stat", "--name-only", "--all", "--decorate"},
    "show": {"--stat", "--name-only", "--name-status", "--oneline"},
    "branch": {"--list", "--show-current", "--all", "-a", "-v"},
}
_PYTHON = {"-B", "-I", "-S", "-u", "--version", "-V"}
_PYTHON_MODULES = {
    "pytest": {"-q", "-s", "-v", "-vv", "-x", "--collect-only", "--disable-warnings"},
    "unittest": {"-q", "-v", "-b", "-f", "-k", "discover"},
    "compileall": {"-q", "-f"},
}
_PS_ITEM = {
    "-literalpath": "-LiteralPath", "-path": "-Path", "-force": "-Force",
    "-recurse": "-Recurse", "-file": "-File", "-directory": "-Directory",
    "-name": "-Name", "-depth": "-Depth",
}
_PS = {
    "get-item": "Get-Item",
    "get-childitem": "Get-ChildItem",
    "get-content": "Get-Content",
    "get-command": "Get-Command",
    "test-path": "Test-Path",
    "resolve-path": "Resolve-Path",
    "select-string": "Select-String",
    "measure-object": "Measure-Object",
    "get-filehash": "Get-FileHash",
    "get-location": "Get-Location",
}
_PWSH = {"-noprofile": "-NoProfile", "-noninteractive": "-NonInteractive",
         "-nologo": "-NoLogo", "-version": "-Version"}
_FIRST = {
    "git", "python", "python3", "py", "node", "npm", "pytest", "rg", "cargo", "dotnet",
    "go", "powershell", "pwsh", "pwd", "ls", "cat", "head", "tail",
}
_SHORT = {
    "node": {"--test", "--check", "--version", "-v"},
    "npm": {"test", "run", "exec", "ls", "--version", "-v"},
    "rg": {"--files", "-n", "--line-number", "--version"},
    "cargo": {"test", "check", "build", "--offline", "--locked", "--version"},
    "dotnet": {"test", "build", "--no-restore", "--no-build", "--version"},
    "go": {"test", "build", "vet", "version"},
    "ls": {"-l", "-a", "-la", "-al"},
}

def safe_summary(command: object) -> str:
    if not isinstance(command,str):
        return "exec_command"+_SUFFIX
    # Preserve token order, stop at the first unsupported token. In
    # particular newline is never whitespace for recognition.
    inspected=command[:_MAX_INSPECT].strip(" \t")
    fields=_FIELDS.split(inspected,maxsplit=_MAX_TOKENS)
    if not fields or not _WORD.fullmatch(fields[0]):
        return "exec_command"+_SUFFIX
    first=fields[0]
    cmdlet=_PS.get(first.lower())
    if not cmdlet and first not in _FIRST:
        return "exec_command"+_SUFFIX
    head=cmdlet or first
    prefix=[head]
    branch=None
    needs_module=False
    needs_value=False
    for token in fields[1:]:
        if needs_value or len(prefix)>=_MAX_TOKENS or not _WORD.fullmatch(token):
            break
        canonical=None
        if cmdlet:
            canonical=_PS_ITEM.get(token.lower())
            needs_value=canonical in {"-Path","-LiteralPath","-Depth"}
        elif first=="git":
            if branch is None:
                if token in _GIT or token=="--version":
                    branch=token
                    canonical=token
            elif token in _GIT.get(branch,()):
                canonical=token
        elif first in ("python","python3","py"):
            if needs_module:
                if token in _PYTHON_MODULES:
                    branch=token
                    canonical=token
                needs_module=False
            elif branch is not None:
                if token in _PYTHON_MODULES[branch]:
                    canonical=token
            elif token=="-m":
                needs_module=True
                canonical=token
            elif token in _PYTHON:
                canonical=token
        elif first=="pytest":
            if token in _PYTHON_MODULES["pytest"]:
                canonical=token
        elif first in ("powershell","pwsh"):
            canonical=_PWSH.get(token.lower())
        elif token in _SHORT.get(first,()):
            canonical=token
        if canonical is None:
            break
        prefix.append(canonical)
    hidden=len(prefix)!=len(fields) or len(command)>_MAX_INSPECT
    return " ".join(prefix)+(_SUFFIX if hidden else "")
