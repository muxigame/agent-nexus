"""Agent runs (docs/agent-chat.md §5): an agent CLI driven as a chat, on this device.

A run is one chat window: :meth:`Runs.open` starts the CLI in the work folder as the run-as account
(``accounts.effective(root, "terminal")``), every line it prints goes through its adapter
(:mod:`.adapters`) into a buffer of unified events, and :meth:`Runs.read` hands them out by cursor with a
long poll (≤ 20 s, never cancelling anything in flight). Further turns go through :meth:`Runs.send`
(stdin for ``claude-stream`` and ``acp``, a new ``exec resume`` process for ``codex-exec``).

* Buffer: at most :data:`MAX_EVENTS` events / :data:`MAX_BYTES` per run; the oldest go first and a reader
  whose cursor fell behind is told how many it missed (``dropped``).
* Idle: a process with no turn for :data:`IDLE_PROCESS_S` is closed (the CLI's session file stays, the next
  message resumes it); a run nobody reads and nothing happens in for as long is forgotten.
* Stop: interrupts the current turn -- claude's ``interrupt`` control request, ACP ``session/cancel``, SIGINT /
  kill of a per-turn process -- and kills the process when the CLI does not stop within :data:`STOP_GRACE_S`.
* Approvals: ACP agents ask in-band. Claude in ``ask`` mode gets ``--mcp-config`` with anx's approval MCP
  server (:mod:`.approve_mcp`), which POSTs each request to a loopback endpoint (:meth:`Runs.approval_url`,
  served here unless the web layer serves it and sets ``approval_url``); :meth:`Runs.approval_request`
  shows the card and waits for the answer, denying after :data:`APPROVAL_TIMEOUT_S`.
* One writer per thread (docs/design.md §21): a turn's process starts only once the previous one of the run has
  exited (Codex reports the turn's end before it lets go of the thread's writer lock) and processes we ended for
  that session are gone; a writer conflict right after our own process is retried, any other is ``thread_busy``
  with "分叉继续" (``send {fork: true}``, the registry's ``fork_command``).
* Windows: npm's ``.cmd`` shims are resolved to ``node <script>`` so nothing passes through cmd.exe; a shim
  that cannot be resolved runs through ``cmd.exe /d /s /c`` with every argument checked, and free text moves
  to stdin or the first message. Processes start with ``CREATE_NO_WINDOW`` in the manager's kill-on-close job;
  stop kills the process tree.

Every handler returns ``{"error": "<中文说明>", "code": "..."}`` instead of raising.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import adapters, attachments, registry, sessions, workdirs
from . import tmpdirs
from .. import paths
from .tmpdirs import INTERNAL
from .adapters import AdapterOptions
from .registry import AgentDef

log = logging.getLogger(__name__)

WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

MAX_EVENTS = 2000
#: The live buffer of one run: one tool event may carry up to 4 images of 1.5M base64 chars (about 6 MB), so it
#: holds several of them; the newest event is never evicted, even when it alone is over this.
MAX_BYTES = 16 * 1024 * 1024
MAX_READ_EVENTS = 500
#: One agent_run_read returns at most this many bytes of events (at least one event), well under the federation
#: message limit (MAX_MESSAGE_BYTES, 32 MiB) of a remote device's reply.
MAX_READ_BYTES = 12 * 1024 * 1024
MAX_WAIT_S = 20.0
MAX_RUNS = 16
IDLE_PROCESS_S = 30 * 60
APPROVAL_TIMEOUT_S = 10 * 60
ACP_INIT_TIMEOUT_S = 20.0
STOP_GRACE_S = 5.0
REAP_EVERY_S = 60.0
#: A busy run with no event and no reader for this many idle periods is treated as stuck (see _reap).
STUCK_FACTOR = 4
#: How long shutdown waits for the CLIs to exit after SIGTERM before killing them.
SHUTDOWN_GRACE_S = 2.0
STDERR_LINES = 60
#: A new turn's process for a thread waits this long for the previous turn's process to exit (Codex prints
#: turn.completed before it lets go of the thread's writer lock), then kills its tree and waits KILL_WAIT_S more.
SETTLE_S = 12.0
KILL_WAIT_S = 3.0
#: A writer conflict (§5) right after our own process for the thread ended or was killed is retried this many times,
#: ``WRITER_RETRY_S`` × the attempt apart; "right after" = within ``OWN_WRITER_S``.
WRITER_RETRIES = 3
WRITER_RETRY_S = 1.5
OWN_WRITER_S = 8.0
MAX_PROMPT = 200_000
#: What a CLI started from here must not inherit from the anx process (as for terminals), and markers that
#: make a nested Claude Code think it runs inside another one.
STRIP_ENV = ("VIRTUAL_ENV", "ANX_ROOT", "MCPM_ROOT", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_PREFERENCE",
             "ANX_SYSTEM_SERVICE", "ANX_GUI_EXE", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")
STATES = ("starting", "running", "idle", "done", "failed", "stopped", "closed")
#: The states a turn ends in (``idle``: the idle reaper closed the process after one).
TURN_END_STATES = ("done", "failed", "stopped", "idle")
#: Tools that ask the owner something rather than for a permission (docs/projects.md §8.2): never allowed
#: automatically, even in a project turn with ``turn_auto_approve``; the card goes to the owner as always.
INTERACTIVE_TOOLS = ("AskUserQuestion", "ExitPlanMode")


def prepend_path(env: dict, folders: list[str], *, windows: bool = WINDOWS) -> None:
    """Put ``folders`` first on ``env``'s PATH (in place), found case-insensitively ("Path" on Windows), once."""
    key = next((k for k in env if k.upper() == "PATH"), "Path" if windows else "PATH")
    sep = ";" if windows else ":"

    def norm(path: str) -> str:
        path = path.rstrip("\\/") or path
        return path.lower() if windows else path

    first = [folder for folder in folders if folder]
    wanted = {norm(folder) for folder in first}
    rest = [part for part in str(env.get(key) or "").split(sep) if part and norm(part) not in wanted]
    env[key] = sep.join([*first, *rest])


class RunError(Exception):
    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------------- launching

_SHIM_SCRIPT = re.compile(r'"%~?dp0%?\\?([^"%*]+?\.(?:js|cjs|mjs))"', re.IGNORECASE)


def npm_shim_target(path: str, env: dict | None = None) -> list[str] | None:
    """``[node, script]`` behind an npm ``.cmd`` shim (``"%dp0%\\node_modules\\...\\cli.js" %*``), or None.

    Running node directly keeps cmd.exe -- and its quoting rules -- out of the way entirely. Only shims that
    point into ``node_modules`` are resolved (a desktop app's launcher may need its own runtime)."""
    try:
        if os.path.getsize(path) > 64 * 1024:
            return None
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _SHIM_SCRIPT.search(text)
    if not match or "node_modules" not in match.group(1).replace("/", "\\").lower():
        return None
    folder = os.path.dirname(os.path.abspath(path))
    script = os.path.normpath(os.path.join(folder, *re.split(r"[\\/]+", match.group(1).strip("\\/"))))
    if not os.path.isfile(script):
        return None
    for name in ("node.exe", "node"):
        local = os.path.join(folder, name)
        if os.path.isfile(local):
            return [local, script]
    search = next((value for key, value in (env or os.environ).items() if key.upper() == "PATH"), None)
    node = shutil.which("node", path=search)
    return [node, script] if node else None


def launcher(binary: str, env: dict | None = None, *, windows: bool = WINDOWS) -> tuple[list[str], bool]:
    """(argv prefix replacing the binary, whether it is an unresolved batch file run through cmd.exe)."""
    lower = binary.lower()
    if windows and lower.endswith((".cmd", ".bat")):
        target = npm_shim_target(binary, env)
        return (target, False) if target else ([binary], True)
    if windows and lower.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", binary], False
    return [binary], False


def command_line(argv: list[str], batch: bool) -> list[str] | str:
    """What ``Popen`` gets: the argv, or for a batch file the whole ``cmd.exe /d /s /c "..."`` line, every
    argument checked against what cmd.exe would interpret (:class:`RunError` when one cannot be passed)."""
    if not batch:
        return argv
    from ..link.wake.adapters import WakeError, _batch_line
    try:
        line = _batch_line(argv)
    except WakeError as exc:
        raise RunError("启动参数里有 cmd.exe 无法安全传递的字符（如 % ! 或换行），请换一个工作目录或去掉这些字符",
                       "unsafe_args") from exc
    comspec = os.environ.get("ComSpec") or "cmd.exe"
    return f'"{comspec}" /d /s /c "{line}"'


