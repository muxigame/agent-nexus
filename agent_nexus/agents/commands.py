"""Slash commands in the chat composer (docs/agent-chat.md §20).

Every command the menu offers is one record (the same shape in the hub, the RPC and ``slash-menu.js``)::

    {"name": "compact", "label": "/compact", "description": "…", "hint": "[instructions]",
     "source": "builtin" | "cli" | "file" | "skill" | "mcp" | "acp",
     "scope": "user" | "project" | None,
     "action": "pass" | "local" | "api" | "expand" | "unsupported",
     "target": "model" | "new" | "status" | … | None,   # what a ``local`` command opens
     "reason": "…" | None,                              # why an ``unsupported`` one is greyed
     "id": "codex:user:prompts:fix" | None,             # the handle an ``expand`` command is sent with
     "insert": "$skill " | None,                        # what picking it puts in the composer instead of ``/name ``
     "sha": "…" | absent}                               # an ``expand`` file's content hash (the project preview)

* ``pass``: ``/name args`` goes to the CLI as it is (Claude Code in stream-json mode and ACP agents run their own
  commands). ``local``: the console's own feature, no model turn. ``expand``: a prompt template filled in here
  and sent as an ordinary message (Codex custom prompts and ``/init``, Gemini ``.toml`` commands). ``unsupported``:
  shown greyed with the reason; nothing is sent.
* :data:`BUILTINS` is the static table per CLI family; :func:`discover` adds the command files of the run device
  (``~`` and the project folder) under fixed roots; :func:`expand` resolves an ``id`` from a fresh discovery (a
  client never names a file) and substitutes the arguments in one pass.
* Nothing in a command file is ever executed: Gemini templates with ``!{…}`` / ``@{…}`` are ``unsupported``; Claude
  files are passed through, so whatever Claude runs happens under its own permission rules.
"""
from __future__ import annotations

import hashlib
import os
import re
import tomllib
from pathlib import Path
from typing import Any

FILE_MAX = 64 * 1024
DIR_MAX = 200
DEPTH_MAX = 3
EXPANDED_MAX = 100 * 1024
NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
ACTIONS = ("pass", "local", "api", "expand", "unsupported")
ASSETS = Path(__file__).resolve().parent / "assets"
#: the bundled text of Codex ``/init`` (codex-rs ``tui/assets/prompt_for_init_command.md``, Apache-2.0,
#: Copyright 2025 OpenAI; see THIRD_PARTY_NOTICES.md)
CODEX_INIT = ASSETS / "codex_init.md"

TERMINAL_ONLY = "只在终端界面里可用"
APP_SERVER = "需要 Codex app-server（交互界面），codex exec 没有"
SETTINGS = "会改写 CLI 保存的用户设置，请用对话设置里的选项"
SHELL_REFUSED = "含 !{…}/@{…}，Agent Nexus 不执行命令或读文件"


def _cmd(name: str, action: str, description: str = "", *, hint: str = "", target: str | None = None,
         reason: str | None = None, source: str = "builtin", id: str | None = None) -> dict:
    return {"name": name, "label": f"/{name}", "description": description, "hint": hint, "source": source,
            "scope": None, "action": action, "target": target, "reason": reason, "id": id, "insert": None}


def _local(name: str, target: str, description: str, hint: str = "") -> dict:
    return _cmd(name, "local", description, hint=hint, target=target)


def _no(names: str, reason: str) -> list[dict]:
    return [_cmd(name, "unsupported", reason=reason) for name in names.split()]


#: What every CLI gets: the console's own features (§20).
COMMON = [
    _local("model", "model", "切换模型（对话设置里的模型）", "[模型]"),
    _local("new", "new", "开始新对话"),
    _local("status", "status", "当前对话的状态：模型、目录、权限、会话 ID、上下文"),
    _local("rename", "rename", "给这个会话起名", "<名称>"),
    _local("resume", "sessions", "打开会话列表，续接其他会话"),
    _local("stop", "stop", "停止这一轮"),
    _local("copy", "copy", "复制上一条回复"),
    _local("help", "help", "列出可用的指令"),
]

