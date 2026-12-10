"""Where the configuration root is, and which file in it is the configuration.

The same rules are implemented by ``find_root`` in the desktop shell
(``desktop/src-tauri/src/bootstrap.rs``):

1. ``ANX_ROOT``, else the legacy ``MCPM_ROOT``.
2. Development: the nearest directory upward (from the working directory, then
   from this package) holding ``agent-nexus.json`` or ``mcp-manager.json``. A
   versioned runtime (``<root>/runtime/<tag>/`` with ``.anx-runtime-complete``)
   is never the root: its bundled config stands for ``<root>``.
3. Installed: ``%LOCALAPPDATA%\\AgentNexus`` / ``~/Library/Application Support/AgentNexus`` (macOS) /
   ``$XDG_DATA_HOME/agent-nexus``.
   The legacy installed root (``%LOCALAPPDATA%\\Roc\\MCPManager\\client``,
   ``~/.local/share/roc-mcp-manager/client``) is never used in place: it stays
   the rollback target, and copying it over is ``anx migrate`` (M3).

A frozen build (PyInstaller onedir, ``sys.frozen``) has no source tree to walk up from: ``ANX_ROOT``, then the
versioned runtime it sits in (``<root>/runtime/<tag>/core/anx``), then the Ubuntu system root when its marker
exists, then the installed root (:func:`frozen_root`).

Inside a root ``agent-nexus.json`` wins over ``mcp-manager.json``. A root that
only has the legacy file is read but never written: the first write creates
``agent-nexus.json`` from it and leaves ``mcp-manager.json`` byte-for-byte
unchanged, so the previous release can still be started as a rollback.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import env

CONFIG_NAME = "agent-nexus.json"
LEGACY_CONFIG_NAME = "mcp-manager.json"
CONFIG_NAMES = (CONFIG_NAME, LEGACY_CONFIG_NAME)
STATE_DIR_NAME = ".anx"
LEGACY_STATE_DIR_NAME = ".mcp-manager"

WINDOWS_DATA_DIR = "AgentNexus"
LINUX_DATA_DIR = "agent-nexus"
LEGACY_WINDOWS_DATA_DIR = Path("Roc/MCPManager/client")
LEGACY_LINUX_DATA_DIR = Path("roc-mcp-manager/client")
#: The Ubuntu system service's root (packaging/ubuntu/ubuntu_launcher.py SYSTEM_ROOT / SYSTEM_MARKER).
SYSTEM_ROOT = "/var/lib/agent-nexus"
SYSTEM_MARKER = ".system"

PACKAGE_DIR = Path(__file__).resolve().parent

#: True in a PyInstaller build. Code that must see a test's monkeypatched ``sys.frozen`` calls :func:`is_frozen`.
FROZEN = bool(getattr(sys, "frozen", False))


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """The folder of this program: frozen, the one holding ``anx(.exe)`` and ``_internal`` (``<runtime>/core``);
    from source, the project holding the ``agent_nexus`` package (a checkout, a versioned runtime)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return PACKAGE_DIR.parent


def program_dir() -> Path:
    """The folder the program's parts sit side by side in (``builtins``, ``tools``): frozen, the parent of
    :func:`app_dir` (``<root>/runtime/<tag>``, ``/usr/lib/agent-nexus``); from source, the project itself."""
    return app_dir().parent if is_frozen() else PACKAGE_DIR.parent


def builtin_candidates() -> list[Path]:
    """Where bundled plugins may be, in order (registry.discover uses the first that exists)."""
    if is_frozen():
        return [program_dir() / "builtins"]
    return [PACKAGE_DIR / "builtins", PACKAGE_DIR.parent / "builtins"]


def builtins_dir() -> Path:
    """The bundled plugins: frozen, ``builtins`` beside ``core`` (the frozen package lies in ``core/_internal``,
    so the source rule would look inside it); from source, ``agent_nexus/builtins`` if present, else the
    project's ``builtins``."""
    candidates = builtin_candidates()
    return next((path for path in candidates if path.is_dir()), candidates[-1])


def anx_exe() -> Path:
    """The frozen ``anx`` itself (only meaningful when frozen)."""
    return app_dir() / ("anx.exe" if sys.platform == "win32" else "anx")


def console_python() -> str:
    """This interpreter, but ``python.exe`` for ``pythonw.exe``: a child that talks over stdio or opens a
    console window needs the console one (pythonw has no standard handles)."""
    python = sys.executable
    if os.name == "nt" and python.lower().endswith("pythonw.exe"):
        console = python[:-len("pythonw.exe")] + "python.exe"
        python = console if os.path.isfile(console) else python
    return python


