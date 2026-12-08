"""The project members' agent tools (docs/projects.md §4.3): ``project_send`` / ``project_read`` /
``project_doc_write`` on the gateway MCP, their contract (``schemas/project-tools.v1.json``), the caller known by its
run handle (never by its address), and the same tools of API model runs (``hub_call agent_project_*`` and
``agents/api/tools.py``).

In process: a real :class:`Gateway` on a temporary gateway.sqlite3 with two fake connected devices; members are rows
whose ``handle`` is a console run handle from :meth:`Gateway.agent_handle`. Devices are never called (the service's
router is a null one), so this tests the tools and the identity checks, not delivery (tests/test_projects_delivery.py).
"""
from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest
from fastmcp import Client

from agent_nexus import gateway as gateway_mod
from agent_nexus import project_tools
from agent_nexus.agents import adapters, registry
from agent_nexus.agents.api import tools as api_tools
from agent_nexus.agents.api.loop import ApiAdapter
from agent_nexus.federation import Hub, Peer
from agent_nexus.gateway import HIDDEN_GATEWAY_TOOLS, Gateway
from agent_nexus.projects.service import NullRouter
from agent_nexus.store import GatewayStore
from agent_nexus.tool_language import english_metadata

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "schemas" / "project-tools.v1.json").read_text(encoding="utf-8"))
WIRE = json.loads((ROOT / "schemas" / "project-wire.v1.json").read_text(encoding="utf-8"))
LAPTOP, DESKTOP = "dev-laptop", "dev-desktop"
WEB, API = "/home/user/web", "/srv/api"


class FakeDevice(Peer):
    """A connected device with one workdir; never actually called (the router is a null one)."""

    def __init__(self, agent_id: str, path: str):
        super().__init__(agent_id, None, {"workspaces": {"default": {"mcp": "device", "path": path}},
                                          "mcps": {"device": {"description": "device", "tools": []}}})

    async def call(self, method, params):  # pragma: no cover - the null router never calls devices
        raise AssertionError(f"unexpected device call {method}")


class World:
    """A gateway, project 星图 with members 前端 (laptop) and 后端 (desktop), each holding a console run handle."""

    def __init__(self, tmp_path: Path):
        hub = Hub()
        for agent_id, path in ((LAPTOP, WEB), (DESKTOP, API)):
            hub.peers[agent_id] = FakeDevice(agent_id, path)
        self.store = GatewayStore(tmp_path / "gateway.sqlite3")
        for agent_id, host in ((LAPTOP, "笔记本"), (DESKTOP, "台式机")):
            self.store.device_connected(agent_id, hostname=host, features=[], device=None)
        self.gateway = Gateway(hub, self.store)
        self.gateway.projects.router = NullRouter()
        self.service = self.gateway.projects
        self.project = asyncio.run(self.service.call("create", {"name": "星图"}))
        self.pid = self.project["id"]
        asyncio.run(self.service.call("dir_add", {"project_id": self.pid, "device_id": LAPTOP, "path": WEB,
                                                  "description": "前端代码"}))
        self.front, self.front_handle = self.member("前端", LAPTOP, WEB, "claude")
        self.back, self.back_handle = self.member("后端", DESKTOP, API, "codex")

    def handle(self, device: str, workdir: str, kind: str) -> str:
        return self.gateway.agent_handle({"device_id": device, "workdir": workdir, "kind": kind},
                                         caller=device)["workspace_id"]

    def member(self, name: str, device: str, workdir: str, kind: str) -> tuple[dict, str]:
        handle = self.handle(device, workdir, kind)
        row = self.service.db.insert_member(self.pid, name=name, prompt="", device_id=device, kind=kind,
                                            session_id=f"s-{name}", workdir=workdir)
        row = self.service.db.update_member(row["id"], handle=handle, access="full")
        return row, handle


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    yield made
    made.store.close()


def caller(monkeypatch, device: str | None) -> None:
    monkeypatch.setattr(gateway_mod, "caller_device", lambda: device)


async def call(client: Client, tool: str, args: dict):
    return await client.call_tool(tool, args, raise_on_error=False)


def refusal(result) -> tuple[str, dict]:
    """``(code, extra)`` of a refused call: text ``code: message`` and an optional JSON line."""
    assert result.is_error, result
    text = result.content[0].text
    head, _, rest = text.partition("\n")
    return head.split(":", 1)[0], json.loads(rest) if rest else {}


