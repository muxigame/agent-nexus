"""Projects end to end (docs/projects.md §13, §15 "端到端"; slice S6).

A real gateway (``build_cloud_app``, served on a loopback port) and two real devices linked to it over WebSocket
(``run_agent`` + ``HubLink``), each with a real ``AgentHub`` wired the way web.py wires it (``remote_handlers`` with
the device's ``allow_full_remote`` gate, ``project_handlers``, ``agent_project/1``). The CLIs are the fake ones of
test_agents_hub.py (/bin/sh shims of tests/fixtures/fake_agents). The owner drives everything through the cloud
console's ``/api/projects`` routes; agents answer through ``hub_call agent_project_*`` with their run handle, the
path an API model run takes (the MCP tools share ``project_tools.member_call``).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys
import time
import types
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastmcp import FastMCP
from test_agents_hub import (  # noqa: F401 - box is a fixture: fake CLIs on PATH, a HOME with sessions
    box,
    shim,
)
from test_remote_m19 import SERVER_TOKEN, network_config

from agent_nexus.agent import HubLink, run_agent
from agent_nexus.agents import hub as hub_mod
from agent_nexus.agents.hub import AgentHub, remote_handlers
from agent_nexus.cloud import build_cloud_app
from agent_nexus.federation import RoutingError
from agent_nexus.projects import delivery

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are /bin/sh shims")

OWNER = {"Authorization": f"Bearer {SERVER_TOKEN}", "X-ANX": "1"}
DEVICES = (("pc-a", "TOKEN_A", "笔记本"), ("pc-b", "TOKEN_B", "台式机"))


# ------------------------------------------------------------------------------------------------ the network

async def serve(app) -> types.SimpleNamespace:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False,
                                           lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(.05)
    assert server.started
    return types.SimpleNamespace(server=server, task=task, listener=listener, port=port)


async def stop(served) -> None:
    served.server.should_exit = True
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(served.task, 10)
    served.listener.close()


class Gate:
    """A device's ``agents.allow_full_remote``, read on every call (web.py ``allow_full_remote``)."""

    def __init__(self, value: bool = True):
        self.value = value

    def __call__(self) -> bool:
        return self.value


class Device:
    """One device: its AgentHub on a HubLink, the way web.py builds it when ``agents.remote`` is on."""

    def __init__(self, tmp: Path, home: Path, name: str, token: str, display: str, port: int, full: bool):
        self.id, self.token, self.display = name, token, display
        self.root = tmp / name / "root"
        self.work = home / name   # inside the run account's home: a workdir chats may use
        self.root.mkdir(parents=True)
        self.work.mkdir(parents=True)
        self.gate = Gate(full)
        self.link = HubLink()
        self.status: dict = {}
        self.cloud = {"enabled": True, "agent_id": name, "url": f"ws://127.0.0.1:{port}", "token_env": token,
                      "hostname": display,
                      "workspaces": {"default": {"path": str(self.work), "mcp": "device"}}}
        (self.root / "agent-nexus.json").write_text(json.dumps({"cloud": self.cloud}), encoding="utf-8")

        async def gateway(op: str, args: dict):
            if not self.link.available or hub_mod.FEATURE not in self.link.features:
                return None
            try:
                return await self.link.call(op, args, timeout=15)
            except RoutingError as exc:
                return {"error": str(exc).removeprefix("locked: "), "code": "refused"}

        self.hub = AgentHub(self.root, gateway=gateway, workspaces=list, allow_full_remote=self.gate,
                            device=lambda: {"id": name, "name": display, "gateway": f"http://127.0.0.1:{port}"})
        self.handlers = self.hub.handlers()
        self.link.handlers.update(self.hub.mail_handlers())
        self.link.handlers.update(remote_handlers({**self.handlers, **self.hub.project_handlers()},
                                                  allow_full=self.gate, files=None))
        self.link.extra_features = (hub_mod.MAIL_FEATURE, hub_mod.FEATURE, hub_mod.PROJECT_FEATURE)
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        mcp = FastMCP("device")

        @mcp.tool()
        def ping() -> str:
            """Answers pong."""
            return "pong"

        ready = asyncio.Event()
        self.link.detach()
        self.task = asyncio.create_task(run_agent(self.root, self.cloud, status=self.status,
                                                  transports={"device": mcp}, ready=ready, hub=self.link))
        await asyncio.wait_for(ready.wait(), 20)
        await until(lambda: self.link.available and hub_mod.FEATURE in self.link.features, 20)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
            self.task = None


