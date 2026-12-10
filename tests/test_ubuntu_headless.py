"""The Ubuntu launcher on a server without a desktop (packaging/ubuntu/ubuntu_launcher.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[1] / "packaging" / "ubuntu" / "ubuntu_launcher.py"
BUILD = Path(__file__).resolve().parents[1] / "scripts" / "build_ubuntu.py"


@pytest.fixture()
def launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("ANX_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("USER", "anx")
    spec = importlib.util.spec_from_file_location("ubuntu_launcher_headless", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def run(command, **kwargs):
        calls.append(list(command))
        stdout = ""
        if command[:3] == ["systemctl", "--user", "is-active"]:
            stdout = module._active
        if command[:3] == ["systemctl", "--user", "is-enabled"]:
            stdout = "enabled"
        if command[:2] == ["loginctl", "show-user"]:
            stdout = "no"
        return subprocess.CompletedProcess(command, 0, stdout + "\n", "")

    module._active = "inactive"
    module.calls = calls
    module._real_prepare = module.prepare
    module.CORE = tmp_path / "lib/core/anx"  # the installed program (a stand-in; subprocess is faked)
    module.CORE.parent.mkdir(parents=True)
    module.CORE.write_text("#!/bin/sh\n")
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module.subprocess, "call", lambda command, **kwargs: calls.append(list(command)) or 0)
    monkeypatch.setattr(module, "prepare", lambda: calls.append(["prepare"]))
    monkeypatch.setattr(module, "desktop", lambda: calls.append(["desktop"]) or 0)
    return module


def test_no_display_prints_the_headless_commands(launcher, monkeypatch, capsys):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert launcher.main([]) == 0
    out = capsys.readouterr().out
    assert "agent-nexus join" in out and "agent-nexus service enable" in out and "ssh -L 8399" in out
    assert ["desktop"] not in launcher.calls


def test_display_without_python3_gi_is_headless_too(launcher, monkeypatch, capsys):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setitem(sys.modules, "gi", None)  # import gi -> ImportError
    assert launcher.main([]) == 0
    assert "agent-nexus service enable" in capsys.readouterr().out
    assert ["desktop"] not in launcher.calls


def test_display_with_gi_opens_the_desktop(launcher, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setitem(sys.modules, "gi", object())
    assert launcher.main([]) == 0
    assert ["desktop"] in launcher.calls


def test_anx_and_join_run_the_frozen_core(launcher, capsys):
    assert launcher.main(["anx", "status", "--json"]) == 0
    command = launcher.calls[-1]
    # the installed program itself (core/anx beside the launcher): no uv, no python, no environment
    assert command == [str(launcher.CORE), "--root", str(launcher.ROOT), "status", "--json"]
    assert Path(command[0]).parts[-2:] == ("core", "anx")
    assert launcher.main(["join", "anx1.CODE", "--agent-id", "box"]) == 0
    assert launcher.calls[-2][-4:] == ["join", "anx1.CODE", "--agent-id", "box"]
    assert "agent-nexus service enable" in capsys.readouterr().out  # not running yet: next step
    assert launcher.main(["join"]) == 1
    assert "用法" in capsys.readouterr().err


def test_service_enable_writes_enables_and_asks_for_linger(launcher, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "wait_ready", lambda timeout=300: 0)
    assert launcher.main(["service", "enable"]) == 0
    unit = launcher.unit_path().read_text()
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit and "--serve" in unit
    assert ["systemctl", "--user", "enable", "agent-nexus.service"] in launcher.calls
    assert ["loginctl", "enable-linger", "anx"] in launcher.calls
    assert ["prepare"] in launcher.calls


def test_service_status_logs_disable_and_unknown(launcher, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "api", lambda path, method="GET": {"state": "connected", "hub": "https://hub.example.test"})
    monkeypatch.setattr(launcher, "base_url", lambda: "http://127.0.0.1:8399")
    launcher._active = "active"
    assert launcher.main(["service", "status"]) == 0
    out = capsys.readouterr().out
    assert "active" in out and "connected" in out and "hub.example.test" in out
    assert launcher.main(["service", "logs", "-f"]) == 0
    assert launcher.calls[-1][:2] == ["journalctl", "--user"] and launcher.calls[-1][-1] == "-f"
    assert launcher.main(["service", "disable"]) == 0
    assert ["systemctl", "--user", "disable", "--now", "agent-nexus.service"] in launcher.calls
    assert launcher.main(["service", "explode"]) == 1
    assert launcher.main(["frobnicate"]) == 1
    assert "未知命令" in capsys.readouterr().err


def test_missing_user_bus_is_explained(launcher, monkeypatch, capsys):
    def no_bus(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "Failed to connect to bus: No medium found")
    monkeypatch.setattr(launcher.subprocess, "run", no_bus)
    monkeypatch.setattr(launcher, "install_unit", lambda: None)
    assert launcher.main(["service", "enable"]) == 1
    err = capsys.readouterr().err
    assert "systemd 用户实例" in err and "enable-linger anx" in err


def test_package_recommends_rather_than_depends_on_the_desktop():
    text = BUILD.read_text(encoding="utf-8")
    depends = next(line for line in text.splitlines() if line.startswith("Depends:"))
    recommends = next(line for line in text.splitlines() if line.startswith("Recommends:"))
    for desktop in ("python3-gi", "gir1.2-gtk-3.0", "gir1.2-webkit2-4.1", "xdg-utils"):
        assert desktop not in depends and desktop in recommends


def test_usr_bin_anx_is_the_frozen_core_and_device_commands_need_no_sudo(launcher, monkeypatch):
    """/usr/bin/anx links to the frozen core; `agent-nexus anx exec ...` runs it as the caller, without sudo."""
    text = BUILD.read_text(encoding="utf-8")
    assert '''entries["usr/bin/anx"] = (f"../lib/agent-nexus/{CORE}".encode(), SYMLINK)''' in text
    seen = []
    monkeypatch.setattr(launcher, "device_cli", lambda rest: seen.append(rest) or 0)
    assert launcher.main(["anx", "exec", "nas", "--", "uname", "-a"]) == 0
    assert seen == [["exec", "nas", "--", "uname", "-a"]]


def test_device_cli_execs_the_core_as_the_caller(launcher, monkeypatch):
    seen = []
    monkeypatch.setattr(launcher.os, "execve", lambda path, argv, env: seen.append((path, argv, env)))
    launcher.device_cli(["exec", "nas", "--", "true"])
    path, argv, env = seen[0]
    assert path == str(launcher.CORE) and argv == [path, "--root", str(launcher.ROOT), "exec", "nas", "--", "true"]
    assert "ANX_ROOT" not in env


def test_a_missing_program_is_explained(launcher, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "CORE", launcher.ROOT / "nowhere" / "anx")
    assert launcher.main(["anx", "status"]) == 1
    assert "重新安装" in capsys.readouterr().err


@pytest.fixture()
def program(tmp_path, monkeypatch, launcher):
    """The package's program folder beside the launcher: a frozen core stand-in and the first configuration."""
    here = tmp_path / "program"
    (here / "core").mkdir(parents=True)
    (here / "core/anx").write_text("#!/bin/sh\n")
    (here / "default-config.json").write_text('{"cloud": {"enabled": false}}\n')
    (here / "VERSION").write_text("9.9.9\n")
    for name, value in (("HERE", here), ("CORE", here / "core/anx"), ("TOOLS", here / "tools"),
                        ("DEFAULT_CONFIG", here / "default-config.json"), ("VERSION_FILE", here / "VERSION")):
        monkeypatch.setattr(launcher, name, value)
    monkeypatch.setattr(launcher, "prepare", launcher._real_prepare)
    return here


