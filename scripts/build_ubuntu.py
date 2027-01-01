"""Build the Ubuntu amd64 Debian package (and the same tree as a relocatable tar.xz) from the frozen program.

The package installs the program itself, never source (docs/design.md §9.5.2)::

    /usr/lib/agent-nexus/core/anx + core/_internal/        the frozen core (scripts/freeze.py)
    /usr/lib/agent-nexus/builtins/<name>/bin/anx-<name>    each Python builtin, frozen; mcpkit as source (a path
                                                            dependency of user-installed plugins, never run)
    /usr/lib/agent-nexus/tools/{uv, rg, muxi-p2p-agent}    uv only for plugins the user installs
    /usr/lib/agent-nexus/default-config.json               a new root's first configuration
    /usr/lib/agent-nexus/{SHA256.json, VERSION}            the program's manifest and version
    /usr/lib/agent-nexus/{ubuntu_launcher.py, remote_windows.py, agent-nexus, startup.html}
                                                            the GTK shell on the distro's python3 + gi
    /usr/lib/agent-nexus/libanx_picture.so                 the remote desktop's picture in it (desktop/picture)
    /usr/bin/anx -> ../lib/agent-nexus/core/anx            the frozen core itself
    /usr/bin/agent-nexus                                   the launcher

Nothing is copied into the data root, built or synced on the machine: the launcher runs ``core/anx --root``.
Freeze on the oldest Ubuntu the package supports (22.04 in CI): a onedir only runs on its build's glibc or newer, and
so does the picture's library.

    uv run --no-project python scripts/freeze.py --out build/frozen/linux-x86_64
    (cd desktop/picture && cargo rustc --release --locked --lib --crate-type cdylib)
    uv run python scripts/build_ubuntu.py --uv "$(command -v uv)" [--frozen build/frozen/linux-x86_64]
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import tarfile
from pathlib import Path, PurePosixPath

import build_release
from build_release import ROOT, load_enrollment, private_entries


def source_version(root=ROOT):
    """The single version source, agent_nexus/__init__.py (design section 10; see scripts/version.py)."""
    text = (Path(root) / "agent_nexus/__init__.py").read_text(encoding="utf-8")
    return re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", text, re.M).group(1)


#: Debian package version; never a literal here (scripts/version.py check enforces it).
VERSION = source_version()

PACKAGE = "agent-nexus"
PRIVATE_PACKAGE = "agent-nexus-private"
#: Installed program directory, launcher command and desktop entry / icon name.
LIB = "usr/lib/agent-nexus/"
LAUNCHER = "agent-nexus"
DESKTOP_ID = "agent-nexus"
#: The frozen core inside LIB; /usr/bin/anx links to it (the bootloader finds its _internal through /proc/self/exe).
CORE = "core/anx"
#: desktop/picture built as a library for the launcher (packaging/ubuntu/remote_windows.py).
PICTURE = "libanx_picture.so"
DEFAULT_CONFIG = build_release.DEFAULT_CONFIG
#: Package maintainer scripts (packaging/ubuntu/<name>).
SCRIPTS = ("postinst", "prerm", "postrm")


#: Mode of an entry that is a symlink; its data is the (relative) link target.
SYMLINK = None


def tar_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz", format=tarfile.GNU_FORMAT, preset=3) as archive:
        directories = {parent.as_posix() for name in entries for parent in PurePosixPath(name).parents
                       if parent.as_posix() != "."}
        for directory in sorted(directories, key=lambda path: (path.count("/"), path)):
            info = tarfile.TarInfo(directory + "/")
            info.type, info.mode, info.uid, info.gid = tarfile.DIRTYPE, 0o755, 0, 0
            info.uname = info.gname = "root"
            archive.addfile(info)
        for name, (data, mode) in sorted(entries.items()):
            info = tarfile.TarInfo(name)
            info.uid, info.gid = 0, 0
            info.uname = info.gname = "root"
            if mode is SYMLINK:
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, data.decode(), 0o777
                archive.addfile(info)
                continue
            info.size, info.mode = len(data), mode
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def ar_member(name, data):
    header = f"{name+'/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode("ascii")
    assert len(header) == 60
    return header + data + (b"\n" if len(data) % 2 else b"")


def linux_x86_64(data):
    return data[:4] == b"\x7fELF" and data[18:20] == b"\x3e\x00"


def executable(path, data):
    """The mode a program file keeps in the package: a program (its x bit, an ELF, a script) 0755, else 0644."""
    return 0o755 if path.stat().st_mode & 0o111 or data[:4] == b"\x7fELF" or data[:2] == b"#!" else 0o644


@contextlib.contextmanager
def linux_target():
    """build_release's layout names (core/anx, tools/uv) for Linux, whatever machine runs this."""
    saved = build_release.TARGET
    build_release.TARGET = "linux"
    try:
        yield
    finally:
        build_release.TARGET = saved


