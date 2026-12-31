"""Process supervision: start / stop / restart, adoption, health, crash restart.

Normal manager exit stops its owned and adopted server process trees.

Where servers live in the process tree (Windows): under the desktop shell
``agent-nexus.exe`` ("Agent Nexus" in Task Manager) when the manager was
started by it, so they survive a manager restart and the next manager adopts
them in place (winspawn.py); otherwise as children of the manager inside its
kill-on-close job, so they end with it (winjob.py). A server found running
under neither (left by an older version, or by a shell that crashed) is
restarted under the current holder instead of being adopted, so the tree never
has stray servers at its top level.

A port held by a process mcpm did not start is reported as ``external`` and
left alone; only an explicit ``takeover`` stops it - and never when that
process belongs to something an observe-only service is watching.

Observe-only services (``kind: "observe"``) are refreshed by their detector
instead. They never get ``Runtime.pid``, which is the field every kill path
goes through; what they found lives in ``Runtime.observation``.
"""
from __future__ import annotations

import contextlib
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

from . import logs, observers, paths, winjob, winspawn
from .win_process_tree import AncestryUnavailable, ListenerAncestry
from .plugins import compat_root
from . import env as anx_env
from .registry import ServiceSpec, discover, load_manager_config, read_json, write_json

log = logging.getLogger(__name__)

TICK_S = 2.0
STOP_TIMEOUT_S = 8.0
START_GRACE_S = 90.0
CRASH_WINDOW_S = 300.0
CRASH_LIMIT = 5
#: mcpkit exits with 2 when its settings or a secret are wrong (design §6.7)
CONFIG_EXIT_CODE = 2
#: detector state -> service status shown everywhere else
OBSERVED_STATUS = {observers.RUNNING: "running", observers.DEGRADED: "unhealthy", observers.ABSENT: "stopped"}

# Health probes hit 127.0.0.1; never let a system/TUN proxy intercept them.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class SupervisorError(RuntimeError):
    pass


class ListenerTableUnavailable(SupervisorError):
    """Windows ownership could not be read this time; never means an idle port."""


@dataclass
class Runtime:
    status: str = "stopped"
    message: str = ""
    pid: int | None = None
    create_time: float | None = None
    started_at: float | None = None
    proc: subprocess.Popen | None = None
    exit_code: int | None = None
    listener_pid: int | None = None
    health: dict[str, Any] = field(default_factory=dict)
    next_probe: float = 0.0
    want_running: bool = False
    crashes: list[float] = field(default_factory=list)
    restart_at: float | None = None
    observation: observers.Observation | None = None
    observed_key: tuple | None = None
    #: why mcpkit refused to start it last time (exit code 2), until the next start
    config_problem: str = ""
    lock: threading.RLock = field(default_factory=threading.RLock)


# -- process helpers ---------------------------------------------------------

def _loopback(host: str) -> str:
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


def _windows_listeners(ports=None):
    from . import win_listener_table
    try:
        return win_listener_table.listener_owners(ports)
    except win_listener_table.TableUnavailable as exc:
        raise ListenerTableUnavailable(f"TCP listener ownership unavailable: {exc}") from None


def _windows_owner(snapshot, port):
    from . import win_listener_table
    try:
        return win_listener_table.ownership(snapshot,port)
    except win_listener_table.TableUnavailable as exc:
        raise SupervisorError(str(exc)) from None


def listener_of(host: str, port: int) -> tuple[bool, int | None]:
    """(is something listening on ``port``, its pid if visible)."""
    if sys.platform == "win32":
        return _windows_owner(_windows_listeners({port}),port)
    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port:
                return True, conn.pid
        return False, None
    except (psutil.AccessDenied, OSError):
        # macOS needs root for the system-wide socket table.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            return sock.connect_ex((_loopback(host), port)) == 0, None


def describe(pid: int | None) -> str:
    if pid is None:
        return "an unidentified process"
    try:
        return f"pid {pid} ({psutil.Process(pid).name()})"
    except psutil.Error:
        return f"pid {pid}"


def tree_pids(pid: int) -> set[int]:
    try:
        root = psutil.Process(pid)
        return {pid, *(c.pid for c in root.children(recursive=True))}
    except psutil.Error:
        return set()


def kill_tree(pid: int) -> list[int]:
    try:
        root = psutil.Process(pid)
        # Collect first: once the root dies, orphans lose their parent link.
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return []
    for proc in procs:
        with contextlib.suppress(psutil.Error):
            proc.terminate()
    _, alive = psutil.wait_procs(procs, timeout=STOP_TIMEOUT_S / 2)
    for proc in alive:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    psutil.wait_procs(alive, timeout=STOP_TIMEOUT_S / 2)
    return [p.pid for p in procs]


def _listens(proc: psutil.Process) -> bool:
    getter = getattr(proc, "net_connections", None) or proc.connections
    return any(c.status == psutil.CONN_LISTEN for c in getter(kind="tcp"))


