"""The hidden verbs a frozen build runs instead of ``python -m`` / copied scripts, and every re-exec site's argv.

A real PyInstaller build is not made here (CI's frozen-smoke job does that). The frozen program is stood in for by
a shell script at ``<runtime>/core/anx`` that runs this interpreter's ``-m agent_nexus.cli``: with ``sys.frozen``
and ``sys.executable`` pointed at it, the code paths are the frozen ones and the verbs really run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_nexus import __version__, cli, paths

PROJECT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
posix = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in frozen program is a sh script")


@pytest.fixture
def frozen(monkeypatch, tmp_path):
    """A fake frozen runtime; returns its ``anx``."""
    root = tmp_path / "data"
    runtime = root / "runtime" / "0.9.0-abcd1234"
    exe = runtime / "core" / ("anx.exe" if sys.platform == "win32" else "anx")
    (exe.parent / "_internal").mkdir(parents=True)
    (runtime / paths.RUNTIME_MARKER).write_text("0.9.0-abcd1234")
    exe.write_text("#!/bin/sh\n"
                   f"PYTHONPATH={PROJECT}${{PYTHONPATH:+:$PYTHONPATH}} exec '{PYTHON}' -m agent_nexus.cli \"$@\"\n")
    exe.chmod(0o755)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(exe.parent / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe.resolve()


def test_version(capsys):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"anx {__version__}"
    with pytest.raises(SystemExit) as done:
        cli.build_parser().parse_args(["--version"])
    assert done.value.code == 0


def test_self_check_reports_the_version_and_imports():
    done = subprocess.run([PYTHON, "-m", "agent_nexus.cli", "self-check"], capture_output=True, text=True,
                          timeout=180, cwd=PROJECT)
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert done.returncode == 0 and result["ok"] is True, result
    assert result["version"] == __version__ and result["frozen"] is False and result["failed"] == {}
    assert set(result["optional_missing"]) <= set(cli._self_check_optional())


def test_self_check_fails_on_a_missing_required_module(monkeypatch, capsys):
    monkeypatch.setattr(cli, "SELF_CHECK_REQUIRED", ("agent_nexus.paths", "agent_nexus_no_such_module"))
    monkeypatch.setattr(cli, "_self_check_optional", lambda platform=sys.platform: ("another_missing_module",))
    assert cli.main(["self-check"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert list(result["failed"]) == ["agent_nexus_no_such_module"] and result["ok"] is False
    assert list(result["optional_missing"]) == ["another_missing_module"]


def test_self_check_requires_ca_certificates_for_the_default_tls_context(monkeypatch, capsys):
    """A frozen macOS 0.8.48 trusted no CA at all (its OpenSSL looked under the build machine's Python.framework):
    the gateway's wss failed with SSLCertVerificationError. self-check -- run by CI's frozen smoke and by the
    installer -- fails on that now."""
    import ssl
    monkeypatch.setattr(cli, "SELF_CHECK_REQUIRED", ("agent_nexus.paths",))
    monkeypatch.setattr(cli, "_self_check_optional", lambda platform=sys.platform: ())
    assert cli.main(["self-check"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tls"]["ok"] is True and (result["tls"]["ca_certs"] > 0 or result["tls"]["capath_certs"] > 0)

    missing = "/Library/Frameworks/Python.framework/Versions/3.12/etc/openssl"
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(
        None, None, "SSL_CERT_FILE", missing + "/cert.pem", "SSL_CERT_DIR", missing + "/certs"))

    class Empty:
        def get_ca_certs(self):
            return []
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: Empty())
    assert cli.main(["self-check"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and "tls" in result["failed"]
    assert result["tls"]["ca_certs"] == 0 and result["tls"]["openssl_cafile"] == missing + "/cert.pem"


def test_self_check_shows_the_cause_under_a_wrapped_import_error(monkeypatch, capsys, tmp_path):
    """fastmcp re-raises a broken dependency as "server support is not installed": the cause is what matters."""
    (tmp_path / "anx_wrapped_mod.py").write_text(
        "try:\n    import anx_broken_dep\nexcept ImportError as exc:\n"
        "    raise ImportError('support is not installed') from exc\n")
    (tmp_path / "anx_broken_dep.py").write_text("raise ImportError('dlopen libssl.3.dylib: image not found')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(cli, "SELF_CHECK_REQUIRED", ("anx_wrapped_mod",))
    monkeypatch.setattr(cli, "_self_check_optional", lambda platform=sys.platform: ())
    assert cli.main(["self-check"]) == 1
    message = json.loads(capsys.readouterr().out)["failed"]["anx_wrapped_mod"]
    assert message.startswith("ImportError: support is not installed")
    assert "libssl.3.dylib" in message


def test_optional_platform_modules():
    assert "agent_nexus.vnc_dxgi" in cli._self_check_optional("win32") and "winpty" in cli._self_check_optional("win32")
    assert "agent_nexus.vnc_mac" in cli._self_check_optional("darwin")
    assert "Xlib" in cli._self_check_optional("linux") and "pystray" in cli._self_check_optional("linux")


def test_hidden_verbs_dispatch_before_argparse(monkeypatch):
    from agent_nexus import session_helper
    from agent_nexus.agents import approve_mcp
    from agent_nexus.agents.api import fileops
    seen = []
    monkeypatch.setattr(session_helper, "main", lambda: seen.append("helper") or 7)
    monkeypatch.setattr(approve_mcp, "main", lambda argv: seen.append(("approve", argv)) or 0)
    monkeypatch.setattr(fileops, "main", lambda: seen.append("fileops") or 0)
    assert cli.main(["session-helper"]) == 7
    assert cli.main(["approve-mcp", "--url", "http://127.0.0.1:1/a"]) == 0
    assert cli.main(["__fileops"]) == 0
    assert seen == ["helper", ("approve", ["--url", "http://127.0.0.1:1/a"]), "fileops"]
    help_text = cli.build_parser().format_help()
    assert not any(verb in help_text for verb in cli.HIDDEN_COMMANDS)


def test_source_argv_is_unchanged(tmp_path, monkeypatch):
    """From source every site starts what it started before (a dev checkout, today's releases, Android)."""
    from agent_nexus import integrate, remote, session_helper
    from agent_nexus.agents import mcp_link
    python = paths.console_python()
    assert remote.external_command(tmp_path, "nas", "bash") == [
        python, "-m", "agent_nexus.cli", "--root", str(tmp_path), "term", "nas", "--shell", "bash"]
    calls = []
    account = type("A", (), {"env": lambda self: {}, "popen_args": lambda self: {}})()
    mcp_link.run_child(account, ["mcp", "link"], runner=lambda argv, env, **kw: calls.append(argv) or (0, "{}", ""))
    assert calls == [[python, "-I", "-m", "agent_nexus.cli", "mcp", "link"]]
    venv_python = tmp_path / "bin" / "python"
    assert session_helper.helper_argv(venv_python)[1:] == ["-m", "agent_nexus.session_helper"]
    monkeypatch.setattr(integrate.shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    assert integrate.anx_argv(tmp_path) == [sys.executable, "-m", "agent_nexus.cli", "--root", str(tmp_path.resolve())]


def test_frozen_reexec_sites_use_the_program(frozen, tmp_path, monkeypatch):
    from agent_nexus import integrate, remote, session_helper
    from agent_nexus.agents import mcp_link
    exe = str(frozen)
    assert remote.external_command(tmp_path, "nas") == [exe, "--root", str(tmp_path), "term", "nas"]
    calls = []
    account = type("A", (), {"env": lambda self: {}, "popen_args": lambda self: {}})()
    mcp_link.run_child(account, ["mcp", "link", "--json"],
                       runner=lambda argv, env, **kw: calls.append(argv) or (0, "{}", ""))
    assert calls == [[exe, "mcp", "link", "--json"]]
    assert session_helper.helper_argv() == [exe, "session-helper"]
    monkeypatch.setattr(integrate.shutil, "which", lambda name: None)
    assert integrate.anx_argv(tmp_path) == [exe, "--root", str(tmp_path.resolve())]
    # an installed shim on PATH still wins: it outlives the runtime an update prunes
    shim = tmp_path / "bin" / "anx"
    shim.parent.mkdir()
    shim.write_text("")
    monkeypatch.setattr(integrate.shutil, "which", lambda name: str(shim))
    assert integrate.anx_argv() == [str(shim.resolve())]


@posix
def test_frozen_approval_server_runs_the_hidden_verb(frozen, tmp_path):
    from types import SimpleNamespace
    from agent_nexus.agents.runner import Runs
    folder = tmp_path / "session"
    folder.mkdir()
    run = SimpleNamespace(tmpdir=str(folder), run_as=None, token="t")
    config = json.loads(Path(Runs._approval_files(SimpleNamespace(), run, "http://127.0.0.1:1/approve")).read_text())
    server = config["mcpServers"]["anx"]
    assert server["command"] == str(frozen) and server["args"] == ["approve-mcp", "--url", "http://127.0.0.1:1/approve"]
    assert not (folder / ".anx" / "anx_approve_mcp.py").exists()  # nothing to copy when frozen
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    done = subprocess.run([server["command"], *server["args"]], input="".join(json.dumps(r) + "\n" for r in requests),
                          capture_output=True, text=True, timeout=120, env={**os.environ, **server["env"]})
    answers = [json.loads(line) for line in done.stdout.splitlines()]
    assert answers[0]["result"]["serverInfo"]["name"] == "anx-approve", done.stderr
    assert answers[1]["result"]["tools"][0]["name"] == "approve"


@posix
async def test_frozen_file_tools_run_the_hidden_verb(frozen, tmp_path):
    from agent_nexus.agents.api import tools
    work, tmp = tmp_path / "work", tmp_path / "tmp"
    work.mkdir()
    tmp.mkdir()
    (work / "a.txt").write_text("alpha\nbeta\n")
    toolbox = tools.Toolbox(str(work), str(tmp), delegate=True)
    read = await toolbox.run("read_file", {"path": "a.txt"})
    assert not read.error and "beta" in read.output, read.output
    assert not (tmp / "anx_fileops.py").exists()


@posix
def test_frozen_anx_shim_runs_the_program(frozen, tmp_path):
    from agent_nexus.agents import anx_shim
    root = tmp_path / "it's a root"
    root.mkdir()
    folder = anx_shim.write(tmp_path / "run", root)
    assert sorted(os.listdir(folder)) == ["anx"]
    text = (Path(folder) / "anx").read_text()
    assert str(frozen) in text and "agent_nexus" not in text and "--root" in text
    done = subprocess.run([str(Path(folder) / "anx"), "--version"], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip() == f"anx {__version__}", done.stderr
    # Windows: no copied launcher (a lone frozen anx.exe cannot start without _internal); cmd and Git Bash shims
    folder = anx_shim.write(tmp_path / "win", root, windows=True)
    assert sorted(os.listdir(folder)) == ["anx", "anx.cmd"]
    assert (Path(folder) / "anx.cmd").read_bytes() == f'@"{frozen}" --root "{root}" %*\r\n'.encode()
    assert "MSYS_NO_PATHCONV=1" in (Path(folder) / "anx").read_text()


@posix
def test_frozen_windows_shim_copies_the_runtime_forwarder(frozen, tmp_path):
    """With the runtime's native forwarder (bin/anx.exe): a copy of it, anx.root naming the root and this core, and
    the Git Bash shim; no anx.cmd."""
    from agent_nexus.agents import anx_shim
    forwarder = frozen.parent.parent / "bin" / "anx.exe"
    forwarder.parent.mkdir()
    forwarder.write_bytes(b"MZforwarder")
    root = tmp_path / "root"
    root.mkdir()
    folder = Path(anx_shim.write(tmp_path / "win", root, windows=True))
    assert sorted(os.listdir(folder)) == ["anx", "anx.exe", "anx.root"]
    assert (folder / "anx.exe").read_bytes() == b"MZforwarder"
    assert (folder / "anx.root").read_bytes() == f"{root}\r\n{frozen}\r\n".encode()
    assert anx_shim.root_file("C:\\Data\\AgentNexus\\") == "C:\\Data\\AgentNexus\r\n"


@posix
def test_owner_script_runs_the_bundled_core_while_it_exists(tmp_path):
    """macOS: the app runs its frozen core in place (Contents/Resources/runtime); the script execs it, and only
    explains once the app is gone."""
    root = tmp_path / "AgentNexus"
    bundled = tmp_path / "Agent Nexus.app" / "Contents" / "Resources" / "runtime" / "core" / "anx"
    bundled.parent.mkdir(parents=True)
    bundled.write_text('#!/bin/sh\necho "bundled $*"\n')
    bundled.chmod(0o755)
    script = root / "bin" / "anx"
    script.parent.mkdir(parents=True)
    script.write_text(anx_shim_owner(root, bundled))
    script.chmod(0o755)
    done = subprocess.run([str(script), "devices"], capture_output=True, text=True)
    assert done.stdout.strip() == f"bundled --root {root} devices"
    bundled.unlink()
    missing = subprocess.run([str(script), "devices"], capture_output=True, text=True)
    assert missing.returncode == 127


def anx_shim_owner(root, program):
    from agent_nexus.agents import anx_shim
    return anx_shim.owner_script(root, program)


def test_bundled_program_only_for_a_core_outside_a_versioned_runtime(frozen, monkeypatch, tmp_path):
    from agent_nexus import owner_cli
    assert owner_cli.bundled_program() is None  # unpacked into <root>/runtime/<tag>: not the bundle
    app = tmp_path / "Agent Nexus.app" / "Contents" / "Resources" / "runtime" / "core" / ("anx.exe" if sys.platform == "win32" else "anx")
    (app.parent / "_internal").mkdir(parents=True)
    app.write_text("#!/bin/sh\n")
    monkeypatch.setattr(sys, "executable", str(app))
    monkeypatch.setattr(sys, "_MEIPASS", str(app.parent / "_internal"))
    assert owner_cli.bundled_program() == app


@posix
def test_owner_script_never_runs_a_runtime_unpacked_into_the_root(tmp_path):
    from agent_nexus import owner_cli
    root = tmp_path / "AgentNexus"
    script = owner_cli.write_script(root)
    tag = "0.9.0-abcd1234"
    core = root / "runtime" / tag / "core" / "anx"
    core.parent.mkdir(parents=True)
    core.write_text('#!/bin/sh\necho "frozen $*"\n')
    core.chmod(0o755)
    (root / "runtime" / "current").write_text(tag)
    done = subprocess.run([str(script), "devices"], capture_output=True, text=True)
    assert done.returncode == 127 and done.stdout == ""


def test_ping_reports_version_and_frozen():
    from types import SimpleNamespace
    from agent_nexus import web
    cfg = SimpleNamespace(root=Path("/r"), path=Path("/r/agent-nexus.json"), scan=[], base_url="http://x",
                          builtins=True)
    info = web.manager_info(SimpleNamespace(cfg=cfg, pid=7))
    assert info["anx"] == __version__ and info["frozen"] is False and info["pid"] == 7


def test_a_frozen_builtins_folder_never_changes_hands(frozen, tmp_path):
    """Run as another account, a plugin gets its data and secrets; a frozen builtin's own folder (the installed
    program: /usr/lib/agent-nexus on Ubuntu) is not chowned, a user-installed plugin's logs folder still is."""
    from agent_nexus.supervisor import plugin_writable
    root = tmp_path / "data"
    builtin = paths.builtins_dir() / "device"
    assert plugin_writable(root, "device", builtin) == [root / "plugin-data/device", root / "secrets/device"]
    mine = root / "plugins" / "mine"
    assert plugin_writable(root, "mine", mine) == [root / "plugin-data/mine", mine / "logs", root / "secrets/mine"]


def test_from_source_a_builtin_keeps_its_logs_folder(tmp_path):
    from agent_nexus.supervisor import plugin_writable
    builtin = paths.builtins_dir() / "device"
    assert builtin / "logs" in plugin_writable(tmp_path, "device", builtin)


def test_a_frozen_builtins_logs_are_under_plugin_data(frozen, tmp_path):
    """The console's log sources of a frozen program builtin (device's ``logs/audit.jsonl``) point where it writes
    them, ``<root>/plugin-data/<name>``; a user plugin's stay in its own folder, and from source nothing changes."""
    from agent_nexus.registry import ServiceSpec
    root = tmp_path / "data"
    builtin = ServiceSpec(name="device", dir=paths.builtins_dir() / "device", command=["x"], logs=["logs/audit.jsonl"])
    assert builtin.extra_log_files(root) == [(root / "plugin-data/device/logs/audit.jsonl").resolve()]
    mine = ServiceSpec(name="mine", dir=root / "plugins" / "mine", command=["x"], logs=["logs/a.log"])
    assert mine.extra_log_files(root) == [(root / "plugins/mine/logs/a.log").resolve()]
    assert builtin.extra_log_files() == [(paths.builtins_dir() / "device/logs/audit.jsonl").resolve()]


def test_from_source_a_builtins_logs_stay_in_its_folder(tmp_path):
    from agent_nexus.registry import ServiceSpec
    builtin = ServiceSpec(name="device", dir=paths.builtins_dir() / "device", command=["x"], logs=["logs/audit.jsonl"])
    assert builtin.extra_log_files(tmp_path) == [(paths.builtins_dir() / "device/logs/audit.jsonl").resolve()]