def program_entries(frozen, uv, rg=None):
    """{relative name: (data, mode)} of the program under LIB, from scripts/freeze.py's output ``frozen``
    (build_release.frozen_files: the frozen core and builtins, mcpkit's source, tools)."""
    binary = Path(uv).read_bytes()
    if not linux_x86_64(binary):
        raise ValueError("--uv must be a Linux x86_64 ELF executable")
    entries = {}
    with linux_target():
        files = list(build_release.frozen_files(frozen, uv=uv, rg=rg))
    for source, relative in files:
        if source.is_symlink():
            entries[relative] = (os.readlink(source).encode(), SYMLINK)
            continue
        data = source.read_bytes()
        entries[relative] = (data, executable(source, data))
    core, _mode = entries[CORE]
    if not linux_x86_64(core):
        raise ValueError(f"{Path(frozen) / CORE} is not a Linux x86_64 program: freeze on Linux (scripts/freeze.py)")
    return entries


def picture_library(path=None):
    path = Path(path or ROOT / "desktop/picture/target/release" / PICTURE)
    if not path.is_file():
        raise FileNotFoundError(f"{path}: build it first (cd desktop/picture && cargo rustc --release --lib --crate-type cdylib)")
    data = path.read_bytes()
    if not linux_x86_64(data):
        raise ValueError(f"{path} is not a Linux x86_64 library")
    return data