class _Proc:
    """A child process with piped stdio; output lines are delivered on the event loop.

    Threads rather than asyncio subprocesses: the same code works with any event loop on Windows and with
    the Windows service's start-as-the-user path, which yields plain handles."""

    def __init__(self, launch: list[str] | str, *, cwd: str, env: dict, run_as: dict | None,
                 loop: asyncio.AbstractEventLoop, on_line: Callable[[str, str], None],
                 on_exit: Callable[[int | None], None], stdin_data: bytes | None = None, keep_stdin: bool = True):
        self.loop, self.on_line, self.on_exit = loop, on_line, on_exit
        self._queue: queue.Queue = queue.Queue()
        self.killed = False
        #: set once the process has exited and its output is drained (what a resume of its thread waits for)
        self.exited = threading.Event()
        #: the session (thread) this process works on, set by the runner: (kind, session id)
        self.thread: tuple[str, str] = ("", "")
        if WINDOWS and run_as and run_as.get("session") is not None:  # pragma: no cover - Windows service
            self.p = _session_popen(int(run_as["session"]), launch, cwd, env)
        elif WINDOWS:  # pragma: no cover - Windows
            self.p = _job_popen(launch, cwd, env)
        else:
            extra: dict[str, Any] = {"start_new_session": True}
            if run_as and "user" in run_as:
                extra.update({key: run_as[key] for key in ("user", "group", "extra_groups") if key in run_as})
            self.p = subprocess.Popen(launch, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      cwd=cwd, env=env, **extra)
        self.pid = self.p.pid
        if stdin_data:
            self._queue.put(stdin_data)
        if not keep_stdin:
            self._queue.put(None)
        self._err = threading.Thread(target=self._read, args=(self.p.stderr, "stderr"), daemon=True)
        self._err.start()
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._write, daemon=True).start()

    def _post(self, fn, *args) -> None:
        try:
            self.loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # the loop is closed: nobody is listening any more
            pass

    def _read(self, stream, name: str) -> None:
        try:
            for raw in iter(stream.readline, b""):
                self._post(self.on_line, name, raw.decode("utf-8", "replace").rstrip("\r\n"))
        except (OSError, ValueError):
            pass

    def _read_out(self) -> None:
        self._read(self.p.stdout, "stdout")
        self._err.join(5)
        try:
            code = self.p.wait()
        except Exception:  # noqa: BLE001 - a process handle that cannot be waited on has ended for us
            code = None
        self._queue.put(None)
        self.exited.set()
        self._post(self.on_exit, code)

    def alive(self) -> bool:
        return not self.exited.is_set()

    async def wait_exit(self, timeout: float) -> bool:
        """Wait (off the event loop) up to ``timeout`` s for the process to end; whether it has."""
        if self.exited.is_set():
            return True
        return await asyncio.to_thread(self.exited.wait, max(0.0, timeout))

    def _write(self) -> None:
        stdin = self.p.stdin
        while True:
            data = self._queue.get()
            if data is None:
                break
            try:
                stdin.write(data)
                stdin.flush()
            except (OSError, ValueError):
                break
        try:
            stdin.close()
        except (OSError, ValueError):
            pass

    def write(self, data: bytes) -> None:
        self._queue.put(data)

    def interrupt(self) -> None:
        """Ctrl-C for the process group (POSIX); Windows has no gentle way for a windowless child: kill."""
        if WINDOWS:
            self.kill()
            return
        try:
            os.killpg(self.p.pid, signal.SIGINT)
        except (OSError, ProcessLookupError):
            pass

    def kill(self) -> None:
        self.killed = True
        threading.Thread(target=self._kill, daemon=True).start()

    def terminate_now(self) -> None:
        """Shutdown, step 1 (synchronous): SIGTERM to the process group; on Windows kill the tree at once
        (``taskkill /T /F``) -- there is no gentler signal for a windowless child."""
        self.killed = True
        try:
            if WINDOWS:
                _kill_tree(self.p, timeout=5)
            else:
                os.killpg(self.p.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError, subprocess.SubprocessError):
            pass

    def kill_now(self) -> None:
        """Shutdown, step 2: whatever is still alive is killed outright."""
        try:
            if not WINDOWS:
                os.killpg(self.p.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
        try:
            if self.p.poll() is None:
                self.p.kill()
        except OSError:
            pass

    def _kill(self) -> None:
        try:
            if WINDOWS:
                _kill_tree(self.p, timeout=10)
                return
            os.killpg(self.p.pid, signal.SIGTERM)
            try:
                self.p.wait(3)
            except subprocess.TimeoutExpired:
                os.killpg(self.p.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, subprocess.SubprocessError):
            try:
                self.p.kill()
            except OSError:
                pass


def _kill_tree(p: Any, *, timeout: float) -> None:  # pragma: no cover - Windows
    """``taskkill /T /F`` for the process and its descendants. Those are listed first: when taskkill fails, or the
    launcher (node, cmd.exe) is gone and its children are no longer reachable through it, they are killed one by one
    (a codex.exe left behind would keep holding its thread's writer lock)."""
    try:
        import psutil
        try:
            family = psutil.Process(p.pid).children(recursive=True)
        except psutil.Error:
            family = []
    except ImportError:
        psutil, family = None, []
    try:
        done = subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], check=False, capture_output=True,
                              creationflags=NO_WINDOW, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        done = False
    try:
        if p.poll() is None:
            p.kill()
    except OSError:
        pass
    if psutil is None:
        return
    for child in family:
        try:
            if not done or child.is_running():
                child.kill()
        except psutil.Error:
            pass


def _job_popen(launch: list[str] | str, cwd: str, env: dict) -> subprocess.Popen:  # pragma: no cover - Windows
    """``Popen`` with piped stdio, windowless, in the manager's kill-on-close job (:mod:`agent_nexus.winjob`, as the
    supervisor starts its servers): an agent CLI never outlives a manager that crashed, so no orphaned codex.exe
    keeps its thread's writer lock. Started suspended so nothing it launches escapes the job before it is in it."""
    from .. import winjob
    flags = NO_WINDOW | NEW_GROUP
    held = winjob.job() is not None
    if held:
        flags |= winjob.CREATE_SUSPENDED
    pipes: dict[str, Any] = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                             "cwd": cwd, "env": env}
    if not held:  # no job of ours to put it in: stay in whatever job launched the manager (as before)
        return subprocess.Popen(launch, creationflags=flags, **pipes)
    try:
        # leave whatever job launched the manager (`uv run`, a venv launcher): only the manager's own job counts
        p = subprocess.Popen(launch, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **pipes)
    except OSError:
        p = subprocess.Popen(launch, creationflags=flags, **pipes)
    if held:
        winjob.assign(int(p._handle))  # type: ignore[attr-defined]  # Popen's process handle
        _resume(p)
    return p


def _resume(p: Any) -> None:  # pragma: no cover - Windows
    """Resume a process started with ``CREATE_SUSPENDED`` (once it is in the job); killed when that fails."""
    import psutil
    try:
        psutil.Process(p.pid).resume()
    except psutil.Error as exc:
        try:
            p.kill()
        except OSError:
            pass
        raise OSError(f"进程没能启动：{exc}") from exc


def _session_popen(session: int, launch: list[str] | str, cwd: str, env: dict):  # pragma: no cover - Windows
    """As the Windows service: start ``launch`` as the user at the screen with piped stdio (no window)."""
    import ctypes
    import msvcrt

    from .. import winjob
    from .. import winsession as ws
    from ..winspawn import HeldProcess

    held_job = winjob.job() is not None  # into the kill-on-close job as _job_popen does
    line = launch if isinstance(launch, str) else subprocess.list2cmdline([str(item) for item in launch])
    fds = [os.pipe(), os.pipe(), os.pipe()]  # (read, write) for stdin, stdout, stderr
    child = [fds[0][0], fds[1][1], fds[2][1]]
    handles = [msvcrt.get_osfhandle(fd) for fd in child]
    for handle in handles:
        os.set_handle_inheritable(handle, True)
    attributes = ws._attribute_list(1)
    try:
        handle_list = (ws.HANDLE * 3)(*handles)
        if not ws._k32.UpdateProcThreadAttribute(attributes, 0, ws.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handle_list,
                                                 ctypes.sizeof(handle_list), None, None):
            raise ws._error()
        startup = ws._StartupInfoEx()
        startup.StartupInfo.cb = ctypes.sizeof(ws._StartupInfoEx)
        startup.StartupInfo.lpDesktop = "winsta0\\default"
        startup.StartupInfo.dwFlags = ws.STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = handles
        startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
        info = ws._ProcessInformation()
        command = ctypes.create_unicode_buffer(line)
        block = ws._environment_block(env) if env is not None else None
        with ws._Token(session) as token:
            if not ws._adv.CreateProcessAsUserW(token, None, command, None, None, True,
                                                ws.CREATE_NO_WINDOW | ws.EXTENDED_STARTUPINFO_PRESENT
                                                | ws.CREATE_UNICODE_ENVIRONMENT
                                                | (winjob.CREATE_SUSPENDED if held_job else 0), block, cwd or None,
                                                ctypes.byref(startup), ctypes.byref(info)):
                raise ws._error()
        ws._k32.CloseHandle(info.hThread)
    finally:
        ws._k32.DeleteProcThreadAttributeList(attributes)
        for fd in child:
            os.close(fd)
    held = HeldProcess(int(info.dwProcessId), info.hProcess)
    if held_job:
        winjob.assign(int(info.hProcess))
        try:
            _resume(held)
        except OSError:
            for fd in (fds[0][1], fds[1][0], fds[2][0]):
                os.close(fd)
            raise
    held.stdin = os.fdopen(fds[0][1], "wb", buffering=0)
    held.stdout = os.fdopen(fds[1][0], "rb")
    held.stderr = os.fdopen(fds[2][0], "rb")
    return held


# ---------------------------------------------------------------------------------------------- runs

@dataclass
class _Approval:
    future: asyncio.Future
    tool: str
    data: dict


@dataclass
class Run:
    rid: str
    d: AgentDef
    adapter: adapters.Adapter
    opts: AdapterOptions
    workdir: str
    env: dict
    run_as: dict | None
    prefix: list[str]
    batch: bool
    permission: str
    address: str = ""
    title: str = ""
    created: float = field(default_factory=time.time)
    active: float = field(default_factory=time.monotonic)  # last turn activity
    seen: float = field(default_factory=time.monotonic)  # last read
    events: collections.deque = field(default_factory=collections.deque)
    seq: int = 0
    size: int = 0
    dropped: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    state: str = "starting"
    proc: _Proc | None = None
    gen: int = 0
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    tmpdir: str = ""
    own_tmpdir: bool = False
    approvals: dict[str, _Approval] = field(default_factory=dict)
    approval_n: int = 0
    remembered: set = field(default_factory=set)
    stderr: collections.deque = field(default_factory=lambda: collections.deque(maxlen=STDERR_LINES))
    last_prompt: str = ""
    last_files: list = field(default_factory=list)  # the last turn's attachments (§18), re-sent by the fallback
    #: what the chat showed for the last message when it differs from what was sent (an expanded command, §20)
    last_shown: str = ""
    #: the CLI's own slash commands, its latest ``commands`` event (§20): kept for a reconnecting reader
    commands: dict | None = None
    #: the run-as account's home (the key of :attr:`Runs.commands_seen`, with the folder)
    home: str = ""
    closed: bool = False
    timers: list = field(default_factory=list)
    known_session: str = ""  # the session id last reported to Runs.on_session
    #: the next turn waits for the previous turn's process (or a killed one of this thread) to exit (§5): busy
    settling: bool = False
    settle_task: asyncio.Task | None = None
    writer_retries: int = 0  # writer-conflict retries of the current turn
    context: dict = field(default_factory=dict)  # the hub's notes (kind of context, handle, preset…)
    #: this turn's permission requests are allowed at once (docs/projects.md §8.2): set only by the hub for a project
    #: turn whose project grants full trust; cleared when the turn ends, the permission switches, or the next turn
    #: is sent without it
    turn_auto_approve: bool = False
    #: the project the run's session is a member of (docs/projects.md §1), or None
    project_id: str | None = None
    #: a new system prompt (set_system_prompt) waits for the turn to end before the persistent process restarts
    restart_after_turn: bool = False
    #: the owner's own permission choice for this session (docs/agent-chat.md §5): what the console opened or last
    #: switched it to -- also when the device's gate (agents.allow_full_remote) runs it lower (``permission_wanted``).
    #: Never a project turn's or the hub's own reset. The hub keeps it in the session's metadata, so a reload, another
    #: window, a reopen (mail) or a resume continue with it. "" = none (a project member's run).
    chosen_permission: str = ""
    #: that choice came through ``remote_handlers`` (another device / the cloud console): reusing ``full`` without the
    #: owner sending it again (a mail reopen, leaving a project) needs the device's gate to allow it then
    chosen_remote: bool = False

    @property
    def kind(self) -> str:
        return self.d.kind

    @property
    def session_id(self) -> str | None:
        return self.adapter.session_id

    @property
    def busy(self) -> bool:
        return self.adapter.turn_active or self.settling

    def view(self) -> dict:
        return {"rid": self.rid, "kind": self.kind, "label": self.d.label, "session_id": self.session_id,
                "workdir": self.workdir, "state": self.state, "permission": self.permission,
                "adapter": self.adapter.name, "started_at": self.created, "address": self.address,
                "title": self.title, "busy": self.busy, "process": self.proc is not None,
                "pending_approvals": len(self.approvals) + len(self.adapter.pending_approvals()),
                "tmpdir": self.tmpdir, "model": self.opts.model or None, "effort": self.opts.effort or None,
                "permission_chosen": self.chosen_permission or None}


