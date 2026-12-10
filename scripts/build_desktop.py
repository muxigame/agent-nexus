"""Build the desktop app (Windows installer, macOS app) around the frozen runtime (docs/design.md §9.5.1).

The runtime is scripts/freeze.py's output packaged by scripts/build_release.py (``--frozen``): no Python
environment is built on the user's machine, ever. On Windows it is embedded in ``agent-nexus.exe`` and unpacked to
``<root>\\runtime\\<tag>`` by the installer (``--prepare-runtime``: unpack, then ``core\\anx.exe self-check``),
together with the native ``anx.exe`` forwarder (desktop/anx-forwarder, ``--forwarder build``) that
``--install-cli`` puts on PATH. On macOS it is *not* unpacked anywhere: the app carries it as bundle resources
(``Contents/Resources/runtime``), every Mach-O in it signed inside-out before Tauri seals the bundle
(:func:`mac_runtime_resources`), and the exe embeds only the runtime's manifest (:func:`manifest_payload`).

The public edition is a Tauri NSIS installer (design section 9.1):
``cargo tauri build --bundles nsis`` (Tauri CLI 2, ``cargo install tauri-cli
--version "^2" --locked``) produces the raw ``agent-nexus.exe``, the
``*-setup.exe`` and, with ``TAURI_SIGNING_PRIVATE_KEY`` (and its password) in the
environment, the updater signature ``*-setup.exe.sig``. The private edition stays
a single portable exe built with ``cargo build`` and never gets an installer or
an updater signature (section 11.4).

On macOS the public edition is ``cargo tauri build --bundles app,dmg``: the
``.dmg`` people install from, and (signed) the updater's ``.app.tar.gz`` and
``.app.tar.gz.sig``, published as ``agent-nexus_<version>_<arch>.dmg`` and
``agent-nexus_<version>_<arch>.app.tar.gz`` (arch ``aarch64`` or ``x64``; one
build per architecture, since the runtime carries native Python and packages).
Without a Developer ID (``APPLE_SIGNING_IDENTITY``) the bundle is signed with the
project's self-signed code-signing certificate when ``MACOS_SELFSIGN_P12`` and
``MACOS_SELFSIGN_PASSWORD`` are set (made once by ``scripts/macos_selfsign.py``),
else ad hoc (:func:`mac_signing`); never left with only the linker's signature.
macOS keeps the remote desktop's 屏幕录制 / 辅助功能 grants across updates only
while the designated requirement stays the same, which a fixed certificate gives
and an ad hoc signature does not (docs/design.md section 22.1).
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import uuid
import zipfile

from build_release import (DEFAULT_CONFIG, DESKTOP_EXE, PRIVATE_DESKTOP_EXE, ROOT, artifact_name,
                           build as build_release, load_enrollment, private_entries)

#: Cargo binary (Tauri ``mainBinaryName``) of desktop/src-tauri.
CARGO_BIN = "agent-nexus"
TAURI_DIR = Path("desktop/src-tauri")
#: Updater signing (minisign) key and password, read by the Tauri CLI.
SIGNING_KEY_ENV = "TAURI_SIGNING_PRIVATE_KEY"
SIGNING_PASSWORD_ENV = "TAURI_SIGNING_PRIVATE_KEY_PASSWORD"
#: File names inside ``--signing-key-dir`` (the credentials vault keeps them there).
SIGNING_KEY_FILE = "updater.key"
SIGNING_PASSWORD_FILE = "updater.key.password"


def installer_name(version):
    """Published installer name; no spaces, so release URLs stay predictable."""
    return f"agent-nexus_{version}_x64-setup.exe"


#: Build the macOS app and disk image instead of the Windows installer (tests pin it).
MACOS = sys.platform == "darwin"


def mac_arch(triple=None):
    """``aarch64`` or ``x64`` for a Cargo target triple (default: this machine)."""
    if triple:
        return "aarch64" if triple.startswith("aarch64") else "x64"
    return "aarch64" if platform.machine() == "arm64" else "x64"


#: The bundle's identifier (tauri.conf.json ``identifier``): what macOS files the privacy grants under.
MAC_BUNDLE_ID = "io.github.muxigame.agentnexus"


#: The self-signed code-signing certificate (base64 PKCS#12) and its password, from scripts/macos_selfsign.py.
SELFSIGN_P12_ENV = "MACOS_SELFSIGN_P12"
SELFSIGN_PASSWORD_ENV = "MACOS_SELFSIGN_PASSWORD"


def mac_signing_mode(env):
    """How the .app is signed: ``developer-id`` (``APPLE_SIGNING_IDENTITY``; Tauri signs and notarizes),
    ``self-signed`` (both :data:`SELFSIGN_P12_ENV` and :data:`SELFSIGN_PASSWORD_ENV`) or ``adhoc``.
    Only one of the self-signed pair is a configuration mistake (ValueError), not a silent ad hoc build:
    ad hoc would quietly lose the privacy grants on the next update again."""
    if env.get("APPLE_SIGNING_IDENTITY"):
        return "developer-id"
    p12 = (env.get(SELFSIGN_P12_ENV) or "").strip()
    password = env.get(SELFSIGN_PASSWORD_ENV) or ""
    if p12 and password:
        return "self-signed"
    if p12 or password:
        raise ValueError(f"{SELFSIGN_P12_ENV} and {SELFSIGN_PASSWORD_ENV} must be set together")
    return "adhoc"


def mac_signing(env, identity=None):
    """``bundle.macOS`` overrides for the signature, so Tauri signs the whole bundle -- sealing Info.plist
    (its usage description), under the bundle identifier -- *before* it packs the disk image and the
    updater archive (signing the .app afterwards would not reach either). None with a Developer ID;
    with the self-signed certificate ``signingIdentity`` is its SHA-1 (``identity``, from
    :func:`selfsign_keychain`) and ``hardenedRuntime`` is off: nothing is notarized, so the hardened
    runtime buys nothing, and its library validation wants a Team ID a self-signed certificate does
    not have. Otherwise ad hoc (``signingIdentity: "-"``).

    Besides the executable the bundle carries the frozen runtime in ``Contents/Resources/runtime``, its Mach-Os
    signed beforehand with the same identity (:func:`mac_runtime_resources`), and the core runs from there as a
    child of this app; macOS attributes the core's capture and input to this app, its responsible process
    (tccd names the app bundle as the subject), so the app's signature is the one the grants hang on. A self-signed certificate makes the designated requirement
    ``identifier "<id>" and certificate leaf = H"<sha1>"``, the same for every build; an ad hoc
    signature's requirement is this build's code hash, so an update loses the grants."""
    mode = mac_signing_mode(env)
    if mode == "developer-id":
        return {}
    if mode == "self-signed":
        if not identity:
            raise ValueError("Self-signed signing needs the imported certificate's SHA-1")
        return {"signingIdentity": identity, "hardenedRuntime": False}
    return {"signingIdentity": "-"}


_IDENTITY = re.compile(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"')


def selfsign_identity(listing):
    """The single SHA-1 in ``security find-identity -p codesigning <keychain>`` output (without ``-v``:
    a self-signed certificate is not trusted, so it is never in the "valid" list, yet codesign signs
    with it)."""
    found = {match.group(1).upper() for line in listing.splitlines() if (match := _IDENTITY.match(line))}
    if len(found) != 1:
        raise RuntimeError(f"Expected one code-signing identity in {SELFSIGN_P12_ENV}, found {len(found)}")
    return found.pop()


@contextlib.contextmanager
def selfsign_keychain(env, scratch, run=subprocess.run):
    """Import the self-signed certificate into a temporary keychain on the search list and yield its
    SHA-1 for :func:`mac_signing`; afterwards the search list is restored and the keychain and the
    decoded .p12 are deleted. The keychain password is random and never leaves this process; errors
    name the ``security`` verb only, never an argument (passwords are arguments)."""
    try:
        data = base64.b64decode("".join(env[SELFSIGN_P12_ENV].split()), validate=True)
    except ValueError as exc:
        raise ValueError(f"{SELFSIGN_P12_ENV} is not base64") from exc
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    name = f"anx-selfsign-{uuid.uuid4().hex}"
    keychain = scratch / f"{name}.keychain-db"
    p12 = scratch / f"{name}.p12"
    keychain_password = secrets.token_urlsafe(24)

    def security(*args, check=True):
        result = run(["security", *args], capture_output=True, text=True)
        if check and result.returncode != 0:
            raise RuntimeError(f"security {args[0]} failed (exit {result.returncode})")
        return result

    created = listed = False
    previous = []
    try:
        fd = os.open(p12, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        previous = [line.strip().strip('"') for line in security("list-keychains", "-d", "user").stdout.splitlines()
                    if line.strip()]
        security("create-keychain", "-p", keychain_password, str(keychain))
        created = True
        security("set-keychain-settings", "-lut", "21600", str(keychain))  # no relock during a long build
        security("unlock-keychain", "-p", keychain_password, str(keychain))
        security("import", str(p12), "-k", str(keychain), "-f", "pkcs12", "-P", env[SELFSIGN_PASSWORD_ENV],
                 "-T", "/usr/bin/codesign")
        # lets codesign use the key without a GUI prompt
        security("set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", keychain_password,
                 str(keychain))
        security("list-keychains", "-d", "user", "-s", str(keychain), *previous)
        listed = True
        yield selfsign_identity(security("find-identity", "-p", "codesigning", str(keychain)).stdout)
    finally:
        p12.unlink(missing_ok=True)
        if listed:
            security("list-keychains", "-d", "user", "-s", *previous, check=False)
        if created:
            security("delete-keychain", str(keychain), check=False)


def mac_requirement(app, run=subprocess.run):
    """The designated requirement (``codesign --display -r-``) without the ``designated =>`` prefix."""
    result = run(["codesign", "--display", "-r-", str(app)], capture_output=True, text=True)
    for line in ((result.stdout or "") + "\n" + (result.stderr or "")).splitlines():
        if line.startswith("designated =>"):
            return line.split("=>", 1)[1].strip()
    raise RuntimeError(f"{app} has no designated requirement")


def check_mac_signature(app, run=subprocess.run, identity=None):
    """The built ``.app`` verifies (``codesign --verify --deep --strict``) and is signed as
    :data:`MAC_BUNDLE_ID`; returns ``adhoc``, ``self-signed`` or ``developer-id``, RuntimeError otherwise.
    With ``identity`` (the self-signed SHA-1) the designated requirement must be exactly
    ``identifier "<id>" and certificate leaf = H"<sha1>"``: what keeps the grants across updates."""
    verify = run(["codesign", "--verify", "--deep", "--strict", str(app)], capture_output=True, text=True)
    if verify.returncode != 0:
        raise RuntimeError(f"{app} is not validly signed: {(verify.stderr or '').strip()}")
    details = run(["codesign", "--display", "--verbose=2", str(app)], capture_output=True, text=True)
    text = (details.stdout or "") + (details.stderr or "")  # codesign prints the details on stderr
    if f"Identifier={MAC_BUNDLE_ID}" not in text.splitlines():
        raise RuntimeError(f"{app} is not signed as {MAC_BUNDLE_ID}")
    if "Signature=adhoc" in text.splitlines():
        if identity:
            raise RuntimeError(f"{app} is signed ad hoc, not with the self-signed certificate")
        return "adhoc"
    requirement = mac_requirement(app, run)
    print("designated requirement:", requirement, flush=True)
    if identity:
        expected = f'identifier "{MAC_BUNDLE_ID}" and certificate leaf = H"{identity.lower()}"'
        if requirement.lower() != expected.lower():
            raise RuntimeError(f"{app} has designated requirement {requirement!r}, expected {expected!r}")
        return "self-signed"
    if "anchor apple generic" in requirement:
        return "developer-id"
    if "certificate leaf = H" in requirement:
        return "self-signed"
    raise RuntimeError(f"{app} has an unexpected designated requirement {requirement!r}")


def mac_names(version, arch):
    """Published names of the macOS disk image and updater bundle."""
    return f"agent-nexus_{version}_{arch}.dmg", f"agent-nexus_{version}_{arch}.app.tar.gz"


def mac_icon(target):
    """``icon.icns`` packed by iconutil (ships with macOS) from the committed ``icons/icon.iconset``.

    The iconset is rendered per size by ``icons/source/render.cjs`` (16/32 px slots from the small
    variant, a true 1024 for 512@2x), so nothing is resized here; the icns itself is not kept in git."""
    iconset = ROOT / TAURI_DIR / "icons" / "icon.iconset"
    icns = Path(target) / "icon.icns"
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns)], check=True)
    return icns


def collect_macos(binary_dir, out, version, arch, signed):
    """Publish ``bundle/dmg/*.dmg`` and ``bundle/macos/*.app.tar.gz`` (+ ``.sig``) to ``out``."""
    bundle_dir = Path(binary_dir) / "release" / "bundle"
    dmg_name, updater_name = mac_names(version, arch)
    images = sorted(path for path in (bundle_dir / "dmg").glob("*.dmg") if f"_{version}_" in path.name)
    if len(images) != 1:
        raise RuntimeError(f"Expected exactly one disk image for {version} in {bundle_dir / 'dmg'}, found {len(images)}")
    published = [Path(out) / dmg_name]
    publish(images[0], published[0])
    archive = Path(out) / updater_name
    signature = archive.with_name(archive.name + ".sig")
    if signed:
        sources = sorted((bundle_dir / "macos").glob("*.app.tar.gz"))
        if len(sources) != 1 or not sources[0].with_name(sources[0].name + ".sig").is_file():
            raise RuntimeError("The signed updater bundle (.app.tar.gz and .sig) is missing")
        publish(sources[0], archive)
        publish(sources[0].with_name(sources[0].name + ".sig"), signature)
        published += [archive, signature]
    else:
        archive.unlink(missing_ok=True)
        signature.unlink(missing_ok=True)
    return published


def desktop_version(root=None):
    """``[package].version`` of the desktop crate (equal to ``agent_nexus.__version__``)."""
    text = (Path(root or ROOT) / TAURI_DIR / "Cargo.toml").read_text(encoding="utf-8")
    match = re.search(r'^\[package\][^\[]*?^version\s*=\s*"([^"]+)"', text, re.M | re.S)
    if not match:
        raise ValueError("desktop/src-tauri/Cargo.toml has no [package] version")
    return match.group(1)


def signing_environment(key_dir):
    """The two signing variables from a key folder. Values are never printed."""
    key_dir = Path(key_dir)
    key = (key_dir / SIGNING_KEY_FILE).read_text(encoding="utf-8").strip()
    password = (key_dir / SIGNING_PASSWORD_FILE).read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError("The updater signing key file is empty")
    return {SIGNING_KEY_ENV: key, SIGNING_PASSWORD_ENV: password}


def publish(source, destination, private=False):
    """Replace a build artifact without stopping an executable using the old file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".build-" + uuid.uuid4().hex)
    try:
        shutil.copy2(source, temporary)
        if private:
            from mcpkit.config import protect
            protect(temporary)
        try:
            temporary.replace(destination)
        except PermissionError:
            if not destination.is_file():
                raise
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            previous = destination.with_name(destination.name + ".previous-" + stamp + "-" + uuid.uuid4().hex[:8])
            destination.rename(previous)
            try:
                temporary.replace(destination)
            except BaseException:
                previous.rename(destination)
                raise
            print("Previous executable preserved; no running process was stopped.", flush=True)
    finally:
        temporary.unlink(missing_ok=True)


def collect_installer(binary_dir, out, version, signed):
    """Publish ``bundle/nsis/*_<version>_*-setup.exe`` (and its ``.sig``) to ``out``."""
    nsis = Path(binary_dir) / "release" / "bundle" / "nsis"
    candidates = sorted(path for path in nsis.glob("*-setup.exe") if f"_{version}_" in path.name)
    if len(candidates) != 1:
        raise RuntimeError(f"Expected exactly one NSIS installer for {version} in {nsis}, found {len(candidates)}")
    setup = candidates[0]
    destination = Path(out) / installer_name(version)
    publish(setup, destination)
    published = [destination]
    signature = setup.with_name(setup.name + ".sig")
    stale = destination.with_name(destination.name + ".sig")
    if signed:
        if not signature.is_file() or signature.stat().st_mtime < setup.stat().st_mtime - 1:
            raise RuntimeError("The updater signature is missing or older than the installer")
        publish(signature, stale)
        published.append(stale)
    else:
        stale.unlink(missing_ok=True)
    return published


#: The Windows forwarder crate (``anx.exe`` in ``<install dir>\bin``).
FORWARDER_DIR = Path("desktop/anx-forwarder")


def build_forwarder(cargo, target):
    """``cargo build --release`` of desktop/anx-forwarder; its ``anx.exe``, passed through the signing hook."""
    target = Path(target) / "forwarder"
    subprocess.run([str(cargo), "build", "--release", "--locked", "--manifest-path",
                    str(ROOT / FORWARDER_DIR / "Cargo.toml"), "--target-dir", str(target)], cwd=ROOT, check=True)
    triple = os.environ.get("CARGO_BUILD_TARGET")
    exe = (target / triple if triple else target) / "release" / "anx.exe"
    if not exe.is_file():
        raise RuntimeError(f"the forwarder build produced no {exe}")
    sign_windows([exe])
    return exe


def sign_windows(files):
    """Authenticode hook (scripts/freeze.py ``sign_windows``): empty until there is a certificate."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from freeze import sign_windows as hook
    return hook([Path(f) for f in files])


#: Members of the runtime the macOS app's executable embeds (the rest is in its bundle resources).
MANIFEST_MEMBERS = ("SHA256.json", DEFAULT_CONFIG)


def manifest_payload(runtime, destination):
    """The zip the macOS app's executable embeds: the runtime's manifest and default configuration only (bootstrap.rs
    computes the runtime tag from it and finds no core in it, so it runs the bundle's runtime in place)."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(runtime) as source, zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as target:
        for name in MANIFEST_MEMBERS:
            target.writestr(name, source.read(name))
    return destination


def extract_runtime(runtime, directory):
    """Unpack ``runtime`` into ``directory`` keeping Unix modes and symlinks (as bootstrap.rs ``extract_into``)."""
    directory = Path(directory)
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    with zipfile.ZipFile(runtime) as archive:
        for info in archive.infolist():
            path = directory / info.filename
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError(f"{info.filename}: outside the runtime")
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = info.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                path.symlink_to(archive.read(info).decode())
                continue
            path.write_bytes(archive.read(info))
            if mode & 0o777:
                path.chmod(mode & 0o777)
    return directory


def _framework_of(path):
    """The ``*.framework`` folder ``path`` is in (or is), if any."""
    for folder in (path, *path.parents):
        if folder.suffix == ".framework":
            return folder
    return None


def flatten_links(directory):
    """Replace every symlink under ``directory`` by a copy of what it names (a file, or a folder's tree), so Tauri's
    resource copy, which walks without following links and copies each entry as a file, gets plain files: a link
    to a folder would fail the bundle step, a link to a file would become a copy anyway (decided here instead, and
    signed with the rest). A link leading outside ``directory``, or nowhere, is refused. Returns how many."""
    directory = Path(directory).resolve()
    count = 0
    while True:
        links = sorted((path for path in directory.rglob("*") if path.is_symlink()), key=lambda p: (_framework_of(p.parent.resolve()) is not None, len(p.parts)))
        if not links:
            return count
        for link in links:
            if not link.is_symlink():
                continue  # inside a folder copied for an earlier link
            target = link.resolve()
            if not target.exists() or not target.is_relative_to(directory):
                raise ValueError(f"{link}: a link outside the runtime or to nothing ({os.readlink(link)})")
            framework = _framework_of(link.parent.resolve())
            if framework is not None and target.is_relative_to(framework):
                # A framework's own shortcuts (Name, Resources, Versions/Current): copied, the framework's top
                # would hold a second binary and codesign refuses it ("bundle format is ambiguous"). Nothing
                # loads through them -- the binary's install name is Versions/<v>/Name -- so they go.
                link.unlink()
                count += 1
                continue
            if target.is_dir() and link.parent.resolve().is_relative_to(target):
                raise ValueError(f"{link}: a link to a folder that holds it ({os.readlink(link)})")
            link.unlink()
            if target.is_dir():
                shutil.copytree(target, link, symlinks=True)
            else:
                shutil.copy2(target, link)
            count += 1


def mac_runtime_resources(runtime, target, identity, hardened, sign=None):
    """The macOS app's ``Contents/Resources/runtime``: ``runtime`` unpacked under ``target``, every Mach-O signed
    with ``identity`` inside-out (the app's own identity: ``-`` ad hoc, the self-signed SHA-1 or the Developer ID,
    the latter ``hardened``) before Tauri copies it into the bundle and seals the bundle. Returns the folder."""
    directory = extract_runtime(runtime, Path(target) / "mac-runtime" / "runtime")
    flattened = flatten_links(directory)
    if flattened:
        print(f"replaced {flattened} symlinks in the bundled runtime by copies (Tauri copies resources as files)",
              flush=True)
    if sign is None:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from freeze import sign_macos as sign
    count = sign(directory, identity, hardened)
    print(f"signed {count} Mach-O files in the bundled runtime", flush=True)
    return directory


def check_mac_bundle_runtime(app):
    """The built .app runs its frozen core from its own resources."""
    core = Path(app) / "Contents" / "Resources" / "runtime" / "core" / "anx"
    if not core.is_file() or not os.access(core, os.X_OK):
        raise RuntimeError(f"{app} does not carry the frozen core ({core})")
    return core


def build(out, enrollment_file=None, runtime=None, uv="uv", cargo="cargo", target_dir=None,
          installer=True, signing_key_dir=None, frozen=None, forwarder=None):
    """``forwarder``: Windows' anx.exe for the runtime -- a path, ``"build"`` (desktop/anx-forwarder, built here)
    or None (none: anx is not put on PATH)."""
    out = Path(out).resolve()
    private = enrollment_file is not None
    if private and runtime is not None:
        raise ValueError("A private build generates its own runtime; do not pass --runtime")
    archive_dir = out / "private" if private else out
    archive_dir.mkdir(parents=True, exist_ok=True)
    if private:
        load_enrollment(enrollment_file)
        from mcpkit.config import protect
        protect(archive_dir)
    target = Path(target_dir).resolve() if target_dir else ROOT / TAURI_DIR / ("target-portable" if private else "target")
    if runtime is None:
        if forwarder == "build":
            forwarder = build_forwarder(cargo, target)
        build_release("runtime", archive_dir, enrollment_file=enrollment_file, uv=uv, frozen=frozen,
                      forwarder=forwarder)
        runtime = archive_dir / artifact_name("runtime")
    runtime = Path(runtime).resolve()
    with zipfile.ZipFile(runtime) as archive:
        private_names = sorted(name for name in archive.namelist() if name.startswith(".private/"))
        expected = private_entries(load_enrollment(enrollment_file)) if private else {}
        if private_names != sorted(expected):
            raise ValueError("Runtime credential boundary does not match the requested desktop edition")
        if any(archive.read(name) != data for name, data in expected.items()):
            raise ValueError("Private runtime does not match the selected enrollment profile")
    bundle = installer and not private
    # The macOS app embeds only the runtime's manifest; the runtime itself goes into its bundle resources.
    embedded = manifest_payload(runtime, target / "mac-runtime" / "manifest.zip") if MACOS and bundle else runtime
    # build.rs reads ANX_RUNTIME_ARCHIVE (MCPM_RUNTIME_ARCHIVE is the legacy name).
    env = dict(os.environ, ANX_RUNTIME_ARCHIVE=str(embedded), MCPM_RUNTIME_ARCHIVE=str(embedded), CARGO_TARGET_DIR=str(target))
    signed = False
    mac_identity = None
    # Cargo and Tauri never need the self-signed pair (a temporary keychain holds it while Tauri signs).
    selfsign_env = {name: env.pop(name) for name in (SELFSIGN_P12_ENV, SELFSIGN_PASSWORD_ENV) if name in env}
    if private:
        # The private edition never carries an updater signature.
        env.pop(SIGNING_KEY_ENV, None)
        env.pop(SIGNING_PASSWORD_ENV, None)
    if bundle:
        if signing_key_dir is not None:
            env.update(signing_environment(signing_key_dir))
        signed = bool(env.get(SIGNING_KEY_ENV))
        command = [str(cargo), "tauri", "build", "--bundles", "app,dmg" if MACOS else "nsis", "--ci"]
        if env.get("CARGO_BUILD_TARGET"):
            command += ["--target", env["CARGO_BUILD_TARGET"]]
        overrides = {}
        keychain = contextlib.nullcontext()
        mode = None
        if MACOS:
            target.mkdir(parents=True, exist_ok=True)
            icons = json.loads((ROOT / TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))["bundle"]["icon"]
            overrides["icon"] = [*icons, str(mac_icon(target))]
            mode = mac_signing_mode({**env, **selfsign_env})
            if mode == "self-signed":
                print("note: no Apple Developer ID; signing the app with the self-signed certificate", flush=True)
                keychain = selfsign_keychain(selfsign_env, target / "selfsign")
            elif mode == "adhoc":
                print("warning: no Apple Developer ID or self-signed certificate; signing the app ad hoc "
                      "(privacy grants do not survive updates)", flush=True)
        if not signed:
            print(f"warning: {SIGNING_KEY_ENV} is not set; building the installer without updater artifacts", flush=True)
            overrides["createUpdaterArtifacts"] = False
        with keychain as mac_identity:
            signing = mac_signing({**env, **selfsign_env}, mac_identity) if MACOS else {}
            if signing:
                # merged into tauri.conf.json's bundle.macOS (minimumSystemVersion stays)
                overrides["macOS"] = signing
            if MACOS:
                identity = {"developer-id": env.get("APPLE_SIGNING_IDENTITY"), "self-signed": mac_identity}.get(mode, "-")
                resources = mac_runtime_resources(runtime, target, identity, hardened=mode == "developer-id")
                # a map: the folder's contents go to Contents/Resources/runtime/ (tree, modes and all)
                overrides["resources"] = {str(resources) + "/": "runtime/"}
            if overrides:
                command += ["--config", json.dumps({"bundle": overrides})]
            command += ["--", "--locked", "--target-dir", str(target)]
            subprocess.run(command, cwd=ROOT / TAURI_DIR, env=env, check=True)
    else:
        subprocess.run([str(cargo), "build", "--release", "--locked", "--manifest-path",
                        str(ROOT / TAURI_DIR / "Cargo.toml"), "--bin", CARGO_BIN,
                        "--target-dir", str(target)], cwd=ROOT, env=env, check=True)
    triple = env.get("CARGO_BUILD_TARGET")
    binary_dir = target / triple if triple else target
    source = binary_dir / "release" / (CARGO_BIN if MACOS else f"{CARGO_BIN}.exe")
    binary = source.read_bytes()
    magic = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe") if MACOS else (b"MZ",)
    if not binary.startswith(magic) or Path(embedded).read_bytes() not in binary:
        raise RuntimeError("The built desktop executable does not embed this build's runtime")
    if MACOS:
        destination = out / (CARGO_BIN + ("-private" if private else ""))
        publish(source, destination, private)
        print("artifact:", destination, flush=True)
        if bundle:
            apps = sorted((binary_dir / "release" / "bundle" / "macos").glob("*.app"))
            if len(apps) != 1:
                raise RuntimeError(f"Expected exactly one .app in {binary_dir / 'release' / 'bundle' / 'macos'}, found {len(apps)}")
            print("frozen core:", check_mac_bundle_runtime(apps[0]), flush=True)
            print("signature:", check_mac_signature(apps[0], identity=mac_identity), flush=True)
            for path in collect_macos(binary_dir, out, desktop_version(), mac_arch(triple), signed):
                print("artifact:", path, flush=True)
        return destination
    destination = out / (PRIVATE_DESKTOP_EXE if private else DESKTOP_EXE)
    publish(source, destination, private)
    print("artifact:", destination, flush=True)
    if bundle:
        for path in collect_installer(binary_dir, out, desktop_version(), signed):
            print("artifact:", path, flush=True)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts")
    parser.add_argument("--enrollment-file", type=Path)
    parser.add_argument("--runtime", type=Path, help="already-built public runtime")
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--cargo", default="cargo")
    parser.add_argument("--target-dir", type=Path)
    parser.add_argument("--frozen", type=Path, help="scripts/freeze.py output for the generated runtime "
                                                    "(default: ANX_FROZEN, else build/frozen/<platform-arch>)")
    parser.add_argument("--forwarder", default="build" if sys.platform == "win32" else None,
                        help="Windows: the anx.exe forwarder for the generated runtime, or 'build' (the default there: "
                             "cargo build of desktop/anx-forwarder)")
    parser.add_argument("--no-installer", action="store_true", help="public edition: raw exe only (cargo build), no NSIS/dmg bundle")
    parser.add_argument("--signing-key-dir", type=Path,
                        help=f"folder with {SIGNING_KEY_FILE} and {SIGNING_PASSWORD_FILE}; loaded into the build environment only")
    args = parser.parse_args()
    build(args.out, args.enrollment_file, args.runtime, args.uv, args.cargo, args.target_dir,
          installer=not args.no_installer, signing_key_dir=args.signing_key_dir, frozen=args.frozen,
          forwarder=args.forwarder)
