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
        assert frozen["command"][0] == f"{{dir}}/bin/anx-{name}{freeze.EXE_SUFFIX}"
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


def _run_hook(env: dict, meipass: str | None = None) -> dict:
    import os
    import subprocess
    setup = f"import sys; sys._MEIPASS = {meipass!r}; " if meipass else ""
    code = (f"{setup}exec(open({str(freeze.RUNTIME_HOOK)!r}).read()); import os, json; "
            "print(json.dumps(dict(os.environ)))")
    base = {key: value for key, value in os.environ.items() if not key.startswith(("LD_LIBRARY_PATH", "DYLD_"))}
    done = subprocess.run([sys.executable, "-c", code], env={**base, **env}, capture_output=True, text=True,
                          timeout=60, check=True)
    return json.loads(done.stdout)


def test_runtime_hook_restores_the_library_path(tmp_path):
    import os
    after = _run_hook({"LD_LIBRARY_PATH": "/x/_internal", "LD_LIBRARY_PATH_ORIG": "/opt/lib"})
    assert after.get("LD_LIBRARY_PATH") == ("/x/_internal" if os.name == "nt" else "/opt/lib")
    assert "LD_LIBRARY_PATH_ORIG" not in after or os.name == "nt"


def test_runtime_hook_drops_the_bootloader_keys():
    after = _run_hook({"_PYI_PARENT_PROCESS_LEVEL": "1", "_PYI_APPLICATION_HOME_DIR": "/x", "_MEIPASS2": "/x"})
    assert not [key for key in after if key.startswith("_PYI_") or key == "_MEIPASS2"]


@pytest.mark.skipif(sys.platform == "win32", reason="library paths are a Linux / macOS matter")
def test_runtime_hook_without_orig_keeps_the_users_entries(tmp_path):
    import os
    bundle = str(tmp_path / "_internal")
    # the bootloader's own value with no caller value behind it: ours only, so it goes
    after = _run_hook({"LD_LIBRARY_PATH": bundle}, meipass=bundle)
    assert "LD_LIBRARY_PATH" not in after
    # a value someone else set (the core already restored it, a user's CUDA path): only our entries go
    after = _run_hook({"LD_LIBRARY_PATH": os.pathsep.join([bundle, "/opt/cuda/lib64", bundle + "/sub"])},
                      meipass=bundle)
    assert after["LD_LIBRARY_PATH"] == "/opt/cuda/lib64"


def test_builtin_entry_resets_the_dll_search_before_the_module():
    source = freeze.entry_source("src.server")
    compile(source, "entry", "exec")
    assert source.index("SetDllDirectoryW(None)") < source.index("runpy.run_module('src.server'")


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
    assert set(job["strategy"]["matrix"]["os"]) == {"windows-latest", "macos-26", "macos-15-intel", "ubuntu-22.04"}
    assert set(jobs["installer-smoke"]["strategy"]["matrix"]["os"]) == {"windows-latest", "macos-26", "ubuntu-22.04"}
    assert job["timeout-minutes"] <= 60  # a stalled pyinstaller must not hold the runners for hours
    steps = {step.get("if", ""): step.get("run", "") for step in job["steps"]
             if "frozen_smoke.py" in step.get("run", "")}
    assert any("scripts/freeze.py --out build/frozen" in step.get("run", "") for step in job["steps"])
    # each OS family has its own smoke step: dropping one must fail here
    others, linux = steps["runner.os != 'Linux'"], steps["runner.os == 'Linux'"]
    assert "scripts/frozen_smoke.py build/frozen" in others and "/usr/bin:/bin" in others
    assert "--require-git" in others  # macOS has git on the system PATH
    # macOS: self-check (in the smoke) must see a clean Mac -- the python.org build's OpenSSL folder hidden and no
    # SSL_CERT_* -- or the runner's "Install Certificates" hides a frozen program that trusts no CA (0.8.48)
    assert "Python.framework/Versions/*/etc/openssl" in others and "env -u SSL_CERT_FILE -u SSL_CERT_DIR" in others
    assert "/repo/scripts/frozen_smoke.py /repo/build/frozen" in linux and "--network none" in linux
    # the git check must not be skipped on Linux, where the library path leak would load our libssl
    assert "--require-git" in linux and "-slim" not in linux


def test_release_macos_smoke_runs_as_on_a_clean_mac():
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load((REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))["jobs"]
    smokes = [step["run"] for job in jobs.values() for step in job.get("steps", [])
              if "frozen_smoke.py build/frozen --require-git" in step.get("run", "") and "/usr/sbin:/sbin" in step["run"]
              and "docker" not in step["run"]]
    assert smokes and all("Python.framework/Versions/*/etc/openssl" in run and "env -u SSL_CERT_FILE" in run
                          for run in smokes)


def test_sync_flags_follow_the_service_command():
    flags = freeze.sync_flags
    assert flags(["uv", "run", "python", "-m", "x"]) == []
    assert flags(["uv", "run", "--frozen", "--no-dev", "python", "-m", "x"]) == ["--no-dev"]
    assert flags(["uv", "run", "--extra", "mcp", "python", "-m", "x"]) == ["--extra", "mcp"]
    assert flags(["C:/tools/uv.exe", "run", "--with", "rich", "--extra", "a", "x"]) == ["--extra", "a"]
    assert flags(["node", "server.js"]) is None


