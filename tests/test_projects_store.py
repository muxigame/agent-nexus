"""Projects' tables in gateway.sqlite3 (docs/projects.md §2, §9.1): creation, explicit cascades, FTS and its LIKE
fallback, uniqueness, quotas and retention. A temporary database with an injected clock; no gateway runs."""
from __future__ import annotations

import sqlite3

import pytest

from agent_nexus.projects import store as store_module
from agent_nexus.projects.service import ProjectError, ProjectService
from agent_nexus.projects.store import ProjectStore
from agent_nexus.store import GatewayStore


@pytest.fixture
def env(tmp_path):
    now = [1_000_000.0]
    gateway = GatewayStore(tmp_path / "gateway.sqlite3", clock=lambda: now[0])
    gateway.device_connected("dev-a", hostname="laptop", features=[], device=None)
    projects = ProjectStore(gateway).ensure()
    yield projects, gateway, now
    gateway.close()


def tables(gateway) -> set[str]:
    with gateway._lock:
        return {row[0] for row in gateway._connect().execute("SELECT name FROM sqlite_master WHERE type='table'")}


def count(gateway, table: str) -> int:
    with gateway._lock:
        return gateway._connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_tables_are_created_once_without_touching_the_schema_version(tmp_path):
    path = tmp_path / "gateway.sqlite3"
    old = GatewayStore(path)
    version = old.schema_version()
    old.close()
    gateway = GatewayStore(path)
    projects = ProjectStore(gateway)
    projects.ensure()
    projects.ensure()
    ProjectStore(gateway).ensure()   # a second instance on the same database
    assert {"projects", "project_dirs", "project_members", "project_messages", "project_deliveries",
            "project_device_todo", "project_docs", "project_doc_revs"} <= tables(gateway)
    assert gateway.schema_version() == version
    with gateway._lock:
        assert not gateway._connect().execute("PRAGMA foreign_keys").fetchone()[0]
    gateway.close()
    reopened = GatewayStore(path)
    assert ProjectStore(reopened).ensure().fts is True and reopened.schema_version() == version
    reopened.close()


def test_a_late_column_is_added_to_an_existing_table(tmp_path):
    gateway = GatewayStore(tmp_path / "gateway.sqlite3")
    with gateway._lock:
        gateway._connect().execute("CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT "
                                   "NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', settings_json TEXT NOT NULL, "
                                   "state TEXT NOT NULL DEFAULT 'active', paused_reason TEXT, rev INTEGER NOT NULL "
                                   "DEFAULT 1, bytes INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, "
                                   "updated_at REAL NOT NULL)")
    ProjectStore(gateway).ensure()
    with gateway._lock:
        columns = {row[1] for row in gateway._connect().execute("PRAGMA table_info(projects)")}
    assert "owner_seen" in columns
    gateway.close()


async def test_deleting_a_project_removes_every_child_row_but_not_the_device_todo(env):
    projects, gateway, _now = env
    service = ProjectService(gateway)
    keep = await service.call("create", {"name": "留下"})
    project = await service.call("create", {"name": "星图"})
    pid = project["id"]
    await service.call("dir_add", {"project_id": pid, "device_id": "dev-a", "path": "/srv/api", "description": "后端"})
    member = (await service.call("member_add", {"project_id": pid, "device_id": "dev-a", "kind": "claude",
                                                "session_id": "s1", "name": "后端"}))["member"]
    await service.call("send", {"project_id": pid, "body": "登录接口改成 OAuth", "to": ["m:" + member["id"]]})
    await service.call("doc_create", {"project_id": pid, "title": "接口约定", "content": "<h2>登录</h2><p>登录接口</p>"})
    await service.call("send", {"project_id": keep["id"], "body": "别的项目的登录接口"})
    assert count(gateway, "project_deliveries") == 1 and count(gateway, "project_doc_revs") == 3
    todos_before = count(gateway, "project_device_todo")
    assert todos_before >= 1   # the offline device's join was remembered
    with pytest.raises(ProjectError):
        await service.call("delete", {"project_id": pid})   # needs confirm
    await service.call("delete", {"project_id": pid, "confirm": True})
    for table in ("project_dirs", "project_members", "project_deliveries"):
        assert count(gateway, table) == 0, table
    assert count(gateway, "project_messages") == 1   # only the other project's
    assert count(gateway, "project_docs") == 1 and count(gateway, "project_doc_revs") == 1   # the other's memory
    with gateway._lock:
        refs = [row[0] for row in gateway._connect().execute("SELECT ref FROM project_fts")]
        orphans = gateway._connect().execute("SELECT COUNT(*) FROM project_fts WHERE project_id = ?", (pid,)).fetchone()[0]
    assert orphans == 0 and refs
    # the leave for the member's device is still to be sent (it does not belong to the project)
    assert count(gateway, "project_device_todo") == todos_before + 1
    assert [todo["op"] for todo in projects.todos("dev-a")][-1] == "leave"
    assert projects.search(keep["id"], "登录接口")["hits"]


