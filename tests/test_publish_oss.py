"""publish_oss.py and make_latest_json.py --base-url: the OSS release feed."""
from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://bucket.oss-cn-hangzhou.aliyuncs.com/agent-nexus"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


publish = load("publish_oss")
latest = load("make_latest_json")
SIGNATURE = base64.b64encode(b"untrusted comment: x\nRWQ\ntrusted comment: y\nsig").decode()


def release(tmp_path: Path, version="0.2.1", url=None) -> Path:
    dist = tmp_path / "release"
    dist.mkdir(parents=True)
    setup = dist / f"agent-nexus_{version}_x64-setup.exe"
    setup.write_bytes(b"MZ-installer")
    (dist / (setup.name + ".sig")).write_text(SIGNATURE, encoding="utf-8")
    (dist / "SHA256SUMS").write_text("x  y\n", encoding="utf-8")
    assert latest.main(["--setup", str(setup), "--tag", f"v{version}", "--base-url", f"{BASE}/releases/{version}",
                        "--out", str(dist / "latest.json")]) == 0
    if url:
        feed = json.loads((dist / "latest.json").read_text(encoding="utf-8"))
        feed["platforms"]["windows-x86_64"]["url"] = url
        (dist / "latest.json").write_text(json.dumps(feed), encoding="utf-8")
    return dist


def test_feed_points_at_the_versioned_oss_folder(tmp_path: Path) -> None:
    dist = release(tmp_path)
    feed = json.loads((dist / "latest.json").read_text(encoding="utf-8"))
    assert feed["version"] == "0.2.1"
    assert feed["platforms"]["windows-x86_64"]["url"] == f"{BASE}/releases/0.2.1/agent-nexus_0.2.1_x64-setup.exe"
    assert feed["platforms"]["windows-x86_64"]["signature"] == SIGNATURE
    with pytest.raises(ValueError):
        latest.base_url_asset("http://insecure.example", "x.exe")


def test_plan_uploads_the_feed_last_into_the_version_folder(tmp_path: Path) -> None:
    dist = release(tmp_path)
    steps = publish.plan(dist, "0.2.1", "agent-nexus")
    assert [key for _, key in steps][-1] == "agent-nexus/releases/0.2.1/latest.json"
    assert all(key.startswith("agent-nexus/releases/0.2.1/") for _, key in steps)
    assert len(steps) == 4
    assert publish.public_url(BASE, steps[0][1], "agent-nexus").startswith(f"{BASE}/releases/0.2.1/")


def test_a_feed_for_another_version_or_place_is_refused(tmp_path: Path) -> None:
    dist = release(tmp_path)
    with pytest.raises(publish.PublishError, match="not '0.2.2'"):
        publish.check_feed(dist / "latest.json", "0.2.2", BASE)
    other = release(tmp_path / "x", url="https://github.com/o/r/releases/download/v0.2.1/a.exe")
    with pytest.raises(publish.PublishError, match="is not under"):
        publish.check_feed(other / "latest.json", "0.2.1", BASE)


