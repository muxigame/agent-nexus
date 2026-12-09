"""``/api/projects/*`` (docs/projects.md §4.1, §10.3): owner authentication with the console's own rules, the
sandboxed ``/view`` headers, error mapping, the local console's proxy (``local_call``) and the routes end to end
against a real ``ProjectService``. ``ProjectsWeb`` is tested with a fake ``call`` and with the real one."""
from __future__ import annotations

import types

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_nexus.federation import RoutingError
from agent_nexus.inbox_web import COOKIE, InboxWeb
from agent_nexus.projects.service import ProjectError, ProjectService
from agent_nexus.projects_web import VIEW_CSP, ProjectsWeb, local_call, view_response
from agent_nexus.store import GatewayStore

TOKEN = "t" * 40
ORIGIN = "https://hub.example.test"


class StubAuth:
    required_scopes = ["tools"]

    async def verify_token(self, token):
        if token != TOKEN:
            return None
        return types.SimpleNamespace(subject="owner", client_id="owner", scopes=["tools"])


def owner_function():
    """The console's real owner check (``InboxWeb.owner``): bearer, or the session cookie (+ X-ANX on writes)."""
    facade = types.SimpleNamespace(mailbox_config={"enabled": True, "inbox": {"pwa": False}})
    server = types.SimpleNamespace(auth=StubAuth())
    return InboxWeb(facade, server, {}).owner


class FakeCall:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.result: object = {"ok": True}

    async def __call__(self, op, args):
        self.calls.append((op, args))
        if isinstance(self.result, Exception):
            raise self.result
        if op == "doc_view" and self.result == {"ok": True}:
            return {"html": f"<!doctype html><p>{args.get('theme')}</p>", "title": "t"}
        return self.result


def client_for(call, owner=None) -> TestClient:
    app = Starlette(routes=ProjectsWeb(call=call, owner=owner).routes())
    return TestClient(app, base_url=ORIGIN)


BEARER = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = [
    ("GET", "/api/projects", "list"), ("POST", "/api/projects", "create"),
    ("GET", "/api/projects/mentions", "mentions"), ("GET", "/api/projects/p_1", "get"),
    ("PATCH", "/api/projects/p_1", "update"), ("DELETE", "/api/projects/p_1", "delete"),
    ("POST", "/api/projects/p_1/resume", "resume"), ("POST", "/api/projects/p_1/dirs", "dir_add"),
    ("PATCH", "/api/projects/p_1/dirs/d_1", "dir_update"), ("DELETE", "/api/projects/p_1/dirs/d_1", "dir_remove"),
    ("POST", "/api/projects/p_1/members", "member_add"), ("PATCH", "/api/projects/p_1/members/m_1", "member_update"),
    ("DELETE", "/api/projects/p_1/members/m_1", "member_remove"), ("GET", "/api/projects/p_1/messages", "messages"),
    ("POST", "/api/projects/p_1/messages", "send"), ("POST", "/api/projects/p_1/messages/01X/forward", "forward"),
    ("GET", "/api/projects/p_1/search?q=x", "search"), ("POST", "/api/projects/p_1/memory/consolidate",
                                                         "memory_consolidate"),
    ("GET", "/api/projects/p_1/docs", "docs"), ("POST", "/api/projects/p_1/docs", "doc_create"),
    ("GET", "/api/projects/p_1/docs/api", "doc_get"), ("PUT", "/api/projects/p_1/docs/api", "doc_put"),
    ("DELETE", "/api/projects/p_1/docs/api", "doc_delete"), ("GET", "/api/projects/p_1/docs/api/revs", "doc_revs"),
    ("POST", "/api/projects/p_1/docs/api/revert", "doc_revert"), ("POST", "/api/projects/p_1/docs/api/drafts",
                                                                   "doc_draft"),
    ("GET", "/api/projects/p_1/docs/api/view", "doc_view"),
]


