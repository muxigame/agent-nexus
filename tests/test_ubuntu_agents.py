"""The agent chat on Ubuntu, where the core is the root system service and chats run as the 执行账户.

The 对话 page itself is the same on every platform (agent_nexus/static/local/app.js); what differed was
where the root core looked for Claude Code / Codex (root's HOME and systemd's PATH) and that an npm CLI
found off that PATH could not find its node.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from agent_nexus import accounts, agent_cli, terminal
from agent_nexus.agents import registry

posix = pytest.mark.skipif(os.name == "nt", reason="the Ubuntu system service")


@pytest.fixture(autouse=True)
def _fresh_runtimes(monkeypatch):
    """``runtimes`` keeps a module-wide cache: no test leaves its tmp-path CLIs there for the next."""
    monkeypatch.setattr(agent_cli, "_cache", None)


def touch(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def account_for(home):
    return accounts.Account("someone", os.getuid(), os.getgid(), str(home), "/bin/bash", [os.getgid()])


@posix
def test_a_root_core_looks_in_the_run_as_users_home(tmp_path, monkeypatch):
    """Ubuntu reported Claude Code / Codex as missing (device list, 终端 chips) while the chat found them."""
    home = tmp_path / "home" / "someone"
    codex = touch(home / ".local" / "bin" / "codex")
    monkeypatch.setattr(agent_cli, "WINDOWS", False)
    monkeypatch.setattr(agent_cli.sys, "platform", "linux")
    monkeypatch.setattr(accounts, "switching_supported", lambda: True)
    asked = []
    monkeypatch.setattr(accounts, "effective", lambda root, purpose: asked.append((root, purpose)) or account_for(home))
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setenv("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")

    env = agent_cli.user_env(tmp_path / "root")
    assert env["HOME"] == str(home) and env["USER"] == "someone"
    assert asked == [(tmp_path / "root", "terminal")]
    found = agent_cli.runtimes(fresh=True, root=tmp_path / "root")["codex"]
    assert found["available"] and found["path"] == str(codex)


@posix
def test_without_a_switch_it_is_this_processs_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_cli, "WINDOWS", False)
    monkeypatch.setattr(agent_cli.sys, "platform", "linux")
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert agent_cli.user_env(tmp_path)["HOME"] == str(tmp_path)
    monkeypatch.setattr(accounts, "switching_supported", lambda: True)
    monkeypatch.setattr(accounts, "effective", lambda root, purpose: None)  # accounts.terminal = root
    assert agent_cli.user_env(tmp_path)["HOME"] == str(tmp_path)


@posix
def test_npmrc_prefix_and_pnpm_are_searched(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_cli, "WINDOWS", False)
    monkeypatch.setattr(agent_cli.sys, "platform", "linux")
    home = tmp_path / "home"
    (home).mkdir()
    (home / ".npmrc").write_text("registry=https://registry.example\nprefix=~/.npm-packages\n")
    env = {"PATH": "/nonexistent", "HOME": str(home)}
    claude = touch(home / ".npm-packages" / "bin" / "claude")
    assert agent_cli.find("claude", env)["path"] == str(claude)
    claude.unlink()
    pnpm = touch(home / ".local" / "share" / "pnpm" / "claude")
    assert agent_cli.find("claude", env)["path"] == str(pnpm)


def npm_install(folder, interpreter="anx-fake-node", body=None):
    """An nvm-style install: ``node`` (here ``interpreter``) and an ``#!/usr/bin/env node`` CLI next to it."""
    touch(folder / interpreter, body or '#!/bin/sh\necho fake-node 22.11.0\n')
    return touch(folder / "claude", f"#!/usr/bin/env {interpreter}\n")


@posix
def test_cli_folder_goes_on_path_after_the_private_anx(tmp_path):
    cli = npm_install(tmp_path / ".nvm" / "versions" / "node" / "v22.11.0" / "bin")
    folder = str(cli.parent)
    env = {"PATH": "/anx/shim:/usr/bin:/bin"}
    registry.cli_folder_on_path(env, str(cli), after=1, windows=False)
    assert env["PATH"] == f"/anx/shim:{folder}:/usr/bin:/bin"
    registry.cli_folder_on_path(env, str(cli), after=1, windows=False)
    assert env["PATH"].count(".nvm") == 1  # once: the interpreter is on the PATH now
    bare = {"PATH": "/usr/bin"}
    registry.cli_folder_on_path(bare, "codex", windows=False)  # a bare name: nothing to add
    assert bare == {"PATH": "/usr/bin"}