def test_serve_execs_the_frozen_core_with_the_root(launcher, program, monkeypatch):
    monkeypatch.setattr(launcher, "core_running", lambda root: False)
    monkeypatch.delenv("ANX_LOG_STDIO", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # serve changes the environment it execs with: restored after
    monkeypatch.setenv("ANX_ROOT", str(launcher.ROOT))
    monkeypatch.chdir(program)
    seen = []
    monkeypatch.setattr(launcher.os, "execv", lambda path, argv: seen.append((path, argv)))
    launcher.serve()
    assert seen == [(str(program / "core/anx"), [str(program / "core/anx"), "--root", str(launcher.ROOT), "serve"])]
    assert launcher.os.environ["ANX_ROOT"] == str(launcher.ROOT)
    assert launcher.os.environ["PATH"].split(launcher.os.pathsep)[0] == str(program / "tools")
    # the first configuration came from the package; nothing else was copied into the root
    assert json.loads((launcher.ROOT / "agent-nexus.json").read_text()) == {"cloud": {"enabled": False}}
    assert sorted(path.name for path in launcher.ROOT.iterdir()) == ["agent-nexus.json"]


def test_prepare_keeps_an_existing_config_and_installs_a_private_enrollment(launcher, program):
    launcher.ROOT.mkdir(parents=True)
    (launcher.ROOT / "agent-nexus.json").write_text("{\"mine\": 1}")
    (program / ".private").mkdir()
    (program / ".private/enrollment.json").write_text("{}")
    launcher.prepare()
    assert (launcher.ROOT / "agent-nexus.json").read_text() == "{\"mine\": 1}"
    assert (launcher.ROOT / ".private/enrollment.json").read_text() == "{}"
    if os.name == "posix":  # Windows has no POSIX modes
        assert (launcher.ROOT / ".private").stat().st_mode & 0o777 == 0o700
        assert (launcher.ROOT / ".private/enrollment.json").stat().st_mode & 0o777 == 0o600


def old_copy(root):
    """A root an earlier package version copied its program into (ubuntu_launcher.prepare before the frozen one)."""
    files = {"agent_nexus/cli.py": "x", "mcpm/cli.py": "x", ".venv/bin/python": "x", "builtins/device/src/server.py": "x",
             "builtins/device/logs/watchers.sqlite3": "watchers", "tools/uv": "x", "tools/python/bin/python3": "x",
             "tools/uv-cache/x": "x", "tools/muxi-p2p-agent": "x", "pyproject.toml": "x", "uv.lock": "x",
             ".installed-version": "x", "README.md": "readme", "config/client.example.json": "{}",
             "third_party/muxi-p2p/signaling/pyproject.toml": "x", "anx.sh": "x",
             # the user's: kept
             "agent-nexus.json": "{}", "secrets/cloud/device-token": "t", "plugins/mine/mcp-service.json": "{}",
             "plugins/mine/.venv/pyvenv.cfg": "x", "plugin-data/device/state.json": "{}", ".anx/logs/manager.log": "l",
             "wheels/x.whl": "w", "notes.txt": "mine"}
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(data)
    listed = [name for name in files if not name.startswith((".venv/", "tools/python/", "tools/uv-cache/",
                                                             "secrets/", "plugins/", "plugin-data/", ".anx/",
                                                             "wheels/", "notes", "builtins/device/logs"))]
    listed += ["secrets/cloud/device-token", "../outside.txt", "/etc/passwd", "plugins/mine/mcp-service.json"]
    (root / "SHA256.json").write_text(json.dumps({name: "0" for name in listed}))


def test_the_first_frozen_start_removes_the_old_program_copy_only(launcher, tmp_path):
    root = tmp_path / "old-root"
    old_copy(root)
    (tmp_path / "outside.txt").write_text("not ours")
    removed = launcher.retire_flat_copy(root, running=False)
    assert "agent_nexus" in removed and ".venv" in removed and "tools/uv-cache" in removed
    left = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
    assert left == [".anx/logs/manager.log", "agent-nexus.json", "notes.txt", "plugin-data/device/logs/watchers.sqlite3",
                    "plugin-data/device/state.json", "plugins/mine/.venv/pyvenv.cfg",
                    "plugins/mine/mcp-service.json", "secrets/cloud/device-token", "wheels/x.whl"]
    assert not (root / "tools").exists() and not (root / "config").exists() and not (root / "third_party").exists()
    assert (tmp_path / "outside.txt").read_text() == "not ours"
    assert launcher.retire_flat_copy(root, running=False) == []  # done once


def test_the_old_copy_stays_while_its_core_runs_and_never_through_a_link(launcher, tmp_path):
    root = tmp_path / "old-root"
    old_copy(root)
    assert launcher.retire_flat_copy(root, running=True) == []
    assert (root / ".venv/bin/python").is_file()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "agent_nexus").mkdir(parents=True)
    (elsewhere / "agent_nexus/keep.py").write_text("keep")
    (root / "config").rename(tmp_path / "config-moved")
    (root / "config").symlink_to(elsewhere)
    manifest = json.loads((root / "SHA256.json").read_text())
    manifest["config/agent_nexus/keep.py"] = "0"
    (root / "SHA256.json").write_text(json.dumps(manifest))
    launcher.retire_flat_copy(root, running=False)
    assert (elsewhere / "agent_nexus/keep.py").read_text() == "keep"


