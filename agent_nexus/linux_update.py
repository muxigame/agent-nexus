"""In-app updates for the system packages: the Ubuntu .deb, the Windows installer when the
core is the system service ("为所有用户安装"; a per-user Windows app updates itself through Tauri),
and the Android app's APK.

Windows: the installer (``agent-nexus_<v>_x64-setup.exe``, SHA-256 from the gateway) runs
silently for all users from a scheduled task as SYSTEM, started once with ``/Run`` -- outside the
service's process tree, since the installer stops the service -- and its post-install step
restarts the service; the task then runs ``sc start`` in case the installer did not get that far.

* check: the joined gateway's public ``/api/downloads`` names the latest ``.deb`` with its
  SHA-256; the result goes to the same ``.anx/desktop-update.json`` the Windows shell writes,
  so the settings page reads both the same way.
* apply: download the ``.deb`` to ``~/.cache/agent-nexus``, check its SHA-256, install it with
  ``pkexec apt-get install`` (the system's own password dialog), then restart: the systemd
  user service when that is how it runs, else the desktop app. Without a desktop session
  (no pkexec agent) the result carries the command to run instead. The system service (the
  core as root) runs apt in a transient unit of its own (``systemd-run --unit=agent-nexus-update
  --collect``): the package's prerm stops agent-nexus.service on an upgrade, which must not stop
  apt with it. Only an installed package is updated (``dpkg-query``, :func:`package_installed`).

Android (the app sets ``ANX_ANDROID_APP``): check finds the newest ``.apk`` the same way; apply
downloads it to ``<root>/.anx/updates`` (the app's private storage), checks its SHA-256 and
writes :data:`ANDROID_REQUEST`. Only the system's package installer can replace an app, and it
always asks the user: the app (android/, ``Updates.java``) sees the request, checks that the APK
is this app at a higher version code, and offers it (a notification, and a dialog while the
console is open) through the installer, with a FileProvider URI. An unattended round does not
download the APK (well over 100 MB) while the app reports a metered network
(:data:`ANDROID_NETWORK`, ``ConnectivityManager.isActiveNetworkMetered``); it waits for Wi-Fi, and
"立即更新" in the settings page still downloads at once. Android keeps the data folder,
and the app starts the core again after the update (``MY_PACKAGE_REPLACED``). The APK must be
signed with the same key as the installed app, or the installer refuses it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import paths
from .desktop import UPDATE_FILE

PACKAGE = "agent-nexus"
#: The private edition's package (scripts/build_ubuntu.py); either one is "the installed package".
PACKAGES = (PACKAGE, "agent-nexus-private")
#: Where the package installs the program (scripts/build_ubuntu.py LIB): the launcher and the frozen core.
PROGRAM = Path("/usr/lib/agent-nexus")
LAUNCHER = PROGRAM / "ubuntu_launcher.py"
CORE = PROGRAM / "core" / "anx"
#: The transient unit apt runs in when the core is the system service: prerm stops agent-nexus.service on an
#: upgrade, and with it everything in its cgroup; apt must not be in there.
UPDATE_UNIT = "agent-nexus-update"


class UpdateError(RuntimeError):
    pass


WINDOWS = sys.platform == "win32"
ANDROID = sys.platform == "android"
TASK = "AgentNexusUpdate"
#: Android: where the APK is downloaded (inside the data root) and the request the app reads.
ANDROID_UPDATES = Path(".anx") / "updates"
ANDROID_REQUEST = Path(".anx") / "android-install.json"
#: Android: the app's report of the active network, ``{"metered": bool}`` (CoreService keeps it current).
ANDROID_NETWORK = Path(".anx") / "android-network.json"


def android_metered(root: Path) -> bool:
    """Whether the Android app reports a metered (mobile data, hotspot) network; unknown counts as not."""
    try:
        return json.loads((Path(root) / ANDROID_NETWORK).read_text(encoding="utf-8")).get("metered") is True
    except (OSError, ValueError, AttributeError):
        return False


def windows_system() -> bool:
    """The Windows core is the system service (agent-nexus.exe --service sets ANX_SYSTEM_SERVICE)."""
    if not WINDOWS or os.environ.get("ANX_SYSTEM_SERVICE") != "1":
        return False
    from . import winsession
    return winsession.is_system()


def supported() -> bool:
    """Running from the installed Ubuntu package, as the Windows system service, or in the Android app."""
    if ANDROID:
        return bool(os.environ.get("ANX_ANDROID_APP"))
    if WINDOWS:
        return windows_system()
    return sys.platform.startswith("linux") and LAUNCHER.is_file() and package_installed()


def package_installed() -> bool:
    """dpkg has the Ubuntu package (public or private edition) installed: a copy of the program elsewhere, or a
    package removed but not purged, is not updated through apt."""
    if shutil.which("dpkg-query") is None:
        return False
    try:
        result = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${db:Status-Abbrev}\n", *PACKAGES],
                                capture_output=True, text=True, timeout=20, env=paths.clean_env())
    except (OSError, subprocess.SubprocessError):
        return False
    # dpkg-query exits 1 when one of the names is unknown; the other's line is still printed
    return any(line.split()[1:2] == ["ii"] for line in result.stdout.splitlines() if line.split()[:1] in
               ([name] for name in PACKAGES))


def _gateway(root: Path) -> str | None:
    from .join import cloud_config, hub_url
    return hub_url(cloud_config(root).get("url"))


def _write(root: Path, data: dict) -> None:
    path = Path(root) / UPDATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _version_key(text: str) -> tuple:
    parts = []
    for piece in text.replace("-", ".").split("."):
        parts.append((0, int(piece)) if piece.isdigit() else (1, piece))
    return tuple(parts)


def check(root: Path) -> dict:
    import httpx

    from . import __version__
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    gateway = _gateway(root)
    try:
        if not gateway:
            raise UpdateError("这台设备还没有加入网关，无法检查更新")
        response = httpx.get(f"{gateway}/api/downloads", timeout=20, trust_env=False)
        response.raise_for_status()
        items = response.json().get("items") or []
        if ANDROID:
            deb = next((i for i in items if i.get("id") == "android-arm64"
                        or str(i.get("filename", "")).endswith("_arm64.apk")), None)
        elif WINDOWS:
            deb = next((i for i in items if i.get("id") == "windows-x64"
                        or str(i.get("filename", "")).endswith("_x64-setup.exe")), None)
        else:
            deb = next((i for i in items if i.get("id") == "linux-deb"
                        or str(i.get("filename", "")).endswith("_amd64.deb")), None)
        if deb is None or not deb.get("version"):
            raise UpdateError("网关没有提供 Android 安装包" if ANDROID else "网关没有提供 Windows 安装包" if WINDOWS
                              else "网关没有提供 Ubuntu 安装包")
        version = str(deb["version"])
        available = _version_key(version) > _version_key(__version__)
        data = {"available": available, "version": version, "checked_at": stamp,
                "deb": {"url": deb["url"], "sha256": deb.get("sha256"), "filename": deb.get("filename"), "size": deb.get("size")}}
    except (UpdateError, httpx.HTTPError, ValueError) as exc:
        data = {"available": False, "version": None, "checked_at": stamp, "error": str(exc)[:300]}
    _write(root, data)
    return data


def _cache(deb: dict) -> tuple[Path, Path]:
    """The download folder and the installer's path in it."""
    if ANDROID:
        cache = Path(os.environ.get("ANX_ROOT") or ".") / ANDROID_UPDATES
    elif WINDOWS:
        cache = Path(os.environ.get("ANX_ROOT") or os.environ.get("ProgramData", "C:/ProgramData")) / ".anx" / "updates"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agent-nexus"
    return cache, cache / Path(str(deb.get("filename") or "agent-nexus_amd64.deb")).name