_CLAUDE = [
    *COMMON,
    _local("effort", "effort", "思考强度（对话设置里的选项，不改 Claude 的用户设置）", "[强度]"),
    _cmd("compact", "pass", "压缩对话上下文", hint="[说明]"),
    _cmd("clear", "pass", "清空上下文，在同一个会话里重新开始"),
    _cmd("context", "pass", "上下文用量明细"),
    _cmd("cost", "pass", "本会话的用量和费用"),
    _cmd("usage", "pass", "本会话的用量"),
    _cmd("review", "pass", "审查代码改动", hint="[PR 或说明]"),
    _cmd("init", "pass", "生成 CLAUDE.md 项目说明"),
    _cmd("mcp", "pass", "MCP 服务器状态"),
    _cmd("config", "unsupported", reason=SETTINGS),
    _cmd("fork", "unsupported", reason="暂不支持分叉 Claude Code 会话"),
    _cmd("rewind", "unsupported", reason="只在终端界面里可用；可以用会话列表续接或新开对话"),
    _cmd("memory", "unsupported", reason="headless（-p）模式下不可用"),
    *_no("theme vim terminal-setup keybindings ide login logout doctor statusline permissions hooks plan "
         "agents add-dir export upgrade bug privacy-settings install-github-app output-style exit", TERMINAL_ONLY),
]

_CODEX = [
    *COMMON,
    _local("effort", "effort", "思考强度（对话设置里的选项）", "[强度]"),
    _local("clear", "new", "开始新对话（codex exec 没有清空上下文）"),
    _local("fork", "fork", "在分叉出的新会话里继续"),
    _local("usage", "status", "用量和上下文"),
    _cmd("init", "expand", "生成 AGENTS.md 贡献者指南（Codex 自带的提示词）", id="codex:builtin:init"),
    _cmd("compact", "unsupported", reason="codex exec 没有压缩指令，Codex 会自动压缩上下文（app-server 方式在第二期）"),
    _cmd("review", "unsupported", reason="第二期：将通过 codex exec review 实现"),
    _cmd("mcp", "unsupported", reason="第二期；先在 Agent 设置里查看 MCP 连接器"),
    _cmd("diff", "unsupported", reason="第二期"),
    *_no("theme vim pets raw tui keymap title statusline voice approvals permissions login logout quit exit "
         "mention", TERMINAL_ONLY),
    *_no("goal approve ps experimental", APP_SERVER),
]

#: Gemini's ACP command set (``available_commands_update``) before the agent has said it: passed through.
_GEMINI_ACP = [
    _cmd("memory", "pass", "管理记忆（GEMINI.md）", hint="show | add <内容> | refresh | list", source="acp"),
    _cmd("extensions", "pass", "已安装的扩展", source="acp"),
    _cmd("init", "pass", "分析项目并生成 GEMINI.md", source="acp"),
    _cmd("restore", "pass", "恢复检查点", hint="[检查点]", source="acp"),
    _cmd("about", "pass", "版本信息", source="acp"),
    _cmd("help", "pass", "Gemini CLI 的帮助", source="acp"),
]

_GEMINI = [
    *[c for c in COMMON if c["name"] != "help"],
    *_GEMINI_ACP,
    _local("clear", "new", "开始新对话（ACP 下没有 /clear）"),
    _local("stats", "status", "用量和上下文"),
    _cmd("compress", "unsupported", reason="ACP 下不可用（Gemini 会自动压缩）"),
    _cmd("chat", "unsupported", reason="ACP 下不可用；用会话列表续接"),
    *_no("theme vim editor auth privacy settings ide terminal-setup quit corgi bug docs directory permissions "
         "copy-mode mcp tools", TERMINAL_ONLY),
]

