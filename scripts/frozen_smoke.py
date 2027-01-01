"""Smoke-test a frozen tree written by scripts/freeze.py (docs/design.md §9.5.1), the way an installed client runs.

    python scripts/frozen_smoke.py build/frozen [--timeout 120] [--require-git]

Checks, in order: ``anx --version`` (cold, then warm), ``anx self-check`` (the hidden-import oracle), the
``approve-mcp`` and ``__fileops`` verbs, then ``anx --root <tmp> serve`` twice (cold and warm start) until
/api/ping answers from a frozen core and each frozen builtin's health check answers, and, through the frozen device
plugin, that a command it runs sees no bootloader keys and no library path into ``_internal`` while the caller's own
``LD_LIBRARY_PATH`` (Linux) reaches it unchanged, and that ``git --version`` works (``--require-git``: git must be
there, so the check cannot be skipped). Prints one JSON report with the timings and the tree sizes; exits 1 on the
first failure.

Standard library only and no imports from the repository: CI runs it with only the system's folders on PATH, and
on Linux from a bare ``python:slim`` container with no network, so the frozen client is all there is.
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

MANIFEST = "mcp-service.json"
WINDOWS = os.name == "nt"
EXE_SUFFIX = ".exe" if WINDOWS else ""
LINUX = sys.platform.startswith("linux")
#: A user's own library path (CUDA, conda, nix) handed to serve: the commands the client runs must still see it.
#: Linux only: on macOS SIP strips DYLD_* before the system shells could show it.
USER_LIBRARY_PATH = "/anx-smoke/user-lib"
#: Never inside a frozen tree: a config in the program folder would be taken for a root (paths.find_root).
FORBIDDEN = {"agent-nexus.json", "mcp-manager.json"}


class FreezeError(Exception):
    pass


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
        time.sleep(0.2)
    return False


def _timed(argv: list[str], **kwargs) -> tuple[subprocess.CompletedProcess, float]:
    started = time.monotonic()
    result = subprocess.run(argv, capture_output=True, text=True, **{"check": False, **kwargs})
    return result, round(time.monotonic() - started, 2)


def smoke(out: Path, timeout: float = 120, require_git: bool = False) -> dict:
    anx = out / "core" / ("anx" + EXE_SUFFIX)
    if not anx.is_file():
        raise FreezeError(f"no frozen core at {anx}")
    report: dict = {}
    # the first run pays for the page cache (and, on Windows/macOS, the first scan of a new binary)
    version, report["version_cold_s"] = _timed([str(anx), "--version"], timeout=60, check=True)
    _, report["version_warm_s"] = _timed([str(anx), "--version"], timeout=60, check=True)
    report["version"] = version.stdout.strip()

    check, report["self_check_s"] = _timed([str(anx), "self-check"], timeout=120)
    try:
        result = json.loads(check.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise FreezeError(f"self-check printed no report: {check.stdout[-500:]!r} {check.stderr[-1500:]!r}")
    if check.returncode != 0 or not result.get("ok") or not result.get("frozen"):
        raise FreezeError(f"self-check failed: {result}")
    report["optional_missing"] = result.get("optional_missing")

    device = out / "builtins" / "device" / "bin" / ("anx-device" + EXE_SUFFIX)
    decoder, report["audio_decoder_check_s"] = _timed(
        [str(device), "--audio-preview-worker", "--health"], timeout=30)
    if decoder.returncode or decoder.stdout.strip() != "compressed-audio-ready":
        raise FreezeError("frozen device compressed audio decoder unavailable")
    report["audio_decoder"] = True


    requests = "".join(json.dumps(r) + "\n" for r in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    approve = subprocess.run([str(anx), "approve-mcp", "--url", "http://127.0.0.1:9/approve"], input=requests,
                             capture_output=True, text=True, timeout=60, check=False)
    if '"anx-approve"' not in approve.stdout or '"approve"' not in approve.stdout:
        raise FreezeError(f"approve-mcp: {approve.stdout!r} {approve.stderr[-500:]!r}")
    report["approve_mcp"] = True

    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "probe.txt").write_text("frozen ok\n", encoding="utf-8")
        request = {"workdir": str(work), "roots": [], "deny": [], "name": "read_file", "args": {"path": "probe.txt"}}
        fileops = subprocess.run([str(anx), "__fileops"], input=json.dumps(request), capture_output=True, text=True,
                                 timeout=60, check=False)
        if "frozen ok" not in fileops.stdout:
            raise FreezeError(f"__fileops: {fileops.stdout!r} {fileops.stderr[-500:]!r}")
        report["fileops"] = True
        encoders = subprocess.run([str(anx), "__encoders"], capture_output=True, text=True, timeout=60, check=False)
        report["encoders"] = json.loads(encoders.stdout)  # those of this machine's graphics card, as a rule none

        root = work / "root"
        root.mkdir()
        port = _free_port()
        (root / "agent-nexus.json").write_text(json.dumps({"manager": {"port": port}, "builtins": True}),
                                               encoding="utf-8")
        # cold: a fresh root (first start writes its state); warm: the same root again, as a user's next start
        for label in ("cold", "warm"):
            _serve_once(anx, out, root, port, work, label, report, timeout, probe_device=label == "cold",
                        require_git=require_git)
    # a frozen builtin keeps its state under the root (builtins/device settings.state_root), never in its own folder:
    # that is the installed program (read-only /usr/lib/agent-nexus, the sealed macOS .app)
    written = sorted(str(path.relative_to(out)) for path in (out / "builtins").glob("*/*")
                     if path.name in ("logs", "plugin-data", "runtime") and path.is_dir())
    if written:
        raise FreezeError(f"a frozen builtin wrote into the program: {written}")
    report["sizes"] = check_tree(out)
    return report


def _serve_once(anx: Path, out: Path, root: Path, port: int, work: Path, label: str, report: dict, timeout: float,
                probe_device: bool, require_git: bool = False) -> None:
    log_path = work / f"serve-{label}.log"
    env = {key: value for key, value in os.environ.items() if key not in ("ANX_ROOT", "MCPM_ROOT")}
    if LINUX:
        env["LD_LIBRARY_PATH"] = USER_LIBRARY_PATH
    with open(log_path, "wb") as log:
        started = time.monotonic()
        serve = subprocess.Popen([str(anx), "--root", str(root), "serve"], stdout=log, stderr=subprocess.STDOUT,
                                 env=env)
        try:
            base = f"http://127.0.0.1:{port}"
            if not _wait(lambda: (_get(base + "/api/ping") or {}).get("frozen") is True, timeout):
                raise FreezeError(f"serve ({label}): /api/ping did not answer from a frozen core\n" + _tail(log_path))
            report[f"ping_{label}_s"] = round(time.monotonic() - started, 2)
            for builtin in sorted((out / "builtins").glob(f"*/{MANIFEST}")):
                service = json.loads(builtin.read_text(encoding="utf-8"))
                health = (service.get("health") or {}).get("path")
                if not health or not str(service.get("command", [""])[0]).startswith("{dir}/bin/"):
                    continue
                url = f"http://127.0.0.1:{service.get('port')}{health}"
                if not _wait(lambda url=url: _get(url) is not None, timeout):
                    raise FreezeError(f"{builtin.parent.name} ({label}): {url} did not answer\n" + _tail(log_path))
                report.setdefault(f"healthy_{label}_s", {})[builtin.parent.name] = round(time.monotonic() - started, 2)
            if probe_device:
                _probe_device(out, report, require_git)
        finally:
            subprocess.run([str(anx), "--root", str(root), "shutdown"], capture_output=True, timeout=60, env=env,
                           check=False)
            try:
                serve.wait(30)
            except subprocess.TimeoutExpired:
                serve.kill()
                serve.wait(10)
    # the next start must not race the old one's builtins for their ports
    for builtin in sorted((out / "builtins").glob(f"*/{MANIFEST}")):
        service = json.loads(builtin.read_text(encoding="utf-8"))
        health = (service.get("health") or {}).get("path")
        if health and service.get("port"):
            url = f"http://127.0.0.1:{service['port']}{health}"
            _wait(lambda url=url: _get(url, timeout=1) is None, 30)


def _probe_device(out: Path, report: dict, require_git: bool) -> None:
    """A command run by the frozen device plugin: its environment must not carry our library path or the
    bootloader's keys (packaging/pyinstaller/rthook_library_path.py), or git would load the bundled libssl / libz;
    the caller's own library path must survive both the core and the device."""
    device = out / "builtins" / "device" / MANIFEST
    if not device.is_file():
        return
    port_of = json.loads(device.read_text(encoding="utf-8")).get("port")
    url = f"http://127.0.0.1:{port_of}/mcp"
    # cmd's `set` on Windows: the default shell there may be PowerShell, where `set` is Set-Variable
    listing = {"cmd": "set", "shell": "cmd"} if WINDOWS else {"cmd": "env"}
    env_text = _mcp_tool(url, "exec_command", {**listing, "yield_time_ms": 10000})
    lines = env_text.splitlines()
    if not any(line.upper().startswith("PATH=") for line in lines):
        raise FreezeError(f"the device plugin did not list an environment: {env_text[-500:]!r}")
    leaked = [line for line in lines if line.startswith(("_PYI_", "_MEIPASS2")) or
              (line.startswith(("LD_LIBRARY_PATH=", "DYLD_")) and "_internal" in line)]
    if leaked:
        raise FreezeError(f"a command run by the device plugin inherited: {leaked}")
    if LINUX and f"LD_LIBRARY_PATH={USER_LIBRARY_PATH}" not in lines:
        found = [line for line in lines if line.startswith("LD_LIBRARY_PATH=")]
        raise FreezeError(f"the caller's LD_LIBRARY_PATH did not reach a command run by the device plugin: {found}")
    report["child_env_clean"] = True
    if shutil.which("git"):
        git = _mcp_tool(url, "exec_command", {"cmd": "git --version", "yield_time_ms": 10000})
        if "git version" not in git:
            raise FreezeError(f"git --version through the device plugin: {git[-300:]!r}")
        report["exec_git"] = git.strip().splitlines()[-1]
    elif require_git:
        raise FreezeError("--require-git: no git on PATH, the library-path check through git cannot run")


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
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "anx-frozen-smoke", "version": "1"}}})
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
    parser.add_argument("tree", type=Path, help="the --out of scripts/freeze.py")
    parser.add_argument("--timeout", type=float, default=120, help="seconds to wait for /api/ping and each builtin")
    parser.add_argument("--require-git", action="store_true",
                        help="fail when git is not on PATH instead of skipping the git check")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(smoke(args.tree.resolve(), args.timeout, args.require_git), ensure_ascii=False, indent=1))
    except (FreezeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"frozen smoke: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
