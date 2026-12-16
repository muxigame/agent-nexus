"""Build the client packages and the cloud server source distributions, each with a SHA256.json manifest.

``runtime`` (embedded in the desktop app on Windows; the macOS app carries the same folder as bundle resources)
and ``client`` (the portable zip) are the *frozen* program (docs/design.md §9.5.1): nothing on a user's machine
builds a Python environment, runs ``uv sync`` or runs project source. Their layout::

    core/anx(.exe) + core/_internal/          the core (scripts/freeze.py)
    builtins/<name>/bin/anx-<name> + ...      each Python builtin, frozen; its manifest runs {dir}/bin/anx-<name>
    builtins/<name>/...                       a builtin that is not Python (chrome-devtools-mcp: Node), as today
    builtins/mcpkit/                          mcpkit's source: only the path dependency a user-installed plugin
                                              gets copied in (plugins/installer.py); nothing runs it
    tools/uv(.exe), tools/rg(.exe), tools/... uv for user-installed Python plugins only; ripgrep; the P2P tools
    bin/anx.exe                               Windows: the native forwarder (desktop/anx-forwarder) the installer
                                              copies to <install dir>\bin (cli_path.rs)
    default-config.json                       the first configuration of a new root (never agent-nexus.json: that
                                              name would make the runtime folder look like a root)
    SHA256.json

The portable ``client`` zip is the same plus ``agent-nexus.exe`` and its own ``agent-nexus.json`` (the folder is
the root). There is no Python, no uv cache, no pyproject/uv.lock and no ``anx.ps1``/``anx.sh`` in either.

``server`` and ``gateway`` stay source packages (the gateway runs on a server with uv). Ubuntu and Android
still package source (:func:`release_files`) until they move to the frozen layout too.

    python scripts/freeze.py --out build/frozen/<platform-arch>      # first, on the target OS
    python scripts/build_release.py runtime --out artifacts [--frozen DIR] [--forwarder anx.exe]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bundle_files", ROOT / "bundle_files.py")
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


#: The platform packages are built for (always this machine; tests pin it).
TARGET = sys.platform


def bundled_uv_name():
    """``tools/<name>`` of the uv a runtime carries."""
    return "uv.exe" if TARGET == "win32" else "uv"


def core_exe_name():
    """The frozen core inside a runtime (bootstrap.rs ``CORE_EXE``)."""
    return "core/anx.exe" if TARGET == "win32" else "core/anx"


def platform_tag():
    """``build/frozen/<tag>``: scripts/freeze.py's default output for this machine."""
    system = {"win32": "windows"}.get(TARGET, TARGET)
    return f"{system}-{platform.machine().lower() or 'unknown'}"


def default_frozen():
    """``--frozen``: ``ANX_FROZEN``, else scripts/freeze.py's default output folder."""
    configured = os.environ.get("ANX_FROZEN")
    return Path(configured) if configured else ROOT / "build" / "frozen" / platform_tag()


def zip_info(path, name):
    """A zip member for ``path`` that keeps its Unix mode (and symlinks), or None on Windows.

    The desktop shell (bootstrap.rs ``extract_into``) restores both: the frozen programs need their
    executable bits, and a macOS onedir has links inside ``_internal``.
    """
    if TARGET == "win32":
        return None
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.create_system = 3  # Unix, so external_attr carries st_mode
    if path.is_symlink():
        info.external_attr = (0o120777 << 16)
        return info, os.readlink(path).encode()
    mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
    info.external_attr = ((0o100000 | mode) << 16)
    info.compress_type = zipfile.ZIP_DEFLATED
    return info, None


PRIVATE_ENROLLMENT = ".private/enrollment.json"
PRIVATE_ENDPOINT_ALLOW = ".private/endpoint-allow"


def canonical_endpoint(url):
    """Return the ``wss://`` form of an enrollment URL, or None when it is not acceptable.

    The private endpoint is never written into source; it comes from the local
    enrollment profile at build time and is pinned in ``.private/endpoint-allow``.
    """
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url):
        return None
    url = url.rstrip("/")
    for scheme in ("wss://", "https://"):
        if url.startswith(scheme):
            rest = url[len(scheme):]
            host = rest.split("/", 1)[0]
            if not host or "@" in host or "?" in rest or "#" in rest:
                return None
            return "wss://" + rest
    return None