def _belongs(proc: psutil.Process, needle: str) -> bool:
    try:
        if _listens(proc):
            return False  # a server of its own, e.g. the agent host that launched it
        if proc.name().lower() in ("uv", "uv.exe"):
            return True
        if needle in os.path.normcase(" ".join(proc.cmdline())):
            return True
        cwd = os.path.normcase(proc.cwd())
        return cwd == needle or cwd.startswith(needle + os.sep)
    except psutil.Error:
        return False


def launcher_root(pid: int, service_dir: Path) -> int:
    """Climb from a port listener through its launcher chain (venv python,
    ``uv run``, the service's own start script) and stop at anything else."""
    needle = os.path.normcase(str(service_dir))
    me = psutil.Process()
    protected = {me.pid, *(p.pid for p in me.parents())}
    try:
        cur = psutil.Process(pid)
    except psutil.Error:
        return pid
    for _ in range(6):
        try:
            parent = cur.parent()
        except psutil.Error:
            break
        if parent is None or parent.pid in protected or not _belongs(parent, needle):
            break
        cur = parent
    return cur.pid


def describe_exit(code: int | None) -> str:
    """Exit code plus the Windows status it encodes (0xC0000005 = access violation)."""
    if code is None:
        return "exit code unknown (process was not started by this manager)"
    if -65 < code < 0 and sys.platform != "win32":
        import signal
        try:
            return f"ended by {signal.Signals(-code).name}"
        except ValueError:
            return f"ended by signal {-code}"
    if code < 0 or code > 0xFFFF:
        status = code & 0xFFFFFFFF
        known = {0xC0000005: "access violation", 0xC000013A: "Ctrl+C / console closed",
                 0xC00000FD: "stack overflow", 0xC0000409: "stack buffer overrun", 0x40010004: "terminated"}
        return f"exit code {code} (0x{status:08X}{', ' + known[status] if status in known else ''})"
    if code == 1 and sys.platform == "win32":
        return "exit code 1 (also what taskkill /F leaves)"
    return f"exit code {code}"


def probe_http(host: str, port: int, path: str, timeout: float = 3.0) -> dict[str, Any]:
    started = time.monotonic()
    # JSON only: a GET that negotiates text/event-stream may hold an MCP stream open.
    req = urllib.request.Request(f"http://{_loopback(host)}:{port}{path}",
                                 headers={"Accept": "application/json", "User-Agent": "mcpm-health"})
    code: int | None = None
    error = ""
    config_invalid = False
    try:
        with _DIRECT.open(req, timeout=timeout) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        code = exc.code
        # A plugin that is up but unconfigured may say so: 503 {"status": "invalid_config"}
        # (e.g. payment without its config.json, as installed from a 插件库 package).
        with contextlib.suppress(Exception):
            body = json.loads(exc.read(4096) or b"{}")
            config_invalid = isinstance(body, dict) and body.get("status") in ("invalid_config", "needs_config")
    except (OSError, ValueError) as exc:
        error = str(exc)[:200]
    ms = int((time.monotonic() - started) * 1000)
    # Any answer below 500 means the server is up: MCP endpoints legitimately
    # reply 400 (no session), 401 (auth) or 406 to a bare GET.
    result = {"ok": code is not None and code < 500, "code": code, "error": error, "ms": ms, "at": time.time()}
    if config_invalid:
        result["config_invalid"] = True
    return result


def _config_hint(spec: "ServiceSpec") -> str:
    """The ``needs_config`` message for a plugin whose health check reports ``invalid_config``."""
    directory = Path(spec.dir) if spec.dir else None
    if directory and (directory / "config.example.json").is_file() and not (directory / "config.json").is_file():
        return "缺少 config.json：在插件目录里按 config.example.json 创建（插件库的包不带你的配置）"
    return "插件报告配置缺失或无效（健康检查 invalid_config）"


def child_env(spec: ServiceSpec) -> dict[str, str]:
    env = paths.clean_env()  # a frozen manager's own library path is not the plugin's
    # The manager usually runs inside its own venv; don't leak it into servers
    # that `uv run` against theirs.
    venv = env.pop("VIRTUAL_ENV", None)
    if venv:
        prefix = os.path.normcase(venv)
        env["PATH"] = os.pathsep.join(
            p for p in env.get("PATH", "").split(os.pathsep) if not os.path.normcase(p).startswith(prefix))
    env.pop("UV_RUN_RECURSION_DEPTH", None)
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    env.update(spec.resolved_env())
    return env


def _is_uv_run(argv: list[str]) -> bool:
    return len(argv) >= 2 and Path(argv[0]).stem.lower() == "uv" and argv[1] == "run"


