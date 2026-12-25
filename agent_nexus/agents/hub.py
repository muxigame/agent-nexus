"""AgentHub: the agent chat of one device (docs/agent-chat.md §9, §13).

It composes the CLI registry and installs, session discovery, runs, system-prompt fragments, the work-folder
picker and the per-run temp folders, and answers the ``agent_*`` reverse RPCs (feature ``agents/1``). The local
console calls the same handlers in process (``/api/agents/local/{op}``); the gateway forwards the cloud console's
calls (``/api/devices/{id}/agents/{op}``) and another device's relayed ones.

Everything runs as the 执行账户 (``account()``: an ``accounts.Account`` or None = this process's user): probes,
installs, runs, and session discovery under that account's HOME. Every handler takes a dict and returns a dict;
problems come back as ``{"error": "中文说明", "code": "..."}``, never as an exception.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..android import device_name
from . import prompts as prompts_mod
from . import commands as commands_mod
from . import registry, sessions, workdirs
from .api import config as api_config
from .api import proxy_ops, service as api_service
from . import model_catalog
from .installs import InstallError, Installs, npm_latest
from .mcp_probe import NAME as MCP_NAME
from .mcp_probe import codex_models, codex_models_cache
from .prompts import Prompts
from . import runner as runner_mod
from .runner import RunError, Runs
from . import tmpdirs
from .tmpdirs import TmpDirs
from .fileview import FileView
from . import attachments as attach_mod
from .attachments import AttachError, Attachments
from . import anx_shim
from .workdirs import Recent

log = logging.getLogger(__name__)

FEATURE = "agents/1"
#: The reverse RPCs of ``agents/1`` (§13), the only ops the consoles and the gateway forward.
OPS: tuple[str, ...] = (
    "agent_info", "agent_install", "agent_install_job",
    "agent_sessions", "agent_sidebar", "agent_session_read", "agent_session_meta",
    "agent_run_open", "agent_run_send", "agent_run_read", "agent_run_answer", "agent_run_stop", "agent_run_close",
    "agent_run_list",
    "agent_dirs", "agent_prompts", "agent_prompt_save", "agent_prompt_preview",
    "agent_tmp_list", "agent_tmp_clean", "agent_models", "agent_model_check", "agent_binary_use",
    "agent_file_stat", "agent_file_read", "agent_commands",
    "agent_attach_begin", "agent_attach_put", "agent_attach_drop", "agent_scratch",
    *api_service.OPS,
    *proxy_ops.OPS,
)
READ_WAIT_S = 20.0
#: How long a forwarded call may take before the caller gives up waiting (it is never cancelled).
CALL_TIMEOUT_S = {"agent_info": 45.0, "agent_install": 45.0, "agent_sessions": 45.0, "agent_session_read": 45.0,
                  "agent_run_open": 60.0, "agent_api_test": 45.0, "agent_api_models": 45.0,
                  "agent_models": 45.0, "agent_model_check": 60.0,
                  "model_proxy_account_login": 180.0, "model_proxy_account_quota": 60.0,
                  "model_proxy_account_refresh": 60.0}
DEFAULT_TIMEOUT_S = 30.0
SWEEP_EVERY_S = 6 * 3600.0
#: how long a run waits for the target device's scratch folder (gateway mode) before it goes on without one (the
#: gateway gives the device 20 s)
SCRATCH_TIMEOUT_S = 25.0
NO_GATEWAY_NOTE = "无网关：ask_user / 邮件暂不可用，对话本身不受影响"
#: The owner's mail to a run's address as a new turn of that run (docs/agent-chat.md §10): the reverse RPC the
#: gateway calls (``agent_mail_notice``), the feature announcing it, and how long a turn that just ended leaves
#: the console's own send queue (§21) to go first.
MAIL_FEATURE = "agent_mail/1"
MAIL_GRACE_S = 2.0
_MAIL_JOB = re.compile(r"w_[0-9a-f]{20}")
#: the permission modes a session's metadata may keep as the owner's own choice (docs/agent-chat.md §5): what a reload,
#: another window, a mail reopen or a resume continue with -- ``full`` included, the owner chose it for this session
OWNER_PERMISSIONS = ("ask", "edits", "readonly", "full")
GATE_NOTE = ("这个会话选的是「完全信任」，但这台设备现在不允许远程使用完全信任（agents.allow_full_remote），"
             "这次按「需要审批」运行；设备允许后会恢复")
#: Projects (docs/projects.md §4.2): the reverse RPCs only the gateway calls (never among :data:`OPS`), the feature
#: announcing them, and the wire formats of schemas/project-wire.v1.json
PROJECT_FEATURE = "agent_project/1"
PROJECT_OPS = ("agent_project_join", "agent_project_leave", "agent_project_notice")
#: what a caller may never set on a project call (the device decides them itself, §4.2)
PRIVATE_FIELDS = ("_remote", "via", "auto_approve")
PROJECT_FALLBACKS = ("ask", "edits")
#: How much a permission mode lets a run do without the owner (projects: never more than granted, §8.4).
_PERMISSION_RANK = {"full": 3, "edits": 2, "ask": 1}
#: ``project_ack waiting`` at most this often per turn (§8.2)
PROJECT_WAITING_EVERY_S = 5.0
#: A ``project_ack`` started / failed / ended the gateway could not be reached for is sent again after these delays
#: (about an hour in all): a lost ``started`` would let the lease run out and the messages go out a second time, a
#: lost ``ended`` would keep the member "in a turn" and the device's project turns full (docs/projects.md §6.2).
PROJECT_ACK_RETRY_S = (2.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 600.0, 600.0, 600.0, 600.0)
#: ``project_ack ended``'s ``final_text`` at most (UTF-8 bytes, §6.4)
FINAL_TEXT_MAX = 16 * 1024
_PROJECT_JOB = re.compile(r"pj_[0-9a-f]{20}")
_PROJECT_ID = re.compile(r"p_[0-9a-f]{12}")
_MEMBER_ID = re.compile(r"m_[0-9a-f]{12}")
_LEASE_ID = re.compile(r"pl_[0-9a-f]{20}")
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def call_timeout(op: str, params: dict | None = None) -> float:
    """How long a relay waits for ``op`` (a long poll's own wait plus 10 s)."""
    if op == "agent_run_read":
        try:
            wait = float((params or {}).get("wait") or 0)
        except (TypeError, ValueError):
            wait = 0.0
        return max(0.0, min(wait, READ_WAIT_S)) + 10.0
    return CALL_TIMEOUT_S.get(op, DEFAULT_TIMEOUT_S)


def configured_workspaces(root: Path) -> list[dict]:
    """The work folders this device registered with its gateway (``cloud.workspaces``; the device plugin's
    ``default_workdir`` when none are listed): ``[{name, path}]``. Never raises."""
    try:
        from .. import paths, sections
        data = paths.read_config(Path(root))
    except Exception:  # noqa: BLE001
        return []
    cloud = data.get("cloud") if isinstance(data.get("cloud"), dict) else {}
    entries = cloud.get("workspaces")
    if not isinstance(entries, dict):
        try:
            services = sections.plugin_entries(data)
            settings = {**services.get("workspace", {}).get("settings", {}),
                        **services.get("device", {}).get("settings", {})}
        except Exception:  # noqa: BLE001
            settings = {}
        default = settings.get("default_workdir")
        entries = {"default": default} if isinstance(default, str) and default else {}
    out = []
    for name, value in entries.items():
        path = value.get("path") if isinstance(value, dict) else value
        if isinstance(path, str) and path:
            resolved = (Path(root) / os.path.expanduser(path)).resolve()
            if resolved.is_dir():
                out.append({"name": str(name), "path": str(resolved)})
    return out


#: Agent Nexus tools that only read (claude readonly / ask: allowed without a prompt). exec_wait only
#: waits for and reads a command that was already approved. Tools the gateway keeps behind toolsearch
#: (curr_time, device_info, ...; design.md §20.1) still pass when called by name; through tooluse
#: they ask, like any tooluse call.
READ_TOOLS = ("device_list", "curr_time", "device_info", "exec_wait", "file_read", "file_list", "file_stat", "file_glob",
              "file_grep", "view_image", "mail_inbox", "mail_read", "mail_who", "mail_status", "mcplist", "mcpdetail",
              "toolsearch", "file_copy_status", "file_copy_list")
#: Agent Nexus tools that edit files on the workspace's device (gateway mode, ``edits``: without a prompt).
EDIT_TOOLS = ("file_write", "edit_file", "patch_file")
ATTACHED = ("local", "gateway_config", "gateway_account", "both")
#: the 本机 MCP cannot serve the gateway's tools in these states: a run that depends on it is warned
LOCAL_DOWN = ("off", "exposed", "not_joined", "revoked", "locked", "gateway_old", "device_access_off", "rejected")


def can_attach(nx: dict | None) -> bool | None:
    """Whether a run of this CLI gets an Agent Nexus connector (None: cannot tell)."""
    if not nx:
        return None
    if nx.get("state") in ("unknown", "name_taken"):
        return None  # name_taken: the user's own "agent-nexus" (whatever it is) -- the context stays generic
    if nx.get("state") in ("gateway_config", "gateway_account"):
        return True
    if nx.get("local_state") in LOCAL_DOWN:
        return nx.get("state") == "both"
    return nx.get("state") in ATTACHED or nx.get("attach") in ("flags", "inprocess")


def connector_name(nx: dict | None) -> str:
    """The one connector a run is told to use ("" when unknown or there is none)."""
    if not nx or nx.get("state") == "unknown" or not can_attach(nx):
        return ""
    return str(nx.get("use") or "")


def approved_tools(permission: str, mode: str = "gateway") -> list[str] | None:
    """The Agent Nexus tools a run may call without a prompt in ``permission`` mode (None: all of them, ``full``).

    Never exec_command / write_stdin / keyboard / mouse / tooluse / use_device / file_copy outside ``full``: they
    run on the device's builtin, outside any CLI sandbox. ``edits`` adds the file edit tools only in gateway mode
    (in direct mode the CLI's own, sandboxed tools edit this computer's files)."""
    if permission == "full":
        return None
    tools = list(READ_TOOLS)
    if permission in ("ask", "edits"):
        tools += ["mail_send", "ask_user"]
    if permission == "edits" and mode == "gateway":
        tools += list(EDIT_TOOLS)
    return tools


def claude_allowed(prefix: str, permission: str, mode: str = "gateway") -> list[str]:
    """``--allowedTools`` for the connector's tools in ``permission`` mode (full: everything is allowed anyway);
    always an explicit list, never the whole server."""
    tools = approved_tools(permission, mode)
    if not prefix or tools is None:
        return []
    return [prefix + tool for tool in tools]


def mcp_hint(nx: dict | None, v: dict) -> str:
    """The ``nexus_mcp`` fragment's text: the connector to use and the ready workspace (needs a handle)."""
    tail = (f"工作区已经为你选好：workspace_id=\"{v.get('handle')}\"，指向 {v.get('target_device')} 上的 "
            f"{v.get('target_workdir')}；调用它的设备工具、mail_*、ask_user、file_copy 时每次都带上这个 workspace_id，"
            f"不需要先调用 device_list / use_device。传 workdir 或路径时用 {v.get('target_workdir')} 下的绝对路径。")
    name = connector_name(nx)
    if not name:
        if nx and nx.get("state") not in ("unknown", None) and not can_attach(nx):
            return ""
        return ("如果你有 Agent Nexus 的 MCP 工具（含 device_list / use_device / mail_send），只用其中一个连接器，"
                "不要重复调用；" + tail)
    prefix = nx.get("tool_prefix") or ""
    if nx.get("acp_pending"):
        return (f"本次对话尝试接入 Agent Nexus MCP（连接器 {name}）；如果你的工具里没有它，说明这个 Agent 接不了，"
                "就不要调用这些工具。" + tail)
    lead = "本次对话临时接入了本机 Agent Nexus MCP" if nx.get("shadowed") else "本次对话已接入 Agent Nexus MCP"
    head = f"{lead}（连接器 {name}" + (f"，工具名前缀 {prefix}" if prefix else "") + "）。"
    if nx.get("shadowed"):
        shadowed = nx["shadowed"]
        head += (f"ChatGPT 账户连接器 {shadowed}（codex_apps 下的 {shadowed}.* 工具）指向同一个网关，但它的调用需要审批，"
                 f"在这里会被拒绝（它的工具列表也可能过时）：只用 {name} 的工具，不要调用 {shadowed}.*。")
    elif nx.get("also"):
        head += f"另有 {'、'.join(nx['also'])} 指向同一个网关，只用 {name}，不要重复调用。"
    ours = bool(nx.get("attach")) or nx.get("state") == "local" or \
        (nx.get("state") == "both" and not nx.get("swapped"))
    if ours and nx.get("local_state") not in (None, "ready"):
        head += f"注意：本机 MCP 现在不可用（{nx.get('local_reason')}），恢复前这些工具只会返回状态。"
    return head + tail


def folder_hint(v: dict, *, scratch: bool) -> str:
    """The ``workdir`` fragment's text (``$folder_hint``): the project folder and the session's scratch folder
    (``$tmpdir``, docs/agent-chat.md §8), or -- no project folder here (none chosen, or it is on another device) --
    that the CLI's own folder is the scratch folder, and what the real target is."""
    internal = "其中的 .anx/ 是 Agent Nexus 的内部文件，不要动"
    keep = "删除会话时它会一起被删除"
    if v.get("mode") == "gateway":
        target = f"项目是 {v.get('context_device')} 上的 {v.get('context_workdir')}，见下文"
        if scratch:
            text = (f"- 当前目录 {v.get('tmpdir')} 是本会话在 {v.get('device')} 上的草稿文件夹，不是项目（{target}）："
                    f"在 {v.get('device')} 上的草稿和中间文件放这里，{internal}。")
        else:  # an older session kept in the folder its CLI is bound to: the cwd is that folder, not the scratch one
            text = (f"- 当前目录是 {v.get('workdir')}，不是项目（{target}）。在 {v.get('device')} 上的草稿和中间文件"
                    f"放到本会话的文件夹 {v.get('tmpdir')}，不要写进当前目录；{internal}。")
        if v.get("target_scratch"):
            text += (f"\n- {v.get('context_device')} 上的临时文件放到 {v.get('target_scratch')}，"
                     "不要放进项目目录或主目录。")
        return text
    if scratch:
        return (f"- 这次没有选项目目录。当前目录 {v.get('tmpdir')} 是本会话的草稿文件夹：草稿、下载、中间文件都放这里，"
                f"不要写进主目录或系统临时目录；{internal}。用户要处理别处的文件时用绝对路径。{keep}，"
                "要保留的结果告诉用户位置。")
    return (f"- 工作目录是 {v.get('workdir')}。项目文件在这里读写；目录之外的东西不要改，除非用户明确要求。\n"
            f"- 草稿、日志、下载、构建中间产物、一次性脚本放到本会话的文件夹 {v.get('tmpdir')}，不要写进工作目录、"
            f"主目录或系统临时目录；{internal}。{keep}，要保留的结果移到工作目录，或告诉用户位置。")


#: 本机 MCP states in which ``anx`` cannot reach other devices for a long while (lock and offline pass: they may
#: change mid-run, so the hint stays)
NO_DEVICES_CLI = ("off", "exposed", "not_joined", "revoked", "rejected", "device_access_off", "gateway_old")


def devices_cli_hint(*, kind: str, adapter: str, permission: str, runnable: bool, local_state: str,
                     windows: bool = os.name == "nt") -> str:
    """The ``devices_cli`` fragment's text: the ``anx`` commands for other devices, or "" when the run cannot use
    them (an API model, no private anx, the 本机 MCP off / not joined, a read-only run, Codex outside full mode:
    its sandbox blocks loopback).

    The --stdin example follows the shell the CLI runs commands in: bash's heredoc, also for Claude Code on
    Windows (Git Bash); PowerShell's here-string for the other CLIs on Windows, with ``$OutputEncoding`` set to
    UTF-8 first -- Windows PowerShell 5.1 pipes to a native program as ASCII and turns non-ASCII into '?'. The
    text never holds ``%``, ``!`` or a newline (a batch-launched CLI would mangle them)."""
    if adapter == "api" or not runnable or local_state in NO_DEVICES_CLI or permission == "readonly":
        return ""
    if adapter == "codex-exec" and permission != "full":
        return ""
    if windows and kind != "claude":
        example = ("PowerShell：`$OutputEncoding=[Text.UTF8Encoding]::new(); @'<换行>命令<换行>'@ | anx exec nas "
                   "--stdin`，@' 和 '@ 各占一行；不设 $OutputEncoding 中文变成 ?")
    else:
        example = "`anx exec nas --stdin <<'EOF'`"
    # run_in_background is Claude Code's Bash parameter; the other CLIs' shell calls time out on their own.
    if kind == "claude":
        long_jobs = "长任务用 run_in_background 或 --detach；完整会话号原样传给 `anx wait` / `anx kill`"
    else:
        long_jobs = "长任务加 --detach；完整会话号原样传给 `anx wait` 接着等或 `anx kill` 结束"
    return ("经本机客户端操作其他设备：`anx devices` 列出设备；"
            "`anx exec <设备> [--shell S] [--cwd 目录] [--workspace 绝对目录] [--timeout 秒] -- <命令>` "
            f"在那台设备上运行，输出和退出码原样返回（{long_jobs}）；远程写入先显式指定 --workspace，--cwd 仅指定起始目录；"
            "`anx cp <设备>:<路径> <设备>:<路径>` 复制文件或文件夹。设备用名称或ID；含引号、$、反斜杠或通配符时"
            f"用 --stdin 传原文（如 {example}），免得本地 shell 先展开。")


def shadow_hint(nx: dict | None) -> str:
    """Without a handle (no gateway): only the warning that a Codex account connector's tools are refused here."""
    if not nx or not nx.get("shadowed"):
        return ""
    shadowed = nx["shadowed"]
    return (f"ChatGPT 账户连接器 {shadowed}（codex_apps 下的 {shadowed}.* 工具）的调用需要审批，在这里会被拒绝，"
            f"不要调用 {shadowed}.*；需要 Agent Nexus 工具时用连接器 {connector_name(nx) or MCP_NAME}。")


#: a saved catalog older than this is answered as ``stale`` and asked again in the background
MODELS_TTL_S = 600.0
#: a failed or empty ``model/list`` is not asked again for this long; ``fresh`` re-asks at most this often
MODELS_RETRY_S = 60.0
#: the binaries the console chose (``agent_binary_use``, §16.7): ``{kind: path}`` in ``<root>/.anx/``
BINARY_CHOICE_FILE = "agent-binaries.json"


def _cli_default_model(kind: str, home: Path, env: dict) -> str | None:
    """The model a CLI uses by its own settings (codex ``config.toml`` ``model``, Claude ``settings.json``
    ``model``): non-credential files, read for the menu's "默认模型（X）"."""
    try:
        if kind == "codex":
            import tomllib
            base = Path(env.get("CODEX_HOME") or Path(home) / ".codex")
            value = tomllib.loads((base / "config.toml").read_text(encoding="utf-8-sig")).get("model")
        elif kind == "claude":
            import json
            value = json.loads((Path(home) / ".claude" / "settings.json").read_text(encoding="utf-8-sig")).get("model")
        else:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return value if registry.model_ok(value) else None


def _cli_default_effort(kind: str, home: Path, env: dict) -> str | None:
    """The reasoning effort a CLI uses by its own settings (codex ``config.toml`` ``model_reasoning_effort``, Claude
    ``settings.json`` ``effortLevel``), for the menu's "默认（X）"."""
    try:
        if kind == "codex":
            import tomllib
            base = Path(env.get("CODEX_HOME") or Path(home) / ".codex")
            value = tomllib.loads((base / "config.toml").read_text(encoding="utf-8-sig")).get("model_reasoning_effort")
        elif kind == "claude":
            import json
            value = json.loads((Path(home) / ".claude" / "settings.json").read_text(encoding="utf-8-sig")).get("effortLevel")
        else:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return value if registry.effort_ok(value) else None


def codex_writable_roots(home: Path, env: dict) -> list[str]:
    """``sandbox_workspace_write.writable_roots`` of the user's codex ``config.toml`` (kept when a chat run adds the
    session folder to them: ``-c`` replaces the whole list)."""
    try:
        import tomllib
        base = Path(env.get("CODEX_HOME") or Path(home) / ".codex")
        value = tomllib.loads((base / "config.toml").read_text(encoding="utf-8-sig"))
        roots = (value.get("sandbox_workspace_write") or {}).get("writable_roots") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [r for r in roots if isinstance(r, str) and r.strip()][:32] if isinstance(roots, list) else []


#: what a session list shows for a session that works in its own folder (no project folder chosen)
SCRATCH_LABEL = "会话文件夹"


def _where(context: Any, cwd: Any, chats: Path) -> str | None:
    """What a session list shows as a session's folder instead of its cwd: ``设备:目录`` for a gateway session (the
    CLI's cwd is only its scratch folder there), :data:`SCRATCH_LABEL` for one in its own folder; None: the cwd."""
    if isinstance(context, dict) and context.get("workdir"):
        return f"{context.get('name') or context.get('device') or ''}:{context['workdir']}"
    if tmpdirs.key_of(cwd, chats):
        return SCRATCH_LABEL
    return None


def _error(message: str, code: str, **extra: Any) -> dict:
    return {"error": message, "code": code, **extra}

def _host_name() -> str:
    """This machine's name; on Android the device's own name (``gethostname`` is ``localhost`` there)."""
    return device_name() or socket.gethostname()



def _wants_full(project: Any) -> bool:
    """Whether the project asked for full trust (before this device's setting): the reason reported when the device
    says no (§8.1). Through remote_handlers this is already false, so the reason only shows for local calls."""
    return isinstance(project, dict) and project.get("full") is True

class AgentHub:
    """``root``: the anx root (``.anx/agents/*`` lives there). ``account``: () -> the run-as account or None.
    ``gateway``: async (op, args) -> dict, a ``hub_call`` to this device's gateway, or None; it returns None
    (or raises) when the gateway is unreachable or too old. ``device``: () -> ``{id, name, gateway}`` of this
    device. ``workspaces``: () -> ``[{name, path}]`` (default: :func:`configured_workspaces`).
    ``allow_full_remote``: () -> whether this device allows remote full trust now (``agents.allow_full_remote``,
    read on every project turn, docs/projects.md §8.1); a bool is taken as a constant."""

    def __init__(self, root: Path, *, account: Callable[[], Any] | None = None,
                 gateway: Callable[[str, dict], Awaitable[dict | None]] | None = None,
                 device: Callable[[], dict] | None = None, workspaces: Callable[[], list[dict]] | None = None,
                 config: Callable[[], dict] | None = None, runs: Runs | None = None, mcp_link: Any = None,
                 allow_full_remote: Callable[[], bool] | bool | None = None, storage=None):
        self.root = Path(root)
        self.storage = storage
        if allow_full_remote is None or isinstance(allow_full_remote, bool):
            fixed = allow_full_remote is not False
            allow_full_remote = lambda: fixed
        self.allow_full_remote: Callable[[], bool] = allow_full_remote
        self.account = account or (lambda: None)
        self.gateway = gateway
        self.device = device or (lambda: {"id": "", "name": _host_name(), "gateway": ""})
        self.workspaces = workspaces or (lambda: configured_workspaces(self.root))
        #: the 本机 MCP's link (agents/mcp_link.MCPLink): which Agent Nexus connector each run uses; None: none
        self.mcp_link = mcp_link
        self._config = config or (lambda: registry.load_config(self.root))
        self.meta = sessions.SessionMeta(self.root)
        self.recent = Recent(self.root)
        self.prompts = Prompts(self.root, context_defaults=self._prompt_defaults)
        self.installs = Installs(self.definitions, on_done=lambda kind, _job: registry.invalidate(kind))
        self.runs = runs or Runs(self.definitions, account=self.account, roots=self._roots)
        self.runs.on_session = self._on_session
        self.runs.on_close = self._on_close
        self.runs.on_turn_end = self._on_turn_end
        self.runs.on_waiting = self._on_waiting
        #: rid -> what waits for that run's turn to end: the owner's mail ({"job": id} | {"prompt": text}, §10) and
        #: project jobs ({"project": job id, project_id, member_id}, docs/projects.md §6.2); one kind per turn
        self._mail: dict[str, list[dict]] = {}
        #: Runs whose waiting mail is being started now (:meth:`_mail_drain`): one drain per run at a time.
        self._draining: set[str] = set()
        #: (kind, session id) of project members being reopened for a delivery (one reopen at a time)
        self._reopening: set[tuple[str, str]] = set()
        #: the job a reopen was started for, and jobs told while it runs (they follow it, §6.2)
        self._reopening_job: dict[tuple[str, str], str] = {}
        self._reopen_waiting: dict[tuple[str, str], list[dict]] = {}
        self._mail_tasks: set[asyncio.Task] = set()
        #: rid -> the key of the session folder the run uses (~/.agent-nexus/chats/<key>, §8)
        self._keys: dict[str, str] = {}
        self.tmp = TmpDirs(self.root, home=lambda: self._home(self._account()), active=self._active_keys,
                           alive=self._folder_alive,
                           cache_home=self._storage_cache_home if storage and storage.active.cache_directory else None)
        # paths named in chat messages: stat / preview / image / download (§17); the per-run folders of 0.8.34 (their
        # attachments named in older transcripts) until the sweep removes them, 7 days after their run closed
        self.files = FileView(lambda: self._home(self._account()), self._state_dirs,
                              lambda: [str(self.tmp.base)] + ([str(self.tmp.legacy)] if self.tmp.legacy.is_dir() else []))
        # files the console uploads for a message (§18), in the session folder's .anx/attachments
        self.attachments = Attachments(lambda: self.tmp.base, owner=self._attach_owner)
        #: stage (a session folder key) -> {kind, at, session, fresh}: folders handed out for the attachments of a
        #: chat with no run yet (``session``: the session it is the folder of; ``fresh``: made for a new chat)
        self._stages: dict[str, dict] = {}
        #: API providers as agents (§16.4): kinds ``api:<provider>/<model>``, in-process runs
        self.api = api_service.ApiAgents(self.root, config=self._config, gateway=self._gateway_call,
                                         env=lambda: self._env(self._account()))
        self.proxy_ops = proxy_ops.ProxyOps(self.root, api_agents=self.api)
        self._sweeper: asyncio.Task | None = None
        self._last_sweep = 0.0
        self._releases: set[asyncio.Task] = set()
        #: the last good model catalog per (account, kind, CLI version), on disk (§16.7)
        self.catalog = model_catalog.Catalog(self.root)
        #: (account, kind, version) -> (asked at, error): a failed ``model/list`` is not asked again for MODELS_RETRY_S
        self._models_tried: dict[tuple, tuple[float, str]] = {}
        #: (account, kind, version) -> (asked at, entry): a ``model/list`` that answered only some pages
        self._models_partial: dict[tuple, tuple[float, dict]] = {}
        #: agent-binaries.json: parsed once per change, written one change at a time
        self._choices_cache: tuple | None = None
        self._choices_lock = asyncio.Lock()
        self._models_locks: dict[tuple, asyncio.Lock] = {}
        self._models_refresh: dict[tuple, asyncio.Task] = {}
        #: (kind, resume id) -> [lock, users]: opens of one session take turns, so a second one (two tabs, the cloud
        #: and the local console at once) finds the first one's run and attaches instead of starting a second CLI
        self._open_locks: dict[tuple[str, str], list] = {}

    # -- context -------------------------------------------------------------------------------------------
    def definitions(self) -> dict[str, registry.AgentDef]:
        """The CLIs and the enabled API models (``api:<provider>/<model>``)."""
        return {**self.cli_definitions(), **self.api.defs()}

    def cli_definitions(self) -> dict[str, registry.AgentDef]:
        try:
            defs = registry.definitions(self._config())
        except Exception:
            log.exception("agents: reading agents.custom failed")
            defs = registry.definitions()
        # a binary the console chose (agent_binary_use): above agents.custom's path and the automatic choice
        for kind, path in self._binary_choices().items():
            if kind in defs and isinstance(path, str) and path:
                defs[kind] = replace(defs[kind], path=path, path_source="console")
        return defs

    def _binary_choices(self) -> dict:
        """``{kind: path}`` chosen in the console (``<root>/.anx/agent-binaries.json``), parsed again only when the
        file changes (definitions() asks on almost every op)."""
        path = self.root / ".anx" / BINARY_CHOICE_FILE
        try:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            return {}
        cached = getattr(self, "_choices_cache", None)
        if cached is not None and cached[0] == stamp:
            return dict(cached[1])
        try:
            import json
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        data = data if isinstance(data, dict) else {}
        self._choices_cache = (stamp, data)
        return dict(data)

    def _account(self) -> Any:
        try:
            return self.account()
        except Exception:
            log.exception("agents: resolving the run-as account failed")
            return None

    def _env(self, account: Any = None) -> dict:
        if account is not None:
            return account.env()
        from .. import agent_cli
        return agent_cli.user_env()

    @staticmethod
    def _popen(account: Any) -> dict | None:
        return account.popen_args() if account is not None else None

    def _storage_cache_home(self) -> Path:
        account = self._account()
        return self.storage.cache_home(self._home(account), account)

    def _home(self, account: Any = None, env: dict | None = None) -> Path:
        if account is not None and getattr(account, "home", None):
            return Path(account.home)
        env = env if env is not None else self._env(None)
        home = env.get("USERPROFILE") if os.name == "nt" else None
        return Path(home or env.get("HOME") or Path.home())

    def _active_keys(self) -> set[str]:
        """The session folders live runs use (never cleaned)."""
        live = set(self.runs.runs)
        return {key for rid, key in list(self._keys.items()) if rid in live}

    def _folder_alive(self, item: dict) -> bool:
        """A session folder whose session still exists (its metadata is still there and names this folder): kept
        by the sweep, removed only with the session (§8)."""
        kind, session = item.get("kind") or "", item.get("session") or ""
        if not kind or not session:
            return False
        entry = self.meta.get(kind, session)
        return bool(entry) and entry.get("chat") in (None, "", item.get("key"))

    def _run_key(self, run) -> str:
        return self._keys.get(run.rid, "")

    def _attach_owner(self) -> tuple[int, int] | None:
        account = self._account()
        if account is None or getattr(account, "session", None) is not None:
            return None
        uid, gid = getattr(account, "uid", None), getattr(account, "gid", None)
        return (int(uid), int(gid)) if isinstance(uid, int) and isinstance(gid, int) else None

    def _workspaces(self) -> list[dict]:
        try:
            return [w for w in (self.workspaces() or []) if isinstance(w, dict) and w.get("path")]
        except Exception:  # noqa: BLE001
            return []

    def _root_entries(self, *, drives: bool | None = None) -> list[dict]:
        """Where a work folder may be picked and run: the run-as account's HOME, the registered workspaces and, on
        Windows, every drive root (what the device's file share exposes anyway)."""
        account = self._account()
        return workdirs.default_roots(str(self._home(account)), self._workspaces(), drives=drives)

    def _roots(self) -> list[str]:
        return [root["path"] for root in self._root_entries()]

    def _state_dirs(self) -> list[str]:
        """Agent Nexus' own state (keys, device credentials): never a work folder."""
        return [str(self.root / ".anx"), str(self.root / ".mcp-manager")]

    async def _workdir_ok(self, workdir: str, kind: str, resume_id: str = "") -> dict | None:
        """None when ``workdir`` may be used, else the error. Allowed: inside the roots, or exactly a folder this
        device already ran a CLI in (a recent folder, the recorded folder of the session being resumed or of another
        discovered session of this CLI) -- the CLI ran there already, so it adds no reach. Never Agent Nexus' own
        state folders, nor what :func:`workdirs.cwd_refused` refuses (a drive or file system root, a system folder,
        a folder that contains Agent Nexus' root other than HOME): those also defeat the exceptions, whose folders
        come from transcripts anything writing HOME can forge. The roots (drive enumeration, realpath) are worked
        out in a thread: a stale network drive must not stall the event loop."""
        for denied in self._state_dirs():
            if workdirs.allowed(workdir, [denied]):
                return _error(f"不能把 Agent Nexus 自己的数据目录当作工作目录：{workdir}", "workdir_not_allowed")
        account = self._account()
        env = self._env(account)
        home = self._home(account, env)
        why = await asyncio.to_thread(workdirs.cwd_refused, workdir, [self.root, home], [home])
        if why:
            return _error(f"不能把{why}当作工作目录：{workdir}（请选它下面的具体项目目录）", "workdir_not_allowed")
        base = self.tmp.base
        if workdirs.allowed(workdir, [base.parent]):  # ~/.agent-nexus and below
            if tmpdirs.key_of(workdir, base) and not os.path.islink(workdir):
                return None  # a session's own folder (§8): made by us, in the run-as HOME
            rel = Path(os.path.relpath(os.path.abspath(workdir), str(base))).parts
            if not rel or rel[0] == ".." or len(rel) < 2 or rel[1] == tmpdirs.INTERNAL:
                # ~/.agent-nexus itself, its chats folder, a session's .anx (our files): never a project
                return _error(f"不能把 Agent Nexus 的会话文件夹或它的内部目录当作工作目录：{workdir}",
                              "workdir_not_allowed")
        roots = await asyncio.to_thread(self._roots)
        if await asyncio.to_thread(workdirs.allowed, workdir, roots):
            return None
        try:
            recent = [item["path"] for item in await asyncio.to_thread(self.recent.list, limit=50, existing=True)]
        except (OSError, ValueError):
            recent = []
        if workdirs.allowed(workdir, (), recent):
            return None
        defs = {k: d for k, d in self.cli_definitions().items() if k == kind}
        if defs:
            try:
                if resume_id:
                    found = await asyncio.to_thread(sessions.find, defs, home, kind, resume_id, env=env)
                    ran = [c for c in [(found or {}).get("cwd"), *((found or {}).get("cwds") or [])] if c]
                    if ran and workdirs.allowed(workdir, (), ran):
                        return None
                listed = await asyncio.to_thread(sessions.discover, defs, home, kind=kind, limit=200, env=env)
                if workdirs.allowed(workdir, (), [s.get("cwd") for s in listed if s.get("cwd")]):
                    return None
            except Exception:  # noqa: BLE001 - an unreadable transcript only means no exception
                log.debug("agents: listing sessions for the workdir check failed", exc_info=True)
        where = "执行账户的主目录、已登记的工作区" + ("、各磁盘里的目录" if workdirs.WINDOWS else "")
        return _error(f"工作目录不在允许的范围内：{workdir}（可选：{where}，以及本机 CLI 用过的目录；"
                      "其他位置请先登记为工作区）", "workdir_not_allowed")

    def _device(self) -> dict:
        try:
            info = dict(self.device() or {})
        except Exception:  # noqa: BLE001
            info = {}
        info.setdefault("name", _host_name())
        info.setdefault("id", "")
        info.setdefault("gateway", "")
        return info

    def _local_mcp(self) -> Any:
        return getattr(self.mcp_link, "local", None) if self.mcp_link is not None else None

    def _console_url(self) -> str | None:
        """``http://127.0.0.1:<port>``: the console this hub runs in (None without a 本机 MCP to reach)."""
        local = self._local_mcp()
        url = getattr(local, "url", None) if local is not None else None
        if not isinstance(url, str) or not url.endswith("/mcp"):
            return None
        return url[:-len("/mcp")]

    def _local_mcp_state(self) -> str:
        local = self._local_mcp()
        if local is None:
            return "off"
        try:
            return str(local.state())
        except Exception:  # noqa: BLE001
            return "unknown"

    def _prompt_defaults(self) -> dict:
        info = self._device()
        return {"device": info.get("name") or "", "device_id": info.get("id") or "", "gateway": info.get("gateway") or "",
                "owner": info.get("owner") or ""}

    async def _gateway_call(self, op: str, args: dict) -> dict | None:
        """``hub_call`` to the gateway; None when there is none (not joined, offline, too old) or it failed."""
        return (await self._gateway_try(op, args))[0]

    async def _gateway_try(self, op: str, args: dict) -> tuple[dict | None, bool]:
        """:meth:`_gateway_call` and whether the gateway answered at all (False: none, unreachable, it raised)."""
        if self.gateway is None:
            return None, False
        try:
            result = await self.gateway(op, args)
        except Exception as exc:  # noqa: BLE001 - no gateway is a normal state for 本机
            log.info("agents: gateway %s unavailable (%s)", op, exc)
            return None, False
        return (result if isinstance(result, dict) else None), True

    # -- hooks from the runs -----------------------------------------------------------------------------------
    def _on_session(self, run) -> None:
        session_id = run.session_id
        if not session_id:
            return
        try:
            fresh = not getattr(run.opts, "resume_id", None)  # a resumed session keeps the CLI's own title
            context = run.context or {}
            fork = getattr(run.adapter, "forked_from", None)
            author = context.get("author")
            if author and fork and fork != session_id and self.meta.get(run.kind, fork).get("author") != author:
                author = None
            self.meta.set(run.kind, session_id, managed=True, rid=run.rid, address=run.address or None,
                          **self._chosen_meta(run),
                          context=self._meta_context(run.context), peer_owner=context.get("peer_owner"),
                          peer_model_binding=context.get("peer_model_binding"), author=author,
                          model=getattr(run.opts, "model", "") or None,
                          effort=getattr(run.opts, "effort", "") or None,
                          chat=self._run_key(run) or None,
                          scratch_on=context.get("context_device_id") if context.get("target_scratch") else None,
                          handle={"handle": context.get("handle"), "device": context.get("handle_device"),
                                  "name": context.get("handle_device_name")}
                          if context.get("handle") and not context.get("peer_owner") else None,
                          **({"first_prompt": getattr(run, "last_shown", "") or run.last_prompt} if fresh and run.last_prompt else {}))
            forked = getattr(run.adapter, "forked_from", None)
            if forked and forked != session_id:
                # "分叉继续" (§5): the run follows the new thread; the source session is no longer this run's, and the
                # fork keeps the name the user gave it
                source = self.meta.get(run.kind, forked)
                self.meta.set(run.kind, forked, rid=None)
                # the list nests the fork under its source (§3) also for CLIs whose files do not name the parent
                self.meta.set(run.kind, session_id, forked_from=forked)
                if source.get("alias") and not self.meta.get(run.kind, session_id).get("alias"):
                    self.meta.set(run.kind, session_id, alias=source["alias"])
        except (OSError, ValueError):
            log.warning("agents: could not record session %s", session_id)
        if isinstance((run.context or {}).get("project"), dict):
            # a project's run (docs/projects.md §5.2, §5.5): its first session id, or a fork's -- the pointer
            # follows the run and the gateway hears of it
            forked = getattr(run.adapter, "forked_from", None)
            bound = run.context.get("project_bound")
            old = forked if forked and forked != session_id else (bound if bound and bound != session_id else None)
            self._project_bound(run, session_id, old)
        key = self._run_key(run)
        if key:
            try:
                self.tmp.update(key, session=session_id)
            except (OSError, ValueError):
                pass

    @staticmethod
    def _chosen_meta(run) -> dict:
        """The owner's permission choice as the session's metadata keeps it (docs/agent-chat.md §5); nothing for a run
        without one (a project member's run, whose turns follow the project: the owner's earlier choice stays)."""
        chosen = getattr(run, "chosen_permission", "") or ""
        if chosen not in OWNER_PERMISSIONS:
            return {}
        return {"permission": chosen, "permission_remote": bool(getattr(run, "chosen_remote", False))}

    def _stored_permission(self, kind: str, session_id: str, *, remote: bool) -> tuple[str | None, bool]:
        """``(the owner's stored choice for the session or None, whether the device's gate lowers it now)``: ``full``
        chosen or reused through ``remote_handlers`` needs agents.allow_full_remote to allow it at that moment."""
        entry = self.meta.get(kind, session_id) if session_id else {}
        chosen = entry.get("permission") if entry.get("permission") in OWNER_PERMISSIONS else None
        gated = chosen == "full" and (remote or entry.get("permission_remote") is True) and not self._allow_full()
        return chosen, gated

    @staticmethod
    def _meta_context(context: dict | None) -> dict | None:
        """What the session metadata keeps of a run's context: the gateway target, or None (direct: cleared)."""
        context = context or {}
        if context.get("mode") != "gateway":
            return None
        return {"device": context.get("context_device_id") or "", "workdir": context.get("context_workdir_raw") or "",
                "name": context.get("context_device") or ""}

    def _on_close(self, run) -> None:
        self._mail.pop(run.rid, None)  # the gateway tells its jobs again (ack timeout) and they reopen the session
        turn = (run.context or {}).pop("project_turn", None) if run.context else None
        if isinstance(turn, dict) and not turn.get("sending"):
            self._ack_later(turn, "ended")  # closed mid-turn: what it was given was delivered (§6.2)
        key = self._keys.pop(run.rid, "")
        try:
            if key and not run.own_tmpdir and key not in self._active_keys():
                self.tmp.close(key)
        except (OSError, ValueError):
            pass
        handle = (run.context or {}).get("handle")
        if handle:
            self._release_soon(handle)
        if run.session_id:
            try:  # the model the run ended on: switches made during the run (agent_run_send) included
                self.meta.set(run.kind, run.session_id, rid=None, model=getattr(run.opts, "model", "") or None,
                              effort=getattr(run.opts, "effort", "") or None, **self._chosen_meta(run))
            except (OSError, ValueError):
                pass

    def _busy(self, kind: str, session_id: str) -> bool:
        return self._live_run(kind, session_id) is not None

    def _live_run(self, kind: str, session_id: str):
        return next((run for run in self.runs.runs.values()
                     if not run.closed and run.kind == kind and session_id and run.session_id == session_id), None)

    async def _release(self, handle: str) -> None:
        """Tell the gateway the run's handle is done (its address is free again); best effort."""
        if not handle.startswith("peer-"):
            await self._gateway_call("agent_release", {"workspace_id": handle})

    def _release_soon(self, handle: str) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._release(handle))
        except RuntimeError:  # no loop (shutdown from a thread): the handle simply expires
            return
        self._releases.add(task)
        task.add_done_callback(self._releases.discard)

    # -- the owner's mail as a turn (docs/agent-chat.md §10) ----------------------------------------------------
    def mail_handlers(self) -> dict[str, Callable[[Any], Awaitable[dict]]]:
        """The reverse RPC only the gateway calls (feature :data:`MAIL_FEATURE`; never one of :data:`OPS`, so no
        console forwards it). It carries no mail: the turn's text comes from ``agent_mail_take``, which the gateway
        answers only for its own jobs of this device."""
        async def notice(params: Any = None) -> dict:
            try:
                return await self.agent_mail_notice(params if isinstance(params, dict) else {})
            except Exception as exc:  # noqa: BLE001 - a handler never raises to the wire
                log.exception("agents: agent_mail_notice failed")
                return {"accepted": False, "error": f"出错了：{exc}", "code": "internal"}
        return {"agent_mail_notice": notice}

    def _mail_run(self, addresses: set[str], handles: list[str]):
        """The live run of that mailbox address: by its workspace handle first, else by its address."""
        live = [run for run in self.runs.runs.values() if not run.closed]
        for handle in handles:
            for run in live:
                if handle and (run.context or {}).get("handle") == handle:
                    return run
        return next((run for run in live if run.address and run.address in addresses), None)

    def _mail_session(self, addresses: set[str], handles: list[str]) -> tuple[str, str, dict] | None:
        """(kind, session id, metadata) of the session that last ran as that address, its handle preferred."""
        best: tuple[int, float, str, str, dict] | None = None
        for key, entry in self.meta.all().items():
            kind, _, session_id = key.partition(":")
            if not session_id:
                continue
            known = {h.get("handle") for h in entry.get("handles") or [] if isinstance(h, dict)}
            by_handle = any(handle in known for handle in handles if handle)
            if not by_handle and entry.get("address") not in addresses:
                continue
            rank = (1 if by_handle else 0, float(entry.get("updated") or 0), kind, session_id, entry)
            if best is None or rank[:2] > best[:2]:
                best = rank
        return (best[2], best[3], best[4]) if best else None

    async def agent_mail_notice(self, params: dict) -> dict:
        """``{job_id, address, address_display, handles}`` from the gateway: the owner's mail (an answer to the
        run's ask_user, a reply) for a run of this chat. Answered at once; the turn starts in the background --
        now when the run is idle, when its turn ends when it is busy, or in the session reopened when its run
        is gone (a session the hub never ran as that address: ``code: no_run``)."""
        job_id = params.get("job_id")
        if not isinstance(job_id, str) or not _MAIL_JOB.fullmatch(job_id):
            return {"accepted": False, "error": "bad job_id", "code": "bad_request"}
        addresses = {str(params[name]) for name in ("address", "address_display")
                     if isinstance(params.get(name), str) and params[name]}
        handles = [h for h in params.get("handles") or [] if isinstance(h, str)][:5] \
            if isinstance(params.get("handles"), list) else []
        if not addresses:
            return {"accepted": False, "error": "address is required", "code": "bad_request"}
        run = self._mail_run(addresses, handles)
        if run is not None:
            queue = self._mail.setdefault(run.rid, [])
            if any(item.get("job") == job_id for item in queue):
                # Told again (the gateway's ack timeout): the run still holds it. Busy: after that turn. Idle
                # (the owner pressed stop on the turn it waited for): now -- the owner sent it, it must arrive.
                if run.busy:
                    return {"accepted": True, "state": "queued", "rid": run.rid}
                self._mail_soon(run, 0)
                return {"accepted": True, "state": "turn", "rid": run.rid}
            queue.append({"job": job_id})
            if run.busy:
                return {"accepted": True, "state": "queued", "rid": run.rid}
            self._mail_soon(run, 0)
            return {"accepted": True, "state": "turn", "rid": run.rid}
        found = self._mail_session(addresses, handles)
        if found is None:
            return {"accepted": False, "error": "这台设备上没有这个地址的对话", "code": "no_run"}
        self._mail_spawn(self._mail_reopen(*found, job_id))
        return {"accepted": True, "state": "reopen", "session_id": found[1]}

    def _mail_spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._mail_tasks.add(task)
        task.add_done_callback(self._mail_tasks.discard)

    def _mail_soon(self, run, delay: float) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if delay <= 0:
            self._mail_spawn(self._mail_drain(run))
        else:
            run.timers.append(loop.call_later(delay, lambda: self._mail_spawn(self._mail_drain(run))))

    def _on_turn_end(self, run, state: str) -> None:
        """A turn ended: the owner's mail that waited for it goes next (after the console's own queue had its
        chance, :data:`MAIL_GRACE_S`). Not after the owner pressed stop: then after the next turn, or when the
        gateway tells it again (its ack timeout, ``wake.ack_timeout_s``).

        A project turn ends with ``project_ack ended`` and its last answer (docs/projects.md §6.4)."""
        context = run.context or {}
        turn = context.get("project_turn")
        if isinstance(turn, dict):
            if turn.get("sending"):
                turn["ended"] = state  # it failed while being sent: the sender acks it
            else:
                context.pop("project_turn", None)
                self._ack_later(turn, "ended", final_text=self._final_text(run))
        if context.get("project_reset"):
            self._mail_spawn(self._reset_permission(run))
        if state != "stopped" and self._mail.get(run.rid):
            self._mail_soon(run, MAIL_GRACE_S)

    async def _mail_drain(self, run) -> None:
        """Start the run's waiting mail as one turn: the jobs' mail is taken from the gateway (read from now on,
        the agent has it in this prompt); mail read meanwhile (the notice of a call during the busy turn) is
        not sent again.

        One drain per run at a time: a notice told again while a drain waits on ``project_take`` would otherwise
        take the same messages into a second lease, find the run busy with the first and fail it (the gateway
        then holds them back). What arrives meanwhile stays queued for the drain after it, or the turn's end."""
        if run.rid in self._draining:
            return
        self._draining.add(run.rid)
        try:
            await self._mail_drain_once(run)
        finally:
            self._draining.discard(run.rid)
        queue = self._mail.get(run.rid)
        if queue and not run.busy and not run.closed:
            self._mail_soon(run, 0)

    async def _mail_drain_once(self, run) -> None:
        queue = self._mail.get(run.rid)
        if run.closed or not queue or run.busy:
            return
        if queue[0].get("project"):
            # one kind per turn (docs/projects.md §6.2): a project job is a turn of its own, with its own origin and
            # permission; what follows it waits for that turn to end
            await self._project_turn(run, queue.pop(0))
            return
        mail = [item for item in queue if not item.get("project")]
        queue[:] = [item for item in queue if item.get("project")]
        prompts = [item["prompt"] for item in mail if item.get("prompt")]
        jobs = [item["job"] for item in mail if item.get("job")]
        if jobs:
            taken = await self._gateway_call("agent_mail_take", {"job_ids": jobs})
            if taken is None or "error" in taken:
                log.info("agents: agent_mail_take failed for run %s: %s", run.rid, (taken or {}).get("error"))
            elif isinstance(taken.get("prompt"), str) and taken["prompt"]:
                prompts.append(taken["prompt"])
        if not prompts:
            return   # the project jobs behind it: the drain after this one
        prompt = "\n\n".join(prompts)
        if run.closed:
            log.warning("agents: run %s closed before the owner's mail could start a turn", run.rid)
            return
        try:
            await self.runs.send({"rid": run.rid, "prompt": prompt}, origin="mail")
        except RunError as exc:
            if exc.code == "busy" and not run.closed:  # the console sent a message first: after that turn
                self._mail.setdefault(run.rid, []).insert(0, {"prompt": prompt})
                return
            log.warning("agents: the owner's mail could not start a turn in run %s: %s", run.rid, exc)

    async def _mail_reopen(self, kind: str, session_id: str, entry: dict, job_id: str) -> None:
        """The run of that address is gone: open its session again (as the console does when the owner sends it
        a message) and start the mail there; the chat lists it as running and shows the turn when opened."""
        error = None
        try:
            run = self._live_run(kind, session_id)
            if run is None:
                account = self._account()
                env = self._env(account)
                cwd = entry.get("cwd")
                if not cwd and not api_config.is_api_kind(kind):
                    cli_defs = {k: d for k, d in self.definitions().items() if not api_config.is_api_kind(k)}
                    found = await asyncio.to_thread(sessions.find, cli_defs, self._home(account, env), kind,
                                                    session_id, env=env)
                    cwd = (found or {}).get("cwd")
                context = entry.get("context") if isinstance(entry.get("context"), dict) else None
                # the mode the owner chose for this session, full trust included (docs/agent-chat.md §5); a full
                # chosen from another device needs the device's gate now, else ask (and the chat says why)
                chosen, gated = self._stored_permission(kind, session_id, remote=False)
                permission = "ask" if gated or chosen is None else chosen
                if sessions.project_pointer(entry.get("project")):
                    # a project member's session follows its project (docs/projects.md §8): never more than its
                    # fallback; the owner's own choice is kept for when it leaves
                    snapshot = self._snapshot(entry.get("project_snapshot"))
                    permission = (snapshot or {}).get("fallback") or "ask"
                params: dict = {"kind": kind, "resume_id": session_id, "workdir": cwd or "", "permission": permission,
                                "permission_wanted": chosen or permission,
                                "permission_remote": entry.get("permission_remote") is True,
                                "context": {"mode": "gateway", "device": context["device"],
                                            "workdir": context["workdir"]} if context else {"mode": "direct"}}
                for name in ("model", "effort"):
                    if isinstance(entry.get(name), str) and entry[name]:
                        params[name] = entry[name]
                result = await self._open_one(params)
                if "error" in result:
                    error = str(result["error"])
                else:
                    run = self.runs.runs.get(str(result.get("rid") or ""))
            if run is not None and error is None:
                queue = self._mail.setdefault(run.rid, [])
                if not any(item.get("job") == job_id for item in queue):
                    queue.append({"job": job_id})
                if not run.busy:
                    await self._mail_drain(run)
                return
            error = error or "会话没能重新打开"
        except Exception as exc:  # noqa: BLE001 - reported to the gateway below
            log.exception("agents: reopening %s:%s for the owner's mail failed", kind, session_id)
            error = f"{type(exc).__name__}: {exc}"
        await self._gateway_call("wake_report", {"job_id": job_id, "state": "failed",
                                                 "error": f"没能重新打开会话：{error}"[:300]})

    # -- projects (docs/projects.md §4.2, §5, §6.2, §8) --------------------------------------------------------
    def _allow_full(self) -> bool:
        """``agents.allow_full_remote`` right now (read on every call: a changed setting counts from the next
        project turn on, §8.4). Never raises; an unreadable setting is "no"."""
        try:
            return bool(self.allow_full_remote())
        except Exception:  # noqa: BLE001
            log.exception("agents: reading allow_full_remote failed")
            return False

    def _snapshot(self, value: Any) -> dict | None:
        """The project snapshot the gateway sent (§4.2), cleaned; None when it is not one. ``full`` is only true when
        this device allows remote full trust now (remote_handlers forces it too)."""
        if not isinstance(value, dict):
            return None
        pid, mid = value.get("id"), value.get("member_id")
        if not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid) or not isinstance(mid, str) \
                or not _MEMBER_ID.fullmatch(mid):
            return None
        name, member_name = value.get("name"), value.get("member_name")
        if not isinstance(name, str) or not name.strip() or not isinstance(member_name, str) or not member_name.strip():
            return None
        try:
            rev = max(1, int(value.get("rev") or 1))
        except (TypeError, ValueError):
            rev = 1

        def text(key: str, limit: int) -> str:
            item = value.get(key)
            return item[:limit] if isinstance(item, str) else ""

        def items(key: str, fields: tuple[str, ...], limit: int) -> list[dict]:
            out = []
            for item in value.get(key) or [] if isinstance(value.get(key), list) else []:
                if isinstance(item, dict):
                    out.append({f: str(item[f])[:4096] for f in fields if isinstance(item.get(f), str)})
            return out[:limit]

        runtime = {}
        selected = value.get("runtime")
        if isinstance(selected, dict):
            model, preset = selected.get("model"), selected.get("preset")
            if model == "" or registry.model_ok(model):
                runtime["model"] = model
            if isinstance(preset, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", preset):
                runtime["preset"] = preset
        return {**({"runtime": runtime} if runtime else {}), "id": pid, "name": name[:64], "rev": rev,
                "prompt": text("prompt", 8000), "member_id": mid,
                "member_name": member_name[:32], "member_prompt": text("member_prompt", 4000),
                "full": value.get("full") is True and self._allow_full(),
                "fallback": value.get("fallback") if value.get("fallback") in PROJECT_FALLBACKS else "ask",
                "dirs": items("dirs", ("device", "device_id", "path", "description"), 64),
                "members": items("members", ("name", "kind", "device", "device_id"), 23)}

    @staticmethod
    def _pointer(snapshot: dict) -> dict:
        """What the session's metadata keeps of a snapshot: a pointer, never a grant (§4.2)."""
        return {key: snapshot.get(key) for key in ("id", "member_id", "name", "member_name", "rev")}

    def _project_permission(self, d: registry.AgentDef, want: str, fallback: str) -> tuple[str, bool, str, str | None]:
        """``(permission the run uses, whether its permission requests may be allowed automatically, access, reason)``
        for a project turn (§8.1): the smaller of what the project grants (``want``) and this device's policy, landed
        on what the CLI can do. Full without a full mode (dsh) runs as ``ask`` with automatic approval."""
        flags = d.permission_flags
        fallback = fallback if fallback in PROJECT_FALLBACKS else "ask"
        reason: str | None = None
        if want == "full" and not self._allow_full():
            want, reason = fallback, "permission_disabled"
        if want == "full":
            if "full" in flags:
                return "full", True, "full", None
            return ("ask" if "ask" in flags or not flags else next(iter(flags))), True, "full", "no_full_mode"
        want = want if want in PROJECT_FALLBACKS else "ask"
        permission = want if want in flags or not flags else ("ask" if "ask" in flags else next(iter(flags)))
        return permission, False, permission if permission in PROJECT_FALLBACKS else "pending", reason

    def _project_find(self, kind: str, *, rid: Any = None, session_id: Any = None, handle: Any = None):
        """``(live run or None, session id or None)`` of a member: by rid, then session id, then handle (§6.2)."""
        live = [run for run in self.runs.runs.values() if not run.closed and run.kind == kind]
        run = None
        if isinstance(rid, str) and rid:
            run = next((r for r in live if r.rid == rid), None)
        if run is None and isinstance(session_id, str) and session_id:
            run = next((r for r in live if r.session_id == session_id), None)
        if run is None and isinstance(handle, str) and handle:
            run = next((r for r in live if (r.context or {}).get("handle") == handle), None)
        found = (run.session_id if run is not None else None) or \
            (session_id if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id) else None)
        if run is None and found is None and isinstance(handle, str) and handle:
            for key, entry in self.meta.all().items():
                known = {h.get("handle") for h in entry.get("handles") or [] if isinstance(h, dict)}
                meta_kind, _, meta_session = key.partition(":")
                if meta_kind == kind and meta_session and handle in known:
                    found = meta_session
                    break
        return run, found

    async def _session_known(self, kind: str, session_id: str) -> bool:
        """The session exists here: known to the console's metadata, the API store, or the CLI's own files."""
        if self.meta.get(kind, session_id):
            return True
        if api_config.is_api_kind(kind):
            return await asyncio.to_thread(self.api.store.exists, session_id)
        defs = {k: d for k, d in self.cli_definitions().items() if k == kind}
        if not defs:
            return False
        account = self._account()
        env = self._env(account)
        try:
            found = await asyncio.to_thread(sessions.find, defs, self._home(account, env), kind, session_id, env=env)
        except Exception:  # noqa: BLE001 - an unreadable transcript: not known
            return False
        return bool(found)

    def _project_of(self, run, kind: str, session_id: str | None) -> dict | None:
        """The project pointer of a member: its run's snapshot, else its session's metadata."""
        snapshot = (run.context or {}).get("project") if run is not None else None
        if isinstance(snapshot, dict):
            return self._pointer(snapshot)
        if session_id:
            return sessions.project_pointer(self.meta.get(kind, session_id).get("project"))
        return None

    def _project_set(self, run, kind: str, session_id: str | None, snapshot: dict) -> None:
        """Make the session a member (or refresh what it knows): the pointer and the snapshot in its metadata, the
        snapshot on its live run, whose system prompt is rendered again (§5.3). Never a permission change."""
        if session_id:
            try:
                self.meta.set(kind, session_id, project=self._pointer(snapshot), project_snapshot=snapshot)
            except (OSError, ValueError):
                log.warning("agents: could not record the project of %s:%s", kind, session_id)
        if run is not None and not run.closed:
            run.context = run.context or {}
            run.context["project"] = snapshot
            run.project_id = snapshot["id"]
            self._rerender(run)

    async def _project_clear(self, run, kind: str, session_id: str | None) -> None:
        """The session leaves its project (§5.5): pointer and snapshot gone, the prompt rendered again, project items
        no longer queued, and its run back to ``ask`` (after the turn when one is running)."""
        if session_id:
            try:
                self.meta.set(kind, session_id, project=None, project_snapshot=None)
            except (OSError, ValueError):
                log.warning("agents: could not clear the project of %s:%s", kind, session_id)
        if run is None or run.closed:
            return
        context = run.context or {}
        had = context.pop("project", None) is not None
        context.pop("project_bound", None)
        run.project_id = None
        run.turn_auto_approve = False
        queue = self._mail.get(run.rid)
        if queue:
            queue[:] = [item for item in queue if not item.get("project")]
        if had:
            self._rerender(run)
        if run.permission != self._owner_mode(run):
            if run.busy:
                context["project_reset"] = True
            else:
                await self._reset_permission(run)

    def _owner_mode(self, run) -> str:
        """The mode a run goes back to when no project decides it any more (§5.5): the owner's own choice for the
        session (the run's, else its metadata's; docs/agent-chat.md §5), lowered to ``ask`` when it is a remote
        choice of full the device's gate does not allow now; ``ask`` when the owner never chose one."""
        chosen = getattr(run, "chosen_permission", "") or ""
        remote = bool(getattr(run, "chosen_remote", False))
        if chosen not in OWNER_PERMISSIONS:
            stored = self.meta.get(run.kind, run.session_id) if run.session_id else {}
            chosen = stored.get("permission") if stored.get("permission") in OWNER_PERMISSIONS else "ask"
            remote = stored.get("permission_remote") is True
        if chosen == "full" and remote and not self._allow_full():
            return "ask"
        return chosen

    async def _reset_permission(self, run) -> None:
        run.context.pop("project_reset", None)
        target = self._owner_mode(run)
        if run.closed or run.busy or run.permission == target or run.context.get("project"):
            return
        try:
            await self.runs._switch_permission(run, target)
        except RunError as exc:
            log.info("agents: run %s could not go back to %s after leaving its project: %s", run.rid, target, exc)

    def _rerender(self, run) -> bool:
        """Render the run's system prompt again from what ``_open`` rendered it with and the project it is in now
        (§5.3), and hand it to the run (``Runs.set_system_prompt``: now when idle, after the turn when busy)."""
        context = run.context or {}
        saved = context.get("render")
        if not isinstance(saved, dict) or saved.get("off"):
            return False
        snapshot = context.get("project") if isinstance(context.get("project"), dict) else None
        values = {**saved.get("variables", {}),
                  **prompts_mod.project_variables(snapshot, str(context.get("handle") or ""))}
        try:
            forced = (prompts_mod.PROJECT_FRAGMENT,) if snapshot else ()
            if saved.get("shared"):
                text = prompts_mod.render_doc(saved["draft"], saved.get("preset"), values, force=forced)["text"]
            else:
                text = self.prompts.render(saved.get("preset"), values, draft=saved.get("draft"), force=forced)["text"]
        except Exception as exc:  # noqa: BLE001 - a bad fragment never breaks the run
            log.warning("agents: rendering the system prompt again failed: %s", exc)
            return False
        return self.runs.set_system_prompt(run, text)

    def project_handlers(self) -> dict[str, Callable[[Any], Awaitable[dict]]]:
        """The reverse RPCs only the gateway calls (feature :data:`PROJECT_FEATURE`, docs/projects.md §4.2): never
        among :data:`OPS`, so no console forwards them; web.py registers them only when ``agents.remote`` is on, and
        through :func:`remote_handlers` (private fields stripped, ``full`` forced off when the device says no)."""
        def guard(name: str, fn: Callable[[dict], Awaitable[dict]]):
            async def handler(params: Any = None) -> dict:
                try:
                    result = await fn(params if isinstance(params, dict) else {})
                except RunError as exc:
                    return _error(str(exc), exc.code)
                except Exception as exc:  # noqa: BLE001 - a handler never raises to the wire
                    log.exception("agents: %s failed", name)
                    return _error(f"出错了：{exc}", "internal")
                return result if isinstance(result, dict) else _error("出错了", "internal")
            handler.__name__ = name
            return handler

        table = {"agent_project_join": self.agent_project_join, "agent_project_leave": self.agent_project_leave,
                 "agent_project_notice": self.agent_project_notice}
        return {name: guard(name, table[name]) for name in PROJECT_OPS}

    async def agent_project_join(self, params: dict) -> dict:
        """``{kind, session_id?, rid?, project}``: make that session a member of the project (§5.1). Only a pointer
        and the snapshot -- the permission of each project turn is worked out when it starts (§8.1); a live idle run
        switches to it now. ``{access, reason?, session_id, rid, handle}``."""
        kind = params.get("kind")
        snapshot = self._snapshot(params.get("project"))
        if not isinstance(kind, str) or not kind or snapshot is None:
            return _error("加入项目的参数不对", "bad_request")
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind}", "unknown_kind")
        run, session_id = self._project_find(kind, rid=params.get("rid"), session_id=params.get("session_id"))
        if run is None and (not session_id or not await self._session_known(kind, session_id)):
            return _error("这台设备上没有这个会话", "no_session")
        current = self._project_of(run, kind, session_id)
        if current and current["id"] != snapshot["id"]:
            return _error(f"这个会话已经在项目「{current.get('name') or current['id']}」里", "in_other_project",
                          project_id=current["id"], project_name=current.get("name") or "")
        self._project_set(run, kind, session_id, snapshot)
        permission, _auto, access, reason = self._project_permission(
            d, "full" if _wants_full(params.get("project")) else snapshot["fallback"], snapshot["fallback"])
        if run is not None and not run.closed and not run.busy and run.permission != permission:
            try:
                await self.runs._switch_permission(run, permission)
            except RunError as exc:
                if exc.code != "permission_switch_unsupported":
                    raise
                access, reason = "pending", "restart_needed"
        result: dict[str, Any] = {"access": access, "session_id": session_id or None,
                                  "rid": run.rid if run is not None else None,
                                  "handle": (run.context or {}).get("handle") or None if run is not None else None}
        if reason:
            result["reason"] = reason
        return result

    async def agent_project_leave(self, params: dict) -> dict:
        """``{kind, session_id?, rid?, project_id}``: the session is no longer that project's member (§5.5).
        Idempotent: ``{left: false}`` when it was not (or is unknown here)."""
        kind, project_id = params.get("kind"), params.get("project_id")
        if not isinstance(kind, str) or not kind or not isinstance(project_id, str) \
                or not _PROJECT_ID.fullmatch(project_id):
            return _error("移出项目的参数不对", "bad_request")
        run, session_id = self._project_find(kind, rid=params.get("rid"), session_id=params.get("session_id"))
        pointer = self._project_of(run, kind, session_id)
        if not pointer or pointer["id"] != project_id:
            return {"left": False, "session_id": session_id or None}
        await self._project_clear(run, kind, session_id)
        return {"left": True, "session_id": session_id or None}

    async def agent_project_notice(self, params: dict) -> dict:
        """``{type: deliver|refresh, job_id?, project_id, member_id, kind, session_id?, rid?, handle?, snapshot?}``
        (§6.2). ``refresh``: the snapshot and the prompt, never the permission. ``deliver``: answered at once, the
        turn starts in the background -- now when the run is idle, after its turn when busy, in the session reopened
        when there is no run (the turn's text and permission come from ``project_take``)."""
        kind, kind_ok = params.get("kind"), isinstance(params.get("kind"), str) and bool(params.get("kind"))
        project_id, member_id, notice = params.get("project_id"), params.get("member_id"), params.get("type")
        if not kind_ok or notice not in ("deliver", "refresh") or not isinstance(project_id, str) \
                or not _PROJECT_ID.fullmatch(project_id) or not isinstance(member_id, str) \
                or not _MEMBER_ID.fullmatch(member_id):
            return _error("项目通知的参数不对", "bad_request")
        job_id = params.get("job_id")
        snapshot = self._snapshot(params.get("snapshot")) if notice == "refresh" else None
        if notice == "deliver" and (not isinstance(job_id, str) or not _PROJECT_JOB.fullmatch(job_id)):
            return _error("bad job_id", "bad_request")
        if notice == "refresh" and (snapshot is None or snapshot["id"] != project_id
                                    or snapshot["member_id"] != member_id):
            return _error("bad snapshot", "bad_request")
        run, session_id = self._project_find(kind, rid=params.get("rid"), session_id=params.get("session_id"),
                                             handle=params.get("handle"))
        if run is None and (not session_id or not await self._session_known(kind, session_id)):
            return _error("这台设备上没有这个会话", "no_session")
        pointer = self._project_of(run, kind, session_id)
        if not pointer or pointer["id"] != project_id or pointer["member_id"] != member_id:
            return _error("这个会话已经不在这个项目里", "gone")
        where: dict[str, Any] = {}
        if run is not None:
            where["rid"] = run.rid
        if session_id:
            where["session_id"] = session_id
        if notice == "refresh":
            self._project_set(run, kind, session_id, snapshot)
            # which project turn runs here now: after a restart none, and the gateway forgets a turn whose ended
            # ack was lost (§6.2)
            turn = (run.context or {}).get("project_turn") if run is not None else None
            lease = turn.get("lease_id") if isinstance(turn, dict) and turn.get("project_id") == project_id else None
            return {"accepted": True, "state": "refreshed", **where, "turn": lease}
        item = {"project": job_id, "project_id": project_id, "member_id": member_id}
        if run is not None:
            queue = self._mail.setdefault(run.rid, [])
            if not any(entry.get("project") == job_id for entry in queue):
                queue.append(item)
            if run.busy:
                return {"accepted": True, "state": "queued", "rid": run.rid}
            self._mail_soon(run, 0)
            return {"accepted": True, "state": "turn", "rid": run.rid}
        key = (kind, session_id)
        if key not in self._reopening:
            self._reopening.add(key)
            self._mail_spawn(self._project_reopen(kind, session_id, item))
        elif item["project"] != self._reopening_job.get(key):
            # another job while the session is being reopened: it goes to the reopened run afterwards
            waiting = self._reopen_waiting.setdefault(key, [])
            if not any(entry.get("project") == item["project"] for entry in waiting):
                waiting.append(item)
        return {"accepted": True, "state": "reopen", "session_id": session_id}

    async def _project_take(self, item: dict, *, kind: str, session_id: str | None, run=None,
                            fresh: bool, snapshot_rev: int | None) -> dict | None:
        """``project_take`` (§6.2): the turn's prompt, lease and permission, or None (nothing to send now; the
        gateway tells again when there is). ``gone``: the session leaves the project here too."""
        taken = await self._gateway_call("project_take", {
            "job_id": item["project"], "project_id": item["project_id"], "member_id": item["member_id"],
            "rid": run.rid if run is not None else None, "fresh": bool(fresh), "snapshot_rev": snapshot_rev})
        if taken is None:
            log.info("agents: project_take for %s found no gateway", item["project"])
            return None
        if "error" in taken:
            if taken.get("code") == "gone":
                live, found = (run, session_id) if run is not None else self._project_find(kind, session_id=session_id)
                pointer = self._project_of(live, kind, found)
                if pointer and pointer["id"] == item["project_id"]:
                    await self._project_clear(live, kind, found)
            else:
                log.info("agents: project_take %s: %s", item["project"], taken.get("code"))
            return None
        prompt, lease = taken.get("prompt"), taken.get("lease_id")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        if not isinstance(lease, str) or not _LEASE_ID.fullmatch(lease):
            log.warning("agents: project_take returned no usable lease")
            return None
        snapshot = self._snapshot(taken.get("snapshot"))
        if snapshot is not None and (snapshot["id"] != item["project_id"] or snapshot["member_id"] != item["member_id"]):
            snapshot = None
        return {**taken, "snapshot": snapshot}

    def _turn_permission(self, d: registry.AgentDef, taken: dict, snapshot: dict | None,
                         turn: dict | None = None) -> tuple[str, bool]:
        """The permission of this project turn and whether it approves automatically (§8.1): what the gateway
        grants now, never more than this device allows now, landed on what the CLI can do. ``turn`` keeps the access
        it amounts to (and why), which ``project_ack started`` reports so the member card follows the device's gate."""
        want = taken.get("permission") if taken.get("permission") in ("full", *PROJECT_FALLBACKS) else "ask"
        fallback = (snapshot or {}).get("fallback") or (want if want in PROJECT_FALLBACKS else "ask")
        permission, auto, access, reason = self._project_permission(d, want, fallback)
        if turn is not None:
            turn["access"], turn["reason"] = access, reason
        return permission, auto and taken.get("auto_approve") is True

    @staticmethod
    def _origin_meta(snapshot: dict | None, item: dict, taken: dict | None = None, **extra: Any) -> dict:
        """What the chat's user bubble says about a project turn (§6.2): ``来自项目 X · @成员``."""
        meta = {"project_id": item.get("project_id"), "member_id": item.get("member_id"),
                "project_name": (snapshot or {}).get("name") or None,
                "member_name": (snapshot or {}).get("member_name") or None, **extra}
        if taken is not None:
            meta.update(lease_id=taken.get("lease_id"), hop=taken.get("hop"),
                        message_ids=[m for m in taken.get("message_ids") or [] if isinstance(m, str)][:50])
        return {k: v for k, v in meta.items() if v is not None}

    def _ack_later(self, turn: dict, state: str, **fields: Any) -> None:
        """``project_ack`` for the turn's lease, in order (started before waiting before ended), never awaited by the
        run's hooks. started / failed / ended are sent again while the gateway cannot be reached
        (:data:`PROJECT_ACK_RETRY_S`; the gateway keeps an offline device's leases); a refusal is only logged."""
        previous = turn.get("chain")

        async def ack() -> None:
            if previous is not None:
                with contextlib.suppress(Exception):
                    await previous
            args = {"lease_id": turn["lease_id"], "state": state,
                    **{k: v for k, v in fields.items() if v not in (None, "")}}
            delays = PROJECT_ACK_RETRY_S if state != "waiting" else ()
            for attempt in range(len(delays) + 1):
                answer, reached = await self._gateway_try("project_ack", args)
                if reached or attempt == len(delays) or self.gateway is None:
                    break
                await asyncio.sleep(delays[attempt])
            if answer is None or "error" in answer:
                log.info("agents: project_ack %s %s: %s", state, turn["lease_id"], (answer or {}).get("code"))

        try:
            task = asyncio.get_running_loop().create_task(ack())
        except RuntimeError:
            return
        turn["chain"] = task
        self._mail_tasks.add(task)
        task.add_done_callback(self._mail_tasks.discard)

    def _project_started(self, run, turn: dict) -> None:
        turn["sending"] = False
        run.context["project_turns"] = int(run.context.get("project_turns") or 0) + 1
        self._ack_later(turn, "started", access=turn.get("access"), reason=turn.get("reason"))
        if turn.pop("ended", None):  # the turn already ended while it was being sent
            run.context.pop("project_turn", None)
            self._ack_later(turn, "ended", final_text=self._final_text(run))

    async def _project_turn(self, run, item: dict) -> None:
        """One project job as a turn of this live run (§6.2): take, work out the permission, send, ack."""
        snapshot = (run.context or {}).get("project")
        snapshot = snapshot if isinstance(snapshot, dict) else None
        taken = await self._project_take(
            item, kind=run.kind, session_id=run.session_id, run=run,
            fresh=not run.context.get("project_turns"),
            snapshot_rev=snapshot.get("rev") if snapshot and snapshot["id"] == item["project_id"] else None)
        if taken is None:
            return
        if taken.get("snapshot") is not None:
            snapshot = taken["snapshot"]
            self._project_set(run, run.kind, run.session_id, snapshot)
        turn = {"lease_id": taken["lease_id"], "project_id": item["project_id"], "member_id": item["member_id"],
                "sending": True}
        if run.closed or run.busy:
            self._ack_later(turn, "failed", error="busy")
            return
        selected = (snapshot or {}).get("runtime", {}).get("preset")
        saved = run.context.get("render")
        if selected and isinstance(saved, dict) and (not saved.get("shared") or saved.get("preset") != selected):
            from . import prompt_library as library
            try:
                view = await self._gateway_call("prompt_library_get", {})
                if not isinstance(view, dict) or not view.get("revision"):
                    raise library.LibraryError("项目提示词库不可用", "prompt_library_unavailable")
                doc = library.resolve(view, library.ref(view, selected), selected)
            except library.LibraryError as exc:
                self._ack_later(turn, "failed", error=exc.code)
                return
            if run.closed or run.busy:
                self._ack_later(turn, "failed", error="busy")
                return
            saved.update(draft=doc, preset=selected, shared=True, off=False)
            self._rerender(run)
        permission, auto = self._turn_permission(run.d, taken, snapshot, turn)
        meta = self._origin_meta(snapshot, item, taken)
        run.context["project_turn"] = turn
        fields = {key: val for key, val in (snapshot or {}).get("runtime", {}).items()
                  if key == "model" and not api_config.is_api_kind(run.kind)}
        try:
            try:
                await self.runs.send({"rid": run.rid, "prompt": taken["prompt"], "permission": permission, **fields},
                                     origin="project", origin_meta=meta, auto_approve=auto)
            except RunError as exc:
                if exc.code != "permission_switch_unsupported":
                    raise
                if _PERMISSION_RANK.get(run.permission, 0) > _PERMISSION_RANK.get(permission, 0):
                    # an ACP run that cannot switch would run this turn with more than the project or this device
                    # allows now (the device turned remote full trust off): never -- the turn fails until the
                    # session is reopened with the lower permission (§8.4)
                    raise RunError("这个会话不能切换权限，需要重新打开后才能按更低的权限运行",
                                   "restart_needed") from exc
                # an ACP run that cannot switch to more: the turn in the run's own (lower) mode, its cards to the
                # owner (§5.5); the member card says so
                turn["access"] = run.permission if run.permission in ("full", *PROJECT_FALLBACKS) else "pending"
                turn["reason"] = "restart_needed"
                await self.runs.send({"rid": run.rid, "prompt": taken["prompt"], **fields}, origin="project",
                                     origin_meta=meta, auto_approve=False)
        except RunError as exc:
            if run.context.get("project_turn") is turn:
                run.context.pop("project_turn", None)
            self._ack_later(turn, "failed", error=exc.code or "send_failed")
            return
        self._project_started(run, turn)

    async def _project_reopen(self, kind: str, session_id: str, item: dict) -> None:
        """The member's session has no run here: take first, then open it with the turn's permission and prompt
        (never open then switch: a switch kills the process just started, §6.2); ``project_bind live`` and
        ``started`` follow. A full device (MAX_RUNS) closes nothing: ``failed too_many_runs``."""
        self._reopening_job[(kind, session_id)] = item["project"]
        try:
            run = self._live_run(kind, session_id)
            if run is not None:
                queue = self._mail.setdefault(run.rid, [])
                if not any(entry.get("project") == item["project"] for entry in queue):
                    queue.append(item)
                if not run.busy:
                    await self._mail_drain(run)
                return
            entry = self.meta.get(kind, session_id)
            stored = self._snapshot(entry.get("project_snapshot"))
            taken = await self._project_take(item, kind=kind, session_id=session_id, fresh=True, snapshot_rev=None)
            if taken is None:
                return
            snapshot = taken.get("snapshot") or (stored if stored and stored["id"] == item["project_id"] else None)
            turn = {"lease_id": taken["lease_id"], "project_id": item["project_id"], "member_id": item["member_id"],
                    "sending": True}
            d = self.definitions().get(kind)
            if d is None:
                self._ack_later(turn, "failed", error="unknown_kind")
                return
            if snapshot is None:  # only the pointer is known: the names, until the next snapshot (§5.4)
                pointer = sessions.project_pointer(entry.get("project")) or {}
                snapshot = self._snapshot({**pointer, "id": item["project_id"], "member_id": item["member_id"],
                                           "name": pointer.get("name") or "项目",
                                           "member_name": pointer.get("member_name") or "成员",
                                           "full": taken.get("permission") == "full"})
            permission, auto = self._turn_permission(d, taken, snapshot, turn)
            params = await self._reopen_params(kind, session_id, entry, permission)
            params.update({key: value for key, value in snapshot.get("runtime", {}).items()
                           if key != "model" or not api_config.is_api_kind(kind)})
            params["prompt"] = taken["prompt"]
            result = await self._open_one(params, internal={
                "project": snapshot, "origin": "project", "auto_approve": auto, "project_turn": turn,
                "origin_meta": self._origin_meta(snapshot, item, taken)})
            if "error" in result:
                self._ack_later(turn, "failed", error=str(result.get("code") or "open_failed"))
        except Exception:  # noqa: BLE001 - the gateway's lease expires and it tells again
            log.exception("agents: reopening %s:%s for its project failed", kind, session_id)
        finally:
            key = (kind, session_id)
            self._reopening.discard(key)
            self._reopening_job.pop(key, None)
            waiting = self._reopen_waiting.pop(key, [])
            if waiting:
                # jobs told while it reopened: the reopened run queues them (or another reopen takes the first)
                self._reopening.add(key)
                self._reopen_waiting[key] = waiting[1:]
                self._mail_spawn(self._project_reopen(kind, session_id, waiting[0]))

    async def _reopen_params(self, kind: str, session_id: str, entry: dict, permission: str) -> dict:
        """``agent_run_open`` params that continue a closed session as it last ran (folder, context, model)."""
        account = self._account()
        env = self._env(account)
        cwd = entry.get("cwd")
        if not cwd and not api_config.is_api_kind(kind):
            cli_defs = {k: d for k, d in self.definitions().items() if not api_config.is_api_kind(k)}
            found = await asyncio.to_thread(sessions.find, cli_defs, self._home(account, env), kind, session_id,
                                            env=env)
            cwd = (found or {}).get("cwd")
        context = entry.get("context") if isinstance(entry.get("context"), dict) else None
        params: dict = {"kind": kind, "resume_id": session_id, "workdir": cwd or "", "permission": permission,
                        "context": {"mode": "gateway", "device": context["device"], "workdir": context["workdir"]}
                        if context else {"mode": "direct"}}
        for name in ("model", "effort"):
            if isinstance(entry.get(name), str) and entry[name]:
                params[name] = entry[name]
        return params

    def _project_bound(self, run, session_id: str, old: str | None = None) -> None:
        """A project run has its session id (a new member's first turn, a reopen, a fork): the pointer moves with
        it and the gateway learns the session, run and handle (``project_bind``, §5.2, §5.5)."""
        snapshot = (run.context or {}).get("project")
        if not isinstance(snapshot, dict) or run.context.get("project_bound") == session_id:
            return
        run.context["project_bound"] = session_id
        try:
            self.meta.set(run.kind, session_id, project=self._pointer(snapshot), project_snapshot=snapshot)
            if old:
                self.meta.set(run.kind, old, project=None, project_snapshot=None)
        except (OSError, ValueError):
            log.warning("agents: could not record the project of %s:%s", run.kind, session_id)
        args = {"project_id": snapshot["id"], "member_id": snapshot["member_id"], "kind": run.kind,
                "session_id": session_id, "rid": run.rid, "handle": run.context.get("handle") or None,
                "state": "forked" if old else "live"}
        if old:
            args["old_session_id"] = old
        self._bind_soon(args, run)

    def _bind_soon(self, args: dict, run=None) -> None:
        async def bind() -> None:
            answer = await self._gateway_call("project_bind", args)
            if isinstance(answer, dict) and answer.get("code") == "gone":
                live = run if run is not None and not run.closed else None
                pointer = self._project_of(live, args["kind"], args["session_id"])
                if pointer and pointer["id"] == args["project_id"]:
                    await self._project_clear(live, args["kind"], args["session_id"])
            elif answer is None or "error" in answer:
                log.info("agents: project_bind %s: %s", args.get("state"), (answer or {}).get("code"))
        try:
            task = asyncio.get_running_loop().create_task(bind())
        except RuntimeError:
            return
        self._mail_tasks.add(task)
        task.add_done_callback(self._mail_tasks.discard)

    def _on_waiting(self, run, what: str) -> None:
        """A card waits for the owner in a project turn: the member card says so (``waiting``, ≤ 1 per 5 s, §8.2)."""
        turn = (run.context or {}).get("project_turn")
        if not isinstance(turn, dict) or turn.get("sending"):
            return
        now = time.monotonic()
        if now - float(turn.get("waiting_at") or -1e9) < PROJECT_WAITING_EVERY_S:
            return
        turn["waiting_at"] = now
        self._ack_later(turn, "waiting", what=what if what in ("approval", "question") else "approval")

    @staticmethod
    def _final_text(run) -> str:
        """The turn's last assistant text (§6.4), at most :data:`FINAL_TEXT_MAX` bytes of UTF-8."""
        blocks: list[list] = []  # [id, text, open]
        start = None
        events = [event for event, _size in run.events]
        for index in range(len(events) - 1, -1, -1):
            if events[index].get("type") == "user":
                start = index + 1
                break
        for event in events[start or 0:]:
            if event.get("type") == "message" and event.get("role") == "assistant" and isinstance(event.get("text"), str):
                block_id = event.get("id")
                if event.get("delta") and blocks and blocks[-1][2] and blocks[-1][0] == block_id:
                    blocks[-1][1] += event["text"]
                    continue
                same = next((b for b in blocks if block_id and b[0] == block_id), None)
                if same is not None and not event.get("delta"):
                    same[1] = event["text"]
                    continue
                blocks.append([block_id, event["text"], bool(event.get("delta"))])
            elif event.get("type") in ("tool", "approval", "file_change", "command_output") and blocks:
                blocks[-1][2] = False
        text = (blocks[-1][1] if blocks else "").strip()
        data = text.encode("utf-8")
        if len(data) > FINAL_TEXT_MAX:
            text = data[:FINAL_TEXT_MAX].decode("utf-8", "ignore")
        return text

    # -- housekeeping ----------------------------------------------------------------------------------------
    def start(self) -> None:
        """Sweep old temp folders now and every few hours (call from a running event loop)."""
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.ensure_future(self._sweep_loop())

    async def _sweep_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tmp.sweep)
                self._last_sweep = time.time()
            except Exception:
                log.exception("agents: temp folder sweep failed")
            await asyncio.sleep(SWEEP_EVERY_S)

    def close(self) -> None:
        self.runs.close_all()
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None

    def _connector(self, kind: str, account: Any, env: dict, api: bool = False, workdir: str | None = None,
                   d: Any = None) -> dict | None:
        """The Agent Nexus connector ``kind`` uses (mcp_link.for_run), or None without a link."""
        if self.mcp_link is None:
            return None
        try:
            return self.mcp_link.for_run(kind, account, env, api=api, workdir=workdir, d=d)
        except Exception:  # noqa: BLE001 - never break the chat over this
            log.exception("agents: resolving the MCP connector of %s failed", kind)
            return None

    def _observer(self, kind: str, account: Any):
        """A run's report of the Agent Nexus servers its CLI really loaded (passive detection, mcp_probe)."""
        link = self.mcp_link
        if link is None:
            return None
        name = link.account_name(account)

        def observe(connectors: list[dict], version: str | None = None) -> None:
            try:
                link.probe.observe(name, kind, connectors, version=version)
            except Exception:  # noqa: BLE001
                log.debug("agents: recording the MCP observation failed", exc_info=True)
        return observe

    # -- CLIs ------------------------------------------------------------------------------------------------
    async def agent_info(self, params: dict, *, peer_only: bool = False) -> dict:
        if not peer_only:
            await self.api.pull(force=bool(params.get("fresh")))
        defs = self.cli_definitions()
        api_defs = {} if peer_only else self.api.defs()
        account = self._account()
        env = self._env(account)
        kind = params.get("kind")
        if isinstance(kind, str) and kind:
            if kind not in defs and kind not in api_defs:
                return _error(f"不认识的 Agent：{kind}", "unknown_kind")
            defs = {kind: defs[kind]} if kind in defs else {}
            api_defs = {kind: api_defs[kind]} if kind in api_defs else {}
        fresh = bool(params.get("fresh"))
        probed = await asyncio.to_thread(registry.probe_all, defs, env, fresh=fresh, run_as=self._popen(account))
        agents = [registry.info(d, probed[k], self.installs.current(k)) for k, d in defs.items()]
        api_agents = await asyncio.to_thread(self.api.info, set(api_defs))
        device = self._device()
        home = self._home(account, env)
        undecided = False
        for item in agents:
            if self.mcp_link is not None and item.get("version") and hasattr(self.mcp_link, "note_version"):
                self.mcp_link.note_version(account, item["kind"], item["version"])
            nx = await asyncio.to_thread(self._connector, item["kind"], account, env, False, None,
                                         defs.get(item["kind"])) if item.get("installed") else None
            if nx is None:
                try:
                    item["gateway_mcp"] = registry.gateway_mcp(item["kind"], home, env, str(device.get("gateway") or ""))
                except Exception:  # noqa: BLE001 - a broken config file must not break agent_info
                    item["gateway_mcp"] = None
                continue
            item["nexus_mcp"] = nx
            # kept for one release (an older chat.js served by a gateway): false only when nothing can attach
            item["gateway_mcp"] = can_attach(nx)
            undecided = undecided or (nx["state"] in ("none", "unknown") and not nx.get("entry"))
        if undecided and self.mcp_link is not None:
            self.mcp_link.soon("a CLI without a connector")
        for item in api_agents:
            if self.mcp_link is not None:
                nx = await asyncio.to_thread(self._connector, item["kind"], account, env, True)
                if nx is not None:
                    item["nexus_mcp"] = nx
        agents += api_agents
        return {"agents": agents, "device": {"id": device.get("id"), "name": device.get("name"),
                                             "os": prompts_mod.os_name()},
                # what this AgentHub can do beyond the first agents/1 ops: an older console simply ignores it
                "caps": {"attachments": {"chunk": attach_mod.CHUNK_MAX, "file_max": attach_mod.FILE_MAX,
                                         "files": attach_mod.MESSAGE_FILES, "message_max": attach_mod.MESSAGE_MAX},
                         "relocate": 1},
                "account": getattr(account, "name", None), "home": str(self._home(account, env))}

    async def agent_install(self, params: dict) -> dict:
        kind = str(params.get("kind") or "")
        method = str(params.get("method") or "auto")
        account = self._account()
        env = self._env(account)
        try:
            job_id = await asyncio.to_thread(self.installs.start, kind, env, self._popen(account), method=method,
                                             update=bool(params.get("update")))
        except InstallError as exc:
            return exc.view()
        job = self.installs.get(job_id, 0) or {}
        return {"job_id": job_id, "kind": kind, "state": job.get("state", "queued"), "command": job.get("command"),
                "method": job.get("method")}

    async def agent_install_job(self, params: dict) -> dict:
        job_id = str(params.get("job_id") or "")
        if params.get("cancel") and not self.installs.cancel(job_id):
            return _error("这个安装任务已经结束或不存在", "not_found")
        try:
            since = max(0, int(params.get("since") or 0))
        except (TypeError, ValueError):
            since = 0
        job = self.installs.get(job_id, since)
        if job is None:
            return _error("找不到这个安装任务（可能已经过期），请重新检测", "not_found")
        job["lines"] = job.get("log", [])
        job["stage"] = job.get("phase_label", "")
        return job

    # -- sessions --------------------------------------------------------------------------------------------
    async def agent_sessions(self, params: dict, *, only_keys=None) -> dict:
        defs = self.definitions()
        account = self._account()
        env = self._env(account)
        home = self._home(account, env)
        kind = params.get("kind") if isinstance(params.get("kind"), str) and params.get("kind") else None
        try:
            limit = int(params.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        known = [w["path"] for w in self._workspaces()] + [r["path"] for r in self.recent.list(limit=50)]
        query = params.get("query") if isinstance(params.get("query"), str) else None
        cli_defs = {k: d for k, d in defs.items() if not api_config.is_api_kind(k)}
        found = [] if kind and (kind == "api" or api_config.is_api_kind(kind)) else await asyncio.to_thread(
            sessions.discover, cli_defs, home, kind=kind, limit=limit, env=env, meta=self.meta,
            include_hidden=bool(params.get("include_hidden")), include_blank=bool(params.get("include_blank")),
            query=query, known_dirs=known, only_keys=only_keys)
        found += await asyncio.to_thread(
            self.api.sessions, kind, meta=self.meta, include_hidden=bool(params.get("include_hidden")),
            include_blank=bool(params.get("include_blank")), query=query, limit=limit, only_keys=only_keys)
        if not kind:
            found.sort(key=lambda s: (not s["pinned"], -(s["updated_at"] or 0)))
        running = {(run.kind, run.session_id): run for run in self.runs.runs.values() if run.session_id}
        cwd_ok: dict[str, bool] = {}
        chats = self.tmp.base
        items = []
        for session in found:
            item = sessions.public(session)
            cwd = item.get("cwd")
            where = _where(item.get("context"), cwd, chats)
            if where is not None:
                item["where"] = where
            if tmpdirs.key_of(cwd, chats):
                # the session's own folder (§8): made again at the same path when it is resumed, never "gone"
                item["scratch"] = True
            elif isinstance(cwd, str) and cwd:
                if cwd not in cwd_ok:
                    cwd_ok[cwd] = await asyncio.to_thread(os.path.isdir, cwd)
                if not cwd_ok[cwd]:
                    item["cwd_missing"] = True  # a deleted project (or another machine's path): never a default workdir
            run = running.get((session["kind"], session["id"]))
            if run is not None:
                item.update(rid=run.rid, running=True, run_state=run.state)
            items.append(item)
        groups = [{k: v for k, v in group.items() if k != "sessions"} for group in sessions.grouped(items, defs)]
        return {"sessions": items, "groups": groups, "home": str(home)}

    async def agent_sidebar(self, params, *, actor=None, peer_owner=None, can_read_external=False, allowed_kind=None, catalogue=False) -> dict:
        from . import sidebar

        scope = params.get("source", "mine")
        if catalogue and actor and not peer_owner:
            check = sidebar.catalogue_page([], {}, params)
            if "error" in check:
                return check
            entries = await asyncio.to_thread(self.meta.all)
            result = await self.agent_sessions({"limit": sidebar.MAX_INDEX})
            rows = result.get("sessions", [])
            facts = {(row["kind"], row["id"]): entries.get(self.meta.key(row["kind"], row["id"]), {})
                     for row in rows}
            return sidebar.catalogue_page(rows, facts, params)
        if not isinstance(scope, str) or scope not in sidebar.SOURCES or not (actor or peer_owner):
            return sidebar.page([], {}, params, actor=actor, peer_owner=peer_owner)
        if scope != "mine" and not can_read_external:
            return sidebar.page([], {}, params, actor=actor, peer_owner=peer_owner)
        entries = await asyncio.to_thread(self.meta.all)
        facts = {}
        for key, data in entries.items():
            if isinstance(data, dict):
                # SessionMeta's key is "kind:id"; API kinds themselves contain a colon.
                k, _, sid = key.rpartition(":")
                if k and sid:
                    facts[(k, sid)] = data
        own = None
        if scope == "mine":
            own = {key for key, value in entries.items() if isinstance(value, dict) and not value.get("hidden")
                   and (value.get("peer_owner") == peer_owner if peer_owner else
                        not value.get("peer_owner") and value.get("author") == actor)}
            if not own:
                return sidebar.page([], {}, params, actor=actor, peer_owner=peer_owner)
        listed = await self.agent_sessions({"limit": sidebar.MAX_INDEX if scope == "mine" else 640}, only_keys=own)
        # Resolve fact keys from actual rows too, including ids containing a colon.
        rows = listed.get("sessions", [])
        if allowed_kind is not None:
            rows = [row for row in rows if allowed_kind(row["kind"])]
        for row in rows:
            exact = entries.get(self.meta.key(row["kind"], row["id"]))
            if exact:
                facts[(row["kind"], row["id"])] = exact
        return sidebar.page(rows, facts, params, actor=actor, peer_owner=peer_owner,
                            can_read_external=can_read_external)

    async def agent_session_read(self, params: dict) -> dict:
        kind, session_id = params.get("kind"), params.get("id") or params.get("session_id")
        if not isinstance(kind, str) or not kind or not isinstance(session_id, str) or not session_id:
            return _error("缺少会话的 kind 或 id", "bad_request")
        defs = self.definitions()
        account = self._account()
        env = self._env(account)
        try:
            max_events = max(10, min(int(params.get("max_events") or 2000), 5000))
        except (TypeError, ValueError):
            max_events = 2000
        entry = self.meta.get(kind, session_id)
        restore = params.get("restore_workspace") is True and not entry.get("peer_owner")
        detail = None
        try:
            if api_config.is_api_kind(kind):
                events = await asyncio.to_thread(self.api.store.read_events, session_id, max_events=max_events)
                if restore:
                    detail = await asyncio.to_thread(self.api.store.find, session_id)
            elif restore:
                detail = await asyncio.to_thread(sessions.find, defs, self._home(account, env), kind, session_id, env=env)
                if detail is None:
                    raise LookupError(session_id)
                events = await asyncio.to_thread(sessions.read_session, detail, max_events=max_events)
            else:
                events = await asyncio.to_thread(sessions.read, defs, self._home(account, env), kind, session_id,
                                                 max_events=max_events, env=env)
        except LookupError:
            return _error("找不到这个会话，它可能已经被删除", "not_found")
        sessions.map_handle_devices(events, entry.get("handles"))  # remote file_change: handle -> device (§4)
        result: dict[str, Any] = {"kind": kind, "session_id": session_id, "events": events}
        if restore and detail is not None:
            # Authorized exact history read only. Summaries never carry directories.
            self.meta.apply([detail])  # includes a legitimately relocated folder
            context = entry.get("context")
            cwd = detail.get("cwd")
            scratch = bool(tmpdirs.key_of(cwd, self.tmp.base))
            result["resume_binding"] = {"context": {"mode": "gateway", **context}
                if isinstance(context, dict) and context.get("device") and context.get("workdir") else None,
                "cwd": cwd, "scratch": scratch, "cwd_missing": bool(cwd and not scratch and
                    not await asyncio.to_thread(os.path.isdir, cwd))}
        if entry.get("address"):
            result["address"] = entry["address"]
        if entry.get("model"):
            result["model"] = entry["model"]  # the model the console last asked for (§16.7)
        if entry.get("effort"):
            result["effort"] = entry["effort"]
        if entry.get("permission") in OWNER_PERMISSIONS:
            # the owner's own choice for this session (docs/agent-chat.md §5): the chip opens with it again
            result["permission"] = entry["permission"]
        pointer = sessions.project_pointer(entry.get("project"))
        if pointer:  # the chat's 「项目 X · @成员」 and its locked permission chip (docs/projects.md §8.3, §12.6)
            result["project"] = {k: pointer[k] for k in ("id", "name", "member_id", "member_name")}
        run = next((r for r in self.runs.runs.values() if r.kind == kind and r.session_id == session_id), None)
        if run is not None:
            result["rid"] = run.rid
        return result

    async def agent_session_meta(self, params: dict) -> dict:
        before = self.meta.get(str(params.get("kind") or ""), str(params.get("id") or "")) \
            if params.get("delete_file") and params.get("kind") and params.get("id") else {}
        chat_key = before.get("chat") if tmpdirs.valid_key(before.get("chat")) else ""
        member = sessions.project_pointer(before.get("project"))
        if api_config.is_api_kind(params.get("kind")) and params.get("delete_file"):
            session_id = str(params.get("id") or "")
            if self._busy(str(params["kind"]), session_id):
                return _error("这个会话正在运行，先停止再删除", "busy")
            try:
                deleted = await asyncio.to_thread(self.api.store.delete, session_id)
            except LookupError:
                deleted = False
            if not deleted:
                return _error("找不到这个会话的文件，可能已经被删除", "not_found")
            self.meta.forget(str(params["kind"]), session_id)
            await asyncio.to_thread(self.tmp.clean_session, session_id, str(params["kind"]), [chat_key])
            self._drop_remote_scratch(before.get("scratch_on"), chat_key)
            self._member_gone(member, str(params["kind"]), session_id)
            return {"ok": True, "deleted": 1}
        account = self._account()
        env = self._env(account)
        result = await asyncio.to_thread(sessions.meta_op, self.definitions(), self._home(account, env), self.meta,
                                         params, env=env, busy=self._busy)
        if params.get("delete_file") and isinstance(result, dict) and result.get("ok"):
            # its folder goes with it: attachments, drafts, the agent's own temp files (§8, §18), and the scratch
            # folders other devices made for it (gateway mode), through the gateway
            cleaned = await asyncio.to_thread(self.tmp.clean_session, str(params.get("id") or ""),
                                              str(params.get("kind") or "") or None, [chat_key])
            if cleaned:
                result["tmp_removed"] = len(cleaned)
            self._drop_remote_scratch(before.get("scratch_on"), chat_key)
            self._member_gone(member, str(params.get("kind") or ""), str(params.get("id") or ""))
        return result

    def _member_gone(self, member: dict | None, kind: str, session_id: str) -> None:
        """A project member's session was deleted here: the gateway marks the member missing (§5.5)."""
        if member and kind and session_id:
            self._bind_soon({"project_id": member["id"], "member_id": member["member_id"], "kind": kind,
                             "session_id": session_id, "rid": None, "handle": None, "state": "gone"})

    # -- runs ------------------------------------------------------------------------------------------------
    async def _bind(self, kind: str, workdir: str, mode: str, context: dict, name: str | None) -> dict | None:
        """The run's workspace handle and mailbox address from the gateway (§1, §10), or None without one."""
        device = self._device()
        if mode == "gateway":
            target, target_dir = context.get("device"), context.get("workdir")
        else:
            target, target_dir = device.get("id"), workdir
        if not target:
            return None
        args = {"device_id": target, "workdir": target_dir or "", "kind": kind}
        if name:
            args["name"] = name
        bound = await self._gateway_call("agent_handle", args)
        if bound is None or "error" in bound or not bound.get("workspace_id"):
            if name and bound is not None:  # the name may be taken by a live session: an automatic one instead
                args.pop("name", None)
                bound = await self._gateway_call("agent_handle", args)
            if bound is None or "error" in bound or not bound.get("workspace_id"):
                return bound if isinstance(bound, dict) and "error" in bound else None
        return bound

    async def agent_run_open(self, params: dict, *, author=None, shared_prompt=None) -> dict:
        """Open a run; opens of the same session are serialised (§5), so the second sees the first's run.
        ``command: {id, args}``: the prompt sent is that command's expansion and the chat shows ``/name args`` (§20)."""
        params = {k: v for k, v in params.items() if k not in ("shown", *PRIVATE_FIELDS)} \
            if isinstance(params, dict) else {}
        project = params.pop("project", None)
        params.pop("origin", None)  # a project's own (below), never a console's
        origin_meta = params.pop("origin_meta", None)
        if project is not None:
            return await self._open_member(params, project, origin_meta)
        trusted = {k: v for k, v in {"author": author, "shared_prompt": shared_prompt}.items() if v is not None}
        if params.get("command") is None:
            return await self._open_one(params, trusted) if trusted else await self._open_one(params)
        done = await self._expand_command(str(params.get("kind") or ""), params.pop("command"),
                                          params.get("workdir"), params.get("context"))
        if "error" in done:
            return done
        expanded = {**params, "prompt": done["text"], "shown": done["shown"]}
        result = await self._open_one(expanded, trusted) if trusted else await self._open_one(expanded)
        if isinstance(result, dict) and "error" not in result:
            result["expanded"] = done["text"]
        return result

    async def _open_member(self, params: dict, project: Any, origin_meta: Any) -> dict:
        """``agent_run_open`` with ``project`` (docs/projects.md §5.2): a new member's session opened with its intro
        turn. The permission is this device's own computation (§8.1); the caller's ``permission`` is ignored."""
        snapshot = self._snapshot(project)
        if snapshot is None:
            return _error("项目快照不对", "bad_request")
        kind = str(params.get("kind") or "")
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        prompt = params.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return _error("新成员的入组消息是空的", "bad_request")
        params.pop("command", None)
        permission, _auto, access, reason = self._project_permission(
            d, "full" if _wants_full(project) else snapshot["fallback"], snapshot["fallback"])
        params["permission"] = permission
        params.update({key: value for key, value in snapshot.get("runtime", {}).items()
                       if key != "model" or not api_config.is_api_kind(kind)})
        given = origin_meta if isinstance(origin_meta, dict) else {}
        meta = self._origin_meta(snapshot, {"project_id": snapshot["id"], "member_id": snapshot["member_id"]},
                                 intro=given.get("intro") is True or None)
        result = await self._open_one(params, internal={"project": snapshot, "origin": "project",
                                                        "origin_meta": meta, "auto_approve": False})
        if isinstance(result, dict) and "error" not in result:
            result["access"] = access
            if reason:
                result["reason"] = reason
        return result

    async def _open_one(self, params: dict, internal: dict | None = None) -> dict:
        """``internal``: what only the hub sets (a project run: its snapshot, the turn's origin and automatic approval,
        the lease of the turn it opens with), never a console's parameters."""
        resume_id = str(params.get("resume_id") or "").strip()
        if not resume_id:
            return await self._open(params, internal)
        key = (str(params.get("kind") or ""), resume_id)
        entry = self._open_locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._open(params, internal)
        finally:
            entry[1] -= 1
            if not entry[1]:
                self._open_locks.pop(key, None)

    async def _open(self, params: dict, internal: dict | None = None) -> dict:
        given = internal or {}
        peer_api = given.get("peer_api")
        shared_prompt = given.get("shared_prompt")
        reference = params.get("prompt_ref")
        project = given.get("project")
        if reference is not None or (isinstance(project, dict) and self.gateway):
            from . import prompt_library as library
            try:
                if shared_prompt:
                    raise library.LibraryError("提示词作用域不正确", "prompt_scope")
                if reference is not None:
                    library.check_reference(reference, "gateway", gateway=True)
                view = await self._gateway_call("prompt_library_get", {})
                if reference is not None:
                    if reference.get("authority") != (view or {}).get("authority"):
                        raise library.LibraryError("所选提示词库和当前网关不匹配", "prompt_scope")
                    selected = reference.get("preset")
                    doc = library.resolve(view, reference, selected)
                    shared_prompt = {"doc": doc, "preset": selected}
                elif isinstance(view, dict) and view.get("revision"):
                    selected = project.get("runtime", {}).get("preset") or "default"
                    doc = library.resolve(view, library.ref(view, selected), selected)
                    shared_prompt = {"doc": doc, "preset": selected}
                elif isinstance(view, dict) and view.get("error") or project.get("runtime", {}).get("preset"):
                    raise library.LibraryError("网关当前不能提供项目预设，不会用本机提示词库替代", "prompt_library_unavailable")
            except library.LibraryError as exc:
                return _error(str(exc), exc.code)
        kind = str(params.get("kind") or "")
        if kind.startswith("api:gw.") and peer_api is None:
            await self.api.pull()
        defs = self.definitions()
        d = defs.get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        context = params.get("context") if isinstance(params.get("context"), dict) else {}
        mode = "gateway" if context.get("mode") == "gateway" else "direct"
        if mode == "gateway" and not (context.get("device") and context.get("workdir")):
            return _error("经网关操作其他设备时，要选好目标设备和目录", "bad_context")
        storage = self.storage
        scoped_storage = bool(storage and storage.active.restricted)
        # author is resolved by the Manager-local UI or an authenticated
        # Gateway actor. A caller-supplied project/snapshot is never proof.
        trusted_chat = given.get("author") is not None
        if scoped_storage and storage.active.invalid:
            return _error("存储配置无效，请重新保存并重启", "storage_invalid")
        account = self._account()
        workdir_raw = params.get("workdir")
        chosen = os.path.abspath(os.path.expanduser(workdir_raw.strip())) if isinstance(workdir_raw, str) and \
            workdir_raw.strip() else ""
        if chosen and sessions.same_dir(chosen, str(self._home(account))):
            # HOME is never a project folder (§8): what older consoles remember (their default, the Recent list,
            # the cwd of sessions from before session folders) means "no folder"; an older session whose CLI is
            # bound to HOME still goes on there (the relocate_unsupported fallback below)
            chosen = ""
        # the session's own folder (§8): the CLI's cwd when no project folder was chosen, or the project is on another
        # device (gateway); else only its scratch folder. A path that is such a folder (the cwd a session list shows
        # for one) means "that session's folder", never a project.
        if scoped_storage and not trusted_chat:
            chosen = ""  # a caller's own workdir/context is not a grant to a second local directory
        chosen_key = self.tmp.key_of(chosen) if chosen else None
        scratch = mode == "gateway" or not chosen or chosen_key is not None
        if not scratch and not os.path.isdir(chosen):
            return _error(f"工作目录不存在：{chosen}", "bad_workdir")
        resume_id = str(params.get("resume_id") or "").strip()

        # A session that already runs here (another tab, the cloud and the local console at once): never a
        # second CLI process on one transcript -- hand that run over, with this message when it can take one.
        live = self._live_run(kind, resume_id) if resume_id else None
        if resume_id and api_config.is_api_kind(kind) and not peer_api and (
                self.meta.get(kind, resume_id).get("peer_owner") or (live and (live.context or {}).get("peer_owner"))):
            return _error("独立模型会话只能由原组网设备继续", "peer_model_scope")
        if live is not None:
            if scoped_storage and live.permission == "full" and not trusted_chat:
                return _error("只能通过已验证的内部会话接续完全信任运行", "storage_trust_required")
            if given.get("peer_bound") or peer_api:
                return _error("这个独立组网会话已在运行，请继续现有运行", "busy")
            if given.get("project"):  # a project turn never rides on a console's open: it is told again
                return _error("这个会话已经在运行", "busy", rid=live.rid)
            return await self._attach(live, params)
        member = bool(given.get("project")) or bool(resume_id and self.meta.get(kind, resume_id).get("project"))
        if resume_id and not given.get("project"):
            stored, gated = self._stored_permission(kind, resume_id, remote=params.get("permission_remote") is True)
            # the stored choice carries on with where it was made: a full chosen remotely stays under the device's
            # gate (agents.allow_full_remote) even when a local open inherits it without naming a mode of its own
            inherited = {"permission_remote": params.get("permission_remote") is True
                         or self.meta.get(kind, resume_id).get("permission_remote") is True}
            if member:
                if stored is not None and params.get("permission_wanted") is None:
                    # a project member's session opened by the console (its chip locked, docs/projects.md §8.3):
                    # the owner's own earlier choice stays the session's, for when it leaves the project
                    params = {**params, "permission_wanted": stored, **inherited}
            elif stored is not None and (params.get("permission") is None or params.get("permission_explicit") is False):
                # no mode named (an older console, a script), or a console whose chip the owner did not change in
                # that window (`permission_explicit: false`: possibly stale, another device chose since): the session
                # goes on in the owner's stored choice (§5), as a live run's attach does
                params = {**params, "permission": "ask" if gated else stored, "permission_wanted": stored, **inherited}
        if scoped_storage and not trusted_chat and params.get("permission") == "full":
            params = {**params, "permission": "ask", "permission_wanted": "ask"}
        managed_full = params.get("permission") == "full" and trusted_chat
        if scoped_storage and d.adapter != "api" and not managed_full:
            return _error("当前没有可验证的 CLI 目录隔离。可使用本机 API 会话的受限文件工具。",
                          "storage_cli_unavailable")
        # the owner's full trust, lowered by the device's gate: the chat says so, never silently (§5)
        gate_note = not member and params.get("permission_wanted") == "full" and params.get("permission") != "full" \
            and not self._allow_full()
        stage = params.get("stage") if isinstance(params.get("stage"), str) else ""
        if stage and (not self._stage_for(stage, kind, resume_id) or stage in self._active_keys()):
            # unknown here (another device, a restart), handed out for another session, or a live run's: its files
            # fail the check below
            stage = ""
        try:
            files = await asyncio.to_thread(self.attachments.check, params.get("attachments"), [stage])
        except AttachError as exc:
            return _error(str(exc), exc.code)

        # The checks runs.open makes anyway, before the gateway hands out a handle and an address for nothing.
        if resume_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", resume_id):
            return _error("会话 ID 格式不对", "bad_resume_id")
        if resume_id and not d.resume:
            return _error(f"{d.label} 不支持续接已有会话，发消息会开一个新对话", "resume_unsupported")
        model = params.get("model")
        if model is not None and not (isinstance(model, str) and (not model.strip() or registry.model_ok(model.strip()))):
            return _error(registry.MODEL_ERROR, "bad_model")
        effort = params.get("effort")
        if effort is not None and not (isinstance(effort, str) and (not effort.strip() or registry.effort_ok(effort.strip()))):
            return _error(registry.EFFORT_ERROR, "bad_effort")
        # its key: the one the session already has, else the folder named, else the new chat's stage, else a new one
        # (a session folder's path counts only for the session being resumed: a new chat never shares one)
        key = self._known_key(kind, resume_id) or (chosen_key if resume_id else None) or stage or tmpdirs.new_key()
        if key in self._active_keys():  # another live run's folder (never two CLIs on one folder's internals)
            key = tmpdirs.new_key()
        fresh_key = not os.path.lexists(self.tmp.path(key))
        try:
            chat_dir = await asyncio.to_thread(self.tmp.create, key, account, kind=kind, session=resume_id or None)
        except (OSError, ValueError) as exc:
            return _error(f"无法创建会话文件夹：{exc}", "tmpdir_failed")

        async def discard() -> None:
            if fresh_key and not stage:
                await asyncio.to_thread(self.tmp.clean, key)
            else:  # the session's own (or the stage's uploads, kept for the next try): swept like any closed one
                await asyncio.to_thread(self.tmp.close, key)

        workdir = str(chat_dir) if scratch else chosen
        if not scratch:
            refused = await self._workdir_ok(workdir, kind, resume_id)
            if refused is not None:
                await discard()
                return refused
        moved_from, strict = await self._relocation(d, kind, resume_id, workdir, account)
        if isinstance(moved_from, dict) and scratch and moved_from.get("code") == "relocate_unsupported" \
                and isinstance(moved_from.get("old"), str) and os.path.isdir(moved_from["old"]):
            # a session from before session folders (it ran in HOME) whose CLI is bound to its folder: it goes on
            # there; its internals and drafts still go to the session folder
            workdir, moved_from, strict = moved_from["old"], None, False
            refused = await self._workdir_ok(workdir, kind, resume_id)
            if refused is not None:
                await discard()
                return refused
        if isinstance(moved_from, dict):
            await discard()
            moved_from.pop("old", None)
            return moved_from
        run_env = self.runs._env(account, None)
        api_spec: dict | None = None
        if d.adapter == "api":  # an API model (§16.4): no binary; its provider, model and key instead
            try:
                api_spec = self.api.run_spec(kind, run_env, local_only=True) if peer_api else self.api.run_spec(kind, run_env)
                if peer_api and (api_spec["provider"] != peer_api["provider"] or api_spec["model"] != peer_api["model"]):
                    raise PermissionError("提供设备的模型设置已变化，请重新确认")
            except LookupError as exc:
                await discard()
                return _error(str(exc), "unknown_kind")
            except PermissionError as exc:
                await discard()
                return _error(str(exc), getattr(exc, "code", "no_key"))
            if resume_id and not self.api.store.exists(resume_id) and self.meta.get(kind, resume_id) == {}:
                await discard()
                return _error("找不到这个会话，它可能已经被删除", "not_found")
            binary = "api"
        else:
            binary = await asyncio.to_thread(registry.locate, d, run_env, run_as=self._popen(account))
        if not binary:
            await discard()
            return _error(f"这台设备上没有找到 {d.label}，可以先在 Agent 菜单里安装", "not_installed")
        if stage and stage != key and files:
            # staged for a new chat, but the session already has a folder of its own: the files move there
            try:
                files = await asyncio.to_thread(self.attachments.move, files, key)
            except (AttachError, OSError) as exc:
                await discard()
                return _error(str(exc), getattr(exc, "code", "bad_attachment"))
        tmpdir = chat_dir
        internal = self.tmp.internal(key)
        rid = uuid.uuid4().hex[:12]

        # The mailbox address: a resumed session keeps the one it had (§10).
        previous = self.meta.get(kind, resume_id).get("address") if resume_id else None
        name = params.get("name") if isinstance(params.get("name"), str) and params.get("name").strip() else None
        if name is None and previous and "@" in previous:
            name = previous.rsplit("@", 1)[0]
        peer_bound = given.get("peer_bound")
        bound = peer_bound if peer_bound is not None or peer_api else await self._bind(kind, workdir, mode, context, name)
        events: list[dict] = []
        if gate_note:  # the owner's full trust, lowered by the device's gate: said in the chat, never silently
            events.append({"type": "error", "level": "warn", "text": GATE_NOTE})
        handle = address = ""
        if bound is not None and "error" not in bound:
            handle = bound.get("workspace_id") or ""
            address = bound.get("address_display") or bound.get("address") or ""
        elif mode == "gateway":
            await discard()
            reason = (bound or {}).get("error") or "网关不可达"
            return _error(f"经网关操作其他设备需要网关签发工作区：{reason}", "no_gateway")
        else:
            reason = (bound or {}).get("error")
            events.append({"type": "status", "state": "starting", "note": NO_GATEWAY_NOTE if not reason
                           else f"网关没有为这个对话分配邮箱（{reason}）：ask_user / 邮件暂不可用", "gateway": False})

        # gateway mode: the target device's own scratch folder for this session (its run-as HOME), reused by every
        # later run and resume (the same key); an old gateway or device has none: skipped silently
        target_scratch = await self._target_scratch(str(context.get("device") or ""), key) \
            if mode == "gateway" and handle and peer_bound is None else ""

        device = self._device()
        nx = ({"state": "local", "local_state": "ready", "ready": True, "use": "agent-nexus-peer",
               "url": peer_bound["peer_mcp_url"], "attach": "flags", "tool_prefix": "mcp__agent-nexus-peer__"}
              if peer_bound is not None else None if peer_api else
              await asyncio.to_thread(self._connector, kind, account, run_env, api_spec is not None, workdir, d))
        session_name = address.split("@", 1)[0] if address else (params.get("title") or f"{kind}-{rid[:6]}")
        variables = {
            "kind": kind, "mode": mode, "device": device.get("name") or "", "device_id": device.get("id") or "",
            "workdir": workdir, "tmpdir": str(tmpdir), "session": session_name, "address": address,
            "gateway": device.get("gateway") or "", "handle": handle, "owner": device.get("owner") or "",
        }
        if mode == "gateway":
            variables["context_device"] = (bound or {}).get("device_display") or (bound or {}).get("display_name") \
                or str(context.get("device"))
            variables["context_workdir"] = (bound or {}).get("path") or str(context.get("workdir"))
        variables["target_device"] = variables.get("context_device") or variables["device"]
        variables["target_workdir"] = variables.get("context_workdir") or workdir
        variables["target_scratch"] = target_scratch
        variables["folder_hint"] = folder_hint(variables, scratch=scratch and workdir == str(chat_dir))
        connector = connector_name(nx)
        variables.update(mcp=connector or "", mcp_prefix=(nx or {}).get("tool_prefix") or "" if connector else "",
                         mcp_state=(nx or {}).get("state") or "")
        if peer_bound is not None:
            variables["mcp_hint"] = ("本次会话只通过 agent-nexus-peer 本机 MCP 操作发起端已选目录。"
                                     "文件操作请用该连接器的 file_list、file_read、file_write（如已授权），"
                                     f"工作路径：{variables['target_workdir']}。不要用本地 shell 改发起端文件。")
            variables["gateway"] = ""
        else:
            variables["mcp_hint"] = mcp_hint(nx, variables) if handle else shadow_hint(nx)
        permission = str(params.get("permission") or "ask")
        # `anx devices / exec / wait / kill / cp` for the CLI's own shell: a private anx first on PATH and the
        # client's address (agents/anx_shim.py, docs/agent-chat.md §5)
        cli_env: dict = {}
        cli_path: list[str] = []
        console_url = self._console_url() if api_spec is None and peer_bound is None else None
        if console_url:
            shim = await asyncio.to_thread(anx_shim.write, internal, self.root,
                                         owner=tmpdirs.account_owner(account))
            if shim:
                cli_path.append(shim)
            cli_env["ANX_CONSOLE_URL"] = console_url
        variables["devices_cli"] = devices_cli_hint(
            kind=kind, adapter=d.adapter, permission=permission, runnable=bool(cli_path),
            local_state=self._local_mcp_state())
        draft = params.get("draft") if not shared_prompt and isinstance(params.get("draft"), dict) else None
        if draft is None and not shared_prompt and isinstance(params.get("fragments"), list):
            draft = {"fragments": params["fragments"], "presets": self.prompts.load()["presets"]}
        preset = params.get("preset") if isinstance(params.get("preset"), str) else None
        # a project's session (docs/projects.md §5.3): the snapshot the hub was handed, else the one its metadata keeps
        snapshot = given.get("project") if isinstance(given.get("project"), dict) else None
        if snapshot is None and resume_id:
            snapshot = self._snapshot(self.meta.get(kind, resume_id).get("project_snapshot"))
        saved_vars = dict(variables)
        variables.update(prompts_mod.project_variables(snapshot, handle))
        rendered = None
        try:
            if shared_prompt:
                draft, preset = shared_prompt["doc"], shared_prompt["preset"]
                if shared_prompt.get("peer"):
                    variables["mode"] = "direct"  # never inject gateway-workspace instructions into a peer-only run
                rendered = prompts_mod.render_doc(draft, preset, variables,
                                                   force=(prompts_mod.PROJECT_FRAGMENT,) if snapshot else ())
                system_prompt = rendered["text"]
            elif peer_api or peer_bound:
                # Legacy runs without a selected library get only shipped peer-safe defaults, never private templates.
                rendered = prompts_mod.render_doc(prompts_mod.normalize({}), None, {**variables, "mode": "direct"})
                system_prompt = rendered["text"]
            else:
                rendered = self.prompts.render(preset, variables, draft=draft,
                                               force=(prompts_mod.PROJECT_FRAGMENT,) if snapshot else ())
                system_prompt = rendered["text"]
        except Exception as exc:  # noqa: BLE001 - legacy local prompt errors keep their old behavior
            if shared_prompt:
                await discard()
                if handle:
                    await self._release(handle)
                return _error("未能渲染已指定的共享预设，未开始会话", "prompt_render_failed")
            log.warning("agents: rendering the system prompt failed: %s", exc)
            system_prompt = ""
            events.append({"type": "error", "level": "warn", "text": f"系统提示词没能生成（{exc}），这次不带提示词"})
        if params.get("system_prompt") is False and not shared_prompt:
            system_prompt = ""
        # what _rerender renders again from when the project changes (§5.3); the clock as it was at the start
        render_inputs = {"preset": preset, "draft": draft, "shared": bool(shared_prompt),
                         "off": params.get("system_prompt") is False and not shared_prompt or rendered is None,
                         "variables": {**saved_vars, **{k: (rendered or {}).get("variables", {}).get(k, "")
                                                        for k in ("date", "time", "os")}}}

        console = {key: params[key] for key in ("kind", "workdir", "prompt", "resume_id", "permission", "title",
                                                "model", "effort", "shown", "permission_wanted",
                                                "permission_remote") if key in params}
        console["workdir"] = workdir
        if api_spec is not None and peer_api:
            api_spec.update(restricted=True, peer_permit=peer_api["permit"])
            if handle and nx is not None:
                api_spec.update(handle=handle, mode=mode, mcp_url=nx["url"])
        elif api_spec is not None and handle:
            # ask_user / mail_send of an API model (§16.4): through the gateway, as this run's mailbox address
            api_spec.update(handle=handle, gateway=self._gateway_call, mode=mode)
            if nx is not None and nx.get("ready"):
                api_spec.update(mcp_url=nx["url"])  # the 本机 MCP's tools, the handle filled in
        if scoped_storage and api_spec is not None and not peer_api and not managed_full:
            # Only the local Hub constructs this trusted set. The CLI/API
            # request cannot submit storage roots, cache keys or a trust bit.
            roots = [storage.active.work_directory, str(chat_dir)]
            if trusted_chat and chosen and not scratch:
                roots.append(workdir)
            api_spec["storage_roots"] = roots
            api_spec.pop("mcp_url", None)  # no unbound gateway MCP escape for a scoped internal session
            api_spec["storage_deny"] = [*self._state_dirs(), str(self.root / "plugin-data"),
                                        str(self.root / "agent-nexus.json")]
        extra: dict = {"api": api_spec} if api_spec is not None else {}
        if scoped_storage:
            extra["storage_full_at_open"] = managed_full
        # what follows from the permission mode, derived again when the console switches a run's mode (§5)
        derived: dict[str, Any] = {}
        if nx is not None and api_spec is None:
            use = nx.get("use")
            if nx.get("local_state") not in ("off", "exposed"):
                extra["mcp_url"] = nx["url"]  # {mcp_url} of custom CLIs
            if nx.get("attach") == "flags" and use:
                extra["mcp_attach"] = {"name": use, "url": nx["url"], "gateway": mode == "gateway"}
            run_only = nx.get("attach") == "flags" and use == MCP_NAME
            if use and kind == "codex" and (run_only or (connector_name(nx) and nx.get("source") != "account:chatgpt"
                                                         and nx["state"] != "gateway_account")):
                # codex exec never asks: the tools this permission mode allows are approved, every other tool of
                # the connector is left out of the run (enabled_tools), never approved
                extra["mcp_approve"] = [use]
                derived["mcp_enabled_tools"] = lambda p: approved_tools(p, mode)
                tools_ok = approved_tools(permission, mode)
                if tools_ok is not None:
                    extra["mcp_enabled_tools"] = tools_ok
            if use and kind == "claude" and connector_name(nx):
                prefix = nx.get("tool_prefix") or ""
                derived["mcp_allow"] = lambda p: claude_allowed(prefix, p, mode) or None
                allowed = claude_allowed(prefix, permission, mode)
                if allowed:
                    extra["mcp_allow"] = allowed
            if kind == "codex" and nx.get("state") == "gateway_account" and nx.get("attach") != "flags":
                # an account app's tools need an approval codex exec never gives, and the 本机 MCP cannot stand in
                events.append({"type": "error", "level": "warn",
                               "text": f"Codex 的 ChatGPT 账户连接器 {use or ''} 的工具需要审批，codex exec 无法审批；"
                                       f"本机 MCP 当前不可用（{nx.get('local_reason') or nx.get('local_state') or '未知'}），"
                                       "本次对话调用不了 Agent Nexus 工具"})
            observe = self._observer(kind, account)
            if observe is not None:
                extra["on_mcp"] = observe
            if mode == "gateway" and can_attach(nx) is False:
                events.append({"type": "error", "level": "warn",
                               "text": f"{d.label} 无法接入 Agent Nexus MCP（{nx.get('local_reason') or '本机 MCP 不可用'}），"
                                       "经网关模式下它调用不了 use_device / 文件工具"})
        elif nx is None and mode == "gateway" and api_spec is None:
            try:
                names = await asyncio.to_thread(registry.gateway_mcp_names, kind, self._home(account, run_env),
                                                run_env, str(device.get("gateway") or ""))
            except Exception:  # noqa: BLE001 - a broken CLI config must not block the chat
                names = None
            if names == []:
                events.append({"type": "error", "level": "warn",
                               "text": f"{d.label} 没有配置 Agent Nexus MCP 连接器，经网关模式下它调用不了 use_device / "
                                       "文件工具；先在 CLI 里加上网关的 MCP 地址"})
            elif names and kind == "codex":
                derived["mcp_approve"] = lambda p: names if p != "readonly" else None
                if permission != "readonly":
                    extra["mcp_approve"] = names
        if derived:
            extra["permission_extra"] = lambda p: {key: fn(p) for key, fn in derived.items()}
        if d.adapter == "codex-exec" and not sessions.same_dir(workdir, str(tmpdir)):
            # the sandbox (workspace-write) only lets codex write its cwd and the system temp: the session folder,
            # where the prompt tells it to put its drafts, is added for this run (never to config.toml)
            extra["codex_writable_roots"] = [str(tmpdir)] + await asyncio.to_thread(
                codex_writable_roots, self._home(account, run_env), run_env)
        self._keys[rid] = key
        try:
            result = await self.runs.open(console, binary=binary, system_prompt=system_prompt, tmpdir=str(tmpdir),
                                          address=address, rid=rid, events=events, extra=extra, workdir_ok=True,
                                          env=cli_env or None, path_first=cli_path or None, files=files,
                                          strict_resume=strict, origin=given.get("origin"),
                                          origin_meta=given.get("origin_meta"),
                                          auto_approve=bool(given.get("auto_approve")))
        except RunError as exc:
            self._keys.pop(rid, None)
            await discard()
            if handle:
                await self._release(handle)
            return _error(str(exc), exc.code)
        run = self.runs.runs.get(rid)
        if run is None and handle:  # closed already (it failed at once): its on_close had no handle to release
            self._release_soon(handle)
        if run is not None:
            author = given.get("author")
            if author and resume_id and self.meta.get(kind, resume_id).get("author") != author:
                author = None  # opening somebody else's or an unknown session is not authorship
            run.context = {"mode": mode, "handle": handle, "preset": preset or "default",
                           # the handle's device (gateway id and name): remote file_change events name the handle
                           "handle_device": str((bound or {}).get("agent_id") or (bound or {}).get("device_id") or "")
                           if handle else "",
                           "handle_device_name": str((bound or {}).get("device_display")
                                                     or (bound or {}).get("display_name") or "") if handle else "",
                           "context_device": variables.get("context_device"),
                           "context_workdir": variables.get("context_workdir"),
                           # as the console sent them (a device id, the folder typed / picked): stored with the
                           # session and listed with the run, so reopening it restores the same context
                           "context_device_id": str(context.get("device") or "") if mode == "gateway" else "",
                           "context_workdir_raw": str(context.get("workdir") or "") if mode == "gateway" else "",
                           "peer_owner": (peer_api or peer_bound or {}).get("device_id"),
                           "peer_model_binding": (peer_api or {}).get("binding"),
                           "author": author,
                           "connector": {"state": (nx or {}).get("state"), "use": connector_name(nx) or None,
                                         "attach": (nx or {}).get("attach")},
                           # the session folder (§8): the cwd when ``scratch``; the target device's own (gateway)
                           "chat_key": key, "scratch": workdir == str(chat_dir), "target_scratch": target_scratch,
                           "render": render_inputs}
            if snapshot is not None:  # a project's run (docs/projects.md §5.2, §6.2)
                run.context["project"] = snapshot
                run.project_id = snapshot["id"]
                turn = given.get("project_turn")
                if isinstance(turn, dict):
                    run.context["project_turn"] = turn
                    self._project_started(run, turn)
                if run.session_id:
                    self._project_bound(run, run.session_id)
        # (after the run's context is set: a turn that ends meanwhile finds its project turn)
        staged = self._stages.pop(stage, None) if stage else None
        if stage and stage != key and staged and staged["fresh"] and not await asyncio.to_thread(self._claimed, stage):
            # a folder made for this new chat's uploads, whose files moved into the session's own folder: not needed
            await asyncio.to_thread(self.tmp.remove, stage)
        try:
            if mode == "direct" and workdir != str(chat_dir) and not sessions.same_dir(workdir, str(self._home(account))):
                # a chosen project folder only: gateway mode's and a session folder are no folder anyone picked
                await asyncio.to_thread(self.recent.add, workdir, kind=kind)
        except (OSError, ValueError):
            pass
        if resume_id and address:
            try:
                self.meta.set(kind, resume_id, managed=True, rid=rid, address=address)
            except (OSError, ValueError):
                pass
        if resume_id and moved_from and run is not None:
            try:  # listed in its new folder at once (no longer "目录已不存在"), before the CLI writes there
                self.meta.set(kind, resume_id, cwd=workdir)
            except (OSError, ValueError):
                pass
            result["moved_from"] = moved_from
        if resume_id and run is not None:  # the model this open asked for; None: the CLI's default (§16.7)
            try:
                self.meta.set(kind, resume_id, model=result.get("model") or None, effort=result.get("effort") or None)
            except (OSError, ValueError, TypeError):
                pass
        # the context the session now runs in (a gateway target, or cleared for direct): a resumed one at once, a new
        # one whose id arrived before run.context was set here too (else _on_session records it)
        session_id = resume_id or (getattr(run, "session_id", None) if run is not None else None)
        if session_id and run is not None:
            try:
                self.meta.set(kind, session_id, context=self._meta_context(run.context), chat=key,
                              peer_owner=run.context.get("peer_owner"), peer_model_binding=run.context.get("peer_model_binding"),
                              author=run.context.get("author"),
                              scratch_on=str(context.get("device") or "") if target_scratch else None)
            except (OSError, ValueError):
                pass
        result.update(mode=mode, handle=handle or None, gateway=bool(handle) and not peer_api,
                      system_prompt_chars=len(system_prompt), chat_dir=str(chat_dir),
                      scratch=workdir == str(chat_dir), target_scratch=target_scratch or None)
        if not handle:
            result["note"] = NO_GATEWAY_NOTE
        return result

    async def _relocation(self, d: registry.AgentDef, kind: str, resume_id: str, workdir: str,
                          account: Any) -> tuple[Any, bool]:
        """A resume in another folder than the session's recorded one (§19): ``(old folder, True)`` when that is
        fine (Claude Code's transcript is copied into the new folder's project directory first), ``(None, False)``
        when it is not a move, or ``(error, False)``."""
        if not resume_id or d.adapter == "api":
            return None, False
        env = self._env(account)
        home = self._home(account, env)
        try:
            found = await asyncio.to_thread(sessions.find, {kind: d}, home, kind, resume_id, env=env)
        except Exception:  # noqa: BLE001 - an unreadable transcript: resumed as before
            log.debug("agents: finding session %s failed", resume_id, exc_info=True)
            return None, False
        if found:
            found = dict(found)
            self.meta.apply([found])  # a folder an earlier console run already moved it to
        old = (found or {}).get("cwd")
        if not old or sessions.same_dir(old, workdir):
            return None, False
        if not d.relocate:
            return _error(f"{d.label} 的会话和它原来的目录（{old}）绑定，不能换到别的目录续接；"
                          "可以在其他目录新开对话", "relocate_unsupported", old=old), False
        if d.adapter == "claude-stream":
            try:
                await asyncio.to_thread(sessions.relocate_claude, home, found, workdir, env=env)
            except OSError as exc:
                return _error(f"没能把会话记录复制到新目录（{exc}），原记录没有改动", "relocate_failed"), False
        return old, True

    async def _attach(self, run, params: dict) -> dict:
        """``agent_run_open`` for a session that already has a run: that run, and the message sent to it."""
        prompt = params.get("prompt") if isinstance(params.get("prompt"), str) else ""
        stage = params.get("stage") if isinstance(params.get("stage"), str) and \
            self._stage_for(params.get("stage"), run.kind, run.session_id or "") else ""
        key = self._run_key(run)
        try:
            files = await asyncio.to_thread(self.attachments.check, params.get("attachments"), [key, stage])
            if stage and files and key:  # staged for a new chat: into the run's own folder, where its CLI may read
                files = await asyncio.to_thread(self.attachments.move, files, key)
        except (AttachError, OSError) as exc:
            return _error(str(exc), getattr(exc, "code", "bad_attachment"), rid=run.rid)
        view = {"rid": run.rid, "attached": True, "session_id": run.session_id, "state": run.state,
                "address": run.address, "adapter": run.adapter.name, "tmpdir": run.tmpdir,
                "permission": run.permission, "permission_chosen": run.chosen_permission or None,
                "mode": (run.context or {}).get("mode", "direct"),
                "handle": (run.context or {}).get("handle") or None,
                "note": "这个会话已经在另一个窗口运行，已切换到那个对话"}
        if prompt.strip() or files:
            try:
                sent = {"rid": run.rid, "prompt": prompt}
                # the chip's mode only when the owner changed it in that window (``permission_explicit``): a window
                # that merely opened the session (a reload, a stale run list, another device) never lowers the
                # live run's mode -- the owner's full trust stays (docs/agent-chat.md §5). A remote "full" was
                # refused before this (agents.allow_full_remote).
                keys = ["model", "effort", "shown"]
                if params.get("permission_explicit") is True:
                    keys += ["permission", "permission_wanted", "permission_remote"]
                for key in keys:
                    if params.get(key) is not None:
                        sent[key] = params[key]
                await self.runs.send(sent, files=files)
            except RunError as exc:
                if exc.code == "busy":
                    return _error("这个会话已经在另一个窗口运行，上一轮还没结束；已切换到那个对话，等它结束再发",
                                  "busy", rid=run.rid, attached=True)
                return _error(str(exc), exc.code, rid=run.rid)
            view["state"] = run.state
            view["permission"] = run.permission
            view["permission_chosen"] = run.chosen_permission or None
            view["sent"] = True
        return view

    def _run_handlers(self) -> dict:
        base = self.runs.handlers()

        async def read(params: dict) -> dict:
            params = dict(params) if isinstance(params, dict) else {}
            try:
                params["wait"] = max(0.0, min(float(params.get("wait") or 0), READ_WAIT_S))
            except (TypeError, ValueError):
                params["wait"] = 0.0
            return await base["agent_run_read"](params)

        async def listing(params: dict) -> dict:
            result = await base["agent_run_list"](params)
            for view in result.get("runs", []) if isinstance(result, dict) else []:
                run = self.runs.runs.get(view.get("rid"))
                if run is not None and run.context:
                    view["mode"] = run.context.get("mode")
                    view["context_device"] = run.context.get("context_device")
                    view["context_workdir"] = run.context.get("context_workdir")
                    if run.context.get("scratch"):
                        view["scratch"] = True
                        view["where"] = (f"{run.context.get('context_device') or ''}:{run.context.get('context_workdir')}"
                                         if run.context.get("mode") == "gateway" else SCRATCH_LABEL)
                    if run.context.get("mode") == "gateway":
                        view["context"] = {"mode": "gateway", "device": run.context.get("context_device_id") or "",
                                           "workdir": run.context.get("context_workdir_raw") or ""}
                    project = run.context.get("project")
                    if isinstance(project, dict):  # docs/projects.md §12.6
                        view["project"] = {k: project.get(k) for k in ("id", "name", "member_id", "member_name")}
            return result

        async def send(params: dict) -> dict:
            params = dict(params) if isinstance(params, dict) else {}
            expanded = None
            if params.get("command") is not None:  # a prompt template (§20): expanded here, on the run device
                run = self.runs.runs.get(str(params.get("rid") or ""))
                if run is None:
                    return _error("这个对话已经结束或不存在", "not_found")
                done = await self._expand_command(run.kind, params.pop("command"), run.workdir, run.context)
                if "error" in done:
                    return done
                expanded = done["text"]
                params.update(prompt=expanded, shown=done["shown"])
            else:
                params.pop("shown", None)  # only an expansion shows other text than it sends
            given = params.pop("attachments", None)
            files: list[dict] = []
            if given:
                run = self.runs.runs.get(str(params.get("rid") or ""))
                if run is None:
                    return _error("这个对话已经结束或不存在", "not_found")
                stage = params.get("stage") if isinstance(params.get("stage"), str) and \
                    self._stage_for(params["stage"], run.kind, run.session_id or "") else ""
                key = self._run_key(run)
                try:
                    files = await asyncio.to_thread(self.attachments.check, given, [key, stage])
                    if stage and files and key:
                        files = await asyncio.to_thread(self.attachments.move, files, key)
                except (AttachError, OSError) as exc:
                    return _error(str(exc), getattr(exc, "code", "bad_attachment"))
            try:
                result = await self.runs.send(params, files=files)
            except RunError as exc:
                return _error(str(exc), exc.code)
            if expanded is not None and isinstance(result, dict):
                result["expanded"] = expanded
            return result

        return {**base, "agent_run_read": read, "agent_run_list": listing, "agent_run_send": send}

    # -- attachments (§18) -----------------------------------------------------------------------------------
    async def agent_attach_begin(self, params: dict) -> dict:
        """The session folder for the attachments of a chat that has no run yet: ``{stage, dir, limits}``. A resumed
        session gets its own folder (the key its metadata names), a new chat a new one; ``agent_run_open {stage}``
        then runs in it (§8, §18)."""
        now = time.time()
        for old, entry in list(self._stages.items()):
            if now - entry["at"] > attach_mod.STAGE_TTL_S:
                self._stages.pop(old, None)
        kind = params.get("kind") if isinstance(params.get("kind"), str) and params.get("kind") else None
        resume_id = params.get("resume_id") if isinstance(params.get("resume_id"), str) else None
        if resume_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", resume_id):
            resume_id = None
        known = self._known_key(kind or "", resume_id or "")
        stage = known or tmpdirs.new_key()
        account = self._account()
        try:
            await asyncio.to_thread(self.tmp.create, stage, account, kind=kind, session=resume_id)
            if stage not in self._active_keys():  # swept like a closed run's unless a run takes it
                await asyncio.to_thread(self.tmp.close, stage)
        except (OSError, ValueError) as exc:
            return _error(f"无法创建会话文件夹：{exc}", "tmpdir_failed")
        # what it was handed out for: a session's own folder only ever takes that session's uploads, and only a
        # fresh folder (a new chat's) may be removed once its files moved elsewhere
        self._stages[stage] = {"kind": kind or "", "at": now, "session": resume_id or "", "fresh": not known}
        return {"stage": stage, "dir": str(self.tmp.internal(stage) / attach_mod.FOLDER),
                "limits": {"chunk": attach_mod.CHUNK_MAX, "file_max": attach_mod.FILE_MAX,
                           "files": attach_mod.MESSAGE_FILES, "message_max": attach_mod.MESSAGE_MAX}}

    def _stage_for(self, stage: str, kind: str, session_id: str) -> bool:
        """``stage`` was handed out here for this conversation: the session's own folder for that very session, or a
        fresh one (a new chat's uploads, which may go to whichever session the chat becomes)."""
        entry = self._stages.get(stage) if isinstance(stage, str) else None
        if entry is None:
            return False
        if entry["fresh"]:
            return not entry["kind"] or not kind or entry["kind"] == kind
        return bool(session_id) and entry["session"] == session_id

    def _claimed(self, key: str) -> bool:
        """A session's metadata or the folder index names ``key`` as some session's folder."""
        if (self.tmp.entry(key) or {}).get("session"):
            return True
        try:
            return any(entry.get("chat") == key for entry in self.meta.all().values())
        except (OSError, ValueError):
            return True

    def _known_key(self, kind: str, session_id: str) -> str:
        """The folder key a session already has: its metadata's, else the newest the folder index remembers."""
        if not session_id:
            return ""
        key = self.meta.get(kind, session_id).get("chat") if kind else None
        if not tmpdirs.valid_key(key):
            key = self.tmp.key_for(session_id, kind or None)
        return key if tmpdirs.valid_key(key) else ""

    # -- session folders on another device (gateway mode, §8) ------------------------------------------------
    async def agent_scratch(self, params: dict) -> dict:
        """Another device's session works on a folder here (gateway mode): ``{op: open, key}`` makes (or reuses)
        ``~/.agent-nexus/chats/<key>/`` in this device's run-as HOME for its temporary files and returns
        ``{path}``; ``{op: remove, key}`` deletes such a folder (only one made this way, never a local session's)."""
        key, op = params.get("key"), params.get("op") or "open"
        if not tmpdirs.valid_key(key) or op not in ("open", "remove"):
            return _error("会话文件夹的编号或操作不对", "bad_request")
        entry = await asyncio.to_thread(self.tmp.entry, key)
        local = bool(entry) and not entry.get("remote")
        if op == "remove":
            if local or key in self._active_keys():
                return _error("这个文件夹属于这台设备自己的会话，不能远程删除", "not_allowed")
            removed = await asyncio.to_thread(self.tmp.remove, key)
            return {"removed": removed, "key": key}
        if local:
            return _error("这个编号已经是这台设备自己的会话文件夹", "key_taken")
        source = params.get("from") if isinstance(params.get("from"), str) and params.get("from") else "remote"
        try:
            path = await asyncio.to_thread(self.tmp.create, key, self._account(), internal=False, kind="remote",
                                           remote=source[:200])
            await asyncio.to_thread(self.tmp.close, key)  # its 7 days of idleness count from the last open
        except (OSError, ValueError) as exc:
            return _error(f"无法创建会话文件夹：{exc}", "tmpdir_failed")
        return {"path": str(path), "key": key}

    async def _patient_call(self, op: str, args: dict) -> dict | None:
        """``_gateway_call`` that is never cancelled (a cancelled link call can retire the link): after
        :data:`SCRATCH_TIMEOUT_S` the answer is no longer awaited (None) and dropped when it comes."""
        task = asyncio.ensure_future(self._gateway_call(op, args))
        self._releases.add(task)
        task.add_done_callback(self._releases.discard)
        done, _ = await asyncio.wait({task}, timeout=SCRATCH_TIMEOUT_S)
        return task.result() if done else None

    async def _target_scratch(self, device_id: str, key: str) -> str:
        """The scratch folder the target device of a gateway run made for this session ("" when the gateway or that
        device is too old, or it failed: skipped silently)."""
        if not device_id or not key:
            return ""
        result = await self._patient_call("agent_scratch", {"device_id": device_id, "key": key, "op": "open"})
        path = (result or {}).get("path") if isinstance(result, dict) and "error" not in result else None
        return path if isinstance(path, str) and path.strip() and len(path) < 2000 and "\n" not in path else ""

    def _drop_remote_scratch(self, devices: Any, key: str) -> None:
        """A deleted session's scratch folders on other devices: removed through the gateway, best effort."""
        if not key or not isinstance(devices, list):
            return

        async def drop() -> None:
            for device_id in devices[:8]:
                if isinstance(device_id, str) and device_id:
                    await self._patient_call("agent_scratch", {"device_id": device_id, "key": key, "op": "remove"})
        try:
            task = asyncio.get_running_loop().create_task(drop())
        except RuntimeError:
            return
        self._releases.add(task)
        task.add_done_callback(self._releases.discard)

    def _attach_target(self, params: dict) -> str:
        rid, stage = params.get("rid"), params.get("stage")
        if isinstance(rid, str) and rid:
            run = self.runs.runs.get(rid)
            if run is None or run.closed:
                raise AttachError("这个对话已经结束，请重新添加附件", "not_found")
            key = self._run_key(run)
            if not key or os.path.normcase(os.path.abspath(run.tmpdir)) != \
                    os.path.normcase(os.path.abspath(self.tmp.path(key))):
                raise AttachError("这个对话没有托管的会话文件夹，不能添加附件", "bad_request")
            return key
        if isinstance(stage, str) and stage in self._stages:
            return stage
        raise AttachError("附件的上传位置已经失效，请重新添加附件", "not_found")

    def agent_attach_put(self, params: dict) -> dict:
        """One chunk of an attachment (``{rid | stage, name, size, offset, data(base64), id?}``)."""
        try:
            return self.attachments.put(self._attach_target(params), params)
        except AttachError as exc:
            return _error(str(exc), exc.code)
        except OSError as exc:
            return _error(f"附件没能写入：{exc.strerror or exc}", "io_error")

    def agent_attach_drop(self, params: dict) -> dict:
        """Remove an attachment before it is sent (``{rid | stage, path | id}``)."""
        try:
            return self.attachments.drop(self._attach_target(params), params)
        except AttachError as exc:
            return _error(str(exc), exc.code)
        except OSError as exc:
            return _error(f"附件没能删除：{exc.strerror or exc}", "io_error")

    # -- slash commands (§20) -------------------------------------------------------------------------------
    def _command_dir(self, workdir: Any, context: Any) -> str | None:
        """The project folder whose command files count: a direct chat's own folder; none in gateway mode (the
        project lives on another device) or a chat without a project folder."""
        if isinstance(context, dict) and context.get("mode") == "gateway":
            return None
        if not isinstance(workdir, str) or not workdir.strip():
            return None
        path = os.path.abspath(os.path.expanduser(workdir.strip()))
        if self.tmp.key_of(path) or not os.path.isdir(path):
            return None
        return path

    async def agent_commands(self, params: dict) -> dict:
        """``{kind, family, commands: [record], live?}``: the slash commands of ``kind`` on this device (§20), its
        command files read only for their names and descriptions. ``rid``: also the live run's own list (the CLI's
        ``commands`` event). ``expand: {id, args}``: the expanded text instead (the preview of a project command)."""
        kind = str(params.get("kind") or "")
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        account = self._account()
        env = self._env(account)
        home = self._home(account, env)
        run = self.runs.runs.get(str(params.get("rid") or "")) if params.get("rid") else None
        if run is not None and run.kind != kind:
            run = None
        workdir = self._command_dir(run.workdir if run is not None else params.get("workdir"),
                                    (run.context if run is not None else None) or params.get("context"))
        if params.get("expand") is not None:
            try:
                done = await asyncio.to_thread(commands_mod.expand, kind, params.get("expand"), home, workdir, env,
                                               adapter=d.adapter)
            except commands_mod.CommandError as exc:
                return _error(str(exc), exc.code)
            return {"kind": kind, **done}
        found = await asyncio.to_thread(commands_mod.discover, kind, home, workdir, env, adapter=d.adapter)
        out: dict[str, Any] = {"kind": kind, "family": commands_mod.family(kind, d.adapter), "commands": found,
                               "project": bool(workdir)}
        if run is not None and getattr(run, "commands", None):
            out["live"] = run.commands
        else:  # a new chat: the list this CLI announced last for this account (in this folder, else anywhere),
            # until it says its own; another folder's list without that folder's project commands and skills
            seen = getattr(self.runs, "commands_seen", {})
            here = seen.get(runner_mod.commands_key(kind, home, workdir)) if workdir else None
            if here:
                out["live"] = here["live"]
            elif (other := seen.get(runner_mod.commands_key(kind, home, ""))):
                live = await asyncio.to_thread(self._without_project, kind, d.adapter, other, home, env)
                if live:
                    out["live"] = live
        return out

    @staticmethod
    def _without_project(kind: str, adapter: str, seen: dict, home: Path, env: dict) -> dict | None:
        """A list announced in another folder (§20), less the names of that folder's project commands and skills:
        they do not exist in this chat's folder (or in none), and are not shown outside their repository."""
        live, folder = seen.get("live"), seen.get("workdir")
        if not isinstance(live, dict):
            return None
        if not folder or not os.path.isdir(folder):
            return live if not folder else None
        project = commands_mod.project_names(kind, home, folder, env, adapter=adapter)
        out = dict(live)
        for key in ("names", "skills"):
            if isinstance(out.get(key), list):
                out[key] = [n for n in out[key] if n not in project]
        if isinstance(out.get("items"), list):
            out["items"] = [i for i in out["items"] if not (isinstance(i, dict) and i.get("name") in project)]
        return out

    async def _expand_command(self, kind: str, command: Any, workdir: str | None, context: Any) -> dict:
        """``agent_run_send`` / ``agent_run_open`` with ``command``: the expanded prompt (§20), or an error."""
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        account = self._account()
        env = self._env(account)
        try:
            return await asyncio.to_thread(commands_mod.expand, kind, command, self._home(account, env),
                                           self._command_dir(workdir, context), env, adapter=d.adapter)
        except commands_mod.CommandError as exc:
            return _error(str(exc), exc.code)

    # -- models (§16.7) --------------------------------------------------------------------------------------
    async def agent_models(self, params: dict) -> dict:
        """``{kind, models: [{id, label, desc?, default?, efforts?, default_effort?, hidden?}], default,
        default_effort, source: cli|saved|cache|session|hints, stale, cli_version, binary, effort, efforts}``: what
        the model and 思考强度 menus offer. Codex: the catalog of the binary in use (``model/list``), saved per
        account and CLI version and answered from disk at once while a stale one is asked again in the background;
        then its own models cache. ACP agents tell at session start (a running run's list); the rest are the
        definition's hints. ``efforts``: the levels of a CLI that does not list them per model (Claude's
        ``--effort``, when the binary has it); ``effort``: whether a level can be chosen at all."""
        kind = str(params.get("kind") or "")
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        account = self._account()
        env = self._env(account)
        home = self._home(account, env)
        out: dict[str, Any] = {"kind": kind, "models": [dict(h) for h in d.model_hints], "source": "hints",
                               "default": await asyncio.to_thread(_cli_default_model, kind, home, env),
                               "default_effort": await asyncio.to_thread(_cli_default_effort, kind, home, env),
                               "flag": bool(d.model_args), "protocol": d.adapter == "acp",
                               "effort": False, "efforts": []}
        if d.adapter == "api":
            return {**out, "models": [], "source": "api", "flag": False}
        if d.effort_args and d.adapter != "codex-exec":
            binary = await asyncio.to_thread(registry.locate, d, env, run_as=self._popen(account))
            levels = await asyncio.to_thread(registry.cli_efforts, d, binary, env, run_as=self._popen(account))
            if levels:
                out.update(effort=True, efforts=[{"id": level} for level in levels])
        if d.adapter == "codex-exec":
            found = await self._codex_catalog(d, env, account, fresh=bool(params.get("fresh")))
            out.update(effort=bool(d.effort_args), cli_version=found.get("cli_version"), binary=found.get("binary"))
            if found.get("models"):
                return {**out, **{k: v for k, v in found.items() if k != "error"}}
            listed = await asyncio.to_thread(codex_models_cache, home, env)
            if listed:
                return {**out, "models": listed, "source": "cache", "stale": True,
                        **({"note": found["error"]} if found.get("error") else {})}
            if found.get("error"):
                out["note"] = found["error"]
            return out
        if d.adapter == "acp":
            for run in self.runs.runs.values():
                choices = getattr(run.adapter, "model_choices", None)
                if run.kind == kind and choices is not None:
                    listed = [{k: c[k] for k in ("id", "label", "desc") if c.get(k)} for c in choices()]
                    if listed:
                        return {**out, "models": listed, "source": "session"}
        return out

    async def _codex_catalog(self, d: registry.AgentDef, env: dict, account: Any, *, fresh: bool = False,
                             binary: str | None = None, version: str | None = None) -> dict:
        """The catalog of Codex's binary in use (or ``binary`` / ``version``): ``{models, source, stale, checked_at,
        cli_version, binary}`` or ``{error, cli_version, binary}``.

        Saved per (account, kind, CLI version) in ``<root>/.anx/model-catalog.json``: a saved one is answered at once
        (``source: saved``; older than MODELS_TTL_S it is ``stale`` and asked again in the background, ``fresh``
        asks again now when the last ask is older than MODELS_RETRY_S). Nothing saved for this version: ``model/list``
        now (one app-server at a time per account and version; a failure is not asked again for MODELS_RETRY_S),
        else the catalog saved for another version of the CLI (``stale``, ``catalog_version``) -- never an empty list
        when a previous one exists."""
        name = getattr(account, "name", None) or ""
        # per Codex login too: another ChatGPT account / plan / an API key under the same OS user has its own list
        login = await asyncio.to_thread(model_catalog.login_fingerprint, self._home(account, env), env)
        if login:
            name = f"{name}#{login}"
        popen = self._popen(account)
        detail: dict = {"path": binary, "version": version, "chosen": "given", "source": None}
        if binary is None:
            detail = await asyncio.to_thread(registry.locate_detail, d, env, run_as=popen)
            binary, version = detail.get("path"), detail.get("version")
            if binary and not version:
                version = (await asyncio.to_thread(registry.binary_version, binary, env, run_as=popen,
                                                   version_args=d.version_args))[0]
        base = {"cli_version": version, "binary": model_catalog.binary_view({**detail, "path": binary,
                                                                            "version": version})}
        key = (name, d.kind, version or "?")

        def answer(entry: dict, source: str, stale: bool, **extra: Any) -> dict:
            return {**base, "models": entry["models"], "source": source, "stale": stale,
                    "checked_at": entry.get("checked_at"), **({"partial": True} if entry.get("partial") else {}),
                    **extra}

        saved = await asyncio.to_thread(self.catalog.get, name, d.kind, version)
        if saved is not None:
            age = time.time() - float(saved.get("checked_at") or 0)
            if binary and fresh and age > MODELS_RETRY_S:
                asked = await self._ask_models(key, d, binary, env, popen)
                if asked.get("models"):
                    return answer(asked, "cli", False)
            elif binary and age > MODELS_TTL_S:
                self._refresh_models(key, d, binary, env, popen)
            return answer(saved, "saved", age > MODELS_TTL_S)
        error = "这台设备上没有找到 Codex" if not binary else None
        if binary:
            asked = await self._ask_models(key, d, binary, env, popen)
            if asked.get("models"):
                return answer(asked, "cli", False)
            error = asked.get("error") or "Codex 没有列出模型"
        latest = await asyncio.to_thread(self.catalog.latest, name, d.kind, version)
        if latest is not None:
            other, entry = latest
            # a newer CLI's list may hold models and 思考强度 levels the one in use does not know (the menu then
            # offers only the levels every Codex takes)
            newer = not registry.version_key(version) or registry.version_key(other) > registry.version_key(version)
            note = f"没能向 Codex {version or ''} 取得模型列表（{error}），先显示 Codex {other} 时保存的列表".replace("  ", " ")
            if newer:
                note += "（那个版本更新，其中有些模型当前版本可能用不了）"
            return answer(entry, "saved", True, catalog_version=other, note=note, error=error,
                          **({"catalog_newer": True} if newer else {}))
        return {**base, "error": error}

    async def _ask_models(self, key: tuple, d: registry.AgentDef, binary: str, env: dict, popen: Any) -> dict:
        """``model/list`` of ``binary`` saved under ``key`` (account, kind, version): ``{models, checked_at}`` or
        ``{error}``. Callers of one key wait for the one asking (an app-server also starts the user's stdio MCP
        servers); a failure is answered from memory for MODELS_RETRY_S."""
        lock = self._models_locks.setdefault(key, asyncio.Lock())
        async with lock:
            saved = await asyncio.to_thread(self.catalog.get, key[0], key[1], None if key[2] == "?" else key[2])
            if saved is not None and time.time() - float(saved.get("checked_at") or 0) < MODELS_RETRY_S:
                return saved  # asked by the caller this one waited for
            tried = self._models_tried.get(key)
            if tried and time.monotonic() - tried[0] < MODELS_RETRY_S:
                return {"error": tried[1]}
            partial = self._models_partial.get(key)
            if partial and time.monotonic() - partial[0] < MODELS_RETRY_S:
                return partial[1]
            found = await asyncio.to_thread(codex_models, binary, env, popen)
            if found.get("models") and found.get("partial"):
                # some pages only: shown (better than nothing) but never saved as the catalog, and kept in memory
                # for MODELS_RETRY_S so the next menu does not start another app-server at once
                entry = {"models": found["models"], "checked_at": time.time(), "binary": binary, "partial": True}
                self._models_partial[key] = (time.monotonic(), entry)
                return entry
            if found.get("models"):
                self._models_tried.pop(key, None)
                self._models_partial.pop(key, None)
                return await asyncio.to_thread(self.catalog.put, key[0], key[1], None if key[2] == "?" else key[2],
                                               found["models"], binary=binary)
            error = found.get("error") or "Codex 没有列出模型"
            self._models_tried[key] = (time.monotonic(), error)
            return {"error": error}

    def _refresh_models(self, key: tuple, d: registry.AgentDef, binary: str, env: dict, popen: Any) -> None:
        """Ask ``model/list`` again in the background (stale-while-revalidate); one refresh per key at a time."""
        if key in self._models_refresh:
            return
        tried = self._models_tried.get(key)
        if tried and time.monotonic() - tried[0] < MODELS_RETRY_S:
            return

        async def refresh() -> None:
            try:
                await self._ask_models(key, d, binary, env, popen)
            except Exception:  # noqa: BLE001 - the saved catalog stays
                log.debug("agents: refreshing the model catalog failed", exc_info=True)

        try:
            task = asyncio.get_running_loop().create_task(refresh())
        except RuntimeError:
            return
        self._models_refresh[key] = task
        task.add_done_callback(lambda _t: self._models_refresh.pop(key, None))

    async def agent_model_check(self, params: dict) -> dict:
        """``{kind, model}`` -> whether the binary in use lists ``model`` (before a send, §16.7):
        ``{ok, known: true|false|null, model, cli_version, binary, message?, alternative?, upgrade?}``. Not listed:
        ``message`` says so in Chinese; ``alternative``: another install on this device (a higher version) whose
        catalog has it (``agent_binary_use`` switches to it); ``upgrade``: npm's latest is newer than the version in
        use (``agent_install {kind, method: "npm", update: true}``, only when the owner clicks it). ``known: null``:
        no catalog to check against (the send goes on)."""
        kind = str(params.get("kind") or "")
        model = str(params.get("model") or "").strip()
        d = self.definitions().get(kind)
        if d is None:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        if not registry.model_ok(model):
            return _error(registry.MODEL_ERROR, "bad_model")
        if d.adapter != "codex-exec":
            return {"ok": True, "known": None, "model": model}
        account = self._account()
        env = self._env(account)
        popen = self._popen(account)
        found = await self._codex_catalog(d, env, account)
        version = found.get("cli_version")
        result: dict[str, Any] = {"ok": True, "known": None, "model": model, "cli_version": version,
                                  "binary": found.get("binary")}
        if not found.get("models") or found.get("catalog_version") or found.get("partial"):
            return {**result, "note": "没能取得这个版本 Codex 的模型列表，无法事先确认"}
        if model_catalog.has_model(found["models"], model):
            return {**result, "known": True}
        result.update(ok=False, known=False)
        parts = [model_catalog.unsupported_text(d.label, version, model)]
        # another install of Codex on this device with a higher version (the one in use was chosen by hand)
        everything = replace(d, path="", path_source="", newest_binary=True)
        detail = await asyncio.to_thread(registry.locate_detail, everything, env, run_as=popen)
        in_use = os.path.normcase(os.path.realpath((found.get("binary") or {}).get("path") or ""))
        newer = sorted((c for c in detail.get("candidates") or [] if c.get("version")
                        and registry.version_key(c["version"]) > registry.version_key(version)
                        and os.path.normcase(os.path.realpath(c["path"])) != in_use),
                       key=lambda c: registry.version_key(c["version"]), reverse=True)
        for candidate in newer[:2]:
            other = await self._codex_catalog(d, env, account, binary=candidate["path"], version=candidate["version"])
            if model_catalog.has_model(other.get("models"), model):
                result["alternative"] = {k: candidate.get(k) for k in ("path", "version", "source")}
                parts.append(f"这台设备上的另一个 Codex（{candidate['version']}，{candidate['path']}）支持它，可以改用那个版本。")
                break
        npm_installs = [c for c in detail.get("candidates") or [] if c.get("source") == "npm"]
        if d.npm_package and npm_installs and "alternative" not in result:
            latest = await asyncio.to_thread(npm_latest, d.npm_package, env, popen)
            current = max((c.get("version") for c in npm_installs if c.get("version")), key=registry.version_key,
                          default=None)
            if latest and registry.version_key(latest) > registry.version_key(version):
                result["upgrade"] = {"method": "npm", "current": current, "latest": latest,
                                     "command": f"npm install -g {d.npm_package}@latest"}
                parts.append(f"npm 上的 Codex CLI 最新是 {latest}（这台设备用 npm 装的是 {current or '旧版本'}），"
                             "可以点「升级 Codex CLI」，升级后再试。")
        if len(parts) == 1:
            parts.append("换一个模型列表里有的模型，或者等 Codex 更新后再试。")
        result["message"] = "".join(parts)
        return result

    async def agent_binary_use(self, params: dict) -> dict:
        """``{kind, path | null}``: use this install of the CLI (one this device found, §16.7) instead of the
        automatic choice and agents.custom's path; ``path: null`` goes back to them."""
        kind = str(params.get("kind") or "")
        defs = self.cli_definitions()
        if kind not in defs:
            return _error(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        path = params.get("path")
        if path is not None and path != "":
            if not isinstance(path, str):
                return _error("路径不对", "bad_path")
            account = self._account()
            env = self._env(account)
            everything = replace(defs[kind], path="", path_source="", newest_binary=False)
            found = await asyncio.to_thread(registry.locate_all, everything, env)
            wanted = os.path.normcase(os.path.realpath(path))
            if not any(os.path.normcase(os.path.realpath(c["path"])) == wanted for c in found):
                return _error("只能选这台设备上找到的安装", "unknown_binary")
        # read-modify-write in one step: two clicks (two tabs) never drop each other's choice
        async with self._choices_lock:
            choices = self._binary_choices()
            if path is None or path == "":
                choices.pop(kind, None)
            else:
                choices[kind] = path
            try:
                import json
                folder = self.root / ".anx"
                folder.mkdir(parents=True, exist_ok=True)
                temp = folder / (BINARY_CHOICE_FILE + ".tmp")
                temp.write_text(json.dumps(choices, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(temp, folder / BINARY_CHOICE_FILE)
            except OSError as exc:
                return _error(f"没能保存：{exc}", "io_error")
            self._choices_cache = None
        registry.invalidate(kind)
        return {"ok": True, "kind": kind, "path": choices.get(kind)}

    # -- folders ---------------------------------------------------------------------------------------------
    async def agent_dirs(self, params: dict) -> dict:
        home = str(self._home(self._account()))
        # drives: on by default on Windows (an older console never asks for them); ``drives: false`` leaves them out
        drives = False if params.get("drives") is False else None
        path = params.get("path") if isinstance(params.get("path"), str) and params.get("path").strip() else None

        def listing() -> tuple[list[dict], dict]:  # drive enumeration and realpath: off the event loop
            entries = self._root_entries(drives=drives)
            return entries, workdirs.list_dirs(path, entries, hidden=bool(params.get("hidden")))

        roots, listed = await asyncio.to_thread(listing)
        if "error" in listed:
            return listed
        kind = params.get("kind") if isinstance(params.get("kind"), str) else None
        # HOME is no project folder any more (§8): older versions put it in the Recent list for every chat without one
        recent = [r for r in await asyncio.to_thread(self.recent.list, kind=kind)
                  if not sessions.same_dir(r.get("path") if isinstance(r, dict) else r, home)]
        listed.update(home=home, workspaces=[r for r in roots if r["kind"] == "workspace"], recent=recent)
        return listed

    # -- the handler table -----------------------------------------------------------------------------------
    def handlers(self, *, peer_only: bool = False) -> dict[str, Callable[[dict], Awaitable[dict]]]:
        """The ``agents/1`` reverse RPCs (§13): exactly :data:`OPS`. None of them raises."""
        def scoped(kind, sid=None, rid=None):
            run = self.runs.runs.get(rid) if isinstance(rid, str) else None
            if run and api_config.is_api_kind(run.kind) and (run.context or {}).get("peer_owner"):
                return True
            return bool(api_config.is_api_kind(kind) and isinstance(sid, str)
                        and self.meta.get(kind, sid).get("peer_owner"))

        def guard(name: str, fn: Callable[[dict], Any]):
            async def handler(params: Any = None) -> dict:
                params = params if isinstance(params, dict) else {}
                try:
                    if self.storage and self.storage.active.restricted and name in ("agent_file_stat", "agent_file_read"):
                        return _error("此文件入口没有可验证的会话目录绑定，请使用受限会话的文件工具",
                                      "storage_file_scope")
                    if not peer_only and name.startswith(("agent_session", "agent_run")) and scoped(
                            params.get("kind"), params.get("session_id") or params.get("id"), params.get("rid")):
                        return _error("独立模型会话只能由原组网设备操作", "peer_model_scope")
                    result = fn(params)
                    if asyncio.iscoroutine(result):
                        result = await result
                    field = {"agent_sessions": "sessions", "agent_run_list": "runs"}.get(name)
                    if not peer_only and field and isinstance(result, dict):
                        items = result.get(field, [])
                        result[field] = [r for r in items if not scoped(r.get("kind"), r.get("id"), r.get("rid"))]
                        if len(result[field]) != len(items):
                            result.pop("groups", None)
                except RunError as exc:
                    return _error(str(exc), exc.code)
                except Exception as exc:
                    log.exception("agents: %s failed", name)
                    return _error(f"出错了：{exc}", "internal")
                return result if isinstance(result, dict) else {"result": result}
            handler.__name__ = name
            return handler

        def threaded(fn: Callable[[dict], dict]) -> Callable[[dict], Awaitable[dict]]:
            async def call(params: dict) -> dict:
                return await asyncio.to_thread(fn, params)
            return call

        prompt_ops = self.prompts.handlers()
        table: dict[str, Callable[[dict], Any]] = {
            "agent_info": self.agent_info, "agent_install": self.agent_install,
            "agent_install_job": self.agent_install_job,
            "agent_sessions": self.agent_sessions, "agent_session_read": self.agent_session_read,
            "agent_sidebar": self.agent_sidebar,
            "agent_session_meta": self.agent_session_meta,
            **self._run_handlers(),
            "agent_run_open": self.agent_run_open,
            "agent_dirs": self.agent_dirs,
            "agent_prompts": threaded(prompt_ops["agent_prompts"]),
            "agent_prompt_save": threaded(prompt_ops["agent_prompt_save"]),
            "agent_prompt_preview": threaded(prompt_ops["agent_prompt_preview"]),
            "agent_tmp_list": threaded(self.tmp.op_list), "agent_tmp_clean": threaded(self.tmp.op_clean),
            "agent_models": self.agent_models, "agent_model_check": self.agent_model_check,
            "agent_commands": self.agent_commands,
            "agent_binary_use": self.agent_binary_use,
            "agent_file_stat": threaded(self.files.handlers()["agent_file_stat"]),
            "agent_file_read": threaded(self.files.handlers()["agent_file_read"]),
            "agent_attach_begin": self.agent_attach_begin,
            "agent_attach_put": threaded(self.agent_attach_put),
            "agent_attach_drop": threaded(self.agent_attach_drop),
            "agent_scratch": self.agent_scratch,
            **self.api.handlers(),
            **self.proxy_ops.handlers(),
        }
        assert set(table) == set(OPS), set(table) ^ set(OPS)
        return {name: guard(name, table[name]) for name in OPS}


FULL_REFUSED = "这台设备不允许远程以“完全信任”运行 Agent（agent-nexus.json 里 agents.allow_full_remote），请改用其他权限模式"


def _threaded(fn: Callable[[dict], dict]) -> Callable[[Any], Awaitable[dict]]:
    async def call(params: Any = None) -> dict:
        try:
            return await asyncio.to_thread(fn, params if isinstance(params, dict) else {})
        except Exception as exc:  # noqa: BLE001 - a handler never raises to the wire
            return _error(f"出错了：{exc}", "internal")
    return call


def _scrub(params: Any, allow_full: Callable[[], bool], *snapshots: str) -> dict:
    """A gateway's project call made safe (docs/projects.md §4.2): the private fields (:data:`PRIVATE_FIELDS`) gone,
    also from the snapshot, and the snapshot's ``full`` forced off when the device does not allow remote full now."""
    params = {k: v for k, v in params.items() if k not in PRIVATE_FIELDS} if isinstance(params, dict) else {}
    full_ok = None
    for key in snapshots:
        value = params.get(key)
        if isinstance(value, dict):
            value = {k: v for k, v in value.items() if k not in PRIVATE_FIELDS}
            if full_ok is None:
                full_ok = bool(allow_full())
            if not full_ok:
                value["full"] = False
            params[key] = value
    return params


def _forced_full(params: Any, key: str, allowed: Callable[[], bool]) -> bool:
    """Whether ``params[key].full`` asks for full trust that this device does not allow remotely right now."""
    snapshot = params.get(key) if isinstance(params, dict) else None
    return isinstance(snapshot, dict) and snapshot.get("full") is True and not allowed()


def _disabled_reason(result: Any, forced: bool) -> Any:
    """The project wanted full trust and the device's gate said no (§8.4): the member card says why
    (``reason: permission_disabled``), which the device itself cannot tell once ``full`` was forced to false."""
    if forced and isinstance(result, dict) and result.get("access") in ("ask", "edits") and not result.get("reason"):
        return {**result, "reason": "permission_disabled"}
    return result


def remote_handlers(handlers: dict, *, allow_full: bool | Callable[[], bool],
                    files: FileView | None = None, session_identity=None, session_hub=None) -> dict:
    """The handlers other devices and the cloud console reach (feature ``agents/1``): the same table, except
    that ``permission: full`` is refused unless the device allows it (``agents.allow_full_remote``), and
    ``agent_info`` says so (``policy.full``) so the console can grey the mode out instead of failing later; so is
    switching a run to ``full`` (``agent_run_send``).

    ``allow_full`` is read on every call when it is a callable (the device's setting as it is now). The project
    handlers (``project_handlers``: join, notice; and ``agent_run_open`` with a ``project``) lose any private field a
    caller sent and get ``project.full`` / ``snapshot.full`` forced to false while the device says no
    (docs/projects.md §4.2); ``agent_run_open`` with a ``project`` ignores ``permission`` (the device works it out).

    ``files`` is the hub's file view when the device's file share (``files.enabled``) is OFF: then
    ``agent_file_stat`` / ``agent_file_read`` only reach the managed tmp area (the chat's attachments), so
    the agents table is no way around the owner's "other devices may not fetch files here" switch."""
    if not callable(allow_full):
        fixed = bool(allow_full)
        allow_full = lambda: fixed
    full_ok: Callable[[], bool] = allow_full

    def allowed() -> bool:
        try:
            return bool(full_ok())
        except Exception:  # noqa: BLE001 - an unreadable setting is "no"
            return False

    out = dict(handlers)
    if files is not None:
        confined = files.confined_view().handlers()
        out["agent_file_stat"] = _threaded(confined["agent_file_stat"])
        out["agent_file_read"] = _threaded(confined["agent_file_read"])
    base_open, base_info, base_send = handlers["agent_run_open"], handlers["agent_info"], handlers["agent_run_send"]

    async def run_open(params: Any = None) -> dict:
        params = dict(params) if isinstance(params, dict) else {}
        mark = params.pop("_session_identity", None)
        if "project" in params:
            forced = _forced_full(params, "project", allowed)
            params = _scrub(params, allowed, "project")
            params.pop("permission", None)  # a project's run: the device decides (§8.1)
            return _disabled_reason(await base_open(params), forced)
        params = {k: v for k, v in params.items() if k not in PRIVATE_FIELDS}
        if str(params.get("permission") or "") == "full" and not allowed():
            return _error(FULL_REFUSED, "permission_disabled")
        # the owner's choice made here is a remote one: reusing its full later (a mail reopen, leaving a project, a
        # resume without a mode) needs this gate again then (docs/agent-chat.md §5)
        if session_hub and session_identity and isinstance(mark, dict) and mark.get("role") == "device" and mark.get("start") is True:
            author = session_identity(mark)
            if author:
                return await session_hub.agent_run_open({**params, "permission_remote": True}, author=author)
        return await base_open({**params, "permission_remote": True})

    async def run_send(params: Any = None) -> dict:
        # switching a run to full (§5) is refused like opening one in it
        params = params if isinstance(params, dict) else {}
        if str(params.get("permission") or "") == "full" and not allowed():
            return _error(FULL_REFUSED, "permission_disabled")
        return await base_send({**params, "permission_remote": True})

    async def info(params: Any = None) -> dict:
        result = await base_info(params)
        if isinstance(result, dict) and "error" not in result and not allowed():
            result = {**result, "policy": {**(result.get("policy") or {}), "full": False,
                                           "full_reason": "这台设备不允许远程使用完全信任"}}
        return result

    def scrubbed(base: Callable[[Any], Awaitable[dict]], *snapshots: str) -> Callable[[Any], Awaitable[dict]]:
        async def handler(params: Any = None) -> dict:
            forced = any(_forced_full(params, key, allowed) for key in snapshots)
            return _disabled_reason(await base(_scrub(params, allowed, *snapshots)), forced)
        return handler

    async def session_sidebar(params=None):
        params = dict(params) if isinstance(params, dict) else {}
        mark = params.pop("_session_identity", None)
        actor = session_identity(mark) if session_identity else None
        if not actor or session_hub is None:
            return {"sessions": [], "available": False, "next": None}
        catalogue = {"catalogue": True} if mark.get("catalogue") is True else {}
        return await session_hub.agent_sidebar(params, actor=actor, can_read_external=mark.get("role") == "owner",
                                               **catalogue)

    out.update(agent_run_open=run_open, agent_run_send=run_send, agent_info=info, agent_sidebar=session_sidebar)
    for name, key in (("agent_project_join", "project"), ("agent_project_notice", "snapshot"),
                      ("agent_project_leave", "")):
        if name in handlers:
            out[name] = scrubbed(handlers[name], *([key] if key else []))
    return out


__all__ = [
    "CALL_TIMEOUT_S",
    "FEATURE",
    "FULL_REFUSED",
    "NO_GATEWAY_NOTE",
    "OPS",
    "PROJECT_FEATURE",
    "PROJECT_OPS",
    "READ_WAIT_S",
    "AgentHub",
    "call_timeout",
    "configured_workspaces",
    "remote_handlers",
]