def _cached(deb: dict) -> bool:
    """The installer was downloaded before and still matches its SHA-256."""
    target = _cache(deb)[1]
    return bool(deb.get("sha256")) and target.is_file() and _sha256(target) == deb["sha256"]


def _download(deb: dict) -> Path:
    import httpx

    cache, target = _cache(deb)
    cache.mkdir(parents=True, exist_ok=True)
    name = target.name
    for old in cache.glob("agent-nexus_*"):  # earlier installers (~130 MB each) are not needed again
        if old.name != name:
            old.unlink(missing_ok=True)
    if _cached(deb):
        return target  # downloaded before (an Android install the user has not confirmed yet)
    digest = hashlib.sha256()
    with httpx.stream("GET", deb["url"], timeout=120, follow_redirects=True, trust_env=False) as response:
        response.raise_for_status()
        with target.open("wb") as handle:
            for chunk in response.iter_bytes(1 << 20):
                handle.write(chunk)
                digest.update(chunk)
    if deb.get("sha256") and digest.hexdigest() != deb["sha256"]:
        target.unlink(missing_ok=True)
        raise UpdateError("下载的安装包校验失败（SHA-256 不一致），请稍后重试")
    return target


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


SYSTEM_UNIT_FILE = Path("/usr/lib/systemd/system/agent-nexus.service")


