"""Write the Tauri updater feed ``latest.json`` (design §9.4, §11.2): the macOS app's updates.

Windows is not in it. The installer is machine-wide and needs an administrator, and the system service updates
itself (agent_nexus/linux_update.py). A per-user installation of 0.8.77 or older still polls this feed every few
minutes: offered that installer, it would stop its core and wait behind a UAC prompt nobody may be there to answer.

The macOS app polls ``<oss>/agent-nexus/latest.json`` (``tauri.conf.json``
``plugins.updater.endpoints``); ``scripts/publish_oss.py`` puts this file there
after the bundles it names are uploaded. ``--base-url`` is the public folder
they are served from (``<oss>/agent-nexus/releases/<version>``);
without it the URL points at the GitHub release asset, as releases before the
move to OSS did.

Usage::

    python scripts/make_latest_json.py --macos-bundle artifacts/agent-nexus_0.2.1_aarch64.app.tar.gz \\
        --macos-bundle artifacts/agent-nexus_0.2.1_x64.app.tar.gz --tag v0.2.1 \\
        --base-url https://<bucket>.oss-cn-hangzhou.aliyuncs.com/agent-nexus/releases/0.2.1 --out artifacts/latest.json

``aarch64`` -> ``darwin-aarch64``, ``x64`` -> ``darwin-x86_64``. The signature is the content of
``<bundle>.sig`` next to each (minisign, written by
``cargo tauri build`` when ``TAURI_SIGNING_PRIVATE_KEY`` is set). Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def read_signature(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError(f"{path.name} is not a base64 minisign signature") from None
    if "untrusted comment:" not in decoded or "trusted comment:" not in decoded:
        raise ValueError(f"{path.name} is not a minisign signature")
    return text


def asset_url(repo: str, tag: str, name: str) -> str:
    if not REPO_RE.match(repo):
        raise ValueError("--repo must look like owner/name")
    return f"https://github.com/{repo}/releases/download/{quote(tag, safe='')}/{quote(name, safe='')}"


def base_url_asset(base_url: str, name: str) -> str:
    if not base_url.startswith("https://"):
        raise ValueError("--base-url must be an https:// URL")
    return f"{base_url.rstrip('/')}/{quote(name, safe='')}"


def macos_platform(name: str) -> str:
    """Tauri updater platform key of a macOS bundle name."""
    if "_aarch64." in name:
        return "darwin-aarch64"
    if "_x64." in name:
        return "darwin-x86_64"
    raise ValueError(f"{name}: cannot tell the architecture (expected _aarch64. or _x64.)")


def feed(version: str, platforms: dict, notes: str = "", pub_date: str | None = None) -> dict:
    return {
        "version": version,
        "notes": notes,
        "pub_date": pub_date or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "platforms": platforms,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--macos-bundle", type=Path, action="append", required=True,
                        help="a macOS updater bundle agent-nexus_<v>_<arch>.app.tar.gz (its .sig next to it); repeatable")
    parser.add_argument("--repo", default="muxigame/agent-nexus", help="GitHub owner/name hosting the release")
    parser.add_argument("--base-url", help="public folder serving the bundles (OSS); overrides --repo")
    parser.add_argument("--tag", required=True, help="release tag, e.g. v0.2.0")
    parser.add_argument("--version", help="default: the tag without its leading v")
    parser.add_argument("--notes", default="", help="release notes shown by the updater")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    version = args.version or (args.tag[1:] if args.tag.startswith("v") else args.tag)

    def link(name):
        return base_url_asset(args.base_url, name) if args.base_url else asset_url(args.repo, args.tag, name)

    platforms = {}
    try:
        for bundle in args.macos_bundle:
            if not bundle.is_file():
                raise ValueError(f"macOS bundle not found: {bundle}")
            platforms[macos_platform(bundle.name)] = {
                "signature": read_signature(bundle.with_name(bundle.name + ".sig")), "url": link(bundle.name)}
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(feed(version, platforms, args.notes), indent=2) + "\n", encoding="utf-8")
    print(f"latest.json: {args.out} ({', '.join(platforms)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
