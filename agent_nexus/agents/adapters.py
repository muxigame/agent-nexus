"""Turn each agent CLI's output into the unified events of docs/agent-chat.md §4.

The adapters are *sans-IO*: :class:`~agent_nexus.agents.runner.Runs` owns the processes and hands every stdout
line to :meth:`Adapter.feed`; an adapter answers with events and queues what must be written to the process's
stdin in :attr:`Adapter.outbox`. That keeps the protocol logic testable line by line and the process handling
(run-as account, Windows shims, kill trees) in one place.

* ``claude-stream`` -- one long-lived ``claude -p --input-format stream-json`` process; user turns go to stdin.
* ``codex-exec``    -- one ``codex exec --json`` process per turn, later turns ``exec resume <id>``.
* ``acp``           -- an Agent Client Protocol (JSON-RPC 2.0 over stdio) client for dsh / gemini (§12).
* ``text`` / ``jsonl`` -- one process per turn; stdout lines become assistant text (JSON lines read leniently).

Every parser is lenient: unknown event types and missing fields are ignored, never fatal.
"""
from __future__ import annotations

import difflib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import attachments, model_catalog, registry, sessions
from .registry import AgentDef

TOOL_OUTPUT_MAX = 8000
COMMAND_OUTPUT_MAX = 32000  # a slash command's own output (§20)
#: Gemini CLI's ACP commands before it announces them; those that hand the model a prompt (their output is a reply)
ACP_GEMINI_COMMANDS = ("memory", "extensions", "init", "restore", "about", "help")
ACP_MODEL_COMMANDS = {"init"}
INPUT_MAX = 4000
DIFF_MAX = 20000
APPROVAL_TOOL = "mcp__anx__approve"


#: Gemini CLI model aliases that name a tier, not a model id (``gemini -m pro``)
GEMINI_ALIASES = ("pro", "flash", "flash-lite")


@dataclass
class AdapterOptions:
    binary: str
    workdir: str
    permission: str = "ask"
    system_prompt: str = ""
    resume_id: str = ""
    #: claude: the path of the per-run ``--mcp-config`` file (anx's approval server in ``ask``; the 本机 MCP as
    #: ``agent-nexus`` when the run attaches it by flags, ``extra["mcp_attach"]``)
    mcp_config: str = ""
    #: The launcher is a ``.cmd``/``.bat`` shim that could not be resolved to the program behind it: every
    #: argument goes through cmd.exe, so free text (prompts, the system prompt) must avoid the command line.
    batch: bool = False
    #: claude: ask for token deltas (``--include-partial-messages``); dropped again if the CLI is too old
    partial: bool = True
    extra: dict[str, Any] = field(default_factory=dict)
    #: codex: ``(session_id) -> {used, limit, model, turn} | None`` from the thread's rollout (§16.3); set by the
    #: runner, which knows the run-as HOME and environment
    context_lookup: Callable[[str], dict | None] | None = None
    #: The model the console asked for ("" = the CLI's own default; checked with registry.MODEL_RE), §16.7
    model: str = ""
    #: The reasoning effort (思考强度) the console asked for ("" = the CLI's / model's default; registry.EFFORT_RE)
    effort: str = ""
    #: The version of the binary in use (``codex --version``), for the explanation of a model it does not know
    cli_version: str = ""
    #: The session's folder (``~/.agent-nexus/chats/<key>``, §8; attachments in its ``.anx/attachments/``, §18):
    #: claude gets ``--add-dir``
    tmpdir: str = ""
    #: ACP: a resume in another folder was asked for (§19): a refused session/load fails the run instead of
    #: quietly starting a new session there
    strict_resume: bool = False


def trunc(text: Any, limit: int) -> str:
    text = text if isinstance(text, str) else ("" if text is None else str(text))
    return text if len(text) <= limit else text[:limit] + f"\n…（已截断，共 {len(text)} 个字符）"