# -- the contract ---------------------------------------------------------------------------------------------------
def test_contract_matches_the_live_tools_and_the_api_specs():
    """schemas/project-tools.v1.json is the contract (only optional properties may be added): the gateway's live
    tools have exactly its inputs, its titles in English (tool-metadata.en.json) and its annotations; API model runs
    get the same tools without workspace_id (the loop fills in the run's handle)."""
    async def live():
        async with Client(Gateway(Hub()).build()) as client:
            return {tool.name: tool for tool in await client.list_tools()}
    tools = asyncio.run(live())
    assert set(CONTRACT["tools"]) == set(project_tools.PROJECT_TOOL_NAMES) == set(api_tools.PROJECT_TOOLS)
    assert set(WIRE["x-anx-delegated-ops"]["ops"].values()) == set(CONTRACT["tools"])
    assert {op: tool for op, tool in WIRE["x-anx-delegated-ops"]["ops"].items()} == \
        {op: tool for tool, op in api_tools.PROJECT_HUB_OPS.items()}
    assert dict(gateway_mod.PROJECT_TOOL_OPS) == {api_tools.PROJECT_HUB_OPS[tool]: op
                                                 for tool, op in project_tools.MEMBER_OPS.items()}
    api = {spec["name"]: spec for spec in api_tools.specs("ask", gateway=True)}
    for name, entry in CONTRACT["tools"].items():
        schema = tools[name].input_schema
        assert "workspace_id" in entry["inputSchema"]["required"], name
        assert set(schema.get("required") or []) == set(entry["inputSchema"]["required"]), name
        assert set(entry["inputSchema"]["properties"]) <= set(schema["properties"]), name
        for prop, spec in entry["inputSchema"]["properties"].items():
            assert schema["properties"][prop] == spec, (name, prop)
        assert tools[name].title == english_metadata({"title": entry["title"]})["title"] != entry["title"]
        assert tools[name].annotations.model_dump(by_alias=True, exclude_none=True) == entry["annotations"], name
        assert entry["result"], name
        params = api[name]["parameters"]
        assert set(params["properties"]) == set(entry["inputSchema"]["properties"]) - {"workspace_id"}, name
        assert set(params["required"]) == set(entry["inputSchema"]["required"]) - {"workspace_id"}, name
    assert tools["project_read"].annotations.read_only_hint is True
    assert tools["project_send"].annotations.destructive_hint is False


def test_tool_counts_hidden_doc_tool_and_english_titles():
    """Full mode lists all three; compact keeps project_doc_write behind toolsearch (tests/test_tool_listing.py
    checks the sizes); the titles are translated and the descriptions name what matters."""
    async def listing(mode: str) -> dict:
        async with Client(Gateway(Hub(), tool_listing=mode).build()) as client:
            return {tool.name: tool for tool in await client.list_tools()}
    full, compact = asyncio.run(listing("full")), asyncio.run(listing("compact"))
    assert set(project_tools.PROJECT_TOOL_NAMES) <= set(full)
    assert {"project_send", "project_read"} <= set(compact) and "project_doc_write" not in compact
    assert "project_doc_write" in HIDDEN_GATEWAY_TOOLS
    assert full["project_send"].title == "Send a project message"
    assert "real turn" in full["project_send"].description and "mail_send" in full["project_send"].description
    assert "base_rev" in full["project_doc_write"].description


def test_disabled_mailbox_has_no_project_tools():
    async def listing():
        async with Client(Gateway(Hub(), mailbox={"enabled": False}).build()) as client:
            return {tool.name for tool in await client.list_tools()}
    assert not set(project_tools.PROJECT_TOOL_NAMES) & asyncio.run(listing())


