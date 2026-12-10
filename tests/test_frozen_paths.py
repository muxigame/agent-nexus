"""A frozen (PyInstaller onedir) core finds its parts and its root without a source tree (agent_nexus/paths.py).

The layout faked here is the one the frozen release ships: ``<root>/runtime/<tag>/core/anx`` with the package
inside ``core/_internal``, the bundled plugins in ``<root>/runtime/<tag>/builtins``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_nexus import paths

TAG = "0.9.0-abcd1234"


def frozen_layout(base: Path) -> tuple[Path, Path, Path]:
    """(data root, runtime, frozen exe) of a fake installed frozen runtime."""
    root = base / "data"
    runtime = root / "runtime" / TAG
    core = runtime / "core"
    (core / "_internal" / "agent_nexus").mkdir(parents=True)
    exe = core / ("anx.exe" if sys.platform == "win32" else "anx")
    exe.write_bytes(b"")
    (runtime / paths.RUNTIME_MARKER).write_text(TAG)
    (runtime / paths.CONFIG_NAME).write_text("{}")  # the bundled template: never the root
    return root, runtime, exe


@pytest.fixture
def frozen(monkeypatch, tmp_path):
    root, runtime, exe = frozen_layout(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(exe.parent / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return root, runtime, exe


def test_source_mode_is_unchanged():
    assert not paths.is_frozen()
    project = Path(paths.__file__).resolve().parents[1]
    assert paths.app_dir() == project and paths.program_dir() == project
    assert paths.self_argv() == [paths.console_python(), "-m", "agent_nexus.cli"]
    assert paths.self_argv("-I") == [paths.console_python(), "-I", "-m", "agent_nexus.cli"]
    # today's discovery rule: agent_nexus/builtins when present, else the checkout's builtins
    expected = project / "agent_nexus" / "builtins"
    assert paths.builtins_dir() == (expected if expected.is_dir() else project / "builtins")


def test_frozen_program_locations(frozen):
    root, runtime, exe = frozen
    assert paths.is_frozen()
    assert paths.app_dir() == exe.parent.resolve()
    assert paths.program_dir() == runtime.resolve()
    assert paths.anx_exe() == exe.resolve()
    assert paths.self_argv() == [str(exe.resolve())]
    assert paths.self_argv("-I") == [str(exe.resolve())]  # interpreter flags mean nothing to the frozen exe
    # beside core, never inside _internal where the package lies
    assert paths.builtins_dir() == runtime.resolve() / "builtins"
    assert paths.builtin_candidates() == [runtime.resolve() / "builtins"]


def test_clean_env_restores_the_library_path_when_frozen(frozen):
    bundle = sys._MEIPASS
    env = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": bundle, "LD_LIBRARY_PATH_ORIG": "/opt/lib",
           "DYLD_LIBRARY_PATH": bundle, "_PYI_ARCHIVE_FILE": "/x/anx", "_PYI_PARENT_PROCESS_LEVEL": "1",
           "_MEIPASS2": "/tmp/_MEI1", "HOME": "/home/u"}
    clean = paths.clean_env(env)
    assert clean == {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/opt/lib", "HOME": "/home/u"}
    assert env["LD_LIBRARY_PATH"] == bundle  # the caller's mapping is not changed


def test_clean_env_keeps_a_users_library_path_without_orig(frozen):
    # the runtime hook already restored it (or it is another account's environment): only our entries go
    bundle = sys._MEIPASS
    sep = paths.os.pathsep
    env = {"LD_LIBRARY_PATH": sep.join([bundle, "/opt/cuda/lib64", str(Path(bundle) / "sub"), "/nix/lib"]),
           "DYLD_LIBRARY_PATH": "/opt/brew/lib"}
    assert paths.clean_env(env) == {"LD_LIBRARY_PATH": sep.join(["/opt/cuda/lib64", "/nix/lib"]),
                                    "DYLD_LIBRARY_PATH": "/opt/brew/lib"}
    assert paths.clean_env({"LD_LIBRARY_PATH": str(paths.app_dir())}) == {}


def test_clean_env_from_source_keeps_the_library_path(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    env = {"LD_LIBRARY_PATH": "/opt/lib", "_PYI_APPLICATION_HOME_DIR": "/x", "A": "1"}
    assert paths.clean_env(env) == {"LD_LIBRARY_PATH": "/opt/lib", "A": "1"}
    monkeypatch.setenv("ANX_CLEAN_ENV_PROBE", "1")
    assert paths.clean_env()["ANX_CLEAN_ENV_PROBE"] == "1"  # default: this process's environment


def test_restore_library_path_only_when_frozen(monkeypatch, tmp_path):
    bundle = str(tmp_path / "core" / "_internal")
    monkeypatch.setattr(sys, "_MEIPASS", bundle, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", bundle)
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/lib")
    paths.restore_library_path()  # source: nothing changes
    assert paths.os.environ["LD_LIBRARY_PATH"] == bundle
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    paths.restore_library_path()
    if paths.os.name == "nt":
        assert paths.os.environ["LD_LIBRARY_PATH"] == bundle
    else:
        assert paths.os.environ["LD_LIBRARY_PATH"] == "/opt/lib" and "LD_LIBRARY_PATH_ORIG" not in paths.os.environ
        # a second pass (the runtime hook already did the first): the user's value stays
        paths.restore_library_path()
        assert paths.os.environ["LD_LIBRARY_PATH"] == "/opt/lib"
        monkeypatch.setenv("LD_LIBRARY_PATH", bundle)
        paths.restore_library_path()  # no _ORIG and only our own entry: the caller had none
        assert "LD_LIBRARY_PATH" not in paths.os.environ


def test_children_of_a_frozen_core_get_a_clean_environment(frozen, monkeypatch, tmp_path):
    # every spawn site goes through clean_env: a revert to dict(os.environ) would pass the rest of the suite
    from agent_nexus import accounts, registry, supervisor
    from agent_nexus.agents import runner
    from agent_nexus.agents.api import tools
    bundle = sys._MEIPASS
    monkeypatch.setenv("LD_LIBRARY_PATH", paths.os.pathsep.join([bundle, "/opt/user"]))
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.setenv("_MEIPASS2", bundle)
    account = accounts.Account(name="u", uid=1000, gid=1000, home=str(tmp_path), shell="/bin/sh", groups=[])
    found = {
        "supervisor.child_env": supervisor.child_env(registry.ServiceSpec(name="demo", dir=tmp_path)),
        "runner._env": runner.Runs._env(None, None, None),
        "runner._env(account)": runner.Runs._env(None, account, None),
        "accounts.env": account.env(),
        "Toolbox.env": tools.Toolbox(str(tmp_path)).env,
    }
    for site, env in found.items():
        assert not [key for key in env if key.startswith("_PYI_") or key == "_MEIPASS2"], site
        assert env.get("LD_LIBRARY_PATH") == "/opt/user", site


def test_frozen_root_rule(frozen, monkeypatch, tmp_path):
    root, runtime, exe = frozen
    monkeypatch.chdir(runtime)  # a config in the working folder is not consulted when frozen
    explicit = tmp_path / "explicit"
    assert paths.default_root({"ANX_ROOT": str(explicit)}) == explicit.resolve()
    # inside a versioned runtime: its data root
    assert paths.default_root({}) == root.resolve()
    assert paths.frozen_root({}, executable=exe) == root.resolve()

    # elsewhere (the Ubuntu package's /usr/lib/agent-nexus/core/anx): the system root when marked, else installed
    loose = tmp_path / "usr-lib" / "core" / "anx"
    loose.parent.mkdir(parents=True)
    loose.write_bytes(b"")
    system = tmp_path / "var-lib"
    system.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    environ = {"ANX_SYSTEM_ROOT": str(system), "XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert paths.frozen_root(environ, executable=loose) == (tmp_path / "xdg" / "agent-nexus").resolve()
    (system / paths.SYSTEM_MARKER).write_text("1\n")
    assert paths.frozen_root(environ, executable=loose) == system
    assert paths.frozen_root({**environ, "ANX_ROOT": str(explicit)}, executable=loose) == explicit.resolve()
    # never a folder next to the program (the source rule's last resort)
    assert paths.frozen_root({"XDG_DATA_HOME": str(tmp_path / "xdg")}, executable=loose) != loose.parents[1]


def test_system_root_is_linux_only(monkeypatch, tmp_path):
    (tmp_path / paths.SYSTEM_MARKER).write_text("1\n")
    monkeypatch.setattr(sys, "platform", "win32")
    assert paths.system_root({"ANX_SYSTEM_ROOT": str(tmp_path)}) is None
    monkeypatch.setattr(sys, "platform", "linux")
    assert paths.system_root({"ANX_SYSTEM_ROOT": str(tmp_path)}) == tmp_path


def test_installed_root_on_macos_matches_the_desktop_shell(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert paths.installed_root({"HOME": str(tmp_path)}) == tmp_path / "Library" / "Application Support" / "AgentNexus"
    assert paths.installed_root({"HOME": str(tmp_path), "ANX_DATA_HOME": str(tmp_path / "d")}) == \
        tmp_path / "d" / "AgentNexus"


def test_frozen_builtins_are_discovered_beside_core(frozen, tmp_path):
    from agent_nexus import registry
    from agent_nexus.plugins import installer, manage
    root, runtime, exe = frozen
    plugin = runtime / "builtins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / registry.MANIFEST_NAME).write_text(json.dumps(
        {"name": "demo", "command": ["{dir}/bin/anx-demo", "--port", "{port}"], "port": 18411}))
    mcpkit = runtime / "builtins" / "mcpkit"
    mcpkit.mkdir()
    (mcpkit / "pyproject.toml").write_text("[project]\nname = 'mcpkit'\n")
    root.mkdir(exist_ok=True)
    (root / paths.CONFIG_NAME).write_text(json.dumps({"builtins": True}))
    specs = registry.discover(registry.load_manager_config(root))
    assert "demo" in specs and Path(specs["demo"].dir).resolve() == plugin.resolve()
    assert runtime.resolve() / "builtins" in manage._bundled_dirs(root)
    assert installer.bundled_mcpkit(root) == mcpkit.resolve()


def test_frozen_uv_folders_are_stable(frozen, monkeypatch, tmp_path):
    from agent_nexus import logs
    root, _runtime, _exe = frozen
    # set first, so monkeypatch restores them: use_bundled_runtime setdefaults both in os.environ
    for name in ("UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR"):
        monkeypatch.setenv(name, "unset")
        monkeypatch.delenv(name)
    # the Python and cache an older layout left in the root are not used (the desktop shell removes them)
    (root / "tools" / "python").mkdir(parents=True)
    (root / "tools" / "uv-cache").mkdir(parents=True)
    logs.use_bundled_runtime(root)
    assert paths.os.environ["UV_PYTHON_INSTALL_DIR"] == str(root / ".anx" / "uv-python")
    assert paths.os.environ["UV_CACHE_DIR"] == str(root / ".anx" / "uv-cache")


def test_p2p_binary_beside_the_frozen_core(frozen, monkeypatch):
    from agent_nexus import p2p
    _root, runtime, _exe = frozen
    monkeypatch.delenv("ANX_MUXI_P2P", raising=False)
    monkeypatch.delenv(p2p.ANDROID_LIBS_ENV, raising=False)
    tool = runtime / "tools" / p2p.EXE
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"")
    assert p2p.binary() == str(tool.resolve())
