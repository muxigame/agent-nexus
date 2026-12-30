"""Where Claude Code and Codex are on this machine, looked for as the person at the screen would
run them: the device list's ``agent_runtimes`` and the 终端 page's tool chips.

Looking only in this process's PATH missed them:

* On Windows the client runs as the system service (SYSTEM). Its PATH has none of the user's
  folders, so an npm install (``%APPDATA%\\npm\\codex.cmd``) was invisible. The user's own
  environment comes from their logon (:func:`winsession.environment`).
* The ChatGPT / Codex desktop app ships its own ``codex`` inside the app -- on Windows in its
  MSIX package under ``C:\\Program Files\\WindowsApps\\OpenAI.Codex_*\\app\\resources`` -- which
  is on no PATH at all, not even the user's. It is a complete Codex CLI (``codex --version``).
* macOS apps started from the Dock do not get the shell's PATH (Homebrew, nvm, ~/.local/bin).
* OpenAI's standalone installer (the 终端 page's 安装 Codex) puts it in the user's own folder:
  ``%LOCALAPPDATA%\\Programs\\OpenAI\\Codex\\bin`` on Windows, ``~/.local/bin`` elsewhere.
* On Ubuntu the core is the root system service: its environment is root's (HOME=/root, systemd's
  PATH), while chats and terminals run as the 执行账户 (agent_nexus/accounts.py). Looking there
  reported Claude Code / Codex as missing on every Ubuntu desktop; the account's own HOME is used.
* npm's global folder may be moved with ``prefix=`` in ``~/.npmrc`` (no sudo for ``npm i -g``), and
  pnpm keeps its global bin in ``~/.local/share/pnpm``.

Results are cached for ten minutes: the manager asks on every catalog refresh.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import sys
import time

NAMES = ("claude", "codex")
CACHE_S = 600.0
WINDOWS = sys.platform == "win32"
_cache: tuple[float, object, dict[str, dict]] | None = None  # (when, whose view, result)


def user_env(root=None) -> dict[str, str]:
    """This process's environment, or (as a system service) the environment of the user chats run as:
    on Windows the logged-on user's (winsession.user_session); on Linux, only when ``root`` is given, the 执行账户 of that root (a root core).

    Without ``root`` Linux keeps this process's environment: the hub and the MCP link fall back to this for a
    process that runs as the core itself, and must never get another user's HOME (root would write root-owned
    files into their ~/.claude). Read-only lookups (the device block, the 终端 chips) pass the root or an env."""
    if root is not None and not WINDOWS and sys.platform.startswith("linux"):
        account = _linux_account(root)
        if account is not None:
            return account.env()
    if WINDOWS:
        try:
            from . import winsession
            if winsession.is_system():
                session = winsession.user_session()
                if session:
                    return winsession.environment(int(session["uid"]))
        except Exception:
            pass
    from . import paths
    return paths.clean_env()  # it starts the user's CLIs: never with a frozen core's library path


def _linux_account(root):
    """The account a root core runs chats and terminals as (``accounts.terminal``), or None."""
    try:
        from . import accounts
        if not accounts.switching_supported():
            return None
        return accounts.effective(root, "terminal")
    except Exception:
        return None


def npmrc_prefix(home: str) -> str | None:
    """``prefix=`` of ``~/.npmrc``: where ``npm i -g`` puts commands when the user moved it."""
    try:
        with open(os.path.join(home, ".npmrc"), encoding="utf-8", errors="replace") as handle:
            match = re.search(r"^\s*prefix\s*=\s*(.+?)\s*$", handle.read(), re.MULTILINE)
    except OSError:
        return None
    if not match:
        return None
    value = match.group(1).strip("\"'").replace("${HOME}", home)
    return home + value[1:] if value.startswith("~") else value


def _path_of(env: dict[str, str]) -> str:
    return next((value for key, value in env.items() if key.upper() == "PATH"), "")


def _version_key(path: str) -> tuple:
    """``OpenAI.Codex_26.1117.3838.0_x64__…`` -> (26, 1117, 3838, 0): the newest package first."""
    match = re.search(r"_(\d+(?:\.\d+)+)_", os.path.basename(path.rstrip("\\/")))
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def candidates(name: str, env: dict[str, str]) -> list[tuple[str, str]]:
    """(path, how it got there) to try after the PATH, most likely first."""
    found: list[tuple[str, str]] = []
    if WINDOWS:
        home = env.get("USERPROFILE") or ""
        appdata = env.get("APPDATA") or (os.path.join(home, "AppData", "Roaming") if home else "")
        local = env.get("LOCALAPPDATA") or (os.path.join(home, "AppData", "Local") if home else "")
        if appdata:
            found.append((os.path.join(appdata, "npm", f"{name}.cmd"), "npm"))
        if home:
            found += [(os.path.join(home, ".local", "bin", f"{name}.exe"), "native"),
                      (os.path.join(home, "scoop", "shims", f"{name}.exe"), "scoop"),
                      (os.path.join(home, ".bun", "bin", f"{name}.exe"), "bun")]
        if local:
            if name == "codex":
                found.append((os.path.join(local, "Programs", "OpenAI", "Codex", "bin", "codex.exe"), "native"))
            found += [(os.path.join(local, "Microsoft", "WinGet", "Links", f"{name}.exe"), "winget"),
                      (os.path.join(local, "pnpm", f"{name}.cmd"), "pnpm")]
        if name == "codex":
            apps = os.path.join(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files",
                                "WindowsApps")
            packages = glob.glob(os.path.join(apps, "OpenAI.Codex_*")) + glob.glob(os.path.join(apps, "OpenAI.ChatGPT*"))
            for package in sorted(packages, key=_version_key, reverse=True):
                found.append((os.path.join(package, "app", "resources", "codex.exe"), "app"))
        return found
    home = env.get("HOME") or os.path.expanduser("~")
    folders = ["/opt/homebrew/bin", "/usr/local/bin", f"{home}/.local/bin", f"{home}/.npm-global/bin",
               f"{home}/.bun/bin", f"{home}/.volta/bin", f"{home}/bin", f"{home}/.local/share/pnpm"]
    prefix = npmrc_prefix(home)
    if prefix and f"{prefix}/bin" not in folders:
        folders.insert(3, f"{prefix}/bin")
    nvm = sorted(glob.glob(f"{home}/.nvm/versions/node/*/bin"),
                 key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.split("/node/")[-1])[:3]), reverse=True)
    found += [(f"{folder}/{name}", "npm" if ".nvm" in folder or "npm" in folder else "path") for folder in folders + nvm]
    if name == "claude":
        found.append((f"{home}/.claude/local/claude", "native"))
    if name == "codex" and sys.platform == "darwin":
        for app in ("/Applications/Codex.app", f"{home}/Applications/Codex.app", "/Applications/ChatGPT.app"):
            found += [(f"{app}/Contents/Resources/codex", "app"), (f"{app}/Contents/Resources/bin/codex", "app")]
    return found


def find(name: str, env: dict[str, str] | None = None) -> dict:
    """{available, path_known, path, source, on_path}: ``on_path`` when the user can type the name."""
    env = env if env is not None else user_env()
    path = shutil.which(name, path=_path_of(env) or None)
    if path:
        return {"available": True, "path_known": True, "path": path, "source": "path", "on_path": True}
    for candidate, source in candidates(name, env):
        try:
            usable = os.path.isfile(candidate) and (WINDOWS or os.access(candidate, os.X_OK))
        except OSError:
            usable = False
        if usable:
            return {"available": True, "path_known": True, "path": candidate, "source": source, "on_path": False}
    return {"available": False, "path_known": False}


def codex_signed_in(env: dict[str, str] | None = None) -> bool | None:
    """Whether the screen user has signed Codex in: ``$CODEX_HOME/auth.json`` (``~/.codex``).
    None when it cannot tell (credentials kept in the OS keyring instead of the file)."""
    env = env if env is not None else user_env()
    home = env.get("USERPROFILE" if WINDOWS else "HOME") or os.path.expanduser("~")
    codex_home = env.get("CODEX_HOME") or os.path.join(home, ".codex")
    try:
        if os.path.isfile(os.path.join(codex_home, "auth.json")):
            return True
        with open(os.path.join(codex_home, "config.toml"), encoding="utf-8", errors="replace") as handle:
            if re.search(r'^\s*cli_auth_credentials_store\s*=\s*"(keyring|auto)"', handle.read(), re.M):
                return None
    except OSError:
        pass
    return False


def runtimes(*, fresh: bool = False, root=None, env: dict[str, str] | None = None) -> dict[str, dict]:
    """``find`` for Claude Code and Codex as the chat's user would run them (``env``: that user's
    environment, default :func:`user_env`), cached for ten minutes."""
    global _cache
    # each view (this process / a root's 执行账户 / a given env) is cached on its own: one never answers for another
    key: object = ("env", env.get("HOME"), _path_of(env)) if env is not None else ("root", str(root)) \
        if root is not None else None
    if not fresh and _cache is not None and _cache[1] == key and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[2]
    if env is None:
        env = user_env(root) if root is not None else user_env()
    result = {name: find(name, env) for name in NAMES}
    if result["codex"].get("available"):
        result["codex"]["signed_in"] = codex_signed_in(env)
    _cache = (time.monotonic(), key, result)
    return result