def _shown(params: dict) -> str:
    """The text the chat shows for an expanded command (the hub sets it, §20); "" otherwise."""
    shown = params.get("shown")
    return shown[:2000] if isinstance(shown, str) and shown.startswith("/") else ""


def _effort(params: dict) -> str | None:
    """The console's ``effort`` (思考强度; None: not given; "" = the default). RunError when it is malformed."""
    if params.get("effort") is None:
        return None
    value = params.get("effort")
    if not isinstance(value, str):
        raise RunError(registry.EFFORT_ERROR, "bad_effort")
    value = value.strip()
    if value and not registry.effort_ok(value):
        raise RunError(registry.EFFORT_ERROR, "bad_effort")
    return value


def _permission(d: AgentDef, value: Any, notices: list[str]) -> str:
    """The permission mode ``value`` (default ``ask``) as ``d`` runs it: ``edits`` / ``readonly`` fall back to ``ask``
    with a notice when the CLI lacks them; any other mode it lacks is a RunError."""
    permission = str(value or "ask")
    if permission in d.permission_flags:
        return permission
    if permission in ("edits", "readonly") and "ask" in d.permission_flags:
        notices.append(f"{d.label} 没有“{_MODE_NAMES.get(permission, permission)}”模式，"
                       "改为逐项审批：每个需要权限的操作都会先问你")
        return "ask"
    raise RunError(f"{d.label} 不支持“{_MODE_NAMES.get(permission, permission)}”权限模式", "bad_permission")


def _wanted(params: dict, permission: str) -> str:
    """The owner's choice a console message carries: ``permission_wanted`` (a mode the device's gate runs lower now,
    e.g. ``full`` from a remote console while agents.allow_full_remote is off) when it names a mode, else the mode the
    run got."""
    wanted = params.get("permission_wanted")
    return wanted if isinstance(wanted, str) and wanted in _MODE_NAMES else permission


def _model(params: dict) -> str | None:
    """The console's ``model`` (None: not given; "" = the CLI's default). RunError when it is malformed."""
    if "model" not in params or params.get("model") is None:
        return None
    value = params.get("model")
    if not isinstance(value, str):
        raise RunError(registry.MODEL_ERROR, "bad_model")
    value = value.strip()
    if value and not registry.model_ok(value):
        raise RunError(registry.MODEL_ERROR, "bad_model")
    return value


SHELL_TOOLS = ("Bash", "shell", "execute", "BashOutput", "run_command")  # run_command: API models (§16.4)


def _remember_key(tool: str, data: dict) -> str:
    """What "always allow" covers: the tool, or for a shell exactly this command (whitespace normalised).

    Never the command's program alone: remembering ``git status`` must not let ``git push --force`` or
    ``ls && curl … | sh`` through without a card."""
    if tool in SHELL_TOOLS:
        command = data.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        return f"{tool}\0{' '.join(str(command or '').split())}"
    return tool


def commands_key(kind: str, home: Any, workdir: Any) -> tuple[str, str, str]:
    """The key of :attr:`Runs.commands_seen`: the CLI, the run-as account's home and the real path of the folder
    ("" for the any-folder entry), so the hub (``abspath``) and a run (its own ``workdir``) agree."""
    return (kind, os.path.realpath(str(home)) if home else "",
            os.path.realpath(str(workdir)) if isinstance(workdir, str) and workdir else "")


def _codex_lookup(account: Any, env: dict) -> Callable[[str], dict | None]:
    """``session_id -> context figures`` from the run-as account's Codex rollouts (the same HOME the hub uses)."""
    home = getattr(account, "home", None) or (env.get("USERPROFILE") if WINDOWS else None) or env.get("HOME") \
        or str(Path.home())
    found: dict[str, Path] = {}

    def lookup(session_id: str) -> dict | None:
        path = found.get(session_id)
        if path is None or not path.exists():
            path = sessions.codex_rollout(Path(home), env, session_id)
            if path is None:
                return None
            found[session_id] = path
        return sessions.codex_context_file(path)
    return lookup


def _within(path: str, roots: list[str]) -> bool:
    """``path`` is inside one of ``roots`` (one implementation with the picker: :func:`workdirs.allowed`)."""
    return workdirs.allowed(path, roots)


