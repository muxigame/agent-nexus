"""Freeze the client into PyInstaller onedirs (docs/design.md §9.5): no source, no interpreter, no uv sync on a
user's machine.

Layout written to ``--out`` (default ``build/frozen/<platform-arch>``), the same as a frozen runtime's
``runtime/<tag>/``::

    core/anx(.exe) + core/_internal/                the core (packaging/pyinstaller/anx.spec)
    builtins/<name>/bin/anx-<name>(.exe) + _internal  each Python builtin, in its own environment
    builtins/<name>/mcp-service.json                rewritten: ["{dir}/bin/anx-<name>(.exe)", <the module's arguments>]
    builtins/<name>/...                             the builtin's other files (favicon, README), never its source

A builtin is Python when its manifest runs ``uv run [options] python -m <module> ...`` (:func:`uv_projects`). Each is frozen with its own ``uv run --project <builtin>``: the core and device resolve
different versions, so they cannot share one ``_internal``. The source manifest is left alone, so a development
checkout and Android keep ``uv run``.

    python scripts/freeze.py [--out build/frozen/<platform-arch>] [--only core|builtins] [--sign-identity ID]
                             [--bootloader-from-source]
    python scripts/frozen_smoke.py <out>              # what CI's frozen-smoke job runs on the result

PyInstaller comes from the ``freeze`` dependency group (pinned in pyproject.toml; a builtin uses its own locked
group when it has one, else the same pins, :func:`freeze_selection`): run this on each target OS, there is no
cross-freezing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

from frozen_smoke import FORBIDDEN, FreezeError, check_tree, smoke  # noqa: E402,F401
import version as versioning  # noqa: E402
from macos_selfsign import RUNTIME_IDS  # noqa: E402

SPEC = REPO / "packaging" / "pyinstaller" / "anx.spec"
TEMPLATE = REPO / "packaging" / "pyinstaller" / "device.spec.template"
RUNTIME_HOOK = REPO / "packaging" / "pyinstaller" / "rthook_library_path.py"
ENTITLEMENTS = REPO / "packaging" / "macos" / "core.entitlements"
MANIFEST = "mcp-service.json"
WINDOWS = os.name == "nt"
EXE_SUFFIX = ".exe" if WINDOWS else ""
NVENC_DLL = "anx_dxgi_nvenc.dll"
NVENC_FREEZE_ENV = "ANX_FREEZE_DXGI_NVENC_DLL"
#: A builtin's files that are not copied next to its frozen program: its source and build inputs.
SKIP = {"src", "tests", ".venv", "__pycache__", ".pytest_cache", "pyproject.toml", "uv.lock", ".python-version",
        "node_modules", "logs", "data", "secrets", "config.json"}


# -- manifests ------------------------------------------------------------------------------------------------

#: Flags of `uv run` that also select what its sync installs.
VALUE_FLAGS = {"--extra", "--group", "--only-group", "--no-group"}
SWITCH_FLAGS = {"--no-dev", "--all-extras", "--all-groups", "--no-default-groups"}


def sync_flags(command: list[str]) -> list[str] | None:
    """The install selection of a `uv run ...` service command, or None if it is not one."""
    if len(command) < 2 or Path(command[0]).stem != "uv" or command[1] != "run":
        return None
    flags, rest = [], list(command[2:])
    while rest and rest[0].startswith("--"):
        flag = rest.pop(0)
        if flag in VALUE_FLAGS and rest:
            flags += [flag, rest.pop(0)]
        elif flag in SWITCH_FLAGS:
            flags.append(flag)
        elif flag in {"--python", "--project", "--directory", "--with", "--package"} and rest:
            rest.pop(0)
    return flags


def uv_projects(repo: Path = REPO) -> list[tuple[str, Path, list[str]]]:
    """(name, project dir, sync flags) of each builtin whose manifest runs ``uv run`` in a locked project."""
    found = []
    for spec in sorted((repo / "builtins").glob(f"*/{MANIFEST}")):
        service = json.loads(spec.read_text(encoding="utf-8-sig"))
        flags = sync_flags(list(service.get("command", [])))
        project = (spec.parent / service.get("cwd", ".")).resolve()
        if flags is not None and (project / "pyproject.toml").is_file() and (project / "uv.lock").is_file():
            found.append((spec.parent.name, project, flags))
    return found


def python_module(command: list[str]) -> tuple[str, list[str]] | None:
    """``uv run [options] python -m <module> <args...>`` -> (module, args); None for any other command."""
    if sync_flags(list(command)) is None:
        return None
    rest = list(command[2:])
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if "=" not in flag and rest and (flag in VALUE_FLAGS or flag in
                                         {"--python", "-p", "--project", "--directory", "--with", "--package"}):
            rest.pop(0)
    if len(rest) >= 3 and Path(rest[0]).stem in ("python", "python3") and rest[1] == "-m":
        return rest[2], rest[3:]
    return None


def exe_name(name: str) -> str:
    return f"anx-{name}"


def frozen_manifest(service: dict, name: str) -> dict | None:
    """The shipped manifest of a frozen builtin: its command runs ``{dir}/bin/anx-<name>`` with the module's own
    arguments (registry.py substitutes ``{dir}``; it starts directly, not through ``uv run``)."""
    found = python_module(list(service.get("command") or []))
    if found is None:
        return None
    _module, args = found
    frozen = dict(service)
    # with the suffix: before Python 3.12 shutil.which tries no PATHEXT on a path with a folder in it
    # (supervisor), and freeze.py runs on the OS it builds for
    frozen["command"] = [f"{{dir}}/bin/{exe_name(name)}{EXE_SUFFIX}", *args]
    frozen.pop("cwd", None)  # the frozen program does not need to start in its project folder
    return frozen


def python_builtins(repo: Path = REPO) -> list[tuple[str, Path, list[str], str]]:
    """(name, project, extra uv flags, module) for each builtin that runs a Python module through uv."""
    found = []
    for label, project, flags in uv_projects(repo):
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
               "--project", str(project), "pyinstaller", "--noconfirm", "--clean", "--distpath", str(dist),
               "--workpath", str(work), str(spec)]
    print("$ " + " ".join(command), flush=True)
    subprocess.run(command, cwd=project, env=env, check=True)


def nvenc_freeze_input(path: Path) -> Path:
    """Validate the explicit build input before replacing any frozen output; do not load it."""
    if not WINDOWS or path.name != NVENC_DLL:
        raise FreezeError(f"native media build input must be the Windows x64 {NVENC_DLL}")
    path = path.resolve()
    try:
        with path.open("rb") as source:
            dos = source.read(64)
            offset = int.from_bytes(dos[60:64], "little")
            if dos[:2] != b"MZ" or not 64 <= offset <= 1024 * 1024:
                raise FreezeError(f"not a PE DLL: {path}")
            source.seek(offset)
            pe = source.read(26)
        if (len(pe) != 26 or pe[:4] != b"PE\0\0" or pe[4:6] != b"\x64\x86" or
                not (int.from_bytes(pe[22:24], "little") & 0x2000) or pe[24:26] != b"\x0b\x02"):
            raise FreezeError(f"not a Windows x64 PE DLL: {path}")
    except OSError as exc:
        raise FreezeError(f"cannot read native media build input: {path}") from exc
    return path


def freeze_core(out: Path, uv: str, scratch: Path, version: str, env: dict[str, str] | None = None,
                *, dxgi_nvenc_dll: Path | None = None) -> Path:
    env = dict(os.environ if env is None else env)
    env.pop(NVENC_FREEZE_ENV, None)  # an inherited value is not an explicit package input
    if dxgi_nvenc_dll is not None:
        env[NVENC_FREEZE_ENV] = str(nvenc_freeze_input(dxgi_nvenc_dll))
    if WINDOWS:
        version_file = scratch / "anx-version.txt"
        version_file.write_text(version_file_text(version, "Agent Nexus", "anx"), encoding="utf-8")
        env["ANX_VERSION_FILE"] = str(version_file)
    remove(out / "core")
    _pyinstaller(uv, REPO, [], SPEC, out, scratch / "work-core", env)
    return out / "core"


def entry_source(module: str, *, device: bool = False) -> str:
    """The frozen builtin's entry: runpy, as ``python -m`` ran it, so the module keeps its own
    ``if __name__ == "__main__"`` block. On Windows the bootloader pointed the DLL search at ``_internal``
    (SetDllDirectoryW) and every shell, git or python the device plugin runs would inherit it and load our
    DLLs first: reset first, as cli._frozen_windows_startup does for the core (extension modules are loaded
    with LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR and do not need it)."""
    return ("import sys\n"
            "if sys.platform == 'win32':\n"
            "    try:\n"
            "        import ctypes\n"
            "        ctypes.windll.kernel32.SetDllDirectoryW(None)\n"
            "    except Exception:\n"
            "        pass\n"
            + ("if sys.argv[1:2] == ['--audio-preview-worker']:\n"
               "    from src.audio_decode import worker\n"
               "    sys.exit(worker(sys.argv[2:]))\n" if device else "")
            + "import runpy\n"
            f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)\n")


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
                   version: str, env: dict[str, str] | None = None) -> Path:
    source = REPO / "builtins" / name
    target = out / "builtins" / name
    remove(target)
    entry = scratch / f"{name}_entry.py"
    entry.write_text(entry_source(module, device=name == "device"), encoding="utf-8")
    version_file = None
    if WINDOWS:
        version_file = scratch / f"{name}-version.txt"
        version_file.write_text(version_file_text(version, f"Agent Nexus {name}", exe_name(name)), encoding="utf-8")
    spec = scratch / f"{name}.spec"
    spec.write_text(render_spec(name, project, module, entry, version_file), encoding="utf-8")
    _pyinstaller(uv, project, flags, spec, target, scratch / f"work-{name}", dict(os.environ if env is None else env))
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


# -- macOS signing ----------------------------------------------------------------------------------------------

def _is_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf")


def sign_macos(tree: Path, identity: str, hardened: bool = True) -> int:
    """Sign every Mach-O under ``tree`` inside-out (deepest first, the programs last): a notarized app may hold no
    unsigned or ad-hoc code, and a library signed after its loader breaks the loader. The macOS app carries the
    frozen runtime in ``Contents/Resources/runtime`` (build_desktop.py), so this runs on that whole folder (the
    tools too) before Tauri seals the bundle.

    ``hardened``: the hardened runtime with our entitlements, for a Developer ID (notarization requires it). Off
    for ad hoc and the self-signed certificate: library validation under the hardened runtime wants a Team ID,
    which neither has, so ``_internal``'s libraries would be refused at load time."""
    machos = [p for p in tree.rglob("*") if p.is_file() and not p.is_symlink() and _is_macho(p)]
    machos.sort(key=lambda p: (-len(p.relative_to(tree).parts), str(p)))
    options = ["--options", "runtime", "--entitlements", str(ENTITLEMENTS)] if hardened else []
    # Only Developer ID notarization needs a network timestamp. Self-signed runtimes contain hundreds
    # of Mach-Os and should not make a timestamp-server round trip for every file.
    timestamp = ["--timestamp"] if hardened and identity != "-" else []
    for path in machos:
        identifier = RUNTIME_IDS.get(path.relative_to(tree).as_posix())
        id_args = ["--identifier", identifier] if identifier else []
        subprocess.run(["codesign", "--force", *timestamp, *options, *id_args, "--sign", identity, str(path)], check=True)
    return len(machos)


