"""Install the built desktop app the way a user gets it and check the program runs frozen (docs/design.md §9.5.1).

Windows (``windows SETUP.exe``, elevated, on a throwaway machine: ``ANX_EPHEMERAL_INSTALLER_SMOKE=1``): a silent
install of the NSIS installer (``/S``; machine-wide, its ``--setup-system`` unpacks the runtime and registers the
service), then:

* ``agent-nexus.exe`` is in Program Files and nothing was installed for the user alone;
* ``%ProgramData%\\AgentNexus\\runtime\\<current>\\core\\anx.exe`` exists, and nothing under the root is a Python
  environment (``.venv``, ``pyvenv.cfg``, ``uv-cache``, ``tools\\python``): no app builds one;
* the service ``AgentNexus`` answers ``/api/ping`` as a system service, from that frozen core and that root;
* the ``anx`` forwarder the installer put in ``<install dir>\\bin`` reaches it (``anx status``);
* the uninstaller removes the install folder and the service.

With ``--previous OLD-SETUP.exe`` (0.8.77, the last one that installs for one user) it then goes the way of such an
installation, over the data the first part left in ``%ProgramData%``: the old version installed and running without
administrator rights; its updater's run of the new installer, without them too, which updates it in place with no
prompt; the installer that update kept, run with them, which leaves the service with the user's data and nothing of
the per-user installation.

macOS (``macos APP``): an unsigned/ad hoc ``.app`` carries the frozen core in ``Contents/Resources/runtime`` (and no
Python environment); the app itself (``Contents/MacOS``, ``ANX_ROOT`` a temporary root) starts that core in place
until ``/api/ping`` answers from a frozen core whose process is inside the bundle, and nothing is unpacked into the
root (no ``runtime/``); the core alone serves a temporary root the same way; and ``codesign --verify --deep
--strict`` accepts the bundle (every Mach-O inside it signed).

Ubuntu (``ubuntu``, as root after ``apt-get install ./agent-nexus_*.deb`` in a clean container): the package
installed the frozen program under ``/usr/lib/agent-nexus`` (``core/anx`` an ELF, ``/usr/bin/anx`` a link to it, no
``runtime/``, no Python environment); ``/usr/bin/anx --version`` prints the package's version; ``agent-nexus
--serve`` (the launcher on the distro's python3) serves a temporary root until ``/api/ping`` answers from a frozen
core and the frozen device plugin runs; and nothing under ``/usr/lib/agent-nexus`` changed (no file, mode or link
written by the first run).

Standard library only (Python 3.10, Ubuntu 22.04's), no imports from the repository. Exits 1 with the reason on the first failure.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

#: Never under an installed root or inside the app: a Python environment some app built or shipped.
ENVIRONMENT_MARKERS = (".venv", "pyvenv.cfg", "uv-cache")


class SmokeError(RuntimeError):
    pass


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def get(url: str, timeout: float = 2) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except (OSError, ValueError):
        return None


def wait(predicate, timeout: float, step: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def no_environment(base: Path, skip: tuple[str, ...] = ()) -> None:
    """Nothing under ``base`` is a Python environment (the old layouts' .venv, uv cache or bundled CPython).
    ``skip``: top-level folders left out (after a start, ``.anx`` may hold uv's cache for user-installed plugins)."""
    found = [path for path in base.rglob("*") if path.name in ENVIRONMENT_MARKERS
             and path.relative_to(base).parts[0] not in skip]
    found += [path for path in (base / "tools" / "python",) if path.exists()]
    if found:
        raise SmokeError("a Python environment where none may be: " + ", ".join(map(str, found[:10])))


def set_port(root: Path, port: int) -> None:
    """The root's manager port: a free one, so the smoke never meets another server."""
    config = root / "agent-nexus.json"
    data = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
    data.setdefault("manager", {})["port"] = port
    config.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def serve(core: Path, root: Path, timeout: float, check=None, command: list[str] | None = None) -> dict:
    """Run ``core --root root serve`` (or ``command`` with ANX_ROOT=root) until /api/ping answers from a frozen core
    serving ``root``, run ``check(port)`` while it does, then shut it down. Returns the ping."""
    port = free_port()
    set_port(root, port)
    env = {key: value for key, value in os.environ.items() if key not in ("ANX_ROOT", "MCPM_ROOT")}
    log_path = root.parent / f"{root.name}-serve.log"
    with open(log_path, "wb") as log:
        process = subprocess.Popen(command or [str(core), "--root", str(root), "serve"], stdout=log,
                                   stderr=subprocess.STDOUT, env=dict(env, ANX_ROOT=str(root)) if command else env)
        try:
            ping: dict = {}

            def answered() -> bool:
                nonlocal ping
                ping = get(f"http://127.0.0.1:{port}/api/ping") or {}
                if process.poll() is not None:
                    raise SmokeError(f"serve exited with {process.returncode}\n" + tail(log_path))
                return ping.get("frozen") is True

            if not wait(answered, timeout):
                raise SmokeError(f"/api/ping did not answer from a frozen core within {timeout:.0f}s (last: {ping})\n"
                                 + tail(log_path))
            if Path(ping.get("root", "")).resolve() != root.resolve():
                raise SmokeError(f"/api/ping answered for another root: {ping.get('root')}")
            if check is not None:
                check(port)
            return ping
        finally:
            subprocess.run([str(core), "--root", str(root), "shutdown"], capture_output=True, timeout=90, env=env,
                           check=False)
            try:
                process.wait(60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(10)


def process_command(pid: int) -> str:
    """The executable (Windows) or command line (macOS) of process ``pid``."""
    if sys.platform == "win32":
        done = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {int(pid)}).Path"],
                              capture_output=True, text=True, timeout=60, check=False)
    else:
        done = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="], capture_output=True, text=True,
                              timeout=30, check=False)
    return done.stdout.strip()