@pytest.mark.parametrize("method,path,op", ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_every_route_needs_the_owner_and_maps_to_its_op(method, path, op):
    call = FakeCall()
    with client_for(call, owner_function()) as client:
        body = {} if method in ("POST", "PUT", "PATCH") else None
        refused = client.request(method, path, json=body)
        assert refused.status_code == 401 and call.calls == []
        assert client.request(method, path, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
        answer = client.request(method, path, json=body, headers=BEARER)
        assert answer.status_code in (200, 201), answer.text
        assert call.calls[-1][0] == op
        if op != "doc_view":
            assert answer.headers["cache-control"] == "no-store"


def test_cookie_writes_need_x_anx():
    call = FakeCall()
    with client_for(call, owner_function()) as client:
        client.cookies.set(COOKIE, TOKEN)
        assert client.get("/api/projects").status_code == 200
        assert client.post("/api/projects", json={"name": "x"}).status_code == 401
        assert client.post("/api/projects", json={"name": "x"}, headers={"X-ANX": "1"}).status_code == 201
        assert [op for op, _ in call.calls] == ["list", "create"]


def test_without_an_owner_function_writes_still_need_x_anx():
    call = FakeCall()
    with client_for(call) as client:
        assert client.get("/api/projects").status_code == 200
        refused = client.post("/api/projects", json={"name": "x"})
        assert refused.status_code == 403 and refused.json()["code"] == "forbidden"
        assert client.post("/api/projects", json={"name": "x"}, headers={"X-ANX": "1"}).status_code == 201


def test_arguments_from_path_query_and_body():
    call = FakeCall()
    with client_for(call) as client:
        headers = {"X-ANX": "1"}
        client.get("/api/projects/p_1/messages?before=01A&limit=20&wait=20&after=01B&tick=3&mark_read=0")
        assert call.calls[-1] == ("messages", {"project_id": "p_1", "before": "01A", "after": "01B", "limit": "20",
                                               "wait": "20", "tick": "3", "mark_read": False})
        client.post("/api/projects/p_1/messages", json={"body": "hi", "to": ["all"], "project_id": "forged"},
                    headers=headers)
        assert call.calls[-1] == ("send", {"body": "hi", "to": ["all"], "project_id": "p_1"})
        client.put("/api/projects/p_1/docs/api", json={"op": "replace", "content": "x", "base_rev": 2}, headers=headers)
        assert call.calls[-1] == ("doc_put", {"op": "replace", "content": "x", "base_rev": 2, "project_id": "p_1",
                                              "doc": "api"})
        client.get("/api/projects/p_1/docs/api?rev=3")
        assert call.calls[-1] == ("doc_get", {"project_id": "p_1", "doc": "api", "rev": "3"})
        client.get("/api/projects/p_1/docs/api/view?draft=dr_1&theme=dark")
        assert call.calls[-1] == ("doc_view", {"project_id": "p_1", "doc": "api", "theme": "dark", "draft": "dr_1"})
        client.get("/api/projects/p_1/docs/api/view?theme=evil")
        assert call.calls[-1][1]["theme"] == "light"
        client.delete("/api/projects/p_1?confirm=1", headers=headers)
        assert call.calls[-1] == ("delete", {"project_id": "p_1", "confirm": True})
        client.request("DELETE", "/api/projects/p_1", json={"confirm": True}, headers=headers)
        assert call.calls[-1] == ("delete", {"confirm": True, "project_id": "p_1"})
        assert client.post("/api/projects", content=b"[1]", headers={**headers,
                                                                     "Content-Type": "application/json"}).status_code == 400
        assert client.post("/api/projects", content=b"{", headers={**headers,
                                                                   "Content-Type": "application/json"}).status_code == 400


def test_view_headers():
    call = FakeCall()
    with client_for(call) as client:
        for path in ("/api/projects/p_1/docs/api/view?theme=dark", "/api/projects/p_1/docs/api/view?draft=dr_1"):
            response = client.get(path)
            assert response.status_code == 200
            headers = response.headers
            assert headers["content-type"] == "text/html; charset=utf-8"
            csp = headers["content-security-policy"]
            assert csp == VIEW_CSP
            assert csp.startswith("sandbox ") and "allow-scripts" not in csp and "allow-same-origin" not in csp
            for part in ("default-src 'none'", "img-src data:", "style-src 'unsafe-inline'", "base-uri 'none'",
                         "form-action 'none'", "frame-ancestors 'self'"):
                assert part in csp
            assert headers["x-content-type-options"] == "nosniff" and headers["cache-control"] == "no-store"
            assert headers["referrer-policy"] == "no-referrer"
    direct = view_response("<p>x</p>")
    assert direct.headers["content-security-policy"] == VIEW_CSP and direct.body == b"<p>x</p>"


@pytest.mark.parametrize("error,status,code", [
    (ProjectError("conflict", "changed", 409, rev=4), 409, "conflict"),
    (ProjectError("not_found", "unknown project", 404), 404, "not_found"),
    (RoutingError("rate_limited: 太快了"), 429, "rate_limited"),   # an error that crossed hub_call as text
    (RoutingError("unknown project"), 404, "not_found"),
    (RoutingError("something odd"), 400, "bad_request"),
])
def test_errors(error, status, code):
    call = FakeCall()
    call.result = error
    with client_for(call) as client:
        response = client.get("/api/projects/p_1")
        assert response.status_code == status and response.json()["code"] == code
        if code == "conflict":
            assert response.json() == {"error": "changed", "code": "conflict", "rev": 4}
    call.result = {"error": "冲突", "code": "conflict", "status": 409, "rev": 5}   # a payload returned by the gateway
    with client_for(call) as client:
        response = client.get("/api/projects/p_1")
        assert response.status_code == 409 and response.json() == {"error": "冲突", "code": "conflict", "rev": 5}


class FakeHub:
    def __init__(self, available=True, features=("projects/1",)):
        self.available = available
        self.features = set(features)
        self.calls = []

    async def call(self, op, args, timeout=30.0):
        self.calls.append((op, args, timeout))
        if args["op"] == "get":
            raise RoutingError("not_found: unknown project")
        return {"projects": []}


def test_the_local_console_proxy():
    for hub in (FakeHub(available=False), FakeHub(features=("inbox/1",))):
        with client_for(local_call(hub)) as client:
            response = client.get("/api/projects")
            assert response.status_code == 503 and response.json()["code"] == "no_gateway"
            assert client.get("/api/projects/p_1/docs/api/view").json()["code"] == "no_gateway"
    hub = FakeHub()
    with client_for(local_call(hub)) as client:
        assert client.get("/api/projects").json() == {"projects": []}
        assert hub.calls[-1][:2] == ("project_local", {"op": "list", "args": {}})
        assert hub.calls[-1][2] > 25   # longer than the timeline's long poll
        missing = client.get("/api/projects/p_9")
        assert missing.status_code == 404 and missing.json()["code"] == "not_found"


# -- end to end against the real service ------------------------------------------------------------------------------
@pytest.fixture
def real(tmp_path):
    gateway = GatewayStore(tmp_path / "gateway.sqlite3")
    gateway.device_connected("dev-a", hostname="laptop", features=[], device=None)
    service = ProjectService(gateway)
    with client_for(service.call, owner_function()) as client:
        yield client, service
    gateway.close()


def test_end_to_end(real):
    client, service = real
    created = client.post("/api/projects", json={"name": "星图", "description": "跨设备"}, headers=BEARER)
    assert created.status_code == 201
    pid = created.json()["id"]
    assert client.post("/api/projects", json={"name": "星图"}, headers=BEARER).status_code == 409
    listing = client.get("/api/projects", headers=BEARER).json()
    assert [item["name"] for item in listing["projects"]] == ["星图"]
    added = client.post(f"/api/projects/{pid}/members", json={"device_id": "dev-a", "kind": "claude",
                                                              "session_id": "s1", "name": "前端"}, headers=BEARER)
    assert added.status_code == 201 and added.json()["member"]["access_reason"] == "device_offline"
    mid = added.json()["member"]["id"]
    sent = client.post(f"/api/projects/{pid}/messages", json={"body": "@前端 开工", "to": ["m:" + mid]}, headers=BEARER)
    assert sent.status_code == 201 and sent.json()["message"]["deliveries"]["queued"] == 1
    timeline = client.get(f"/api/projects/{pid}/messages", headers=BEARER).json()
    assert timeline["messages"][-1]["body"] == "@前端 开工"
    doc = client.post(f"/api/projects/{pid}/docs", json={"title": "接口约定", "slug": "api", "format": "html",
                                                         "content": "<h2>登录</h2><p>OAuth</p><script>x</script>"},
                      headers=BEARER)
    assert doc.status_code == 201 and doc.json()["warnings"]
    stale = client.put(f"/api/projects/{pid}/docs/api", json={"op": "replace", "content": "<p>x</p>", "base_rev": 0},
                       headers=BEARER)
    assert stale.status_code == 409 and stale.json()["code"] == "conflict" and stale.json()["rev"] == 1
    view = client.get(f"/api/projects/{pid}/docs/api/view?theme=dark", headers=BEARER)
    assert view.status_code == 200 and "OAuth" in view.text and "<script" not in view.text.lower()
    assert "#0d1117" in view.text and view.headers["content-security-policy"] == VIEW_CSP
    assert "#0d1117" not in client.get(f"/api/projects/{pid}/docs/api/view?theme=light", headers=BEARER).text
    draft = client.post(f"/api/projects/{pid}/docs/api/drafts", json={"content": "<p>草稿</p>"}, headers=BEARER)
    assert draft.status_code == 201
    draft_id = draft.json()["draft_id"]
    shown = client.get(f"/api/projects/{pid}/docs/api/view?draft={draft_id}", headers=BEARER)
    assert shown.status_code == 200 and "草稿" in shown.text and shown.headers["content-security-policy"] == VIEW_CSP
    service._drafts[draft_id]["expires"] = 0   # ten minutes later
    assert client.get(f"/api/projects/{pid}/docs/api/view?draft={draft_id}", headers=BEARER).status_code == 404
    hits = client.get(f"/api/projects/{pid}/search?q=开工", headers=BEARER).json()
    assert hits["hits"] and hits["search"] in ("fts", "like")
    assert client.get("/api/projects/p_nope", headers=BEARER).status_code == 404
    assert client.get("/api/projects/mentions", headers=BEARER).json()["unread_mentions"] == 0
    assert client.delete(f"/api/projects/{pid}", headers=BEARER).status_code == 400   # needs confirm
    assert client.delete(f"/api/projects/{pid}?confirm=nope", headers=BEARER).status_code == 400
    assert client.delete(f"/api/projects/{pid}?confirm=1", headers=BEARER).status_code == 200
    assert client.get(f"/api/projects/{pid}", headers=BEARER).status_code == 404
