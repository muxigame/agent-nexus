"""The P2P tunnel agent on Windows: a stable program path and its firewall rule (docs/design.md 9.10).

Windows Firewall asks about ``muxi-p2p-agent.exe`` the first time it listens, and remembers the
answer per program path. Started from the versioned runtime (``runtime\\<tag>\\tools``), every update
was a new program, so the dialog came back after each one. :func:`launch_path` starts it from
``<root>\\tools\\p2p`` instead, copied there from the runtime when the content changed: one path for
good, the question at most once, and the allow rule (desktop/src-tauri/src/firewall.rs) names it.

* Installed (the core is the ``AgentNexus`` service, SYSTEM): ``--setup-system`` makes that folder
  inside the Administrators-only ``tools`` and adds the rule; the folder is used only once it has
  said so (``HKLM\\Software\\AgentNexus`` ``P2PProtected``), else the runtime's copy. Before each
  start of the agent the service itself puts the rule for that very program back when it is missing
  or a block rule stands against it (:func:`ensure`), so Windows never has to ask.
* A core its user runs is not elevated: 设置 › 允许 P2P 通过防火墙 starts ``agent-nexus.exe
  --allow-firewall`` through UAC (:func:`request`). Never on its own: only that click asks.

Elsewhere (macOS, Linux, Android) nothing changes.
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

RULE_NAME = "Agent Nexus P2P"   # firewall.rs RULE_NAME
EXE = "muxi-p2p-agent.exe"
FILES = (EXE, "msquic.dll")     # firewall.rs FILES: the agent and the QUIC library next to it
MARK_KEY = r"Software\AgentNexus"
MARK_VALUE = "P2PProtected"     # system.rs P2P_VALUE
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def stable_dir(root: Path) -> Path:
    return Path(root) / "tools" / "p2p"


def system_service() -> bool:
    """The core is the all-users system service (agent-nexus.exe --service sets it)."""
    return os.environ.get("ANX_SYSTEM_SERVICE") == "1"


def system_dir_trusted() -> bool:
    """``--setup-system`` made ``tools\\p2p`` afresh inside the locked-down ``tools`` (HKLM: only
    administrators write there)."""
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, MARK_KEY) as key:
            return winreg.QueryValueEx(key, MARK_VALUE)[0] == 1
    except OSError:
        return False


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def same_file(source: Path, target: Path) -> bool:
    """Same size and modification time (copy2 keeps it), else the same bytes."""
    try:
        a, b = source.stat(), target.stat()
    except OSError:
        return False
    if a.st_size != b.st_size:
        return False
    if a.st_mtime_ns == b.st_mtime_ns:
        return True
    try:
        return _digest(source) == _digest(target)
    except OSError:
        return False


def _replace(source: Path, target: Path) -> None:
    """``source`` to ``target`` through ``<target>.new`` and a rename; a ``target`` in use (a running
    agent, a loaded DLL: renamed, not overwritten) goes to ``<target>.old`` first -- or
    ``<target>.<pid>.old`` while an earlier ``.old`` is itself still in use (:func:`_sweep` takes both)."""
    staged = target.with_name(target.name + ".new")
    old = target.with_name(target.name + ".old")
    staged.unlink(missing_ok=True)
    import shutil
    shutil.copy2(source, staged)
    try:
        os.replace(staged, target)
        return
    except OSError:
        pass
    try:
        old.unlink(missing_ok=True)
    except OSError:
        old = target.with_name(f"{target.name}.{os.getpid()}.old")
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        if target.exists():
            os.replace(target, old)
        os.replace(staged, target)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _sweep(folder: Path) -> None:
    """Leftovers of earlier replacements (an ``.old`` held then is free now)."""
    for path in folder.glob("*.old"):
        try:
            path.unlink()
        except OSError:
            pass


def sync(source_exe: Path, folder: Path) -> tuple[Path, list[str]]:
    """:data:`FILES` from ``source_exe``'s folder into ``folder`` where they changed; the agent there
    and the names copied."""
    folder.mkdir(parents=True, exist_ok=True)
    _sweep(folder)
    copied = []
    for name in FILES:
        source = source_exe.parent / (source_exe.name if name == EXE else name)
        target = folder / name
        if source.is_file() and not same_file(source, target):
            _replace(source, target)
            copied.append(name)
    return folder / EXE, copied


def launch_path(exe: str | None, root: Path | None, *, platform: str | None = None,
                system: bool | None = None, trusted=system_dir_trusted) -> str | None:
    """The program to start for ``exe`` (:func:`agent_nexus.p2p.binary`): on Windows the copy in
    :func:`stable_dir`, refreshed when the runtime's changed; ``exe`` itself elsewhere, for an
    explicit ``ANX_MUXI_P2P``, for the service before ``--setup-system`` vouched for the folder, and
    whenever the copy fails (the agent still runs; Windows only asks again)."""
    if not exe or root is None or (platform or sys.platform) != "win32" or os.environ.get("ANX_MUXI_P2P"):
        return exe
    folder = stable_dir(root)
    source = Path(exe)
    if source.name.lower() != EXE or source.parent == folder:
        return exe
    if (system_service() if system is None else system) and not trusted():
        log.info("p2p: %s not set up by --setup-system yet; the agent runs from %s", folder, source.parent)
        return exe
    try:
        target, copied = sync(source, folder)
    except OSError as error:
        log.warning("p2p: cannot copy the agent to %s (%s); it runs from %s", folder, error, source.parent)
        return exe
    if copied:
        log.info("p2p: %s copied to %s", ", ".join(copied), folder)
    return str(target)


# -- the rule's state, the service's own repair and the UAC request (设置 › P2P 防火墙) --

#: The local rules, one string each ("v2.33|Action=Allow|Active=TRUE|Dir=In|App=C:\\...|Name=...|");
#: every user may read them, and at once (listing them through PowerShell takes seconds).
RULES_KEY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"


def read_rules() -> list[str]:
    import winreg
    rules = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RULES_KEY) as key:
        for index in range(winreg.QueryInfoKey(key)[1]):
            value = winreg.EnumValue(key, index)[1]
            if isinstance(value, str):
                rules.append(value)
    return rules


def parse_rules(rules: list[str], program: str) -> tuple[bool, list[str]]:
    """Whether an enabled inbound allow rule named :data:`RULE_NAME` is there for ``program``, and the
    names of the enabled inbound block rules on it (Windows' own dialog leaves them; a block rule wins
    over any allow)."""
    allowed, blocked = False, []
    for rule in rules:
        fields = dict(part.split("=", 1) for part in rule.split("|") if "=" in part)
        if (fields.get("Dir") != "In" or fields.get("Active", "").upper() != "TRUE"
                or os.path.expandvars(fields.get("App", "")).lower() != program.lower()):
            continue
        name = fields.get("Name", "")
        if fields.get("Action") == "Allow":
            allowed = allowed or name == RULE_NAME
        elif fields.get("Action") == "Block" and name not in blocked:
            blocked.append(name)
    return allowed, blocked


def status(program: Path) -> dict:
    """``GET /api/p2p/firewall`` for the program the agent runs from."""
    if sys.platform != "win32":
        return {"supported": False}
    view = {"supported": True, "rule": RULE_NAME, "program": str(program), "system": system_service(),
            "allowed": None, "blocked": []}
    try:
        view["allowed"], view["blocked"] = parse_rules(read_rules(), str(program))
    except OSError as error:
        log.debug("p2p firewall status: %s", error)
    return view


def _netsh(*args: str) -> tuple[int, str]:
    out = subprocess.run(["netsh", "advfirewall", "firewall", *args], capture_output=True, timeout=60,
                         check=False, creationflags=NO_WINDOW)
    return out.returncode, (out.stdout + out.stderr).decode("oem" if os.name == "nt" else "utf-8", "replace").strip()


def allow(program: Path) -> bool:
    """The service (SYSTEM) allows its agent: every inbound rule on exactly that program goes, block
    rules included, then the one allow rule is added (firewall.rs ``add_args``)."""
    try:
        _netsh("delete", "rule", "name=all", "dir=in", f"program={program}")  # none yet: exit 1, fine
        code, output = _netsh("add", "rule", f"name={RULE_NAME}", f"program={program}", "dir=in", "action=allow",
                              "enable=yes", "profile=any", "edge=no")
    except (OSError, subprocess.SubprocessError) as error:
        code, output = 1, str(error)
    if code != 0:
        log.warning("p2p: the firewall rule for %s was not added: %s", program, output[-300:])
        return False
    log.info("p2p: Windows Firewall allows %s", program)
    return True


def ensure(program: str) -> None:
    """Before the agent starts: the service puts a missing or blocked rule right (others cannot)."""
    if sys.platform != "win32" or not system_service():
        return
    view = status(Path(program))
    if view["allowed"] is False or view["blocked"]:
        allow(Path(program))


def verb_args(root: Path, add: bool) -> str:
    """The elevated command line: the verb and this core's root (the administrator who approves may be
    someone else, whose own data folder is not this one)."""
    folder = str(root)
    # backslashes before the closing quote are doubled (CommandLineToArgvW reads 2n of them as n): a
    # drive root stays ``C:\`` (``C:`` alone would mean that drive's current directory)
    tail = len(folder) - len(folder.rstrip("\\"))
    folder += "\\" * tail
    return f'{"--allow-firewall" if add else "--remove-firewall"} --root "{folder}"'


PENDING = "pending"


def run_elevated(app: Path, parameters: str, timeout_s: float = 120.0, foreground: bool = False) -> int | str | None:
    """``app parameters`` through UAC (ShellExecuteEx ``runas``), waited for: its exit code, ``None``
    when the person declined (ERROR_CANCELLED) or it could not start, :data:`PENDING` when it is still
    running after ``timeout_s`` (its exit code would read STILL_ACTIVE, 259). ``foreground``: the prompt opens in
    front even though no window of this process is (Windows otherwise only blinks a taskbar button)."""
    import ctypes
    from ctypes import wintypes

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    SEE_MASK_NOCLOSEPROCESS, SEE_MASK_NO_CONSOLE = 0x40, 0x8000
    info = SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(SHELLEXECUTEINFOW), fMask=SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NO_CONSOLE,
                             lpVerb="runas", lpFile=str(app), lpParameters=parameters, nShow=0)
    shell32, kernel32 = ctypes.windll.shell32, ctypes.windll.kernel32
    if foreground:
        ctypes.windll.user32.GetForegroundWindow.restype = wintypes.HWND
        info.hwnd = ctypes.windll.user32.GetForegroundWindow()
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return None
    try:
        WAIT_TIMEOUT = 0x102
        if kernel32.WaitForSingleObject(info.hProcess, int(timeout_s * 1000)) == WAIT_TIMEOUT:
            return PENDING
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return code.value
    finally:
        kernel32.CloseHandle(info.hProcess)


def request(root: Path, program: Path, add: bool) -> dict:
    """``POST /api/p2p/firewall {action: allow|remove}``: the owner clicked. The service does it itself;
    a core its user runs asks through Windows' UAC prompt."""
    if sys.platform != "win32":
        return {"ok": False, "error": "只有 Windows 需要设置防火墙", "code": "unsupported"}
    if system_service():
        if not add:
            return {"ok": False, "error": "系统服务会自动保持这条规则", "code": "system"}
        return {"ok": True} if allow(program) else {"ok": False, "error": "防火墙规则没有添加成功", "code": "failed"}
    from . import desktop
    app = desktop.desktop_app()
    if app is None:
        return {"ok": False, "error": "找不到 Agent Nexus 桌面程序（agent-nexus.exe）", "code": "no_app"}
    code = run_elevated(app, verb_args(root, add))
    if code is None:
        return {"ok": False, "cancelled": True, "error": "没有获得管理员授权", "code": "cancelled"}
    if code == PENDING:
        return {"ok": False, "pending": True, "error": "还在等待管理员授权或仍在执行，稍后刷新查看规则状态", "code": "pending"}
    if code != 0:
        return {"ok": False, "error": f"防火墙规则没有{'添加' if add else '删除'}成功（退出码 {code}）", "code": "failed"}
    return {"ok": True}