def start_app(app: list[str], root: Path, core: Path, timeout: float) -> dict:
    """Start the desktop app (its bootstrap, as a user's start runs it) with ``ANX_ROOT=root`` until ``/api/ping``
    answers from a frozen core serving ``root`` whose process is ``core``; then end the app and the core."""
    port = json.loads((root / "agent-nexus.json").read_text(encoding="utf-8-sig"))["manager"]["port"]
    env = {key: value for key, value in os.environ.items() if key not in ("ANX_ROOT", "MCPM_ROOT")}
    log_path = root.parent / f"{root.name}-app.log"
    with open(log_path, "wb") as log:
        process = subprocess.Popen(app, stdout=log, stderr=subprocess.STDOUT, env=dict(env, ANX_ROOT=str(root)))
        ping: dict = {}
        ours = False
        try:
            def answered() -> bool:
                nonlocal ping
                ping = get(f"http://127.0.0.1:{port}/api/ping") or {}
                if process.poll() is not None and not ping:
                    raise SmokeError(f"the app exited with {process.returncode}\n" + tail(log_path)
                                     + "\n" + tail(root / ".anx" / "logs" / "startup.log"))
                return ping.get("frozen") is True

            if not wait(answered, timeout):
                raise SmokeError(f"the app's core did not answer /api/ping within {timeout:.0f}s (last: {ping})\n"
                                 + tail(log_path))
            if Path(ping.get("root", "")).resolve() != root.resolve():
                raise SmokeError(f"the app's core answered for another root: {ping.get('root')}")
            running = process_command(int(ping.get("pid") or 0))
            if str(core.resolve()).lower() not in running.lower() and str(core).lower() not in running.lower():
                raise SmokeError(f"the app's core is not {core}: {running!r}")
            ours = True
            return ping
        finally:
            process.kill()
            process.wait(30)
            try:
                subprocess.run([str(core), "--root", str(root), "shutdown"], capture_output=True, timeout=90, env=env,
                               check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            if not wait(lambda: get(f"http://127.0.0.1:{port}/api/ping") is None, 60 if ours else 3, 1) \
                    and ping.get("pid"):
                # not the expected core (or it would not stop): end the one that answered
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(ping["pid"]))], capture_output=True,
                                   check=False)
                else:
                    try:
                        os.kill(int(ping["pid"]), 9)
                    except OSError:
                        pass


def tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def where_installed(local: Path) -> str:
    """What a silent install left, for a failure message: the uninstall registrations and the usual folders."""
    found = []
    try:
        import winreg
        for hive, name in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
            base = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
            try:
                with winreg.OpenKey(hive, base) as key:
                    for index in range(winreg.QueryInfoKey(key)[0]):
                        sub = winreg.EnumKey(key, index)
                        with winreg.OpenKey(key, sub) as entry:
                            try:
                                display = winreg.QueryValueEx(entry, "DisplayName")[0]
                            except OSError:
                                continue
                            if "Agent Nexus" in str(display):
                                values = {}
                                for value in ("InstallLocation", "UninstallString"):
                                    try:
                                        values[value] = winreg.QueryValueEx(entry, value)[0]
                                    except OSError:
                                        pass
                                found.append(f"{name}\\{sub}: {values}")
            except OSError:
                pass
    except ImportError:
        pass
    candidates = [local / "Agent Nexus", local / "Programs" / "Agent Nexus",
                  Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Agent Nexus",
                  Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "AgentNexus", local / "AgentNexus"]
    found += [f"{path} exists" for path in candidates if path.exists()]
    own = sorted(str(path.relative_to(local)) for path in (local / "AgentNexus").rglob("*") if path.is_file())
    found += [f"files of the user alone: {own[:20]}"] if own else []
    return "found: " + ("; ".join(found) if found else "nothing")


def service_state(name: str = "AgentNexus") -> str:
    """The service's state as ``sc query`` names it (``RUNNING``); empty when it is not registered."""
    done = subprocess.run(["sc.exe", "query", name], capture_output=True, text=True, timeout=30, check=False)
    line = next((line for line in done.stdout.splitlines() if "STATE" in line), "")
    return line.split()[-1] if done.returncode == 0 and line else ""


def run_restricted(command: list[str], timeout: float | None) -> int | None:
    """``command`` as a program its user starts without administrator rights (a Safer "normal user" token: the CI
    machines have no UAC, so every process there is elevated); its exit code, None without ``timeout``: not waited."""
    import ctypes
    from ctypes import wintypes

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("numbers", wintypes.DWORD * 8), ("wShowWindow", wintypes.WORD),
                    ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p), ("handles", wintypes.HANDLE * 3)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD),
                    ("dwThreadId", wintypes.DWORD)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    SAFER_SCOPEID_USER, SAFER_LEVELID_NORMALUSER, SAFER_LEVEL_OPEN = 2, 0x20000, 1
    level, token, process = wintypes.HANDLE(), wintypes.HANDLE(), PROCESS_INFORMATION()
    startup = STARTUPINFOW(cb=ctypes.sizeof(STARTUPINFOW))
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
    if not (advapi32.SaferCreateLevel(SAFER_SCOPEID_USER, SAFER_LEVELID_NORMALUSER, SAFER_LEVEL_OPEN,
                                      ctypes.byref(level), None)
            and advapi32.SaferComputeTokenFromLevel(level, None, ctypes.byref(token), 0, None)
            and advapi32.CreateProcessAsUserW(token, None, line, None, None, False, 0, None, None,
                                              ctypes.byref(startup), ctypes.byref(process))):
        raise SmokeError(f"{command[0]} did not start without administrator rights: "
                         f"{ctypes.WinError(ctypes.get_last_error())}")
    if timeout is None:
        return None
    if kernel32.WaitForSingleObject(process.hProcess, int(timeout * 1000)):
        raise SmokeError(f"still running after {timeout:.0f}s: {command}")
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(process.hProcess, ctypes.byref(code))
    return code.value


