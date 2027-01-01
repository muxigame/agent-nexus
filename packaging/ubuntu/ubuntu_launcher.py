"""Ubuntu launcher: the GTK desktop shell, or headless commands on a server.

The desktop shell uses distro GTK/WebKit (Recommends of the package) on the
distro's python3, standard library and gi only; the manager is the frozen
program the package installs beside this file (core/anx, builtins/, tools/ under
/usr/lib/agent-nexus): no source, no environment to build, no uv sync, and no
display needed. This launcher only starts it with ``--root``. Without a display (or without python3-gi) ``agent-nexus`` prints the
headless commands instead of failing:

    agent-nexus join <invite>          join a gateway with an invite code
    agent-nexus service enable         run as a systemd user service, at boot
    agent-nexus service status|logs|disable
    agent-nexus term [device]          remote terminal on another device of the gateway
    agent-nexus anx <args>             any `anx` command (status, leave, plugin...)
    agent-nexus anx exec <device> -- <command>   run a command on another device (also devices, wait, kill, cp)
    agent-nexus --serve                run the manager in the foreground

System mode (a package with systemd): like Clash's service and its window, the core -- the
gateway link, updates, P2P, every plugin -- is the root system service ``agent-nexus.service``
with its root in /var/lib/agent-nexus; what people see is user-level: this GTK window, and the
session helper (``agent-nexus session``, XDG autostart) that shares the logged-in desktop for
remote control. The package's postinst runs ``--setup-system``, which moves an existing per-user
root there once and retires the old user unit. Plugins and remote terminals then run as the
执行账户 (``accounts`` in agent-nexus.json, agent_nexus/accounts.py), not as root.
"""
import argparse
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
#: System mode: the core as a root system service (see the module docstring).
SYSTEM_ROOT = Path(os.environ.get("ANX_SYSTEM_ROOT") or "/var/lib/agent-nexus")
SYSTEM_UNIT_FILE = Path(os.environ.get("ANX_SYSTEM_UNIT_FILE") or "/usr/lib/systemd/system/agent-nexus.service")
SYSTEM_MARKER = ".system"
#: The frozen program the package installs beside this launcher (scripts/build_ubuntu.py): core/anx and its
#: _internal, builtins/<name>/bin/anx-<name>, tools/. The launcher only starts it; it never copies or builds one.
CORE = HERE / "core" / "anx"
TOOLS = HERE / "tools"
#: A new root's first configuration (never agent-nexus.json here: that would make the program folder a data root).
DEFAULT_CONFIG = HERE / "default-config.json"
VERSION_FILE = HERE / "VERSION"
CONFIG_NAMES = ("agent-nexus.json", "mcp-manager.json")
UNIT = "agent-nexus.service"
APPLICATION_ID = "io.github.muxigame.agentnexus.ubuntu"
INDICATOR_ID = "agent-nexus"


def _resolve_root():
    """ANX_ROOT, else the legacy MCPM_ROOT, else $XDG_DATA_HOME/agent-nexus.

    The legacy ``roc-mcp-manager/client`` root is never written: it stays the
    rollback target, and copying it over is the job of ``anx migrate``.
    """
    explicit = os.environ.get("ANX_ROOT") or os.environ.get("MCPM_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    if system_mode():
        return SYSTEM_ROOT
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    return (data / "agent-nexus").expanduser().resolve()


def system_mode():
    """The package's system service is installed and set up (``--setup-system`` ran)."""
    return SYSTEM_UNIT_FILE.is_file() and (SYSTEM_ROOT / SYSTEM_MARKER).is_file()


def system_superseded():
    """The package's system service replaces per-user units here (set up or about to be).

    Not tied to the setup marker: the old user unit can be restarted (by the old version's own
    updater) between ``--setup-system`` stopping it and the marker being written."""
    return (SYSTEM_UNIT_FILE.is_file() and Path(os.environ.get("ANX_SYSTEMD_DIR") or "/run/systemd/system").is_dir()
            and not os.environ.get("ANX_NO_SYSTEM_SETUP"))


def _is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _is_system_root(root):
    return Path(root).resolve() == SYSTEM_ROOT.resolve()


def _legacy_root_path(root):
    """``~/.local/share/agent-nexus``: a per-user root from before the system service."""
    root = Path(root)
    return root.name == "agent-nexus" and root.parent.name == "share" and root.parent.parent.name == ".local"


def _has_config(directory):
    return any((directory / name).is_file() for name in CONFIG_NAMES)


def config_path():
    for name in CONFIG_NAMES:
        if (ROOT / name).is_file():
            return ROOT / name
    return ROOT / CONFIG_NAMES[0]


ROOT = _resolve_root()
STARTUP_LOG = ROOT / ".anx/logs/startup.log"
LOG = logging.getLogger(__name__)


def _walk(top):
    """Every path under ``top``; symlinks are yielded, never followed."""
    for directory, directories, files in os.walk(top):
        base = Path(directory)
        for name in sorted(directories) + sorted(files):
            yield base / name


def _remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


#: What the package's versions before the frozen program copied into the data root (the program's source, the
#: environment uv built for it, uv with its CPython and cache, the copy's markers and launchers). The first start of a
#: frozen version removes exactly these, plus the files the copy's own SHA256.json listed; nothing else in the root.
FLAT_COPY = ("agent_nexus", "mcpm", ".venv", "builtins", "tools/uv", "tools/python", "tools/uv-cache",
             "pyproject.toml", "uv.lock", "SHA256.json", ".installed-version", ".bundled-version", "anx.ps1", "anx.sh")
#: The user's state: never removed, whatever an old manifest names.
KEPT = (*CONFIG_NAMES, "secrets", "plugins", "plugin-data", ".anx", "wheels", ".private", SYSTEM_MARKER,
        "migrated-from")
#: Only a root holding one of these carries an old program copy: the markers the copying launcher always wrote. Not
#: the program's own files: a development checkout (``ANX_ROOT`` pointing at it) has those, and is never touched.
FLAT_MARKERS = (".installed-version", ".bundled-version")


def _contained(root, name):
    """``root/name`` for a relative ``name`` that stays inside ``root`` through real folders and is not the user's
    state (:data:`KEPT`), else None."""
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        return None
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] in KEPT:
        return None
    path = Path(root)
    for part in parts[:-1]:
        path = path / part
        if path.is_symlink() or not path.is_dir():
            return None  # a link out of the root, or nothing there
    return path / parts[-1]


def core_running(root):
    """A manager answers on this root's port for this root (an old core still running from its copy)."""
    try:
        info = api("/api/ping")
        return Path(info.get("root", "")).resolve() == Path(root).resolve()
    except Exception:
        return False