def plugin_writable(root: Path, name: str, directory: Path) -> list[Path]:
    """The folders a plugin run as another account writes: its data and secrets, and its own ``logs`` when it runs
    from a folder of its own. Never inside the frozen program (a frozen builtin keeps its state under
    ``plugin-data``, builtins/device settings.state_root): that is /usr/lib/agent-nexus on Ubuntu, which must not
    change hands."""
    found = [root / "plugin-data" / name]
    inside = False
    if paths.is_frozen():
        try:
            directory.resolve().relative_to(paths.program_dir().resolve())
            inside = True
        except (ValueError, OSError):
            pass
    if not inside:
        found.append(directory / "logs")
    return [*found, root / "secrets" / name]


def resolve_executable(command: str, env: dict[str, str], root: Path) -> str:
    """Resolve launchers, preferring the bundled uv. Frozen: only the program's ``tools`` (a frozen runtime ships uv
    for user-installed Python plugins; a portable client's program folder is its root), never a ``tools/uv`` an
    older layout left in the root, which the desktop shell removes. From source: the root's."""
    if Path(command).name.lower() in {"uv", "uv.exe"}:
        name = "uv.exe" if os.name == "nt" else "uv"
        for tools in ([paths.program_dir() / "tools"] if paths.is_frozen() else [root / "tools"]):
            if (tools / name).is_file():
                return str(tools / name)
    return shutil.which(command, path=env.get("PATH")) or command


def stale_venv(project: Path) -> Path | None:
    """A plugin's ``.venv`` whose interpreter is gone (``pyvenv.cfg``'s ``home`` no longer exists): it named a
    Python inside a runtime that an update pruned (before uv's Python moved to ``<root>/.anx/uv-python``), or one
    the user removed. None when there is no such environment."""
    config = Path(project) / ".venv" / "pyvenv.cfg"
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip().lower() == "home":
            home = value.strip()
            return config.parent if home and not Path(home).exists() else None
    return None


def repair_stale_venv(project: Path) -> str | None:
    """Remove a :func:`stale_venv` so ``uv run`` builds the plugin's environment afresh (once, with the network
    for its Python and packages); a note for the plugin's log, or None when nothing was wrong."""
    venv = stale_venv(project)
    if venv is None:
        return None
    shutil.rmtree(venv, ignore_errors=True)
    if venv.exists():
        return f"{venv}: its Python is gone and the folder could not be removed; uv will try to rebuild it"
    return f"{venv}: its Python is gone (an update or the user removed it); removed, uv builds it again now"


def _spawn(argv: list[str], cwd: Path, env: dict[str, str], log, run_as: dict | None = None) -> subprocess.Popen:
    common = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    if os.name != "nt":
        # run_as: the 执行账户 (accounts.mcp) when the core runs as root.
        return subprocess.Popen(argv, start_new_session=True, **common, **(run_as or {}))
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    if run_as and run_as.get("session") is not None:
        # The system service: the plugin runs as the user at the screen, in their session.
        from . import winsession
        held = winjob.job() is not None
        proc = winsession.spawn(run_as["session"], argv, cwd, env, log,
                                flags | winjob.CREATE_SUSPENDED if held else flags)
        if held:
            winjob.assign(int(proc._handle))
            try:
                psutil.Process(proc.pid).resume()
            except psutil.Error:
                proc.kill()
                raise
        return proc
    holder = winspawn.holder_pid()
    if holder is not None:
        try:
            return winspawn.spawn_under(holder, argv, cwd, env if env is not None else dict(os.environ), log, flags)
        except OSError as exc:
            logging.getLogger(__name__).warning(
                "cannot start a server under the desktop shell (pid %s): %s; starting it under the manager", holder, exc)
    in_job = winjob.job() is not None
    if in_job:
        # Start suspended so nothing the server launches can escape the job
        # before the server itself is in it.
        flags |= winjob.CREATE_SUSPENDED
    try:
        # Leave whatever job launched the manager (`uv run`, a venv launcher)
        # so only the manager's own job decides the server's lifetime.
        proc = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **common)
    except OSError:
        proc = subprocess.Popen(argv, creationflags=flags, **common)
    if in_job:
        winjob.assign(int(proc._handle))  # type: ignore[attr-defined]  # Popen's process handle
        try:
            psutil.Process(proc.pid).resume()
        except psutil.Error:
            with contextlib.suppress(OSError):
                proc.kill()
            raise
    return proc


def _orphaned(pid: int) -> bool:
    """A running server whose parent chain reaches neither the desktop shell nor this manager."""
    holders = {os.getpid()}
    shell = winspawn.holder_pid()
    if shell is not None:
        holders.add(shell)
    try:
        return not holders & {parent.pid for parent in psutil.Process(pid).parents()}
    except psutil.Error:
        return False


# -- supervisor ----------------------------------------------------------------