# -- the tools ------------------------------------------------------------------------------------------------------
async def test_send_read_and_write_as_a_member(world, monkeypatch):
    caller(monkeypatch, LAPTOP)
    async with Client(world.gateway.build()) as client:
        sent = (await client.call_tool("project_send", {"workspace_id": world.front_handle, "to": ["@后端", "owner"],
                                                        "body": "新字段是 token，请看接口约定"})).data
        assert sent["queued"] == ["后端"] and sent["hop"] == 1 and sent["owner"] is True
        message = world.service.db.message(sent["message_id"])
        assert message["sender"] == "m:" + world.front["id"] and set(message["to"]) == {"m:" + world.back["id"], "owner"}

        info = (await client.call_tool("project_read", {"workspace_id": world.front_handle, "what": "info"})).data
        assert info["you"]["name"] == "前端" and info["project"]["name"] == "星图"
        assert [item["name"] for item in info["members"]] == ["后端"]
        assert info["dirs"][0]["path"] == WEB and any(doc["slug"] == "memory" for doc in info["docs"])

        caller(monkeypatch, DESKTOP)
        read = (await client.call_tool("project_read", {"workspace_id": world.back_handle, "what": "messages"})).data
        assert "── #" in read["text"] and "来自 @前端" in read["text"] and "│ 新字段是 token" in read["text"]

        created = (await client.call_tool("project_doc_write", {
            "workspace_id": world.back_handle, "doc": "api", "op": "replace", "title": "接口约定",
            "content": "<h2>认证</h2><p>OAuth</p><script>alert(1)</script><h2>错误码</h2><p>E1</p>"})).data
        assert created["rev"] == 1 and created["warnings"]
        sections = [item["id"] for item in created["sections"]]
        doc = (await client.call_tool("project_read", {"workspace_id": world.back_handle, "what": "doc",
                                                       "doc": "api", "section": sections[0]})).data
        assert doc["rev"] == 1 and "OAuth" in doc["text"] and "script" not in doc["text"]
        found = (await client.call_tool("project_read", {"workspace_id": world.back_handle, "what": "search",
                                                         "query": "token"})).data
        assert any(hit["ref"] == "msg:" + sent["message_id"] for hit in found["hits"])

        # section merge, then a stale whole-document write: conflict with the current rev and sections
        caller(monkeypatch, LAPTOP)
        merged = (await client.call_tool("project_doc_write", {
            "workspace_id": world.front_handle, "doc": "api", "op": "replace_section", "section": sections[1],
            "content": "<h2>错误码</h2><p>E2</p>", "base_rev": 1, "note": "错误码"})).data
        assert merged["rev"] == 2
        stale = await call(client, "project_doc_write", {"workspace_id": world.front_handle, "doc": "api",
                                                         "op": "replace", "content": "<p>x</p>", "base_rev": 1})
        code, extra = refusal(stale)
        assert code == "conflict" and extra["rev"] == 2 and extra["sections"]

        # the project memory: only the owner and the secretary
        memory = await call(client, "project_doc_write", {"workspace_id": world.front_handle, "doc": "memory",
                                                          "op": "replace", "content": "# x", "base_rev": 1})
        code, _ = refusal(memory)
        assert code == "forbidden" and "秘书" in memory.content[0].text


async def test_send_refusals_carry_their_code_and_retry_after(world, monkeypatch):
    caller(monkeypatch, LAPTOP)
    async with Client(world.gateway.build()) as client:
        unknown = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["测试"], "body": "hi"})
        code, _ = refusal(unknown)
        assert code == "unknown_member" and "后端" in unknown.content[0].text
        for index in range(20):
            await client.call_tool("project_send", {"workspace_id": world.front_handle, "to": ["owner"],
                                                    "body": f"进展 {index}"})
        limited = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["owner"],
                                                      "body": "再一条"})
        code, extra = refusal(limited)
        assert code == "rate_limited" and extra["retry_after"] >= 1


async def test_attachments_names_relative_paths_and_the_project_range(world, monkeypatch):
    caller(monkeypatch, LAPTOP)
    async with Client(world.gateway.build()) as client:
        # a display name for the device, a path relative to the member's own workdir
        sent = (await client.call_tool("project_send", {
            "workspace_id": world.front_handle, "to": ["后端"], "body": "截图",
            "attachments": [{"device_id": "笔记本", "path": "shots/login.png"}]})).data
        attachment = world.service.db.message(sent["message_id"])["meta"]["attachments"][0]
        assert attachment == {"type": "file", "device_id": LAPTOP, "path": WEB + "/shots/login.png",
                              "name": "login.png", "mime": "image/png"}
        outside = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["后端"], "body": "x",
                                                      "attachments": [{"device_id": LAPTOP, "path": "/etc/passwd"}]})
        assert refusal(outside)[0] == "attachment_outside_project"
        escape = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["后端"], "body": "x",
                                                     "attachments": [{"device_id": LAPTOP, "path": "../../etc/passwd"}]})
        assert refusal(escape)[0] == "attachment_outside_project"
        # a relative path on another device than the member's: no workdir to resolve it against
        other = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["后端"], "body": "x",
                                                    "attachments": [{"device_id": DESKTOP, "path": "a.txt"}]})
        assert refusal(other)[0] == "bad_request"
        # the desktop has no project dir: even the back end's own workdir is only its own
        caller(monkeypatch, DESKTOP)
        own = (await client.call_tool("project_send", {
            "workspace_id": world.back_handle, "to": ["前端"], "body": "日志",
            "attachments": [{"device_id": DESKTOP, "path": API + "/logs/err.log"}]})).data
        assert own["queued"] == ["前端"]
        foreign = await call(client, "project_send", {"workspace_id": world.back_handle, "to": ["前端"], "body": "x",
                                                      "attachments": [{"device_id": LAPTOP, "path": "/home/user/x"}]})
        assert refusal(foreign)[0] == "attachment_outside_project"


