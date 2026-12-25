"""Publish signed artifacts and advance stable release pointers under the release job's global lock."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import publish_oss as oss

VERSION = re.compile(r"(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})")
PRERELEASE = re.compile(r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*")
JSON_BUDGET = 1024 * 1024
RECEIPT = "_promotion.json"
HASH = "x-oss-meta-anx-sha256"


def stable(value):
    match = VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise oss.PublishError("release pointer has a noncanonical stable version")
    return tuple(map(int, match.groups()))


def parse_tag(tag):
    if not tag.startswith("v"):
        raise oss.PublishError("release tag must begin with v")
    version, sep, qualifier = tag[1:].partition("-")
    number = stable(version)
    if sep and (not PRERELEASE.fullmatch(qualifier) or any(
        q.isascii() and q.isdigit() and len(q) > 1 and q.startswith("0") for q in qualifier.split(".")
    )):
        raise oss.PublishError("invalid release prerelease qualifier")
    return tag[1:], number, bool(sep)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class OssStore:
    def __init__(self, sdk, bucket, prefix, public_base):
        self.sdk, self.bucket = sdk, bucket
        self.prefix, self.public_base = prefix.strip("/"), public_base

    def _read(self, key):
        try:
            result = self.bucket.get_object(key, headers={"Cache-Control": "no-cache"})
        except self.sdk.exceptions.OssError as exc:
            if exc.status == 404:
                return None
            raise
        try:
            raw = result.read(JSON_BUDGET + 1)
            if len(raw) > JSON_BUDGET:
                raise oss.PublishError(f"oversized release control object: {key}")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise oss.PublishError(f"invalid release control object: {key}")
            return value
        finally:
            result.close()

    def read(self, suffix):
        return self._read(f"{self.prefix}/{suffix}")

    def write(self, suffix, obj, immutable=False):
        headers = {"Content-Type": "application/json", "Cache-Control": oss.NO_CACHE}
        if immutable:
            headers["x-oss-forbid-overwrite"] = "true"
        self.bucket.put_object(f"{self.prefix}/{suffix}", json.dumps(obj, sort_keys=True) + "\n", headers=headers)

    def _asset_headers(self, key):
        try:
            return {k.lower(): v for k, v in self.bucket.head_object(key).headers.items()}
        except self.sdk.exceptions.OssError as exc:
            if exc.status == 404:
                return None
            raise

    def ensure_asset(self, path, key, record):
        headers = self._asset_headers(key)
        if headers is None:
            oss.upload(self.sdk, self.bucket, path, key, oss.NO_CACHE if path.name == oss.FEED else None,
                       {HASH: record["sha256"], "x-oss-forbid-overwrite": "true"})
            headers = self._asset_headers(key)
        if (headers is None or headers.get(HASH) != record["sha256"]
                or headers.get("content-length") != str(record["size"])):
            raise oss.PublishError(f"versioned OSS asset is absent or differs: {path.name}")
        url = oss.public_url(self.public_base, key, self.prefix)
        if oss.remote_size(url) != record["size"]:
            raise oss.PublishError(f"versioned OSS asset failed its public size check: {path.name}")


class GitHub:
    def __init__(self, repo, token):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not token:
            raise oss.PublishError("Github repository and token are required")
        self.repo, self.token = repo, token

    def _request(self, path, *, data=None, allow_missing=False):
        url = f"https://api.github.com/repos/{self.repo}/releases{path}"
        req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                     method="PATCH" if data is not None else "GET",
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "Content-Type": "application/json",
                                              "Cache-Control": "no-cache"})
        try:
            with urllib.request.urlopen(req, timeout=60) as reply:
                raw = reply.read(4 * JSON_BUDGET + 1)
                if len(raw) > 4 * JSON_BUDGET:
                    raise oss.PublishError("oversized GitHub release response")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if allow_missing and exc.code == 404:
                return None
            raise oss.PublishError(f"GitHub release API failed (HTTP {exc.code})") from None

    def version(self):
        release = self._request("/latest", allow_missing=True)
        if release is None:
            return None
        tag = release.get("tag_name", "")
        if release.get("draft") is not False or release.get("prerelease") is not False or not tag.startswith("v"):
            raise oss.PublishError("GitHub latest is not a stable release")
        stable(tag[1:])
        return tag[1:]

    def _find(self, tag):
        # Listing with contents:write also finds the draft, unlike GET by tag.
        for page in range(1, 51):
            items = self._request(f"?per_page=100&page={page}")
            if not isinstance(items, list):
                raise oss.PublishError("malformed GitHub releases response")
            for item in items:
                if item.get("tag_name") == tag:
                    return item
            if len(items) < 100:
                return None
        raise oss.PublishError("too many GitHub releases while looking for the draft")

    def _gh(self, *args):
        subprocess.run(["gh", "release", *args, "--repo", self.repo], check=True, timeout=1800)

    @staticmethod
    def _assets(release, records):
        present = {}
        for asset in release["assets"]:
            name = asset["name"]
            if (name not in records or name in present or asset["state"] != "uploaded"
                    or asset.get("digest") != "sha256:" + records[name]["sha256"]
                    or asset["size"] != records[name]["size"]):
                raise oss.PublishError(f"existing GitHub asset is incomplete or differs: {name}")
            present[name] = asset
        return present

    def ensure_release(self, tag, files, records, prerelease):
        release = self._find(tag)
        if release is None:
            flags = ("--prerelease",) if prerelease else ()
            self._gh("create", tag, "--draft", "--latest=false", "--verify-tag", *flags,
                     "--title", f"Agent Nexus {tag}", "--notes", "Built and verified by release.yml.")
            for attempt in range(6):
                release = self._find(tag)
                if release is not None:
                    break
                time.sleep(1.0 + attempt)
        if release is None:
            raise oss.PublishError("created GitHub draft release did not appear in releases list")
        if release["prerelease"] is not prerelease:
            raise oss.PublishError("existing GitHub release has the wrong release type")
        seen = self._assets(release, records)
        missing = sorted(set(records) - set(seen))
        if missing:
            if not release["draft"]:
                raise oss.PublishError("refusing to modify assets of a published GitHub release")
            self._gh("upload", tag, *(str(files[name]) for name in missing))
            release = self._request(f"/{release['id']}")
            if set(self._assets(release, records)) != set(records):
                raise oss.PublishError("GitHub asset verification did not cover the release")
        return release

    def publish(self, release):
        if release["draft"]:
            updated = self._request(f"/{release['id']}", data={"draft": False, "make_latest": "false"})
            if updated.get("draft") is not False:
                raise oss.PublishError("GitHub release did not become publicly available")

    def verify_downloads(self, listing):
        for asset in listing["files"]:
            if asset["filename"].lower().endswith(oss.GITHUB_ONLY):
                if oss.remote_size(asset["url"]) != asset["size"]:
                    raise oss.PublishError("versioned GitHub download is not publicly accessible")

    def promote(self, release):
        self._request(f"/{release['id']}", data={"make_latest": "true"})


def run(store, github, dist, tag, public_base, github_base):
    version, number, prerelease = parse_tag(tag)
    old = {} if prerelease else {name: store.read(name) for name in (oss.MANIFEST, oss.FEED)}
    gh_version = None if prerelease else github.version()
    compared = [(stable(doc.get("version")), name) for name, doc in old.items() if doc is not None]
    if gh_version is not None:
        compared.append((stable(gh_version), "GitHub Latest"))
    if any(found > number for found, _ in compared):
        print(f"skip {tag}: a newer stable version is already visible")
        return "obsolete"
    feed = oss.check_feed(dist / oss.FEED, version, public_base)
    day = feed.get("pub_date", "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise oss.PublishError("signed feed lacks a publication date")
    downloads = oss.manifest(dist, version, public_base, day, github_base)
    files = {p.name: p for p in dist.iterdir() if p.is_file()}
    if RECEIPT in files or oss.MANIFEST in files or any(p.is_symlink() for p in files.values()):
        raise oss.PublishError("release files contain a reserved name or a symbolic link")
    records = {name: {"size": p.stat().st_size, "sha256": digest(p)} for name, p in files.items()}
    new = {oss.MANIFEST: downloads, oss.FEED: feed}
    for name, previous in old.items():
        if previous is not None and previous["version"] == version and previous != new[name]:
            raise oss.PublishError(f"same-version {name} differs; build a new release tag")
    receipt_path = f"releases/{version}/{RECEIPT}"
    receipt = {"version": version, "assets": records, "pointers": new}
    saved = store.read(receipt_path)
    if saved is not None and saved != receipt:
        raise oss.PublishError("same-version release artifacts differ; build a new release tag")
    if saved is None and any(found == number for found, _ in compared):
        raise oss.PublishError("cannot adopt a previously public version without its immutable promotion receipt")
    if saved is None:
        store.write(receipt_path, receipt, immutable=True)
        if store.read(receipt_path) != receipt:
            raise oss.PublishError("OSS did not persist the exact promotion receipt")
    release = github.ensure_release(tag, files, records, prerelease)
    for path, key in oss.plan(dist, version, store.prefix):
        store.ensure_asset(path, key, records[path.name])
    # A different writer bypassing this workflow lock is unsupported. Detect
    # changes during staging and stop before touching a mutable public pointer.
    if not prerelease:
        if {name: store.read(name) for name in old} != old or github.version() != gh_version:
            raise oss.PublishError("public release pointers changed outside the promotion lock")
        # The Android download links to a versioned GitHub asset: expose it
        # before linking to it, with Latest explicitly unchanged.
        github.publish(release)
        github.verify_downloads(downloads)
        for name in (oss.MANIFEST, oss.FEED):
            if old[name] != new[name]:
                store.write(name, new[name])
                if store.read(name) != new[name]:
                    raise oss.PublishError(f"OSS did not persist {name}")
        if gh_version != version:
            github.promote(release)
            if github.version() != version:
                raise oss.PublishError("GitHub did not report the promoted version")
    print(f"verified {tag}" + (" (prerelease kept as a draft; stable pointers untouched)" if prerelease else " (stable pointers agree)"))
    return "verified"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    if os.environ.get("GITHUB_JOB") != "promote-release" or os.environ.get("GITHUB_REF_NAME") != args.tag:
        parser.error("only the serialized release promotion job may advance the public pointers")
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        github = GitHub(repo, os.environ["GH_TOKEN"])
        sdk, bucket = oss._bucket(os.environ.get("OSS_BUCKET") or oss.DEFAULT_BUCKET,
                                  os.environ.get("OSS_ENDPOINT") or oss.DEFAULT_ENDPOINT)
        base = os.environ.get("OSS_PUBLIC_BASE") or oss.DEFAULT_PUBLIC_BASE
        store = OssStore(sdk, bucket, os.environ.get("OSS_PREFIX") or oss.DEFAULT_PREFIX, base)
        run(store, github, args.dist, args.tag, base, oss.github_base())
    except Exception as exc:
        # Never log HTTP bodies or environment; non-application errors may
        # carry credentials/headers inside the underlying SDK exception.
        print(f"promotion failed: {exc if isinstance(exc, oss.PublishError) else type(exc).__name__}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
