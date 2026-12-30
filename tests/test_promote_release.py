"""No live APIs: exercise the production promotion logic against stateful OSS/GitHub doubles."""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import promote_release as promotion
from promote_release import oss

BASE = "https://oss.invalid/agent-nexus"
GITHUB = "https://github.invalid/owner/repo/releases/download"


def artifacts(tmp_path, version):
    dist = tmp_path / version
    dist.mkdir()
    (dist / "setup.exe").write_bytes(b"verified desktop " + version.encode())
    (dist / "mobile.apk").write_bytes(b"verified apk " + version.encode())
    feed = {"version": version, "pub_date": "2026-12-22T16:00:00Z",
            "platforms": {"darwin-aarch64": {"url": f"{BASE}/releases/{version}/app.tar.gz", "signature": "sig"}}}
    (dist / oss.FEED).write_text(json.dumps(feed), encoding="utf8")
    return dist


class World:
    prefix = "agent-nexus"

    def __init__(self):
        self.docs = {oss.MANIFEST: {"version": "0.8.66"}, oss.FEED: {"version": "0.8.66"}}
        self.seen = "0.8.66"
        self.releases = {}
        self.assets = {}
        self.writes = []
        self.cut = None

    def read(self, key):
        return deepcopy(self.docs.get(key))

    def write(self, key, data, immutable=False):
        if immutable:
            assert key.endswith(promotion.RECEIPT) and key not in self.docs
        self.writes.append((key, data["version"]))
        self.docs[key] = deepcopy(data)
        if self.cut == key:
            self.cut = None
            # Simulate a transport failure after the durable mutation.
            raise OSError("simulated lost response")

    def ensure_asset(self, path, key, record):
        assert path.suffix != ".apk"
        if key not in self.assets:
            self.writes.append((key, "asset"))
            self.assets[key] = deepcopy(record)
        assert self.assets[key] == record

    def version(self):
        return self.seen

    def ensure_release(self, tag, files, records, prerelease):
        if tag not in self.releases:
            self.writes.append(("draft", tag))
            self.releases[tag] = {"tag": tag, "draft": True, "records": deepcopy(records), "rc": prerelease}
        assert self.releases[tag]["records"] == records
        assert "mobile.apk" in files
        return self.releases[tag]

    def publish(self, release):
        if release["draft"]:
            self.writes.append(("publish-versioned-GH", release["tag"]))
            release["draft"] = False

    def verify_downloads(self, listing):
        assert self.releases["v" + listing["version"]]["draft"] is False

    def promote(self, release):
        assert not release["draft"]
        self.writes.append(("GH Latest", release["tag"]))
        self.seen = release["tag"][1:]


def promote(world, path):
    return promotion.run(world, world, path, "v" + path.name, BASE, GITHUB)


def test_newer_run_finishes_before_older_and_same_retry_writes_nothing(tmp_path):
    world = World()
    newest = artifacts(tmp_path, "0.9.0")
    older = artifacts(tmp_path, "0.8.91")
    assert promote(world, newest) == "verified"
    assert world.writes[-4:] == [("publish-versioned-GH", "v0.9.0"), (oss.MANIFEST, "0.9.0"),
                                 (oss.FEED, "0.9.0"), ("GH Latest", "v0.9.0")]
    assert [item["url"] for item in world.docs[oss.MANIFEST]["files"] if item["filename"].endswith(".apk")] == [
        f"{GITHUB}/v0.9.0/mobile.apk"]
    world.writes.clear()
    assert promote(world, older) == "obsolete"
    assert promote(world, newest) == "verified"
    assert not world.writes


@pytest.mark.parametrize("cut", [oss.MANIFEST, oss.FEED])
def test_partial_higher_promotion_blocks_rollback_and_then_resumes(tmp_path, cut):
    world = World()
    newer, older = artifacts(tmp_path, "0.9.0"), artifacts(tmp_path, "0.8.91")
    world.cut = cut
    with pytest.raises(OSError):
        promote(world, newer)
    assert world.seen == "0.8.66" and world.docs[oss.MANIFEST]["version"] == "0.9.0"
    world.writes.clear()
    assert promote(world, older) == "obsolete"
    assert not world.writes
    assert promote(world, newer) == "verified"
    assert world.seen == world.docs[oss.FEED]["version"] == "0.9.0"
    assert world.writes[-1] == ("GH Latest", "v0.9.0")


def test_hash_changed_at_same_version_or_malformed_state_cannot_write(tmp_path):
    world = World()
    candidate = artifacts(tmp_path, "0.9.0")
    assert promote(world, candidate) == "verified"
    world.writes.clear()
    (candidate / "setup.exe").write_bytes(b"new bytes of the same stable version")
    with pytest.raises(oss.PublishError, match="same-version"):
        promote(world, candidate)
    world.docs[oss.FEED]["version"] = "00.9.0"
    with pytest.raises(oss.PublishError, match="noncanonical"):
        promote(world, candidate)
    assert not world.writes


@pytest.mark.parametrize("which", [oss.MANIFEST, oss.FEED, "github"])
def test_any_higher_pointer_blocks_candidate_before_staging(tmp_path, which):
    world = World()
    if which == "github":
        world.seen = "0.10.0"
    else:
        world.docs[which] = {"version": "0.10.0"}
    assert promote(world, artifacts(tmp_path, "0.9.9")) == "obsolete"
    assert not world.writes