# -- who the caller is: its handle -------------------------------------------------------------------------------
async def test_not_member_for_missing_foreign_and_stale_handles(world, monkeypatch):
    caller(monkeypatch, LAPTOP)
    outsider = world.handle(LAPTOP, WEB, "codex")  # a console run on the same device, not in the project
    plain = world.gateway.store
    plain.put_handle("plain-handle", LAPTOP, "default", meta={"kind": "claude"})  # a use_device handle
    async with Client(world.gateway.build()) as client:
        missing = await call(client, "project_read", {"what": "info"})
        assert missing.is_error and "workspace_id" in missing.content[0].text
        for handle in ("", "no-such-handle", outsider, "plain-handle"):
            result = await call(client, "project_read", {"workspace_id": handle, "what": "info"})
            assert refusal(result)[0] == "not_member", handle
        # a member's handle presented by another device than the one it points at (or asked for it)
        caller(monkeypatch, DESKTOP)
        stolen = await call(client, "project_send", {"workspace_id": world.front_handle, "to": ["后端"], "body": "x"})
        assert refusal(stolen)[0] == "not_member"
        # the owner's MCP (no calling device) may act with a member's handle
        caller(monkeypatch, None)
        assert (await client.call_tool("project_read", {"workspace_id": world.front_handle, "what": "info"})).data
        # an expired handle, and a member who left
        caller(monkeypatch, LAPTOP)
        plain.expire_handle(world.front_handle)
        expired = await call(client, "project_read", {"workspace_id": world.front_handle, "what": "info"})
        assert refusal(expired)[0] == "not_member"
        caller(monkeypatch, DESKTOP)
        world.service.db.update_member(world.back["id"], state="left")
        left = await call(client, "project_read", {"workspace_id": world.back_handle, "what": "info"})
        assert refusal(left)[0] == "not_member"
    assert not world.service.db.messages(world.pid, kinds=("message",))


async def test_the_address_plays_no_part(world, monkeypatch):
    """Another session took the member's address over (mail's displacement): mail tools refuse the old handle, the
    project tools still know the member by its handle -- and the session holding the address now is no member."""
    caller(monkeypatch, LAPTOP)
    taker = world.handle(LAPTOP, WEB, "claude")
    monkeypatch.setattr(world.gateway.mailbox, "displaced",
                        lambda handle: "someone" if handle == world.front_handle else None)
    async with Client(world.gateway.build()) as client:
        mail = await call(client, "mail_inbox", {"workspace_id": world.front_handle})
        assert mail.is_error and "no longer holds" in mail.content[0].text
        sent = (await client.call_tool("project_send", {"workspace_id": world.front_handle, "to": ["后端"],
                                                        "body": "我还在"})).data
        assert sent["queued"] == ["后端"]
        taken = await call(client, "project_send", {"workspace_id": taker, "to": ["后端"], "body": "冒充"})
        assert refusal(taken)[0] == "not_member"


# -- API model runs: hub_call agent_project_* ------------------------------------------------------------------
async def test_hub_call_versions_check_the_handle_and_the_calling_device(world):
    laptop, desktop = world.gateway.hub.peers[LAPTOP], world.gateway.hub.peers[DESKTOP]

    async def hub(peer, op, args):
        return await world.gateway.hub_call(peer, {"op": op, "args": args})

    sent = await hub(laptop, "agent_project_send", {"workspace_id": world.front_handle, "to": ["后端"], "body": "hi"})
    assert sent["queued"] == ["后端"]
    read = await hub(laptop, "agent_project_read", {"workspace_id": world.front_handle, "what": "messages"})
    assert "│ hi" in read["text"]
    wrote = await hub(laptop, "agent_project_doc_write", {"workspace_id": world.front_handle, "doc": "notes",
                                                          "op": "replace", "title": "笔记", "format": "md",
                                                          "content": "## 一\n内容"})
    assert wrote["rev"] == 1
    for peer, args in ((desktop, {"workspace_id": world.front_handle}), (laptop, {}),
                       (laptop, {"workspace_id": "nope"})):
        refused = await hub(peer, "agent_project_read", {**args, "what": "info"})
        assert refused["code"] == "not_member" and refused["error"]