def sign_windows(files: list[Path]) -> list[Path]:
    """The Authenticode signing hook for every Windows program we ship (the frozen ``anx.exe`` and builtin exes,
    the forwarder, before they are zipped into the runtime). Empty on purpose: there is no code-signing
    certificate yet. To sign later (SignPath or a certificate in the release environment), sign each file here
    in place and return the signed ones; build_desktop.py calls it for the forwarder, freeze.py for the frozen
    trees, so everything inside the installer is covered. Until then antivirus false positives are kept down by
    a bootloader built from source (``--bootloader-from-source``), no UPX, onedir only and a full version resource
    on every exe, and CI scans the frozen tree with Windows Defender."""
    return []


def bootloader_env(env: dict[str, str]) -> dict[str, str]:
    """``env`` for a PyInstaller whose bootloader is compiled on this machine (from the pinned sdist) instead of the
    prebuilt one in the wheel: the prebuilt bootloaders are shared with plenty of malware and trip antivirus
    heuristics. Needs a C compiler (MSVC on Windows runners)."""
    return {**env, "UV_NO_BINARY_PACKAGE": "pyinstaller", "PYINSTALLER_COMPILE_BOOTLOADER": "1"}


def platform_tag() -> str:
    """``linux-x86_64``, ``windows-amd64``, ``darwin-arm64``: one output folder per target, never mixed."""
    system = {"win32": "windows"}.get(sys.platform, sys.platform)
    return f"{system}-{platform.machine().lower() or 'unknown'}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO / "build" / "frozen" / platform_tag())
    parser.add_argument("--uv", default=shutil.which("uv") or "uv")
    parser.add_argument("--only", choices=["core", "builtins"])
    parser.add_argument("--dxgi-nvenc-dll", type=Path, metavar="DLL",
                        help="Windows x64 core: include an explicitly built optional native media DLL")
    parser.add_argument("--sign-identity", help="macOS: codesign identity for every Mach-O (build_desktop.py signs the "
                                                "whole bundled runtime again before Tauri seals the app)")
    parser.add_argument("--hardened", action="store_true", help="macOS: with --sign-identity, the hardened runtime "
                                                                "(a Developer ID; never for ad hoc or self-signed)")
    parser.add_argument("--bootloader-from-source", action="store_true",
                        help="compile PyInstaller's bootloader here instead of using the prebuilt one (Windows "
                             "release and CI builds: fewer antivirus false positives)")
    parser.add_argument("--smoke", type=Path, metavar="TREE", help="only run scripts/frozen_smoke.py on a frozen tree")
    args = parser.parse_args(argv)
    if args.dxgi_nvenc_dll is not None and (args.only == "builtins" or args.smoke):
        parser.error("--dxgi-nvenc-dll requires freezing the Windows core")
    try:
        if args.smoke:
            print(json.dumps(smoke(args.smoke.resolve()), ensure_ascii=False, indent=1))
            return 0
        out = args.out.resolve()
        out.mkdir(parents=True, exist_ok=True)
        version = versioning.read_version(REPO)
        env = bootloader_env(dict(os.environ)) if args.bootloader_from_source else dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="anx-freeze-") as scratch:
            if args.only in (None, "core"):
                freeze_core(out, args.uv, Path(scratch), version, env, dxgi_nvenc_dll=args.dxgi_nvenc_dll)
            if args.only in (None, "builtins"):
                for name, project, flags, module in python_builtins():
                    freeze_builtin(name, project, flags, module, out, args.uv, Path(scratch), version, env)
        if args.sign_identity and sys.platform == "darwin":
            print(f"signed {sign_macos(out, args.sign_identity, args.hardened)} Mach-O files")
        if WINDOWS:
            sign_windows(sorted(out.rglob("*.exe")))
        print(json.dumps({"out": str(out), "version": version, "sizes": check_tree(out)}, indent=1))
    except (FreezeError, subprocess.CalledProcessError) as exc:
        print(f"freeze: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