def build(uv, out, enrollment=None, frozen=None, rg=None, portable=True, picture=None):
    """The .deb (and the portable tar.xz) of the frozen program ``frozen`` (default: build_release.default_frozen
    for Linux), with ``uv`` (a Linux x86_64 uv) as tools/uv for user-installed plugins and ``picture`` (default: where
    cargo leaves it) as libanx_picture.so."""
    private = bool(enrollment)
    enrollment_data = load_enrollment(enrollment) if private else None
    name = PRIVATE_PACKAGE if private else PACKAGE
    if frozen is None:
        with linux_target():
            frozen = build_release.default_frozen()
    program = program_entries(frozen, uv, rg)
    config = json.loads((ROOT / "config/client.example.json").read_bytes())
    config["cloud"]["enabled"] = False
    config["services"]["device"]["settings"] = {"bash_path": "/bin/bash"}
    program[DEFAULT_CONFIG] = ((json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode(), 0o644)
    if private:
        for relative, data in private_entries(enrollment_data).items():
            program[relative] = (data, 0o644)
    program[PICTURE] = (picture_library(picture), 0o644)
    program["VERSION"] = (VERSION.encode() + b"\n", 0o644)
    manifest = {relative: hashlib.sha256(b"symlink:" + data if mode is SYMLINK else data).hexdigest()
                for relative, (data, mode) in program.items()}
    program["SHA256.json"] = (json.dumps(manifest, indent=2, sort_keys=True).encode(), 0o644)
    entries = {LIB + relative: value for relative, value in program.items()}
    for filename in ("ubuntu_launcher.py", LAUNCHER):
        entries[LIB + filename] = ((ROOT / "packaging/ubuntu" / filename).read_bytes(), 0o755)
    entries[LIB + "remote_windows.py"] = ((ROOT / "packaging/ubuntu/remote_windows.py").read_bytes(), 0o644)
    entries[LIB + "startup.html"] = ((ROOT / "desktop/dist/index.html").read_bytes(), 0o644)
    entries["usr/bin/" + LAUNCHER] = (f'#!/bin/sh\nexec /{LIB}{LAUNCHER} "$@"\n'.encode(), 0o755)
    # `anx` in the owner's own terminals is the frozen core (relative, so the package also unpacks anywhere).
    entries["usr/bin/anx"] = (f"../lib/agent-nexus/{CORE}".encode(), SYMLINK)
    # System mode (ubuntu_launcher.py): the core as a root service, the session helper per login.
    entries["usr/lib/systemd/system/agent-nexus.service"] = ((ROOT / "packaging/ubuntu/agent-nexus.service").read_bytes(), 0o644)
    entries["etc/xdg/autostart/agent-nexus-session.desktop"] = ((ROOT / "packaging/ubuntu/agent-nexus-session.desktop").read_bytes(), 0o644)
    entries[f"usr/share/applications/{DESKTOP_ID}.desktop"] = ((ROOT / f"packaging/ubuntu/{DESKTOP_ID}.desktop").read_bytes(), 0o644)
    entries[f"usr/share/icons/hicolor/128x128/apps/{DESKTOP_ID}.png"] = ((ROOT / "agent_nexus/static/icon.png").read_bytes(), 0o644)
    control = f"""Package: {name}
Version: {VERSION}
Architecture: amd64
Maintainer: agent-nexus maintainers
Depends: python3 (>= 3.10), ca-certificates, systemd
Recommends: python3-gi, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, gir1.2-ayatanaappindicator3-0.1, xdg-utils, gnome-shell-extension-appindicator
Provides: agent-nexus-desktop
Conflicts: {PACKAGE if private else PRIVATE_PACKAGE}
Replaces: {PACKAGE if private else PRIVATE_PACKAGE}
Section: devel
Priority: optional
Description: Agent Nexus desktop, device plugin and outbound gateway connector
 The frozen Agent Nexus program (/usr/lib/agent-nexus, /usr/bin/anx), a per-user
 GTK/WebKit console on the distro's python3-gi and a system tray. Nothing is
 built or downloaded on first start.
 Close the window to keep services running; quit from the tray to stop all owned services.
 .
 The core runs as the root system service agent-nexus.service (/var/lib/agent-nexus);
 the window and the session helper (remote desktop) are per user.
 .
 Servers without a desktop: apt install --no-install-recommends ./agent-nexus_*.deb,
 then `sudo agent-nexus join <invite>`.
"""
    control_entries = {"control": (control.encode(), 0o644),
                       "conffiles": (b"/etc/xdg/autostart/agent-nexus-session.desktop\n", 0o644),
                       "md5sums": ("\n".join(hashlib.md5(data).hexdigest() + "  " + path for path, (data, mode) in sorted(entries.items()) if mode is not SYMLINK).encode() + b"\n", 0o644)}
    for script in SCRIPTS:
        control_entries[script] = ((ROOT / "packaging/ubuntu" / script).read_bytes().replace(b"\r\n", b"\n"), 0o755)
    out.mkdir(parents=True, exist_ok=True)
    deb = out / f"{name}_{VERSION}_amd64.deb"
    temporary = deb.with_name(deb.name + ".tmp")
    temporary.write_bytes(b"!<arch>\n" + ar_member("debian-binary", b"2.0\n") + ar_member("control.tar.xz", tar_bytes(control_entries)) + ar_member("data.tar.xz", tar_bytes(entries)))
    temporary.replace(deb)
    written = [deb]
    if portable:
        tree = {path.removeprefix(LIB): value for path, value in entries.items() if path.startswith(LIB)}
        tree["start.sh"] = (b'#!/bin/sh\nset -eu\ncd "$(dirname "$0")"\nexec /usr/bin/python3 "$PWD/ubuntu_launcher.py" "$@"\n', 0o755)
        portable_file = out / f"{name}_{VERSION}_linux-amd64.tar.xz"
        portable_file.write_bytes(tar_bytes(tree))
        written.append(portable_file)
    if private:
        from mcpkit.config import protect
        for path in written:
            protect(path)
    print("Ubuntu artifacts:", ", ".join(path.name for path in written))
    return written


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--uv", type=Path, required=True, help="Linux x86_64 uv, shipped as tools/uv for the "
                                                                "plugins a user installs")
    parser.add_argument("--frozen", type=Path, help="scripts/freeze.py output on Linux (default: ANX_FROZEN, else "
                                                    "build/frozen/linux-<arch>)")
    parser.add_argument("--picture", type=Path, help=f"{PICTURE} (default: desktop/picture/target/release)")
    parser.add_argument("--rg", help="ripgrep to bundle as tools/rg (default: rg on PATH)")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts/ubuntu")
    parser.add_argument("--enrollment-file", type=Path)
    parser.add_argument("--no-portable", action="store_true", help="only the .deb, not the portable tar.xz")
    args = parser.parse_args()
    build(args.uv, args.out, args.enrollment_file, frozen=args.frozen, rg=args.rg, portable=not args.no_portable, picture=args.picture)