def self_argv(*python_flags: str) -> list[str]:
    """How to run this program's ``anx`` again: the frozen executable, else ``python [flags] -m agent_nexus.cli``
    (``-I`` for a child started as another account, which must not import from its working folder)."""
    if is_frozen():
        return [str(anx_exe())]
    return [console_python(), *python_flags, "-m", "agent_nexus.cli"]


#: What the PyInstaller bootloader adds to its own process's environment; a child must not inherit them.
_PYI_PREFIXES = ("_PYI_",)
_PYI_KEYS = ("_MEIPASS2",)
_LIBRARY_PATHS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH")


def _bundle_dirs() -> list[str]:
    """Frozen: the folders our own libraries live in (``_internal``, the exe's folder)."""
    found = [str(app_dir())]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        found.append(str(bundle))
    return [os.path.normcase(os.path.abspath(item)) for item in found]


def _without_bundle(value: str, bundles: list[str]) -> str:
    """``value`` (a library search path) without the entries inside our own bundle; the user's stay, in order."""
    kept = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        resolved = os.path.normcase(os.path.abspath(entry))
        if any(resolved == bundle or resolved.startswith(bundle.rstrip(os.sep) + os.sep) for bundle in bundles):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _restore_library_paths(env: dict[str, str]) -> None:
    """In place: ``<NAME>_ORIG`` back to ``<NAME>`` when the bootloader left one; otherwise only the entries
    pointing into our bundle go. The runtime hook (packaging/pyinstaller/rthook_library_path.py) already did the
    ``_ORIG`` step for this process, so a missing ``_ORIG`` usually means the value is the user's own (a CUDA /
    conda / nix setup) and must reach the child unchanged."""
    bundles = _bundle_dirs()
    for key in _LIBRARY_PATHS:
        original = env.pop(key + "_ORIG", None)
        if original is not None:
            env[key] = original
        elif key in env:
            kept = _without_bundle(env[key], bundles)
            if kept:
                env[key] = kept
            else:
                env.pop(key)


def restore_library_path() -> None:
    """Frozen on Linux / macOS: make sure this process's own ``LD_LIBRARY_PATH`` (``DYLD_*``) is what the caller had.

    The loader read the bootloader's value when the process started and keeps using it for our own libraries;
    the variable itself only reaches children. The runtime hook normally did this already; repeating it must not
    drop the user's value, so without ``_ORIG`` only our bundle's entries go. Done once at startup, a child we
    start without an explicit ``env`` (webbrowser's xdg-open, pystray's helpers) gets the user's value too;
    clean_env still covers the ``_PYI_*`` keys."""
    if not is_frozen() or os.name == "nt":
        return
    _restore_library_paths(os.environ)  # type: ignore[arg-type]