ENDPOINT_ENV = ("ANX_ENROLLMENT_ENDPOINT", "MCPM_ENROLLMENT_ENDPOINT")


def _expected_endpoint():
    """The endpoint a private build must pin, given independently of the profile.

    Required: pinning the profile's own ``url`` with nothing to compare it to
    would be circular, so a swapped or tampered profile would go unnoticed.
    """
    for name in ENDPOINT_ENV:
        value = os.environ.get(name)
        if value:
            endpoint = canonical_endpoint(value)
            if endpoint is None:
                raise ValueError(f"{name} must be a wss:// or https:// endpoint URL")
            return endpoint
    raise ValueError("Private builds require ANX_ENROLLMENT_ENDPOINT=wss://<hub-domain>, "
                     "the endpoint the enrollment profile must match")


def load_enrollment(path):
    """Validate private build input without including credential values in errors."""
    expected = _expected_endpoint()
    data = Path(path).read_bytes()
    try:
        profile = json.loads(data)
    except (ValueError, UnicodeError):
        raise ValueError("Invalid private enrollment JSON") from None
    endpoint = canonical_endpoint(profile.get("url")) if isinstance(profile, dict) else None
    if endpoint is None or endpoint != expected \
            or profile.get("agent_prefix") != "portable-" \
            or not isinstance(profile.get("token"), str) or len(profile["token"]) < 32:
        raise ValueError("Invalid private enrollment profile")
    return data


def endpoint_allow(enrollment):
    """The endpoint allow-list written next to an embedded enrollment profile."""
    return (canonical_endpoint(json.loads(enrollment)["url"]) + "\n").encode()


def private_entries(enrollment):
    """Every ``.private/`` member of a private runtime, in archive order."""
    return {PRIVATE_ENROLLMENT: enrollment, PRIVATE_ENDPOINT_ALLOW: endpoint_allow(enrollment)}


#: Artifact names. ``kind`` is client, server (the gateway) or runtime.
ARTIFACT_PREFIX = "agent-nexus"
DESKTOP_EXE = "agent-nexus.exe"
PRIVATE_DESKTOP_EXE = "agent-nexus-private.exe"
CLIENT_CONFIG = "agent-nexus.json"
GATEWAY_CONFIG = "gateway.json"
#: The package and its ``mcpm`` compatibility shim (kept until 1.0).
PACKAGES = ("agent_nexus", "mcpm")


#: Operator files shipped in the gateway zip (design §10): upgrade.py travels with each release.
GATEWAY_DEPLOY_DIR = "deploy/gateway"