def _restart() -> str:
    """Restart into the new version: the user service if active, else the desktop app.

    The system service (the core as root) restarts nothing itself: the package's postinst
    schedules ``--setup-system``, which waits for apt to finish and restarts the service."""
    if hasattr(os, "geteuid") and os.geteuid() == 0 and SYSTEM_UNIT_FILE.is_file() \
            and os.environ.get("ANX_ROOT", "").rstrip("/") == "/var/lib/agent-nexus":
        return "system"
    active = _user_unit_active()
    if active:
        command = "sleep 2; systemctl --user restart agent-nexus.service"
    else:
        command = "sleep 2; " + _desktop_restart_command()
    subprocess.Popen(["setsid", "sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=paths.clean_env())
    return "service" if active else "desktop"


def _systemd() -> bool:
    """systemd runs this machine (the system service's world) and systemd-run is there."""
    return Path("/run/systemd/system").is_dir() and shutil.which("systemd-run") is not None


def _privileged(unattended: bool) -> list[str] | None:
    """How to run apt-get as root here: directly, with passwordless sudo, or (interactive only) pkexec."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True,
                                                    env=paths.clean_env()).returncode == 0:
        return ["sudo", "-n"]
    if not unattended and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("pkexec"):
        return ["pkexec"]
    return None


def apply(root: Path, *, unattended: bool = False) -> dict:
    path = Path(root) / UPDATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    deb = data.get("deb")
    if not data.get("available") or not isinstance(deb, dict) or not deb.get("url"):
        raise UpdateError("没有可用的更新；先检查更新")
    if ANDROID and unattended and android_metered(Path(root)) and not _cached(deb):
        # Mobile data: the APK is large; the next round after the phone is on Wi-Fi downloads it.
        return {"installed": False, "deferred": "metered", "version": data.get("version")}
    package = _download(deb)
    if ANDROID:
        return _apply_android(Path(root), data, package, asked=not unattended)
    if WINDOWS:
        return _apply_windows(Path(root), data, package)
    command = ["apt-get", "install", "-y", "--no-install-recommends", str(package)]
    manual = f"sudo apt install -y ./{package.name}  （在 {package.parent} 目录下执行）"
    prefix = _privileged(unattended)
    if prefix is None:
        return {"installed": False, "manual": manual, "path": str(package)}
    # apt's output goes to a log file, never through pipes only this core reads: prerm stops the system service
    # and this user's cores on the upgrade (the program they run is replaced in place), and dpkg would die of
    # SIGPIPE half-way once the core is gone.
    log: Path | None = Path(root) / paths.STATE_DIR_NAME / "logs" / APT_LOG
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")  # this account's file, which apt (root) appends to
    except OSError:
        log = None
    if _systemd():
        # apt in a system unit of its own (as root: directly, or through sudo / pkexec), outside this core's
        # cgroup, so it outlives the core; --wait reports apt's exit status.
        output = [f"--property=StandardOutput=append:{log}", f"--property=StandardError=append:{log}"] if log else []
        command = ["systemd-run", f"--unit={UPDATE_UNIT}", "--collect", "--wait", "--quiet", *output,
                   "--setenv=DEBIAN_FRONTEND=noninteractive", *command]
    restart = None
    if prefix != [] and not _user_unit_active():
        # this user's desktop core is stopped by prerm, before this call returns: a watcher outside it restarts
        # the desktop once the new version is configured (a user unit is started again by postinst)
        restart = _schedule_desktop_restart(str(data.get("version") or ""))
    # apt and dpkg's maintainer scripts must not load a frozen manager's bundled libraries
    if log is not None and not _systemd():
        with log.open("a", encoding="utf-8") as handle:
            result = subprocess.run([*prefix, *command], stdin=subprocess.DEVNULL, stdout=handle,
                                    stderr=subprocess.STDOUT, text=True, env=paths.clean_env())
    else:
        result = subprocess.run([*prefix, *command], capture_output=True, text=True, env=paths.clean_env())
    if result.returncode in (126, 127):  # the password dialog was dismissed / not authorized
        return {"installed": False, "cancelled": True, "manual": manual, "path": str(package)}
    if result.returncode != 0:
        detail = result.stderr or result.stdout or ""
        if log is not None:
            try:
                detail = log.read_text(encoding="utf-8", errors="replace") or detail
            except OSError:
                pass
        raise UpdateError(f"安装失败：{detail.strip()[-300:]}")
    _write(Path(root), {"available": False, "version": data.get("version"), "checked_at": data.get("checked_at")})
    return {"installed": True, "version": data.get("version"), "restart": restart or _restart()}


#: apt's output during an in-app update (``<root>/.anx/logs``).
APT_LOG = "apt-update.log"


def _user_unit_active() -> bool:
    return subprocess.run(["systemctl", "--user", "is-active", "agent-nexus.service"], capture_output=True,
                          text=True, env=paths.clean_env()).stdout.strip() == "active"


def _desktop_restart_command() -> str:
    """Stop the desktop launcher (python3 ubuntu_launcher.py) and this root's frozen core (core/anx --root R serve),
    which a desktop started without the user unit; then the new launcher starts the new core."""
    root = os.environ.get("ANX_ROOT")
    core = (f"pkill -f {shlex.quote(f'^{re.escape(CORE.as_posix())} --root {re.escape(root)} serve')}; "
            if root else "")
    return (f"pkill -f {shlex.quote(re.escape(LAUNCHER.as_posix()))}; {core}sleep 3; "
            "nohup agent-nexus >/dev/null 2>&1 &")


def _schedule_desktop_restart(version: str) -> str:
    """Before apt runs: a detached watcher (its own session, not a child the core waits for) that restarts the
    desktop once dpkg reports ``version`` installed and configured (``ii``), and gives up after 30 minutes (a failed
    or cancelled install restarts nothing)."""
    if version:
        query = "dpkg-query -W -f=" + shlex.quote("${db:Status-Abbrev} ${Version}\\n") + " " + " ".join(PACKAGES)
        installed = shlex.quote(f"^ii +{re.escape(version)}$")
        command = (f"i=0; while [ $i -lt 900 ]; do if {query} 2>/dev/null | grep -Eq {installed}; then "
                   f"{_desktop_restart_command()} exit 0; fi; sleep 2; i=$((i+1)); done")
    else:
        command = "true"
    subprocess.Popen(["setsid", "sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=paths.clean_env())
    return "desktop"


#: The Windows service the all-users installer stops and (re)starts (desktop/src-tauri/src/system.rs).
SERVICE = "AgentNexus"


def _windows_task_command(package: Path) -> str:
    """What the update task runs: the installer, waited for, then ``sc start`` for the service.

    The installer's own post-install step (``--setup-system``) starts the service again; the
    ``sc start`` after it covers an installer that failed or was killed after it stopped the
    service (``1056``, already running, is harmless). ``start /wait`` because the installer is a
    GUI program, which ``cmd`` would not wait for otherwise."""
    return f'cmd.exe /c "start "" /wait "{package}" /S /AllUsers /UPDATE & sc.exe start {SERVICE}"'


def _apply_windows(root: Path, data: dict, package: Path) -> dict:
    """Run the installer for all users from a SYSTEM task (it stops and restarts this service).

    The task only runs through ``/Run``: its ONCE trigger is today at 00:00, already past, so it
    never fires again by itself. (A trigger a minute or two ahead as well as ``/Run`` ran the
    installer twice: the second run stopped the service again while it was still starting.)"""
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    created = subprocess.run(["schtasks", "/Create", "/TN", TASK, "/TR", _windows_task_command(package),
                              "/SC", "ONCE", "/ST", "00:00", "/RU", "SYSTEM", "/RL", "HIGHEST", "/F"],
                             capture_output=True, text=True, creationflags=hidden)
    if created.returncode != 0:
        raise UpdateError(f"无法安排安装任务：{(created.stderr or created.stdout).strip()[-200:]}")
    started = subprocess.run(["schtasks", "/Run", "/TN", TASK], capture_output=True, text=True, creationflags=hidden)
    if started.returncode != 0:
        raise UpdateError(f"无法启动安装任务：{(started.stderr or started.stdout).strip()[-200:]}")
    _write(root, {"available": False, "version": data.get("version"), "checked_at": data.get("checked_at")})
    return {"installed": True, "version": data.get("version"), "restart": "system"}


def _apply_android(root: Path, data: dict, package: Path, *, asked: bool = False) -> dict:
    """Hand the downloaded APK to the app, which offers it to the system's package installer.

    Nothing is installed yet (the user confirms in the installer), so the check result stays
    "available" until the new version runs. An automatic round leaves an existing request for the
    same APK alone (the app asks once and does not nag); "立即更新" (``asked``) writes a new
    ``asked_at``, and the app then asks again even after "稍后"."""
    request = {"path": str(package.resolve()), "version": data.get("version"),
               "sha256": (data.get("deb") or {}).get("sha256"), "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if asked:
        request["asked_at"] = request["requested_at"]
    target = Path(root) / ANDROID_REQUEST
    target.parent.mkdir(parents=True, exist_ok=True)
    if not asked:
        try:
            current = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = None
        if isinstance(current, dict) and current.get("path") == request["path"] \
                and current.get("sha256") == request["sha256"]:
            return {"installed": False, "prompted": True, "version": data.get("version"), "path": str(package),
                    "restart": "android"}
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)
    return {"installed": False, "prompted": True, "version": data.get("version"), "path": str(package),
            "restart": "android"}
