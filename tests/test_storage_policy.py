"""Storage scopes on the real local filesystem; no access to a real device or account."""
import asyncio
import os
import subprocess
import sys

import pytest
from starlette.testclient import TestClient

from agent_nexus import accounts, storage_policy as storage
from agent_nexus.agents.api import tools
from agent_nexus.agents.tmpdirs import TmpDirs
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

HEAD = {"X-ANX": "1"}


@pytest.fixture
def dirs(tmp_path):
    roots = [tmp_path / name for name in ("manager", "work", "cache", "outside")]
    for root in roots:
        root.mkdir()
    return tuple(p.resolve() for p in roots)


def test_save_restart_clear_and_old_cache_is_retained(dirs):
    root, work, cache, _ = dirs
    home = work
    old = TmpDirs(root, home=home).create("abcdef012345")
    (old / "retained.txt").write_text("old data", encoding="utf-8")
    pending = storage.Storage(root)
    assert not pending.view(home)["restricted"]
    assert pending.view(home)["effective_cache_directory"] == str(old.parent)
    pending.save({"work_directory": str(work), "cache_directory": str(cache)})
    assert pending.view(home)["restart_required"] and not pending.view(home)["restricted"]
    current = storage.Storage(root)
    assert current.view(home)["restricted"] and not current.view(home)["restart_required"]
    new = TmpDirs(root, cache_home=lambda: current.cache_home(home))
    changed = new.create("abcdef012345")
    assert changed.is_relative_to(cache) and changed != old and (old / "retained.txt").read_text() == "old data"
    assert new.index_path != TmpDirs(root, home=home).index_path
    assert not (changed / "retained.txt").exists()
    current.save({"cache_directory": "", "work_directory": ""})
    assert current.view(home)["restart_required"] and current.view(home)["restricted"]
    restored = storage.Storage(root)
    assert not restored.view(home)["restricted"]
    assert restored.view(home)["effective_cache_directory"] == str(old.parent)
    assert old.exists() and changed.exists()


def test_local_settings_asgi_routes_limit_host_origin_and_save(dirs):
    root, work, cache, _ = dirs
    client = TestClient(build_app(Supervisor(root)), base_url="http://127.0.0.1:8399", client=("127.0.0.1", 50001))
    assert client.get("/api/storage").json()["work_directory"] == ""
    body = {"work_directory": str(work), "cache_directory": str(cache)}
    assert client.put("/api/storage", json=body).status_code == 403
    assert client.put("/api/storage", json=body, headers={**HEAD, "Origin": "https://untrusted.invalid"}).status_code == 403
    assert client.put("/api/storage", json={**body, "work_directory": "../"}, headers=HEAD).status_code == 400
    after = client.put("/api/storage", json=body, headers=HEAD)
    assert after.status_code == 200 and after.json()["restart_required"]
    assert after.json()["work_directory"] == str(work) and after.json()["cache_directory"] == str(cache)


def test_files_pin_root_symlinks_hardlinks_copy_targets_and_input(dirs):
    root, work, cache, outside = dirs
    private = work / ".agent-nexus"
    private.mkdir()
    (private / "private.txt").write_text("private", encoding="utf-8")
    secret = outside / "outside.txt"
    secret.write_text("outside", encoding="utf-8")
    own = work / "own.txt"
    own.write_text("own", encoding="utf-8")
    hardlink = work / "hard.txt"
    os.link(secret, hardlink)
    link = work / "link"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       capture_output=True, check=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    f = storage.ScopedRead([work], work)
    try:
        assert f.call("file_read", {"path": "own.txt"})["content"] == "own"
        assert [i["name"] for i in f.call("file_list", {})["entries"]] == ["own.txt"]
        assert f.call("file_write", {"path": "new.txt", "mode": "create", "content": "new original"})["created"]
        assert f.call("edit_file", {"path": "new.txt", "old_string": "original", "new_string": "edited"})["mode"] == "edit"
        assert (work / "new.txt").read_text(encoding="utf-8") == "new edited"
        blocked = ["../outside/outside.txt", str(secret), ".agent-nexus/private.txt", "hard.txt", "link/outside.txt"]
        if os.name == "nt":
            blocked += ["\\\\invalid.invalid\\share\\test", "own.txt:alternate", "NUL", "own.txt."]
        for path in blocked:
            with pytest.raises(storage.StorageError):
                f.call("file_read", {"path": path})
            with pytest.raises(storage.StorageError):
                f.call("file_write", {"path": path, "content": "changed"})
        assert secret.read_text(encoding="utf-8") == "outside"
        with pytest.raises(storage.StorageError):
            f.call("file_copy", {"source": "own.txt", "destination": str(secret)})
    finally:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
    old = work.with_name("previous-work")
    work.rename(old)
    work.mkdir()
    (work / "own.txt").write_text("misdirected", encoding="utf-8")
    with pytest.raises(storage.StorageError, match="实体已改变"):
        f.call("file_read", {"path": "own.txt"})


@pytest.mark.asyncio
async def test_internal_toolbox_respects_two_roots_and_its_exact_cache(dirs, monkeypatch):
    root, global_dir, cache, outside = dirs
    project = outside / "project"
    project.mkdir()
    own = cache / storage.CUSTOM_PREFIX
    own.mkdir()
    sibling = cache / (storage.CUSTOM_PREFIX + "other")
    sibling.mkdir()
    for f, content in [(global_dir, "global"), (project, "project"), (own, "owned"), (sibling, "secret")]:
        (f / "note.txt").write_text(content, encoding="utf-8")
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    box = tools.Toolbox(str(project), str(own), storage_roots=(global_dir, project, own))
    for d, expected in ((global_dir, "global"), (project, "project"), (own, "owned")):
        result = await box.run("read_file", {"path": str(d / "note.txt")})
        assert not result.error and expected in result.output
    assert (await box.run("read_file", {"path": str(sibling / "note.txt")})).error
    assert (await box.run("run_command", {"command": "echo should-not-execute"})).error
    assert not (await box.run("edit_file", {"path": "note.txt", "old_string": "project", "new_string": "updated"})).error
    assert (project / "note.txt").read_text(encoding="utf-8") == "updated"


def test_untrusted_project_metadata_does_not_allow_an_arbitrary_cli(dirs, monkeypatch):
    from types import SimpleNamespace
    from agent_nexus.agents.hub import AgentHub

    root, work, _, outside = dirs
    storage.Storage(root).save({"work_directory": str(work)})
    hub = AgentHub(root, storage=storage.Storage(root))
    monkeypatch.setattr(hub, "definitions", lambda: {"fake": SimpleNamespace(adapter="claude")})
    try:
        result = asyncio.run(hub._open({"kind": "fake", "permission": "full", "workdir": str(outside),
                                        "context": {"mode": "direct"}, "author": "self-asserted"},
                                       {"project": {"id": "unverified-request-snapshot"}}))
        assert result["code"] == "storage_cli_unavailable"
    finally:
        hub.close()


def test_work_directory_replaced_while_offline_fails_closed(dirs):
    root, work, _, _ = dirs
    storage.Storage(root).save({"work_directory": str(work)})
    work.rename(work.with_name("moved"))
    work.mkdir()
    current = storage.Storage(root)
    assert current.active.invalid and current.active.restricted
    current.save({"work_directory": str(work), "cache_directory": ""})
    assert not storage.Storage(root).active.invalid