_ACP = [
    *COMMON,
    _local("clear", "new", "开始新对话"),
    _cmd("compact", "unsupported", reason="ACP 模式下不支持斜杠指令，只能在它自己的命令行里用"),
    _cmd("goal", "unsupported", reason="ACP 模式下不支持斜杠指令，只能在它自己的命令行里用"),
]

_PLAIN = [*COMMON, _local("clear", "new", "开始新对话")]

BUILTINS: dict[str, list[dict]] = {"claude": _CLAUDE, "codex": _CODEX, "gemini": _GEMINI, "acp": _ACP, "plain": _PLAIN}
#: Claude names a skill may not shadow: their arguments would reach the user's saved settings (§20)
GUARDED = {"model", "effort", "config"}


def family(kind: str, adapter: str = "") -> str:
    """The command table a CLI uses: its own for the built-in CLIs, else by protocol."""
    if kind in ("claude", "codex", "gemini"):
        return kind
    if adapter == "claude-stream":
        return "claude"
    if adapter == "codex-exec":
        return "codex"
    if adapter == "acp":
        return "acp"
    return "plain"


# -- small readers ----------------------------------------------------------------------------------------------
def frontmatter(text: str) -> tuple[dict[str, str], str]:
    """``key: value`` lines between leading ``---`` fences (no YAML library: nothing in them is evaluated), and
    the body after them."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for index, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return meta, "\n".join(lines[index + 1:])
        match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
        if match and len(meta) < 32:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            meta[match.group(1).lower()] = value[:300]
    return {}, text  # no closing fence: not frontmatter


def _read(path: Path, root: Path | None = None) -> str | None:
    """The text of a command file, at most :data:`FILE_MAX`. With ``root``: the file's real path is opened without
    following a final symlink, and what was opened must still be that path inside ``root`` (a swapped symlink or
    folder between the check and the read is refused)."""
    try:
        target = os.path.realpath(path) if root is not None else path
        if root is not None and not _inside(Path(target), root):
            return None
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with open(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if opened.st_size > FILE_MAX or not os.path.isfile(target):
                return None
            if root is not None:
                now = os.stat(target, follow_symlinks=False)
                if (now.st_dev, now.st_ino) != (opened.st_dev, opened.st_ino) or os.path.realpath(target) != target \
                        or not _inside(Path(target), root):
                    return None
            data = handle.read(FILE_MAX + 1)
    except (OSError, ValueError):
        return None
    if len(data) > FILE_MAX:
        return None
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _sha(text: str) -> str:
    """The content hash of a command file (as :func:`_read` returns it): a preview of a project command is confirmed
    for this text, and :func:`expand` refuses a ``sha`` that no longer matches."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _inside(path: Path, root: Path) -> bool:
    try:
        real, base = os.path.realpath(path), os.path.realpath(root)
    except (OSError, ValueError):
        return False
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


def _walk(root: Path, suffix: str) -> list[tuple[str, Path]]:
    """``(ns:name, path)`` of the files ending in ``suffix`` under ``root``: at most :data:`DEPTH_MAX` folders deep and
    :data:`DIR_MAX` entries, sorted; a file or folder whose real path leaves ``root`` (a symlink out) is skipped."""
    found: list[tuple[str, Path]] = []
    if not root.is_dir():
        return found

    def visit(folder: Path, parts: list[str]) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if len(found) >= DIR_MAX:
                return
            if entry.name.startswith("."):
                continue
            path = Path(entry.path)
            if not _inside(path, root):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                if len(parts) + 1 < DEPTH_MAX:
                    visit(path, parts + [entry.name])
            elif entry.name.endswith(suffix):
                name = ":".join(parts + [entry.name[: -len(suffix)]])
                if NAME_RE.fullmatch(name):
                    found.append((name, path))

    visit(root, [])
    return found