@posix
def test_cli_folder_goes_on_path_only_for_the_interpreter_next_to_it(tmp_path):
    """Not wider than the bug: a native binary (an app's resource folder with its own helpers), a script whose
    interpreter the PATH already has, or one with no interpreter beside it leave the PATH alone."""
    app = tmp_path / "Codex.app" / "Contents" / "Resources"
    native = touch(app / "codex", "\x7fELF binary")
    touch(app / "node", "#!/bin/sh\n")
    on_path = touch(tmp_path / "global" / "claude", "#!/usr/bin/env sh\n")
    touch(tmp_path / "global" / "sh", "#!/bin/sh\n")
    lonely = touch(tmp_path / "lonely" / "claude", "#!/usr/bin/env anx-fake-node\n")
    for binary in (native, on_path, lonely):
        env = {"PATH": "/usr/bin:/bin"}
        registry.cli_folder_on_path(env, str(binary), windows=False)
        assert env == {"PATH": "/usr/bin:/bin"}, binary
    flags = npm_install(tmp_path / "flags")
    flags.write_text("#!/usr/bin/env -S NODE_OPTIONS=--x anx-fake-node --no-warnings\n")
    env = {"PATH": "/usr/bin"}
    registry.cli_folder_on_path(env, str(flags), windows=False)
    assert env["PATH"] == f"{flags.parent}:/usr/bin"


@posix
def test_an_npm_cli_off_the_path_finds_the_node_next_to_it(tmp_path):
    """``#!/usr/bin/env node`` of an nvm install: with systemd's PATH, ``env`` found no node."""
    cli = npm_install(tmp_path / ".nvm" / "versions" / "node" / "v22.11.0" / "bin")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    code, out = registry.run_capture([str(cli), "--version"], env)
    assert code == 0 and "fake-node 22.11.0" in out
    assert env["PATH"] == "/usr/bin:/bin"  # the caller's env is left as it was


@posix
def test_the_terminal_chips_version_of_an_npm_cli_off_the_path(tmp_path, monkeypatch):
    """The 终端 chip's ``--version`` (a real process): the node next to the CLI, as the terminal's account too."""
    cli = npm_install(tmp_path / ".nvm" / "versions" / "node" / "v22.11.0" / "bin")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert terminal._version_of(str(cli), ("--version",)) == "22.11.0"
    account = account_for(tmp_path)
    if os.geteuid() == 0:  # the uid switch itself needs root (the system service)
        monkeypatch.setattr(account, "env", lambda base=None: {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
        assert terminal._version_of(str(cli), ("--version",), account) == "22.11.0"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() != 0, reason="switching users needs a root core")
def test_the_version_probe_runs_as_the_account_not_root():
    try:
        import pwd  # POSIX only: Windows has no pwd module (the test is skipped there)

        nobody = pwd.getpwnam("nobody")
    except KeyError:
        pytest.skip("no nobody user")
    base = Path(tempfile.mkdtemp(prefix="anx-probe-"))
    try:
        base.chmod(0o777)
        out = base / "uid.txt"
        folder = base / ".nvm" / "versions" / "node" / "v22.11.0" / "bin"
        cli = npm_install(folder, body=f'#!/bin/sh\nid -u > {out}\necho fake-node 22.11.0\n')
        for part in (base / ".nvm", base / ".nvm" / "versions", base / ".nvm" / "versions" / "node",
                     folder.parent, folder):
            part.chmod(0o755)
        account = accounts.Account("nobody", nobody.pw_uid, nobody.pw_gid, str(base), "/bin/sh", [nobody.pw_gid])
        assert terminal._version_of(str(cli), ("--version",), account) == "22.11.0"
        assert out.read_text().strip() == str(nobody.pw_uid)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@posix
def test_terminal_chips_look_and_probe_as_the_terminals_account(tmp_path, monkeypatch):
    home = tmp_path / "home"
    codex = touch(home / ".local" / "bin" / "codex")
    account = account_for(home)
    seen = {}

    def fake_runtimes(*, fresh=False, root=None, env=None):
        seen["env"] = env
        return {"claude": {"available": False}, "codex": {"available": True, "path": str(codex), "on_path": False,
                                                          "source": "path", "signed_in": True}}

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"codex-cli 0.162.0\n", b"")

    monkeypatch.setattr(agent_cli, "runtimes", fake_runtimes)
    monkeypatch.setattr(terminal, "CLI_CATALOG", tuple(item for item in terminal.CLI_CATALOG if item[0] == "codex"))
    monkeypatch.setattr(terminal.subprocess, "run", fake_run)
    clis = terminal.detect_clis(account)
    assert seen["env"]["HOME"] == str(home)
    assert clis and clis[0]["path"] == str(codex) and clis[0]["version"] == "0.162.0"
    (argv, kwargs), = calls
    assert argv[0] == str(codex) and kwargs["user"] == account.uid and kwargs["env"]["HOME"] == str(home)