def test_uv_projects_finds_each_locked_uv_builtin(tmp_path):
    for name, cwd, command in (("plain", ".", ["uv", "run", "python", "-m", "a"]),
                               ("nested", "Server", ["uv", "run", "--extra", "mcp", "python", "x.py"]),
                               ("node", ".", ["node", "x.js"])):
        project = tmp_path / "builtins" / name / cwd
        project.mkdir(parents=True)
        (project / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (project / "uv.lock").write_text("", encoding="utf-8")
        (tmp_path / "builtins" / name / "mcp-service.json").write_text(
            json.dumps({"command": command, "cwd": cwd}), encoding="utf-8")
    found = {label: (path.relative_to(tmp_path.resolve()).as_posix(), flags)
             for label, path, flags in freeze.uv_projects(tmp_path.resolve())}
    assert found == {"plain": ("builtins/plain", []), "nested": ("builtins/nested/Server", ["--extra", "mcp"])}


def test_core_spec_collects_the_desktop_transport_modules():
    # imported inside functions (web.py, remote.py, vnc.py): the spec collects every agent_nexus submodule, so the
    # remote desktop's v4 transport ships in the frozen core without a list to keep up to date
    import importlib.util
    spec = freeze.SPEC.read_text(encoding="utf-8")
    assert 'collect_submodules("agent_nexus"' in spec
    for name in ("lane", "lane_wire", "lane_punch", "lane_metrics", "lane_rollout", "udp_relay", "resume",
                 "desktop_video", "rfb_splice"):
        assert importlib.util.find_spec(f"agent_nexus.{name}") is not None, name
        assert not name.startswith("builtins")  # the spec's filter leaves only agent_nexus.builtins out


def _run_ca_hook(env: dict, setup: str = "", meipass: str | None = None) -> dict:
    """The runtime hook as a frozen program runs it (sys.frozen), after ``setup``; -> what TLS then trusts."""
    import os
    import subprocess
    code = (f"import sys, ssl, os, json; sys.frozen = True; sys._MEIPASS = {meipass!r}; {setup}\n"
            f"exec(open({str(freeze.RUNTIME_HOOK)!r}).read())\n"
            "print(json.dumps({'fallback': getattr(ssl.SSLContext.load_default_certs, 'anx_cafile', None),"
            " 'ca_certs': len(ssl.create_default_context().get_ca_certs())}))")
    base = {key: value for key, value in os.environ.items() if not key.startswith("SSL_CERT_")}
    done = subprocess.run([sys.executable, "-c", code], env={**base, **env}, capture_output=True, text=True,
                          timeout=60, check=True)
    return json.loads(done.stdout)


#: the interpreter's compiled-in CA locations missing, as on a Mac without python.org's own Python
_NO_DEFAULT_CA = ("ssl.get_default_verify_paths = lambda: ssl.DefaultVerifyPaths(None, None, 'SSL_CERT_FILE', "
                  "'/Library/Frameworks/Python.framework/Versions/3.12/etc/openssl/cert.pem', 'SSL_CERT_DIR', "
                  "'/Library/Frameworks/Python.framework/Versions/3.12/etc/openssl/certs')")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reads the system certificate store")
def test_runtime_hook_adds_ca_certificates_when_the_compiled_in_ones_are_missing(tmp_path):
    certifi = pytest.importorskip("certifi")
    meipass = tmp_path / "_internal"
    (meipass / "certifi").mkdir(parents=True)
    (meipass / "certifi" / "cacert.pem").write_bytes(Path(certifi.where()).read_bytes())
    after = _run_ca_hook({}, _NO_DEFAULT_CA, str(meipass))
    assert after["fallback"] and Path(after["fallback"]).is_file() and after["ca_certs"] > 0
    # no system bundle at all: the bundled certifi one
    no_system = ("_isfile = os.path.isfile; "
                 "os.path.isfile = lambda p: not str(p).startswith(('/etc/', '/private/')) and _isfile(p)")
    after = _run_ca_hook({}, f"{_NO_DEFAULT_CA}; {no_system}", str(meipass))
    assert after["fallback"] == str(meipass / "certifi" / "cacert.pem") and after["ca_certs"] > 0


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reads the system certificate store")
def test_runtime_hook_leaves_working_or_user_set_ca_locations_alone(tmp_path):
    certifi = pytest.importorskip("certifi")
    # the user's own SSL_CERT_FILE wins, even when the compiled-in location is missing
    assert _run_ca_hook({"SSL_CERT_FILE": certifi.where()}, _NO_DEFAULT_CA)["fallback"] is None
    # a compiled-in CA file that is there: nothing changes
    there = ("ssl.get_default_verify_paths = lambda: ssl.DefaultVerifyPaths("
             f"{certifi.where()!r}, None, 'SSL_CERT_FILE', {certifi.where()!r}, 'SSL_CERT_DIR', '/nonexistent')")
    assert _run_ca_hook({}, there)["fallback"] is None
    # not frozen (from source): the hook's TLS part does nothing
    import subprocess
    code = (f"import ssl, sys; {_NO_DEFAULT_CA}; exec(open({str(freeze.RUNTIME_HOOK)!r}).read()); "
            "print(getattr(ssl.SSLContext.load_default_certs, 'anx_cafile', None))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout.strip() == "None"


def test_frozen_specs_bundle_certifi_for_the_ca_fallback():
    assert 'collect_data_files("certifi")' in (REPO / "packaging" / "pyinstaller" / "anx.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("certifi")' in (REPO / "packaging" / "pyinstaller" / "device.spec.template").read_text(encoding="utf-8")