def registry_value(hive: str, key: str, name: str) -> str | None:
    import winreg
    try:
        with winreg.OpenKey(getattr(winreg, hive), key) as opened:
            return str(winreg.QueryValueEx(opened, name)[0])
    except OSError:
        return None


def _block(program: Path) -> None:
    """The rule Windows' own dialog leaves when nobody with rights answers it."""
    subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule", "name=muxi-p2p-agent.exe", "dir=in",
                    "action=block", "enable=yes", f"program={program}"], check=True, capture_output=True, timeout=60)


def firewall_rules(p2p_firewall, program: Path, old: Path, foreign: Path) -> None:
    """The installer allowed the tunnel agent and cleared the rules of an older copy, not another product's;
    and the service's own repair (it runs before the agent starts) works with the real netsh."""
    def state(path: Path):
        return p2p_firewall.parse_rules(p2p_firewall.read_rules(), str(path))

    for path, wanted, what in ((program, (True, []), "the tunnel agent is not simply allowed"),
                               (old, (False, []), "an older copy's block rule was left"),
                               (foreign, (False, ["muxi-p2p-agent.exe"]), "another product's rule was touched")):
        if state(path) != wanted:
            raise SmokeError(f"firewall: {what}: {path} {state(path)}")
    _block(program)
    if state(program) != (True, ["muxi-p2p-agent.exe"]) or not p2p_firewall.allow(program) or state(program) != (True, []):
        raise SmokeError(f"firewall: the repair left {state(program)} on {program}")
    if state(foreign) != (False, ["muxi-p2p-agent.exe"]):
        raise SmokeError("firewall: the repair touched another product's rule")