def retire_flat_copy(root, running=None):
    """Remove an earlier version's program copy from ``root`` (:data:`FLAT_COPY`), keeping the configuration,
    secrets, plugins, plugin data, ``.anx`` and wheels. Not while a core still runs from it (``running``, default
    :func:`core_running`): the next start does it. Returns the removed names."""
    root = Path(root)
    if not any((root / marker).is_file() for marker in FLAT_MARKERS) or (root / ".git").exists():
        return []  # no copy the package made; a git checkout is someone's source, never removed
    if core_running(root) if running is None else running:
        return []
    listed = []
    try:
        manifest = json.loads((root / "SHA256.json").read_text(encoding="utf-8"))
        listed = [name for name in manifest if isinstance(name, str)] if isinstance(manifest, dict) else []
    except (OSError, ValueError):
        pass
    removed = []
    # a builtin's own state (the device plugin's watchers and audit log) lived in its folder of the copy; the frozen
    # plugin keeps it under plugin-data/<name> (builtins/device settings.state_root)
    builtins = _contained(root, "builtins")
    if builtins is not None and builtins.is_dir() and not builtins.is_symlink():
        for state in sorted(builtins.glob("*/logs")):
            if not state.is_dir() or state.is_symlink():
                continue
            target = root / "plugin-data" / state.parent.name / "logs"
            if target.exists() or target.is_symlink():
                # the frozen plugin already started (a retire put off while the old core ran): the old state is set
                # aside beside it, never removed with the copy
                stamp = time.strftime("%Y%m%d-%H%M%S")
                target = target.with_name(f"logs.migrated-{stamp}")
                n = 1
                while target.exists() or target.is_symlink():
                    n += 1
                    target = target.with_name(f"logs.migrated-{stamp}-{n}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(state), str(target))
    for name in [*listed, *FLAT_COPY]:
        path = _contained(root, name)
        if path is not None and (path.is_symlink() or path.exists()):
            _remove(path)
            removed.append(name)
    # the folders the listed files leave empty (config/, schemas/, third_party/...), deepest first, then tools/
    folders = {"/".join(name.split("/")[:depth]) for name in listed if isinstance(name, str)
               for depth in range(1, name.count("/") + 1)} | {"tools"}
    for name in sorted(folders, key=lambda item: item.count("/"), reverse=True):
        path = _contained(root, name)
        if path is not None and path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    return removed


def current_core_running():
    """This package's own program answers for this root (not an older version: :func:`stale_core`)."""
    try:
        info = api("/api/ping")
    except Exception:
        return False
    return Path(info.get("root", "")).resolve() == ROOT.resolve() and not stale_core(info)


def installed_version():
    """The version of the program this launcher came with (scripts/build_ubuntu.py writes VERSION)."""
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def stale_core(info):
    """A manager that answers for this root but is not this package's program: an older version (from source, or
    another frozen version) still running after an upgrade."""
    if not info.get("frozen"):
        return True
    ours, theirs = installed_version(), info.get("anx") or info.get("mcpm")
    return bool(ours and theirs and theirs != ours)


def stop_core(timeout=60):
    """Stop the manager answering for this root: its user unit when that is how it runs, else through its API.
    Returns once nothing answers (or ``timeout``)."""
    subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(urllib.request.Request(base_url() + "/api/manager/shutdown", data=b"", method="POST",
                                           headers={"X-ANX": "1", "X-MCPM": "1"}), timeout=5).read()
    except Exception:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and core_running(ROOT):
        time.sleep(1)


def _install_private():
    """A private package's enrollment (``.private/``) into the root: owner-only, as the core expects it."""
    source = HERE / ".private"
    if not source.is_dir():
        return
    target = ROOT / ".private"
    target.mkdir(mode=0o700, exist_ok=True)
    target.chmod(0o700)
    for path in sorted(source.iterdir()):
        if not path.is_file() or path.is_symlink():
            continue
        destination = target / path.name
        data = path.read_bytes()
        if destination.is_file() and not destination.is_symlink() and destination.read_bytes() == data:
            continue
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_bytes(data)
        temporary.chmod(0o600)
        temporary.replace(destination)


def prepare():
    """Make the root ready for the installed program: its folder, a first configuration, a private package's
    enrollment, and an earlier version's program copy gone (:func:`retire_flat_copy`). Nothing is copied, built or
    synced: the frozen program runs where the package put it."""
    if _is_system_root(ROOT) and not _is_root():
        return  # the system service keeps its root itself; nothing to write as a user
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _is_system_root(ROOT):
        # Readable by the accounts it runs things as (plugins, the session helper); what is
        # private stays private: secrets/ (owner-only, or traverse-only, see accounts.py), .anx/.
        ROOT.chmod(0o755)
        for private in ("secrets", ".anx", ".private"):
            if (ROOT / private).is_dir() and (ROOT / private).stat().st_mode & 0o077 not in (0, 0o011):
                (ROOT / private).chmod(0o700)
    retire_flat_copy(ROOT)
    if not _has_config(ROOT) and DEFAULT_CONFIG.is_file():
        target = ROOT / CONFIG_NAMES[0]
        temporary = target.with_name(target.name + ".tmp")
        shutil.copyfile(DEFAULT_CONFIG, temporary)
        temporary.chmod(0o644)
        temporary.replace(target)
    _install_private()


def core():
    """The frozen ``anx`` the package installed (HeadlessError when it is missing)."""
    if not CORE.is_file():
        raise HeadlessError("找不到程序 %s：请重新安装 agent-nexus 软件包" % CORE)
    return str(CORE)


def menu_signature(services, system):
    """What the tray menu shows, as a comparable value: the menu is rebuilt only when this changes."""
    return (bool(system), tuple((str(s.get("name")), str(s.get("status")), str(s.get("kind")), bool(s.get("supported")))
                                for s in services or ()))


def base_url():
    config = json.loads(config_path().read_text(encoding="utf-8-sig"))
    port = config.get("manager", {}).get("port", 8399)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("管理器端口必须在 1–65535 之间")
    return "http://127.0.0.1:%s" % port


def api(path, method="GET"):
    request = urllib.request.Request(base_url() + path, data=b"" if method == "POST" else None,
                                     headers={"X-ANX": "1", "X-MCPM": "1"}, method=method)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=2) as response:
        return json.load(response)


def serve():
    if system_superseded() and not _is_system_root(ROOT) and _legacy_root_path(ROOT):
        # The old per-user unit after the move to the system service: step aside for good.
        print("agent-nexus: this user service was replaced by the system service agent-nexus.service; "
              "disabling it", file=sys.stderr)
        subprocess.run(["systemctl", "--user", "disable", UNIT], capture_output=True)
        return 0
    if _is_system_root(ROOT) and _is_root() and system_mode():
        # Whatever per-user manager came back since the setup would hold the port: retire it again.
        for legacy_root, owner in _legacy_roots():
            try:
                _retire_legacy(legacy_root, owner)
            except Exception as exc:
                print("agent-nexus: could not retire %s: %s" % (legacy_root, exc), file=sys.stderr)
    prepare()
    program = core()
    os.environ["ANX_ROOT"] = str(ROOT)
    os.environ.pop("MCPM_ROOT", None)
    # The bundled tools (rg, the P2P agent, uv for user-installed plugins) for what the core and its plugins run.
    os.environ["PATH"] = str(TOOLS) + os.pathsep + os.environ.get("PATH", "")
    os.chdir(ROOT)
    if "1" in (os.environ.get("ANX_LOG_STDIO"), os.environ.get("MCPM_LOG_STDIO")):
        log = STARTUP_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab", buffering=0) as output:
            os.dup2(output.fileno(), 1)
            os.dup2(output.fileno(), 2)
    os.execv(program, [program, "--root", str(ROOT), "serve"])


def unit_path():
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "systemd/user" / UNIT


def install_unit():
    """Write the user unit and start it (the desktop shell; ``service enable`` also enables it)."""
    directory = unit_path().parent
    directory.mkdir(parents=True, exist_ok=True)
    log = STARTUP_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    unit = """[Unit]
Description=Agent Nexus manager and owned MCP plugins
After=network-online.target
[Service]
Type=simple
ExecStart=/usr/bin/python3 %s --serve
Environment=%s
Environment=ANX_LOG_STDIO=1
StandardOutput=journal
StandardError=journal
KillMode=mixed
TimeoutStopSec=30
Restart=on-failure
RestartSec=10
[Install]
WantedBy=default.target
""" % (json.dumps(str(HERE / "ubuntu_launcher.py")), json.dumps("ANX_ROOT=" + str(ROOT)))
    (directory / UNIT).write_text(unit)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    subprocess.run(["systemctl", "--user", "start", UNIT], check=True, capture_output=True)


# -- headless (servers without a desktop) -----------------------------------------------

HEADLESS_HELP = """Agent Nexus（无桌面模式）

  agent-nexus join <邀请码>        用邀请码加入网关
  agent-nexus service enable       作为 systemd 用户服务运行（开机自启，退出登录后继续运行）
  agent-nexus service status       服务状态和云端连接
  agent-nexus service logs [-f]    最近的日志（-f 持续输出）
  agent-nexus service restart      重启服务
  agent-nexus service disable      停止并取消自启
  agent-nexus term [设备]          打开网关里另一台设备的远程终端（--list 列出设备，--shells 列出 shell 和命令行工具）
  agent-nexus anx <参数>           其他 anx 命令，例如 anx status、anx leave、anx plugin list
  agent-nexus anx exec <设备> -- <命令>   在另一台设备上运行命令（另有 anx devices / wait / kill / cp）
  agent-nexus --serve              在前台运行管理器（调试用）

本机控制台在 http://127.0.0.1:8399 ；在自己电脑上执行
  ssh -L 8399:127.0.0.1:8399 <用户>@<服务器>
后即可在浏览器打开。
"""


SYSTEM_HELP = """Agent Nexus（系统服务模式：核心以 root 运行在 agent-nexus.service，根目录 /var/lib/agent-nexus）

  sudo agent-nexus join <邀请码>        用邀请码加入网关（加入后自动重启核心服务）
  agent-nexus service status            服务状态和云端连接
  agent-nexus service logs [-f]         最近的日志（-f 持续输出）
  sudo agent-nexus service restart      重启服务
  sudo agent-nexus service disable      停止并取消自启
  sudo agent-nexus term [设备]          打开网关里另一台设备的远程终端
  sudo agent-nexus anx <参数>           其他 anx 命令，例如 anx status、anx leave、anx plugin list
  agent-nexus anx exec <设备> -- <命令>  在另一台设备上运行命令，不需要 sudo（另有 anx devices / wait / kill / cp）

插件和远程终端以“执行账户”运行（控制台 设置 → 执行账户）。
本机控制台在 http://127.0.0.1:8399 ；在自己电脑上执行
  ssh -L 8399:127.0.0.1:8399 <用户>@<服务器>
后即可在浏览器打开。
"""


class HeadlessError(Exception):
    pass


def _user():
    import getpass
    return os.environ.get("USER") or getpass.getuser()