def test_api_specs_and_approvals():
    offered = {spec["name"] for spec in api_tools.specs("ask", gateway=True)}
    assert set(api_tools.PROJECT_TOOLS) <= offered
    assert not set(api_tools.PROJECT_TOOLS) & {spec["name"] for spec in api_tools.specs("ask")}
    assert not set(api_tools.PROJECT_TOOLS) & {spec["name"] for spec in api_tools.specs("readonly", gateway=True)}
    assert not api_tools.needs_approval("project_read", "ask")
    assert api_tools.needs_approval("project_send", "ask") and api_tools.needs_approval("project_doc_write", "ask")
    assert not api_tools.needs_approval("project_send", "edits") and not api_tools.needs_approval("project_send", "full")


def api_adapter(gateway_fn, handle: str = "h-7") -> ApiAdapter:
    d = registry.AgentDef(kind="api:p/m", label="M", binaries=(), adapter="api")
    spec = {"provider": {"id": "p"}, "model": {"id": "m"}, "handle": handle, "gateway": gateway_fn}
    adapter = ApiAdapter(d, adapters.AdapterOptions(binary="api", workdir="/w", permission="full",
                                                    extra={"api": spec}))
    adapter._runs = types.SimpleNamespace(_push_all=lambda run, events: None)
    adapter._run = types.SimpleNamespace(closed=False, token="t", workdir="/w")
    return adapter


async def test_api_run_project_tools_through_the_loop():
    calls: list[tuple[str, dict]] = []
    answers = {
        "agent_project_send": {"message_id": "01J", "queued": ["后端"], "hop": 2, "owner": True,
                               "skipped": [{"name": "测试", "reason": "rate_limit", "text": "对方收到的消息过多（限流）"}]},
        "agent_project_read": {"doc": "api", "title": "接口约定", "rev": 3, "format": "html",
                               "sections": [{"id": "s-auth", "title": "认证"}], "text": "<p>OAuth</p>"},
        "agent_project_doc_write": {"error": "base_rev 2 is stale", "code": "conflict", "rev": 4,
                                    "content": "<p>new</p>"},
    }

    async def gateway_fn(op, args):
        calls.append((op, args))
        return answers[op]

    adapter = api_adapter(gateway_fn)
    sent = await adapter._gateway_tool("project_send", {"to": ["后端", "owner"], "body": "改好了", "bogus": 1,
                                                        "reply_to": None})
    assert not sent.error and "#01J" in sent.output and "@后端" in sent.output and "主人" in sent.output
    assert "@测试（对方收到的消息过多（限流））" in sent.output
    assert calls[-1] == ("agent_project_send", {"to": ["后端", "owner"], "body": "改好了", "workspace_id": "h-7"})
    read = await adapter._gateway_tool("project_read", {"what": "doc", "doc": "api"})
    assert not read.error and read.output.startswith("文档 api「接口约定」rev 3") and "s-auth「认证」" in read.output
    wrote = await adapter._gateway_tool("project_doc_write", {"doc": "api", "op": "replace", "content": "x",
                                                              "base_rev": 2})
    assert wrote.error and wrote.output.startswith("conflict: base_rev 2 is stale")
    assert json.loads(wrote.output.split("\n", 1)[1]) == {"rev": 4, "content": "<p>new</p>"}

    async def unreachable(op, args):
        return None

    offline = await api_adapter(unreachable)._gateway_tool("project_read", {"what": "info"})
    assert offline.error and "网关" in offline.output
    no_gateway = await api_tools.project_tool(None, "", "project_read", {"what": "info"})
    assert no_gateway.error


def test_api_result_texts():
    messages = api_tools.project_text("project_read", {"what": "messages", "limit": 2},
                                      {"messages": [{"id": "a"}, {"id": "b"}], "text": "── #a ──\n│ x", "before": "a"})
    assert messages.startswith("── #a ──") and 'before="a"' in messages
    wrote = api_tools.project_text("project_doc_write", {"doc": "api"},
                                   {"rev": 5, "sections": [{"id": "s-auth"}], "warnings": ["删去了 <script>"]})
    assert "rev 5" in wrote and "s-auth" in wrote and "删去了 <script>" in wrote
    info = api_tools.project_text("project_read", {"what": "info"}, {"project": {"name": "星图"}})
    assert json.loads(info)["project"]["name"] == "星图"