def clean_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``env`` (default: this process's) for a program that is not this one.

    Frozen, the bootloader puts ``_internal`` first on ``LD_LIBRARY_PATH`` (macOS: ``DYLD_*``) and keeps the
    caller's value in ``<NAME>_ORIG``: passed on, a ``git`` or ``xdg-open`` would load our bundled libssl / libz
    instead of the system's. The original value comes back; without ``_ORIG`` only the entries into our bundle
    go, so a user's own library path (also one handed in for another account) survives. The ``_PYI_*`` keys
    would make another frozen program think it is our own onefile child. From source nothing but those keys
    changes."""
    result = dict(os.environ if env is None else env)
    for key in list(result):
        if key.startswith(_PYI_PREFIXES) or key in _PYI_KEYS:
            result.pop(key)
    if is_frozen():
        _restore_library_paths(result)
    return result


def has_config(directory: Path) -> bool:
    return any((Path(directory) / name).is_file() for name in CONFIG_NAMES)


def config_path(root: Path) -> Path:
    """The file to read: ``agent-nexus.json``, else ``mcp-manager.json``.

    When neither exists this is the new name, which is also where a write goes.
    """
    root = Path(root)
    for name in CONFIG_NAMES:
        if (root / name).is_file():
            return root / name
    return root / CONFIG_NAME


def write_path(root: Path) -> Path:
    """Writes always go to ``agent-nexus.json``; the legacy file stays untouched."""
    return Path(root) / CONFIG_NAME


def read_config(root: Path) -> dict[str, Any]:
    """The configuration object, ``{}`` when the root has none."""
    path = config_path(root)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a JSON object")
    return data


def find_root(starts: Iterable[Path]) -> Path | None:
    for start in starts:
        start = Path(start).resolve()
        for directory in (start, *start.parents):
            if has_config(directory):
                return directory
    return None


def env_root(environ: Mapping[str, str] | None = None) -> Path | None:
    value = env.get("ROOT", environ=environ)
    return Path(value).resolve() if value else None


def _data_home(environ: Mapping[str, str]) -> Path | None:
    configured = env.get("DATA_HOME", environ=environ)
    if configured:
        return Path(configured)
    if sys.platform == "win32":
        local = environ.get("LOCALAPPDATA")
        return Path(local) if local else None
    xdg = environ.get("XDG_DATA_HOME")
    return Path(xdg) if xdg else Path.home() / ".local" / "share"


def installed_root(environ: Mapping[str, str] | None = None) -> Path | None:
    environ = os.environ if environ is None else environ
    if sys.platform == "darwin":
        # The desktop shell's root (bootstrap.rs user_data_base / default_root): the same folder whichever
        # of the two finds it first.
        configured = env.get("DATA_HOME", environ=environ)
        if configured:
            return Path(configured) / WINDOWS_DATA_DIR
        home = Path(environ["HOME"]) if environ.get("HOME") else Path.home()
        return home / "Library" / "Application Support" / WINDOWS_DATA_DIR
    base = _data_home(environ)
    if base is None:
        return None
    return base / (WINDOWS_DATA_DIR if sys.platform == "win32" else LINUX_DATA_DIR)


def legacy_installed_root(environ: Mapping[str, str] | None = None) -> Path | None:
    environ = os.environ if environ is None else environ
    base = _data_home(environ)
    if base is None:
        return None
    return base / (LEGACY_WINDOWS_DATA_DIR if sys.platform == "win32" else LEGACY_LINUX_DATA_DIR)


#: Written by the desktop shell into a finished versioned runtime (``<root>/runtime/<version>-<hash>/``).
RUNTIME_MARKER = ".anx-runtime-complete"


#: Written by the installer's ``--prepare-runtime`` (bootstrap.rs) once it built every Python environment of a versioned
#: runtime: holds the runtime's tag (its folder name, or the folder is ``<tag>-r2``...).
ENV_READY_MARKER = ".anx-env-ready"


def env_prepared(runtime: Path) -> bool:
    """Whether ``runtime`` is a versioned runtime whose environments the installer built for it (bootstrap.rs
    ``env_prepared``): its builtins' ``.venv`` are complete, so they start without a syncing ``uv run``."""
    if not (runtime / RUNTIME_MARKER).is_file():
        return False
    try:
        tag = (runtime / ENV_READY_MARKER).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return False
    return bool(tag) and (runtime.name == tag or runtime.name.startswith(tag + "-r"))


def runtime_root(path: Path) -> Path | None:
    """The data root when ``path`` lies inside an installed versioned runtime (``<root>/runtime/<tag>/...`` with the
    completion marker), else None. Such a runtime also holds the bundled ``agent-nexus.json``, which must not be
    taken for the root (an ``anx`` launched from the runtime's venv, e.g. the per-run or PATH shim)."""
    for parent in [path, *path.parents]:
        if parent.parent.name == "runtime" and (parent / RUNTIME_MARKER).is_file():
            return parent.parent.parent
    return None


def system_root(environ: Mapping[str, str] | None = None) -> Path | None:
    """The Ubuntu system service's root when this machine has one (its ``.system`` marker), else None."""
    if not sys.platform.startswith("linux"):
        return None
    environ = os.environ if environ is None else environ
    root = Path(environ.get("ANX_SYSTEM_ROOT") or SYSTEM_ROOT)
    return root if (root / SYSTEM_MARKER).is_file() else None


def frozen_root(environ: Mapping[str, str] | None = None, executable: Path | None = None) -> Path:
    """The root of a frozen build without ``--root``. It never falls back to a folder next to the program: that
    is ``_internal`` or ``/usr/lib/agent-nexus``, which is not a data root."""
    explicit = env_root(environ)
    if explicit is not None:
        return explicit
    runtime = runtime_root((executable or app_dir()).resolve())
    if runtime is not None:
        return runtime
    system = system_root(environ)
    if system is not None:
        return system
    installed = installed_root(environ)
    if installed is None:
        raise RuntimeError("no data root: set ANX_ROOT or pass --root")
    return installed.resolve()


def default_root(environ: Mapping[str, str] | None = None, cwd: Path | None = None,
                 package: Path | None = None) -> Path:
    explicit = env_root(environ)
    if explicit is not None:
        return explicit
    if package is None and is_frozen():
        return frozen_root(environ)
    package = package or Path(__file__).resolve().parent
    found = find_root([cwd or Path.cwd()])
    if found is not None:
        return runtime_root(found) or found
    runtime = runtime_root(package)
    if runtime is not None:
        return runtime
    found = find_root([package])
    if found is not None:
        return found
    installed = installed_root(environ)
    if installed is not None:
        return installed.resolve()
    return Path(__file__).resolve().parents[1]