class Runs:
    """The runs on this device. ``definitions``: the registry's (a dict, or a callable returning one);
    ``account``: () -> the run-as ``accounts.Account`` or None (this process's user); ``roots``: () -> the
    folders a work folder must be inside (None = anywhere that exists); ``tmp_root``: where runs without a
    ``tmpdir`` from the caller get one."""

    def __init__(self, definitions: dict[str, AgentDef] | Callable[[], dict[str, AgentDef]] | None = None, *,
                 account: Callable[[], Any] | None = None, roots: Callable[[], list[str]] | None = None,
                 tmp_root: str | Path | None = None, approval_url: str | None = None,
                 max_runs: int = MAX_RUNS, idle_s: float = IDLE_PROCESS_S, approval_timeout_s: float = APPROVAL_TIMEOUT_S,
                 acp_timeout_s: float = ACP_INIT_TIMEOUT_S, stop_grace_s: float = STOP_GRACE_S,
                 max_events: int = MAX_EVENTS, max_bytes: int = MAX_BYTES):
        self._definitions = definitions
        self.account = account or (lambda: None)
        self.roots = roots
        self.tmp_root = Path(tmp_root) if tmp_root else None
        #: The loopback URL the approval MCP server POSTs to; set by the web layer when it serves
        #: :meth:`approval_request` itself, else served by :meth:`_approval_server` on first need.
        self.approval_url = approval_url
        self.max_runs, self.idle_s = max_runs, idle_s
        self.approval_timeout_s, self.acp_timeout_s, self.stop_grace_s = approval_timeout_s, acp_timeout_s, stop_grace_s
        self.max_events, self.max_bytes = max_events, max_bytes
        self.runs: dict[str, Run] = {}
        #: The CLIs' own slash-command lists (§20), the latest ``commands`` event by (kind, home, folder) and by
        #: (kind, home, ""): a new chat with that CLI has the list before its process exists (Claude says it only
        #: once it runs). Each value is ``{"live": event, "workdir": folder}``; :func:`commands_key` makes the key.
        self.commands_seen: dict[tuple[str, str, str], dict] = {}
        #: Hooks for the hub (docs/agent-chat.md §8, §3): ``on_session(run)`` when a run learns or changes its
        #: session id, ``on_close(run)`` when a run is closed (by the console, the idle reaper or shutdown).
        self.on_session: Callable[[Run], None] | None = None
        self.on_close: Callable[[Run], None] | None = None
        #: ``on_turn_end(run, state)``: a turn ended (``done``, ``failed``, ``stopped``, or ``idle``); the hub then
        #: starts the owner's mail that waited for it (docs/agent-chat.md §10).
        self.on_turn_end: Callable[[Run, str], None] | None = None
        #: ``on_waiting(run, what)``: a card waits for the owner (``approval`` or ``question``, docs/projects.md
        #: §8.2); the hub reports it for a project turn (``project_ack waiting``)
        self.on_waiting: Callable[[Run, str], None] | None = None
        self._server: asyncio.AbstractServer | None = None
        self._reaper: asyncio.Task | None = None
        #: Processes ended on purpose (stop, close, idle, a replaced process) that have not exited yet, by
        #: (kind, session id), and when our last process for a thread ended: a resume of that thread waits for
        #: the first (§5), a writer conflict soon after the second is retried.
        self._dying: dict[tuple[str, str], set[_Proc]] = {}
        self._ended: dict[tuple[str, str], float] = {}
        self.settle_s, self.kill_wait_s = SETTLE_S, KILL_WAIT_S
        self.writer_retry_s = WRITER_RETRY_S

    def definitions(self) -> dict[str, AgentDef]:
        source = self._definitions
        if callable(source):
            return source()
        return source if isinstance(source, dict) else registry.definitions()

    # -- events
    def _push(self, run: Run, event: dict) -> dict:
        event = {key: value for key, value in event.items() if value is not None}
        if event.get("type") == "file_change" and event.get("remote") is True and run.context:
            handle = run.context.get("handle")
            if handle and event.get("device") == handle and run.context.get("handle_device"):
                # the run's own workspace handle (contract B): name its device, as history does (§4)
                sessions.map_handle_devices([event], [{"handle": handle, "device": run.context["handle_device"],
                                                       "name": run.context.get("handle_device_name") or ""}])
        run.seq += 1
        event = {"seq": run.seq, "t": round(time.time(), 3), **event}
        size = len(json.dumps(event, ensure_ascii=False, default=str))
        run.events.append((event, size))
        run.size += size
        while len(run.events) > 1 and (len(run.events) > self.max_events or run.size > self.max_bytes):
            _, gone = run.events.popleft()
            run.size -= gone
            run.dropped += 1
        if event.get("type") == "status" and event.get("state") in STATES:
            run.state = event["state"]
            if event["state"] in TURN_END_STATES:
                run.turn_auto_approve = False  # an automatic approval never outlives its turn (§8.2 projects.md)
                if run.restart_after_turn:
                    self._restart_soon(run)
                if self.on_turn_end is not None:
                    try:
                        self.on_turn_end(run, event["state"])
                    except Exception:
                        log.exception("agent run on_turn_end hook failed")
        if event.get("type") == "commands":
            run.commands = {k: v for k, v in event.items() if k not in ("seq", "t", "type")}
            seen = {"live": run.commands, "workdir": run.workdir}
            for key in (commands_key(run.kind, run.home, run.workdir), commands_key(run.kind, run.home, "")):
                self.commands_seen.pop(key, None)
                self.commands_seen[key] = seen
            while len(self.commands_seen) > 64:  # oldest first
                self.commands_seen.pop(next(iter(self.commands_seen)))
        run.active = time.monotonic()
        self._wake(run)
        session_id = run.adapter.session_id
        if session_id and run.proc is not None and not run.proc.thread[1]:
            run.proc.thread = (run.kind, session_id)  # a new thread: its id arrives with the first output
        if session_id and session_id != run.known_session and self.on_session is not None:
            run.known_session = session_id
            try:
                self.on_session(run)
            except Exception:
                log.exception("agent run on_session hook failed")
        return event

    def _push_all(self, run: Run, events: list[dict]) -> None:
        for event in events:
            if event.get("type") == "approval" and event.get("state") == "pending" and event.get("id") \
                    and self._auto_allow_in_band(run, event):
                continue
            self._push(run, event)
            if event.get("type") == "approval" and event.get("state") == "pending" and event.get("id"):
                self._time_out_in_band(run, str(event["id"]))
                self._waiting(run, str(event.get("tool") or ""))
        self._flush(run)

    @staticmethod
    def _auto_by(run: Run) -> str | None:
        """Who allows this run's permission requests without a card: ``project`` (a project turn with
        ``turn_auto_approve``, docs/projects.md §8.2), ``full`` (the run is in 完全信任: whatever the CLI still asks is
        allowed, docs/agent-chat.md §5), else None (the owner's card). A project member's run follows its project's
        rules alone (§8.2: only the project turn that grants it), whatever mode the project left it in."""
        if run.turn_auto_approve:
            return "project"
        if run.permission == "full" and not run.project_id:
            return "full"
        return None

    def _auto_allow_in_band(self, run: Run, event: dict) -> bool:
        """An in-band permission request (claude ``can_use_tool``, ACP ``session/request_permission``) of a run that
        allows them automatically (:meth:`_auto_by`) is answered "allow" at once and shown as allowed (``auto``,
        ``by``), without a card. Never a question (:data:`INTERACTIVE_TOOLS`: AskUserQuestion, ExitPlanMode go to the
        owner as in Claude Code's own bypass mode), and never an ACP request that offers no allow option (the owner's
        card as usual). A project turn takes only "allow once" (its grant must not outlive the turn); full trust takes
        "allow once", else "allow always" -- the run allows everything anyway."""
        by = self._auto_by(run)
        if by is None or str(event.get("tool") or "") in INTERACTIVE_TOOLS:
            return False
        approval_id = str(event["id"])
        adapter = run.adapter
        any_allow = by == "full"
        if not adapter.auto_allowable(approval_id, any_allow=any_allow):
            return False
        answered = adapter.answer(approval_id, True, False, strict=True, any_allow=any_allow)
        if answered is None:
            return False
        self._push(run, {"type": "approval", "id": approval_id, "tool": event.get("tool"),
                         "summary": event.get("summary"), "input": event.get("input"), "state": "allowed",
                         "auto": True, "by": by})
        return True

    def _waiting(self, run: Run, tool: str) -> None:
        if self.on_waiting is None:
            return
        try:
            self.on_waiting(run, "question" if tool in INTERACTIVE_TOOLS else "approval")
        except Exception:
            log.exception("agent run on_waiting hook failed")

    def _restart_soon(self, run: Run) -> None:
        """After the turn: a persistent process ends so the next turn starts with the new system prompt."""
        def restart() -> None:
            if run.closed or not run.restart_after_turn or run.busy or run.approvals \
                    or run.adapter.pending_approvals():
                return
            run.restart_after_turn = False
            if run.adapter.persistent and run.proc is not None:
                self._kill(run)
        try:
            asyncio.get_running_loop().call_soon(restart)
        except RuntimeError:  # no running loop (a unit test feeding lines by hand)
            pass

    def _time_out_in_band(self, run: Run, approval_id: str) -> None:
        """An approval the CLI asked in-band (ACP ``session/request_permission``, claude ``can_use_tool``) is
        denied after :attr:`approval_timeout_s`, as the approval-MCP path is: nobody answering must not hold
        the process (and a run slot) for ever."""
        adapter, gen = run.adapter, run.gen

        def expire() -> None:
            if run.closed or run.adapter is not adapter or run.gen != gen:
                return
            if approval_id not in adapter.pending_approvals():
                return
            events = adapter.answer(approval_id, False, False) or []
            for event in events:
                if event.get("type") == "approval" and event.get("id") == approval_id:
                    event["reason"] = "timeout"
            self._push_all(run, events)

        try:
            run.timers.append(asyncio.get_running_loop().call_later(self.approval_timeout_s, expire))
        except RuntimeError:  # no running loop (a unit test feeding lines by hand)
            pass

    @staticmethod
    def _wake(run: Run) -> None:
        changed, run.changed = run.changed, asyncio.Event()
        changed.set()

    def _flush(self, run: Run) -> None:
        outbox, run.adapter.outbox = run.adapter.outbox, []
        if run.proc is not None:
            for data in outbox:
                run.proc.write(data)

    # -- processes
    def _spawn(self, run: Run, argv: list[str], *, stdin_data: bytes | None = None, keep_stdin: bool = True) -> None:
        if argv and argv[0] == run.opts.binary:
            argv = [*run.prefix, *argv[1:]]
        launch = command_line(argv, run.batch)
        old = run.proc
        if old is not None and old.alive():
            # never a second process beside a live one, nor one nobody tracks any more: it is ended (and a resume
            # of its thread waits for it). The callers settle first (_settle), so this is a safety net.
            log.warning("agent run %s: replacing a live process (pid %s)", run.rid, old.pid)
            old.kill()
            self._note_dying(old, run.session_id)
        run.gen += 1
        gen = run.gen
        run.stderr.clear()
        loop = asyncio.get_running_loop()
        try:
            proc = _Proc(launch, cwd=run.workdir, env=run.env, run_as=run.run_as, loop=loop,
                         on_line=lambda stream, line: self._on_line(run, gen, stream, line),
                         on_exit=lambda code: self._proc_exit(run, proc, gen, code),
                         stdin_data=stdin_data, keep_stdin=keep_stdin)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            run.proc = None
            raise RunError(f"无法启动 {run.d.label}：{exc}", "spawn_failed") from exc
        proc.thread = (run.kind, run.session_id or "")
        run.proc = proc

    def _kill(self, run: Run, *, sync: bool = False) -> _Proc | None:
        """End the process; its exit is no longer reported (the generation moves on), so the adapter forgets
        the process's protocol state here (an ACP client must handshake again with the next process).
        ``sync``: only signal it now and return it (shutdown waits for every process at once). Until it has
        exited it is listed as dying for its thread: a resume of that thread waits for it (:meth:`_await_dying`)."""
        proc, run.proc = run.proc, None
        run.gen += 1
        if proc is not None:
            run.adapter.reset_process()
            if sync:
                proc.terminate_now()
            else:
                proc.kill()
            if proc.alive():
                self._note_dying(proc, run.session_id)
        return proc

    # -- one thread, one writer (§5)
    @staticmethod
    def _threads(proc: _Proc, session_id: str | None = None) -> set[tuple[str, str]]:
        kind, spawned = proc.thread
        return {(kind, sid) for sid in (spawned, session_id or "") if kind and sid}

    def _note_dying(self, proc: _Proc, session_id: str | None = None) -> None:
        if session_id and not proc.thread[1]:
            proc.thread = (proc.thread[0], session_id)
        for key in self._threads(proc, session_id):
            self._dying.setdefault(key, set()).add(proc)

    def _dying_for(self, kind: str, session_id: str | None) -> list[_Proc]:
        if not session_id:
            return []
        procs = self._dying.get((kind, session_id)) or set()
        for proc in [proc for proc in procs if not proc.alive()]:
            procs.discard(proc)
        if not procs:
            self._dying.pop((kind, session_id), None)
        return list(procs)

    async def _await_dying(self, kind: str, session_id: str | None) -> None:
        """Wait (bounded) until our processes ended on purpose for this thread have exited."""
        for proc in self._dying_for(kind, session_id):
            if not await proc.wait_exit(self.settle_s):
                log.warning("agent %s: a killed process for %s (pid %s) is still running", kind, session_id, proc.pid)
        self._dying_for(kind, session_id)

    def _own_writer(self, run: Run, proc: _Proc | None) -> bool:
        """Whether our own process for this thread may still hold its writer lock: one ended on purpose is still
        dying, or one ended within the last :data:`OWN_WRITER_S` (a launcher can exit before its codex child)."""
        session_id = run.session_id
        if not session_id:
            return False
        key = (run.kind, session_id)
        if any(other is not proc for other in self._dying_for(run.kind, session_id)):
            return True
        ended = self._ended.get(key)
        return ended is not None and time.monotonic() - ended < OWN_WRITER_S

    def _proc_exit(self, run: Run, proc: _Proc, gen: int, code: int | None) -> None:
        own = self._own_writer(run, proc)
        conflict = adapters.writer_conflict("\n".join(run.stderr)) if gen == run.gen else False
        now = time.monotonic()
        for key in self._threads(proc, run.session_id if gen == run.gen else None):
            procs = self._dying.get(key)
            if procs is not None:
                procs.discard(proc)
                if not procs:
                    self._dying.pop(key, None)
            if not conflict:  # a process refused for the lock never held it
                self._ended[key] = now
        if len(self._ended) > 256:
            for key, at in list(self._ended.items()):
                if now - at > OWN_WRITER_S:
                    self._ended.pop(key, None)
        self._on_exit(run, gen, code, own_writer=own)

    def _needs_settle(self, run: Run) -> bool:
        """The next turn must first wait: the previous per-turn process is still running (it reported the turn's
        end but has not exited), or a process of this thread that we ended is still dying."""
        adapter = run.adapter
        if getattr(adapter, "in_process", False):
            return False
        if run.proc is not None and run.proc.alive() and not adapter.persistent:
            return True
        return bool(self._dying_for(run.kind, run.session_id))

    async def _settle(self, run: Run) -> None:
        proc = run.proc
        if proc is not None and proc.alive() and not run.adapter.persistent:
            if not await proc.wait_exit(self.settle_s):
                log.warning("agent run %s: the previous turn's process (pid %s) did not exit; killing it",
                            run.rid, proc.pid)
                if run.proc is proc:
                    self._kill(run)
                else:
                    proc.kill()
                    self._note_dying(proc, run.session_id)
                await proc.wait_exit(self.kill_wait_s)
            await asyncio.sleep(0)  # its exit callback first
        await self._await_dying(run.kind, run.session_id)

    def _settled_turn(self, run: Run, prompt: str, files: list[dict]) -> None:
        """Begin the turn once :meth:`_settle` is done; the run reports busy meanwhile (``settling``)."""
        run.settling = True
        self._push(run, {"type": "status", "state": "running", "session_id": run.session_id})

        async def go() -> None:
            try:
                await self._settle(run)
            finally:
                run.settling = False
                run.settle_task = None
            if run.closed:
                return
            try:
                self._start_turn(run, prompt, files)
            except RunError:
                pass  # _start_turn reported it in the run's events

        run.settle_task = asyncio.ensure_future(go())

    def _on_line(self, run: Run, gen: int, stream: str, line: str) -> None:
        if gen != run.gen or run.closed:
            return
        if stream == "stderr":
            if line.strip():
                run.stderr.append(line)
            events = run.adapter.feed_err(line)
        else:
            events = run.adapter.feed(line)
        self._push_all(run, events)
        adapter = run.adapter
        if isinstance(adapter, adapters.Acp) and adapter.failed and not adapter.ready:
            self._fallback(run, adapter.failed)

    def _on_exit(self, run: Run, gen: int, code: int | None, *, own_writer: bool = False) -> None:
        if gen != run.gen or run.closed:
            return
        run.proc = None
        tail = "\n".join(run.stderr)
        adapter = run.adapter
        if not adapter.persistent and adapter.writer_conflict(tail) and not adapter.stopping \
                and (own_writer or run.writer_retries) and run.writer_retries < WRITER_RETRIES:
            # our own previous process for this thread has not let go of its writer lock yet: the same turn again
            run.writer_retries += 1
            self._retry_turn(run, self.writer_retry_s * run.writer_retries)
            return
        if adapter.persistent and adapter.retry_without(tail):
            try:
                self._spawn(run, adapter.argv())
                for data in adapter.replay():
                    run.proc.write(data)
                return
            except RunError as exc:
                self._push_all(run, [{"type": "error", "text": str(exc)}])
        if isinstance(adapter, adapters.Acp) and not adapter.ready and adapter.turn_active and not adapter.stopping:
            self._fallback(run, f"进程退出（退出码 {code}）" + (f"：{tail[-300:]}" if tail else ""))
            return
        self._deny_all(run, "进程已退出")
        events = adapter.exited(code, tail)
        if not events and not adapter.persistent:
            return
        self._push_all(run, events)

    def _retry_turn(self, run: Run, delay: float) -> None:
        adapter, gen, turn = run.adapter, run.gen, run.adapter.turns

        def retry() -> None:
            if run.closed or run.adapter is not adapter or run.gen != gen or run.proc is not None \
                    or not adapter.turn_active or adapter.stopping or adapter.turns != turn:
                return  # stopped or closed meanwhile
            try:
                self._spawn(run, adapter.retry_argv(), stdin_data=adapter.turn_stdin(), keep_stdin=False)
            except RunError as exc:
                adapter.turn_active = False
                self._push_all(run, [{"type": "error", "text": str(exc)},
                                     {"type": "status", "state": "failed", "session_id": adapter.session_id}])

        log.info("agent run %s: thread %s still has our writer, retrying in %.1fs", run.rid, run.session_id, delay)
        run.timers.append(asyncio.get_running_loop().call_later(delay, retry))

    def _fallback(self, run: Run, reason: str) -> None:
        """An ACP agent that did not start: run its ``fallback_command`` as text, a process per turn."""
        old = run.adapter
        self._kill(run)
        if run.opts.strict_resume and old.session_id:
            # a resume in another folder that the agent refused: neither a fresh session nor the text fallback
            old.turn_active = False
            self._push_all(run, [{"type": "error", "text": reason},
                                 {"type": "status", "state": "failed", "session_id": old.session_id}])
            return
        new = adapters.fallback(run.d, run.opts, old.session_id)
        if new is None:
            old.turn_active = False
            self._push_all(run, [{"type": "error", "text": f"{run.d.label} 没能以对话模式（ACP）启动：{reason}"},
                                 {"type": "status", "state": "failed", "session_id": old.session_id}])
            return
        run.adapter = new
        self._push(run, {"type": "error", "level": "warn",
                         "text": f"{run.d.label} 没能以对话模式（ACP）启动（{reason}），改用普通文本方式：能对话，"
                                 "但看不到工具调用详情，也不能逐项审批"})
        if run.opts.model and not run.d.model_args:
            self._push(run, {"type": "error", "level": "notice",
                             "text": f"{run.d.label} 的这种运行方式不能选择模型，沿用默认模型（{run.opts.model} 没有生效）"})
        if old.turn_active and run.last_prompt:
            self._start_turn(run, run.last_prompt, run.last_files)

    def _start_turn(self, run: Run, prompt: str, files: list[dict] | None = None) -> None:
        adapter = run.adapter
        run.writer_retries = 0
        files = list(files or [])
        if files and not adapter.takes_files:  # this adapter cannot attach them: their paths in the text (§18)
            prompt, files = attachments.name_files(prompt, files), []
        adapter.turn_files = files
        if getattr(adapter, "in_process", False):  # an API model's loop: a task on this event loop
            self._push_all(run, adapter.begin_turn(prompt))
            return
        try:
            if adapter.persistent:
                spawned = run.proc is None
                if spawned:
                    self._spawn(run, adapter.argv())
                    self._push_all(run, adapter.start())
                    if isinstance(adapter, adapters.Acp):
                        self._watch_acp(run)
                self._push_all(run, adapter.begin_turn(prompt))
                if not spawned and run.state not in ("starting", "running"):
                    # the next turn on a live process: say so, or the chat shows "idle" (no stop button)
                    self._push(run, {"type": "status", "state": "running", "session_id": adapter.session_id})
            else:
                argv = adapter.argv(prompt)
                self._spawn(run, argv, stdin_data=adapter.turn_stdin(), keep_stdin=False)
                self._push(run, {"type": "status", "state": "running", "session_id": adapter.session_id})
        except RunError as exc:
            adapter.turn_active = False
            self._push_all(run, [{"type": "error", "text": str(exc)},
                                 {"type": "status", "state": "failed", "session_id": adapter.session_id}])
            raise

    def _watch_acp(self, run: Run) -> None:
        gen = run.gen

        def check() -> None:
            adapter = run.adapter
            if gen == run.gen and not run.closed and isinstance(adapter, adapters.Acp) and not adapter.ready:
                self._fallback(run, f"{int(self.acp_timeout_s)} 秒内没有完成握手")

        run.timers.append(asyncio.get_running_loop().call_later(self.acp_timeout_s, check))

    # -- approvals
    def _deny_all(self, run: Run, reason: str) -> None:
        for approval_id, pending in list(run.approvals.items()):
            run.approvals.pop(approval_id, None)
            if not pending.future.done():
                pending.future.set_result((False, False, reason))
            self._push(run, {"type": "approval", "id": approval_id, "state": "denied", "reason": reason})

    def _find_token(self, token: str) -> Run | None:
        for run in self.runs.values():
            if token and secrets.compare_digest(run.token.encode(), token.encode()):
                return run
        return None

    async def approval_request(self, token: str, payload: dict) -> dict:
        """One request from the approval MCP server: an approval card, then Claude's permission-prompt
        answer ``{"behavior": "allow", "updatedInput"}`` / ``{"behavior": "deny", "message"}``."""
        run = self._find_token(str(token or ""))
        payload = payload if isinstance(payload, dict) else {}
        tool = str(payload.get("tool_name") or "")
        data = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        if run is None or run.closed:
            return {"behavior": "deny", "message": "这个对话已经结束"}
        key = _remember_key(tool, data)
        run.approval_n += 1
        approval_id = f"ap_{run.approval_n}"
        summary = adapters.tool_title(tool, data)
        if key in run.remembered:
            self._push(run, {"type": "approval", "id": approval_id, "tool": tool, "summary": summary,
                             "state": "allowed", "remembered": True, "auto": True})
            return {"behavior": "allow", "updatedInput": data}
        by = self._auto_by(run)
        if by is not None and tool not in INTERACTIVE_TOOLS:
            # a project turn of a project that grants full trust (docs/projects.md §8.2): allowed for this turn only;
            # a run in full trust (a Claude process still asking through the approval server): allowed (§5)
            self._push(run, {"type": "approval", "id": approval_id, "tool": tool, "summary": summary,
                             "input": adapters._small(data), "state": "allowed", "auto": True, "by": by})
            return {"behavior": "allow", "updatedInput": data}
        future = asyncio.get_running_loop().create_future()
        run.approvals[approval_id] = _Approval(future, tool, data)
        self._push(run, {"type": "approval", "id": approval_id, "tool": tool, "summary": summary,
                         "input": adapters._small(data), "tool_use_id": payload.get("tool_use_id") or None,
                         "state": "pending", "remember": True,
                         "remember_scope": "command" if tool in SHELL_TOOLS else "tool"})
        self._waiting(run, tool)
        try:
            allow, _remember, reason = await asyncio.wait_for(asyncio.shield(future), self.approval_timeout_s)
        except TimeoutError:
            run.approvals.pop(approval_id, None)
            minutes = max(1, round(self.approval_timeout_s / 60))
            self._push(run, {"type": "approval", "id": approval_id, "state": "denied", "reason": "timeout"})
            return {"behavior": "deny", "message": f"用户 {minutes} 分钟内没有回应，已自动拒绝"}
        if allow:
            return {"behavior": "allow", "updatedInput": data}
        return {"behavior": "deny", "message": reason or "用户拒绝了这个操作"}

    async def approval_endpoint_url(self) -> str:
        """The loopback URL for the approval MCP server, serving it here on first need."""
        if self.approval_url:
            return self.approval_url
        if self._server is None:
            self._server = await asyncio.start_server(self._serve_approval, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/approve"

    async def _serve_approval(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, body = 200, {}
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, path = (lines[0].split(" ") + ["", ""])[:2]
            headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:] if line)}
            length = int(headers.get("content-length") or 0)
            if method != "POST" or path.split("?")[0] != "/approve":
                status, body = 404, {"error": "not found"}
            elif length <= 0 or length > 1024 * 1024:
                status, body = 400, {"error": "bad body"}
            else:
                payload = json.loads((await asyncio.wait_for(reader.readexactly(length), 10)).decode("utf-8"))
                token = payload.get("token") if isinstance(payload, dict) else None
                auth = headers.get("authorization", "")
                token = token or (auth[7:] if auth.lower().startswith("bearer ") else "")
                if self._find_token(str(token or "")) is None:
                    status, body = 403, {"error": "unknown token"}
                else:
                    body = await self.approval_request(str(token), payload)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, UnicodeDecodeError, ConnectionError):
            status, body = 400, {"error": "bad request"}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found"}[status]
        try:
            writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}"
                         f"\r\nConnection: close\r\n\r\n".encode("latin-1") + data)
            await writer.drain()
            writer.close()
        except ConnectionError:
            pass

    def _approval_files(self, run: Run, url: str | None, attach: dict | None = None) -> str:
        """Write the run's ``--mcp-config``: anx's approval server (``url``, claude ``ask``; plus a copy of its script
        the run-as account can read) and/or the 本机 MCP as ``attach["name"]`` (a run attached by flags). Only this
        run's session folder (its ``.anx``, tmpdirs.INTERNAL) is written; the user's own config is never touched."""
        folder = Path(run.tmpdir) / INTERNAL
        owner = None
        if run.run_as and "user" in run.run_as and not WINDOWS and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                owner = (int(run.run_as["user"]), int(run.run_as.get("group", -1)))
            except (TypeError, ValueError):
                owner = None
        # The session folder is the run-as account's and kept across runs: anything in it may have been planted
        # (a link to /etc/passwd named anx-mcp.json). So the folders are opened one level at a time without
        # following links, every file is made anew (O_EXCL | O_NOFOLLOW) and its mode / owner set on the open
        # descriptor (tmpdirs.open_dir / write_at); never a path-based chmod or chown.
        dir_fd = tmpdirs.open_dir(run.tmpdir, [INTERNAL], owner)
        if dir_fd is None:  # Windows
            if folder.is_symlink():
                raise OSError("会话文件夹里的 .anx 是链接")
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            servers: dict = {}
            if url:
                if paths.is_frozen():
                    # The frozen program has no source to copy; ``anx approve-mcp`` is the same server. The run-as
                    # account can run it: the runtime is readable by every user (as its python was).
                    command, args = str(paths.anx_exe()), ["approve-mcp", "--url", url]
                else:
                    script = tmpdirs.write_at(dir_fd, folder, "anx_approve_mcp.py",
                                              Path(__file__).with_name("approve_mcp.py").read_bytes(), 0o600, owner)
                    command, args = paths.console_python(), ["-I", script, "--url", url]
                servers["anx"] = {"type": "stdio", "command": command, "args": args,
                                  "env": {"ANX_APPROVE_TOKEN": run.token}}
            if isinstance(attach, dict) and attach.get("url"):
                servers[str(attach.get("name") or "agent-nexus")] = {"type": "http", "url": str(attach["url"])}
            data = json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=1).encode("utf-8")
            path = tmpdirs.write_at(dir_fd, folder, "anx-mcp.json", data, 0o600, owner)
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        return str(path)

    async def _claude_mcp(self, run: Run, notices: list[str]) -> None:
        """Claude's per-run ``--mcp-config`` for the run's permission mode: anx's approval server in ``ask``, the 本机
        MCP when the run attaches it by flags; none otherwise (another mode drops the approval server)."""
        if run.d.adapter != "claude-stream":
            return
        opts, permission = run.opts, run.permission
        opts.mcp_config = ""
        attach = opts.extra.get("mcp_attach") if isinstance(opts.extra.get("mcp_attach"), dict) else None
        if permission != "ask" and not attach:
            return
        url = None
        if permission == "ask":
            try:
                url = await self.approval_endpoint_url()
            except OSError as exc:
                notices.append(f"审批服务没能启动（{exc}），需要权限的操作会被拒绝")
        try:
            if url or attach:
                opts.mcp_config = self._approval_files(run, url, attach)
        except OSError as exc:
            notices.append(f"本次对话的 MCP 配置没能写入（{exc}）" if not url else
                           f"审批服务没能启动（{exc}），需要权限的操作会被拒绝")

    async def _switch_permission(self, run: Run, value: Any, *, chosen: bool = False, wanted: Any = None) -> None:
        """Switch an idle run to the permission mode ``value`` from its next turn on (§5): the same modes and
        fallbacks as :meth:`open`. A per-turn CLI's next argv takes the new flags, an API model checks each tool call
        against it; a live persistent process (Claude, ACP) is ended, and the next turn starts a fresh one that
        resumes the session with the new flags (and, for Claude, the approval server only in ``ask``). What the hub
        derived from the mode (the tools approved without a prompt) is derived again (``extra["permission_extra"]``)."""
        notices: list[str] = []
        permission = _permission(run.d, value, notices)
        if permission == run.permission:
            for text in notices:
                self._push(run, {"type": "error", "level": "warn", "text": text})
            return
        if ("storage_full_at_open" in run.opts.extra
                and run.opts.extra["storage_full_at_open"] != (permission == "full")):
            raise RunError("存储目录限制在会话启动时绑定；更改完全信任请先结束并重新开启会话",
                           "permission_switch_unsupported")
        adapter = run.adapter
        if adapter.persistent and run.proc is not None and run.session_id and getattr(adapter, "caps_known", False) \
                and not (getattr(adapter, "can_load", True) or getattr(adapter, "can_resume", True)):
            # an ACP agent that cannot continue a session: the fresh process would start a new one, the
            # conversation's context lost -- refused before anything changes
            raise RunError(f"{run.d.label} 不支持续接会话：切换权限要重新启动它，这段对话的上下文会丢失。"
                           "新开对话时再选这个权限", "permission_switch_unsupported")
        run.settling = True  # busy meanwhile: no turn starts on the process being replaced
        run.turn_auto_approve = False  # an automatic approval is granted for one turn in one mode (projects.md §8.2)
        try:
            run.permission = run.opts.permission = permission
            derive = run.opts.extra.get("permission_extra")
            if callable(derive):
                try:
                    updates = derive(permission) or {}
                except Exception:  # noqa: BLE001 - the hub's hint must not break the switch
                    log.warning("agent run %s: deriving the permission's extras failed", run.rid, exc_info=True)
                    updates = {}
                for key, value_ in updates.items():
                    if value_ is None:
                        run.opts.extra.pop(key, None)
                    else:
                        run.opts.extra[key] = value_
            await self._claude_mcp(run, notices)
            if run.adapter.persistent and run.proc is not None and not run.closed:
                self._kill(run)  # its flags are read once at start: the next turn resumes in a fresh process
        finally:
            run.settling = False
        for text in notices:
            self._push(run, {"type": "error", "level": "warn", "text": text})
        notice = {"type": "error", "level": "notice", "permission": permission,
                  "text": f"权限已切换为「{_MODE_NAMES.get(permission, permission)}」，从这条消息起生效"}
        if chosen:
            notice["chosen"] = True  # the owner's own switch: other windows remember it for the session too
            # what the owner chose: above `permission` when the device's gate runs it lower (full from a remote
            # console while agents.allow_full_remote is off) -- the session's choice is that, never the lowered mode
            notice["wanted"] = wanted if isinstance(wanted, str) and wanted in _MODE_NAMES else permission
        self._push(run, notice)

    # -- handlers
    def _run(self, params: dict) -> Run:
        run = self.runs.get(str(params.get("rid") or ""))
        if run is None:
            raise RunError("这个对话已经结束或不存在", "not_found")
        return run

    def _env(self, account: Any, extra: dict | None, path_first: list[str] | None = None) -> dict:
        env = account.env() if account is not None else paths.clean_env()
        for key in STRIP_ENV:
            env.pop(key, None)
        env.update({key: str(value) for key, value in (extra or {}).items() if value is not None})
        if path_first:
            prepend_path(env, path_first)
        return env

    def _workdir(self, value: Any, account: Any, *, checked: bool = False) -> str:
        if not isinstance(value, str) or not value.strip():
            home = getattr(account, "home", None) or os.path.expanduser("~")
            value = home
        path = os.path.abspath(os.path.expanduser(value.strip()))
        if not os.path.isdir(path):
            raise RunError(f"工作目录不存在：{path}", "bad_workdir")
        roots = self.roots() if self.roots and not checked else None
        if roots is not None and not _within(path, roots):
            raise RunError(f"工作目录不在允许的范围内：{path}", "workdir_not_allowed")
        return path

    async def open(self, params: dict, *, binary: str | None = None, env: dict | None = None,
                   run_as: dict | None | bool = False, system_prompt: str | None = None, tmpdir: str | None = None,
                   address: str = "", rid: str | None = None, events: list[dict] | None = None,
                   extra: dict | None = None, workdir_ok: bool = False, path_first: list[str] | None = None,
                   files: list[dict] | None = None, strict_resume: bool = False, origin: str | None = None,
                   origin_meta: dict | None = None, auto_approve: bool = False) -> dict:
        """Start a run. ``params`` (from the console): ``kind, workdir, prompt, resume_id?, permission?,
        title?``. The keyword arguments come from the hub, never from the console: an explicit ``binary``,
        extra ``env``, ``run_as`` (``Account.popen_args()``; False = the account's), the rendered
        ``system_prompt``, the run's ``tmpdir`` and mailbox ``address``, and ``events`` to show right after
        the starting status (the hub's notes, e.g. that there is no gateway). ``workdir_ok``: the hub already allowed
        the work folder (it also accepts folders this device ran a CLI in), so the roots are not checked again.
        ``path_first``: folders put first on the run's PATH (the hub's private ``anx``, agents/anx_shim.py).
        ``files``: the first message's attachments, already checked by the hub (§18; ``params`` never carries them).
        ``strict_resume``: the session is continued in another folder; an agent that refuses fails the run.
        ``origin`` / ``origin_meta``: where the first message came from (the chat's user bubble, docs/projects.md
        §6.2); ``auto_approve``: its permission requests are allowed at once (a project turn, §8.2)."""
        self._reap()
        self._ensure_reaper()
        if len(self.runs) >= self.max_runs:
            raise RunError(f"这台设备上已经有 {self.max_runs} 个对话在运行，先关掉一些", "too_many_runs")
        defs = self.definitions()
        kind = str(params.get("kind") or "")
        d = defs.get(kind)
        if d is None:
            raise RunError(f"不认识的 Agent：{kind or '（未选择）'}", "unknown_kind")
        prompt = params.get("prompt") if isinstance(params.get("prompt"), str) else ""
        if len(prompt) > MAX_PROMPT:
            raise RunError("消息太长了", "too_long")
        resume_id = str(params.get("resume_id") or "").strip()
        # Never a leading "-": the id is its own argv item (``--resume <id>``, ``resume <id>``) and must not
        # read as an option such as --dangerously-bypass-approvals-and-sandbox.
        if resume_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", resume_id):
            raise RunError("会话 ID 格式不对", "bad_resume_id")
        if resume_id and not d.resume:
            raise RunError(f"{d.label} 不支持续接已有会话", "resume_unsupported")
        model = _model(params) or ""
        notices: list[str] = []
        if model and d.adapter == "api":
            model = ""  # an API model: the kind is the model
        elif model and not d.model_args and d.adapter not in ("acp",):
            notices.append(f"{d.label} 不能选择模型，沿用它自己的设置（{model} 没有生效）")
            model = ""
        effort = _effort(params) or ""
        if effort and not d.effort_args:
            if d.adapter != "api":
                notices.append(f"{d.label} 不能选择思考强度，沿用默认（{effort} 没有生效）")
            effort = ""
        permission = _permission(d, params.get("permission"), notices)
        account = self.account()
        workdir = self._workdir(params.get("workdir"), account, checked=workdir_ok)
        run_env = self._env(account, env, path_first)
        popen = (account.popen_args() if account is not None else None) if run_as is False else (run_as or None)
        if d.adapter == "api":  # an API model: no binary, the loop runs in process (§16.4)
            binary = binary or "api"
        if binary is None:
            binary = await asyncio.to_thread(registry.locate, d, run_env, run_as=popen)
        if not binary:
            raise RunError(f"这台设备上没有找到 {d.label}，可以先在 Agent 菜单里安装", "not_installed")
        cli_version = ""
        if d.adapter != "api":
            registry.cli_folder_on_path(run_env, binary, after=len([f for f in (path_first or []) if f]))
            if effort and d.effort_help:  # a flag only newer versions take (claude --effort): asked once per binary
                levels = await asyncio.to_thread(registry.cli_efforts, d, binary, run_env, run_as=popen)
                if levels is None or effort not in levels:
                    notices.append(f"这个版本的 {d.label} 不能设置思考强度 {effort}，沿用默认" if levels is None else
                                   f"{d.label} 没有思考强度 {effort}（可选：{'、'.join(levels)}），沿用默认")
                    effort = ""
            if d.adapter == "codex-exec":  # for the explanation of a model this version does not know (§16.7):
                # what the probe / the model list already learnt, never one more process here
                cli_version = registry.binary_version(binary, run_env, run_as=popen, version_args=d.version_args,
                                                      cached=True)[0] or ""
        prefix, batch = launcher(binary, run_env)
        if system_prompt is None:
            system_prompt = params.get("system_prompt") if isinstance(params.get("system_prompt"), str) else ""
        opts = AdapterOptions(binary=binary, workdir=workdir, permission=permission, system_prompt=system_prompt or "",
                              resume_id=resume_id, batch=batch, extra=dict(extra or {}), model=model,
                              effort=effort, cli_version=cli_version, strict_resume=bool(strict_resume and resume_id))
        if d.adapter == "codex-exec":  # the context window lives in the thread's rollout (§16.3)
            opts.context_lookup = _codex_lookup(account, run_env)
        rid = rid or uuid.uuid4().hex[:12]
        own = not tmpdir
        if own:
            base = self.tmp_root
            if base is not None:
                base.mkdir(parents=True, exist_ok=True)
            tmpdir = tempfile.mkdtemp(prefix=f"anx-run-{rid}-", dir=str(base) if base else None)
            if popen and "user" in popen and not WINDOWS:
                try:
                    os.chown(tmpdir, int(popen["user"]), int(popen.get("group", -1)))
                except OSError:
                    pass
        opts.tmpdir = str(tmpdir)
        run = Run(rid=rid, d=d, adapter=adapters.make(d, opts), opts=opts, workdir=workdir, env=run_env,
                  run_as=popen, prefix=prefix, batch=batch, permission=permission, address=address,
                  title=str(params.get("title") or "")[:200], tmpdir=str(tmpdir), own_tmpdir=own,
                  home=str(getattr(account, "home", None) or (run_env.get("USERPROFILE") if WINDOWS else None)
                           or run_env.get("HOME") or Path.home()))
        if origin != "project":  # the owner's choice (a project's run follows the project, docs/projects.md §8)
            run.chosen_permission = _wanted(params, permission)
            run.chosen_remote = params.get("permission_remote") is True
        await self._claude_mcp(run, notices)
        if getattr(run.adapter, "in_process", False):
            run.adapter.attach(self, run)
        self.runs[rid] = run
        self._push(run, {"type": "status", "state": "starting", "session_id": resume_id or None})
        for event in events or ():
            if isinstance(event, dict) and event.get("type"):
                self._push(run, event)
        for text in notices:
            self._push(run, {"type": "error", "level": "warn", "text": text})
        try:
            files = list(files or [])
            if resume_id and self._dying_for(kind, resume_id):
                # a run of this session just closed (or its stuck turn was ended): its process lets go first (§5)
                run.settling = True
                try:
                    await self._await_dying(kind, resume_id)
                finally:
                    run.settling = False
                if run.closed:
                    raise RunError("这个对话已经结束或不存在", "not_found")
            if prompt.strip() or files:
                files = await self._load_files(run, files)
                run.last_shown = _shown(params)
                self._push(run, self._user_event(prompt, files, run.last_shown, origin, origin_meta))
                run.turn_auto_approve = bool(auto_approve)
                # kept without the image bytes: only the text fallback re-sends it, and it names the paths
                run.last_prompt, run.last_files = (prompt if prompt.strip() else attachments.EMPTY_PROMPT,
                                                   attachments.public(files))
                self._start_turn(run, run.last_prompt, files)
            elif run.adapter.persistent:  # warm start: the process waits for the first message
                self._spawn(run, run.adapter.argv())
                self._push_all(run, run.adapter.start())
                if isinstance(run.adapter, adapters.Acp):
                    self._watch_acp(run)
            else:
                self._push(run, {"type": "status", "state": "idle", "session_id": resume_id or None})
        except RunError:
            self._close(run)
            raise
        return {"rid": rid, "session_id": run.session_id, "state": run.state, "address": address,
                "adapter": run.adapter.name, "tmpdir": run.tmpdir, "permission": permission,
                "permission_chosen": run.chosen_permission or None, "model": model or None, "effort": effort or None}

    @staticmethod
    def _user_event(prompt: str, files: list[dict], shown: str = "", origin: str | None = None,
                    origin_meta: dict | None = None) -> dict:
        """The message as the chat shows it: an expanded command (§20) as typed, its expansion beside it.
        ``origin`` ``mail``: the owner's mail (an answer to ask_user) that the hub sent as this turn (§10);
        ``project``: a project's messages (docs/projects.md §6.2), ``origin_meta`` naming the project and the member."""
        event: dict = {"type": "user", "text": shown or prompt}
        if origin:
            event["origin"] = origin
            if isinstance(origin_meta, dict) and origin_meta:
                event["origin_meta"] = dict(origin_meta)
        if shown:
            event["expanded"] = prompt
        if files:
            event["attachments"] = attachments.public(files)
        return event

    async def _load_files(self, run: Run, files: list[dict]) -> list[dict]:
        """The inline images' bytes for adapters that send them (Claude, ACP), read in a thread."""
        limit = run.adapter.inline_image_max if run.adapter.takes_files else 0
        if not files or not limit:
            return files
        return await asyncio.to_thread(attachments.load_images, files, limit)

    async def send(self, params: dict, *, files: list[dict] | None = None, origin: str | None = None,
                   origin_meta: dict | None = None, auto_approve: bool = False) -> dict:
        """The next message. ``files``: its attachments, already checked by the hub (§18). ``fork``: continue in
        a fork of the session (Codex ``exec fork``, "分叉继续" after a writer conflict, §5); without a prompt the
        last message is sent again there.

        A per-turn CLI's previous process may still be running (Codex reports the turn's end before it exits and
        lets go of the thread): the turn then starts once it has exited (:meth:`_settle`), the run busy meanwhile.

        ``origin`` / ``origin_meta``: shown on the user bubble (§10; docs/projects.md §6.2). ``auto_approve``: this turn's
        permission requests are allowed at once (only the hub's project turns, §8.2); any other send clears it."""
        run = self._run(params)
        prompt = params.get("prompt") if isinstance(params.get("prompt"), str) else ""
        files = list(files or [])
        fork = bool(params.get("fork"))
        again = False
        if fork:
            if not run.d.fork_command or not hasattr(run.adapter, "fork_next") or not run.session_id:
                raise RunError(f"{run.d.label} 不能分叉这个会话", "fork_unsupported")
            if not prompt.strip() and not files:
                if not run.last_prompt:
                    raise RunError("没有可以重新发送的消息", "empty")
                prompt, files, again = run.last_prompt, list(run.last_files), True
        if not prompt.strip() and not files:
            raise RunError("消息是空的", "empty")
        if len(prompt) > MAX_PROMPT:
            raise RunError("消息太长了", "too_long")
        model = _model(params)
        effort = _effort(params)
        permission = params.get("permission")
        if run.busy:
            raise RunError("上一轮还没有结束：等它结束，或者先停止", "busy")
        files = await self._load_files(run, files)
        if run.busy or run.closed:  # a turn began while the images were read
            raise RunError("上一轮还没有结束：等它结束，或者先停止", "busy")
        if permission is not None and str(permission) != run.permission:
            # after what can still fail (the images, the busy checks): a refused message never switches the run.
            # Before the model / effort: a persistent process it replaces takes them from its argv
            await self._switch_permission(run, permission, chosen=origin is None,
                                          wanted=params.get("permission_wanted") if origin is None else None)
            if run.busy or run.closed:
                raise RunError("上一轮还没有结束：等它结束，或者先停止", "busy")
        if origin is None and (permission is not None or params.get("permission_wanted") is not None):
            # the console's message: the mode it chose (or wanted, above the device's gate) is the session's now
            run.chosen_permission = _wanted(params, run.permission)
            run.chosen_remote = params.get("permission_remote") is True
        if model is not None and model != (run.opts.model or "") and run.d.adapter != "api":
            self.set_model(run, model)
        if effort is not None and effort != (run.opts.effort or "") and run.d.adapter != "api":
            self._push_all(run, run.adapter.set_effort(effort, live=run.proc is not None))
        if not again:  # "分叉继续" re-sends the message already shown
            run.last_shown = _shown(params)
            self._push(run, self._user_event(prompt, files, run.last_shown, origin, origin_meta))
        run.turn_auto_approve = bool(auto_approve)
        run.last_prompt, run.last_files = (prompt if prompt.strip() else attachments.EMPTY_PROMPT,
                                           attachments.public(files))
        if fork:
            run.adapter.fork_next = True
        if self._needs_settle(run):
            self._settled_turn(run, run.last_prompt, files)
        else:
            self._start_turn(run, run.last_prompt, files)
        return {"ok": True, "session_id": run.session_id, "state": run.state, "model": run.opts.model or None,
                "effort": run.opts.effort or None, "permission": run.permission,
                "permission_chosen": run.chosen_permission or None}

    def set_system_prompt(self, run: Run, text: str) -> bool:
        """Use the system prompt ``text`` from the run's next turn on (docs/projects.md §5.3), without touching its
        permission (never through :meth:`_switch_permission`). A per-turn CLI (Codex) and an API model read it each
        turn; a CLI that gets it as a prefix of a message gets it again with the next one; a persistent process that
        took it as an argument (Claude) is ended -- now when idle, after the turn when busy -- and the next turn
        resumes the session in a fresh process. Returns whether the text changed."""
        text = text or ""
        if run.closed or text == (run.opts.system_prompt or ""):
            return False
        run.opts.system_prompt = text
        adapter = run.adapter
        if getattr(adapter, "in_process", False):
            return True
        if not adapter._system_prompt_in_argv():
            adapter._prefix_pending = bool(text)
            return True
        if adapter.persistent and run.proc is not None:
            if run.busy or run.approvals or adapter.pending_approvals():
                run.restart_after_turn = True
            else:
                run.restart_after_turn = False
                self._kill(run)
        return True

    def set_model(self, run: Run, model: str) -> None:
        """Switch ``run`` to ``model`` ("" = the CLI's default) from its next turn on (§16.7)."""
        # the adapter announces the model ({type: model}) only once the switch is final: at once for a per-turn
        # or flag-chosen CLI, from the CLI's answer for a live Claude / ACP process
        events = run.adapter.set_model(model, live=run.proc is not None)
        self._push_all(run, events)
        if run.proc is not None and run.adapter.outbox:
            self._flush(run)

    async def read(self, params: dict) -> dict:
        run = self._run(params)
        run.seen = time.monotonic()
        try:
            cursor = max(0, int(params.get("cursor") or 0))
            wait = max(0.0, min(float(params.get("wait") or 0), MAX_WAIT_S))
        except (TypeError, ValueError):
            raise RunError("cursor / wait 参数不对", "bad_params") from None
        if cursor > run.seq:
            cursor = 0  # a cursor from somewhere else: start over
        if run.seq <= cursor and wait > 0 and not run.closed:
            changed = run.changed
            try:
                await asyncio.wait_for(changed.wait(), wait)
            except TimeoutError:
                pass
        run.seen = time.monotonic()
        first = run.events[0][0]["seq"] if run.events else run.seq + 1
        dropped = max(0, first - cursor - 1)
        events: list[dict] = []
        total = 0
        for event, size in run.events:
            if event["seq"] <= cursor:
                continue
            if len(events) >= MAX_READ_EVENTS or (events and total + size > MAX_READ_BYTES):
                break
            events.append(event)
            total += size
        result = {"events": events, "cursor": events[-1]["seq"] if events else max(cursor, first - 1),
                  "state": "closed" if run.closed else run.state, "session_id": run.session_id,
                  "busy": run.busy}
        if dropped:
            result["dropped"] = dropped
        if run.commands and (cursor == 0 or dropped):  # a reader starting over still gets the CLI's commands (§20)
            result["commands"] = run.commands
        return result

    async def answer(self, params: dict) -> dict:
        run = self._run(params)
        approval_id = str(params.get("approval_id") or params.get("id") or "")
        allow, remember = bool(params.get("allow")), bool(params.get("remember"))
        pending = run.approvals.pop(approval_id, None)
        if pending is not None:
            if allow and remember:
                run.remembered.add(_remember_key(pending.tool, pending.data))
            if not pending.future.done():
                pending.future.set_result((allow, remember, ""))
            self._push(run, {"type": "approval", "id": approval_id, "state": "allowed" if allow else "denied",
                             "remembered": remember})
            return {"ok": True}
        events = run.adapter.answer(approval_id, allow, remember)
        if events is None:
            raise RunError("这个审批已经处理过或已经过期", "not_found")
        self._push_all(run, events)
        return {"ok": True}

    async def stop(self, params: dict) -> dict:
        run = self._run(params)
        self._deny_all(run, "已停止")
        adapter = run.adapter
        if run.settling and run.settle_task is not None:  # the turn had not begun: it never will
            run.settle_task.cancel()
            run.settling, run.settle_task = False, None
            if hasattr(adapter, "fork_next"):
                adapter.fork_next = False
            self._push(run, {"type": "status", "state": "stopped", "session_id": adapter.session_id})
            return {"ok": True}
        if not adapter.turn_active:
            return {"ok": True, "idle": True}
        self._push_all(run, adapter.stop())
        if not adapter.turn_active:
            return {"ok": True}
        proc, turn, gen = run.proc, adapter.turns, run.gen
        if proc is None:
            adapter.turn_active = adapter.stopping = False
            self._push(run, {"type": "status", "state": "stopped", "session_id": adapter.session_id})
            return {"ok": True}
        if not adapter.in_band_stop:
            proc.interrupt()

        def force() -> None:
            if run.gen == gen and run.proc is proc and adapter.turn_active and adapter.turns == turn:
                proc.kill()  # its exit closes the turn as "stopped"

        run.timers.append(asyncio.get_running_loop().call_later(self.stop_grace_s, force))
        return {"ok": True}

    def _close(self, run: Run, *, sync: bool = False) -> _Proc | None:
        run.closed = True
        if getattr(run.adapter, "in_process", False):
            run.adapter.shutdown()
        self.runs.pop(run.rid, None)
        self._deny_all(run, "对话已关闭")
        for timer in run.timers:
            timer.cancel()
        run.timers.clear()
        if run.settle_task is not None:
            run.settle_task.cancel()
            run.settling, run.settle_task = False, None
        proc = self._kill(run, sync=sync)
        run.state = "closed"
        self._wake(run)
        if run.own_tmpdir and run.tmpdir:
            shutil.rmtree(run.tmpdir, ignore_errors=True)
        if self.on_close is not None:
            try:
                self.on_close(run)
            except Exception:
                log.exception("agent run on_close hook failed")
        return proc

    async def close(self, params: dict) -> dict:
        run = self.runs.get(str(params.get("rid") or ""))
        if run is not None:
            self._close(run)
        return {"ok": True}

    async def list(self, params: dict | None = None) -> dict:
        self._reap()
        return {"runs": [run.view() for run in self.runs.values()]}

    # -- housekeeping
    def _reap(self) -> None:
        now = time.monotonic()
        for run in list(self.runs.values()):
            busy = run.busy or run.approvals or run.adapter.pending_approvals()
            if busy:
                # A turn that has shown nothing for a long time while nobody reads (the tab was closed on
                # a stuck CLI) gives its process and its run slot back; the session can be resumed.
                if run.proc is not None and now - max(run.active, run.seen) > self.idle_s * STUCK_FACTOR:
                    self._deny_all(run, "长时间没有动静，已结束")
                    self._kill(run)
                    run.adapter.turn_active = run.adapter.stopping = False
                    self._push(run, {"type": "status", "state": "stopped", "session_id": run.session_id,
                                     "note": "这一轮长时间没有任何输出，也没有人查看，进程已结束；再发消息会续接这个会话"})
                continue
            if run.proc is not None and now - run.active > self.idle_s:
                self._kill(run)
                self._push(run, {"type": "status", "state": "idle", "session_id": run.session_id,
                                 "note": "空闲超过 30 分钟，进程已关闭；再发消息会续接这个会话"})
            elif run.proc is None and now - max(run.active, run.seen) > self.idle_s:
                self._close(run)

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            async def loop() -> None:
                while True:
                    await asyncio.sleep(REAP_EVERY_S)
                    self._reap()
            self._reaper = asyncio.ensure_future(loop())

    def close_all(self) -> None:
        """Shutdown: no agent CLI outlives the manager. Synchronous on purpose -- the interpreter exits right
        after, so daemon threads would die before their SIGKILL / taskkill: SIGTERM every process group, wait
        up to :data:`SHUTDOWN_GRACE_S` for all of them together, then SIGKILL what is left."""
        procs = [proc for proc in (self._close(run, sync=True) for run in list(self.runs.values())) if proc]
        for dying in list(self._dying.values()):  # ended on purpose earlier but still running: no orphan either
            for proc in dying:
                if proc.alive() and proc not in procs:
                    proc.terminate_now()
                    procs.append(proc)
        self._dying.clear()
        deadline = time.monotonic() + SHUTDOWN_GRACE_S
        for proc in procs:
            try:
                proc.p.wait(max(0.0, deadline - time.monotonic()))
            except Exception:  # noqa: BLE001, S110 - still running, or a handle that cannot be waited on: killed below
                pass
        for proc in procs:
            try:
                alive = proc.p.poll() is None
            except Exception:  # noqa: BLE001
                alive = True
            if alive or not WINDOWS:
                proc.kill_now()  # POSIX: also the group's children that outlived their leader
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        if self._server is not None:
            self._server.close()
            self._server = None

    def handlers(self) -> dict:
        """The reverse-RPC handlers; only console parameters pass (no binary / env / run_as)."""
        def wrap(fn):
            async def handler(params: dict) -> dict:
                try:
                    return await fn(params if isinstance(params, dict) else {})
                except RunError as exc:
                    return {"error": str(exc), "code": exc.code}
                except Exception as exc:  # noqa: BLE001 - handlers never raise
                    return {"error": f"出错了：{exc}", "code": "internal"}
            return handler

        return {"agent_run_open": wrap(self.open), "agent_run_send": wrap(self.send), "agent_run_read": wrap(self.read),
                "agent_run_answer": wrap(self.answer), "agent_run_stop": wrap(self.stop),
                "agent_run_close": wrap(self.close), "agent_run_list": wrap(self.list)}


_MODE_NAMES = {"ask": "需要审批", "edits": "自动改文件", "readonly": "只读", "full": "完全信任"}

__all__ = ["INTERACTIVE_TOOLS", "MAX_BYTES", "MAX_EVENTS", "Run", "RunError", "Runs", "command_line", "launcher", "npm_shim_target"]