def _skills(root: Path) -> list[tuple[str, Path, dict[str, str]]]:
    """``(name, SKILL.md, frontmatter)`` of the skill folders under ``root``."""
    out: list[tuple[str, Path, dict[str, str]]] = []
    if not root.is_dir():
        return out
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return out
    for entry in entries[:DIR_MAX]:
        path = Path(entry.path) / "SKILL.md"
        if entry.name.startswith(".") or not path.is_file() or not _inside(path, root):
            continue
        meta, _ = frontmatter(_read(path, root) or "")
        name = meta.get("name") or entry.name
        if NAME_RE.fullmatch(name):
            out.append((name, path, meta))
    return out


def _roots(kind_family: str, home: Path, workdir: str | None, env: dict | None) -> dict[str, Path]:
    env = env or {}
    roots: dict[str, Path] = {}
    if kind_family == "claude":
        base = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        roots.update({"user:commands": base / "commands", "user:skills": base / "skills"})
        if workdir:
            roots.update({"project:commands": Path(workdir) / ".claude" / "commands",
                          "project:skills": Path(workdir) / ".claude" / "skills"})
    elif kind_family == "codex":
        base = Path(env.get("CODEX_HOME") or home / ".codex")
        roots.update({"user:prompts": base / "prompts", "user:skills": base / "skills"})
        if workdir:
            roots["project:skills"] = Path(workdir) / ".codex" / "skills"
    elif kind_family == "gemini":
        roots["user:commands"] = home / ".gemini" / "commands"
        if workdir:
            roots["project:commands"] = Path(workdir) / ".gemini" / "commands"
    return roots


def _file_entries(kind_family: str, home: Path, workdir: str | None, env: dict | None) -> list[dict]:
    """The command files under the fixed roots, each with its (private) ``path`` and ``root``."""
    out: list[dict] = []
    for key, root in _roots(kind_family, home, workdir, env).items():
        scope, what = key.split(":")
        if what == "skills":
            for name, path, meta in _skills(root):
                entry = _cmd(name, "pass", meta.get("description", ""), hint=meta.get("argument-hint", ""),
                             source="skill")
                if kind_family == "codex":  # Codex has no /skill: the model picks it up from a $mention
                    entry.update(label=f"${name}", insert=f"${name} ")
                out.append({**entry, "scope": scope, "path": path, "root": root})
            continue
        if kind_family == "codex":  # ~/.codex/prompts/*.md, top level only; invoked as /prompts:<name>
            files = [(name, path) for name, path in _walk(root, ".md") if ":" not in name]
            for name, path in files:
                text = _read(path, root)
                if text is None:
                    continue
                meta, _ = frontmatter(text)
                full = f"prompts:{name}"
                out.append({**_cmd(full, "expand", meta.get("description", "") or "自定义提示词",
                                   hint=meta.get("argument-hint", ""), source="file", id=f"codex:{scope}:{full}"),
                            "scope": scope, "path": path, "root": root, "sha": _sha(text)})
            continue
        suffix = ".toml" if kind_family == "gemini" else ".md"
        for name, path in _walk(root, suffix):
            text = _read(path, root)
            if text is None:
                continue
            if kind_family == "gemini":
                try:
                    data = tomllib.loads(text)
                except tomllib.TOMLDecodeError:
                    continue
                prompt = data.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip():
                    continue
                description = data.get("description") if isinstance(data.get("description"), str) else ""
                entry = _cmd(name, "expand", description[:300] or "自定义指令", hint="[参数]", source="file",
                             id=f"gemini:{scope}:{name}")
                entry["sha"] = _sha(text)
                if "!{" in prompt or "@{" in prompt:
                    entry.update(action="unsupported", reason=SHELL_REFUSED, id=None)
                    del entry["sha"]
            else:  # Claude: passed through, the CLI expands it under its own rules
                meta, _ = frontmatter(text)
                entry = _cmd(name, "pass", meta.get("description", "") or "自定义指令",
                             hint=meta.get("argument-hint", ""), source="file")
            out.append({**entry, "scope": scope, "path": path, "root": root})
    return out