def test_a_checkout_or_an_unmarked_root_is_never_taken_for_an_old_copy(launcher, tmp_path):
    root = tmp_path / "checkout"
    old_copy(root)
    (root / ".installed-version").unlink()
    assert launcher.retire_flat_copy(root, running=False) == []  # agent_nexus/cli.py alone is no marker
    (root / ".installed-version").write_text("x")
    (root / ".git").mkdir()
    assert launcher.retire_flat_copy(root, running=False) == []  # a git checkout: never
    assert (root / "agent_nexus/cli.py").is_file() and (root / ".venv/bin/python").is_file()


def test_old_builtin_state_is_set_aside_when_the_frozen_plugin_already_wrote_its_own(launcher, tmp_path):
    root = tmp_path / "old-root"
    old_copy(root)
    (root / "plugin-data/device/logs").mkdir(parents=True)
    (root / "plugin-data/device/logs/watchers.sqlite3").write_text("new")
    launcher.retire_flat_copy(root, running=False)
    assert (root / "plugin-data/device/logs/watchers.sqlite3").read_text() == "new"
    aside = list((root / "plugin-data/device").glob("logs.migrated-*"))
    assert len(aside) == 1 and (aside[0] / "watchers.sqlite3").read_text() == "watchers"
    assert not (root / "builtins").exists()


def test_an_old_core_is_stale(launcher, program):
    assert launcher.stale_core({"anx": "9.9.9", "frozen": False})
    assert launcher.stale_core({"anx": "9.9.8", "frozen": True})
    assert not launcher.stale_core({"anx": "9.9.9", "frozen": True})