def test_chinese_trigram_search_with_snippets(env):
    projects, _gateway, _now = env
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    message = projects.insert_message(project["id"], sender="owner", to=[], body="请把登录接口改成 OAuth，旧接口保留一周")
    projects.insert_message(project["id"], sender="owner", to=[], body="无关的消息")
    result = projects.search(project["id"], "登录接口")
    assert result["search"] == "fts"
    assert [hit["ref"] for hit in result["hits"]] == ["msg:" + message["id"]]
    assert "[登录接口]" in result["hits"][0]["snippet"] and result["hits"][0]["at"] == message["created_at"]
    # shorter than a trigram: LIKE
    short = projects.search(project["id"], "登录")
    assert short["search"] == "like" and short["hits"][0]["ref"] == "msg:" + message["id"]
    # FTS syntax in the query does not break the search
    assert projects.search(project["id"], 'OAuth" OR "x')["hits"] == []
    assert projects.search(project["id"], "   ")["hits"] == []


def test_documents_are_indexed_by_section_and_only_changed_sections_are_rewritten(env):
    projects, gateway, _now = env
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    html = '<section id="s-a"><h2>登录</h2><p>登录接口说明</p></section><section id="s-b"><h2>错误码</h2><p>E1</p></section>'
    doc = projects.write_doc(project["id"], doc=None, slug="api", title="接口约定", fmt="html", content=html,
                             author="owner", note=None)
    with gateway._lock:
        db = gateway._connect()
        rowids = dict(db.execute("SELECT ref, rowid FROM project_fts WHERE substr(ref, 1, 4) = 'doc:'").fetchall())
    assert set(rowids) == {f"doc:{doc['id']}#s-a", f"doc:{doc['id']}#s-b"}
    changed = html.replace("E1", "E2")
    projects.write_doc(project["id"], doc=doc, slug="api", title="接口约定", fmt="html", content=changed,
                       author="owner", note=None)
    with gateway._lock:
        after = dict(gateway._connect().execute("SELECT ref, rowid FROM project_fts WHERE substr(ref, 1, 4) = 'doc:'").fetchall())
    assert after[f"doc:{doc['id']}#s-a"] == rowids[f"doc:{doc['id']}#s-a"]   # untouched
    with gateway._lock:
        texts = dict(gateway._connect().execute("SELECT ref, text FROM project_fts WHERE substr(ref, 1, 4) = 'doc:'"))
    assert "E2" in texts[f"doc:{doc['id']}#s-b"] and "E1" not in texts[f"doc:{doc['id']}#s-b"]
    assert len(texts) == 2
    hit = projects.search(project["id"], "登录接口")["hits"][0]
    assert hit["ref"] == f"doc:{doc['id']}#s-a" and hit["title"] == "接口约定 › 登录"
    assert hit["doc"] == "api" and hit["section"] == "s-a"


def test_search_falls_back_to_like_without_fts(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectStore, "_probe_fts", staticmethod(lambda db: False))
    gateway = GatewayStore(tmp_path / "gateway.sqlite3")
    projects = ProjectStore(gateway).ensure()
    assert projects.fts is False and "project_fts" not in tables(gateway)
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    message = projects.insert_message(project["id"], sender="owner", to=[], body="把登录接口改成 OAuth")
    projects.write_doc(project["id"], doc=None, slug="api", title="接口", fmt="html",
                       content='<section id="s-a"><h2>鉴权</h2><p>登录接口用 OAuth</p></section>', author="owner",
                       note=None)
    result = projects.search(project["id"], "登录接口")
    assert result["search"] == "like"
    refs = [hit["ref"] for hit in result["hits"]]
    assert refs[0] == "msg:" + message["id"] and refs[1].endswith("#s-a")
    assert "[登录接口]" in result["hits"][0]["snippet"]
    assert projects.delete_project(project["id"])
    gateway.close()


def test_one_session_one_project_and_unique_handles(env):
    projects, _gateway, _now = env
    a = projects.insert_project(name="a", description="", prompt="", settings={})
    b = projects.insert_project(name="b", description="", prompt="", settings={})
    first = projects.insert_member(a["id"], name="x", prompt="", device_id="dev-a", kind="claude", session_id="s1")
    with pytest.raises(sqlite3.IntegrityError):
        projects.insert_member(b["id"], name="y", prompt="", device_id="dev-a", kind="claude", session_id="s1")
    # another kind or device is another session
    projects.insert_member(b["id"], name="y", prompt="", device_id="dev-a", kind="codex", session_id="s1")
    projects.update_member(first["id"], handle="h1")
    other = projects.insert_member(b["id"], name="z", prompt="", device_id="dev-a", kind="claude", session_id="s2")
    with pytest.raises(sqlite3.IntegrityError):
        projects.update_member(other["id"], handle="h1")
    # a member that left frees its session and handle
    projects.update_member(first["id"], state="left")
    projects.insert_member(b["id"], name="w", prompt="", device_id="dev-a", kind="claude", session_id="s1")
    projects.update_member(other["id"], handle="h1")
    assert projects.member_by_handle("h1")["id"] == other["id"]