def _merge(kind_family: str, files: list[dict]) -> list[dict]:
    """The built-ins, then the files: a project file wins over a user file of the same name; a file never shadows a
    built-in, except a Claude skill (as in the CLI) that is not one of :data:`GUARDED`."""
    builtins = [dict(c) for c in BUILTINS[kind_family]]
    names = {c["name"]: i for i, c in enumerate(builtins)}
    chosen: dict[str, dict] = {}
    for entry in files:  # user roots come first in _roots: a project entry replaces it
        if entry["name"] in chosen and chosen[entry["name"]]["scope"] == "project" and entry["scope"] == "user":
            continue
        chosen[entry["name"]] = entry
    out = builtins
    for name, entry in chosen.items():
        if name in names and not entry.get("insert"):  # a Codex skill is a $mention: it shadows no /command
            if kind_family == "claude" and entry["source"] == "skill" and name not in GUARDED:
                out[names[name]] = entry
            continue
        out.append(entry)
    return out


def discover(kind: str, home: Path, workdir: str | None = None, env: dict | None = None, *,
             adapter: str = "", private: bool = False) -> list[dict]:
    """The commands of ``kind`` on this device: :data:`BUILTINS` and the command files of ``home`` and ``workdir``
    (None: no project folder, e.g. gateway mode, whose project lives on another device). ``private`` keeps each
    file entry's ``path`` (for :func:`expand`; never sent to a client)."""
    fam = family(kind, adapter)
    files = _file_entries(fam, Path(home), workdir or None, env) if fam in ("claude", "codex", "gemini") else []
    out = []
    for entry in _merge(fam, files):
        if not private:
            entry = {k: v for k, v in entry.items() if k not in ("path", "root")}
            if "scope" in entry and entry.get("source") in ("file", "skill"):
                entry["where"] = "项目" if entry["scope"] == "project" else "用户"
        out.append(entry)
    return out


def project_names(kind: str, home: Path, workdir: str, env: dict | None = None, *, adapter: str = "") -> set[str]:
    """The names only ``workdir``'s own command files and skills give (none of the account's has that name): what
    a list the CLI announced in that folder holds that another folder does not have."""
    fam = family(kind, adapter)
    if fam not in ("claude", "codex", "gemini"):
        return set()
    files = _file_entries(fam, Path(home), workdir or None, env)
    return {e["name"] for e in files if e["scope"] == "project"} - {e["name"] for e in files if e["scope"] == "user"}


# -- arguments and substitution ---------------------------------------------------------------------------------
def split_args(text: str) -> list[str]:
    """Arguments split on whitespace; ``"…"`` / ``'…'`` keep spaces (no shell rules, nothing is evaluated)."""
    out: list[str] = []
    for match in re.finditer(r'"([^"]*)"|\'([^\']*)\'|(\S+)', text or ""):
        out.append(next(g for g in match.groups() if g is not None))
    return out


_CODEX_VAR = re.compile(r"\$(\$|[1-9]|[A-Z][A-Z0-9_]*)")


def codex_substitute(template: str, args: str) -> str:
    """A Codex custom prompt: ``$1``..``$9`` (positional), ``$ARGUMENTS`` (all positional), ``$KEY`` (from ``KEY=value``
    arguments; an unknown one stays as written) and ``$$`` (a literal ``$``), in one pass: argument text is never
    scanned again."""
    named: dict[str, str] = {}
    positional: list[str] = []
    for token in split_args(args):
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=(.*)", token, re.S)
        if match:
            named[match.group(1)] = match.group(2)
        else:
            positional.append(token)

    def value(match: re.Match) -> str:
        key = match.group(1)
        if key == "$":
            return "$"
        if key.isdigit():
            index = int(key) - 1
            return positional[index] if index < len(positional) else ""
        if key == "ARGUMENTS":
            return " ".join(positional)
        return named.get(key, match.group(0))

    return _CODEX_VAR.sub(value, template)


