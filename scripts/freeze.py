"""Freeze the client into PyInstaller onedirs (docs/design.md §9.5): no source, no interpreter, no uv sync on a
user's machine.

Layout written to ``--out`` (default ``build/frozen``), the same as a frozen runtime's ``runtime/<tag>/``::

    core/anx(.exe) + core/_internal/                the core (packaging/pyinstaller/anx.spec)
    builtins/<name>/bin/anx-<name>(.exe) + _internal  each Python builtin, in its own environment
    builtins/<name>/mcp-service.json                rewritten: ["{dir}/bin/anx-<name>", <the module's arguments>]
    builtins/<name>/...                             the builtin's other files (favicon, README), never its source

A builtin is Python when its manifest runs ``uv run [options] python -m <module> ...`` (scripts/offline_runtime.py
finds the same set). Each is frozen with its own ``uv run --project <builtin>``: the core and device resolve
different versions, so they cannot share one ``_internal``. The source manifest is left alone, so a development
checkout and Android keep ``uv run``.

    python scripts/freeze.py [--out build/frozen] [--only core|builtins] [--sign-identity "Developer ID ..."]
    python scripts/freeze.py --smoke build/frozen     # what CI's frozen-smoke job runs on the result

PyInstaller comes from the ``freeze`` dependency group (pinned in pyproject.toml; a builtin uses its own locked
group when it has one, else the same pins, :func:`freeze_selection`): run this on each target OS, there is no
cross-freezing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import offline_runtime  # noqa: E402
import version as versioning  # noqa: E402

SPEC = REPO / "packaging" / "pyinstaller" / "anx.spec"
TEMPLATE = REPO / "packaging" / "pyinstaller" / "device.spec.template"
RUNTIME_HOOK = REPO / "packaging" / "pyinstaller" / "rthook_library_path.py"
ENTITLEMENTS = REPO / "packaging" / "macos" / "core.entitlements"
MANIFEST = "mcp-service.json"
WINDOWS = os.name == "nt"
EXE_SUFFIX = ".exe" if WINDOWS else ""
#: A builtin's files that are not copied next to its frozen program: its source and build inputs.
SKIP = {"src", "tests", ".venv", "__pycache__", ".pytest_cache", "pyproject.toml", "uv.lock", ".python-version",
        "node_modules", "logs", "data", "secrets", "config.json"}
#: Never inside a frozen tree: a config in the program folder would be taken for a root (paths.find_root).
FORBIDDEN = {"agent-nexus.json", "mcp-manager.json"}


class FreezeError(Exception):
    pass


# -- manifests ------------------------------------------------------------------------------------------------

def python_module(command: list[str]) -> tuple[str, list[str]] | None:
    """``uv run [options] python -m <module> <args...>`` -> (module, args); None for any other command."""
    if offline_runtime.sync_flags(list(command)) is None:
        return None
    rest = list(command[2:])
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if "=" not in flag and rest and (flag in offline_runtime.VALUE_FLAGS or flag in
                                         {"--python", "-p", "--project", "--directory", "--with", "--package"}):
            rest.pop(0)
    if len(rest) >= 3 and Path(rest[0]).stem in ("python", "python3") and rest[1] == "-m":
        return rest[2], rest[3:]
    return None


def exe_name(name: str) -> str:
    return f"anx-{name}"


def frozen_manifest(service: dict, name: str) -> dict | None:
    """The shipped manifest of a frozen builtin: its command runs ``{dir}/bin/anx-<name>`` with the module's own
    arguments (registry.py substitutes ``{dir}``; supervisor.bundled_launch leaves a non-uv command alone)."""
    found = python_module(list(service.get("command") or []))
    if found is None:
        return None
    _module, args = found
    frozen = dict(service)
    frozen["command"] = [f"{{dir}}/bin/{exe_name(name)}", *args]
    frozen.pop("cwd", None)  # the frozen program does not need to start in its project folder
    return frozen


def python_builtins(repo: Path = REPO) -> list[tuple[str, Path, list[str], str]]:
    """(name, project, extra uv flags, module) for each builtin that runs a Python module through uv."""
    found = []
    for label, project, flags in offline_runtime.projects(repo):
        if label == "agent-nexus":
            continue
        service = json.loads((repo / "builtins" / label / MANIFEST).read_text(encoding="utf-8-sig"))
        module = python_module(list(service.get("command") or []))
        if module is None:
            raise FreezeError(f"builtins/{label}: a uv project whose command is not `python -m <module>`")
        found.append((label, project, [flag for flag in flags if flag != "--no-dev"], module[0]))
    return found


# -- Windows version resource ---------------------------------------------------------------------------------

def version_file_text(version: str, description: str, name: str) -> str:
    """A PyInstaller VSVersionInfo for ``version`` (X.Y.Z from scripts/version.py)."""
    numbers = [int(part) for part in re.match(r"(\d+)\.(\d+)\.(\d+)", version).groups()] + [0]
    quad = ", ".join(str(n) for n in numbers)
    strings = {"CompanyName": "Agent Nexus", "FileDescription": description, "FileVersion": version,
               "InternalName": name, "OriginalFilename": name + ".exe", "ProductName": "Agent Nexus",
               "ProductVersion": version, "LegalCopyright": "Apache-2.0"}
    entries = ",\n          ".join(f"StringStruct({key!r}, {value!r})" for key, value in strings.items())
    return (f"VSVersionInfo(\n  ffi=FixedFileInfo(filevers=({quad}), prodvers=({quad}), mask=0x3f, flags=0x0,\n"
            f"    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),\n"
            f"  kids=[\n    StringFileInfo([StringTable('040904B0', [\n          {entries}])]),\n"
            f"    VarFileInfo([VarStruct('Translation', [1033, 1200])])\n  ]\n)\n")


# -- building ---------------------------------------------------------------------------------------------------

def freeze_pins(repo: Path = REPO) -> list[str]:
    """The pinned PyInstaller requirements: the core's ``freeze`` dependency group (pyproject.toml)."""
    import tomllib
    data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["dependency-groups"]["freeze"])