def source_version(root=None):
    """``__version__`` from agent_nexus/__init__.py, the single version source."""
    import re
    text = ((root or ROOT) / "agent_nexus" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", text, re.MULTILINE)
    if match is None:
        raise ValueError("agent_nexus/__init__.py has no __version__")
    return match.group(1)


def artifact_name(kind):
    """``gateway`` is the versioned server package ``agent-nexus-gateway-<ver>.zip``."""
    if kind == "gateway":
        return f"{ARTIFACT_PREFIX}-gateway-{source_version()}.zip"
    return f"{ARTIFACT_PREFIX}-{kind}.zip"


def find_ripgrep(rg=None):
    """The real rg.exe to ship as tools/rg.exe (the device plugin's file_grep uses it), or None.

    A Chocolatey ``bin/rg.exe`` is only a shim that forwards to the binary under
    ``lib/ripgrep``; that binary is what gets bundled.
    """
    candidate = rg or os.environ.get("ANX_RIPGREP") or shutil.which("rg")
    if not candidate:
        return None
    path = Path(candidate)
    if path.parent.name.lower() == "bin" and "chocolatey" in str(path).lower():
        found = sorted((path.parent.parent / "lib" / "ripgrep").rglob("rg.exe"))
        if found:
            path = found[-1]
    return path if path.is_file() else None


def release_files(kind, desktop=None, uv=None, include_windows_uv=True, rg=None):
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and "builtins" not in path.parts:
                yield path, path.relative_to(ROOT).as_posix()
    for name in ("pyproject.toml", "uv.lock", "README.md", "build_hooks.py", "bundle_files.py"):
        yield ROOT / name, name
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        if (ROOT / name).is_file():
            yield ROOT / name, name
    # muxi-p2p-signaling: a path dependency (pyproject [tool.uv.sources]) from the submodule.
    signaling = ROOT / "third_party/muxi-p2p/signaling"
    if not (signaling / "pyproject.toml").is_file():
        # uv sync fails on the target without it; say so here, where it can still be fixed.
        print("warning: third_party/muxi-p2p is missing (git submodule update --init --recursive)", file=sys.stderr)
    for path in [signaling / "pyproject.toml", signaling / "LICENSE", *sorted(signaling.glob("muxi_p2p_signaling/*.py"))]:
        if path.is_file():
            yield path, path.relative_to(ROOT).as_posix()
    for path in (ROOT / "config").glob("*.json"):
        yield path, path.relative_to(ROOT).as_posix()
    for path in sorted((ROOT / "schemas").glob("*.json")):
        yield path, path.relative_to(ROOT).as_posix()
    if kind in ("client", "runtime"):
        for path, relative in bundle.builtin_files(ROOT):
            yield path, "builtins/" + relative.as_posix()
        # The P2P tunnel tools (scripts/build_p2p_tools.py) for remote terminal and desktop.
        p2p_tools = os.environ.get("ANX_P2P_TOOLS")
        if p2p_tools:
            for path in sorted(Path(p2p_tools).iterdir()):
                if path.is_file():
                    yield path, "tools/" + path.name
        if kind == "client":
            desktop = Path(desktop) if desktop is not None else ROOT / "artifacts" / DESKTOP_EXE
            if not desktop.is_file():
                raise FileNotFoundError("Build the desktop EXE in the selected output directory before packaging the client")
            yield desktop, DESKTOP_EXE
        if include_windows_uv:
            executable = shutil.which(str(uv or "uv"))
            if not executable:
                raise FileNotFoundError("uv is required to build the portable client package")
            yield Path(executable), "tools/" + bundled_uv_name()
            ripgrep = find_ripgrep(rg)
            if ripgrep is not None:
                yield ripgrep, "tools/rg.exe" if TARGET == "win32" else "tools/rg"
            else:
                print("warning: ripgrep (rg.exe) not found; file_grep will use its built-in search", file=sys.stderr)
    else:
        # Cloud uses shared authentication/schema helpers, never Windows MCPs.
        for path, relative in bundle.builtin_files(ROOT):
            if relative.parts[0] == "mcpkit":
                yield path, "builtins/" + relative.as_posix()
        if kind == "gateway":
            for path in sorted((ROOT / GATEWAY_DEPLOY_DIR).rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    yield path, path.relative_to(ROOT).as_posix()


#: Never in a frozen tree or runtime: a file of this name would make the runtime folder look like a data root.
FORBIDDEN_IN_RUNTIME = (CLIENT_CONFIG, "mcp-manager.json")
#: A runtime's first configuration for a new root (bootstrap.rs ``install_runtime`` copies it).
DEFAULT_CONFIG = "default-config.json"
#: The Windows forwarder inside a runtime (cli_path.rs copies it to ``<install dir>\bin\anx.exe``).
FORWARDER = "bin/anx.exe"


def is_python_builtin(manifest):
    """A builtin whose source manifest runs ``uv run ...``: shipped only frozen (scripts/freeze.py)."""
    try:
        command = json.loads(Path(manifest).read_text(encoding="utf-8-sig")).get("command") or []
    except (OSError, ValueError):
        return False
    return len(command) >= 2 and Path(str(command[0])).stem.lower() == "uv" and command[1] == "run"


def frozen_files(frozen, desktop=None, uv=None, rg=None, forwarder=None, kind="runtime"):
    """(path, name) of a frozen runtime (the module docstring's layout) from scripts/freeze.py's output ``frozen``.

    Every Python builtin must be in ``frozen``; the others (and mcpkit's source) come from the checkout as before.
    FileNotFoundError names what is missing; ValueError a tree that must not ship."""
    frozen = Path(frozen)
    core = frozen / core_exe_name()
    if not core.is_file():
        raise FileNotFoundError(f"{core} is missing: freeze the client first (scripts/freeze.py --out {frozen})")
    names = set()
    for path in sorted(frozen.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(frozen)
        if relative.parts[0] not in ("core", "builtins"):
            continue  # freeze.py's own scratch, a smoke run's leftovers
        if relative.parts[0] == "builtins" and len(relative.parts) > 3 and relative.parts[2] == "logs":
            continue  # what a smoke run of an older build left in a builtin's folder: state, never the program
        if path.name in FORBIDDEN_IN_RUNTIME or path.name == "pyvenv.cfg" or ".venv" in relative.parts:
            raise ValueError(f"{relative.as_posix()} must not be in a frozen runtime")
        names.add(relative.as_posix())
        yield path, relative.as_posix()
    for path, relative in bundle.builtin_files(ROOT):
        name = relative.parts[0]
        if (frozen / "builtins" / name).is_dir():
            continue
        if name == "mcpkit":
            # the path dependency of user-installed plugins (installer.provide_path_dependencies): source, never run
            # (nor synced here: its lock stays behind)
            if relative.name != "uv.lock":
                yield path, "builtins/" + relative.as_posix()
            continue
        if is_python_builtin(ROOT / "builtins" / name / "mcp-service.json"):
            raise FileNotFoundError(f"builtins/{name} runs Python but is not in {frozen / 'builtins'}: freeze it "
                                    "(scripts/freeze.py) or remove its checkout")
        if relative.suffix in (".py", ".pyc") or relative.name in ("pyproject.toml", "uv.lock"):
            continue
        yield path, "builtins/" + relative.as_posix()
    # The P2P tunnel tools (scripts/build_p2p_tools.py) for remote terminal and desktop.
    p2p_tools = os.environ.get("ANX_P2P_TOOLS")
    if p2p_tools:
        for path in sorted(Path(p2p_tools).iterdir()):
            if path.is_file():
                yield path, "tools/" + path.name
    # uv only for plugins the user installs (their own .venv); the program itself never runs it.
    executable = str(uv) if uv and Path(uv).is_file() else shutil.which(str(uv or "uv"))
    if not executable:
        raise FileNotFoundError("uv is required: user-installed Python plugins get their environment from it")
    yield Path(executable), "tools/" + bundled_uv_name()
    ripgrep = find_ripgrep(rg)
    if ripgrep is not None:
        yield ripgrep, "tools/rg.exe" if TARGET == "win32" else "tools/rg"
    else:
        print("warning: ripgrep not found; file_grep will use its built-in search", file=sys.stderr)
    if TARGET == "win32":
        forwarder = Path(forwarder) if forwarder else (Path(os.environ["ANX_FORWARDER"]) if os.environ.get("ANX_FORWARDER") else None)
        if forwarder is not None:
            if not forwarder.is_file():
                raise FileNotFoundError(f"forwarder {forwarder} is missing (cargo build --release in desktop/anx-forwarder)")
            yield forwarder, FORWARDER
        else:
            print("warning: no anx forwarder (--forwarder / ANX_FORWARDER): anx is not added to PATH by the installer",
                  file=sys.stderr)
    if kind == "client":
        desktop = Path(desktop) if desktop is not None else ROOT / "artifacts" / DESKTOP_EXE
        if not desktop.is_file():
            raise FileNotFoundError("Build the desktop EXE in the selected output directory before packaging the client")
        yield desktop, DESKTOP_EXE


def stub_frozen(directory, windows=None):
    """A tiny stand-in for scripts/freeze.py's output, for the desktop crate's unit tests and ``cargo check``
    (desktop-check in ci.yml): the layout only, programs that are not real."""
    windows = TARGET == "win32" if windows is None else windows
    directory = Path(directory)
    suffix = ".exe" if windows else ""
    files = {f"core/anx{suffix}": b"MZstub" if windows else b"#!/bin/sh\necho stub\n",
             "core/_internal/base_library.zip": b"stub",
             f"builtins/device/bin/anx-device{suffix}": b"MZstub" if windows else b"#!/bin/sh\necho stub\n",
             "builtins/device/mcp-service.json": json.dumps(
                 {"name": "device", "command": [f"{{dir}}/bin/anx-device{suffix}", "--port", "{port}"]}).encode()}
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if not windows and name.startswith(("core/anx", "builtins/device/bin/")):
            path.chmod(0o755)
    return directory


def build(kind, destination, enrollment_file=None, desktop=None, uv=None, rg=None, frozen=None, forwarder=None):
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / artifact_name(kind)
    manifest = {}
    if enrollment_file and kind != "runtime":
        raise ValueError("private enrollment is only supported in the dedicated runtime build")
    enrollment = load_enrollment(enrollment_file) if enrollment_file else None
    client = kind in ("client", "runtime")
    if kind == "client" and desktop is None:
        desktop = destination / DESKTOP_EXE
    if client:
        sources = list(frozen_files(frozen or default_frozen(), desktop=desktop, uv=uv, rg=rg, forwarder=forwarder,
                                    kind=kind))
    else:
        sources = list(release_files(kind, desktop=desktop, uv=uv, rg=rg))
    names = [name for _, name in sources]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate members: {sorted({n for n in names if names.count(n) > 1})}")
    temporary = output.with_name(output.name + ".tmp")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, name in sources:
            unix = zip_info(path, name) if client else None
            if unix is not None and unix[1] is not None:  # a symlink: its target is the member's data
                archive.writestr(unix[0], unix[1])
                manifest[name] = hashlib.sha256(b"symlink:" + unix[1]).hexdigest()
                continue
            data = path.read_bytes()
            if kind in ("server", "gateway") and name == "pyproject.toml":
                # Source server package doesn't carry the client wheel hook.
                data = data.decode().replace("\r\n", "\n").replace('[tool.hatch.build.targets.wheel.hooks.custom]\npath = "build_hooks.py"\n', "").encode()
            archive.writestr(unix[0] if unix is not None else name, data)
            manifest[name] = hashlib.sha256(data).hexdigest()
        config = "client.example.json" if client else "server.example.json"
        name = {"runtime": DEFAULT_CONFIG, "client": CLIENT_CONFIG}.get(kind, GATEWAY_CONFIG)
        data = (ROOT / "config" / config).read_bytes()
        if kind == "runtime":
            initial = json.loads(data)
            initial["cloud"]["enabled"] = False
            data = (json.dumps(initial, ensure_ascii=False, indent=2) + "\n").encode()
        archive.writestr(name, data)
        manifest[name] = hashlib.sha256(data).hexdigest()
        if enrollment is not None:
            for name, data in private_entries(enrollment).items():
                archive.writestr(name, data)
                manifest[name] = hashlib.sha256(data).hexdigest()
        archive.writestr("SHA256.json", json.dumps(manifest, indent=2, sort_keys=True))
    temporary.replace(output)
    print(f"artifact: {output} ({len(manifest)} files)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["client", "server", "gateway", "runtime"],
                        help="gateway = server package plus deploy/gateway, named agent-nexus-gateway-<ver>.zip")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts")
    parser.add_argument("--enrollment-file", type=Path, help="private runtime only; never use for public packages")
    parser.add_argument("--desktop-exe", type=Path, help="client EXE; defaults to the selected output directory")
    parser.add_argument("--uv", help="uv executable shipped as tools/uv(.exe) for user-installed plugins")
    parser.add_argument("--rg", help="ripgrep executable to bundle as tools/rg(.exe) (default: rg on PATH)")
    parser.add_argument("--frozen", type=Path, help="scripts/freeze.py output (default: ANX_FROZEN, else "
                                                    "build/frozen/<platform-arch>)")
    parser.add_argument("--forwarder", type=Path, help="Windows: desktop/anx-forwarder's anx.exe (or ANX_FORWARDER)")
    parser.add_argument("--stub-frozen", type=Path, metavar="DIR",
                        help="tests only: write a stand-in frozen tree to DIR and package that (not a working client)")
    args = parser.parse_args()
    frozen = stub_frozen(args.stub_frozen) if args.stub_frozen else args.frozen
    build(args.kind, args.out.resolve(), args.enrollment_file, args.desktop_exe, args.uv, rg=args.rg, frozen=frozen,
          forwarder=args.forwarder)