class Services:
    """What is configured and where it logs: the half any process can read for itself. :class:`Supervisor` runs the
    services; in the core, core_process.SupervisorLink asks the one in the guard."""

    def __init__(self, root: Path):
        self.cfg = load_manager_config(root)
        self.specs: dict[str, ServiceSpec] = {}
        #: the process whose end is the end of everything here
        self.pid = os.getpid()
        #: health is looked after in the background (:meth:`Supervisor.run_background`)
        self.ticking = False

    @property
    def log_dir(self) -> Path:
        return self.cfg.state_dir / "logs"

    def stdout_log(self, name: str) -> Path:
        return self.log_dir / f"{name}.log"

    def spec(self, name: str) -> ServiceSpec:
        try:
            return self.specs[name]
        except KeyError:
            raise SupervisorError(f"unknown service: {name}") from None

    def log_sources(self, name: str) -> list[dict[str, Any]]:
        spec = self.spec(name)
        stdout = self.stdout_log(name)
        sources = [{"id": "stdout", "label": "stdout / stderr", "path": str(stdout), "exists": stdout.exists()}]
        for i, path in enumerate(spec.extra_log_files(self.cfg.root)):
            sources.append({"id": str(i), "label": spec.logs[i], "path": str(path), "exists": path.exists()})
        return sources

    def log_path(self, name: str, source: str) -> Path:
        for item in self.log_sources(name):
            if item["id"] == source:
                return Path(item["path"])
        raise SupervisorError(f"unknown log source {source!r} for {name}")

    def snapshot(self, name: str) -> dict[str, Any]:
        raise NotImplementedError

    def running(self, name: str) -> bool:
        """A process of this service, started here or adopted, is known."""
        return name in self.specs and self.snapshot(name)["pid"] is not None