def windows(setup: Path, timeout: float) -> dict:
    if os.environ.get("ANX_EPHEMERAL_INSTALLER_SMOKE") != "1":
        raise SmokeError("this installs and removes the system service: only on a throwaway machine "
                         "(ANX_EPHEMERAL_INSTALLER_SMOKE=1)")
    local = Path(os.environ["LOCALAPPDATA"])
    install = Path(os.environ["ProgramW6432"]) / "Agent Nexus"
    root = Path(os.environ["ProgramData"]) / "AgentNexus"
    setup_log = root / ".anx" / "logs" / "setup-system.log"
    if service_state() or install.exists() or root.exists():
        raise SmokeError(f"Agent Nexus is already on this machine; {where_installed(local)}")
    report: dict = {"setup": str(setup)}
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from agent_nexus import p2p_firewall
    old = local / "AgentNexus" / "runtime" / "0.8.1-old" / "tools" / p2p_firewall.EXE  # the rule only: no file needed
    foreign = Path(os.environ["SystemDrive"] + "\\") / "Games" / p2p_firewall.EXE
    _block(old)
    _block(foreign)
    started = time.monotonic()
    result = subprocess.run([str(setup), "/S"], timeout=900, check=False)
    report["install_s"] = round(time.monotonic() - started, 1)
    if result.returncode != 0:
        raise SmokeError(f"the installer exited with {result.returncode}")
    if not (install / "agent-nexus.exe").is_file():
        raise SmokeError(f"no agent-nexus.exe in {install} after the silent install; {where_installed(local)}")
    if any((local / name).exists() for name in ("Agent Nexus", "Programs/Agent Nexus", "AgentNexus")):
        raise SmokeError(f"something was installed for the user alone; {where_installed(local)}")
    report["install"] = str(install)
    current = root / "runtime" / "current"
    if not current.is_file():
        raise SmokeError(f"--setup-system left no {current}\n" + tail(setup_log))
    tag = current.read_text(encoding="utf-8").strip()
    core = root / "runtime" / tag / "core" / "anx.exe"
    if not core.is_file():
        raise SmokeError(f"the installed runtime has no frozen core: {core}")
    if not (root / "runtime" / tag / ".anx-runtime-complete").is_file():
        raise SmokeError(f"runtime {tag} is not marked complete")
    report.update(root=str(root), runtime=tag)
    config = root / "agent-nexus.json"
    if not config.is_file():
        raise SmokeError(f"no first configuration {config}")
    port = (json.loads(config.read_text(encoding="utf-8-sig")).get("manager") or {}).get("port", 8399)
    ping: dict = {}

    def answered() -> bool:
        nonlocal ping
        ping = get(f"http://127.0.0.1:{port}/api/ping") or {}
        return ping.get("frozen") is True

    started = time.monotonic()
    if not wait(answered, timeout):
        raise SmokeError(f"the service ({service_state() or 'not registered'}) did not answer /api/ping within "
                         f"{timeout:.0f}s (last: {ping})\n" + tail(setup_log)
                         + "\n" + tail(root / ".anx" / "logs" / "startup.log"))
    report["ping_s"] = round(time.monotonic() - started, 1)
    if service_state() != "RUNNING" or ping.get("system_service") is not True:
        raise SmokeError(f"the core is not the system service: {service_state()!r}, {ping}")
    if Path(ping.get("root", "")).resolve() != root.resolve():
        raise SmokeError(f"the service answered for another root: {ping.get('root')}")
    running = process_command(int(ping.get("pid") or 0))
    if str(core).lower() not in running.lower():
        raise SmokeError(f"the service's core is not {core}: {running!r}")
    no_environment(root, skip=(".anx", "plugins"))  # uv's own dirs for user plugins aside
    forwarder = install / "bin" / "anx.exe"
    if not forwarder.is_file():
        raise SmokeError(f"--install-cli left no forwarder at {forwarder}")
    status = subprocess.run([str(forwarder), "status"], capture_output=True, text=True, timeout=60, check=False,
                            env={key: value for key, value in os.environ.items() if key != "ANX_ROOT"})
    if status.returncode != 0:
        raise SmokeError(f"anx status through the forwarder exited {status.returncode}: "
                         f"{status.stdout[-500:]!r} {status.stderr[-500:]!r}")
    report["forwarder_status"] = True
    agent = p2p_firewall.stable_dir(root) / p2p_firewall.EXE
    report["p2p_agent"] = agent.is_file()
    if (root / "runtime" / tag / "tools" / p2p_firewall.EXE).is_file() and not agent.is_file():
        raise SmokeError(f"--setup-system did not put the runtime's tunnel agent at {agent}\n" + tail(setup_log))
    firewall_rules(p2p_firewall, agent, old, foreign)
    report["firewall"] = True
    uninstaller = install / "uninstall.exe"
    if not uninstaller.is_file():
        raise SmokeError(f"no {uninstaller}")
    subprocess.run([str(uninstaller), "/S"], timeout=300, check=False)
    # the NSIS uninstaller re-runs itself from %TEMP% and returns at once: wait for it to finish
    if not wait(lambda: not (install / "agent-nexus.exe").exists() and not service_state(), 180, 1):
        raise SmokeError(f"the uninstaller left {install / 'agent-nexus.exe'} or the service ({service_state()!r})")
    if any(p2p_firewall.parse_rules(p2p_firewall.read_rules(), str(agent))):
        raise SmokeError(f"the uninstaller left a firewall rule on {agent}")
    report["uninstalled"] = True
    return report


