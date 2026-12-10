"""scripts/freeze.py: every Python builtin gets a frozen manifest; the spec files keep their decisions."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import freeze  # noqa: E402


def test_every_uv_builtin_gets_a_frozen_manifest():
    found = freeze.python_builtins()
    assert [name for name, *_ in found] == ["device"]
    for name, project, flags, module in found:
        service = json.loads((REPO / "builtins" / name / "mcp-service.json").read_text(encoding="utf-8-sig"))
        frozen = freeze.frozen_manifest(service, name)
        assert frozen["command"][0] == f"{{dir}}/bin/anx-{name}"
        assert "uv" not in frozen["command"] and "python" not in frozen["command"] and "-m" not in frozen["command"]
        # the module's own arguments survive, placeholders included
        assert frozen["command"][1:] == freeze.python_module(service["command"])[1]
        assert {k: v for k, v in frozen.items() if k != "command"} == \
            {k: v for k, v in service.items() if k not in ("command", "cwd")}
        assert module == "src.server" and "--no-dev" not in flags
        # the source manifest is untouched: a checkout and Android keep uv run
        assert service["command"][:2] == ["uv", "run"]


@pytest.mark.parametrize("command, expected", [
    (["uv", "run", "python", "-m", "src.server", "--port", "{port}"], ("src.server", ["--port", "{port}"])),
    (["uv", "run", "--no-dev", "--extra", "x", "python3", "-m", "pkg.main"], ("pkg.main", [])),
    (["uv", "run", "--with", "rich", "python", "-m", "m", "a"], ("m", ["a"])),
    (["uv", "run", "server.py"], None),
    (["node", "index.js"], None),
    (["uv", "run", "python", "script.py"], None),
])
def test_python_module(command, expected):
    assert freeze.python_module(command) == expected


def test_non_python_manifest_is_not_rewritten():
    assert freeze.frozen_manifest({"name": "x", "command": ["npx", "chrome-devtools-mcp"]}, "x") is None


def test_rendered_device_spec_has_no_placeholders(tmp_path):
    text = freeze.render_spec("device", REPO / "builtins" / "device", "src.server", tmp_path / "entry.py", None)
    assert "@" not in "".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    compile(text, "device.spec", "exec")
    assert "'anx-device'" in text and "optimize=1" in text and "upx=False" in text


def test_core_spec_decisions():
    spec = freeze.SPEC.read_text(encoding="utf-8")
    compile(spec, "anx.spec", "exec")
    for needle in ('name="anx"', "console=True", "upx=False", "optimize=1", '("X utf8", None, "OPTION")',
                   '("u", None, "OPTION")', 'name="core"', "rthook_library_path.py", "copy_metadata(\"fastmcp\")"):
        assert needle in spec, needle
    assert "COLLECT(" in spec and "exclude_binaries=True" in spec  # onedir: the binaries beside the exe
    assert "agent-nexus.json" not in spec.split('"""', 2)[2]  # never shipped inside the program


def test_version_resource():
    text = freeze.version_file_text("0.8.47", "Agent Nexus", "anx")
    assert "filevers=(0, 8, 47, 0)" in text and "StringStruct('ProductVersion', '0.8.47')" in text
    assert "StringStruct('OriginalFilename', 'anx.exe')" in text


def test_check_tree_refuses_a_root_config(tmp_path):
    (tmp_path / "core" / "_internal").mkdir(parents=True)
    (tmp_path / "core" / "anx").write_bytes(b"x" * 10)
    assert freeze.check_tree(tmp_path) == {"core": 10}
    (tmp_path / "core" / "_internal" / "agent-nexus.json").write_text("{}")
    with pytest.raises(freeze.FreezeError):
        freeze.check_tree(tmp_path)


def test_runtime_hook_restores_the_library_path(tmp_path):
    import os
    import subprocess
    env = {**os.environ, "LD_LIBRARY_PATH": "/x/_internal", "LD_LIBRARY_PATH_ORIG": "/opt/lib"}
    code = f"exec(open({str(freeze.RUNTIME_HOOK)!r}).read()); import os; print(os.environ.get('LD_LIBRARY_PATH'))"
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == ("/x/_internal" if os.name == "nt" else "/opt/lib")


def test_freeze_dependency_group_is_pinned():
    pins = {item.split("==")[0]: item for item in freeze.freeze_pins()}
    assert set(pins) == {"pyinstaller", "pyinstaller-hooks-contrib"} and all("==" in v for v in pins.values())
    lock = (REPO / "uv.lock").read_text(encoding="utf-8")
    assert all(f'name = "{name}"' in lock for name in pins)  # locked with hashes, never installed by default
    assert freeze.freeze_selection(REPO) == ["--group", "freeze"]


def test_a_builtin_without_the_locked_group_gets_the_same_pins(tmp_path):
    (tmp_path / "uv.lock").write_text('version = 1\n[[package]]\nname = "mcpkit"\n')
    assert freeze.freeze_selection(tmp_path) == [item for pin in freeze.freeze_pins() for item in ("--with", pin)]


def test_frozen_smoke_needs_nothing_but_the_standard_library():
    # CI runs it with only the system's PATH (Linux: a bare python:slim, no network): any repository or
    # third-party import would fail there before the frozen client is even started
    import ast
    tree = ast.parse((REPO / "scripts" / "frozen_smoke.py").read_text(encoding="utf-8"))
    names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    names |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert names <= set(sys.stdlib_module_names) | {"__future__"}, names


def test_default_output_is_per_platform():
    tag = freeze.platform_tag()
    assert tag.split("-")[0] in {"linux", "windows", "darwin"} and "-" in tag


def test_ci_runs_the_frozen_smoke_on_every_os():
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    job = jobs["frozen-smoke"]
    assert "needs" not in job  # independent: a broken freeze never blocks the source-mode jobs
    assert set(job["strategy"]["matrix"]["os"]) == {"windows-latest", "macos-15", "ubuntu-22.04"}
    text = json.dumps(job)
    for needle in ("scripts/freeze.py --out build/frozen", "scripts/frozen_smoke.py build/frozen",
                   "--network none", "/usr/bin:/bin"):
        assert needle in text, needle