def _systemctl(*args, check=True):
    scope = [] if system_mode() else ["--user"]
    try:
        result = subprocess.run(["systemctl", *scope, *args], capture_output=True, text=True)
    except FileNotFoundError:
        raise HeadlessError("找不到 systemctl：这台机器没有 systemd，请用 agent-nexus --serve 在前台运行") from None
    if check and result.returncode and not scope:
        raise HeadlessError("systemctl %s 失败：%s" % (" ".join(args), (result.stderr or result.stdout or "").strip()))
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        if "bus" in detail.lower() or "XDG_RUNTIME_DIR" in detail:
            raise HeadlessError("无法连接 systemd 用户实例（%s）。请用 SSH 直接登录这个用户再运行，"
                                "不要通过 su/sudo 切换用户；或先执行 sudo loginctl enable-linger %s"
                                % (detail.splitlines()[-1] if detail else "no bus", _user()))
        raise HeadlessError("systemctl --user %s 失败：%s" % (" ".join(args), detail))
    return result


def enable_linger():
    """Keep the user's services running without a login session (servers, after SSH logout)."""
    user = _user()
    try:
        state = subprocess.run(["loginctl", "show-user", user, "--property=Linger", "--value"],
                               capture_output=True, text=True)
        if state.stdout.strip() == "yes":
            return True
        return subprocess.run(["loginctl", "enable-linger", user], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


def wait_ready(timeout=300):
    """Wait for the manager the unit started."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if api("/api/ping"):
                print("管理器已就绪：%s" % base_url())
                return 0
        except Exception:
            pass
        if _systemctl("is-active", UNIT, check=False).stdout.strip() == "failed":
            break
        time.sleep(1)
    raise HeadlessError("管理器没有启动；查看日志：agent-nexus service logs")


def as_root(argv):
    """System mode: the core's files belong to root; run this command again with sudo."""
    if not system_mode() or _is_root():
        return
    if not shutil.which("sudo"):
        raise HeadlessError("这个命令需要 root：请用 root 运行 agent-nexus %s" % " ".join(argv))
    os.execvp("sudo", ["sudo", "/usr/bin/python3", str(HERE / "ubuntu_launcher.py"), *argv])


def service(action, options=()):
    if system_mode():
        return system_service(action, options)
    if action == "enable":
        prepare()
        install_unit()
        _systemctl("enable", UNIT)
        lingering = enable_linger()
        print("已启用 %s：开机自启，现在正在运行。" % UNIT)
        if not lingering:
            print("注意：没能开启 linger，退出 SSH 后服务会停止。请执行：sudo loginctl enable-linger %s" % _user())
        return wait_ready()
    if action == "restart":
        _systemctl("restart", UNIT)
        return wait_ready()
    if action == "disable":
        _systemctl("disable", "--now", UNIT, check=False)
        print("已停止并取消自启：%s" % UNIT)
        return 0
    if action == "status":
        active = _systemctl("is-active", UNIT, check=False).stdout.strip() or "unknown"
        enabled = _systemctl("is-enabled", UNIT, check=False).stdout.strip() or "not-found"
        print("服务：%s（%s）" % (active, enabled))
        try:
            info = api("/api/cloud")
        except Exception:
            print("管理器：未运行")
            return 0 if active == "active" else 3
        print("管理器：运行中 %s" % base_url())
        hub = info.get("hub")
        print("网关：%s%s" % (info.get("state"), "（%s）" % hub if hub else ""))
        return 0
    if action == "logs":
        command = ["journalctl", "--user", "-u", UNIT, "-n", "200", "--no-pager"]
        if "-f" in options:
            command.append("-f")
        return subprocess.call(command)
    raise HeadlessError("未知的 service 操作：%s（enable / restart / disable / status / logs）" % action)


def system_service(action, options=()):
    """``agent-nexus service ...`` against the system service (system mode)."""
    if action in ("enable", "restart"):
        _systemctl("enable", UNIT)
        _systemctl("restart", UNIT)
        print("系统服务 %s 已启用并正在运行（开机自启，不依赖任何人登录）。" % UNIT)
        return wait_ready()
    if action == "disable":
        _systemctl("disable", "--now", UNIT, check=False)
        print("已停止并取消自启：%s（再次启用：sudo agent-nexus service enable）" % UNIT)
        return 0
    if action == "status":
        active = _systemctl("is-active", UNIT, check=False).stdout.strip() or "unknown"
        enabled = _systemctl("is-enabled", UNIT, check=False).stdout.strip() or "not-found"
        print("系统服务：%s（%s）· 根目录 %s" % (active, enabled, ROOT))
        try:
            info = api("/api/cloud")
        except Exception:
            print("管理器：未运行")
            return 0 if active == "active" else 3
        print("管理器：运行中 %s" % base_url())
        hub = info.get("hub")
        print("网关：%s%s" % (info.get("state"), "（%s）" % hub if hub else ""))
        return 0
    if action == "logs":
        command = ["journalctl", "-u", UNIT, "-n", "200", "--no-pager"]
        if "-f" in options:
            command.append("-f")
        return subprocess.call(command)
    raise HeadlessError("未知的 service 操作：%s（enable / restart / disable / status / logs）" % action)


# -- system mode: the session helper and the one-time setup ----------------------------------

def session():
    """``agent-nexus session``: the desktop session's helper (XDG autostart; system mode only)."""
    if not system_mode():
        return 0  # a per-user manager shares its own display itself
    if _is_root():
        raise HeadlessError("agent-nexus session 在桌面会话里以登录用户运行，不要用 root")
    program = core()
    env = {key: value for key, value in os.environ.items() if key not in ("VIRTUAL_ENV", "MCPM_ROOT", "PYTHONHOME")}
    env.update(ANX_ROOT=str(ROOT))
    os.chdir(ROOT)
    os.execve(program, [program, "session-helper"], env)


def _wait_dpkg(timeout=900):
    """postinst runs us while dpkg still holds its lock: wait for the whole apt run to end."""
    import fcntl
    deadline = time.monotonic() + timeout
    for name in ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock"):
        while time.monotonic() < deadline:
            try:
                fd = os.open(name, os.O_RDWR)
            except OSError:
                break
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.lockf(fd, fcntl.LOCK_UN)
                break
            except OSError:
                time.sleep(1)
            finally:
                os.close(fd)


def _legacy_roots():
    """(root, owner) of every per-user root on this machine, root's own included."""
    import pwd
    found, seen = [], set()
    for entry in pwd.getpwall():
        candidate = Path(entry.pw_dir or "/nonexistent") / ".local/share/agent-nexus"
        try:
            if candidate in seen or not _has_config(candidate):
                continue
            seen.add(candidate)
            owner = pwd.getpwuid(candidate.stat().st_uid).pw_name
        except (OSError, KeyError):
            continue
        found.append((candidate, owner))
    return found


def _joined(root):
    return (root / "secrets/cloud/device-token").is_file()


def _pick_legacy(roots, install_user):
    """The root to move: the installing user's, else a joined one, else the newest."""
    def config_time(item):
        try:
            return max((item[0] / name).stat().st_mtime for name in CONFIG_NAMES if (item[0] / name).is_file())
        except ValueError:
            return 0
    ranked = sorted(roots, key=lambda item: (item[1] == install_user, _joined(item[0]), config_time(item)), reverse=True)
    return ranked[0] if ranked else None


def _retire_legacy(root, owner):
    """Stop and disable the old user unit of ``owner`` (and its manager, if it still answers)."""
    import pwd
    subprocess.run(["systemctl", "--user", "-M", owner + "@", "disable", "--now", UNIT], capture_output=True, timeout=60)
    try:
        home = Path(pwd.getpwnam(owner).pw_dir)
    except KeyError:
        return
    units = home / ".config/systemd/user"
    wants = units / "default.target.wants" / UNIT
    if wants.is_symlink() or wants.exists():
        wants.unlink()
    if (units / UNIT).is_file():
        (units / UNIT).replace(units / (UNIT + ".migrated"))
    # Forget the old definition, so nothing can start it again from memory.
    subprocess.run(["systemctl", "--user", "-M", owner + "@", "daemon-reload"], capture_output=True, timeout=60)
    # A desktop shell started without the unit (older versions): ask the manager itself.
    try:
        config = json.loads(next(root / name for name in CONFIG_NAMES if (root / name).is_file()).read_text(encoding="utf-8-sig"))
        port = config.get("manager", {}).get("port", 8399)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        headers = {"X-ANX": "1", "X-MCPM": "1"}
        with opener.open(urllib.request.Request("http://127.0.0.1:%s/api/ping" % port, headers=headers), timeout=2) as response:
            info = json.load(response)
        if Path(info.get("root", "")).resolve() == root.resolve():
            opener.open(urllib.request.Request("http://127.0.0.1:%s/api/manager/shutdown" % port, data=b"",
                                               headers=headers, method="POST"), timeout=5)
            time.sleep(3)
    except Exception:
        pass


#: What moves from a per-user root to the system root (the runtime itself is installed fresh).
MIGRATED = (*CONFIG_NAMES, "secrets", "plugins", "plugin-data", ".anx")


def _migrate(source):
    for name in MIGRATED:
        origin = source / name
        target = SYSTEM_ROOT / name
        if origin.is_file():
            shutil.copy2(origin, target)
        elif origin.is_dir():
            shutil.copytree(origin, target, symlinks=True, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("logs") if name == ".anx" else None)
        else:
            continue
        for path in [target, *(_walk(target) if target.is_dir() else ())]:
            os.chown(path, 0, 0, follow_symlinks=False)
    if (SYSTEM_ROOT / "secrets").is_dir():
        (SYSTEM_ROOT / "secrets").chmod(0o700)
    (SYSTEM_ROOT / "migrated-from").write_text(str(source) + "\n")


def _default_account(name):
    """accounts.default: who plugins and terminals run as (kept when already set)."""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    if isinstance(accounts.get("default"), str):
        return
    accounts["default"] = name
    data["accounts"] = accounts
    temporary = path.with_name(path.name + ".setup.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def setup_system(install_user=None):
    """``--setup-system`` (root; the package's postinst schedules it): set up or update the system service."""
    global ROOT, STARTUP_LOG
    if not _is_root():
        raise HeadlessError("--setup-system 需要 root：sudo agent-nexus --setup-system")
    if not SYSTEM_UNIT_FILE.is_file():
        raise HeadlessError("没有安装系统服务单元 %s" % SYSTEM_UNIT_FILE)
    _wait_dpkg()
    ROOT, STARTUP_LOG = SYSTEM_ROOT, SYSTEM_ROOT / ".anx/logs/startup.log"
    was_set_up = (SYSTEM_ROOT / SYSTEM_MARKER).is_file()
    SYSTEM_ROOT.mkdir(parents=True, exist_ok=True, mode=0o755)
    legacy = _legacy_roots()
    for root, owner in legacy:
        _retire_legacy(root, owner)
    owner = None
    if not _has_config(SYSTEM_ROOT):
        chosen = _pick_legacy(legacy, install_user)
        if chosen is not None:
            _migrate(chosen[0])
            owner = chosen[1]
            print("agent-nexus: moved %s to %s" % (chosen[0], SYSTEM_ROOT))
    prepare()
    _default_account(owner or install_user or "root")
    (SYSTEM_ROOT / SYSTEM_MARKER).write_text("1\n")
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    subprocess.run(["systemctl", "enable", UNIT], capture_output=True)
    if was_set_up and current_core_running():
        # an update: postinst already started this package's program, and nothing above changed what it reads
        print("agent-nexus: system service %s is running (root %s)" % (UNIT, SYSTEM_ROOT))
        return 0
    result = subprocess.run(["systemctl", "restart", UNIT], capture_output=True, text=True)
    if result.returncode:
        raise HeadlessError("systemctl restart %s 失败：%s" % (UNIT, result.stderr.strip()))
    print("agent-nexus: system service %s is running (root %s)" % (UNIT, SYSTEM_ROOT))
    return 0


def anx(arguments):
    """``anx --root ROOT <arguments>`` with the installed program."""
    prepare()
    program = core()
    env = dict(os.environ)
    env["ANX_ROOT"] = str(ROOT)
    env.pop("MCPM_ROOT", None)
    return subprocess.call([program, "--root", str(ROOT), *arguments], env=env, cwd=str(ROOT))


#: These commands use the loopback client or the caller's own data directory.
USER_COMMANDS = ("devices", "exec", "wait", "kill", "cp", "model-proxy")


def device_cli(arguments):
    """Run a caller-owned CLI command with the installed program."""
    program = core()
    env = dict(os.environ)
    env.pop("ANX_ROOT", None)
    env.pop("MCPM_ROOT", None)
    # Replace this process instead of waiting on a child: a terminal Ctrl+C reaches the whole process group, and
    # subprocess.call would SIGKILL anx 0.25 s later, before its exec_kill could stop the remote command.
    os.execve(program, [program, "--root", str(ROOT), *arguments], env)
    return 0  # not reached


def has_display():
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        import gi  # noqa: F401  (python3-gi is only Recommended)
    except ImportError:
        return False
    return True


def main(argv):
    parser = argparse.ArgumentParser(prog="agent-nexus", add_help=False)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--setup-system", action="store_true")
    parser.add_argument("--user")
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("command", nargs="?")
    parser.add_argument("rest", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        if args.serve:
            return serve()
        if args.setup_system:
            return setup_system(args.user)
        if args.prepare:
            prepare()
            return 0
        if args.help or args.command == "help":
            print(HEADLESS_HELP)
            return 0
        if args.command == "session":
            return session()
        if args.command == "anx" and args.rest[:1] and args.rest[0] in USER_COMMANDS:
            return device_cli(args.rest)
        if args.command in ("anx", "join", "term") or (args.command == "service" and (args.rest[:1] or ["status"])[0]
                                                         in ("enable", "restart", "disable")):
            as_root([args.command, *args.rest])
        if args.command == "anx":
            return anx(args.rest)
        if args.command == "join":
            if not args.rest:
                raise HeadlessError("用法：agent-nexus join <邀请码> [--agent-id ID]")
            code = anx(["join", *args.rest])
            if code == 0 and system_mode():
                return system_service("restart")  # the core reads the new gateway link on start
            if code == 0 and _systemctl("is-active", UNIT, check=False).stdout.strip() != "active":
                print("下一步：agent-nexus service enable（作为服务运行并连接网关）")
            return code
        if args.command == "term":
            return anx(["term", *args.rest])
        if args.command == "service":
            return service(args.rest[0] if args.rest else "status", args.rest[1:])
        if args.command is not None:
            raise HeadlessError("未知命令：%s\n\n%s" % (args.command, HEADLESS_HELP))
        if not has_display():
            print(SYSTEM_HELP if system_mode() else HEADLESS_HELP)
            return 0
        return desktop()
    except HeadlessError as exc:
        print("agent-nexus: %s" % exc, file=sys.stderr)
        return 1


# -- the window's controls (docs/design.md §9.9, docs/ui-spec.md §1.8): a GNOME header bar, as GNOME's own apps have
# (GNOME HIG "Header Bars", "Primary Menus"): title, 侧边栏 / 后退 / 前进 at the start, the primary menu at the end, and
# the window buttons where the system's button layout (gtk-decoration-layout) puts them; moving and resizing are the
# compositor's (Wayland included). The menu holds the commands of the Windows menu bar (agent_nexus/static/ui/winbar.js
# MENUS; tests/test_winbar_ui.cjs compares ids and labels). Commands the page owns (new chat, find, 外观 ...) are run
# in the console through its own API (window.__ANX_RUN__(id), run_javascript); the rest the launcher does itself.
# The page tells the header bar what it shows (外观 / 风格, for the radio items and the dark header bar) through one
# WebKit script message, "menu_state". The message handler is visible to every frame and page the WebView loads, so each
# message also carries a token made for this launch, which only the user script holds, and the user script runs only
# in the top frame of the startup page and the console's own loopback origin. --

STARTUP_BASE = "file:///usr/lib/agent-nexus/"
HOMEPAGE = "https://github.com/muxigame/agent-nexus"
PLATFORM = "linux-gtk"
# What the page may send here (a subset of winbar.js WINDOW_ACTIONS, the Tauri shell's list).
WINDOW_ACTIONS = ("menu_state",)
BRIDGE_HANDLER = "anx"
BRIDGE_TOKEN = secrets.token_urlsafe(24)
PAGE_API = "__ANX_RUN__"
ZOOM_STEPS = (0.5, 0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2)
THEMES = (("system", "跟随系统"), ("light", "浅色"), ("dark", "深色"))
STYLES = (("auto", "自动"), ("mica", "云母"), ("pure", "纯净"), ("adwaita", "Ubuntu"))
# The primary menu, in sections: (command id, label, accelerator or None). "theme" and "style" are submenus of radio
# items (THEMES, STYLES); the zoom section is a row of buttons.
GTK_MENU = (
    (("new-chat", "新对话", "<Primary>n"), ("new-terminal", "新终端", None)),
    (("open-data-dir", "打开数据目录", None),),
    (("theme", "外观", None), ("style", "风格", None)),
    (("zoom-out", "缩小", "<Primary>minus"), ("zoom-reset", "实际大小", "<Primary>0"), ("zoom-in", "放大", "<Primary>equal"),
     ("fullscreen", "全屏", "F11")),
    (("check-update", "检查更新", None), ("open-log-dir", "打开日志目录", None), ("copy-diagnostics", "复制诊断信息", None)),
    (("homepage", "项目主页", None), ("shortcuts", "键盘快捷键", "<Primary>question"), ("about", "关于 Agent Nexus", None)),
    (("quit", "退出 Agent Nexus", "<Primary>q"),),
)
# Header bar buttons and keys without a menu item (all listed under 键盘快捷键).
GTK_KEYS = (("toggle-sidebar", "显示/隐藏侧边栏", "<Primary>b"), ("back", "后退", "<Alt>Left"), ("forward", "前进", "<Alt>Right"),
            ("reload", "重新加载", "<Primary>r"), ("find", "查找", "<Primary>f"), ("close-window", "关闭窗口", "<Primary>w"))
GTK_ALIASES = {"zoom-in": ("<Primary>plus", "<Primary>KP_Add"), "zoom-out": ("<Primary>KP_Subtract",),
               "zoom-reset": ("<Primary>KP_0",), "reload": ("F5",)}
ZOOM_ICONS = {"zoom-out": "zoom-out-symbolic", "zoom-in": "zoom-in-symbolic", "fullscreen": "view-fullscreen-symbolic"}
# Run by the page (winbar.js run); everything else is the launcher's own.
PAGE_COMMANDS = ("new-chat", "new-terminal", "find", "toggle-sidebar", "reload", "check-update", "copy-diagnostics")


def accelerators(command):
    """The accelerators of ``command``: its own, then the aliases."""
    own = [accel for section in GTK_MENU for (name, _label, accel) in section if name == command and accel]
    own += [accel for (name, _label, accel) in GTK_KEYS if name == command and accel]
    return own + list(GTK_ALIASES.get(command, ()))


def bridge_script(install, token=None):
    """``window.__ANX_DESKTOP__`` (the same shape as the Tauri shell's, platform linux-gtk: the page draws no bar),
    top frame only. ``token`` (this launch's) is kept inside the script's closure and sent with every message."""
    info = json.dumps({"shell": "gtk", "platform": PLATFORM, "controls": False, "version": "", "install": install})
    return """(function () {
  if (window.top !== window) return;
  var l = window.location;
  var startup = l.href.indexOf(%(base)s) === 0;
  var loopback = l.protocol === "http:" && (l.hostname === "127.0.0.1" || l.hostname === "localhost");
  if (!startup && !loopback) return;
  var handler = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.%(handler)s;
  var info = %(info)s;
  var token = %(token)s;
  info.call = function (action, value) {
    if (handler) handler.postMessage(JSON.stringify({ token: token, action: String(action), value: typeof value === "number" ? value : null }));
    return Promise.resolve(null);
  };
  Object.defineProperty(window, "__ANX_DESKTOP__", { value: Object.freeze(info), writable: false, configurable: false });
})();""" % {"base": json.dumps(STARTUP_BASE), "handler": BRIDGE_HANDLER, "info": info,
           "token": json.dumps(BRIDGE_TOKEN if token is None else token)}


def page_script(command):
    """Run one of the page's commands (winbar.js run) in the console."""
    return "window.%s && window.%s(%s);" % (PAGE_API, PAGE_API, json.dumps(command))


def decode_menu_state(code):
    """winbar.js menuStateCode -> (theme, style, can go back, can go forward), or None."""
    if isinstance(code, bool) or not isinstance(code, (int, float)) or code != int(code) or not 0 <= code <= 47:
        return None
    code = int(code)
    return THEMES[code % 3][0], STYLES[(code // 3) % 4][0], (code // 12) % 2 == 1, code >= 24


def next_zoom(current, direction):
    """Chromium's zoom steps, as winbar.js nextZoom: ``direction`` 1 / -1 / 0 (reset)."""
    if not direction:
        return 1
    if direction > 0:
        return next((step for step in ZOOM_STEPS if step > current + 0.001), ZOOM_STEPS[-1])
    return next((step for step in reversed(ZOOM_STEPS) if step < current - 0.001), ZOOM_STEPS[0])


def prefs_path():
    """The launcher's own small settings (the window zoom): $XDG_CONFIG_HOME/agent-nexus/desktop.json. Not under the
    data directory, which in system mode belongs to the service user."""
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "agent-nexus" / "desktop.json"


def load_zoom(path=None):
    """The remembered zoom (one of ZOOM_STEPS), else 1."""
    try:
        value = json.loads((path or prefs_path()).read_text(encoding="utf-8")).get("zoom")
    except (OSError, ValueError, AttributeError):
        return 1
    return value if not isinstance(value, bool) and value in ZOOM_STEPS else 1


def save_zoom(value, path=None):
    path = path or prefs_path()
    try:
        prefs = json.loads(path.read_text(encoding="utf-8"))
        prefs = prefs if isinstance(prefs, dict) else {}
    except (OSError, ValueError):
        prefs = {}
    prefs["zoom"] = value
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(prefs), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        LOG.warning("Could not remember the zoom: %s", type(exc).__name__)


def appearance_value(name, value):
    """A 外观 / 风格 choice from the action's parameter (the session bus can send any string): the value, or None."""
    return value if value in {"theme": dict(THEMES), "style": dict(STYLES)}.get(name, {}) else None


def interface_settings():
    """GNOME's org.gnome.desktop.interface (color-scheme), where the desktop has it; else None."""
    try:
        from gi.repository import Gio
        source = Gio.SettingsSchemaSource.get_default()
        schema = source.lookup("org.gnome.desktop.interface", True) if source is not None else None
        if schema is None or not schema.has_key("color-scheme"):
            return None
        return Gio.Settings.new("org.gnome.desktop.interface")
    except Exception:
        return None


def shortcuts_ui():
    """键盘快捷键 (Gtk.ShortcutsWindow) as GtkBuilder XML, from GTK_MENU and GTK_KEYS."""
    from xml.sax.saxutils import quoteattr
    labels = {name: label for section in GTK_MENU for (name, label, _accel) in section}
    labels.update({name: label for (name, label, _accel) in GTK_KEYS})
    groups = (("对话与窗口", ("new-chat", "find", "toggle-sidebar", "close-window", "quit")),
              ("浏览", ("back", "forward", "reload")),
              ("视图", ("zoom-in", "zoom-out", "zoom-reset", "fullscreen")),
              ("帮助", ("shortcuts",)))
    def shortcut(name):
        return ('<child><object class="GtkShortcutsShortcut"><property name="visible">1</property>'
                '<property name="title">%s</property><property name="accelerator">%s</property></object></child>'
                % (quoteattr(labels[name])[1:-1], quoteattr(" ".join(accelerators(name)[:1]))[1:-1]))
    body = "".join('<child><object class="GtkShortcutsGroup"><property name="visible">1</property>'
                   '<property name="title">%s</property>%s</object></child>' % (title, "".join(shortcut(n) for n in names))
                   for title, names in groups)
    return ('<interface><object class="GtkShortcutsWindow" id="shortcuts"><property name="modal">1</property>'
            '<child><object class="GtkShortcutsSection"><property name="visible">1</property>'
            '<property name="section-name">main</property>%s</object></child></object></interface>' % body)


def system_prefers_dark(settings=None):
    """GNOME's dark style preference (org.gnome.desktop.interface color-scheme), where the desktop has one."""
    settings = settings if settings is not None else interface_settings()
    try:
        return settings is not None and settings.get_string("color-scheme") == "prefer-dark"
    except Exception:
        return False


def bridge_allowed(uri, console):
    """Whether the page at ``uri`` may act on the window: the startup page, or the console at ``console`` itself."""
    from urllib.parse import urlsplit
    if not uri:
        return False
    if uri.startswith(STARTUP_BASE):
        return True
    try:
        page, own = urlsplit(uri), urlsplit(console)
        return (page.scheme == "http" and page.hostname in ("127.0.0.1", "localhost") and own.port is not None
                and page.port == own.port and not page.username and not page.password)
    except ValueError:
        return False


def window_message(text, token=None):
    """``{"token": ..., "action": "menu_state", "value": n}`` from the page -> (theme, style, back, forward), or None
    for anything else (a wrong or missing token included: the message did not come from the bridge script)."""
    try:
        message = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get("action") not in WINDOW_ACTIONS:
        return None
    sent = message.get("token")
    if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), (BRIDGE_TOKEN if token is None else token).encode()):
        return None
    return decode_menu_state(message.get("value"))


def may_show(uri, console):
    """What the window follows: the startup page and the console; a link elsewhere opens in the browser."""
    return uri == "about:blank" or bridge_allowed(uri, console)


def core_listens(console):
    """Is anything listening at the console's address? (A refused connection is the core being gone.)"""
    from urllib.parse import urlsplit
    try:
        with socket.create_connection(("127.0.0.1", urlsplit(console).port or 80), timeout=0.8):
            return True
    except (OSError, ValueError):
        return False


def create_desktop_application():
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import Gtk, Gdk, Gio, GLib, WebKit2, AyatanaAppIndicator3

    nvidia = Path("/dev/nvidiactl").exists()
    if nvidia:
        # With NVIDIA's driver WebKit paints without the graphics card, and there a page that is transparent keeps what
        # it showed before. The remote windows (remote_windows.py) need the other way; the console's window keeps this one.
        os.environ.setdefault("WEBKIT_FORCE_DMABUF_RENDERER", "1")
        os.environ.setdefault("WEBKIT_DMABUF_RENDERER_FORCE_SHM", "1")

    class Application(Gtk.Application):
        def __init__(self):
            super().__init__(application_id=APPLICATION_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
            self.window = None
            self.view = None
            self.web_context = None
            self.indicator = None
            self.services = []
            self.connected = False
            self.closing = False
            self.starting = False
            self.startup_payload = None
            self.refresh_source = None
            self.refresh_pending = False
            self.window_size = (1100, 760)
            self.minimized = False
            self.maximized = False
            self.fullscreen = False
            self.theme = "system"
            self.style = "auto"
            self.zoom = load_zoom()
            self.interface = None  # org.gnome.desktop.interface, kept alive for its changed signal
            self.header = None
            self.menu_model = None
            self.menu_signature = None  # what the tray menu last showed (update_menu)
            self.zoom_section = None
            self.actions = {}
            self.fell_back = False
            self.remote_windows = None
            self.start_lock = threading.Lock()

        def do_activate(self):
            if self.closing:
                return
            if self.indicator is None:
                # One hold and one tray per application, independent of windows.
                self.hold()
                self.indicator = AyatanaAppIndicator3.Indicator.new(INDICATOR_ID, INDICATOR_ID, AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS)
                self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
                self.update_menu()
                self.install_actions()
                # 跟随系统: the header bar (and WebKit's prefers-color-scheme) follow GNOME's style while the app runs
                self.interface = interface_settings()
                if self.interface is not None:
                    self.interface.connect("changed::color-scheme", lambda *_: self.apply_dark())
            self.open_window()
            self.start_bootstrap()

        def open_window(self):
            if self.window is not None:
                self.window.show_all()
                self.window.deiconify()
                self.window.present()
                return
            restore_maximized = self.maximized
            self.apply_dark()  # before the first frame: the startup page's prefers-color-scheme follows it too
            self.window = Gtk.ApplicationWindow(application=self, title="Agent Nexus")
            self.window.set_default_size(*self.window_size)
            self.window.connect("delete-event", self.close_window)
            self.window.connect("destroy", self.window_destroyed)
            self.window.connect("window-state-event", self.window_state)
            self.window.connect("configure-event", self.remember_size)
            self.window.connect("map-event", self.visibility_changed)
            self.window.connect("unmap-event", self.visibility_changed)
            self.window.connect("key-press-event", self.key_press)
            self.header = self.header_bar()
            self.window.set_titlebar(self.header)
            # This context has exactly one view: terminating its web process
            # cannot affect another window. Preserve the existing website data.
            manager = WebKit2.WebContext.get_default().get_website_data_manager()
            self.web_context = WebKit2.WebContext.new_with_website_data_manager(manager)
            content = self.page_bridge()
            if content is not None:
                self.view = WebKit2.WebView(web_context=self.web_context, user_content_manager=content)
            else:
                self.view = WebKit2.WebView.new_with_context(self.web_context)
            if nvidia:
                self.view.get_settings().set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)
            self.view.connect("load-changed", self.page_loaded)
            self.view.connect("decide-policy", self.decide_policy)
            self.view.connect("create", self.create_view)
            self.view.connect("load-failed", self.console_load_failed)
            self.view.get_back_forward_list().connect("changed", self.history_changed)
            self.view.set_zoom_level(self.zoom)
            self.window.add(self.view)
            if self.connected:
                self.view.load_uri(base_url())
            else:
                self.view.load_html((HERE / "startup.html").read_text(encoding="utf-8"), STARTUP_BASE)
            self.minimized = False
            self.history_changed()
            self.window.show_all()
            if restore_maximized:
                self.window.maximize()
            self.window.present()

        # -- the header bar and its primary menu (docs/design.md §9.9)

        def header_bar(self):
            """Title, 侧边栏 / 后退 / 前进, the primary menu; the window buttons follow gtk-decoration-layout."""
            header = Gtk.HeaderBar(title="Agent Nexus", show_close_button=True)
            def button(icon, tooltip, action):
                widget = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON)
                widget.set_tooltip_text(tooltip)
                widget.set_action_name("app." + action)
                widget.set_can_focus(False)  # the keyboard stays in the page; the keys are below
                return widget
            header.pack_start(button("sidebar-show-symbolic", "显示/隐藏侧边栏（Ctrl+B）", "toggle-sidebar"))
            history = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            history.get_style_context().add_class("linked")
            history.add(button("go-previous-symbolic", "后退（Alt+←）", "back"))
            history.add(button("go-next-symbolic", "前进（Alt+→）", "forward"))
            header.pack_start(history)
            menu = Gtk.MenuButton()
            menu.set_image(Gtk.Image.new_from_icon_name("open-menu-symbolic", Gtk.IconSize.BUTTON))
            menu.set_tooltip_text("主菜单")
            menu.set_menu_model(self.menu_model)
            menu.set_use_popover(True)
            menu.set_can_focus(False)
            header.pack_end(menu)
            header.menu_button = menu
            return header

        def install_actions(self):
            """One application action per command (the menu, the header bar and the accelerators share them)."""
            if self.actions:
                return
            commands = [name for section in GTK_MENU for (name, _label, _accel) in section] + [name for (name, _l, _a) in GTK_KEYS]
            for name in commands:
                if name in ("theme", "style"):
                    action = Gio.SimpleAction.new_stateful(name, GLib.VariantType.new("s"), GLib.Variant("s", getattr(self, name)))
                    action.connect("change-state", self.appearance_chosen)
                else:
                    action = Gio.SimpleAction.new(name, None)
                    action.connect("activate", lambda _action, _param, name=name: self.command(name))
                self.add_action(action)
                self.actions[name] = action
                accels = accelerators(name)
                if accels:
                    self.set_accels_for_action("app." + name, accels)
            self.menu_model = Gio.Menu()
            for section in GTK_MENU:
                part = Gio.Menu()
                for name, label, _accel in section:
                    if name in ("theme", "style"):
                        submenu = Gio.Menu()
                        for value, text in (THEMES if name == "theme" else STYLES):
                            submenu.append(text, "app.%s::%s" % (name, value))
                        part.append_submenu(label, submenu)
                    elif name in ZOOM_ICONS or name == "zoom-reset":
                        part.append_item(self.zoom_item(name, label))
                    else:
                        part.append(label, "app." + name)
                if section[0][0] == "zoom-out":
                    part_item = Gio.MenuItem.new_section(None, part)
                    part_item.set_attribute_value("display-hint", GLib.Variant("s", "horizontal-buttons"))
                    self.menu_model.append_item(part_item)
                    self.zoom_section = part
                else:
                    self.menu_model.append_section(None, part)
            self.actions["back"].set_enabled(False)
            self.actions["forward"].set_enabled(False)

        def zoom_item(self, name, label):
            """A button of the zoom row: an icon, or (实际大小) the current zoom as text."""
            item = Gio.MenuItem.new("%d%%" % round(self.zoom * 100) if name == "zoom-reset" else label, "app." + name)
            if name in ZOOM_ICONS:
                item.set_attribute_value("verb-icon", GLib.Variant("s", ZOOM_ICONS[name]))
            return item

        def command(self, name):
            view, window = self.view, self.window
            if name in PAGE_COMMANDS:
                self.run_in_page(name)
            elif name == "back" and view is not None and view.can_go_back():
                view.go_back()
            elif name == "forward" and view is not None and view.can_go_forward():
                view.go_forward()
            elif name in ("zoom-in", "zoom-out", "zoom-reset"):
                self.set_zoom(next_zoom(self.zoom, {"zoom-in": 1, "zoom-out": -1, "zoom-reset": 0}[name]))
            elif name == "fullscreen" and window is not None:
                window.unfullscreen() if self.fullscreen else window.fullscreen()
            elif name in ("open-data-dir", "open-log-dir", "homepage"):
                logs = ROOT / ".anx" / "logs"
                target = {"open-data-dir": ROOT.as_uri(), "open-log-dir": (logs if logs.is_dir() else ROOT).as_uri(),
                          "homepage": HOMEPAGE}[name]
                try:
                    Gio.AppInfo.launch_default_for_uri(target, None)
                except Exception as exc:
                    GLib.idle_add(self.show_error, "无法打开：%s" % exc)
            elif name == "close-window" and window is not None:
                self.close_window(window)
            elif name == "quit":
                self.confirm_quit()
            elif name == "about":
                self.about()
            elif name == "shortcuts":
                self.shortcuts()

        def run_in_page(self, command):
            """A page command (winbar.js run), only in the console itself (the startup page has none)."""
            view = self.view
            if view is None:
                return
            try:
                console = base_url()
            except Exception:
                return
            uri = view.get_uri() or ""
            if bridge_allowed(uri, console) and not uri.startswith(STARTUP_BASE):
                view.run_javascript(page_script(command), None, None, None)

        def appearance_chosen(self, action, value):
            """外观 / 风格 from the menu: the page applies it (and reports back, menu_state)."""
            name = action.get_name()
            choice = appearance_value(name, value.get_string())
            if choice is None:
                return
            action.set_state(value)
            setattr(self, name, choice)
            self.apply_dark()
            self.run_in_page("%s:%s" % (name, choice))

        def set_zoom(self, value):
            if value != self.zoom:
                save_zoom(value)
            self.zoom = value
            if self.view is not None:
                self.view.set_zoom_level(value)
            if self.zoom_section is not None:  # the row shows the zoom: replace its middle button
                self.zoom_section.remove(1)
                self.zoom_section.insert_item(1, self.zoom_item("zoom-reset", "实际大小"))

        def history_changed(self, *_):
            view = self.view
            if view is None or not self.actions:
                return
            self.actions["back"].set_enabled(bool(view.can_go_back()))
            self.actions["forward"].set_enabled(bool(view.can_go_forward()))

        def key_press(self, window, event):
            """The page first, then the accelerators. GTK's default is the other way round, which would take Ctrl+B
            from the terminal (tmux) and Alt+← from a text field (word moves): with the WebView focused, the key
            goes to the page; WebKit hands a key the page did not use back to the window (a second key-press-event,
            which the view no longer takes), and only then do the application's accelerators see it. F11 is the
            window's everywhere, as in the Windows window."""
            view = self.view
            if view is None or window is not self.window or window.get_focus() is not view or event.keyval == Gdk.KEY_F11:
                return False
            if not window.propagate_key_event(event):
                window.activate_key(event)
            return True  # never the default handler: it would hand the same key to the page again

        def page_bridge(self):
            """The page's flag (__ANX_DESKTOP__, platform linux-gtk: it draws no bar) and its one message, menu_state.
            Without it the page still works; the radio items and the dark header bar then follow only the menu."""
            try:
                content = WebKit2.UserContentManager()
                if content.register_script_message_handler(BRIDGE_HANDLER):
                    content.connect("script-message-received::" + BRIDGE_HANDLER, self.page_message)
                content.add_script(WebKit2.UserScript.new(
                    bridge_script("system" if system_mode() else "user"), WebKit2.UserContentInjectedFrames.TOP_FRAME,
                    WebKit2.UserScriptInjectionTime.START, None, None))
                return content
            except Exception as exc:
                LOG.warning("Page bridge unavailable: %s", type(exc).__name__)
                return None

        def page_message(self, _content, result):
            view = self.view
            if view is None or self.closing:
                return
            try:
                text = result.get_js_value().to_string()
                console = base_url()
            except Exception:
                return
            state = window_message(text)
            if state is None or not bridge_allowed(view.get_uri(), console):
                return
            theme, style, _back, _forward = state  # back / forward: the WebView's own history (history_changed)
            self.theme, self.style = theme, style
            for name in ("theme", "style"):
                action = self.actions.get(name)
                if action is not None:
                    action.set_state(GLib.Variant("s", getattr(self, name)))
            self.apply_dark()

        def apply_dark(self):
            """The header bar follows the app's 外观 (深色 / 浅色), or the system's dark preference when 跟随系统."""
            dark = self.theme == "dark" or (self.theme == "system" and system_prefers_dark(self.interface))
            try:
                Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", dark)
            except Exception as exc:
                LOG.warning("Could not follow the dark setting: %s", type(exc).__name__)

        def confirm_quit(self):
            """The page's 退出 asks the same: it says what stops."""
            system = system_mode()
            dialog = Gtk.MessageDialog(transient_for=self.window, modal=True, message_type=Gtk.MessageType.QUESTION,
                                       buttons=Gtk.ButtonsType.NONE, text="退出 Agent Nexus？")
            dialog.format_secondary_text("只关闭桌面界面和托盘，核心服务继续在后台运行。" if system
                                         else "会停止 Agent Nexus 和它管理的所有服务；只想收起窗口请关闭窗口。")
            dialog.add_button("取消", Gtk.ResponseType.CANCEL)
            confirm = dialog.add_button("退出", Gtk.ResponseType.OK)
            if not system:
                confirm.get_style_context().add_class("destructive-action")
            dialog.set_default_response(Gtk.ResponseType.CANCEL)
            response = dialog.run()
            dialog.destroy()
            if response == Gtk.ResponseType.OK:
                self.stop()

        def about(self):
            """Gtk.AboutDialog, with the core's version once it answers."""
            def fetch():
                version = ""
                try:
                    info = api("/api/ping")
                    version = info.get("anx") or info.get("mcpm") or ""
                except Exception:
                    pass
                GLib.idle_add(self.show_about, version)
            threading.Thread(target=fetch, daemon=True).start()

        def show_about(self, version):
            if self.closing:
                return False
            dialog = Gtk.AboutDialog(transient_for=self.window, modal=True, program_name="Agent Nexus",
                                     logo_icon_name="agent-nexus", website=HOMEPAGE, website_label="项目主页",
                                     comments="在你自己的设备之间连接 Agent、终端和工具。")
            if version:
                dialog.set_version("v" + version)
            dialog.connect("response", lambda widget, *_: widget.destroy())
            dialog.present()
            return False

        def shortcuts(self):
            """键盘快捷键: Gtk.ShortcutsWindow, from the same table as the accelerators."""
            builder = Gtk.Builder.new_from_string(shortcuts_ui(), -1)
            window = builder.get_object("shortcuts")
            window.set_transient_for(self.window)
            window.present()

        def decide_policy(self, _view, decision, kind):
            """The window follows only the startup page and the console; links elsewhere open in the browser."""
            if kind != WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
                return False
            try:
                uri = decision.get_navigation_action().get_request().get_uri()
                console = base_url()
            except Exception:
                return False
            if may_show(uri, console):
                return False
            decision.ignore()
            if uri.startswith(("http://", "https://")):
                try:
                    Gio.AppInfo.launch_default_for_uri(uri, None)
                except Exception as exc:
                    LOG.warning("Could not open a link: %s", type(exc).__name__)
            return True

        def create_view(self, _view, action):
            """window.open: a device's terminal or desktop gets a window of remote tabs (remote_windows.py), any other
            page opens in the default browser. No view is made for the page that asks."""
            try:
                uri = action.get_request().get_uri()
                if bridge_allowed(uri, base_url()) and self.remote().open(uri):
                    return None
            except Exception as exc:  # a broken installation: say so, the click would do nothing
                LOG.warning("Could not open a remote window: %s", exc)
                GLib.idle_add(self.show_error, f"远程窗口打不开：{exc}")
                return None
            if uri and uri.startswith(("http://", "https://")):
                try:
                    Gio.AppInfo.launch_default_for_uri(uri, None)
                except Exception as exc:
                    LOG.warning("Could not open a window: %s", type(exc).__name__)
            return None

        def remote(self):
            """The windows of remote tabs (none yet); made with the console."""
            if self.remote_windows is None:
                from remote_windows import RemoteWindows  # beside this program
                self.remote_windows = RemoteWindows(HERE, base_url, lambda uri: bridge_allowed(uri, base_url()), self.decide_policy, self.create_view)
            return self.remote_windows

        def console_load_failed(self, view, _event, uri, _error):
            """The console did not load because the core is gone (it died, or restarts for an update): WebKit's
            error page has no window bar, so the startup page shows instead until the core answers again."""
            if view is not self.view or self.closing or not self.connected or self.fell_back:
                return False
            try:
                console = base_url()
            except Exception:
                return False
            if not uri or uri.startswith(STARTUP_BASE) or not bridge_allowed(uri, console) or core_listens(console):
                return False
            self.fell_back = True
            view.load_html((HERE / "startup.html").read_text(encoding="utf-8"), STARTUP_BASE)
            GLib.timeout_add_seconds(2, self.reconnect)
            return True

        def reconnect(self):
            if self.closing or not self.fell_back:
                return False
            try:
                console = base_url()
            except Exception:
                return True
            if not core_listens(console):
                return True
            self.fell_back = False
            if self.view is not None:
                self.show_console(console)
            return False

        def show_console(self, console):
            """The console, replacing the startup page in the history (后退 never goes back to it)."""
            try:
                self.remote()
            except Exception as exc:  # a broken installation: create_view says so when a window is asked for
                LOG.warning("No remote windows: %s", exc)
            view = self.view
            if not (view.get_uri() or "").startswith(STARTUP_BASE):
                view.load_uri(console)
                return
            def replaced(source, result, *_):
                try:
                    source.run_javascript_finish(result)
                except Exception:
                    if view is self.view:
                        view.load_uri(console)
            view.run_javascript("location.replace(%s);" % json.dumps(console), None, replaced, None)

        def remember_size(self, window, *_):
            if window is self.window and not self.minimized and not self.maximized:
                size = window.get_size()
                if size[0] > 0 and size[1] > 0:
                    self.window_size = tuple(size)
            return False

        def window_state(self, window, event):
            if window is self.window:
                self.minimized = bool(event.new_window_state & Gdk.WindowState.ICONIFIED)
                self.maximized = bool(event.new_window_state & Gdk.WindowState.MAXIMIZED)
                self.fullscreen = bool(event.new_window_state & Gdk.WindowState.FULLSCREEN)
                self.sync_visibility()
            return False

        def visibility_changed(self, window, *_):
            if window is self.window:
                self.sync_visibility()
            return False

        def sync_visibility(self):
            if self.view is not None and self.window is not None:
                visible = self.window.get_visible() and self.window.get_mapped() and not self.minimized
                self.view.run_javascript(
                    "window.__mcpmNativeVisible=%s;window.dispatchEvent(new Event('mcpmvisibilitychange'));"
                    % ("true" if visible else "false"), None, None, None)

        def release_window(self, window):
            if window is not self.window:
                return
            try:
                self.remember_size(window)
            except Exception as exc:
                LOG.warning("Could not remember console window size: %s", type(exc).__name__)
            view = self.view
            # Clear references before callbacks from terminating/destroying it.
            self.window = self.view = self.web_context = None
            if view is not None:
                for operation in ("stop_loading", "terminate_web_process"):
                    try:
                        getattr(view, operation)()
                    except Exception as exc:
                        # A failed native cleanup must not prevent the remaining
                        # cleanup, especially the user's explicit app shutdown.
                        LOG.warning("Could not %s for the console: %s", operation, type(exc).__name__)

        def close_window(self, window, *_):
            if window is not self.window:
                return True
            try:
                self.release_window(window)
            finally:
                try:
                    window.destroy()
                except Exception as exc:
                    LOG.warning("Could not destroy console window: %s", type(exc).__name__)
            return True

        def window_destroyed(self, window):
            # External destruction already disposed the child widget; do not
            # call methods on it from the destroy notification.
            if window is self.window:
                self.window = self.view = self.web_context = None

        def page_loaded(self, view, event):
            if view is not self.view or self.closing or event != WebKit2.LoadEvent.FINISHED:
                return
            self.sync_visibility()
            self.history_changed()
            if not self.connected and self.startup_payload is not None:
                self.apply_progress(self.startup_payload)
            elif self.fell_back and (view.get_uri() or "").startswith(STARTUP_BASE):
                payload = json.dumps({"message": "正在重新连接 Agent Nexus 核心服务…", "logs": "", "error": False})
                view.run_javascript("window.updateStartup && window.updateStartup(%s);" % payload, None, None, None)

        def start_bootstrap(self):
            if self.closing or self.connected or self.starting:
                return
            self.starting = True
            def run():
                try:
                    self.bootstrap()
                finally:
                    GLib.idle_add(self.bootstrap_finished)
            threading.Thread(target=run, daemon=True).start()

        def bootstrap_finished(self):
            self.starting = False
            return False

        def progress(self, message, logs="", error=False):
            payload = json.dumps({"message": message, "logs": logs, "error": error})
            # Queue application state, never a bound method of a disposable view.
            GLib.idle_add(self.apply_progress, payload)

        def apply_progress(self, payload):
            if not self.closing and not self.connected:
                self.startup_payload = payload
                if self.view is not None:
                    self.view.run_javascript("window.updateStartup && window.updateStartup(%s);" % payload, None, None, None)
            return False

        def bootstrap(self):
            if not self.start_lock.acquire(blocking=False):
                return
            started = time.monotonic()
            try:
                if system_mode():
                    return self.attach_system(started)
                self.progress("正在准备本机程序…")
                info = None
                try:
                    info = api("/api/ping")
                except Exception:
                    pass
                if info and info.get("mcpm"):
                    if Path(info["root"]).resolve() != ROOT:
                        raise RuntimeError("管理器端口被另一个实例占用，请修改本实例的端口。")
                    if not stale_core(info):
                        GLib.idle_add(self.ready)
                        return
                    # an older version still runs (from source, or another frozen build) after an upgrade: stop it,
                    # and the unit below starts this package's program
                    self.progress("正在停止旧版本的核心服务…")
                    stop_core()
                prepare()
                if self.closing:
                    return
                install_unit()
                while not self.closing:
                    try:
                        info = api("/api/ping")
                        if (info.get("anx") or info.get("mcpm")) and Path(info["root"]).resolve() == ROOT:
                            GLib.idle_add(self.ready)
                            return
                    except Exception:
                        pass
                    log = STARTUP_LOG
                    logs = "\n".join(log.read_text(errors="replace").splitlines()[-45:]) if log.exists() else ""
                    state = subprocess.run(["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True).stdout.strip()
                    if state in ("failed", "inactive"):
                        raise RuntimeError("启动进程已退出。\n" + logs)
                    self.progress("正在启动核心服务…", logs)
                    time.sleep(1)
            except Exception as exc:
                self.progress("启动失败", logs=str(exc), error=True)
            finally:
                self.start_lock.release()

        def attach_system(self, started):
            """System mode: the core is the system service; connect to it, start the session helper."""
            try:
                subprocess.Popen(["/usr/bin/python3", str(HERE / "ubuntu_launcher.py"), "session"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True)
            except OSError:
                pass
            while not self.closing:
                try:
                    info = api("/api/ping")
                    if (info.get("anx") or info.get("mcpm")) and Path(info["root"]).resolve() == ROOT:
                        GLib.idle_add(self.ready)
                        return
                except Exception:
                    pass
                state = subprocess.run(["systemctl", "is-active", UNIT], capture_output=True, text=True).stdout.strip()
                waited = int(time.monotonic() - started)
                if state in ("failed", "inactive") and waited > 20:
                    raise RuntimeError("核心服务 %s 没有运行（%s）。在终端执行：sudo systemctl restart %s"
                                       % (UNIT, state, UNIT))
                self.progress("正在连接核心服务（系统服务 %s）…" % UNIT)
                time.sleep(1)

        def ready(self):
            if self.closing or self.connected:
                return False
            self.connected = True
            self.startup_payload = None
            if self.view is not None:
                self.show_console(base_url())
            if self.refresh_source is None:
                self.refresh_source = GLib.timeout_add_seconds(3, self.refresh)
            return False

        def refresh(self):
            if self.closing:
                return False
            if self.refresh_pending:
                return True
            self.refresh_pending = True
            def fetch():
                services = None
                try:
                    services = api("/api/services")["services"]
                except Exception:
                    pass
                finally:
                    GLib.idle_add(self.refresh_finished, services)
            threading.Thread(target=fetch, daemon=True).start()
            return True

        def refresh_finished(self, services):
            self.refresh_pending = False
            if not self.closing and services is not None:
                self.services = services
                self.update_menu()
            return False

        def update_menu(self):
            if self.closing or self.indicator is None:
                return False
            # Rebuild only when what the menu shows changed. The services are polled every 3 s, and every
            # set_menu() re-exports the whole DBusMenu: GNOME Shell's AppIndicator extension then builds the
            # menu again and never frees all of the old one. Rebuilding on every poll grew gnome-shell to
            # ~21 GB and kept a core busy on a machine that ran for days (seen live).
            signature = menu_signature(self.services, system_mode())
            if signature == self.menu_signature:
                return False
            self.menu_signature = signature
            menu = Gtk.Menu()
            def item(label, callback):
                entry = Gtk.MenuItem(label=label)
                entry.connect("activate", lambda *_: callback())
                menu.append(entry)
                return entry
            item("打开控制台 / 重试启动", self.reopen)
            for service in self.services:
                entry = item(service["name"] + " · " + service["status"], self.reopen)
                submenu = Gtk.Menu()
                if service["kind"] != "observe" and service["supported"]:
                    for action, label in (("start", "启动"), ("restart", "重启"), ("stop", "停止")):
                        action_item = Gtk.MenuItem(label=label)
                        action_item.connect("activate", lambda _, name=service["name"], action=action: self.service_action(name, action))
                        submenu.append(action_item)
                    entry.set_submenu(submenu)
            item("退出界面（核心服务在后台继续运行）" if system_mode() else "退出管理器并停止所有服务", self.stop)
            menu.show_all()
            self.indicator.set_menu(menu)
            return False

        def reopen(self):
            self.do_activate()

        def service_action(self, name, action):
            def run():
                try:
                    api("/api/services/" + name + "/" + action, "POST")
                except Exception as exc:
                    GLib.idle_add(self.show_error, str(exc))
            threading.Thread(target=run, daemon=True).start()

        def show_error(self, message):
            if self.closing:
                return False
            dialog = Gtk.MessageDialog(transient_for=self.window, message_type=Gtk.MessageType.ERROR,
                                       buttons=Gtk.ButtonsType.CLOSE, text=message)
            dialog.run()
            dialog.destroy()
            return False

        def stop(self):
            if self.closing:
                return
            self.closing = True
            if self.refresh_source is not None:
                GLib.source_remove(self.refresh_source)
                self.refresh_source = None
            if self.window is not None:
                self.close_window(self.window)
            if self.remote_windows is not None:
                self.remote_windows.close_all()
            def run():
                if system_mode():  # the window only: the core keeps serving the gateway
                    GLib.idle_add(self.quit)
                    return
                with self.start_lock:
                    try:
                        info = api("/api/ping")
                        if Path(info["root"]).resolve() == ROOT.resolve():
                            api("/api/manager/shutdown", "POST")
                    except Exception:
                        pass
                    subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)
                GLib.idle_add(self.quit)
            threading.Thread(target=run, daemon=True).start()

    return Application()


def desktop():
    return create_desktop_application().run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