def upgrade(setup: Path, previous: Path, timeout: float) -> dict:
    """A per-user installation of the ``previous`` version becomes the system service (see the module's text)."""
    from agent_nexus import __version__, system_install
    local, machine = Path(os.environ["LOCALAPPDATA"]), Path(os.environ["ProgramData"]) / "AgentNexus"
    # The data is where the user once put it (``--root``), and the usual folder holds an old copy of it.
    install, usual, root = local / "Programs" / "Agent Nexus", local / "AgentNexus", local.parent / "anx smoke client"
    app = install / "agent-nexus.exe"
    uninstall, run = (rf"Software\Microsoft\Windows\CurrentVersion\{name}" for name in (r"Uninstall\Agent Nexus", "Run"))
    report: dict = {"previous": str(previous)}
    code = run_restricted([str(previous), "/S", "/CurrentUser"], 600)
    if code != 0 or not app.is_file():
        raise SmokeError(f"{previous.name} was not installed for the user ({code}); {where_installed(local)}")
    # What a joined device has; its core neither connects nor updates here.
    port = free_port()
    root.mkdir()
    shutil.copy2(usual / "agent-nexus.json", root)
    set_port(root, port)
    config = json.loads((root / "agent-nexus.json").read_text(encoding="utf-8-sig"))
    config.setdefault("cloud", {})["enabled"] = False
    config.setdefault("desktop", {})["update"] = {"mode": "off"}
    (root / "agent-nexus.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    token = Path("secrets") / "cloud" / "device-token"
    for where, text in ((usual, "left behind"), (root, "in use")):
        (where / token).parent.mkdir(parents=True, exist_ok=True)
        (where / token).write_text(text, encoding="utf-8")
    start = ["--autostart", "--root", str(root)]

    def answering(version: str, where: Path, service: bool) -> dict:
        ping: dict = {}

        def answered() -> bool:
            nonlocal ping
            ping = get(f"http://127.0.0.1:{port}/api/ping") or {}
            return ping.get("anx") == version and ping.get("root", "").lower() == str(where).lower()

        if not wait(answered, timeout) or (ping.get("system_service") is True) is not service:
            raise SmokeError(f"no core {version} for {where} on port {port} (last: {ping}); service "
                             f"{service_state()!r}; {where_installed(local)}\n"
                             + "\n".join(tail(base / ".anx" / "logs" / name) for base in (root, machine)
                                         for name in ("startup.log", "setup-system.log")))
        return ping

    old = previous.name.split("_")[1]
    run_restricted([str(app), *start], None)
    answering(old, root, False)

    # The updater of that version: its core stopped, the new installer started with the window's own arguments.
    started = time.monotonic()
    code = run_restricted([str(setup), "/S", "/R", "/UPDATE", "/ARGS", *start], 600)
    if code != 0:
        raise SmokeError(f"the update of the per-user installation exited with {code}; {where_installed(local)}")
    answering(__version__, root, False)
    report["update_s"] = round(time.monotonic() - started, 1)
    kept = local / system_install.SETUP
    if service_state() or registry_value("HKEY_LOCAL_MACHINE", uninstall, "DisplayVersion"):
        raise SmokeError(f"an update without administrator rights went machine-wide; {where_installed(local)}")
    if registry_value("HKEY_CURRENT_USER", uninstall, "DisplayVersion") != __version__ or not kept.is_file() \
            or kept.stat().st_size != setup.stat().st_size:
        raise SmokeError(f"the per-user installation was not updated in place, or {kept} was not kept; "
                         f"{where_installed(local)}")

    # What the core then starts through UAC (system_install.offer); it goes on answering until it is told to stop.
    started = time.monotonic()
    result = subprocess.run(f'"{kept}" {system_install.ARGUMENTS}', timeout=900, check=False)
    if result.returncode != 0:
        raise SmokeError(f"{kept} exited with {result.returncode}; {where_installed(local)}")
    answering(__version__, machine, True)
    report["convert_s"] = round(time.monotonic() - started, 1)
    setup_log = machine / ".anx" / "logs" / "setup-system.log"
    if service_state() != "RUNNING" or (machine / token).read_text(encoding="utf-8") != "in use":
        raise SmokeError(f"the service ({service_state()!r}) has not taken over the user's data\n" + tail(setup_log))
    # The installer starts the service whatever became of --setup-system, so ask that itself.
    said = setup_log.read_text(encoding="utf-8", errors="replace")
    if not 0 <= said.rfind("removing the per-user installation") < said.rfind("is running (root"):
        raise SmokeError(f"--setup-system did not get to its end\n{tail(setup_log)}")
    left = {"app": app.exists(), "uninstall": registry_value("HKEY_CURRENT_USER", uninstall, "UninstallString"),
            "autostart": registry_value("HKEY_CURRENT_USER", run, "Agent Nexus"),
            "PATH": str(install).lower() in (registry_value("HKEY_CURRENT_USER", "Environment", "Path") or "").lower()}
    if any(left.values()):
        raise SmokeError(f"the per-user installation is still there: {left}")
    shortcut = Path(os.environ["ProgramData"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if not registry_value("HKEY_LOCAL_MACHINE", run, "Agent Nexus") or not list(shortcut.rglob("Agent Nexus.lnk")):
        raise SmokeError(f"no machine-wide start entry or shortcut below {shortcut}")
    # The window the installer started last removes the kept installer (it needs a desktop to start on).
    report["package_removed"] = wait(lambda: not kept.exists(), 60, 1)
    return report


def macos(app: Path, timeout: float) -> dict:
    runtime = app / "Contents" / "Resources" / "runtime"
    core = runtime / "core" / "anx"
    if not core.is_file() or not os.access(core, os.X_OK):
        raise SmokeError(f"{app} does not carry an executable frozen core at {core}")
    no_environment(runtime)
    report: dict = {"app": str(app)}
    import plistlib
    with open(app / "Contents" / "Info.plist", "rb") as handle:
        executable = app / "Contents" / "MacOS" / plistlib.load(handle)["CFBundleExecutable"]
    with tempfile.TemporaryDirectory(prefix="anx-installer-smoke-") as scratch:
        # the app itself, run in place: its bootstrap starts the bundle's core and unpacks nothing into the root
        root = Path(scratch) / "app-root"
        root.mkdir()
        shipped = runtime / "default-config.json"
        config = json.loads(shipped.read_text(encoding="utf-8")) if shipped.is_file() else {}
        config.setdefault("manager", {})["port"] = free_port()
        (root / "agent-nexus.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        started = time.monotonic()
        start_app([str(executable)], root, core, timeout)
        report["app_ping_s"] = round(time.monotonic() - started, 1)
        if (root / "runtime").exists():
            raise SmokeError(f"the app unpacked a runtime into the root: {root / 'runtime'}")
        no_environment(root, skip=(".anx", "plugins"))
        root = Path(scratch) / "root"
        root.mkdir()
        started = time.monotonic()
        serve(core, root, timeout)
        report["ping_s"] = round(time.monotonic() - started, 1)
        no_environment(root, skip=(".anx", "plugins"))
    # nothing the core ran may have written into the bundle (it would break the seal checked next)
    no_environment(runtime)
    verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)],
                            capture_output=True, text=True, check=False)
    if verify.returncode != 0:
        raise SmokeError("codesign --verify --deep --strict failed:\n" + verify.stderr[-2000:])
    report["codesign_verified"] = True
    return report


#: The Ubuntu package's program folder and commands (scripts/build_ubuntu.py).
UBUNTU_PROGRAM = Path("/usr/lib/agent-nexus")
UBUNTU_ANX = Path("/usr/bin/anx")
UBUNTU_LAUNCHER = Path("/usr/bin/agent-nexus")


def snapshot(base: Path) -> dict:
    """Every path under ``base``: its kind, mode, and content hash (files) or target (links)."""
    import hashlib
    found = {}
    for directory, directories, files in os.walk(base):
        for name in directories + files:
            path = Path(directory) / name
            info = path.lstat()
            if path.is_symlink():
                found[str(path.relative_to(base))] = ("link", os.readlink(path))
            elif path.is_dir():
                found[str(path.relative_to(base))] = ("dir", info.st_mode)
            else:
                found[str(path.relative_to(base))] = ("file", info.st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
    return found


def device_running(port: int, timeout: float) -> None:
    """The frozen device plugin runs under the manager (from the read-only program folder)."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/services", headers={"X-ANX": "1"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    status: dict = {}

    def running() -> bool:
        nonlocal status
        try:
            with opener.open(request, timeout=5) as response:
                status = {s.get("name"): s.get("status") for s in json.loads(response.read()).get("services", [])}
        except (OSError, ValueError):
            return False
        return status.get("device") == "running"

    if not wait(running, timeout, 1):
        raise SmokeError(f"the device plugin is not running: {status}")


def ubuntu(program: Path, timeout: float) -> dict:
    core = program / "core" / "anx"
    data = core.read_bytes()[:20] if core.is_file() else b""
    if not (data[:4] == b"\x7fELF" and os.access(core, os.X_OK)):
        raise SmokeError(f"the package installed no frozen Linux core at {core}")
    if Path(os.path.realpath(UBUNTU_ANX)) != core.resolve():
        raise SmokeError(f"{UBUNTU_ANX} does not lead to the frozen core ({os.path.realpath(UBUNTU_ANX)})")
    if (program / "runtime").exists():
        raise SmokeError(f"{program / 'runtime'}: the old source runtime is still installed")
    no_environment(program)
    report: dict = {"program": str(program)}
    before = snapshot(program)
    version = subprocess.run([str(UBUNTU_ANX), "--version"], capture_output=True, text=True, timeout=60, check=False)
    expected = (program / "VERSION").read_text(encoding="utf-8").strip()
    if version.returncode != 0 or expected not in version.stdout:
        raise SmokeError(f"anx --version exited {version.returncode}: {version.stdout!r} {version.stderr[-500:]!r} "
                         f"(expected {expected})")
    report["version"] = expected
    with tempfile.TemporaryDirectory(prefix="anx-installer-smoke-") as scratch:
        root = Path(scratch) / "root"
        root.mkdir()
        # the launcher's first-start step: the package's default-config.json becomes the root's configuration
        prepared = subprocess.run([str(UBUNTU_LAUNCHER), "--prepare"], capture_output=True, text=True, timeout=60,
                                  env=dict(os.environ, ANX_ROOT=str(root)), check=False)
        config = root / "agent-nexus.json"
        if prepared.returncode != 0 or not config.is_file() \
                or config.read_bytes() != (program / "default-config.json").read_bytes():
            raise SmokeError(f"agent-nexus --prepare did not give the root the package's first configuration: "
                             f"{prepared.returncode} {prepared.stderr[-500:]!r}")
        started = time.monotonic()
        # the launcher on the distro's python3, as the desktop's user unit and the system service start it
        serve(core, root, timeout, check=lambda port: device_running(port, timeout),
              command=[str(UBUNTU_LAUNCHER), "--serve"])
        report["ping_s"] = round(time.monotonic() - started, 1)
        no_environment(root, skip=(".anx", "plugins"))
        if not (root / "plugin-data" / "device").is_dir():
            raise SmokeError("the frozen device plugin kept no state under the root's plugin-data")
    after = snapshot(program)
    if after != before:
        changed = sorted(set(before.items()) ^ set(after.items()))
        raise SmokeError(f"the first run wrote under {program}: {changed[:10]}")
    report["program_unchanged"] = True
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("platform", choices=["windows", "macos", "ubuntu"])
    parser.add_argument("path", type=Path, nargs="?", help="windows: the NSIS setup exe; macos: the .app; ubuntu: the "
                                                           "installed program folder (default /usr/lib/agent-nexus)")
    parser.add_argument("--previous", type=Path, help="windows: the setup exe of 0.8.77, to upgrade from as well")
    parser.add_argument("--timeout", type=float, default=180, help="seconds to wait for /api/ping")
    args = parser.parse_args(argv)
    try:
        if args.platform == "ubuntu":
            report = ubuntu(args.path or UBUNTU_PROGRAM, args.timeout)
        elif args.path is None:
            parser.error("the installer or app is required")
        else:
            report = (windows if args.platform == "windows" else macos)(args.path.resolve(), args.timeout)
            if args.previous:
                report["upgrade"] = upgrade(args.path.resolve(), args.previous.resolve(), args.timeout)
    except (SmokeError, OSError, subprocess.SubprocessError) as error:
        print(f"installer smoke failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
