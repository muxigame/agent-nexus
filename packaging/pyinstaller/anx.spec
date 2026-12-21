# -*- mode: python ; coding: utf-8 -*-
"""The frozen core: one console-subsystem onedir ``core/anx(.exe)`` + ``core/_internal`` (docs/design.md §9.5).

Built by ``python scripts/freeze.py`` (``uv run --group freeze pyinstaller ... anx.spec``), never by hand: freeze.py
generates the Windows version resource and checks the result. Decisions behind the options:

- onedir, never onefile: onefile unpacks into %TEMP% on every start and runs the program as a child of the
  bootloader, which breaks pid tracking (anx-manager.state, kill_tree).
- console only (no windowed twin): the core and the session helper are started with CREATE_NO_WINDOW.
- optimize=1, not 2: fastmcp and mcpkit build tool descriptions from docstrings.
- no UPX: it trips antivirus heuristics and slows every start.
- run-time options ``X utf8`` and ``u``: the frozen interpreter may ignore PYTHONUTF8 / PYTHONUNBUFFERED in the
  environment, and the desktop shell reads the core's output as UTF-8 lines.
- never a file named ``agent-nexus.json`` in the tree: a config inside the program would be taken for a root.
"""
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

REPO = Path(SPECPATH).resolve().parents[1]
WINDOWS = sys.platform == "win32"
MACOS = sys.platform == "darwin"

hiddenimports = [
    # uvicorn imports its protocol and loop implementations by name (cli.py pins h11 / websockets-sansio / asyncio)
    *collect_submodules("uvicorn"),
    # imported inside functions or by name (vnc._backend, the hidden verbs): collect the whole package
    *collect_submodules("agent_nexus", filter=lambda name: not name.startswith("agent_nexus.builtins")),
    *collect_submodules("mcpkit"),
    "agent_nexus.vnc_h264",
]
if WINDOWS:
    hiddenimports += ["agent_nexus.vnc_dxgi", "agent_nexus.winsession", "agent_nexus.winjob", "agent_nexus.winspawn"]
if MACOS:
    hiddenimports += ["agent_nexus.vnc_mac"]
if sys.platform.startswith("linux"):
    hiddenimports += collect_submodules("Xlib")
# pystray picks its backend at import time, so importing it on a build host without a display fails and
# collect_submodules would return nothing: list its modules from the files instead.
import importlib.util

_pystray = importlib.util.find_spec("pystray")
hiddenimports += [f"pystray.{p.stem}" for location in _pystray.submodule_search_locations
                  for p in Path(location).glob("*.py") if p.stem != "__init__"]

datas = [
    # static/, agents/assets, geo_cn_cities.json (the bundled builtins ship beside core, not inside it)
    *collect_data_files("agent_nexus", excludes=["builtins/**", "native/**", "**/__pycache__/**"]),
    # the versioned contracts, where device_contract.schema_path looks (as build_hooks.py places them in a wheel)
    *[(str(schema), "agent_nexus/schemas") for schema in sorted((REPO / "schemas").glob("*.json"))],
    # packages that read their own version through importlib.metadata
    *copy_metadata("fastmcp"),
    *copy_metadata("mcp"),
    *copy_metadata("opentelemetry-api"),
    # certifi's cacert.pem: httpx's default trust, and the runtime hook's last resort for the default TLS
    # context on a machine where the interpreter's compiled-in CA location does not exist (macOS)
    *collect_data_files("certifi"),
]
binaries = []
if WINDOWS and (native_media := os.environ.get("ANX_FREEZE_DXGI_NVENC_DLL")):
    # Explicit input set by freeze_core; same location used by the opt-in ctypes adapter.
    binaries.append((native_media, "agent_nexus/native"))
    datas.append((str(REPO / "agent_nexus" / "native" / "LICENSE-nvEncodeAPI.txt"), "agent_nexus/native"))
for package in ["av", *(["winpty"] if WINDOWS else []), *(["objc", "AppKit", "Foundation", "Quartz"] if MACOS else [])]:
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

a = Analysis(
    [str(Path(SPECPATH) / "anx_entry.py")],
    pathex=[str(REPO)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[str(Path(SPECPATH) / "rthook_library_path.py")],
    # dev and server-only parts the client never imports
    excludes=["pytest", "_pytest", "tkinter", "agent_nexus.builtins"],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [("u", None, "OPTION"), ("X utf8", None, "OPTION")],
    exclude_binaries=True,
    name="anx",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    # macOS: freeze.py signs every Mach-O inside-out afterwards (hardened runtime, packaging/macos/core.entitlements)
    codesign_identity=None,
    entitlements_file=None,
    version=os.environ.get("ANX_VERSION_FILE") if WINDOWS else None,
    icon=str(REPO / "desktop" / "src-tauri" / "icons" / "icon.ico") if WINDOWS else None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="core",
)