def test_windows_all_users_chips_keep_the_screen_users_lookup(tmp_path, monkeypatch):
    """Windows all-users: the lookup is still agent_cli.user_env (winsession), not the run-as env (core tools first)."""
    seen = {}

    def fake_runtimes(*, fresh=False, root=None, env=None):
        seen["env"] = env
        return {"claude": {"available": False}, "codex": {"available": False}}

    monkeypatch.setattr(agent_cli, "runtimes", fake_runtimes)
    monkeypatch.setattr(terminal, "CLI_CATALOG", ())
    session_account = accounts.Account("someone", 0, 0, str(tmp_path), "", [], session=1)
    terminal.detect_clis(session_account)
    assert seen == {"env": None}


@posix
def test_user_env_without_a_root_stays_this_processs(tmp_path, monkeypatch):
    """The hub / MCP link fallback (a process that runs as the core itself) never gets the 执行账户's HOME."""
    monkeypatch.setattr(agent_cli, "WINDOWS", False)
    monkeypatch.setattr(agent_cli.sys, "platform", "linux")
    monkeypatch.setattr(accounts, "switching_supported", lambda: True)
    monkeypatch.setattr(accounts, "effective", lambda root, purpose: account_for(tmp_path / "someone"))
    monkeypatch.setenv("ANX_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("HOME", "/root")
    assert agent_cli.user_env()["HOME"] == "/root"
    assert agent_cli.user_env(tmp_path / "root")["HOME"] == str(tmp_path / "someone")


def test_each_view_of_the_runtimes_is_cached_on_its_own(tmp_path, monkeypatch):
    """A lookup for one user's env (the 终端 chips) never answers for another's (the device block)."""
    monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [])
    one = touch(tmp_path / "one" / ("codex.exe" if os.name == "nt" else "codex"))
    other = tmp_path / "other"
    other.mkdir()
    assert agent_cli.runtimes(env={"PATH": str(one.parent), "HOME": "a"})["codex"]["available"]
    assert not agent_cli.runtimes(env={"PATH": str(other), "HOME": "b"})["codex"]["available"]
    assert agent_cli.runtimes(env={"PATH": str(one.parent), "HOME": "a"})["codex"]["available"]


@posix
async def test_a_chat_runs_an_npm_cli_off_the_path_with_anx_first(tmp_path, monkeypatch):
    """Runs.start: the anx folder first, then the CLI's folder (its node), then the system PATH; the CLI starts."""
    from agent_nexus.agents.runner import Runs

    fakes = Path(__file__).parent / "fixtures" / "fake_agents"
    folder = tmp_path / ".nvm" / "versions" / "node" / "v22.11.0" / "bin"
    seen = tmp_path / "path.txt"
    touch(folder / "anx-fake-node", f'#!/bin/sh\nprintf %s "$PATH" > {seen}\nexec {sys.executable} "$@"\n')
    codex = touch(folder / "codex", "#!/usr/bin/env anx-fake-node\n" + (fakes / "fake_codex.py").read_text())
    anx = tmp_path / "anx"
    anx.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    runs = Runs(registry.builtin_definitions(), tmp_root=tmp_path / "tmp", stop_grace_s=3)
    try:
        opened = await runs.open({"kind": "codex", "workdir": str(work), "prompt": "hi", "permission": "ask"},
                                 binary=str(codex), run_as=None, path_first=[str(anx)])
        cursor, events, deadline = 0, [], time.monotonic() + 15
        while time.monotonic() < deadline and not any(e["type"] == "status" and e["state"] in ("done", "failed")
                                                      for e in events):
            result = await runs.read({"rid": opened["rid"], "cursor": cursor, "wait": 1})
            events += result["events"]
            cursor = result["cursor"]
        assert events and events[-1]["state"] == "done", json.dumps(events, ensure_ascii=False)[:2000]
        assert seen.read_text().split(":")[:4] == [str(anx), str(folder), "/usr/bin", "/bin"]
    finally:
        runs.close_all()


def test_the_local_console_offers_the_chat_on_every_platform():
    """No platform gate: the Ubuntu window (WebKitGTK) loads the same local console as the Windows app."""
    app = (Path(__file__).resolve().parents[1] / "agent_nexus" / "static" / "local" / "app.js").read_text(encoding="utf-8")
    assert '{ path: "/chat", label: "对话"' in app and '"/chat": (route) => chatPage(' in app
    assert "platform" not in app.split("const NAV")[1].split("];")[0]