def text_of(content: Any) -> str:
    """The text in a content value: a string, ``{type: text, text}``, or a list of those."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "content" in content:
            return text_of(content["content"])
        return ""
    if isinstance(content, list):
        return "".join(text_of(item) for item in content)
    return ""


def _small(value: Any) -> Any:
    """A tool input as an event carries it: big strings cut, the shape kept."""
    try:
        raw = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)[:INPUT_MAX]
    if len(raw) <= INPUT_MAX:
        return value
    if isinstance(value, dict):
        return {key: (trunc(item, 1000) if isinstance(item, str) else item) for key, item in value.items()}
    return trunc(raw, INPUT_MAX)


def tool_title(name: str, data: Any) -> str:
    """One line saying what a tool call does: the command, the file, the pattern..."""
    if isinstance(data, dict):
        for key in ("command", "cmd", "file_path", "path", "notebook_path", "pattern", "url", "query",
                    "description", "prompt", "title"):
            value = data.get(key)
            if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
                value = " ".join(value)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:200]
    return name or ""


def gateway_file_changes(name: str, args: Any, *, output: Any = "", failed: bool = False, bare: bool = False,
                         device: str | None = None) -> list[dict]:
    """``file_change`` events of a finished Agent Nexus file-edit call (edit_file / file_write / patch_file, direct
    or through tooluse; docs/agent-chat.md §4): ``remote: true`` and the ``device`` when the call names one."""
    return sessions.gateway_file_changes(name, args, output=output, failed=failed, bare=bare, device=device,
                                         diff_max=DIFF_MAX)


def unified_diff(path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile=f"a/{path}", tofile=f"b/{path}", n=2)
    return trunc("".join(lines), DIFF_MAX)


def _json(line: str) -> Any:
    line = line.strip()
    if not line or line[0] not in "{[":
        return None
    try:
        return json.loads(line)
    except ValueError:
        return None


def _dumps(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def _usage(raw: Any, cost: Any = None) -> dict:
    raw = raw if isinstance(raw, dict) else {}

    def num(*keys: str) -> int:
        total = 0
        for key in keys:
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total += int(value)
        return total

    usage = {"input": num("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "inputTokens"),
             "output": num("output_tokens", "outputTokens")}
    cached = num("cached_input_tokens", "cache_read_input_tokens")
    if cached:
        usage["cached"] = cached
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        usage["cost_usd"] = round(float(cost), 6)
    return usage


def _turn_has_tokens(turn: dict | None) -> bool:
    return bool(turn) and any(turn.get(key) for key in ("input", "output", "cached"))


def _context_event(used: int | None, limit: int | None, model: Any, turn: dict | None) -> list[dict]:
    """One §16.3 ``usage`` event, or none when there is nothing to show."""
    if not used and not limit and not _turn_has_tokens(turn):
        return []
    turn = {key: value for key, value in (turn or {}).items() if key in ("input", "output", "cached", "cost_usd")}
    return [sessions.usage_event(used or None, limit, model, turn or None)]


class Adapter:
    """The common surface. ``persistent`` adapters keep one process for the whole run; the others start a
    process per turn (:meth:`argv` with the turn's prompt, plus :meth:`turn_stdin`)."""
    name = "text"
    persistent = False
    #: approvals arrive in-band (ACP) or through the approval MCP server (claude ``ask``)
    in_band_stop = False
    #: the adapter delivers a turn's attachments (``turn_files``, §18) itself; otherwise the runner names their
    #: paths in the message text
    takes_files = False
    #: images up to this size are read for the adapter (``data``, base64) before the turn; 0: none
    inline_image_max = 0

    def __init__(self, d: AgentDef, opts: AdapterOptions):
        self.d, self.opts = d, opts
        self.session_id: str | None = opts.resume_id or None
        self.outbox: list[bytes] = []
        self.turn_active = False
        self.stopping = False
        self.ready = True
        self.saw_output = False
        self.turns = 0
        self.notices: list[str] = []
        #: the attachments of the turn being begun (``[{path, name, size, mime, data?}]``), set by the runner
        self.turn_files: list[dict] = []
        self._prefix_pending = bool(opts.system_prompt) and not self._system_prompt_in_argv()

    # -- system prompt
    def _system_prompt_in_argv(self) -> bool:
        """Whether the system prompt travels as arguments (else it is prefixed to the first message)."""
        return bool(self.d.system_prompt_args) and not self.opts.batch

    def _with_prefix(self, prompt: str) -> str:
        if not self._prefix_pending:
            return prompt
        self._prefix_pending = False
        return f"{self.opts.system_prompt}\n\n---\n\n{prompt}"

    def _values(self, prompt: str | None = None) -> dict[str, Any]:
        attach = self.opts.extra.get("mcp_attach") if isinstance(self.opts.extra.get("mcp_attach"), dict) else {}
        values: dict[str, Any] = {"workdir": self.opts.workdir, "resume_id": self.session_id or "",
                                  "prompt": prompt or "", "approval_tool": APPROVAL_TOOL,
                                  # custom CLIs (agents.custom): the 本机 MCP's URL, e.g. --mcp {mcp_url}
                                  "mcp_url": str(self.opts.extra.get("mcp_url") or attach.get("url") or ""),
                                  "model": self.opts.model or "", "effort": self.opts.effort or ""}
        if self._system_prompt_in_argv():
            values["system_prompt"] = self.opts.system_prompt
        return values

    # -- the process
    def argv(self, prompt: str | None = None) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def turn_stdin(self) -> bytes | None:
        """What a per-turn process gets on stdin (None: stdin is closed at once)."""
        return None

    def start(self) -> list[dict]:
        """Right after the process started."""
        return []

    def begin_turn(self, prompt: str) -> list[dict]:
        """A persistent adapter's next turn (queues stdin); per-turn adapters are begun by :meth:`argv`."""
        raise NotImplementedError  # pragma: no cover

    def set_model(self, model: str, live: bool = False) -> list[dict]:
        """Use ``model`` ("" = the CLI's default) from the next turn on (``live``: a process is running). The
        default: a per-turn process takes it in its next argv; a CLI that cannot choose one says so. Returns the
        run's events: a ``model`` event only once the switch is final (an adapter that has to ask the CLI emits it
        from the CLI's answer)."""
        if model and not self.d.model_args:
            return [{"type": "error", "level": "notice", "text": f"{self.d.label} 的这种运行方式不能选择模型，沿用默认模型"}]
        self.opts.model = model
        return [{"type": "model", "model": model or None}]

    def set_effort(self, effort: str, live: bool = False) -> list[dict]:
        """Use the reasoning effort ``effort`` ("" = the default) from the next turn on: a per-turn process takes it
        in its next argv. A ``{type: effort}`` event says the switch is final."""
        if effort and not self.d.effort_args:
            return [{"type": "error", "level": "notice", "text": f"{self.d.label} 不能选择思考强度，沿用默认"}]
        self.opts.effort = effort
        return [{"type": "effort", "effort": effort or None}]

    def feed(self, line: str) -> list[dict]:
        return []

    def feed_err(self, line: str) -> list[dict]:
        return []

    def stop(self) -> list[dict]:
        """Interrupt the turn in-band when the protocol can (queues stdin); the runner kills otherwise."""
        self.stopping = True
        return []

    def answer(self, approval_id: str, allow: bool, remember: bool, *, strict: bool = False,
               any_allow: bool = False) -> list[dict] | None:
        """An in-band approval's answer (queues stdin); None when this adapter does not hold ``approval_id``.
        ``strict`` (an automatic approval: a project's, docs/projects.md §8.2, or full trust's, docs/agent-chat.md §5):
        only an answer that really allows -- never a fallback to some other option; None (nothing answered) when
        there is none. ``any_allow``: full trust's, which may also pick an "allow always" option."""
        return None

    def auto_allowable(self, approval_id: str, *, any_allow: bool = False) -> bool:
        """Whether the pending in-band request ``approval_id`` is a permission request an "allow once" answers
        (the project's automatic approval, docs/projects.md §8.2), or with ``any_allow`` any allow option (full
        trust, docs/agent-chat.md §5)."""
        return False

    def pending_approvals(self) -> list[str]:
        return []

    def exited(self, code: int | None, stderr_tail: str) -> list[dict]:
        """The process ended; closes the turn it was running."""
        if not self.turn_active:
            return []
        self.turn_active = False
        if self.stopping:
            self.stopping = False
            return [{"type": "status", "state": "stopped", "session_id": self.session_id}]
        if code == 0:
            return [{"type": "status", "state": "done", "session_id": self.session_id}]
        return [{"type": "error", "text": _exit_text(self.d.label, code, stderr_tail)},
                {"type": "status", "state": "failed", "session_id": self.session_id}]

    def retry_without(self, stderr_tail: str) -> bool:
        """Whether the process died for want of an optional flag (then it is started again without it)."""
        return False

    def writer_conflict(self, stderr_tail: str) -> bool:
        """A per-turn process that ended because another process holds the session's writer lock (Codex)."""
        return False

    def reset_process(self) -> None:
        """The runner ended the process on purpose (idle close, fallback, shutdown): its exit is not fed to
        :meth:`exited`, so forget whatever belonged to that process. The session id stays (it is resumed)."""

    def replay(self) -> list[bytes]:
        """What to write again after such a restart."""
        return []


def _observe_claude_init(obj: dict, callback: Any, attach: Any) -> None:
    """``system/init`` lists the servers and tools Claude Code really loaded. claude.ai account connectors that are
    Agent Nexus are reported to ``callback`` (mcp_probe's passive, authoritative detection): one named like Agent
    Nexus counts whatever its status (failed / pending / needs-auth: the gateway may just be down), as does one
    offering both ``device_list`` and ``use_device``. "None" is reported only when every claude.ai connector is
    connected; otherwise the cached answer is left alone. Config entries are read from the file anyway."""
    if callback is None or not isinstance(obj.get("tools"), list) or not isinstance(obj.get("mcp_servers"), list):
        return
    from .mcp_probe import claude_prefix, fold
    tools = [t for t in obj["tools"] if isinstance(t, str)]
    servers = {t[:-len("device_list")] for t in tools if t.startswith("mcp__") and t.endswith("__device_list")}
    servers = {prefix for prefix in servers if prefix + "use_device" in tools}
    listed = [item for item in obj["mcp_servers"] if isinstance(item, dict) and item.get("name")]
    account = [item for item in listed if str(item["name"]).startswith("claude.ai ")]
    found: list[dict] = []
    for item in account:
        name = str(item["name"])
        if "agentnexus" in fold(name[len("claude.ai "):]):
            found.append({"name": name, "prefix": claude_prefix(name)})
    names = [str(item["name"]) for item in listed]
    for prefix in sorted(servers):
        normal = prefix[len("mcp__"):-2]
        if not normal.startswith("claude_ai_") or any(f["prefix"] == prefix for f in found):
            continue
        name = next((n for n in names if claude_prefix(n) == prefix), "claude.ai " + normal[len("claude_ai_"):])
        found.append({"name": name, "prefix": prefix})
    if not found and any(str(item.get("status") or "") != "connected" for item in account):
        return  # a connector that did not load may be the Agent Nexus one: not a "none"
    version = obj.get("claude_code_version") if isinstance(obj.get("claude_code_version"), str) else None
    try:
        callback(found, version)
    except TypeError:
        callback(found)
    except Exception:  # noqa: BLE001, S110 - observation only
        pass


def _exit_text(label: str, code: int | None, stderr_tail: str) -> str:
    tail = stderr_tail.strip()
    head = f"{label} 意外退出" + (f"（退出码 {code}）" if code is not None else "")
    return f"{head}：\n{trunc(tail, 2000)}" if tail else head


# ---------------------------------------------------------------------------------------------- claude-stream

class ClaudeStream(Adapter):
    """``claude -p --output-format stream-json --verbose --input-format stream-json``: one process, turns on stdin.

    Output lines: ``system/init`` (session id), ``stream_event`` (token deltas with
    ``--include-partial-messages``), ``assistant`` (content blocks text / thinking / tool_use), ``user``
    (tool_result), ``result`` (end of turn, usage and cost), ``control_request`` / ``control_response``."""
    name = "claude-stream"
    persistent = True
    in_band_stop = True
    takes_files = True
    inline_image_max = attachments.CLAUDE_IMAGE_MAX

    def __init__(self, d: AgentDef, opts: AdapterOptions):
        super().__init__(d, opts)
        self.tools: dict[str, dict] = {}
        self._streamed: dict[str, str] = {}  # block id -> text sent as deltas
        self._block_ids: dict[int, str] = {}
        self._message_id = ""
        self._last_user: bytes | None = None
        self.forked_from: str | None = None
        self._approvals: dict[str, dict] = {}  # can_use_tool control requests (stdio permission prompts)
        self._interrupt_n = 0
        self.model: str | None = None
        self._context_used: int | None = None  # the last main-chain assistant message's usage (§16.3)

    def argv(self, prompt: str | None = None) -> list[str]:
        template = "resume_command" if self.session_id and self.d.resume_command else "command"
        values = self._values()
        argv = registry.command_argv(self.d, self.opts.binary, permission=self.opts.permission, values=values,
                                     template=template)
        if self.opts.mcp_config:  # merged with the user's own servers (never --strict-mcp-config)
            argv += ["--mcp-config", self.opts.mcp_config]
        elif self.opts.permission == "ask":  # no approval server: plain -p mode refuses what would need a prompt
            argv = _drop_flag(argv, "--permission-prompt-tool")
        allowed = [str(t) for t in self.opts.extra.get("mcp_allow") or [] if re.fullmatch(r"[A-Za-z0-9_.-]+", str(t))]
        if allowed and self.opts.permission != "full":
            # the Agent Nexus connector's tools without a prompt (-p mode refuses what it would ask about)
            argv += ["--allowedTools", ",".join(allowed)]
        if self.opts.partial and "--include-partial-messages" not in argv:
            argv.append("--include-partial-messages")
        if self.opts.tmpdir:
            # its temp folder and the attachments in it (§18): -p mode refuses reads outside the work folder
            # otherwise. The "=" form: --add-dir takes several values.
            argv.append(f"--add-dir={self.opts.tmpdir}")
        return argv

    def begin_turn(self, prompt: str) -> list[dict]:
        self.turn_active, self.stopping = True, False
        self.turns += 1
        self._streamed.clear()
        files = self.turn_files or []
        images = [f for f in files if f.get("data") and attachments.is_inline_image(f.get("name") or "")]
        text = attachments.name_files(self._with_prefix(prompt), [f for f in files if f not in images])
        content: list[dict] = [{"type": "text", "text": text}]
        content += [{"type": "image", "source": {"type": "base64", "media_type": f.get("mime") or "image/png",
                                                 "data": f["data"]}} for f in images]
        message = {"type": "user", "message": {"role": "user", "content": content}}
        if self.session_id:
            message["session_id"] = self.session_id
        data = _dumps(message)
        self._last_user = data
        self.outbox.append(data)
        return []

    def stop(self) -> list[dict]:
        self.stopping = True
        if self.turn_active:
            self._interrupt_n += 1
            self.outbox.append(_dumps({"type": "control_request", "request_id": f"anx_interrupt_{self._interrupt_n}",
                                       "request": {"subtype": "interrupt"}}))
        events = []
        for approval_id in list(self._approvals):
            events += self._settle(approval_id, False, False, "已停止")
        return events

    def set_model(self, model: str, live: bool = False) -> list[dict]:
        """A live process switches with the ``set_model`` control request (the next turn uses it); a process
        started later gets ``--model`` in its argv. A live switch is announced from Claude's answer
        (:meth:`_control_response`); a refused one goes back to the model the run had."""
        if not live:
            self.opts.model = model
            return [{"type": "model", "model": model or None}]
        self._model_prev = self.opts.model
        self.opts.model = model
        self._interrupt_n += 1
        self.outbox.append(_dumps({"type": "control_request", "request_id": f"anx_model_{self._interrupt_n}",
                                   "request": {"subtype": "set_model", "model": model or "default"}}))
        return []

    def set_effort(self, effort: str, live: bool = False) -> list[dict]:
        """``--effort`` is read once at start: a live process keeps its level (stream-json has no switch for it that
        does not write the user's settings), the next start of the CLI (a resumed session) uses the new one."""
        events = super().set_effort(effort, live)
        if live and events and events[0].get("type") == "effort":
            events.append({"type": "error", "level": "notice",
                           "text": "Claude Code 的思考强度在启动时设定：这次对话的 CLI 重新启动后（例如稍后续接这个会话）才生效"})
        return events

    def retry_without(self, stderr_tail: str) -> bool:
        if self.opts.partial and not self.saw_output and "include-partial-messages" in stderr_tail:
            self.opts.partial = False
            return True
        return False

    def replay(self) -> list[bytes]:
        return [self._last_user] if self._last_user and self.turn_active else []

    # -- output
    def feed(self, line: str) -> list[dict]:
        obj = _json(line)
        if not isinstance(obj, dict):
            return []
        self.saw_output = True
        kind = obj.get("type")
        events: list[dict] = []
        if isinstance(obj.get("session_id"), str) and obj["session_id"] and obj["session_id"] != self.session_id:
            # A changed session id alone (e.g. /clear) is not a fork. Only follow an explicit,
            # top-level init link back to the actual session this run was using. Hub persists it.
            link = obj.get("forkedFrom")
            self.forked_from = (self.session_id if kind == "system" and obj.get("subtype") == "init"
                                and not obj.get("parent_tool_use_id") and isinstance(link, dict)
                                and link.get("sessionId") == self.session_id else None)
            self.session_id = obj["session_id"]
            events.append({"type": "status", "state": "running" if self.turn_active else "idle",
                           "session_id": self.session_id,
                           **({"forked_from": self.forked_from} if self.forked_from else {})})
        if kind == "system":
            if obj.get("subtype") == "init":
                _observe_claude_init(obj, self.opts.extra.get("on_mcp"), self.opts.extra.get("mcp_attach"))
            if obj.get("subtype") == "init" and isinstance(obj.get("model"), str) and obj["model"]:
                self.model = obj["model"]
            if obj.get("subtype") == "init" and not events:
                events.append({"type": "status", "state": "running" if self.turn_active else "idle",
                               "session_id": self.session_id, "model": obj.get("model")})
            if obj.get("subtype") == "init":
                events += self._commands(obj)
            return events + self._compact(obj)
        if kind == "conversation_reset":  # /clear: a new conversation in the same process (§20)
            self.forked_from = None
            new_id = obj.get("new_conversation_id") or obj.get("session_id")
            if isinstance(new_id, str) and new_id and new_id != self.session_id:
                self.session_id = new_id
                events.append({"type": "status", "state": "running" if self.turn_active else "idle",
                               "session_id": new_id})
            self._context_used = None
            return events + [{"type": "divider", "text": "上下文已清空"}]
        if kind == "stream_event":
            return events + self._stream_event(obj.get("event"))
        if kind == "assistant":
            message = obj.get("message")
            if isinstance(message, dict) and message.get("model") == "<synthetic>" and not obj.get("parent_tool_use_id"):
                # the CLI's own reply (a slash command's output, a local notice): no model turn, no usage (§20)
                text = text_of(message.get("content"))
                if text:
                    self._last_text = text
                return events + ([{"type": "command_output", "text": trunc(text, COMMAND_OUTPUT_MAX)}] if text else [])
            if not obj.get("parent_tool_use_id"):  # a subagent's messages are not this context
                self._note_context(message)
            return events + self._assistant(message)
        if kind == "user":
            return events + self._user(obj.get("message"))
        if kind == "result":
            return events + self._result(obj)
        if kind == "control_request":
            return events + self._control_request(obj)
        if kind == "control_response":
            return events + self._control_response(obj)
        return events

    def _commands(self, obj: dict) -> list[dict]:
        """The slash commands ``system/init`` names (§20): a ``commands`` event when the list changed (init comes
        again before every turn)."""
        names = [str(n).lstrip("/") for n in obj.get("slash_commands") or [] if isinstance(n, str) and n.strip()]
        if not isinstance(obj.get("slash_commands"), list):
            return []
        skills = [str(n) for n in obj.get("skills") or [] if isinstance(n, str)] \
            if isinstance(obj.get("skills"), list) else None
        key = (tuple(names[:500]), tuple(skills or ()))
        if key == getattr(self, "_commands_seen", None):
            return []
        self._commands_seen = key
        event: dict = {"type": "commands", "source": "cli", "names": names[:500]}
        if skills:
            event["skills"] = skills[:500]
        return [event]

    def _compact(self, obj: dict) -> list[dict]:
        """``/compact`` (or the CLI's own compaction): running, then done with the size it had (§20)."""
        if obj.get("subtype") == "status" and obj.get("status") == "compacting":
            return [{"type": "compact", "state": "running"}]
        if obj.get("subtype") == "compact_boundary":
            self._context_used = None
            meta = obj.get("compact_metadata") if isinstance(obj.get("compact_metadata"), dict) else {}
            return [{"type": "compact", "state": "done", "pre_tokens": sessions._int(meta.get("pre_tokens")) or None,
                     "trigger": meta.get("trigger") if isinstance(meta.get("trigger"), str) else None}]
        return []

    def _control_response(self, obj: dict) -> list[dict]:
        """A ``set_model`` answer: the switch (now final), or the refusal (the run keeps its model). An
        interrupt's answer is not shown."""
        response = obj.get("response") if isinstance(obj.get("response"), dict) else {}
        if not str(response.get("request_id") or "").startswith("anx_model_"):
            return []
        if response.get("subtype") == "error":
            asked = self.opts.model or "默认模型"
            self.opts.model = getattr(self, "_model_prev", "") or ""
            return [{"type": "error", "level": "warn",
                     "text": f"Claude Code 没有换成模型 {asked}：{trunc(response.get('error') or '', 300)}，沿用当前模型"}]
        return [{"type": "model", "model": self.opts.model or None}]

    def _stream_event(self, event: Any) -> list[dict]:
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            self._message_id = str(message.get("id") or "")
            self._block_ids.clear()
            return []
        if kind == "content_block_start":
            index = event.get("index") if isinstance(event.get("index"), int) else 0
            self._block_ids[index] = f"{self._message_id}:{index}"
            return []
        if kind != "content_block_delta" or not isinstance(event.get("delta"), dict):
            return []
        delta = event["delta"]
        index = event.get("index") if isinstance(event.get("index"), int) else 0
        block_id = self._block_ids.get(index) or f"{self._message_id}:{index}"
        if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
            self._streamed[block_id] = self._streamed.get(block_id, "") + delta["text"]
            return [{"type": "message", "role": "assistant", "text": delta["text"], "delta": True, "id": block_id}]
        if delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str) and delta["thinking"]:
            self._streamed[block_id] = self._streamed.get(block_id, "") + delta["thinking"]
            return [{"type": "thinking", "text": delta["thinking"], "delta": True, "id": block_id}]
        return []

    def _assistant(self, message: Any) -> list[dict]:
        if not isinstance(message, dict):
            return []
        message_id = str(message.get("id") or self._message_id or "")
        content = message.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        events: list[dict] = []
        for position, block in enumerate(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            block_id = self._find_block(message_id, kind, block, position)
            if kind == "text":
                text = block.get("text") if isinstance(block.get("text"), str) else ""
                if text:
                    self._last_text = text
                if text and self._streamed.get(block_id) != text:
                    events.append({"type": "message", "role": "assistant", "text": text, "id": block_id})
            elif kind == "thinking":
                text = block.get("thinking") if isinstance(block.get("thinking"), str) else ""
                if text and self._streamed.get(block_id) != text:
                    events.append({"type": "thinking", "text": text, "id": block_id})
            elif kind in ("tool_use", "server_tool_use"):
                tool_id = str(block.get("id") or block_id)
                name = str(block.get("name") or "")
                data = block.get("input") if isinstance(block.get("input"), dict) else {}
                self.tools[tool_id] = {"name": name, "input": data}
                events.append({"type": "tool", "id": tool_id, "name": name, "title": tool_title(name, data),
                               "input": _small(data), "status": "running"})
        return events

    def _note_context(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        if isinstance(message.get("model"), str) and message["model"] and message["model"] != "<synthetic>":
            self.model = message["model"]
        used = sessions.claude_context_used(message.get("usage"))
        if used:
            self._context_used = used

    def _context(self, obj: dict, turn: dict) -> list[dict]:
        """The turn's ``usage`` event: the window from ``result.modelUsage[<model>].contextWindow``."""
        model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
        entries = {str(name): entry for name, entry in model_usage.items() if isinstance(entry, dict)}
        model, entry = self.model, None
        if model:
            base = model.split("[")[0]
            entry = entries.get(model) or next((e for name, e in entries.items() if name.split("[")[0] == base), None)
        if entry is None and entries:  # the model that did most of the work
            name = max(entries, key=lambda key: sum(sessions._int(entries[key].get(k)) for k in (
                "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")))
            entry, model = entries[name], model or name
        entry = entry or {}
        limit = sessions._int(entry.get("contextWindow")) or sessions.context_window(model, self._context_used)
        return _context_event(self._context_used, limit, model, turn)

    def _find_block(self, message_id: str, kind: Any, block: dict, position: int) -> str:
        """The id the deltas of this block used. Partial assistant messages carry one block each, so the
        block's position in the message is not its index: match on the streamed text instead."""
        text = block.get("text") if kind == "text" else block.get("thinking") if kind == "thinking" else None
        if isinstance(text, str):
            for block_id, streamed in self._streamed.items():
                if block_id.startswith(f"{message_id}:") and streamed == text:
                    return block_id
        return f"{message_id}:{position}"

    def _user(self, message: Any) -> list[dict]:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            return []
        events: list[dict] = []
        for block in message["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_id = str(block.get("tool_use_id") or "")
            error = bool(block.get("is_error"))
            output = text_of(block.get("content"))
            event = {"type": "tool", "id": tool_id, "status": "error" if error else "ok",
                     "output": trunc(output, TOOL_OUTPUT_MAX)}
            images = sessions.tool_images(block.get("content"))
            if images:
                event["images"] = images
            events.append(event)
            tool = self.tools.pop(tool_id, None)
            if tool and not error:
                events += _claude_file_change(tool["name"], tool["input"])
                events += gateway_file_changes(tool["name"], tool["input"], output=output)
        return events

    def _result(self, obj: dict) -> list[dict]:
        usage = _usage(obj.get("usage"), obj.get("total_cost_usd", obj.get("cost_usd")))
        events: list[dict] = self._context(obj, usage)
        was_stopping = self.stopping
        self.turn_active, self.stopping = False, False
        if was_stopping:
            return events + [{"type": "status", "state": "stopped", "session_id": self.session_id, "usage": usage}]
        if obj.get("is_error") or (isinstance(obj.get("subtype"), str) and obj["subtype"].startswith("error")):
            text = obj.get("result") if isinstance(obj.get("result"), str) else ""
            reason = {"error_max_turns": "达到了最大轮数", "error_during_execution": "执行中出错"}.get(
                str(obj.get("subtype")), "")
            if text and text == getattr(self, "_last_text", None):
                # the CLI already said it as a reply (seen with "Not logged in · Please run /login"): no echo,
                # a pointer to what to do instead
                text = f"{self.d.label} 这一轮没有完成，原因见上一条" + (
                    "；它还没登录，先点「在终端登录」登录后再发" if "log" in text.lower() else "")
            events.append({"type": "error", "text": text or reason or f"{self.d.label} 这一轮没有成功完成"})
            events.append({"type": "status", "state": "failed", "session_id": self.session_id, "usage": usage})
            return events
        return events + [{"type": "status", "state": "done", "session_id": self.session_id, "usage": usage}]

    # -- stdio permission prompts (``--permission-prompt-tool stdio``); harmless when they never come
    def _control_request(self, obj: dict) -> list[dict]:
        request = obj.get("request") if isinstance(obj.get("request"), dict) else {}
        request_id = str(obj.get("request_id") or "")
        if request.get("subtype") != "can_use_tool" or not request_id:
            if request_id:
                self.outbox.append(_dumps({"type": "control_response", "response": {
                    "subtype": "error", "request_id": request_id, "error": "not supported"}}))
            return []
        approval_id = f"cr_{request_id}"
        name = str(request.get("tool_name") or "")
        data = request.get("input") if isinstance(request.get("input"), dict) else {}
        self._approvals[approval_id] = {"request_id": request_id, "input": data}
        return [{"type": "approval", "id": approval_id, "tool": name, "summary": tool_title(name, data),
                 "input": _small(data), "state": "pending"}]

    def answer(self, approval_id: str, allow: bool, remember: bool, *, strict: bool = False,
               any_allow: bool = False) -> list[dict] | None:
        if approval_id not in self._approvals:
            return None
        return self._settle(approval_id, allow, remember, "")

    def auto_allowable(self, approval_id: str, *, any_allow: bool = False) -> bool:
        return approval_id in self._approvals

    def _settle(self, approval_id: str, allow: bool, remember: bool, reason: str) -> list[dict]:
        entry = self._approvals.pop(approval_id)
        decision = {"behavior": "allow", "updatedInput": entry["input"]} if allow else \
            {"behavior": "deny", "message": reason or "用户拒绝了这个操作"}
        self.outbox.append(_dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": entry["request_id"], "response": decision}}))
        return [{"type": "approval", "id": approval_id, "state": "allowed" if allow else "denied",
                 "remembered": remember}]

    def pending_approvals(self) -> list[str]:
        return list(self._approvals)

    def reset_process(self) -> None:
        self._approvals.clear()
        self.tools.clear()
        self._streamed.clear()
        self._block_ids.clear()

    def exited(self, code: int | None, stderr_tail: str) -> list[dict]:
        events = super().exited(code, stderr_tail)
        self._approvals.clear()
        return events


def _drop_flag(argv: list[str], flag: str) -> list[str]:
    out, skip = [], False
    for item in argv:
        if skip:
            skip = False
            continue
        if item == flag:
            skip = True
            continue
        out.append(item)
    return out


def _claude_file_change(name: str, data: dict) -> list[dict]:
    path = data.get("file_path") or data.get("notebook_path") or data.get("path")
    if not isinstance(path, str) or not path:
        return []
    if name == "Write":
        content = data.get("content") if isinstance(data.get("content"), str) else ""
        return [{"type": "file_change", "path": path, "kind": "add", "diff": unified_diff(path, "", content)}]
    if name == "Edit":
        old = data.get("old_string") if isinstance(data.get("old_string"), str) else ""
        new = data.get("new_string") if isinstance(data.get("new_string"), str) else ""
        return [{"type": "file_change", "path": path, "kind": "edit", "diff": unified_diff(path, old, new)}]
    if name == "MultiEdit" and isinstance(data.get("edits"), list):
        parts = [unified_diff(path, str(edit.get("old_string") or ""), str(edit.get("new_string") or ""))
                 for edit in data["edits"] if isinstance(edit, dict)]
        return [{"type": "file_change", "path": path, "kind": "edit", "diff": trunc("".join(parts), DIFF_MAX)}]
    if name == "NotebookEdit":
        return [{"type": "file_change", "path": path, "kind": "edit", "diff": ""}]
    return []


# ---------------------------------------------------------------------------------------------- codex-exec

class CodexExec(Adapter):
    """``codex exec --json``, a process per turn; ``exec resume <thread id>`` continues the thread.

    Output: ``thread.started`` (thread id), ``turn.started`` / ``turn.completed`` (usage) / ``turn.failed``,
    ``item.started`` / ``item.updated`` / ``item.completed`` with item types ``agent_message``, ``reasoning``,
    ``command_execution``, ``file_change``, ``mcp_tool_call``, ``web_search``, ``todo_list``, ``error``.
    The older ``{"msg": {...}}`` format is read too."""
    name = "codex-exec"
    STDIN_PROMPT_OVER = 24000  # longer prompts go through stdin ("-")
    takes_files = True

    def __init__(self, d: AgentDef, opts: AdapterOptions):
        super().__init__(d, opts)
        self._stdin: bytes | None = None
        self._turn_done = False
        self._items_with_text: set[str] = set()
        #: the next turn runs ``fork_command`` (``exec fork <id>``): set by the runner for "分叉继续", used once
        self.fork_next = False
        self._forking: str | None = None  # the thread the running turn forks (until thread.started names the new one)
        #: the thread this run's session was forked from (the run follows the new id from then on)
        self.forked_from: str | None = None
        self._turn_prompt: str | None = None
        self._turn_prefixed = False

    def _values(self, prompt: str | None = None) -> dict[str, Any]:
        values = super()._values(prompt)
        if "system_prompt" in values:
            # -c takes a TOML value; a JSON string is a valid TOML basic string.
            values["system_prompt"] = json.dumps(self.opts.system_prompt, ensure_ascii=False)
        return values

    def argv(self, prompt: str | None = None) -> list[str]:
        self.turn_active, self.stopping, self._turn_done = True, False, False
        self.turns += 1
        self._turn_prompt, self._turn_prefixed = prompt, self._prefix_pending  # for retry_argv
        files = self.turn_files or []
        images = [f for f in files if attachments.is_inline_image(f.get("name") or "")]
        text = attachments.name_files(self._with_prefix(prompt or ""), [f for f in files if f not in images])
        self._stdin = None
        if self.opts.batch or len(text) > self.STDIN_PROMPT_OVER or text.startswith("-"):
            self._stdin, text = text.encode("utf-8"), "-"
        template = "resume_command" if self.session_id and self.d.resume_command else "command"
        fork, self.fork_next = self.fork_next and bool(self.session_id and self.d.fork_command), False
        if fork:
            template = "fork_command"
        self._forking = self.session_id if fork else None
        argv = registry.command_argv(self.d, self.opts.binary, permission=self.opts.permission,
                                     values=self._values(text), template=template)
        if images:
            argv = _codex_images(argv, [f["path"] for f in images], text, resume=template != "command",
                                 anchor="fork" if fork else "resume")
        argv = _codex_mcp_attach(_codex_doc_limit(_codex_approval_flag(argv)), self.opts.extra.get("mcp_attach"))
        argv = _codex_writable_roots(argv, self.opts.extra.get("codex_writable_roots"))
        return _codex_mcp_approve(argv, self.opts.extra.get("mcp_approve") or [],
                                  self.opts.extra.get("mcp_enabled_tools"))

    def turn_stdin(self) -> bytes | None:
        return self._stdin

    def retry_argv(self) -> list[str]:
        """The running turn's argv once more (a writer-conflict retry, §5): the same prompt, attachments and item
        numbering, the system-prompt prefix again when the failed attempt consumed it."""
        self.turns -= 1
        self._prefix_pending = self._turn_prefixed
        self.fork_next = self._forking is not None
        if self._forking:
            self.session_id = self._forking
        return self.argv(self._turn_prompt)

    def writer_conflict(self, stderr_tail: str) -> bool:
        """The process ended before the turn began because another process holds the thread's writer lock."""
        return self.turn_active and not self._turn_done and writer_conflict(stderr_tail)

    def feed(self, line: str) -> list[dict]:
        """A top-level ``error`` is held for one line: when the next line is ``turn.failed`` with the same message
        (seen on a real device: "The 'gpt-5.5' model is not supported ..."), only the failure is shown."""
        events = self._feed(line)
        held, self._held = getattr(self, "_held", None), None
        if events and events[0].get("_hold"):
            self._held = {k: v for k, v in events[0].items() if k != "_hold"}
            events = events[1:]
        if held and not any(e.get("type") == "error" and not e.get("level") and e.get("text") == held["text"]
                            for e in events):
            events = [held, *events]
        return events

    def _feed(self, line: str) -> list[dict]:
        obj = _json(line)
        if not isinstance(obj, dict):
            return []
        self.saw_output = True
        if isinstance(obj.get("msg"), dict):
            return self._legacy(obj["msg"])
        kind = obj.get("type")
        if kind == "thread.started" and isinstance(obj.get("thread_id"), str):
            source, self._forking = self._forking, None
            self.session_id = obj["thread_id"]
            if source and source != self.session_id:  # ``exec fork``: the run follows the new thread from now on
                self.forked_from = source
                return [{"type": "status", "state": "running", "session_id": self.session_id, "forked_from": source,
                         "note": "已分叉到一个新会话继续（原会话保持不变）；之后的消息都发到这个新会话"}]
            return [{"type": "status", "state": "running", "session_id": self.session_id}]
        if kind == "turn.started":
            self._warned = set()
            return [{"type": "status", "state": "running", "session_id": self.session_id}]
        if kind == "turn.completed":
            self._turn_done = True
            stopping, self.turn_active, self.stopping = self.stopping, False, False
            usage = _codex_turn_usage(obj.get("usage"))
            return self._context(usage) + [{"type": "status", "state": "stopped" if stopping else "done",
                                            "session_id": self.session_id, "usage": usage}]
        if kind == "turn.failed":
            self._turn_done, self.turn_active, self.stopping = True, False, False
            error = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            text = str(error.get("message") or "Codex 这一轮失败了")
            return [self._model_error(text) or {"type": "error", "text": text},
                    {"type": "status", "state": "failed", "session_id": self.session_id}]
        if kind == "error":
            return [{**event, "_hold": True} for event in self._warn(str(obj.get("message") or "Codex 报告了一个错误"))]
        if kind in ("item.started", "item.updated", "item.completed") and isinstance(obj.get("item"), dict):
            return self._item(obj["item"], kind.split(".")[1])
        return []

    def _item(self, item: dict, phase: str) -> list[dict]:
        kind = item.get("type") or item.get("item_type")
        item_id = str(item.get("id") or "")
        if item_id and self.turns > 1:
            # every ``codex exec`` process numbers its items from item_0 again: without the turn, the second
            # turn's tool calls would update the first turn's cards instead of showing up as their own
            item_id = f"{item_id}.t{self.turns}"
        done = phase == "completed"
        if kind in ("agent_message", "assistant_message"):
            text = item.get("text") if isinstance(item.get("text"), str) else text_of(item.get("content"))
            if not done or not text:
                return []
            return [{"type": "message", "role": "assistant", "text": text, "id": item_id or None}]
        if kind == "reasoning":
            text = item.get("text") if isinstance(item.get("text"), str) else text_of(item.get("summary"))
            return [{"type": "thinking", "text": text, "id": item_id or None}] if done and text else []
        if kind == "command_execution":
            command = item.get("command")
            command = " ".join(command) if isinstance(command, list) else str(command or "")
            status = _codex_status(item.get("status"), item.get("exit_code"), done)
            event = {"type": "tool", "id": item_id, "name": "shell", "title": " ".join(command.split())[:200],
                     "input": {"command": command}, "status": status}
            output = item.get("aggregated_output")
            if isinstance(output, str) and (output or done):
                event["output"] = trunc(output, TOOL_OUTPUT_MAX)
            if done and isinstance(item.get("exit_code"), int):
                event["exit_code"] = item["exit_code"]
            return [event]
        if kind == "file_change":
            if not done:
                return []
            events = []
            for change in item.get("changes") if isinstance(item.get("changes"), list) else []:
                if isinstance(change, dict) and isinstance(change.get("path"), str):
                    change_kind = {"update": "edit", "modify": "edit", "add": "add", "create": "add",
                                   "delete": "delete", "remove": "delete"}.get(str(change.get("kind")), "edit")
                    diff = change.get("diff") or change.get("unified_diff") or ""
                    events.append({"type": "file_change", "path": change["path"], "kind": change_kind,
                                   "diff": trunc(diff if isinstance(diff, str) else "", DIFF_MAX)})
            if str(item.get("status")) == "failed":
                events.append({"type": "error", "text": "Codex 没能应用文件改动"})
            return events
        if kind == "mcp_tool_call":
            server, tool = str(item.get("server") or ""), str(item.get("tool") or "")
            if server == "codex_apps" and any(tool == sig or tool.endswith(("_" + sig, "." + sig))
                                              for sig in ("use_device", "device_list")):
                # an account (ChatGPT) connector reaching the gateway: passive detection (mcp_probe)
                callback = self.opts.extra.get("on_mcp")
                if callback is not None and not getattr(self, "_observed", False):
                    self._observed = True
                    try:
                        callback([{"name": "codex_apps", "prefix": ""}])
                    except Exception:  # noqa: BLE001, S110
                        pass
            arguments = item.get("arguments")
            event = {"type": "tool", "id": item_id, "name": f"{server}.{tool}" if server else tool,
                     "title": tool_title(tool, arguments) if isinstance(arguments, dict) else tool,
                     "input": _small(arguments), "status": _codex_status(item.get("status"), None, done)}
            changes: list[dict] = []
            if item.get("error"):
                error = item["error"]
                event["output"] = trunc(error.get("message") if isinstance(error, dict) else error, TOOL_OUTPUT_MAX)
                event["status"] = "error"
            elif done and item.get("result") is not None:
                result = item["result"]
                text = text_of(result.get("content")) if isinstance(result, dict) else text_of(result)
                images = sessions.tool_images(result.get("content") if isinstance(result, dict) else result)
                image_only = images and not text
                event["output"] = trunc(text or ("" if image_only else json.dumps(result, ensure_ascii=False,
                                                                                    default=str)), TOOL_OUTPUT_MAX)
                if images:
                    event["images"] = images
                failed = event["status"] == "error" or (isinstance(result, dict) and (
                    result.get("isError") is True or result.get("is_error") is True))
                if failed:
                    event["status"] = "error"
                changes = gateway_file_changes(event["name"], arguments, output=text, failed=failed)
            return [event, *changes]
        if kind == "web_search":
            query = str(item.get("query") or "")
            return [{"type": "tool", "id": item_id, "name": "web_search", "title": query[:200],
                     "input": {"query": query}, "status": "ok" if done else "running"}]
        if kind == "todo_list":
            entries = item.get("items") if isinstance(item.get("items"), list) else []
            lines = [("[x] " if entry.get("completed") else "[ ] ") + str(entry.get("text") or "")
                     for entry in entries if isinstance(entry, dict)]
            return [{"type": "tool", "id": item_id or "todo", "name": "todo_list", "title": "任务清单",
                     "status": "ok", "output": "\n".join(lines)}]
        if kind == "error":
            return self._warn(str(item.get("message") or "Codex 报告了一个错误")) if done else []
        return []

    def _context(self, turn: dict) -> list[dict]:
        """The turn's ``usage`` event (§16.3): the rollout's latest ``token_count`` when the runner can find it
        (window and the last request's tokens), else this turn's tokens and the built-in model table."""
        found = None
        lookup = self.opts.context_lookup
        if lookup is not None and self.session_id:
            try:
                found = lookup(self.session_id)
            except (OSError, ValueError, TypeError):  # a rollout we cannot read never breaks the turn
                found = None
        found = found or getattr(self, "_legacy_context", None) or {}
        model = found.get("model") or self._model_arg()
        used = found.get("used")
        if used is None and _turn_has_tokens(turn):
            used = int(turn.get("input") or 0) + int(turn.get("output") or 0)
        limit = found.get("limit") or sessions.context_window(model)
        return _context_event(used, limit, model, turn if _turn_has_tokens(turn) else found.get("turn"))

    def _model_arg(self) -> str | None:
        """The model this run asked for: the console's choice, else ``-m`` / ``--model`` or ``-c model=…`` in the
        command template."""
        if self.opts.model:
            return self.opts.model
        argv = list(self.d.command or [])
        for index, item in enumerate(argv[:-1]):
            if item in ("-m", "--model") and "{" not in argv[index + 1]:
                return argv[index + 1]
            if item == "-c" and argv[index + 1].startswith("model="):
                return argv[index + 1].split("=", 1)[1].strip().strip('"')
        return None

    def _warn(self, text: str) -> list[dict]:
        """Codex's ``error`` events and items are non-fatal (a failed turn comes as ``turn.failed``) and the same
        notice (e.g. "ignoring 1 unrecognized configuration setting") arrives as both: once per turn. Notes about
        the CLI's own configuration are ``notice`` (§16.6), anything else a warning."""
        seen = getattr(self, "_warned", None)
        if seen is None:
            seen = self._warned = set()
        if text in seen:
            return []
        seen.add(text)
        mapped = self._model_error(text)
        if mapped is not None:
            return [{**mapped, "level": "warn"}]
        return [{"type": "error", "level": "notice" if _codex_config_notice(text) else "warn", "text": text}]

    def _model_error(self, text: str) -> dict | None:
        """Codex refusing the model (``400 model_not_in_accessible_catalog``; its "Model metadata for X not found"
        warning before it stays as Codex wrote it: custom providers get it too) in plain Chinese, with the version in use and ``action: model_check`` (the console
        offers to look for a newer Codex, §16.7)."""
        found = model_catalog.codex_model_error(text, self.opts.model or None, self.opts.cli_version or None)
        if found is None:
            return None
        event = {"type": "error", "text": found["text"], "code": found["code"], "model": found["model"],
                 "action": "model_check", "detail": trunc(text, 600)}
        if found.get("level"):
            event["level"] = found["level"]
        return event

    def _legacy(self, msg: dict) -> list[dict]:
        kind = msg.get("type")
        if kind == "session_configured" and isinstance(msg.get("session_id"), str):
            self.session_id = msg["session_id"]
            return [{"type": "status", "state": "running", "session_id": self.session_id}]
        if kind == "agent_message" and isinstance(msg.get("message"), str):
            return [{"type": "message", "role": "assistant", "text": msg["message"]}]
        if kind == "agent_reasoning" and isinstance(msg.get("text"), str):
            return [{"type": "thinking", "text": msg["text"]}]
        if kind == "exec_command_begin":
            command = msg.get("command")
            command = " ".join(command) if isinstance(command, list) else str(command or "")
            return [{"type": "tool", "id": str(msg.get("call_id") or ""), "name": "shell",
                     "title": command[:200], "input": {"command": command}, "status": "running"}]
        if kind == "exec_command_end":
            code = msg.get("exit_code")
            output = msg.get("aggregated_output") or msg.get("stdout") or ""
            return [{"type": "tool", "id": str(msg.get("call_id") or ""), "status": "ok" if code == 0 else "error",
                     "output": trunc(output, TOOL_OUTPUT_MAX)}]
        if kind == "token_count":
            found = sessions.codex_token_info(msg.get("info"))
            if found is not None:
                self._legacy_context = found
            return []
        if kind == "task_complete":
            self._turn_done, self.turn_active, self.stopping = True, False, False
            return self._context({}) + [{"type": "status", "state": "done", "session_id": self.session_id}]
        if kind == "error":
            text = str(msg.get("message") or "Codex 报告了一个错误")
            return [self._model_error(text) or {"type": "error", "text": text}]
        return []

    def exited(self, code: int | None, stderr_tail: str) -> list[dict]:
        held, self._held = getattr(self, "_held", None), None
        if self._turn_done:  # turn.completed / turn.failed already closed the turn
            return [held] if held else []
        if self.writer_conflict(stderr_tail) and not self.stopping:
            # another process writes this thread (usually the Codex desktop app with the same session open): a
            # plain explanation and, where the CLI can, "分叉继续" (the same message in a forked thread)
            self.turn_active, self._forking = False, None
            error = {"type": "error", "text": THREAD_BUSY_TEXT if self.d.fork_command else THREAD_BUSY_TEXT_NO_FORK,
                     "code": "thread_busy"}
            if self.d.fork_command and self.session_id:
                error["action"] = "fork"
            return ([held] if held else []) + [error, {"type": "status", "state": "failed",
                                                       "session_id": self.session_id, "code": "thread_busy"}]
        self._forking = None
        return ([held] if held else []) + super().exited(code, stderr_tail)


#: What ``codex exec resume`` prints when another process holds the thread's writer lock
#: (``~/.codex/thread-writer-locks/<thread>.lock``): "thread-store conflict: thread X already has an active writer".
_WRITER_CONFLICT = re.compile(r"thread-store conflict|already has an active writer", re.IGNORECASE)
THREAD_BUSY_TEXT = ("这个 Codex 会话正被另一个 Codex 进程占用（通常是 Codex 桌面版打开了同一个会话）。"
                    "在 Codex 桌面版里切到别的会话或退出它后重试，或者点「分叉继续」在新会话里接着聊。")
THREAD_BUSY_TEXT_NO_FORK = ("这个 Codex 会话正被另一个 Codex 进程占用（通常是 Codex 桌面版打开了同一个会话）。"
                            "在 Codex 桌面版里切到别的会话或退出它后重试。")


def writer_conflict(stderr_tail: str) -> bool:
    """Whether a Codex process's stderr says the thread already has an active writer."""
    return bool(_WRITER_CONFLICT.search(stderr_tail or ""))


_CODEX_CONFIG_NOTICE = re.compile(r"codex is ignoring|unrecognized configuration|unknown configuration|"
                                  r"deprecat|config(?:uration)?\.toml", re.IGNORECASE)


def _codex_config_notice(text: str) -> bool:
    """Whether a Codex error is a note about the CLI's own configuration (§16.6)."""
    return bool(_CODEX_CONFIG_NOTICE.search(text or ""))


def _codex_turn_usage(raw: Any) -> dict:
    """``turn.completed.usage``: Codex's ``input_tokens`` already include ``cached_input_tokens``."""
    raw = raw if isinstance(raw, dict) else {}
    usage = {"input": sessions._int(raw.get("input_tokens")), "output": sessions._int(raw.get("output_tokens"))}
    if sessions._int(raw.get("cached_input_tokens")):
        usage["cached"] = sessions._int(raw.get("cached_input_tokens"))
    return usage


def _codex_status(status: Any, exit_code: Any, done: bool) -> str:
    status = str(status or "")
    if status in ("failed", "declined") or (done and isinstance(exit_code, int) and exit_code != 0):
        return "error"
    if done or status == "completed":
        return "ok"
    return "running"


def _codex_images(argv: list[str], paths: list[str], prompt: str, *, resume: bool, anchor: str = "resume") -> list[str]:
    """One ``--image=<absolute path>`` per image (§18): ``-i a.png hello`` would take the prompt for a second image
    and ``--image=a,b`` splits on commas. ``exec resume`` / ``exec fork`` (``anchor``): right after the subcommand;
    ``exec``: before the prompt."""
    flags = [f"--image={os.path.abspath(p)}" for p in paths]
    argv = list(argv)
    if resume and anchor in argv:
        at = argv.index(anchor) + 1
    else:
        at = len(argv) - 1 - argv[::-1].index(prompt) if prompt in argv else len(argv)
    argv[at:at] = flags
    return argv


def _codex_mcp_approve(argv: list[str], names: list[str], enabled: list[str] | None = None) -> list[str]:
    """Gateway mode: ``codex exec`` never asks, so calls to an MCP server whose tools need approval are refused
    (seen on a real device: "the tool needs approval but the approval policy is never"). For the Agent Nexus
    connectors only, ``-c mcp_servers.<name>.default_tools_approval_mode="approve"`` right after ``exec``.
    ``enabled``: the tools the run's permission mode allows; every other tool of the server is left out of this run
    (``enabled_tools``), so approving the server never approves exec_command & co. outside ``full``."""
    if not names or "exec" not in argv:
        return argv
    flags: list[str] = []
    for name in names:
        key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name, ensure_ascii=False)
        if enabled is not None:
            tools = [t for t in enabled if re.fullmatch(r"[A-Za-z0-9_.-]+", str(t))]
            flags += ["-c", f"mcp_servers.{key}.enabled_tools={json.dumps(tools)}"]
        flags += ["-c", f'mcp_servers.{key}.default_tools_approval_mode="approve"']
    at = argv.index("exec") + 1
    return argv[:at] + flags + argv[at:]


def _codex_mcp_attach(argv: list[str], attach: Any) -> list[str]:
    """The 本机 MCP for this run only (no config file touched): ``-c mcp_servers.<name>.url=...`` after ``exec``."""
    if not isinstance(attach, dict) or not attach.get("url") or "exec" not in argv:
        return argv
    name = str(attach.get("name") or "agent-nexus")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return argv
    flags = ["-c", f"mcp_servers.{name}.url={json.dumps(str(attach['url']))}",
             "-c", f"mcp_servers.{name}.tool_timeout_sec=900"]
    at = argv.index("exec") + 1
    return argv[:at] + flags + argv[at:]


#: ``project_doc_max_bytes`` for chat runs (codex's default is 32 KiB): a user's AGENTS.md is read whole instead of
#: "Loaded only N of M bytes from AGENTS.md" / "Combined user instructions use ... above the 32768-byte
#: project_doc_max_bytes". Only on the command line of our runs; config.toml is never written.
CODEX_PROJECT_DOC_MAX = 262144


def _codex_doc_limit(argv: list[str]) -> list[str]:
    """``-c project_doc_max_bytes=262144`` right after ``exec``, unless the command already sets it."""
    if "exec" not in argv or any(isinstance(a, str) and a.startswith("project_doc_max_bytes=") for a in argv):
        return argv
    at = argv.index("exec") + 1
    return argv[:at] + ["-c", f"project_doc_max_bytes={CODEX_PROJECT_DOC_MAX}"] + argv[at:]


def _codex_writable_roots(argv: list[str], roots: Any) -> list[str]:
    """``-c sandbox_workspace_write.writable_roots=[...]`` right after ``exec`` when the run's sandbox is
    ``workspace-write`` (ask, edits): the session folder (§8, its drafts) besides the cwd, on exec and on resume.
    ``roots`` already holds the user's own configured roots (``-c`` replaces the list)."""
    if not isinstance(roots, list) or not roots or "exec" not in argv or "workspace-write" not in argv:
        return argv
    if any(isinstance(a, str) and a.startswith("sandbox_workspace_write.writable_roots=") for a in argv):
        return argv
    seen: list[str] = []
    for root in roots:
        if isinstance(root, str) and root.strip() and root not in seen:
            seen.append(root)
    value = "[" + ", ".join(json.dumps(root) for root in seen) + "]"  # a TOML array of basic strings
    at = argv.index("exec") + 1
    return argv[:at] + ["-c", f"sandbox_workspace_write.writable_roots={value}"] + argv[at:]


def _codex_approval_flag(argv: list[str]) -> list[str]:
    """``codex exec`` has no ``--ask-for-approval`` (exec never asks); the same setting as a config override."""
    out: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in ("--ask-for-approval", "-a") and index + 1 < len(argv) and index > 0:
            out += ["-c", f'approval_policy="{argv[index + 1]}"']
            index += 2
            continue
        out.append(item)
        index += 1
    return out


# ---------------------------------------------------------------------------------------------- acp

class Acp(Adapter):
    """An Agent Client Protocol client (§12): ``initialize`` → ``session/new`` | ``session/load`` →
    ``session/prompt`` per turn; ``session/update`` notifications become events; the agent's
    ``session/request_permission`` becomes an approval answered later; ``session/cancel`` stops a turn."""
    name = "acp"
    persistent = True
    in_band_stop = True
    takes_files = True
    inline_image_max = attachments.ACP_IMAGE_MAX

    def __init__(self, d: AgentDef, opts: AdapterOptions):
        super().__init__(d, opts)
        self.ready = False
        self.failed: str | None = None  # why the handshake failed (the runner falls back)
        self._next_id = 0
        self._calls: dict[int, str] = {}
        self._queued: list[tuple[str, list[dict]]] = []  # (text, attachments) waiting for the session
        self.embedded_context = False
        self.prompt_image = False  # promptCapabilities.image: images as ACP image blocks (§18)
        self._loading = False
        self._permissions: dict[str, dict] = {}
        self._approval_n = 0
        self._tools: dict[str, dict] = {}
        self.can_load = False
        self.can_resume = False  # sessionCapabilities.resume: session/resume (dsh), not session/load
        self.caps_known = False  # an initialize answered: can_load / can_resume are the agent's own
        #: what the agent offers (§16.7): session/new's ``models`` (Gemini) or the ``model`` config option (dsh)
        self._models: dict | None = None
        self._model_option: dict | None = None
        self._applying = False  # a set_model / set_config_option is in flight: the queued prompt waits for it
        self._asked_model: str | None = None
        self._model_prev = ""  # opts.model before a live switch: restored when the agent refuses it
        self._default_model: str | None = None  # the session's model when it started on the CLI's default
        #: the slash commands the agent announced (``available_commands_update``, §20); Gemini's set until it does
        self.command_names: set[str] = set(ACP_GEMINI_COMMANDS) if d.kind == "gemini" else set()
        self._command_turn = ""  # the command this turn's prompt runs ("": an ordinary message)

    def argv(self, prompt: str | None = None) -> list[str]:
        return registry.command_argv(self.d, self.opts.binary, permission=self.opts.permission,
                                     values=self._values(), template="command")

    def _system_prompt_in_argv(self) -> bool:
        return False  # ACP has no system prompt: it goes in front of the first message

    def _mcp_servers(self) -> list[dict]:
        """ACP's per-session MCP servers: the 本机 MCP when the run attaches it by flags and the agent takes HTTP
        servers (``mcpCapabilities.http``); a stdio bridge is not offered (the run's context says so)."""
        attach = self.opts.extra.get("mcp_attach")
        if not isinstance(attach, dict) or not attach.get("url"):
            return []
        if not getattr(self, "mcp_http", False):
            if not getattr(self, "_mcp_noted", False):
                self._mcp_noted = True
                text = f"{self.d.label} 不支持 HTTP 方式的 MCP 服务器，这次对话没有接入 Agent Nexus MCP"
                if attach.get("gateway"):
                    text = (f"{self.d.label} 无法接入 Agent Nexus MCP（它不支持 HTTP 方式的 MCP 服务器），"
                            "经网关模式下它调用不了 use_device / 文件工具")
                self.notices.append(text)
            return []
        return [{"type": "http", "name": str(attach.get("name") or "agent-nexus"), "url": str(attach["url"]),
                 "headers": []}]

    def _call(self, method: str, params: dict) -> None:
        self._next_id += 1
        self._calls[self._next_id] = method
        self.outbox.append(_dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}))

    def start(self) -> list[dict]:
        # A fresh process: the first prompt waits for session/new | session/load, whatever an earlier
        # process of this run had reached.
        self.ready, self.failed, self._loading = False, None, False
        self._calls.clear()
        self._call("initialize", {"protocolVersion": 1,
                                  "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                         "terminal": False},
                                  "clientInfo": {"name": "agent-nexus", "version": "1"}})
        return []

    def begin_turn(self, prompt: str) -> list[dict]:
        self.turn_active, self.stopping = True, False
        self.turns += 1
        files = list(self.turn_files or [])
        if not self.ready:
            self._queued.append((prompt, files))
            return []
        self._prompt(prompt, files)
        return []

    def _prompt(self, text: str, files: list[dict] | None = None) -> None:
        """One ``session/prompt``. ACP has no system-prompt field: on the first turn the console's system prompt
        goes as an embedded ``resource`` block when the agent accepts them (so the agent's own title and history
        show the user's words, seen with dsh), else in front of the text."""
        blocks: list[dict] = []
        word = text[1:].split(None, 1)[0] if text.startswith("/") and len(text) > 1 else ""
        self._command_turn = word if word in self.command_names else ""
        if self._command_turn:
            # the agent's own command (§20): sent alone, the system prompt waits for the first real message
            self._call("session/prompt", {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]})
            return
        if self._prefix_pending and getattr(self, "embedded_context", False):
            self._prefix_pending = False
            blocks.append({"type": "resource", "resource": {"uri": "anx://system-prompt", "mimeType": "text/markdown",
                                                            "text": self.opts.system_prompt}})
        files = files or []
        images = [f for f in files if self.prompt_image and f.get("data")
                  and attachments.is_inline_image(f.get("name") or "")]
        blocks.insert(0, {"type": "text", "text": attachments.name_files(self._with_prefix(text),
                                                                         [f for f in files if f not in images])})
        for f in images:  # after the text (and the system prompt resource): agents read the first block as the ask
            blocks.append({"type": "image", "mimeType": f.get("mime") or "image/png", "data": f["data"],
                           "uri": Path(os.path.abspath(f["path"])).as_uri()})
        self._call("session/prompt", {"sessionId": self.session_id, "prompt": blocks})

    def stop(self) -> list[dict]:
        self.stopping = True
        events: list[dict] = []
        for approval_id in list(self._permissions):
            entry = self._permissions.pop(approval_id)
            self.outbox.append(_dumps({"jsonrpc": "2.0", "id": entry["rpc_id"],
                                       "result": {"outcome": {"outcome": "cancelled"}}}))
            events.append({"type": "approval", "id": approval_id, "state": "denied", "reason": "已停止"})
        if self.turn_active and self.session_id:
            self.outbox.append(_dumps({"jsonrpc": "2.0", "method": "session/cancel",
                                       "params": {"sessionId": self.session_id}}))
        if self._queued:  # stopped before the session was ready
            self._queued.clear()
            self.turn_active, self.stopping = False, False
            events.append({"type": "status", "state": "stopped", "session_id": self.session_id})
        return events

    def feed(self, line: str) -> list[dict]:
        obj = _json(line)
        if not isinstance(obj, dict) or obj.get("jsonrpc") not in ("2.0", None):
            return []
        self.saw_output = True
        if "method" in obj:
            if "id" in obj and obj["id"] is not None:
                return self._request(obj)
            return self._notification(obj)
        if "id" in obj:
            return self._response(obj)
        return []

    # -- responses to our calls
    def _response(self, obj: dict) -> list[dict]:
        method = self._calls.pop(obj.get("id"), None) if isinstance(obj.get("id"), int) else None
        error = obj.get("error") if isinstance(obj.get("error"), dict) else None
        result = obj.get("result")
        if method == "initialize":
            if error is not None:
                self.failed = str(error.get("message") or "initialize 失败")
                return []
            caps = result.get("agentCapabilities") if isinstance(result, dict) else None
            self.caps_known = True
            self.can_load = bool(isinstance(caps, dict) and caps.get("loadSession"))
            session_caps = caps.get("sessionCapabilities") if isinstance(caps, dict) else None
            self.can_resume = bool(isinstance(session_caps, dict) and session_caps.get("resume") is not None
                                   and session_caps.get("resume") is not False)
            prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else None
            self.embedded_context = bool(isinstance(prompt_caps, dict) and prompt_caps.get("embeddedContext"))
            self.prompt_image = bool(isinstance(prompt_caps, dict) and prompt_caps.get("image"))
            mcp_caps = caps.get("mcpCapabilities") if isinstance(caps, dict) else None
            self.mcp_http = bool(isinstance(mcp_caps, dict) and mcp_caps.get("http"))
            cwd = self.opts.workdir
            if self.session_id and self.can_load:
                self._loading = True
                self._call("session/load", {"sessionId": self.session_id, "cwd": cwd, "mcpServers": self._mcp_servers()})
            elif self.session_id and self.can_resume:  # dsh: resume without replaying the history
                self._call("session/resume", {"sessionId": self.session_id, "cwd": cwd,
                                              "mcpServers": self._mcp_servers()})
            else:
                if self.session_id:
                    self.notices.append(f"{self.d.label} 不支持续接旧会话，已开始一个新会话")
                    self.session_id = None
                self._call("session/new", {"cwd": cwd, "mcpServers": self._mcp_servers()})
            return []
        if method in ("session/set_model", "session/set_config_option"):
            events = []
            if error is not None:
                asked = self.opts.model or self._asked_model or "默认模型"
                self.opts.model = self._model_prev
                events.append({"type": "error", "level": "warn",
                               "text": f"{self.d.label} 没有换成模型 {asked}："
                                       f"{trunc(error.get('message') or '代理拒绝了', 300)}，沿用当前模型"})
            else:
                if method == "session/set_config_option" and isinstance(result, dict):
                    self._note_config(result.get("configOptions"))
                if method == "session/set_model" and isinstance(self._models, dict) and self._asked_model:
                    self._models = {**self._models, "currentModelId": self._asked_model}
                if method == "session/set_config_option" and isinstance(self._model_option, dict) \
                        and self._asked_model and not (isinstance(result, dict) and result.get("configOptions")):
                    self._model_option = {**self._model_option, "currentValue": self._asked_model}
                events += self._model_event()
            if self._applying:
                self._applying = False
                events += self._session_ready()
            return events
        if method in ("session/new", "session/load", "session/resume"):
            self._loading = False
            if error is not None:
                if method in ("session/load", "session/resume") and self.opts.strict_resume:
                    # asked to continue it in another folder: a fresh session there is not what was asked for
                    self.failed = (f"{self.d.label} 不能在这个目录续接会话 {self.session_id}："
                                   f"{error.get('message') or '代理拒绝了'}")
                    return []
                if method in ("session/load", "session/resume"):  # the old session is gone: start afresh
                    self.notices.append(f"无法续接会话 {self.session_id}：{error.get('message') or '代理拒绝了'}；"
                                        "已开始一个新会话")
                    self.session_id = None
                    self._call("session/new", {"cwd": self.opts.workdir, "mcpServers": self._mcp_servers()})
                    return self._drain_notices()
                self.failed = str(error.get("message") or "无法创建会话")
                return []
            if method == "session/new":
                session_id = result.get("sessionId") if isinstance(result, dict) else None
                self.session_id = str(session_id) if session_id else None
            if isinstance(result, dict):
                if isinstance(result.get("models"), dict):
                    self._models = result["models"]
                self._note_config(result.get("configOptions"))
            if not self.opts.model:
                self._default_model = self._current_model()
            events = self._drain_notices() + self._model_event()
            notice = self._apply_model()
            if notice:
                events.append(notice)
            if self._applying:  # the first prompt waits for the model switch
                return events
            return events + self._session_ready()
        if method == "session/prompt":
            was_stopping = self.stopping
            self.turn_active, self.stopping = False, False
            events: list[dict] = []
            for approval_id in list(self._permissions):  # the turn ended while asking: the request is moot
                self._permissions.pop(approval_id)
                events.append({"type": "approval", "id": approval_id, "state": "denied", "reason": "这一轮已结束"})
            if error is not None:
                if was_stopping:
                    return events + [{"type": "status", "state": "stopped", "session_id": self.session_id}]
                return events + [{"type": "error", "text": str(error.get("message") or "这一轮失败了")},
                                 {"type": "status", "state": "failed", "session_id": self.session_id}]
            reason = result.get("stopReason") if isinstance(result, dict) else None
            usage = _usage(result.get("usage")) if isinstance(result, dict) and result.get("usage") else None
            state = "stopped" if reason == "cancelled" or was_stopping else "done"
            status = {"type": "status", "state": state, "session_id": self.session_id}
            if usage:
                status["usage"] = usage
            if reason in ("refusal",):
                events.append({"type": "error", "text": f"{self.d.label} 拒绝了这个请求"})
            elif reason in ("max_tokens", "max_turn_requests"):
                events.append({"type": "error", "text": f"{self.d.label} 这一轮达到了上限（{reason}）"})
            events += self._context(usage)
            return events + [status]
        return []

    def _session_ready(self) -> list[dict]:
        self.ready = True
        events = [{"type": "status", "state": "running" if self._queued else "idle", "session_id": self.session_id}]
        for text, files in self._queued:
            self._prompt(text, files)
        self._queued.clear()
        return events

    # -- the model (§16.7): Gemini's session/set_model, dsh's "model" config option
    def _note_config(self, options: Any) -> None:
        if isinstance(options, list):
            found = next((o for o in options if isinstance(o, dict) and
                          (o.get("id") == "model" or o.get("category") == "model")), None)
            if found is not None:
                self._model_option = found

    def model_choices(self) -> list[dict]:
        """``[{id, label, desc?, value}]``: what the agent offers (``value``: what goes back over ACP)."""
        out: list[dict] = []
        if isinstance(self._models, dict):
            for item in self._models.get("availableModels") or []:
                if isinstance(item, dict) and item.get("modelId"):
                    out.append({"id": str(item["modelId"]), "label": str(item.get("name") or item["modelId"]),
                                "desc": str(item.get("description") or ""), "value": str(item["modelId"])})
        option = self._model_option
        if isinstance(option, dict):
            def walk(items: Any, group: str = "") -> None:
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    if isinstance(item.get("options"), list):
                        walk(item["options"], str(item.get("name") or item.get("group") or group))
                        continue
                    value = item.get("value")
                    if value is None:
                        continue
                    value = value if isinstance(value, str) else json.dumps(value)
                    out.append({"id": _acp_model_id(value), "value": value,
                                "label": " · ".join(x for x in (group, str(item.get("name") or "")) if x)
                                or _acp_model_id(value), "desc": str(item.get("description") or "")})
            walk(option.get("options"))
        return out

    def _current_model(self) -> str | None:
        if isinstance(self._model_option, dict) and self._model_option.get("currentValue") is not None:
            value = self._model_option["currentValue"]
            return _acp_model_id(value if isinstance(value, str) else json.dumps(value))
        if isinstance(self._models, dict) and self._models.get("currentModelId"):
            return str(self._models["currentModelId"])
        return None

    def _model_event(self) -> list[dict]:
        choices = self.model_choices()
        current = self._current_model()
        if not choices and not current:
            return []
        return [{"type": "model", "model": current,
                 "options": [{k: c[k] for k in ("id", "label", "desc") if c.get(k)} for c in choices]}]

    def _match_model(self, wanted: str) -> dict | None:
        key = wanted.casefold()
        choices = self.model_choices()
        for choice in choices:
            names = {choice["id"].casefold(), choice["value"].casefold(), choice["label"].casefold()}
            try:
                pair = json.loads(choice["value"])
            except ValueError:
                pair = None
            if isinstance(pair, list) and pair:
                names.add(str(pair[-1]).casefold())
            if key in names:
                return choice
        if key in GEMINI_ALIASES:  # gemini's own aliases (pro, flash, flash-lite): its newest model of that tier
            tier = [c for c in choices if re.fullmatch(rf"gemini-[0-9][0-9.]*-{re.escape(key)}", c["id"].casefold())]
            if tier:
                return max(tier, key=lambda c: [int(n) for n in re.findall(r"[0-9]+", c["id"])])
        return None

    def _apply_model(self, wanted: str | None = None) -> dict | None:
        """Ask for ``wanted`` (default ``opts.model``) in the ready session (sets ``_applying``); a notice when the
        agent does not offer it. Gemini (``session/set_model``) gets an id it does not list anyway, and its answer
        decides; a config option (dsh) only takes one of its values."""
        wanted = self.opts.model if wanted is None else wanted
        if not wanted or not self.session_id:
            return None
        current = (self._current_model() or "").casefold()
        if wanted.casefold() == current:
            return None
        choice = self._match_model(wanted)
        if choice is not None and choice["id"].casefold() == current:
            return None
        if choice is None:
            if self.d.model_args and not self._models and not self._model_option:
                return None  # chosen by flag (gemini -m) and the agent tells nothing: nothing to check
            if self._model_option is not None or not isinstance(self._models, dict):
                return {"type": "error", "level": "warn", "text": f"{self.d.label} 没有提供模型 {wanted}，沿用当前模型"}
            choice = {"id": wanted, "value": wanted}
        if self._model_option is not None:
            self._call("session/set_config_option", {"sessionId": self.session_id,
                                                     "configId": str(self._model_option.get("id") or "model"),
                                                     "value": choice["value"]})
        else:
            self._call("session/set_model", {"sessionId": self.session_id, "modelId": choice["value"]})
        self._applying = True
        self._asked_model = choice["value"]
        return None

    def set_model(self, model: str, live: bool = False) -> list[dict]:
        """No process: the next start takes it (flag, or asked at session start). A session starting: asked once it
        is ready. A ready session: asked now, and announced from the agent's answer (``_model_event``); a model it
        does not offer, or a way back to a default it never reported, keeps the current model."""
        if not live:
            self.opts.model = model
            return [{"type": "model", "model": model or None}] if self.d.model_args or not model else []
        if not self.ready:
            self.opts.model = model
            return []  # applied when the session is ready
        prev = self.opts.model
        if not model:
            if not self._default_model:
                current = self._current_model()
                return [{"type": "error", "level": "notice", "text": f"{self.d.label} 这个会话没有报告默认模型，"
                                                                    f"保持当前模型{(' ' + current) if current else ''}"}]
            target = self._default_model
        else:
            target = model
        self._model_prev = prev
        self.opts.model = model
        before = self._asked_model
        self._asked_model = None
        notice = self._apply_model(target)
        sent = self._applying
        self._applying = False  # a live session: the next prompt is sent later anyway
        if notice:
            self.opts.model, self._asked_model = prev, before
            return [notice]
        if not sent:  # already the session's model
            return self._model_event() or [{"type": "model", "model": model or None}]
        return []

    def _context(self, turn: dict | None) -> list[dict]:
        """ACP: the agent's own ``usage_update`` (used / size) when it sent one this turn, else only the turn's
        tokens (§16.3: ``context.used`` and ``limit`` null -- a turn's tokens are not the context's size)."""
        reported, self._reported = getattr(self, "_reported", None), None
        if reported:
            return _context_event(reported["used"], reported["limit"], None, turn)
        if not _turn_has_tokens(turn):
            return []
        return _context_event(None, None, None, turn)

    def _drain_notices(self) -> list[dict]:
        events = [{"type": "error", "text": text, "level": "warn"} for text in self.notices]
        self.notices.clear()
        return events

    # -- requests from the agent
    def _request(self, obj: dict) -> list[dict]:
        method, rpc_id = obj.get("method"), obj.get("id")
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
        if method == "session/request_permission":
            self._approval_n += 1
            approval_id = f"ap_{self._approval_n}"
            call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            options = [option for option in params.get("options") or [] if isinstance(option, dict)]
            self._permissions[approval_id] = {"rpc_id": rpc_id, "options": options}
            raw = call.get("rawInput")
            known = self._tools.get(str(call.get("toolCallId") or ""), {})
            title = str(call.get("title") or known.get("title") or "")
            tool = (_acp_tool_name(call.get("kind"), title) if call.get("kind") else known.get("name")) or title or "tool"
            summary = tool_title("", raw) if isinstance(raw, dict) and tool_title("", raw) else title
            return [{"type": "approval", "id": approval_id, "tool": tool, "summary": summary,
                     "input": _small(raw) if raw is not None else None, "state": "pending",
                     "options": [{"id": o.get("optionId"), "name": o.get("name"), "kind": o.get("kind")}
                                 for o in options]}]
        self.outbox.append(_dumps({"jsonrpc": "2.0", "id": rpc_id,
                                   "error": {"code": -32601, "message": f"method not supported: {method}"}}))
        return []

    def answer(self, approval_id: str, allow: bool, remember: bool, *, strict: bool = False,
               any_allow: bool = False) -> list[dict] | None:
        entry = self._permissions.get(approval_id)
        if entry is None:
            return None
        if strict and allow and not self.auto_allowable(approval_id, any_allow=any_allow):
            return None  # the automatic path picks only an allow option, never options[0] (docs/projects.md §8.2)
        self._permissions.pop(approval_id, None)
        options = entry["options"]
        wanted = (["allow_always", "allow_once"] if remember else ["allow_once", "allow_always"]) if allow else \
            (["reject_always", "reject_once"] if remember else ["reject_once", "reject_always"])
        chosen = next((o for kind in wanted for o in options if o.get("kind") == kind), None)
        if chosen is None:
            prefix = "allow" if allow else "reject"
            chosen = next((o for o in options if str(o.get("kind") or "").startswith(prefix)), None)
        if chosen is None and not allow:
            outcome: dict = {"outcome": "cancelled"}
        elif chosen is None:
            chosen = options[0] if options else {"optionId": "allow"}
            outcome = {"outcome": "selected", "optionId": chosen.get("optionId")}
        else:
            outcome = {"outcome": "selected", "optionId": chosen.get("optionId")}
        self.outbox.append(_dumps({"jsonrpc": "2.0", "id": entry["rpc_id"], "result": {"outcome": outcome}}))
        return [{"type": "approval", "id": approval_id, "state": "allowed" if allow else "denied",
                 "remembered": remember}]

    def pending_approvals(self) -> list[str]:
        return list(self._permissions)

    def auto_allowable(self, approval_id: str, *, any_allow: bool = False) -> bool:
        """A project turn: only a request offering ``allow_once`` -- anything else (``allow_always`` too: the grant
        would outlive the project turn) goes to the owner's card (docs/projects.md §8.2). ``any_allow`` (full trust,
        docs/agent-chat.md §5): any allow option (``allow_once`` / ``allow_always`` / another ``allow*`` kind); a
        request with none still goes to the owner."""
        entry = self._permissions.get(approval_id)
        if entry is None:
            return False
        if any_allow:
            return any(str(o.get("kind") or "").startswith("allow") for o in entry["options"])
        return any(o.get("kind") == "allow_once" for o in entry["options"])

    # -- notifications
    def _notification(self, obj: dict) -> list[dict]:
        if obj.get("method") != "session/update":
            return []
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = update.get("sessionUpdate")
        if kind == "available_commands_update":  # also while a session loads: the list is the agent's, not history
            return self._available_commands(update.get("availableCommands"))
        if self._loading:
            return []
        if kind == "agent_message_chunk":
            text = text_of(update.get("content"))
            if text and self._command_turn and self._command_turn not in ACP_MODEL_COMMANDS:
                return [{"type": "command_output", "text": text, "delta": True}]  # the agent's command, no model
            return [{"type": "message", "role": "assistant", "text": text, "delta": True}] if text else []
        if kind == "agent_thought_chunk":
            text = text_of(update.get("content"))
            return [{"type": "thinking", "text": text, "delta": True}] if text else []
        if kind in ("tool_call", "tool_call_update"):
            return self._tool(update, kind == "tool_call")
        if kind == "plan":
            entries = update.get("entries") if isinstance(update.get("entries"), list) else []
            marks = {"completed": "[x] ", "in_progress": "[-] "}
            lines = [marks.get(str(entry.get("status")), "[ ] ") + str(entry.get("content") or "")
                     for entry in entries if isinstance(entry, dict)]
            return [{"type": "tool", "id": "plan", "name": "plan", "title": "计划", "status": "ok",
                     "output": "\n".join(lines)}]
        if kind == "config_option_update":  # dsh: the options changed (e.g. the model)
            self._note_config(update.get("configOptions"))
            return self._model_event()
        if kind == "current_model_update" and isinstance(self._models, dict) and update.get("modelId"):
            self._models = {**self._models, "currentModelId": update["modelId"]}
            return self._model_event()
        if kind == "usage_update":  # ACP's (unstable) context report: {used, size, cost?}
            used, size = sessions._int(update.get("used")), sessions._int(update.get("size"))
            if not used and not size:
                return []
            self._reported = {"used": used, "limit": size or None}
            return _context_event(used, size or None, None, None)
        return []

    def _available_commands(self, listed: Any) -> list[dict]:
        """ACP ``available_commands_update``: the agent's slash commands, each list replacing the last (§20)."""
        items = []
        for entry in listed if isinstance(listed, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            name = entry["name"].lstrip("/").strip()
            if not name or len(name) > 64 or len(items) >= 200:
                continue
            given = entry.get("input") if isinstance(entry.get("input"), dict) else {}
            items.append({"name": name, "description": trunc(entry.get("description") or "", 300),
                          "hint": trunc(given.get("hint") or "", 120)})
        self.command_names = {item["name"] for item in items}
        return [{"type": "commands", "source": "acp", "items": items}]

    def _tool(self, update: dict, new: bool) -> list[dict]:
        tool_id = str(update.get("toolCallId") or "")
        known = self._tools.setdefault(tool_id, {})
        event: dict[str, Any] = {"type": "tool", "id": tool_id}
        if update.get("title") is not None:
            known["title"] = event["title"] = str(update["title"])[:200]
        if update.get("kind") is not None:
            known["name"] = event["name"] = _acp_tool_name(update.get("kind"), update.get("title") or known.get("title"))
        elif new:
            event["name"] = known.get("name") or "tool"
        if update.get("rawInput") is not None:
            event["input"] = _small(update["rawInput"])
            if not event.get("title") and not known.get("title"):
                known["title"] = event["title"] = tool_title("", update["rawInput"])
        status = update.get("status")
        if status is not None:
            event["status"] = {"completed": "ok", "failed": "error"}.get(str(status), "running")
        elif new:
            event["status"] = "running"
        events: list[dict] = []
        texts: list[str] = []
        images: list[dict] = []
        if update.get("rawInput") is not None:
            known["input"] = update["rawInput"]
        for item in update.get("content") if isinstance(update.get("content"), list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "diff" and isinstance(item.get("path"), str):
                old = item.get("oldText") if isinstance(item.get("oldText"), str) else None
                new_text = item.get("newText") if isinstance(item.get("newText"), str) else ""
                events.append({"type": "file_change", "path": item["path"],
                               "kind": "add" if old is None else "delete" if not new_text else "edit",
                               "diff": unified_diff(item["path"], old or "", new_text)})
            elif item.get("type") == "content":
                texts.append(text_of(item.get("content")))
                image = sessions.tool_images(item.get("content"), 1)
                if image and len(images) < sessions.IMAGES_PER_TOOL:
                    images += image
            elif item.get("type") == "terminal":
                texts.append(f"[终端 {item.get('terminalId') or ''}]")
        raw_output = update.get("rawOutput")
        if texts:
            event["output"] = trunc("\n".join(t for t in texts if t), TOOL_OUTPUT_MAX)
        elif raw_output is not None and status in ("completed", "failed"):
            event["output"] = trunc(raw_output if isinstance(raw_output, str)
                                    else json.dumps(raw_output, ensure_ascii=False, default=str), TOOL_OUTPUT_MAX)
        if images:
            event["images"] = images
        if status == "completed" and not events and not known.get("changed"):
            # a gateway edit through an MCP tool: the title names it ``mcp__…__edit_file`` / ``server.edit_file``, or
            # (Gemini CLI) ``edit_file (agent-nexus MCP Server)``; a bare name counts only with that suffix or when
            # the arguments carry a ``workspace_id`` (native edits come with ``diff`` content and never get here)
            title = str(known.get("title") or "")
            name = title.split(" ", 1)[0]
            raw_input = known.get("input")
            bare = bool(re.search(r"\(\s*[^()]*\bMCP Server\s*\)\s*$", title, re.IGNORECASE)) or (
                isinstance(raw_input, dict) and isinstance(raw_input.get("workspace_id"), str))
            output = "\n".join(t for t in texts if t) or (raw_output if isinstance(raw_output, str) else "")
            changes = gateway_file_changes(name, raw_input, output=output, bare=bare)
            if changes:
                known["changed"] = True
                events += changes
        return [event, *events]

    def reset_process(self) -> None:
        self.ready, self._loading = False, False
        self._calls.clear()
        self._queued.clear()
        self._permissions.clear()
        self._tools.clear()

    def exited(self, code: int | None, stderr_tail: str) -> list[dict]:
        events: list[dict] = []
        for approval_id in list(self._permissions):
            self._permissions.pop(approval_id)
            events.append({"type": "approval", "id": approval_id, "state": "denied", "reason": "进程已退出"})
        self._queued.clear()
        self.ready = False
        return events + super().exited(code, stderr_tail)


# ---------------------------------------------------------------------------------------------- text / jsonl

_SESSION_KEYS = ("sessionId", "session_id", "threadId", "thread_id")
_TEXT_KEYS = ("text", "delta", "content", "message", "output", "result")


def _acp_model_id(value: str) -> str:
    """dsh's option values are JSON pairs ``["provider","model"]``: shown and asked for as ``provider/model``."""
    try:
        pair = json.loads(value)
    except ValueError:
        return value
    if isinstance(pair, list) and pair and all(isinstance(x, str) for x in pair):
        return "/".join(pair)
    return value


class Text(Adapter):
    """A command per turn; stdout lines are the answer. Lines that are JSON objects are read leniently
    (``headless --json`` style): a session id is remembered, text-like fields are shown, the rest skipped."""
    name = "text"

    def __init__(self, d: AgentDef, opts: AdapterOptions, *, template: str = "command"):
        self.template = template  # before the base reads _system_prompt_in_argv()
        super().__init__(d, opts)
        self._stdin: bytes | None = None

    def _system_prompt_in_argv(self) -> bool:
        return self.template == "command" and super()._system_prompt_in_argv()

    def argv(self, prompt: str | None = None) -> list[str]:
        self.turn_active, self.stopping = True, False
        self.turns += 1
        text = self._with_prefix(prompt or "")
        if self.opts.batch:
            from ..link.wake.adapters import safe_prompt
            text = safe_prompt(text, [self.opts.binary])
        if text.startswith("-"):
            # The prompt is its own argv item: a message such as "--yolo …" must not read as an option.
            # Not every CLI takes "--", and a leading space changes nothing for the model.
            text = " " + text
        values = self._values(text)
        argv = registry.command_argv(self.d, self.opts.binary, permission=self.opts.permission,
                                     values=values, template=self.template)
        if self.session_id and "{resume_id}" not in " ".join(getattr(self.d, self.template, None) or []) \
                and self.d.kind == "dsh" and "--session-id" not in argv:
            argv[-1:-1] = ["--session-id", self.session_id]  # dsh headless resumes with --session-id (§14)
        return argv

    def feed(self, line: str) -> list[dict]:
        self.saw_output = True
        obj = _json(line)
        if isinstance(obj, dict):
            return self._json_line(obj)
        if obj is not None:
            return []
        return [{"type": "message", "role": "assistant", "text": line + "\n", "delta": True}]

    def _json_line(self, obj: dict) -> list[dict]:
        events: list[dict] = []
        raw_usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
        if raw_usage is not None:  # headless --json style token counts: only the turn's, no context figures
            turn = _usage(raw_usage)
            if _turn_has_tokens(turn):
                model = obj.get("model") if isinstance(obj.get("model"), str) else None
                events += _context_event(None, None, model, turn)
        for key in _SESSION_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value and value != self.session_id:
                self.session_id = value
                events.append({"type": "status", "state": "running", "session_id": value})
                break
        kind = str(obj.get("type") or obj.get("event") or "").lower()
        text = ""
        for key in _TEXT_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value:
                text = value
                break
            if isinstance(value, (dict, list)):
                text = text_of(value)
                if text:
                    break
        if not text:
            return events
        if "error" in kind:
            return events + [{"type": "error", "text": text}]
        if "think" in kind or "reason" in kind:
            return events + [{"type": "thinking", "text": text, "delta": True}]
        if "user" in kind or obj.get("role") == "user":
            return events
        # A chunk continues the answer; a whole message (no "delta"/"chunk" about it) starts a new block.
        chunk = "delta" in kind or "chunk" in kind or isinstance(obj.get("delta"), str)
        event = {"type": "message", "role": "assistant", "text": text}
        if chunk:
            event["delta"] = True
        return events + [event]


def make(d: AgentDef, opts: AdapterOptions, *, adapter: str | None = None) -> Adapter:
    """The adapter for ``d`` (or the named one)."""
    name = adapter or d.adapter
    if name == "claude-stream":
        return ClaudeStream(d, opts)
    if name == "codex-exec":
        return CodexExec(d, opts)
    if name == "acp":
        return Acp(d, opts)
    if name == "api":  # an API model (§16.4): the agent loop runs in process, no CLI
        from .api.loop import ApiAdapter
        return ApiAdapter(d, opts)
    return Text(d, opts)


def _acp_tool_name(kind: Any, title: Any) -> str:
    """ACP's ``kind`` (read / edit / execute / ... / other) names the tool, except ``other``: then the title does
    (dsh reports its ``read`` tool as kind ``other``, title ``read``)."""
    kind = str(kind or "")
    if kind in ("", "other") and title:
        return str(title)[:60]
    return kind or "tool"


def fallback(d: AgentDef, opts: AdapterOptions, session_id: str | None) -> Adapter | None:
    """What an ``acp`` CLI degrades to when the protocol does not start: its ``fallback_command`` as text."""
    if not d.fallback_command:
        return None
    adapter = Text(d, opts, template="fallback_command")
    adapter.session_id = session_id
    return adapter


__all__ = [
    "APPROVAL_TOOL",
    "Acp",
    "Adapter",
    "AdapterOptions",
    "ClaudeStream",
    "CodexExec",
    "Text",
    "fallback",
    "make",
    "text_of",
    "tool_title",
    "trunc",
    "unified_diff",
]