def test_rc_never_moves_stable_pointers_and_stays_draft(tmp_path):
    world = World()
    assert promote(world, artifacts(tmp_path, "0.10.0-rc.1")) == "verified"
    assert world.releases["v0.10.0-rc.1"]["draft"]
    assert world.docs[oss.FEED]["version"] == world.seen == "0.8.66"


def test_transport_error_fails_before_side_effect(tmp_path, monkeypatch):
    world = World()
    def denied(key):
        raise PermissionError("read denied")
    monkeypatch.setattr(world, "read", denied)
    with pytest.raises(PermissionError):
        promote(world, artifacts(tmp_path, "0.9.0"))
    assert not world.writes


@pytest.mark.parametrize("tag", ["0.9.0", "v0.09.0", "v0.9.0+build", "v0.9.0-rc.01", "v0.9.0/abc"])
def test_noncanonical_tag_rejected(tag):
    with pytest.raises(oss.PublishError):
        promotion.parse_tag(tag)


def test_legacy_public_version_cannot_be_taken_over(tmp_path):
    world = World()
    world.seen = "0.9.0"
    with pytest.raises(oss.PublishError, match="immutable promotion receipt"):
        promote(world, artifacts(tmp_path, "0.9.0"))
    assert not world.writes


def test_service_adapters_check_md5_independent_sha_and_reject_changed_github_asset(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    p = artifacts(tmp_path, "0.9.0") / "setup.exe"
    record = {"size": p.stat().st_size, "sha256": promotion.digest(p)}
    class Missing(Exception):
        status = 404
    class Bucket:
        uploaded = None
        def head_object(self, key):
            if self.uploaded is None:
                raise Missing
            return NS(headers={"Content-Length": str(record["size"]), **self.uploaded})
        def put_object_from_file(self, key, path, headers):
            assert Path(path).read_bytes() == p.read_bytes()
            self.uploaded = headers
    bucket = Bucket()
    store = promotion.OssStore(NS(exceptions=NS(OssError=Missing)), bucket, "agent-nexus", BASE)
    monkeypatch.setattr(oss, "remote_size", lambda _: p.stat().st_size)
    key = "agent-nexus/releases/0.9.0/setup.exe"
    store.ensure_asset(p, key, record)
    assert bucket.uploaded["x-oss-forbid-overwrite"] == "true"
    assert bucket.uploaded[promotion.HASH] == record["sha256"]
    bucket.uploaded[promotion.HASH] = "0" * 64
    with pytest.raises(oss.PublishError, match="absent or differs"):
        store.ensure_asset(p, key, record)
    assets = [{"name": p.name, "state": "uploaded", "size": record["size"], "digest": "sha256:" + record["sha256"]}]
    assert promotion.GitHub._assets({"assets": assets}, {p.name: record})[p.name] == assets[0]
    assets[0]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(oss.PublishError, match="differs"):
        promotion.GitHub._assets({"assets": assets}, {p.name: record})


def test_github_draft_contains_every_verified_asset_before_publication(tmp_path, monkeypatch):
    dist = artifacts(tmp_path, "0.9.0")
    (dist / "SHA256SUMS").write_text("fixture sums", encoding="utf8")
    files = {p.name: p for p in dist.iterdir()}
    records = {name: {"size": p.stat().st_size, "sha256": promotion.digest(p)} for name, p in files.items()}
    tag = "v0.9.0"
    github = promotion.GitHub("owner/repo", "fixture-token")
    release = {"id": 1, "tag_name": tag, "draft": True, "prerelease": False, "assets": []}
    created = False
    calls = []

    def gh(*args):
        nonlocal created
        calls.append(args)
        if args[0] == "create":
            assert args[:5] == ("create", tag, "--draft", "--latest=false", "--verify-tag")
            created = True
        elif args[0] == "upload":
            assert created and release["draft"] and args[1] == tag
            for path in map(Path, args[2:]):
                entry = records[path.name]
                release["assets"].append({"name": path.name, "state": "uploaded", "size": entry["size"],
                                           "digest": "sha256:" + entry["sha256"]})
        else:
            raise AssertionError(args)

    def request(path, *, data=None, allow_missing=False):
        if path.startswith("?per_page="):
            assert data is None
            return [deepcopy(release)] if created else []
        assert path == "/1"
        assert data is None  # no public pointer write during draft staging
        return deepcopy(release)

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(github, "_request", request)
    staged = github.ensure_release(tag, files, records, False)
    assert staged["draft"] and set(github._assets(staged, records)) == set(files)
    assert [c[0] for c in calls] == ["create", "upload"]
    assert github.ensure_release(tag, files, records, False) == staged
    assert len(calls) == 2  # same immutable artifacts alone are idempotent


def test_missing_github_digest_fails_closed():
    release = {"assets": [{"name": "test.apk", "state": "uploaded", "size": 4}]}
    with pytest.raises(oss.PublishError, match="differs"):
        promotion.GitHub._assets(release, {"test.apk": {"sha256": "a" * 64, "size": 4}})


def test_external_higher_pointer_during_staging_aborts_before_public_writes(tmp_path, monkeypatch):
    world = World()
    save_asset = world.ensure_asset
    def other_writer(path, key, record):
        save_asset(path, key, record)
        world.seen = "0.10.0"
    monkeypatch.setattr(world, "ensure_asset", other_writer)
    with pytest.raises(oss.PublishError, match="changed outside"):
        promote(world, artifacts(tmp_path, "0.9.0"))
    assert all(name not in {oss.FEED, oss.MANIFEST, "GH Latest", "publish-versioned-GH"}
               for name, _ in world.writes)