async def until(pred, timeout: float = 20.0, what: str = ""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out {what}")


class Owner:
    """The cloud console's /api/projects as the owner."""

    def __init__(self, port: int):
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=OWNER, timeout=60)

    async def call(self, method: str, path: str, body: dict | None = None, status: int | None = None, **params):
        response = await self.http.request(method, "/api/projects" + path, json=body, params=params or None)
        if status is not None:
            assert response.status_code == status, (response.status_code, response.text)
        if response.headers.get("content-type", "").startswith("application/json"):
            return response.json()
        return response

    async def get(self, path: str = "", **kw):
        return await self.call("GET", path, **kw)

    async def post(self, path: str, body: dict | None = None, **kw):
        return await self.call("POST", path, body or {}, **kw)

    async def patch(self, path: str, body: dict, **kw):
        return await self.call("PATCH", path, body, **kw)

    async def put(self, path: str, body: dict, **kw):
        return await self.call("PUT", path, body, **kw)

    async def messages(self, pid: str) -> list[dict]:
        return (await self.get(f"/{pid}/messages", limit=200, mark_read=0))["messages"]


@pytest.fixture
async def net(box, tmp_path, monkeypatch):  # noqa: F811 - the fixture imported above
    monkeypatch.setattr(hub_mod, "MAIL_GRACE_S", 0.05)
    monkeypatch.setattr(delivery, "SCAN_S", 0.2)
    app = build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path)
    served = await serve(app)
    gateway = app.state.gateway
    devices = {}
    try:
        for (name, token, display), full in zip(DEVICES, (True, False)):
            devices[name] = Device(tmp_path, box["home"], name, token, display, served.port, full)
            await devices[name].start()
        owner = Owner(served.port)
        yield types.SimpleNamespace(gateway=gateway, owner=owner, a=devices["pc-a"], b=devices["pc-b"],
                                    devices=devices, port=served.port, box=box)
        await owner.http.aclose()
    finally:
        for device in devices.values():
            await device.stop()
            device.hub.close()
        await stop(served)


# ------------------------------------------------------------------------------------------------ helpers

async def run_events(device: Device, rid: str, pred, timeout: float = 20.0) -> list[dict]:
    events, cursor = [], 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred(events):
            return events
        result = await device.handlers["agent_run_read"]({"rid": rid, "cursor": cursor, "wait": 1})
        assert "error" not in result, result
        events += result["events"]
        cursor = result["cursor"]
    raise AssertionError(f"timed out: {json.dumps(events, ensure_ascii=False)[:3000]}")


def ended(count: int):
    return lambda events: sum(1 for e in events if e["type"] == "status"
                              and e["state"] in ("done", "failed", "stopped")) >= count


def project_turns(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "user" and e.get("origin") == "project"]