def test_message_trim_by_count_and_bytes_with_a_system_message(env, monkeypatch):
    projects, gateway, now = env
    service = ProjectService(gateway)
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    ids = []
    for index in range(10):
        now[0] += 1
        ids.append(projects.insert_message(project["id"], sender="owner", to=[], body=f"消息 {index} " + "x" * 100)["id"])
    memory = projects.write_doc(project["id"], doc=None, slug="memory", title="项目记忆", fmt="md", content="# m\n",
                                author="owner", note=None)
    projects.set_memory_upto(memory["id"], ids[1])
    monkeypatch.setattr(store_module, "MAX_MESSAGES", 6)
    deleted, uncovered = projects.trim_messages(project["id"], max_messages=6, memory_upto=ids[1])
    assert (deleted, uncovered) == (4, 2)
    remaining = [message["id"] for message in projects.messages(project["id"], limit=100)]
    assert remaining == ids[4:]
    assert projects.search(project["id"], "消息 0")["hits"] == []
    # bytes: messages are dropped oldest first until the project fits
    before = projects.project(project["id"])["bytes"]
    deleted, _ = projects.trim_messages(project["id"], max_bytes=before - 150)
    assert deleted == 2 and projects.project(project["id"])["bytes"] <= before - 150
    assert projects.recount_bytes(project["id"]) == projects.project(project["id"])["bytes"]
    # the retention pass posts what it removed that the memory did not cover
    for index in range(3):
        projects.insert_message(project["id"], sender="owner", to=[], body=f"新 {index}")
    stats = service.retention()
    assert stats["trimmed"] == 1
    notice = projects.messages(project["id"], limit=1)[-1]
    assert notice["kind"] == "system" and "已清理 1 条较早的消息" in notice["body"] and "还没整理进项目记忆" in notice["body"]


def test_revisions_are_trimmed_by_count_and_bytes_keeping_the_first(env, monkeypatch):
    projects, _gateway, _now = env
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    monkeypatch.setattr(store_module, "MAX_DOC_REVS", 5)
    doc = None
    for index in range(8):
        doc = projects.write_doc(project["id"], doc=doc, slug="d", title="D", fmt="md", content=f"## v{index}\n",
                                 author="owner", note=None)
    revs = [item["rev"] for item in projects.doc_revs(doc["id"])]
    assert revs == [8, 7, 6, 5, 1]
    monkeypatch.setattr(store_module, "MAX_DOC_REV_BYTES", 3000)
    doc = projects.write_doc(project["id"], doc=doc, slug="d", title="D", fmt="md", content="x" * 1600,
                             author="owner", note=None)
    doc = projects.write_doc(project["id"], doc=doc, slug="d", title="D", fmt="md", content="y" * 1500,
                             author="owner", note=None)
    revs = [item["rev"] for item in projects.doc_revs(doc["id"])]
    assert revs == [10, 1]
    assert doc["rev_bytes"] == sum(item["size"] for item in projects.doc_revs(doc["id"]))
    assert projects.recount_bytes(project["id"]) == projects.project(project["id"])["bytes"]


def test_expired_and_old_deliveries(env):
    projects, _gateway, now = env
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    member = projects.insert_member(project["id"], name="x", prompt="", device_id="dev-a", kind="claude")
    message = projects.insert_message(project["id"], sender="owner", to=["m:" + member["id"]], body="hi",
                                      deliveries=[(member["id"], "queued", None)])
    now[0] += 23 * 3600
    assert projects.expire_deliveries(now[0]) == []
    now[0] += 2 * 3600
    assert projects.expire_deliveries(now[0]) == [(message["id"], member["id"])]
    assert projects.delivery(message["id"], member["id"])["reason"] == "expired"
    now[0] += 31 * 86400
    assert projects.drop_old_deliveries(now[0]) == 1


def test_backlog_beyond_fifty_is_skipped_oldest_first(env):
    projects, _gateway, _now = env
    project = projects.insert_project(name="p", description="", prompt="", settings={})
    member = projects.insert_member(project["id"], name="x", prompt="", device_id="dev-a", kind="claude")
    ids = [projects.insert_message(project["id"], sender="owner", to=[], body=str(index),
                                   deliveries=[(member["id"], "queued", None)])["id"] for index in range(53)]
    assert projects.trim_backlog(member["id"]) == 3
    skipped = [item["message_id"] for item in projects.member_deliveries(member["id"], states=("skipped",))]
    assert skipped == ids[:3]
    assert projects.pending_count(member["id"]) == 50


def test_constructing_the_service_does_not_open_the_database(tmp_path):
    path = tmp_path / "state" / "gateway.sqlite3"
    gateway = GatewayStore(path)
    ProjectService(gateway)
    assert not path.exists()   # anx-gateway --check-config never creates it
    assert ProjectService(gateway).db.fts is True and path.exists()
    gateway.close()