def test_dry_run_needs_no_credentials_and_keeps_latest_for_prereleases(tmp_path: Path, capsys) -> None:
    dist = release(tmp_path, version="0.3.0-rc.1")
    assert publish.main(["--dist", str(dist), "--version", "v0.3.0-rc.1", "--public-base", BASE, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "prerelease" in out and "would upload" in out
    stable = release(tmp_path / "s")
    assert publish.main(["--dist", str(stable), "--version", "0.2.1", "--public-base", BASE, "--dry-run"]) == 0
    assert "agent-nexus/latest.json <- latest.json of 0.2.1" in capsys.readouterr().out


def test_manifest_lists_the_installers_with_public_urls(tmp_path: Path) -> None:
    dist = release(tmp_path)
    (dist / "agent-nexus_0.2.1_amd64.deb").write_bytes(b"!<arch>deb")
    listing = publish.manifest(dist, "0.2.1", BASE, "2026-11-18")
    assert listing["version"] == "0.2.1" and listing["published_at"] == "2026-11-18"
    names = [entry["filename"] for entry in listing["files"]]
    assert names == ["agent-nexus_0.2.1_amd64.deb", "agent-nexus_0.2.1_x64-setup.exe"]
    deb = listing["files"][0]
    assert deb["url"] == f"{BASE}/releases/0.2.1/agent-nexus_0.2.1_amd64.deb"
    assert deb["size"] == len(b"!<arch>deb") and len(deb["sha256"]) == 64


def test_dry_run_announces_the_manifest(tmp_path: Path, capsys) -> None:
    dist = release(tmp_path)
    assert publish.main(["--dist", str(dist), "--version", "0.2.1", "--public-base", BASE, "--dry-run"]) == 0
    assert "agent-nexus/downloads.json <- 1 file(s) of 0.2.1" in capsys.readouterr().out


def test_the_desktop_updater_polls_the_oss_feed() -> None:
    conf = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert conf["plugins"]["updater"]["endpoints"] == [f"{publish.DEFAULT_PUBLIC_BASE}/latest.json"]


def test_an_apk_is_listed_from_the_github_release_and_not_uploaded(tmp_path: Path, monkeypatch) -> None:
    """Aliyun refuses .apk downloads through the OSS endpoint (ApkDownloadForbidden)."""
    dist = release(tmp_path)
    (dist / "agent-nexus_0.2.1_arm64.apk").write_bytes(b"PK apk")
    assert not any(path.suffix == ".apk" for path, _ in publish.plan(dist, "0.2.1", "agent-nexus"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.delenv("GITHUB_RELEASE_BASE", raising=False)
    listing = publish.manifest(dist, "0.2.1", BASE, "2026-11-28", publish.github_base())
    apk = next(item for item in listing["files"] if item["filename"].endswith(".apk"))
    assert apk["url"] == "https://github.com/owner/repo/releases/download/v0.2.1/agent-nexus_0.2.1_arm64.apk"
    assert all(item["url"].startswith(BASE) for item in listing["files"] if item is not apk)
    with pytest.raises(publish.PublishError):
        publish.manifest(dist, "0.2.1", BASE, "2026-11-28", None)

class FakeRequestError(Exception):
    def __init__(self, exception):
        self.exception = exception


class FakeSdkPart:
    """Match oss2's single-use SizedFileAdapter (no rewind)."""

    def __init__(self, payload):
        self.len = len(payload)
        self.payload = payload
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.reads != 1:
            raise AssertionError("part reader replayed instead of its bytes")
        return self.payload


class FakeBucket:
    bucket_name = "bucket"

    def __init__(self, errors):
        self.errors = iter(errors)
        self.calls = []

    def upload_part(self, key, upload_id, number, payload, **kwargs):
        self.calls.append((key, upload_id, number, payload, kwargs))
        error = next(self.errors, None)
        if error is not None:
            raise error
        return "etag"


def test_transient_multipart_part_retry_replays_same_bytes_and_identity(monkeypatch):
    import ssl

    delays = []
    monkeypatch.setattr(publish.time, "sleep", delays.append)
    raw = ssl.SSLEOFError(8, "unexpected EOF")
    # requests.SSLError(MaxRetryError(reason=urllib3.SSLError(ssl.SSLEOFError())))
    urllib_layer = RuntimeError(raw)
    urllib_retries = RuntimeError("pool retries exhausted")
    urllib_retries.reason = urllib_layer
    bucket = FakeBucket([FakeRequestError(RuntimeError(urllib_retries)),
                         FakeRequestError(RuntimeError(ConnectionResetError("reset")))])
    original = FakeSdkPart(b"signed-part-data")
    wrapped = publish._MultipartPartRetry(bucket, FakeRequestError)
    assert wrapped.bucket_name == "bucket"
    assert wrapped.upload_part("release-installer", "existing-id", 5, original,
                               headers={"custom": "test"}) == "etag"
    assert original.reads == 1
    assert bucket.calls == [("release-installer", "existing-id", 5, b"signed-part-data", {"headers": {"custom": "test"}})] * 3
    assert delays == [1, 2]


@pytest.mark.parametrize("kind", ["certificate", "denied", "bad-response"])
def test_permanent_error_stops_a_multipart_part_without_retry(monkeypatch, kind):
    import ssl

    delays = []
    monkeypatch.setattr(publish.time, "sleep", delays.append)
    if kind == "certificate":
        certificate = ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
        certificate.__context__ = ConnectionResetError("secondary disconnect")
        error = FakeRequestError(RuntimeError(certificate))
    elif kind == "denied":
        # An OSS authentication/authorization response is not a transport exception.
        error = PermissionError("denied")
    else:
        error = FakeRequestError(RuntimeError("unknown request error"))
    bucket = FakeBucket([error])
    wrapped = publish._MultipartPartRetry(bucket, FakeRequestError)
    with pytest.raises(type(error)) as caught:
        wrapped.upload_part("release-installer", "existing-id", 5, FakeSdkPart(b"data"))
    assert caught.value is error
    assert len(bucket.calls) == 1 and delays == []


def test_repeated_transient_failure_is_bounded(monkeypatch):
    delays = []
    monkeypatch.setattr(publish.time, "sleep", delays.append)
    errors = [FakeRequestError(TimeoutError(str(i))) for i in range(4)]
    bucket = FakeBucket(errors)
    with pytest.raises(FakeRequestError) as caught:
        publish._MultipartPartRetry(bucket, FakeRequestError).upload_part("asset", "existing-id", 5, b"same")
    assert caught.value is errors[2]
    assert len(bucket.calls) == 3 and delays == [1, 2]


def test_multipart_publish_updates_stable_pointers_after_all_versioned_verification(tmp_path, monkeypatch):
    from types import SimpleNamespace

    dist = release(tmp_path)
    setup = next(dist.glob("*.exe"))
    sig = next(dist.glob("*.sig"))
    feed = dist / "latest.json"
    original = {p.name: p.read_bytes() for p in [setup, sig, feed]}
    events, sizes = [], {}
    monkeypatch.setattr(publish, "RESUMABLE_BYTES", setup.stat().st_size - 1)
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)

    class Bucket(FakeBucket):
        def put_object_from_file(self, key, path, headers):
            events.append(("upload", key))
            sizes[key] = Path(path).stat().st_size

    bucket = Bucket([FakeRequestError(TimeoutError("transient"))])

    def resumable_upload(bucket, key, path, **kwargs):
        events.append(("upload", key))
        content = Path(path).read_bytes()
        if key.endswith(".exe"):
            assert bucket.upload_part(key, "same-existing", 5, FakeSdkPart(content)) == "etag"
        sizes[key] = len(content)

    def remote_size(url):
        key = "agent-nexus/" + url.removeprefix(BASE + "/")
        events.append(("verify", key))
        return sizes[key]

    sdk = SimpleNamespace(resumable_upload=resumable_upload,
                          exceptions=SimpleNamespace(RequestError=FakeRequestError))
    monkeypatch.setattr(publish, "_bucket", lambda *args: (sdk, bucket))
    monkeypatch.setattr(publish, "remote_size", remote_size)
    assert publish.main(["--dist", str(dist), "--version", "0.2.1", "--public-base", BASE]) == 0
    assert events[-2:] == [("upload", "agent-nexus/downloads.json"), ("upload", "agent-nexus/latest.json")]
    assert len([ev for ev in events[:-2] if ev[0] == "verify"]) == 4
    assert {p.name: p.read_bytes() for p in [setup, sig, feed]} == original

    events.clear()
    forbidden = Bucket([PermissionError("denied at part 5")])
    monkeypatch.setattr(publish, "_bucket", lambda *args: (sdk, forbidden))
    assert publish.main(["--dist", str(dist), "--version", "0.2.1", "--public-base", BASE]) == 1
    assert not any(key in ("agent-nexus/downloads.json", "agent-nexus/latest.json") for _, key in events)

def test_real_oss2_multipart_scheduler_uses_same_session_and_parts_offline(tmp_path, monkeypatch):
    """Exercise the installed SDK's real sized adapters/worker queue against a fake bucket."""
    import ssl
    from types import SimpleNamespace

    oss2 = pytest.importorskip("oss2")
    requests_errors = pytest.importorskip("requests.exceptions")
    urllib_errors = pytest.importorskip("urllib3.exceptions")
    delays = []
    monkeypatch.setattr(publish.time, "sleep", delays.append)
    part_size = 128 * 1024
    source = tmp_path / "candidate-setup.exe"
    chunks = [bytes([value]) * part_size for value in range(1, 6)] + [b"tail"]
    source.write_bytes(b"".join(chunks))
    started, uploaded, completed = [], [], []

    class SdkBucket:
        bucket_name = "test-bucket"

        def init_multipart_upload(self, key, headers, params):
            started.append(key)
            return SimpleNamespace(upload_id="same-session")

        def list_parts(self, key, upload_id, **kwargs):
            assert (key, upload_id) == ("signed-installer", "same-session")
            return SimpleNamespace(parts=[], is_truncated=False, next_marker="")

        def upload_part(self, key, upload_id, number, payload, **kwargs):
            assert (key, upload_id) == ("signed-installer", "same-session")
            first = all(entry[0] != number for entry in uploaded)
            uploaded.append((number, payload))
            if number == 5 and first:
                eof = ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING")
                chained = urllib_errors.MaxRetryError(None, "/fake", reason=urllib_errors.SSLError(eof))
                raise oss2.exceptions.RequestError(requests_errors.SSLError(chained))
            return SimpleNamespace(etag=f"part-{number}", crc=number)

        def complete_multipart_upload(self, key, upload_id, parts, **kwargs):
            assert (key, upload_id) == ("signed-installer", "same-session")
            completed.extend((part.part_number, part.size, part.part_crc) for part in parts)
            return "completed"

    sdk = publish._MultipartPartRetry(SdkBucket(), oss2.exceptions.RequestError)
    store = oss2.ResumableStore(root=str(tmp_path), dir="sdk-resume")
    assert oss2.resumable_upload(sdk, "signed-installer", str(source), store=store, multipart_threshold=1,
                                part_size=part_size, num_threads=2) == "completed"
    assert started == ["signed-installer"]
    assert sorted(completed) == [(n, len(data), n) for n, data in enumerate(chunks, 1)]
    assert sorted(uploaded) == sorted([*enumerate(chunks, 1), (5, chunks[4])])
    assert delays == [1]