async def open_session(device: Device, kind: str = "claude", prompt: str = "hello") -> tuple[str, str]:
    """A chat the owner started on ``device`` (permission ask): (rid, session_id) once its first turn ended."""
    opened = await device.handlers["agent_run_open"]({"kind": kind, "workdir": str(device.work), "prompt": prompt,
                                                      "permission": "ask"})
    assert "rid" in opened, opened
    events = await run_events(device, opened["rid"], ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    return opened["rid"], session_id


async def project_with_dirs(owner: Owner, name: str = "星图", **settings) -> str:
    created = await owner.post("", {"name": name, "description": "跨设备的登录改造", "prompt": "用中文回答。",
                                    **({"settings": settings} if settings else {})}, status=201)
    pid = created["id"] if "id" in created else created["project"]["id"]
    return pid


def by_kind(messages: list[dict], kind: str) -> list[dict]:
    return [m for m in messages if m["kind"] == kind]


# ------------------------------------------------------------------------------------------------ §13

async def team(net) -> types.SimpleNamespace:
    """§13 steps 1-2: project 星图 with a folder on each device; 前端 = an existing Claude chat on 笔记本 (pc-a,
    remote full trust allowed), 后端 = a new Codex session in 台式机's folder (pc-b, remote full trust off)."""
    owner, a, b = net.owner, net.a, net.b
    pid = await project_with_dirs(owner)
    dir_a = (await owner.post(f"/{pid}/dirs", {"device_id": "pc-a", "path": str(a.work), "description": "前端代码"},
                              status=201))
    dir_b = (await owner.post(f"/{pid}/dirs", {"device_id": "pc-b", "path": str(b.work), "description": "后端代码"},
                              status=201))
    rid_a, session_a = await open_session(a, "claude")
    front = (await owner.post(f"/{pid}/members", {"device_id": "pc-a", "kind": "claude", "session_id": session_a,
                                                 "name": "前端", "prompt": "负责页面"}, status=201))["member"]
    back = (await owner.post(f"/{pid}/members", {"device_id": "pc-b", "kind": "codex", "name": "后端",
                                                "prompt": "负责接口", "dir_id": (dir_b.get("dir") or dir_b)["id"]},
                             status=201))["member"]
    return types.SimpleNamespace(pid=pid, front=front, back=back, rid_a=rid_a, session_a=session_a,
                                 dirs=(dir_a, dir_b))


def member_row(net, member_id: str) -> dict:
    return net.gateway.projects.db.member(member_id)


async def agent(device: Device, tool: str, member_id: str, net, **args) -> dict:
    """A member's agent calling a project tool: ``hub_call agent_project_*`` from its device with its run handle
    (what an API model run does; the MCP tools go through the same ``project_tools.member_call``)."""
    handle = member_row(net, member_id)["handle"]
    assert handle, member_row(net, member_id)
    return await device.link.call(tool, {"workspace_id": handle, **args}, timeout=30)


async def replies_from(owner: Owner, pid: str, member_id: str, count: int = 1, timeout: float = 30.0) -> list[dict]:
    async def check():
        found = [m for m in by_kind(await owner.messages(pid), "reply") if m["sender"].get("id") == member_id]
        return found if len(found) >= count else None
    return await until(check, timeout, f"{count} replies from {member_id}")


async def message(owner: Owner, pid: str, message_id: str) -> dict:
    return next(m for m in await owner.messages(pid) if m["id"] == message_id)


async def receipts(owner: Owner, pid: str, message_id: str, pred, timeout: float = 30.0) -> dict:
    async def check():
        found = await message(owner, pid, message_id)
        return found if pred(found) else None
    return await until(check, timeout, f"receipts of {message_id}")


def recipient(found: dict, member_id: str) -> dict:
    return next(r for r in found["recipients"] if r["member_id"] == member_id)


def live_run(device: Device, kind: str, session_id: str):
    return device.hub._live_run(kind, session_id)


async def test_the_flow_of_section_13(net):
    """§13: a team across two devices; the owner @s both; one agent @s the other and the owner; the answers land on
    the timeline; documents merge per section; the owner's badge counts the @主人."""
    owner, a, b = net.owner, net.a, net.b
    t = await team(net)
    front, back = t.front["id"], t.back["id"]
    # 前端 joined from an existing chat on a device that allows remote full trust; 后端 is a new Codex session on a
    # device that does not: it shows why, and the device's setting is left as it was
    assert (t.front["access"], t.front["access_reason"], t.front["session_id"]) == ("full", None, t.session_a)
    assert (t.back["access"], t.back["access_reason"]) == ("ask", "permission_disabled")
    assert b.gate.value is False
    detail = await owner.get(f"/{t.pid}")
    assert [m["name"] for m in detail["members"]] == ["前端", "后端"]
    assert {d["device_id"] for d in detail["dirs"]} == {"pc-a", "pc-b"}
    back_row = member_row(net, back)
    assert back_row["session_id"] and back_row["handle"] and back_row["state"] == "active"
    assert [m["body"] for m in by_kind(await owner.messages(t.pid), "system")] == ["@前端 已加入", "@后端 已加入"]
    # the intro turn's answer is never posted
    assert not by_kind(await owner.messages(t.pid), "reply")
    # the session pointer is on both devices; the member's name became the chat's alias / tag
    a_runs = (await a.handlers["agent_run_list"]({}))["runs"]
    assert any((r.get("project") or {}).get("member_name") == "前端" for r in a_runs), a_runs

    # 3. the owner @s both: two deliveries, each a project turn, each answer on the timeline as a reply to it
    sent = (await owner.post(f"/{t.pid}/messages", {"body": "@前端 @后端 把登录接口改成 OAuth，接口约定写进文档 api",
                                                   "to": [f"m:{front}", f"m:{back}"]}, status=201))["message"]
    assert sent["deliveries"]["total"] == 2
    [reply_a] = await replies_from(owner, t.pid, front)
    assert len(await replies_from(owner, t.pid, back)) == 1
    assert reply_a["reply_to"] == sent["id"] and reply_a["to"] == [{"type": "owner"}]
    assert "把登录接口改成 OAuth" in reply_a["body"] and "── #" in reply_a["body"]  # the framed message reached it
    done = await receipts(owner, t.pid, sent["id"], lambda m: m["deliveries"]["taken"] == 2)
    assert {r["state"] for r in done["recipients"]} == {"taken"}
    # the turns ran as project turns: full + automatic approval on pc-a, the fallback on pc-b
    run_a = live_run(a, "claude", t.session_a)
    events = await run_events(a, run_a.rid, lambda ev: project_turns(ev))
    [turn] = project_turns(events)
    assert turn["origin_meta"]["project_id"] == t.pid and turn["origin_meta"]["member_name"] == "前端"
    assert run_a.permission == "full"
    run_b = live_run(b, "codex", back_row["session_id"])
    assert run_b is not None and run_b.permission == "ask"

    # @所有人 from the owner: every active member gets a turn
    to_all = (await owner.post(f"/{t.pid}/messages", {"body": "@所有人 下午三点前合并", "to": ["all"]},
                               status=201))["message"]
    assert to_all["deliveries"]["total"] == 2
    await replies_from(owner, t.pid, front, 2)
    await replies_from(owner, t.pid, back, 2)
    await receipts(owner, t.pid, to_all["id"], lambda m: m["deliveries"]["taken"] == 2)

    # 4. an agent @s another member and the owner (outside a project turn: hop 1)
    to_back = await agent(a, "agent_project_send", front, net, to=["后端", "owner"], body="新字段是 token_type",
                          reply_to=sent["id"])
    assert to_back["queued"] == ["后端"] and to_back["hop"] == 1 and to_back.get("owner") is True
    replies = await replies_from(owner, t.pid, back, 3)
    assert "来自 @前端" in replies[-1]["body"] and "新字段是 token_type" in replies[-1]["body"]
    mentions = await owner.get("/mentions")
    assert mentions["unread_mentions"] >= 1 and mentions["latest"]["project_id"] == t.pid
    # a member reads the project (the frame format) and searches it
    read = await agent(b, "agent_project_read", back, net, what="messages", limit=5)
    assert "── #" in json.dumps(read, ensure_ascii=False)
    found = await owner.get(f"/{t.pid}/search", q="登录接口")
    assert any(hit["ref"] == f"msg:{sent['id']}" for hit in found["hits"]), found

    # 5. documents: sections merge, a stale write of the same section conflicts, the view is sandboxed
    created = await agent(b, "agent_project_doc_write", back, net, doc="api", title="接口约定", format="html", op="replace",
                          content="<section id='s-auth'><h2>auth</h2><p>旧接口</p></section>"
                                  "<section id='s-errors'><h2>errors</h2><p>400</p></section>"
                                  "<script>alert(1)</script>")
    assert created["rev"] == 1 and created["warnings"], created
    by_front = await agent(a, "agent_project_doc_write", front, net, doc="api", op="replace_section",
                           section="s-errors", content="<h2>errors</h2><p>400 / 401</p>", base_rev=1)
    assert by_front["rev"] == 2
    merged = await agent(b, "agent_project_doc_write", back, net, doc="api", op="replace_section", section="s-auth",
                         content="<h2>auth</h2><p>OAuth</p>", base_rev=1, note="改成 OAuth")
    assert merged["rev"] == 3, merged   # s-auth had not changed since rev 1: merged
    conflict = await agent(a, "agent_project_doc_write", front, net, doc="api", op="replace_section",
                           section="s-auth", content="<h2>auth</h2><p>别的</p>", base_rev=2)
    assert conflict["code"] == "conflict" and conflict["rev"] == 3, conflict
    put = await owner.put(f"/{t.pid}/docs/api", {"op": "replace", "content": "<p>全部重写</p>", "base_rev": 2},
                          status=409)
    assert put["code"] == "conflict"
    source = await owner.get(f"/{t.pid}/docs/api")
    assert "OAuth" in source["content"] and "401" in source["content"] and "<script" not in source["content"]
    view = await owner.http.get(f"/api/projects/{t.pid}/docs/api/view", params={"theme": "dark"})
    assert view.status_code == 200 and view.headers["content-type"].startswith("text/html")
    csp = view.headers["content-security-policy"]
    assert csp.startswith("sandbox") and "allow-scripts" not in csp and "allow-same-origin" not in csp
    assert "default-src 'none'" in csp and "frame-ancestors 'self'" in csp and view.headers["x-content-type-options"] == "nosniff"
    assert "OAuth" in view.text and "<script" not in view.text
    changes = [m for m in await owner.messages(t.pid) if m["kind"] == "doc_change"]
    assert len(changes) == 3 and all(not m["deliveries"]["total"] for m in changes)
    # memory is the secretary's (there is none here) or the owner's
    refused = await agent(a, "agent_project_doc_write", front, net, doc="memory", op="replace", content="x", base_rev=1)
    assert refused["code"] == "forbidden"

    # the local console's path to the same operations: hub_call project_local from a device
    listed = await a.link.call("project_local", {"op": "list", "args": {}})
    assert [p["name"] for p in listed["projects"]] == ["星图"]
    refused = await a.link.call("project_local", {"op": "get", "args": {"project_id": "p_000000000000"}})
    assert refused["code"] == "not_found"


# ------------------------------------------------------------------------------------------------ §6.2

async def test_busy_closed_and_offline_members_still_get_their_turns(net, monkeypatch):
    owner, a, b = net.owner, net.a, net.b
    t = await team(net)
    front, back = t.front["id"], t.back["id"]
    run_a = live_run(a, "claude", t.session_a)

    # busy: a project turn that runs until stopped; the next message waits for it, then gets its own turn
    first = (await owner.post(f"/{t.pid}/messages", {"body": "slow 慢慢做", "to": [f"m:{front}"]}, status=201))["message"]
    await run_events(a, run_a.rid, lambda ev: any(e["type"] == "status" and e["state"] == "running" for e in ev)
                     and project_turns(ev))
    await receipts(owner, t.pid, first["id"], lambda m: m["deliveries"]["taken"] == 1)
    second = (await owner.post(f"/{t.pid}/messages", {"body": "第二件事", "to": [f"m:{front}"]}, status=201))["message"]
    await asyncio.sleep(1.0)
    waiting = await message(owner, t.pid, second["id"])
    assert recipient(waiting, front)["state"] in ("queued", "notified", "leased"), waiting
    # the owner stops that turn: like the owner's mail, the waiting project turn does not start on a stop (the owner
    # may want the chat for themselves); the gateway tells the device again and then it runs
    monkeypatch.setattr(delivery, "RETELL_AFTER_S", 1.0)
    assert (await a.handlers["agent_run_stop"]({"rid": run_a.rid}))["ok"]
    replies = await replies_from(owner, t.pid, front, 2)
    assert "第二件事" in replies[-1]["body"] and replies[-1]["reply_to"] == second["id"]
    events = await run_events(a, run_a.rid, lambda ev: len(project_turns(ev)) >= 2)
    assert len(project_turns(events)) == 2
    monkeypatch.setattr(delivery, "RETELL_AFTER_S", 120.0)

    # closed: the device takes first, then reopens the session with the project's permission and binds it live
    await a.handlers["agent_run_close"]({"rid": run_a.rid})
    await until(lambda: live_run(a, "claude", t.session_a) is None, 10, "closed")
    third = (await owner.post(f"/{t.pid}/messages", {"body": "会话关了也要送到", "to": [f"m:{front}"]}, status=201))["message"]
    replies = await replies_from(owner, t.pid, front, 3)
    assert replies[-1]["reply_to"] == third["id"]
    reopened = live_run(a, "claude", t.session_a)
    assert reopened is not None and reopened.rid != run_a.rid and reopened.permission == "full"
    assert member_row(net, front)["rid"] == reopened.rid

    # offline: the delivery waits (the receipt says why) and goes out when the device is back
    await b.stop()
    await until(lambda: not net.gateway.project_router.online("pc-b"), 10, "pc-b offline")
    fourth = (await owner.post(f"/{t.pid}/messages", {"body": "离线时发的", "to": [f"m:{back}"]}, status=201))["message"]
    held = await receipts(owner, t.pid, fourth["id"],
                          lambda m: recipient(m, back)["reason"] == "device_offline")
    assert recipient(held, back)["state"] == "queued"
    detail = await owner.get(f"/{t.pid}")
    assert next(m for m in detail["members"] if m["id"] == back)["online"] is False
    await b.start()
    replies = await replies_from(owner, t.pid, back, 1)
    assert replies[-1]["reply_to"] == fourth["id"] and "离线时发的" in replies[-1]["body"]


async def test_pause_holds_deliveries_until_the_owner_resumes(net):
    owner = net.owner
    t = await team(net)
    front = t.front["id"]
    await owner.patch(f"/{t.pid}", {"state": "paused"}, status=200)
    held = (await owner.post(f"/{t.pid}/messages", {"body": "暂停时发的", "to": [f"m:{front}"]}, status=201))["message"]
    assert recipient(held, front)["state"] == "held"
    await asyncio.sleep(1.0)
    assert not by_kind(await owner.messages(t.pid), "reply")
    assert (await owner.get(f"/{t.pid}"))["held"] == 1
    # 恢复，不送达: the held one is skipped, but can still be forwarded
    await owner.post(f"/{t.pid}/resume", {"deliver_held": False}, status=200)
    skipped = await message(owner, t.pid, held["id"])
    assert recipient(skipped, front) == {**recipient(skipped, front), "state": "skipped", "reason": "paused"}
    assert skipped["forwardable"]
    # paused again: 送达并恢复 delivers what was held
    await owner.patch(f"/{t.pid}", {"state": "paused"}, status=200)
    again = (await owner.post(f"/{t.pid}/messages", {"body": "第二次暂停", "to": [f"m:{front}"]}, status=201))["message"]
    await owner.post(f"/{t.pid}/resume", {"deliver_held": True}, status=200)
    [reply] = await replies_from(owner, t.pid, front)
    assert reply["reply_to"] == again["id"]
    await owner.post(f"/{t.pid}/messages/{held['id']}/forward", {}, status=200)
    replies = await replies_from(owner, t.pid, front, 2)
    assert replies[-1]["reply_to"] == held["id"]
    # archived: read-only
    await owner.patch(f"/{t.pid}", {"state": "archived"}, status=200)
    refused = await owner.post(f"/{t.pid}/messages", {"body": "x", "to": [f"m:{front}"]}, status=409)
    assert refused["code"] == "archived"


# ------------------------------------------------------------------------------------------------ §7

async def test_hop_limit_storm_and_send_limits(net, monkeypatch):
    from agent_nexus.projects import service as service_mod
    owner, a = net.owner, net.a
    t = await team(net)
    front, back = t.front["id"], t.back["id"]
    db = net.gateway.projects.db

    # hop: a message sent inside a project turn at hop 6 is the 7th hop: on the timeline, delivered to no one,
    # until the owner says 仍然送达 (as the owner, hop 0)
    db.update_member(front, turn_lease="pl_" + "0" * 20, turn_hop=6)
    sent = await agent(a, "agent_project_send", front, net, to=["后端"], body="第七跳")
    assert sent["hop"] == 7 and sent["queued"] == [] and sent["skipped"][0]["reason"] == "hop_limit"
    stopped = await message(owner, t.pid, sent["message_id"])
    assert stopped["hop_stopped"] and stopped["forwardable"]
    db.update_member(front, turn_lease=None, turn_hop=None)
    await owner.post(f"/{t.pid}/messages/{sent['message_id']}/forward", {}, status=200)
    [reply] = await replies_from(owner, t.pid, back)
    assert reply["reply_to"] == sent["message_id"] and "第七跳" in reply["body"]

    # sending: at most SEND_LIMIT per 10 minutes, with retry_after
    monkeypatch.setattr(service_mod, "SEND_LIMIT", (3, 600))
    for n in range(2):
        assert (await agent(a, "agent_project_send", front, net, to=["owner"], body=f"进度 {n}"))["owner"]
    limited = await agent(a, "agent_project_send", front, net, to=["owner"], body="太多了")
    assert limited["code"] == "rate_limited" and limited["retry_after"] > 0
    monkeypatch.setattr(service_mod, "SEND_LIMIT", (20, 600))

    # storm: agent messages that open too many turns within the hour pause the project
    so_far = db.agent_turns_since(t.pid, time.time() - 3600)
    monkeypatch.setattr(service_mod, "STORM_LIMIT", (so_far + 2, 3600))
    for n in range(2):
        await agent(a, "agent_project_send", front, net, to=["后端"], body=f"请看第 {n} 项")
        await replies_from(owner, t.pid, back, 2 + n)
    await agent(a, "agent_project_send", front, net, to=["后端"], body="风暴里的一条")

    async def paused():
        project = await owner.get(f"/{t.pid}")
        return project if project["state"] == "paused" else None
    project = await until(paused, 30, "storm pause")
    assert project["paused_reason"] == "storm"
    assert any("自动暂停" in m["body"] for m in by_kind(await owner.messages(t.pid), "system"))
    # the owner's own message is recorded and held, never limited
    owner_msg = (await owner.post(f"/{t.pid}/messages", {"body": "先停一下", "to": [f"m:{back}"]}, status=201))["message"]
    assert recipient(owner_msg, back)["state"] == "held"


# ------------------------------------------------------------------------------------------------ §9

async def test_memory_requests_go_to_the_secretary_and_search_finds_messages(net, monkeypatch):
    owner, a = net.owner, net.a
    created = await owner.post("", {"name": "支付迁移", "secretary": {"device_id": "pc-a", "kind": "claude"},
                                    "settings": {"memory": {"every_messages": 10}}}, status=201)
    pid = created["id"]
    secretary = created["secretary"]
    assert secretary["name"] == "秘书" and secretary["state"] == "active", secretary
    await until(lambda: member_row(net, secretary["id"])["handle"], 20, "secretary bound")
    assert created["settings"]["memory"]["member_id"] == secretary["id"]
    # a timeline long enough: the gateway asks the secretary (only it) to consolidate, by itself
    monkeypatch.setattr(delivery, "SWEEP_S", 0.5)
    for n in range(10):
        await owner.post(f"/{pid}/messages", {"body": f"决定 {n}：登录接口改成 OAuth", "to": []}, status=201)

    async def requested():
        return by_kind(await owner.messages(pid), "memory_request")
    [found] = await until(requested, 20, "memory request")
    assert found["kind"] == "memory_request" and [r["member_id"] for r in found["recipients"]] == [secretary["id"]]
    turn = await replies_from(owner, pid, secretary["id"])
    assert "请整理项目记忆" in turn[-1]["body"]
    memory = await agent(a, "agent_project_read", secretary["id"], net, what="doc", doc="memory")
    upto = found["body"].split("memory_upto=\"")[1].split("\"")[0]
    wrote = await agent(a, "agent_project_doc_write", secretary["id"], net, doc="memory", op="replace",
                        content="# 项目记忆\n\n## 决定\n\n- 登录接口改成 OAuth\n", base_rev=memory["rev"],
                        memory_upto=upto)
    assert wrote["rev"] == memory["rev"] + 1 and not wrote.get("warnings"), wrote
    detail = await owner.get(f"/{pid}")
    assert detail["memory"]["upto"] == upto and detail["memory"]["request"] is None
    # 立即整理: what came after (the secretary's own answer) goes into the next request
    again = await owner.post(f"/{pid}/memory/consolidate", {}, status=200)
    assert again["memory"]["request"]["upto"] > upto
    change = [m for m in await owner.messages(pid) if m["kind"] == "doc_change"][-1]
    assert "OAuth" in json.dumps(change, ensure_ascii=False)
    hits = await owner.get(f"/{pid}/search", q="登录接口")
    assert hits["hits"] and hits["search"] in ("fts", "like")
    assert any(hit["ref"].startswith("doc:") for hit in hits["hits"]), hits


# ------------------------------------------------------------------------------------------------ §8

async def test_full_trust_follows_each_devices_gate_and_auto_approvals_are_logged(net):
    """§8: one project with full trust on; dsh (no full mode: ask + automatic approval in project turns) on each
    device. pc-a allows remote full trust: its approval is allowed by the project and logged on the chat. pc-b does
    not: the same request waits for the owner, until the owner turns pc-b's gate on; the project never changes it."""
    owner, a, b = net.owner, net.a, net.b
    shim(net.box["bin"], "dsh", "dsh")
    pid = await project_with_dirs(owner)
    members = {}
    for device, name in ((a, "甲"), (b, "乙")):
        rid, session = await open_session(device, "dsh")
        added = (await owner.post(f"/{pid}/members", {"device_id": device.id, "kind": "dsh", "session_id": session,
                                                     "name": name}, status=201))["member"]
        members[name] = types.SimpleNamespace(**{**added, "chat_rid": rid, "session": session})
    jia, yi = members["甲"], members["乙"]
    assert (jia.access, jia.access_reason) == ("full", "no_full_mode")
    assert (yi.access, yi.access_reason) == ("ask", "permission_disabled")

    def approvals(events, state=None):
        return [e for e in events if e["type"] == "approval" and (state is None or e.get("state") == state)]

    # pc-a: allowed by the project, logged on the chat as such
    await owner.post(f"/{pid}/messages", {"body": "perm 清理构建目录", "to": [f"m:{jia.id}"]}, status=201)
    [reply] = await replies_from(owner, pid, jia.id)
    assert "perm: yes" in reply["body"]
    run_a = live_run(a, "dsh", jia.session)
    events = await run_events(a, run_a.rid, lambda ev: approvals(ev, "allowed"))
    assert approvals(events, "allowed")[-1].get("auto") is True and approvals(events, "allowed")[-1].get("by") == "project"
    assert not approvals(events, "pending") or all(e.get("auto") for e in approvals(events))

    # pc-b: the same request waits for the owner; the member card says 等审批
    await owner.post(f"/{pid}/messages", {"body": "perm 清理构建目录", "to": [f"m:{yi.id}"]}, status=201)
    run_b = live_run(b, "dsh", yi.session)
    events = await run_events(b, run_b.rid, lambda ev: approvals(ev, "pending"))
    pending = approvals(events, "pending")[-1]
    assert not pending.get("auto")

    async def waiting():
        member = next(m for m in (await owner.get(f"/{pid}"))["members"] if m["id"] == yi.id)
        return member if member["status"].get("waiting") == "approval" else None
    await until(waiting, 20, "waiting for approval")
    assert (await b.handlers["agent_run_answer"]({"rid": run_b.rid, "approval_id": pending["id"], "allow": True}))["ok"]
    [reply] = await replies_from(owner, pid, yi.id)
    assert "perm: yes" in reply["body"]
    assert b.gate.value is False   # never changed by the project

    # the owner turns pc-b's gate on: the next project turn there is approved automatically, and the member card
    # follows what the device computed for that turn
    b.gate.value = True
    await owner.post(f"/{pid}/messages", {"body": "perm 再清理一次", "to": [f"m:{yi.id}"]}, status=201)
    replies = await replies_from(owner, pid, yi.id, 2)
    assert "perm: yes" in replies[-1]["body"]
    card = next(m for m in (await owner.get(f"/{pid}"))["members"] if m["id"] == yi.id)
    assert (card["access"], card["access_reason"]) == ("full", "no_full_mode")
    events = await run_events(b, run_b.rid, lambda ev: any(e.get("auto") for e in approvals(ev, "allowed")))
    # the owner's own turn in that chat is never approved automatically, gate or not
    sent = await b.handlers["agent_run_send"]({"rid": run_b.rid, "prompt": "perm 主人自己的一轮"})
    assert "error" not in sent, sent
    events = await run_events(b, run_b.rid, lambda ev: len(approvals(ev, "pending")) >= 2)
    assert not approvals(events, "pending")[-1].get("auto")
    await b.handlers["agent_run_stop"]({"rid": run_b.rid})


# ------------------------------------------------------------------------------------------------ §15 faults

async def test_a_take_never_started_and_a_pause_while_notified(net, monkeypatch):
    """The two fault scenarios of §15: the device took a turn's messages and never said ``started`` (it restarted):
    the lease runs out and the messages are told again; and a delivery already notified when the owner pauses is
    held at take time, not run."""
    owner, a = net.owner, net.a
    t = await team(net)
    front = t.front["id"]
    db = net.gateway.projects.db
    run_a = live_run(a, "claude", t.session_a)
    monkeypatch.setattr(delivery, "RETELL_AFTER_S", 1.0)
    monkeypatch.setattr(delivery, "LEASE_S", 1.5)

    # a slow project turn keeps the chat busy; the next delivery is notified and waits on the device
    await owner.post(f"/{t.pid}/messages", {"body": "slow 慢慢做", "to": [f"m:{front}"]}, status=201)
    await run_events(a, run_a.rid, lambda ev: project_turns(ev) and ev[-1]["type"] != "status")
    lost = (await owner.post(f"/{t.pid}/messages", {"body": "被取走后丢了", "to": [f"m:{front}"]}, status=201))["message"]
    row = await until(lambda: next((d for d in db.member_deliveries(front, ("notified",))
                                    if d["message_id"] == lost["id"]), None), 20, "notified")
    # the device takes it and dies before started: here the test takes it in the device's name
    taken = await a.link.call("project_take", {"job_id": row["job_id"], "project_id": t.pid, "member_id": front,
                                               "rid": run_a.rid, "fresh": False, "snapshot_rev": None})
    assert taken["prompt"] and lost["id"] in taken["message_ids"]
    assert (await a.handlers["agent_run_stop"]({"rid": run_a.rid}))["ok"]
    # the lease runs out, the deliveries are queued and told again, and this time the turn runs
    replies = await replies_from(owner, t.pid, front, 2)
    assert replies[-1]["reply_to"] == lost["id"] and "被取走后丢了" in replies[-1]["body"]

    # paused while notified: held at take time
    await owner.post(f"/{t.pid}/messages", {"body": "slow 再慢一次", "to": [f"m:{front}"]}, status=201)
    await run_events(a, run_a.rid, lambda ev: len(project_turns(ev)) >= 3 and ev[-1]["type"] != "status")
    later = (await owner.post(f"/{t.pid}/messages", {"body": "暂停前已通知", "to": [f"m:{front}"]}, status=201))["message"]
    await until(lambda: any(d["message_id"] == later["id"] for d in db.member_deliveries(front, ("notified",))), 20)
    await owner.patch(f"/{t.pid}", {"state": "paused"}, status=200)
    assert (await a.handlers["agent_run_stop"]({"rid": run_a.rid}))["ok"]
    held = await receipts(owner, t.pid, later["id"], lambda m: recipient(m, front)["state"] == "held")
    assert held["deliveries"]["held"] == 1
    await owner.post(f"/{t.pid}/resume", {"deliver_held": True}, status=200)
    replies = await replies_from(owner, t.pid, front, 4)
    assert replies[-1]["reply_to"] == later["id"]