class Supervisor(Services):
    def __init__(self, root: Path):
        super().__init__(root)
        self.rt: dict[str, Runtime] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_report: list[str] | None = None
        self.rescan()

    def _pidfile(self, name: str) -> Path:
        return self.cfg.state_dir / "run" / f"{name}.json"

    def rescan(self) -> None:
        cfg = load_manager_config(self.cfg.root)
        specs = discover(cfg)
        for name, spec in specs.items():
            rt = self.rt.setdefault(name, Runtime())
            if rt.pid is None and not spec.observed:
                self._adopt(name, rt)
        self.cfg, self.specs = cfg, specs

    # -- lifecycle --------------------------------------------------------------

    @staticmethod
    def _refuse_observed(spec: ServiceSpec) -> None:
        if spec.observed:
            raise SupervisorError(f"{spec.name} is observe-only: mcpm shows it but never starts or stops it")

    def start(self, name: str) -> str:
        spec, rt = self.spec(name), self.rt[name]
        self._refuse_observed(spec)
        with rt.lock:
            if self._stop.is_set():
                raise SupervisorError("manager is shutting down")
            if self._alive(rt):
                return f"{name} already running (pid {rt.pid})"
            if not spec.installed:
                raise SupervisorError(f"{name} 尚未安装：在“插件”页点“安装插件”")
            if spec.missing:
                raise SupervisorError(f"{name} 需要配置：{', '.join(spec.missing)}")
            if not spec.enabled:
                raise SupervisorError(f"{name} is disabled")
            if not spec.supported:
                raise SupervisorError(f"{name} does not run on {sys.platform} (platforms: {spec.platforms})")
            if spec.error:
                raise SupervisorError(f"{name}: {spec.error}")
            if spec.port is not None:
                busy, owner = listener_of(spec.host, spec.port)
                if busy:
                    raise SupervisorError(f"port {spec.port} is held by {describe(owner)}; restart with takeover to replace it")
            argv, cwd, env = spec.resolved_command(), spec.resolved_cwd(), child_env(spec)
            # Plugins built on mcpkit < 0.2 only know MCPM_ROOT; set both names.
            env.update(anx_env.both("ROOT", str(self.cfg.root)))
            # The device plugin asks the owner through this manager (request_user_input, design §8.12).
            env["ANX_MANAGER_URL"] = self.cfg.base_url
            for key in ("ANX_SYSTEM_SERVICE", "ANX_GUI_EXE"):  # the service's own, not its plugins'
                env.pop(key, None)
            if compat_root.needed(self.cfg.root, spec):
                # ...and only mcp-manager.json: give them the shadow root (design 4.5).
                try:
                    shadow = compat_root.ensure(self.cfg.root, self.specs.values())
                except Exception as exc:  # OSError, ValueError, mcpkit ConfigError from protect()
                    raise SupervisorError(f"{name}: cannot prepare the legacy config root: {exc}") from None
                env["MCPM_ROOT"] = str(shadow)
            repaired = repair_stale_venv(cwd) if _is_uv_run(argv) and sys.platform != "android" else None
            if repaired:
                logging.getLogger(__name__).warning("%s: %s", name, repaired)
            # 执行账户: as root, plugins run as accounts.mcp (agent_nexus/accounts.py).
            from . import accounts
            account = accounts.effective(self.cfg.root, "mcp")
            if account is not None:
                argv = accounts.direct_command(argv, cwd)
                env = account.env(env)
                if account.session is None:
                    # Linux: the account at the screen gets its display (notifications, its desktop apps).
                    from . import session_helper
                    active = session_helper.active_session()
                    if active and active["uid"] == account.uid:
                        env.update(session_helper.session_environment(active) or {})
                accounts.hand_over(account, *plugin_writable(self.cfg.root, name, Path(spec.dir)))
                accounts.traversable(self.cfg.root / "secrets")
            if sys.platform == "android":
                # No uv on Android: the app's interpreter with the plugin's preinstalled packages.
                from . import android
                argv, env = android.plugin_command(argv, cwd, env)
            exe = resolve_executable(argv[0], env, self.cfg.root)
            if not Path(exe).exists():
                raise SupervisorError(f"command not found: {argv[0]}")
            if not cwd.is_dir():
                raise SupervisorError(f"working directory not found: {cwd}")

            log_path = self.stdout_log(name)
            logs.rotate(log_path)
            with open(log_path, "ab") as log:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                log.write(f"\n===== mcpm start {stamp} :: {' '.join(argv)}  (cwd {cwd})\n".encode("utf-8"))
                log.flush()
                switch = {"run_as": account.popen_args()} if account is not None else {}
                proc = _spawn([exe, *argv[1:]], cwd, env, log, **switch)

            try:
                create_time = psutil.Process(proc.pid).create_time()
            except psutil.Error:
                create_time = None
            rt.proc, rt.pid, rt.create_time = proc, proc.pid, create_time
            rt.started_at, rt.exit_code, rt.restart_at = time.time(), None, None
            rt.want_running, rt.status, rt.message, rt.health, rt.next_probe = True, "starting", "", {}, 0.0
            rt.config_problem = ""
            write_json(self._pidfile(name), {"pid": proc.pid, "create_time": create_time,
                                             "started_at": rt.started_at, "command": argv,
                                             "fingerprint": self._fingerprint(spec)})
            return f"{name} started (pid {proc.pid})"

    def stop(self, name: str, takeover: bool = False) -> str:
        spec, rt = self.spec(name), self.rt[name]
        self._refuse_observed(spec)
        with rt.lock:
            rt.want_running, rt.restart_at = False, None
            killed: list[int] = []
            if self._alive(rt):
                killed = kill_tree(rt.pid)
            elif takeover and spec.port is not None:
                busy, owner = listener_of(spec.host, spec.port)
                if busy and owner is None:
                    raise SupervisorError(f"port {spec.port} is in use but its owner is not visible (needs admin/root)")
                if owner is not None:
                    root = launcher_root(owner, spec.dir)
                    watcher = self._watched_by(root)
                    if watcher:
                        raise SupervisorError(
                            f"port {spec.port} is held by {describe(owner)}, which the observe-only service "
                            f"{watcher} is watching; refusing to kill it")
                    killed = kill_tree(root)
            self._forget(name, rt)
            rt.status, rt.message, rt.crashes = "stopped", "", []
            if spec.port is not None:
                free = self._wait_port_free(spec)
                if free is None:
                    rt.message = f"port {spec.port} ownership unavailable after stop"
                elif not free:
                    rt.message = f"port {spec.port} still in use after stop"
            return f"{name} stopped" + (f" ({len(killed)} processes)" if killed else "")

    def restart(self, name: str, takeover: bool = False) -> str:
        return f"{self.stop(name, takeover=takeover)}; {self.start(name)}"

    def _watched_by(self, root: int) -> str | None:
        """The observe-only service whose process tree overlaps the tree rooted
        at ``root``, i.e. what a takeover of ``root`` would take down with it."""
        doomed = tree_pids(root) or {root}
        for name, rt in self.rt.items():
            spec = self.specs.get(name)
            obs = rt.observation
            if spec is None or not spec.observed or obs is None or obs.pid is None:
                continue
            if doomed & (tree_pids(obs.pid) or {obs.pid}):
                return name
        return None

    def autostart(self) -> list[str]:
        report = []
        for name, spec in self.specs.items():
            rt = self.rt[name]
            if spec.runnable and rt.proc is None and self._alive(rt) and _orphaned(rt.pid):
                # Left behind by a manager that ended abnormally: start it again
                # as our own child so the process tree stays in one piece.
                try:
                    report.append(f"{name}: restarted under this manager ({self.restart(name)})")
                except SupervisorError as exc:
                    report.append(f"{name}: {exc}")
                continue
            if not (spec.autostart and spec.runnable):
                continue
            if self._alive(rt):
                report.append(f"{name}: running (adopted pid {rt.pid})")
            else:
                try:
                    if spec.port is not None and listener_of(spec.host, spec.port)[0]:
                        report.append(f"{name}: port {spec.port} already served by another process, left alone")
                    else:
                        report.append(self.start(name))
                except SupervisorError as exc:
                    report.append(f"{name}: {exc}")
        return report

    # -- monitoring ---------------------------------------------------------------

    def run_background(self) -> None:
        self.tick()

        def loop() -> None:
            while not self._stop.wait(TICK_S):
                self.tick()

        self._thread = threading.Thread(target=loop, name="mcpm-supervisor", daemon=True)
        self._thread.start()
        self.ticking = True

    def shutdown(self) -> list[str]:
        with self._shutdown_lock:
            if self._shutdown_report is not None:
                return list(self._shutdown_report)
            self._stop.set()
            if self._thread and self._thread is not threading.current_thread():
                self._thread.join(timeout=5)
            # Never take over an unrelated port listener or an observe-only
            # browser. Ownership comes from our pid/create-time records.
            names = [name for name, rt in list(self.rt.items()) if rt.pid is not None
                     and not (self.specs.get(name) and self.specs[name].observed)]
            def stop_owned(name: str) -> str:
                try:
                    if name in self.specs:
                        return self.stop(name)
                    rt = self.rt[name]
                    with rt.lock:
                        rt.want_running, rt.restart_at = False, None
                        if self._alive(rt):
                            kill_tree(rt.pid)
                        self._forget(name, rt)
                    return f"{name} stopped"
                except Exception as exc:
                    return f"{name}: shutdown failed ({exc})"
            with ThreadPoolExecutor(max_workers=max(1, min(8, len(names)))) as pool:
                self._shutdown_report = list(pool.map(stop_owned, names))
            return list(self._shutdown_report)

    def tick(self) -> None:
        now = time.time()
        specs = list(self.specs.items())
        lookup = listener_of
        ancestry = None
        if sys.platform == "win32":
            ancestry = ListenerAncestry()
            ports = {spec.port for _,spec in specs if spec.port is not None and not spec.observed}
            data = error = None

            def lookup(_host,port):
                nonlocal data,error
                if data is None and error is None:
                    try:
                        data = _windows_listeners(ports)
                    except SupervisorError as exc:
                        error = exc
                if error is not None:
                    raise error
                return _windows_owner(data,port)
        for name, spec in specs:
            if self._stop.is_set():
                return
            rt = self.rt.setdefault(name, Runtime())
            if not rt.lock.acquire(blocking=False):
                continue  # a start/stop is in flight
            try:
                self._refresh(name, spec, rt, now, lookup, ancestry)
            except Exception as exc:  # one broken service must not stop the loop
                rt.message = f"refresh failed: {exc}"
            finally:
                rt.lock.release()
        for name, rt in list(self.rt.items()):
            if self._stop.is_set():
                return
            if rt.restart_at is not None and now >= rt.restart_at:
                rt.restart_at = None
                try:
                    self.start(name)
                except ListenerTableUnavailable as exc:
                    with rt.lock:
                        if rt.want_running and not self._stop.is_set() and rt.restart_at is None:
                            rt.restart_at = time.time() + TICK_S
                            rt.status = "crashed"
                            rt.message = f"auto-restart deferred: {exc}"
                except SupervisorError as exc:
                    rt.status, rt.message = "crashed", f"auto-restart failed: {exc}"

    def _refresh(self, name: str, spec: ServiceSpec, rt: Runtime, now: float, lookup=None, ancestry=None) -> None:
        if spec.observed:
            self._observe(name, spec, rt, now)
            return
        rt.listener_pid = None
        if lookup is None:
            lookup = listener_of
        busy, owner = lookup(spec.host, spec.port) if spec.port is not None else (False, None)
        rt.listener_pid = owner

        if self._alive(rt):
            if ancestry is not None and busy:
                try:
                    ours = ancestry.owns(rt.pid, rt.create_time, owner)
                except AncestryUnavailable as exc:
                    rt.listener_pid = None
                    rt.status, rt.message = "unhealthy", f"listener ownership unverified: {exc}"
                    return
            else:
                ours = busy and (owner is None or owner in tree_pids(rt.pid))
            if spec.port is None or ours:
                self._probe(spec, rt, now)
                ok = not rt.health or rt.health.get("ok")
                rt.status = "running" if ok else "needs_config" if rt.health.get("config_invalid") else "unhealthy"
                rt.message = "" if ok else _config_hint(spec) if rt.health.get("config_invalid") \
                    else f"health check: {rt.health.get('code') or rt.health.get('error')}"
            elif busy:
                rt.status, rt.message = "conflict", f"port {spec.port} is held by {describe(owner)}"
            else:
                waited = now - (rt.started_at or now)
                rt.status = "starting" if waited < START_GRACE_S else "unhealthy"
                rt.message = "" if waited < START_GRACE_S else f"not listening on {spec.port} after {int(waited)}s"
            return

        if rt.pid is not None:  # ours, and gone
            code, wanted = rt.exit_code, rt.want_running
            self._forget(name, rt)
            if not wanted:
                rt.status, rt.message = "stopped", ""
                return
            self._record_exit(name, code)
            problem = self._config_problem(name) if code == CONFIG_EXIT_CODE else None
            if problem:
                # mcpkit refused its settings or a secret (design §6.7): restarting cannot help.
                rt.status, rt.message, rt.want_running, rt.config_problem = "needs_config", problem, False, problem
                return
            rt.crashes = [t for t in rt.crashes if now - t < CRASH_WINDOW_S] + [now]
            rt.status = "crashed"
            rt.message = f"exited with code {code}" if code is not None else "process exited"
            if spec.autorestart and len(rt.crashes) < CRASH_LIMIT:
                delay = min(2 ** len(rt.crashes), 30)
                rt.restart_at = now + delay
                rt.message += f"; restarting in {delay}s"
            elif spec.autorestart:
                rt.message += f"; gave up after {CRASH_LIMIT} crashes in {int(CRASH_WINDOW_S)}s"
            return

        if busy:
            self._probe(spec, rt, now)
            rt.status, rt.message = "external", f"port {spec.port} served by {describe(owner)}, not started by mcpm"
        elif not spec.installed:
            rt.status, rt.message = "not_installed", ""
        elif rt.status == "crashed" or rt.restart_at is not None:
            pass
        elif not spec.enabled:
            rt.status, rt.message = "disabled", ""
        elif spec.missing:
            rt.status, rt.message = "needs_config", "缺少：" + "、".join(spec.missing)
        elif rt.config_problem:
            rt.status, rt.message = "needs_config", rt.config_problem
        elif not spec.supported:
            rt.status, rt.message = "unsupported", f"platforms: {', '.join(spec.platforms)}"
        elif spec.error:
            rt.status, rt.message = "invalid", spec.error
        else:
            rt.status, rt.message, rt.health = "stopped", "", {}

    def _observe(self, name: str, spec: ServiceSpec, rt: Runtime, now: float) -> None:
        rt.pid = rt.proc = rt.listener_pid = None
        if not spec.enabled:
            rt.status, rt.message, rt.observation, rt.observed_key = "disabled", "", None, None
            return
        if not spec.supported:
            rt.status, rt.message = "unsupported", f"platforms: {', '.join(spec.platforms)}"
            return
        if spec.error:
            rt.status, rt.message = "invalid", spec.error
            return
        if rt.observation is not None and now < rt.next_probe:
            return
        rt.next_probe = now + spec.health_interval  # schedule first, as in _probe
        try:
            obs = observers.observe(spec.observe)
        except Exception as exc:  # a detector bug must not take the loop down
            obs = observers.Observation(observers.DEGRADED, f"detector failed: {exc}")
        rt.observation = obs
        rt.status, rt.message = OBSERVED_STATUS.get(obs.state, "unhealthy"), obs.message
        if obs.signature() != rt.observed_key:
            rt.observed_key = obs.signature()
            self._log_observation(name, obs)

    def _log_observation(self, name: str, obs: observers.Observation) -> None:
        """One line per change, so the log tab reads as the thing's history."""
        path = self.stdout_log(name)
        logs.rotate(path)
        facts = "; ".join(f"{k}: {v}" for k, v in obs.facts)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  [{obs.state}] {obs.message or 'ok'}  |  {facts}\n"
        with contextlib.suppress(OSError), open(path, "a", encoding="utf-8") as fh:
            fh.write(line)

    def _probe(self, spec: ServiceSpec, rt: Runtime, now: float) -> None:
        if spec.health_path and spec.port is not None and now >= rt.next_probe:
            # Schedule first: if the probe ever raises, the next tick must not
            # retry immediately and hammer a server that logs every request.
            rt.next_probe = now + spec.health_interval
            rt.health = probe_http(spec.host, spec.port, spec.health_path)

    def _alive(self, rt: Runtime) -> bool:
        if rt.pid is None:
            return False
        if rt.proc is not None:
            code = rt.proc.poll()
            if code is None:
                return True
            rt.exit_code = code
            return False
        try:
            proc = psutil.Process(rt.pid)
            born = proc.create_time()
            if sys.platform == "win32":
                same = rt.create_time is not None and born == rt.create_time
            else:
                same = rt.create_time is None or abs(born - rt.create_time) < 1.0
            if not same or not proc.is_running():
                return False
            # psutil on Windows reports only running/stopped. Its suspended
            # check scans the system process/thread table while holding the GIL.
            # The creation-time and process-instance checks above still apply.
            return sys.platform == "win32" or proc.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False

    def _adopt(self, name: str, rt: Runtime) -> None:
        path = self._pidfile(name)
        if not path.exists():
            return
        try:
            info = read_json(path)
            proc = psutil.Process(int(info["pid"]))
            born, saved = proc.create_time(), float(info["create_time"])
            match = born == saved if sys.platform == "win32" else abs(born - saved) < 1.0
            if match:
                rt.pid, rt.create_time = proc.pid, born
                rt.started_at = float(info.get("started_at") or rt.create_time)
                rt.want_running, rt.status = True, "starting"
                return
        except (OSError, ValueError, KeyError, TypeError, psutil.Error):
            pass
        with contextlib.suppress(OSError):
            path.unlink()

    def _forget(self, name: str, rt: Runtime) -> None:
        rt.pid = rt.proc = rt.create_time = rt.started_at = rt.listener_pid = None
        with contextlib.suppress(OSError):
            self._pidfile(name).unlink()

    def _wait_port_free(self, spec: ServiceSpec) -> bool | None:
        deadline = time.monotonic() + STOP_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                if not listener_of(spec.host, spec.port)[0]:
                    return True
            except SupervisorError:
                return None
            time.sleep(0.25)
        return False

    # -- views --------------------------------------------------------------------

    def _config_problem(self, name: str) -> str | None:
        """The ``mcpkit: ...`` line a plugin printed before exiting with code 2, if any."""
        try:
            text, _ = logs.tail(self.stdout_log(name), 40)
        except OSError:
            return None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("mcpkit:") and "warning:" not in line:
                return line.removeprefix("mcpkit:").strip()[:500]
            if line.startswith(("mcpkit.config.ConfigError:", "ConfigError:")):
                return line.split(":", 1)[1].strip()[:500]
        return None

    def _record_exit(self, name: str, code: int | None) -> None:
        """Unexpected exits leave no trace of their own; the exit code says how it ended."""
        described = describe_exit(code)
        log.warning("%s exited unexpectedly (%s)", name, described)
        with contextlib.suppress(OSError):
            with open(self.stdout_log(name), "ab") as out:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                out.write(f"\n===== mcpm exit {stamp} :: {described}\n".encode("utf-8"))

    @staticmethod
    def _fingerprint(spec: ServiceSpec) -> str:
        """Everything a restart would change: command, working dir, injected env."""
        import hashlib
        import json

        blob = json.dumps([spec.resolved_command(), str(spec.resolved_cwd()), spec.resolved_env()], sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def _pending_restart(self, name: str, spec: ServiceSpec, rt: Runtime) -> bool:
        if rt.pid is None:
            return False
        try:
            recorded = read_json(self._pidfile(name)).get("fingerprint")
        except (OSError, ValueError):
            return False
        return bool(recorded) and recorded != self._fingerprint(spec)

    def snapshot(self, name: str) -> dict[str, Any]:
        spec = self.spec(name)
        rt = self.rt.get(name) or Runtime()
        running = rt.pid is not None and rt.started_at is not None
        obs = rt.observation if spec.observed else None
        port, uptime = spec.port, int(time.time() - rt.started_at) if running else None
        if spec.observed:
            port = obs.port if obs else None
            seen = obs is not None and obs.state != observers.ABSENT and obs.started_at
            uptime = int(time.time() - obs.started_at) if seen else None
        return {
            "name": name,
            "description": spec.description,
            "status": rt.status,
            "pending_restart": self._pending_restart(name, spec, rt),
            "message": rt.message,
            "pid": rt.pid,
            "listener_pid": rt.listener_pid,
            "host": spec.host,
            "port": port,
            "uptime_s": uptime,
            "kind": spec.kind,
            "observe": spec.observe,
            "observed_pid": obs.pid if obs else None,
            "facts": [list(fact) for fact in obs.facts] if obs else [],
            "exit_code": rt.exit_code,
            "crashes": len(rt.crashes),
            "health": rt.health,
            "health_path": spec.health_path,
            "health_interval": spec.health_interval,
            "autostart": spec.autostart,
            "autorestart": spec.autorestart,
            "enabled": spec.enabled,
            "installed": spec.installed,
            "version": spec.version,
            "missing": list(spec.missing),
            "supported": spec.supported,
            "platforms": spec.platforms,
            "source": spec.source,
            "error": spec.error,
            "dir": str(spec.dir),
            "cwd": str(spec.resolved_cwd()),
            "command": spec.resolved_command(),
            "env_keys": sorted(spec.env),  # values may be secrets
            "logs": self.log_sources(name),
            **self._icon_fields(name, spec),
        }

    @staticmethod
    def _icon_fields(name: str, spec: ServiceSpec) -> dict[str, Any]:
        from urllib.parse import quote

        path, problem = spec.icon_file()
        if path is None:
            return {"icon_url": None, "icon_error": problem}
        try:
            version = int(path.stat().st_mtime)  # busts the browser cache when the file is replaced
        except OSError:
            return {"icon_url": None, "icon_error": ""}
        return {"icon_url": f"/api/services/{quote(name, safe='')}/icon?v={version}", "icon_error": ""}

    def snapshots(self) -> list[dict[str, Any]]:
        return [self.snapshot(name) for name in sorted(self.specs)]