def freeze_selection(project: Path, repo: Path = REPO) -> list[str]:
    """How ``uv run`` gets PyInstaller into ``project``'s environment: its own locked ``freeze`` group, else the
    core's pins with ``--with`` (a builtin whose lock was not regenerated with the group yet: device's lock needs
    the PyTorch index to re-resolve, so it is updated where that index is reachable)."""
    lock = project / "uv.lock"
    if 'name = "pyinstaller"' in (lock.read_text(encoding="utf-8") if lock.is_file() else ""):
        return ["--group", "freeze"]
    return [item for pin in freeze_pins(repo) for item in ("--with", pin)]


def _pyinstaller(uv: str, project: Path, flags: list[str], spec: Path, dist: Path, work: Path,
                 env: dict[str, str]) -> None:
    # --isolated: a throwaway environment; the project's own .venv (with its dev group) is left alone
    command = [uv, "run", "--isolated", "--frozen", "--no-dev", *freeze_selection(project), *flags,
               "--project", str(project), "pyinstaller", "--noconfirm", "--clean", "--distpath", str(dist), "--workpath", str(work), str(spec)]
    print("$ " + " ".join(command), flush=True)
    subprocess.run(command, cwd=project, env=env, check=True)


def freeze_core(out: Path, uv: str, scratch: Path, version: str) -> Path:
    env = dict(os.environ)
    if WINDOWS:
        version_file = scratch / "anx-version.txt"
        version_file.write_text(version_file_text(version, "Agent Nexus", "anx"), encoding="utf-8")
        env["ANX_VERSION_FILE"] = str(version_file)
    remove(out / "core")
    _pyinstaller(uv, REPO, [], SPEC, out, scratch / "work-core", env)
    return out / "core"


def render_spec(name: str, project: Path, module: str, entry: Path, version_file: Path | None) -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    values = {"@PROJECT@": repr(str(project)), "@ENTRY@": repr(str(entry)), "@MODULE@": repr(module),
              "@NAME@": repr(name), "@EXE_NAME@": repr(exe_name(name)), "@RUNTIME_HOOK@": repr(str(RUNTIME_HOOK)),
              "@VERSION_FILE@": repr(str(version_file)) if version_file else "None"}
    for key, value in values.items():
        text = text.replace(key, value)
    leftover = re.findall(r"@[A-Z_]+@", text)
    if leftover:
        raise FreezeError(f"device.spec.template: unfilled {sorted(set(leftover))}")
    return text