def gemini_substitute(template: str, args: str, invocation: str) -> str:
    """A Gemini ``.toml`` command: ``{{args}}`` is the argument text; without it, the whole command as typed follows
    after a blank line (Gemini CLI's rule). ``!{…}`` / ``@{…}`` never get here (:data:`SHELL_REFUSED`)."""
    if "{{args}}" in template:
        return template.replace("{{args}}", args)
    return f"{template.rstrip()}\n\n{invocation}" if args.strip() else template


class CommandError(ValueError):
    def __init__(self, message: str, code: str = "bad_command"):
        super().__init__(message)
        self.code = code


def expand(kind: str, command: Any, home: Path, workdir: str | None = None, env: dict | None = None, *,
           adapter: str = "") -> dict:
    """``command = {id, args, sha?}`` → ``{name, text, scope, shown, sha?}``: the template the handle names in a
    fresh discovery, read again under its root, arguments substituted. Anything else (a path, a template, an unknown
    or non-expand handle) is refused with :class:`CommandError`; so is a ``sha`` (the content hash the client
    listed or previewed) that the file no longer has (``command_changed``)."""
    if not isinstance(command, dict) or not isinstance(command.get("id"), str):
        raise CommandError("指令格式不对")
    handle = command["id"]
    args = command.get("args") if isinstance(command.get("args"), str) else ""
    if len(args) > EXPANDED_MAX:
        raise CommandError("指令参数太长了", "too_long")
    fam = family(kind, adapter)
    entry = next((c for c in discover(kind, home, workdir, env, adapter=adapter, private=True)
                  if c.get("id") == handle and c.get("action") == "expand"), None)
    if entry is None:
        raise CommandError("找不到这个指令（文件可能已被删除或改名）", "unknown_command")
    shown = f"/{entry['name']}" + (f" {args.strip()}" if args.strip() else "")
    if handle == "codex:builtin:init":
        text = _read(CODEX_INIT) or ""
        if args.strip():
            text = f"{text.rstrip()}\n\n{args.strip()}"
    else:
        path, root = entry.get("path"), entry.get("root")
        if not isinstance(path, Path) or not isinstance(root, Path) or not _inside(path, root):
            raise CommandError("这个指令文件不在指令目录里", "unknown_command")
        raw = _read(path, root)
        if raw is None:
            raise CommandError("读不到这个指令文件（或者它超过 64 KiB）", "unknown_command")
        sha = _sha(raw)
        if isinstance(command.get("sha"), str) and command["sha"] and command["sha"] != sha:
            raise CommandError(f"/{entry['name']} 的指令文件在预览之后改过了：请重新发送，确认新的内容", "command_changed")
        if fam == "gemini":
            try:
                template = tomllib.loads(raw).get("prompt")
            except tomllib.TOMLDecodeError:
                template = None
            if not isinstance(template, str) or "!{" in template or "@{" in template:
                raise CommandError(SHELL_REFUSED if isinstance(template, str) else "指令文件格式不对", "unsupported")
            text = gemini_substitute(template, args, shown)
        else:
            _, body = frontmatter(raw)
            text = codex_substitute(body.strip("\n"), args)
    if not text.strip():
        raise CommandError("展开后是空的", "empty")
    if len(text.encode("utf-8")) > EXPANDED_MAX:
        raise CommandError("展开后的内容超过 100 KiB", "too_long")
    out = {"name": entry["name"], "text": text, "scope": entry.get("scope"), "shown": shown}
    if handle != "codex:builtin:init":
        out["sha"] = sha
    return out


__all__ = ["BUILTINS", "CommandError", "codex_substitute", "discover", "expand", "family", "frontmatter",
           "gemini_substitute", "project_names", "split_args"]
