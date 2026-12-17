"""Verify what users actually install, not just Tauri's staging directory (docs/design.md §22.1)."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import plistlib
import subprocess
import tarfile
import tempfile
from pathlib import Path

from macos_selfsign import BUNDLE_ID, RUNTIME_IDS

# Public leaf fingerprint in the macOS designated requirement. Rotation (including a switch to
# Developer ID) is a deliberate migration: review the new requirement and notify existing users.
RELEASE_LEAF = "DD2742E2EB567884021C79BFF213F20E268D9DB2"
ARCHS = {"aarch64": "arm64", "x64": "x86_64"}
TAURI = Path(__file__).resolve().parents[1] / "desktop/src-tauri/tauri.conf.json"


def verify_updater(bundle: Path, pubkey: str, version: str) -> None:
    """Tauri 2.11.5: base64 minisign, prehashed Ed25519, authenticated version comment."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    def decode(data):
        return base64.b64decode(data, validate=True)

    _, key = decode(pubkey).splitlines()
    key = decode(key)
    _, signed, comment, signature = decode(Path(str(bundle) + ".sig").read_bytes().strip()).splitlines()
    signed = decode(signed)
    if (len(key) != 42 or key[:2] != b"Ed" or len(signed) != 74 or signed[:2] != b"ED"
            or signed[2:10] != key[2:10] or not comment.startswith(b"trusted comment: ")):
        raise ValueError(f"{bundle}: invalid updater signature or key ID")
    pk = Ed25519PublicKey.from_public_bytes(key[10:])
    with bundle.open("rb") as source:
        pk.verify(signed[10:], hashlib.file_digest(source, "blake2b").digest())
    trusted = comment.removeprefix(b"trusted comment: ")
    pk.verify(decode(signature), signed[10:] + trusted)
    versions = [item for item in trusted.split(b"\t") if item.startswith(b"version:")]
    if versions != [b"version:" + version.encode()]:
        raise ValueError(f"{bundle}: wrong signed updater version")


def codesign(*args) -> str:
    return subprocess.check_output(["codesign", *args], stderr=subprocess.STDOUT, text=True)


def verify_app(root: Path, version: str, arch: str) -> list[str]:
    """The responsible app AND both launch-chain helpers must have stable, distinct requirements."""
    app, = root.glob("*.app")
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    if info.get("CFBundleIdentifier") != BUNDLE_ID or info.get("CFBundleShortVersionString") != version:
        raise ValueError(f"{app}: wrong bundle ID or version")
    runtime = app / "Contents/Resources/runtime"
    targets = {app: BUNDLE_ID, **{runtime / path: ident for path, ident in RUNTIME_IDS.items()}}
    hashes = []
    for path, identifier in targets.items():
        binary = app / "Contents/MacOS/agent-nexus" if path == app else path
        subprocess.run(["lipo", binary, "-verify_arch", ARCHS[arch]], check=True)
        codesign("--verify", "--deep", "--strict", f'-R=certificate leaf = H"{RELEASE_LEAF}"', path)
        lines = codesign("--display", "--verbose=3", "-r-", path).splitlines()
        expected = f'identifier "{identifier}" and certificate leaf = H"{RELEASE_LEAF.lower()}"'
        if f"designated => {expected}" not in lines or f"Identifier={identifier}" not in lines:
            raise ValueError(f"{path}: expected stable requirement {expected}")
        digest, = [line for line in lines if line.startswith("CDHash=")]
        hashes.append(digest)
        print(f"{path.name}: {digest}, {expected}", flush=True)
    return hashes


def verify_artifacts(dist: Path, version: str, arch: str) -> None:
    base = dist / f"agent-nexus_{version}_{arch}"
    dmg, bundle = Path(f"{base}.dmg"), Path(f"{base}.app.tar.gz")
    config = json.loads(TAURI.read_text(encoding="utf-8"))
    verify_updater(bundle, config["plugins"]["updater"]["pubkey"], version)
    codesign("--verify", "--strict", f'-R=certificate leaf = H"{RELEASE_LEAF}"', dmg)
    with tempfile.TemporaryDirectory(prefix="anx-release-") as temp:
        unpacked, mount = Path(temp) / "updater", Path(temp) / "disk"
        with tarfile.open(bundle, "r:gz") as archive:
            archive.extractall(unpacked, filter="data")
        updated = verify_app(unpacked, version, arch)
        subprocess.run(["hdiutil", "attach", "-quiet", "-readonly", "-nobrowse", "-noautoopen",
                        "-mountpoint", mount, dmg], check=True)
        try:
            if updated != verify_app(mount, version, arch):
                raise ValueError("Disk image and updater do not carry the same signed app")
        finally:
            subprocess.run(["hdiutil", "detach", "-quiet", mount], check=True)


def verify_feed(dist: Path, version: str, feed: Path, base_url: str) -> None:
    """Require both exact URLs and the signatures from the two verified macOS jobs."""
    data = json.loads(feed.read_text(encoding="utf-8"))
    for arch, platform in (("aarch64", "darwin-aarch64"), ("x64", "darwin-x86_64")):
        name = f"agent-nexus_{version}_{arch}.app.tar.gz"
        signature = (dist / (name + ".sig")).read_text(encoding="utf-8").strip()
        expected = {"url": f"{base_url.rstrip('/')}/{name}", "signature": signature}
        if not signature or data["version"] != version or data["platforms"].get(platform) != expected:
            raise ValueError(f"{feed}: missing or mismatched {platform} update")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--version", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--arch", choices=ARCHS)
    mode.add_argument("--feed", type=Path)
    parser.add_argument("--base-url")
    args = parser.parse_args()
    if args.arch:
        verify_artifacts(args.dist, args.version, args.arch)
    elif args.base_url:
        verify_feed(args.dist, args.version, args.feed, args.base_url)
    else:
        parser.error("--feed requires --base-url")