def freeze_builtin(name: str, project: Path, flags: list[str], module: str, out: Path, uv: str, scratch: Path,
                   version: str) -> Path:
    source = REPO / "builtins" / name
    target = out / "builtins" / name
    remove(target)
    entry = scratch / f"{name}_entry.py"
    # runpy, as ``python -m`` ran it: the module keeps its own ``if __name__ == "__main__"`` block
    entry.write_text(f"import runpy\nrunpy.run_module({module!r}, run_name='__main__', alter_sys=True)\n",
                     encoding="utf-8")
    version_file = None
    if WINDOWS:
        version_file = scratch / f"{name}-version.txt"
        version_file.write_text(version_file_text(version, f"Agent Nexus {name}", exe_name(name)), encoding="utf-8")
    spec = scratch / f"{name}.spec"
    spec.write_text(render_spec(name, project, module, entry, version_file), encoding="utf-8")
    _pyinstaller(uv, project, flags, spec, target, scratch / f"work-{name}", dict(os.environ))
    for item in sorted(source.iterdir()):
        if item.name in SKIP or item.name.startswith(".") or item.name == MANIFEST:
            continue
        (shutil.copytree if item.is_dir() else shutil.copy2)(item, target / item.name)
    service = json.loads((source / MANIFEST).read_text(encoding="utf-8-sig"))
    (target / MANIFEST).write_text(json.dumps(frozen_manifest(service, name), ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
    return target


def remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)


def check_tree(out: Path) -> dict:
    """Refuse a tree with a root-shaped config in it; report its size."""
    found = [str(p.relative_to(out)) for p in out.rglob("*") if p.name in FORBIDDEN]
    if found:
        raise FreezeError(f"a frozen tree must not contain {sorted(FORBIDDEN)}: {found}")
    sizes = {}
    for part in [out / "core", *sorted((out / "builtins").glob("*"))]:
        if part.is_dir():
            sizes[str(part.relative_to(out))] = sum(p.stat().st_size for p in part.rglob("*") if p.is_file())
    return sizes


# -- macOS signing ----------------------------------------------------------------------------------------------

def _is_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf")


def sign_macos(tree: Path, identity: str) -> int:
    """Sign every Mach-O inside-out (deepest first, the programs last), hardened runtime, our entitlements: a
    notarized app may hold no unsigned or ad-hoc code, and a library signed after its loader breaks the loader."""
    machos = [p for p in tree.rglob("*") if p.is_file() and not p.is_symlink() and _is_macho(p)]
    machos.sort(key=lambda p: (-len(p.relative_to(tree).parts), str(p)))
    for path in machos:
        subprocess.run(["codesign", "--force", "--timestamp", "--options", "runtime", "--entitlements",
                        str(ENTITLEMENTS), "--sign", identity, str(path)], check=True)
    return len(machos)


# -- smoke test (CI frozen-smoke) -------------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _get(url: str, timeout: float = 2) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except (OSError, ValueError):
        return None


def _wait(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.5)
    return False


def smoke(out: Path, timeout: float = 120) -> dict:
    """Run the frozen tree the way an installed client does: version, self-check, the hidden verbs, then ``serve``
    until /api/ping answers from a frozen core and each frozen builtin's health check passes."""
    anx = out / "core" / ("anx" + EXE_SUFFIX)
    report: dict = {}
    started = time.monotonic()
    version = subprocess.run([str(anx), "--version"], capture_output=True, text=True, timeout=60, check=True)
    report["version"] = version.stdout.strip()
    report["first_start_s"] = round(time.monotonic() - started, 2)
    check = subprocess.run([str(anx), "self-check"], capture_output=True, text=True, timeout=120)
    result = json.loads(check.stdout.strip().splitlines()[-1])
    if check.returncode != 0 or not result.get("ok") or not result.get("frozen"):
        raise FreezeError(f"self-check failed: {result}")
    report["optional_missing"] = result.get("optional_missing")

    requests = "".join(json.dumps(r) + "\n" for r in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    approve = subprocess.run([str(anx), "approve-mcp", "--url", "http://127.0.0.1:9/approve"], input=requests,
                             capture_output=True, text=True, timeout=60)
    if '"anx-approve"' not in approve.stdout or '"approve"' not in approve.stdout:
        raise FreezeError(f"approve-mcp: {approve.stdout!r} {approve.stderr[-500:]!r}")

    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "probe.txt").write_text("frozen ok\n", encoding="utf-8")
        request = {"workdir": str(work), "roots": [], "deny": [], "name": "read_file", "args": {"path": "probe.txt"}}
        fileops = subprocess.run([str(anx), "__fileops"], input=json.dumps(request), capture_output=True, text=True,
                                 timeout=60)
        if "frozen ok" not in fileops.stdout:
            raise FreezeError(f"__fileops: {fileops.stdout!r} {fileops.stderr[-500:]!r}")

        root = work / "root"
        root.mkdir()
        port = _free_port()
        (root / "agent-nexus.json").write_text(json.dumps({"manager": {"port": port}, "builtins": True}),
                                               encoding="utf-8")
        log = open(work / "serve.log", "wb")
        env = {key: value for key, value in os.environ.items() if key not in ("ANX_ROOT", "MCPM_ROOT")}
        serve = subprocess.Popen([str(anx), "--root", str(root), "serve"], stdout=log, stderr=subprocess.STDOUT,
                                 env=env)
        try:
            base = f"http://127.0.0.1:{port}"
            if not _wait(lambda: (_get(base + "/api/ping") or {}).get("frozen") is True, timeout):
                raise FreezeError("serve: /api/ping did not answer from a frozen core\n" + _tail(work / "serve.log"))
            report["serve_s"] = round(time.monotonic() - started, 2)
            for builtin in sorted((out / "builtins").glob(f"*/{MANIFEST}")):
                service = json.loads(builtin.read_text(encoding="utf-8"))
                health = (service.get("health") or {}).get("path")
                if not health or not str(service.get("command", [""])[0]).startswith("{dir}/bin/"):
                    continue
                url = f"http://127.0.0.1:{service.get('port')}{health}"
                if not _wait(lambda: _get(url) is not None, timeout):
                    raise FreezeError(f"{builtin.parent.name}: {url} did not answer\n" + _tail(work / "serve.log"))
                report.setdefault("healthy", []).append(builtin.parent.name)
            # a command run by the frozen device plugin: its environment must not carry our library path or the
            # bootloader's keys (rthook_library_path.py), or git would load the bundled libssl / libz
            device = out / "builtins" / "device" / MANIFEST
            if device.is_file():
                port_of = json.loads(device.read_text(encoding="utf-8")).get("port")
                env_text = _mcp_tool(f"http://127.0.0.1:{port_of}/mcp", "exec_command",
                                     {"cmd": "set" if WINDOWS else "env", "yield_time_ms": 10000})
                leaked = [line for line in env_text.splitlines() if line.startswith(("_PYI_", "_MEIPASS2")) or
                          (line.startswith(("LD_LIBRARY_PATH=", "DYLD_")) and "_internal" in line)]
                if leaked:
                    raise FreezeError(f"a command run by the device plugin inherited: {leaked}")
                report["child_env_clean"] = True
                if shutil.which("git"):
                    git = _mcp_tool(f"http://127.0.0.1:{port_of}/mcp", "exec_command",
                                    {"cmd": "git --version", "yield_time_ms": 10000})
                    if "git version" not in git:
                        raise FreezeError(f"git --version through the device plugin: {git[-300:]!r}")
                    report["exec_git"] = git.strip().splitlines()[-1]
        finally:
            subprocess.run([str(anx), "--root", str(root), "shutdown"], capture_output=True, timeout=60, env=env)
            try:
                serve.wait(30)
            except subprocess.TimeoutExpired:
                serve.kill()
            log.close()
    report["sizes"] = check_tree(out)
    return report


def _mcp_tool(url: str, tool: str, arguments: dict, timeout: float = 60) -> str:
    """Call one tool of a streamable-HTTP MCP server with the standard library (the smoke has no packages): the
    text of the result. Answers come as JSON or as server-sent events."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    session: dict[str, str] = {}

    def post(message: dict) -> dict | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   **({"mcp-session-id": session["id"]} if session else {})}
        request = urllib.request.Request(url, data=json.dumps(message).encode("utf-8"), headers=headers,
                                         method="POST")
        with opener.open(request, timeout=timeout) as response:
            if response.headers.get("mcp-session-id"):
                session["id"] = response.headers["mcp-session-id"]
            body = response.read().decode("utf-8", errors="replace")
        for chunk in [line[5:].strip() for line in body.splitlines() if line.startswith("data:")] or [body]:
            try:
                answer = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(answer, dict) and "id" in answer:
                return answer
        return None

    post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "anx-freeze-smoke", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    answer = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
    if not answer or "result" not in answer:
        raise FreezeError(f"{url} {tool}: {answer}")
    result = answer["result"]
    texts = [item.get("text", "") for item in result.get("content") or [] if isinstance(item, dict)]
    structured = result.get("structuredContent") or {}
    return "\n".join(texts) + "\n" + str(structured.get("output") or "")


def _tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO / "build" / "frozen")
    parser.add_argument("--uv", default=shutil.which("uv") or "uv")
    parser.add_argument("--only", choices=["core", "builtins"])
    parser.add_argument("--sign-identity", help="macOS: codesign identity for every Mach-O (hardened runtime)")
    parser.add_argument("--smoke", type=Path, metavar="TREE", help="only run the smoke test on a frozen tree")
    args = parser.parse_args(argv)
    try:
        if args.smoke:
            print(json.dumps(smoke(args.smoke.resolve()), ensure_ascii=False, indent=1))
            return 0
        out = args.out.resolve()
        out.mkdir(parents=True, exist_ok=True)
        version = versioning.read_version(REPO)
        with tempfile.TemporaryDirectory(prefix="anx-freeze-") as scratch:
            if args.only in (None, "core"):
                freeze_core(out, args.uv, Path(scratch), version)
            if args.only in (None, "builtins"):
                for name, project, flags, module in python_builtins():
                    freeze_builtin(name, project, flags, module, out, args.uv, Path(scratch), version)
        if args.sign_identity and sys.platform == "darwin":
            print(f"signed {sign_macos(out, args.sign_identity)} Mach-O files")
        print(json.dumps({"out": str(out), "version": version, "sizes": check_tree(out)}, indent=1))
    except (FreezeError, subprocess.CalledProcessError) as exc:
        print(f"freeze: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
