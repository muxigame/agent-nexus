"""Images in tool results and diffs of the gateway's file tools (docs/agent-chat.md §4): live adapters, API runs
and history replay."""
from __future__ import annotations

import asyncio
import base64
import json
import types
from pathlib import Path

from fastmcp import Client, FastMCP
from mcp.types import ImageContent, TextContent

from agent_nexus.agents import adapters, registry, sessions
from agent_nexus.agents.api.loop import ApiAdapter

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * 64).decode()
BIG = "A" * (sessions.IMAGE_DATA_MAX + 4)
EDIT_ARGS = {"path": "/srv/app/a.py", "old_string": "x = 1\n", "new_string": "x = 2\n", "workspace_id": "ws-1"}
PATCH = ("diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
         "diff --git a/src/new.py b/src/new.py\n--- /dev/null\n+++ b/src/new.py\n@@ -0,0 +1 @@\n+y = 3\n")
OK = json.dumps({"status": "ok", "path": "/srv/app/a.py"})


def make(kind: str):
    return adapters.make(registry.builtin_definitions()[kind], adapters.AdapterOptions(binary="x", workdir="/w"))


def claude_call(adapter, tool_id: str, name: str, data: dict, content, *, error: bool = False) -> list[dict]:
    adapter.feed(json.dumps({"type": "assistant", "message": {"id": "m-" + tool_id, "content": [
        {"type": "tool_use", "id": tool_id, "name": name, "input": data}]}}))
    return adapter.feed(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": error}]}}))


def changes(events) -> list[dict]:
    return [e for e in events if e["type"] == "file_change"]


# --- live: Claude -----------------------------------------------------------------------------------------------

def test_claude_mcp_image_result_and_oversize_stub():
    adapter = make("claude")
    content = [{"type": "text", "text": "截图"},
               {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}},
               {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": BIG}}]
    events = claude_call(adapter, "t1", "mcp__agent-nexus__view_image", {"path": "/srv/a.png"}, content)
    tool = events[0]
    assert tool["output"] == "截图"
    assert tool["images"][0] == {"mime": "image/png", "data": PNG}
    assert tool["images"][1] == {"mime": "image/jpeg", "omitted": True, "bytes": len(BIG) * 3 // 4, "reason": "size"}
    many = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}] * 6
    assert len(claude_call(adapter, "t2", "mcp__x__shot", {}, many)[0]["images"]) == 4
    assert "images" not in claude_call(adapter, "t3", "Bash", {"command": "ls"}, "a\nb")[0]


def test_claude_gateway_edit_direct_and_through_tooluse():
    adapter = make("claude")
    events = claude_call(adapter, "e1", "mcp__agent-nexus__edit_file", EDIT_ARGS, OK)
    [change] = changes(events)
    assert change["path"] == "/srv/app/a.py" and change["kind"] == "edit" and change["remote"] is True
    assert change["device"] == "ws-1" and "-x = 1" in change["diff"] and "+x = 2" in change["diff"]
    via = {"tool": "edit_file", "arguments": {**EDIT_ARGS, "workspace_id": "ws-2"}}
    [change] = changes(claude_call(adapter, "e2", "mcp__agent-nexus__tooluse", via, OK))
    assert change["device"] == "ws-2" and "+x = 2" in change["diff"]
    # a failed call (is_error, or the device's error payload): no file_change
    assert changes(claude_call(adapter, "e3", "mcp__agent-nexus__edit_file", EDIT_ARGS, "boom", error=True)) == []
    failed = json.dumps({"status": "error", "error": "old_string was not found"})
    assert changes(claude_call(adapter, "e4", "mcp__agent-nexus__edit_file", EDIT_ARGS, failed)) == []
    # another server's edit_file with another shape, and a bare name: not ours
    assert changes(claude_call(adapter, "e5", "mcp__fs__edit_file", {"path": "/a", "edits": []}, OK)) == []


def test_claude_gateway_file_write_modes_and_patch():
    adapter = make("claude")
    write = {"path": "/srv/n.txt", "content": "one\ntwo\n", "mode": "overwrite", "workspace_id": "ws-1"}
    [change] = changes(claude_call(adapter, "w1", "mcp__agent-nexus__file_write", write, OK))
    assert change["kind"] == "add" and "+one" in change["diff"] and "+two" in change["diff"]
    [change] = changes(claude_call(adapter, "w2", "mcp__agent-nexus__file_write", {**write, "mode": "append"}, OK))
    assert change["kind"] == "edit"
    assert all(not line.startswith("-") or line.startswith("---") for line in change["diff"].splitlines())
    events = claude_call(adapter, "p1", "mcp__agent-nexus__patch_file", {"patch": PATCH, "workspace_id": "ws-1"}, OK)
    files = changes(events)
    assert [(c["path"], c["kind"]) for c in files] == [("src/a.py", "edit"), ("src/new.py", "add")]
    assert "+x = 2" in files[0]["diff"] and "y = 3" not in files[0]["diff"] and "+y = 3" in files[1]["diff"]
    dry = {"patch": PATCH, "dry_run": True}
    assert changes(claude_call(adapter, "p2", "mcp__agent-nexus__patch_file", dry, OK)) == []


# --- live: Codex / ACP ------------------------------------------------------------------------------------------

def codex_mcp(adapter, item_id: str, tool: str, arguments: dict, result=None, error=None, status="completed"):
    item = {"id": item_id, "type": "mcp_tool_call", "server": "agent-nexus", "tool": tool, "arguments": arguments,
            "status": status}
    if result is not None:
        item["result"] = result
    if error is not None:
        item["error"] = error
    return adapter.feed(json.dumps({"type": "item.completed", "item": item}))


def test_codex_mcp_tool_call_image_and_gateway_edit():
    adapter = make("codex")
    adapter.argv("hi")
    events = codex_mcp(adapter, "i1", "view_image", {"path": "/a.png"},
                       {"content": [{"type": "image", "data": PNG, "mimeType": "image/png"}]})
    assert events[0]["images"] == [{"mime": "image/png", "data": PNG}] and events[0]["output"] == ""
    events = codex_mcp(adapter, "i2", "edit_file", EDIT_ARGS, {"content": [{"type": "text", "text": OK}]})
    [change] = changes(events)
    assert change["path"] == "/srv/app/a.py" and change["device"] == "ws-1" and change["remote"] is True
    via = {"tool": "agent-nexus.file_write", "arguments": {"path": "/b", "content": "z\n", "mode": "create"}}
    [change] = changes(codex_mcp(adapter, "i3", "tooluse", via, {"content": [{"type": "text", "text": OK}]}))
    assert change["kind"] == "add" and change["path"] == "/b"
    assert changes(codex_mcp(adapter, "i4", "edit_file", EDIT_ARGS, error={"message": "denied"}, status="failed")) == []
    assert changes(codex_mcp(adapter, "i5", "edit_file", EDIT_ARGS,
                             {"content": [{"type": "text", "text": "bad"}], "isError": True})) == []


def test_acp_tool_content_image_and_gateway_edit():
    adapter = make("dsh")
    adapter.start()
    adapter.feed(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"agentCapabilities": {}}}))
    adapter.feed(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}))

    def update(body):
        return adapter.feed(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                                        "params": {"sessionId": "s1", "update": body}}))
    update({"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "mcp__agent-nexus__edit_file",
            "kind": "edit", "rawInput": EDIT_ARGS, "status": "in_progress"})
    events = update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "content": [
        {"type": "content", "content": {"type": "text", "text": OK}},
        {"type": "content", "content": {"type": "image", "data": PNG, "mimeType": "image/png"}}]})
    assert events[0]["images"] == [{"mime": "image/png", "data": PNG}]
    [change] = changes(events)
    assert change["device"] == "ws-1" and change["remote"] is True


# --- API runs -----------------------------------------------------------------------------------------------------

def fake_gateway() -> FastMCP:
    server = FastMCP("gw")

    @server.tool(annotations={"readOnlyHint": True})
    def view_image(path: str, workspace_id: str) -> list:
        return [TextContent(type="text", text="图"), ImageContent(type="image", data=PNG, mimeType="image/png")]

    @server.tool
    def edit_file(path: str, old_string: str, new_string: str, workspace_id: str) -> str:
        if old_string == "missing":
            raise ValueError("old_string was not found")
        return OK

    return server


def api_adapter(server):
    d = registry.AgentDef(kind="api:p/m", label="M", binaries=(), adapter="api")
    spec = {"provider": {"id": "p"}, "model": {"id": "m"}, "handle": "h-42", "gateway": object(), "mode": "gateway",
            "mcp_url": "http://localhost:1/mcp", "mcp_client": lambda url: Client(server)}
    adapter = ApiAdapter(d, adapters.AdapterOptions(binary="api", workdir="/w", permission="full", extra={"api": spec}))
    emitted: list[dict] = []
    adapter._runs = types.SimpleNamespace(_push_all=lambda run, events: emitted.extend(events))
    adapter._run = types.SimpleNamespace(closed=False, token="t")
    return adapter, emitted


def test_api_run_images_and_gateway_edit_diff():
    async def go():
        adapter, emitted = api_adapter(fake_gateway())
        await adapter._load_mcp()
        await adapter._call_tool({"id": "c1", "name": "view_image", "args": {"path": "/a.png"}})
        done = [e for e in emitted if e["type"] == "tool" and e["status"] == "ok"][-1]
        assert done["images"] == [{"mime": "image/png", "data": PNG}]
        args = {k: v for k, v in EDIT_ARGS.items() if k != "workspace_id"}
        await adapter._call_tool({"id": "c2", "name": "nx_edit_file", "args": args})
        [change] = changes(emitted)
        assert change["path"] == "/srv/app/a.py" and change["device"] == "h-42" and change["remote"] is True
        await adapter._call_tool({"id": "c3", "name": "nx_edit_file", "args": {**args, "old_string": "missing"}})
        assert len(changes(emitted)) == 1
    asyncio.run(go())


# --- history replay -------------------------------------------------------------------------------------------------

def read(tmp_path: Path, kind: str, records: list[dict]) -> list[dict]:
    path = tmp_path / f"{kind}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return sessions.read_session({"kind": kind, "id": "s1", "file": str(path)})


def claude_records(tool_id, name, data, content, error=False):
    return [{"type": "assistant", "timestamp": "2026-11-25T08:00:00Z", "message": {"id": "m" + tool_id, "content": [
        {"type": "tool_use", "id": tool_id, "name": name, "input": data}]}},
        {"type": "user", "timestamp": "2026-11-25T08:00:01Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": error}]}}]


def test_history_claude_images_and_gateway_edits(tmp_path):
    image = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]
    records = claude_records("a", "mcp__agent-nexus__view_image", {"path": "/x"}, image)
    records += claude_records("b", "mcp__agent-nexus__edit_file", EDIT_ARGS, OK)
    records += claude_records("c", "mcp__agent-nexus__tooluse",
                              {"tool": "patch_file", "arguments": {"patch": PATCH, "workspace_id": "ws-9"}}, OK)
    records += claude_records("d", "mcp__agent-nexus__edit_file", EDIT_ARGS, "失败", error=True)
    events = read(tmp_path, "claude", records)
    tools = {e["id"]: e for e in events if e["type"] == "tool"}
    assert tools["a"]["images"] == [{"mime": "image/png", "data": PNG}]
    found = [(c["path"], c["kind"], c.get("device")) for c in changes(events)]
    assert found == [("/srv/app/a.py", "edit", "ws-1"), ("src/a.py", "edit", "ws-9"), ("src/new.py", "add", "ws-9")]
    assert all(c["remote"] is True for c in changes(events))


def test_history_codex_mcp_image_view_image_and_gateway_edit(tmp_path):
    def item(payload, kind="response_item"):
        return {"type": kind, "timestamp": "2026-11-25T08:00:00Z", "payload": payload}
    records = [
        item({"type": "function_call", "name": "mcp__agent-nexus__view_image", "call_id": "v1",
              "arguments": json.dumps({"path": "/a.png"})}),
        item({"type": "function_call_output", "call_id": "v1", "output": json.dumps(
            {"content": [{"type": "text", "text": "图"}, {"type": "image", "data": PNG, "mimeType": "image/png"}]})}),
        item({"type": "function_call", "name": "view_image", "call_id": "v2", "arguments": '{"path": "/b.png"}'}),
        item({"type": "function_call_output", "call_id": "v2", "output": "attached"}),
        item({"type": "message", "role": "user", "content": [
            {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"}]}),
        item({"type": "function_call", "name": "agent-nexus__file_write", "call_id": "w1", "arguments": json.dumps(
            {"path": "/srv/log.txt", "content": "more\n", "mode": "append", "workspace_id": "ws-3"})}),
        item({"type": "function_call_output", "call_id": "w1", "output": OK}),
        item({"type": "function_call", "name": "mcp__agent-nexus__edit_file", "call_id": "f1",
              "arguments": json.dumps(EDIT_ARGS)}),
        item({"type": "function_call_output", "call_id": "f1", "output": json.dumps({"status": "error"})}),
    ]
    events = read(tmp_path, "codex", records)
    tools = {e["id"]: e for e in events if e["type"] == "tool"}
    assert tools["v1"]["images"] == [{"mime": "image/png", "data": PNG}]
    assert tools["v2"]["images"] == [{"mime": "image/png", "data": PNG}]
    [change] = changes(events)
    assert change == {**change, "path": "/srv/log.txt", "kind": "edit", "device": "ws-3", "remote": True}


def test_history_keeps_only_the_newest_images(tmp_path):
    image = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]
    records = []
    for index in range(sessions.HISTORY_IMAGES_MAX + 5):
        records += claude_records(f"t{index}", "mcp__x__shot", {}, image)
    records += claude_records("big", "mcp__x__shot", {},
                              [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": BIG}}])
    events = read(tmp_path, "claude", records)
    images = [img for e in events if e["type"] == "tool" for img in e.get("images", [])]
    assert sum(1 for img in images if "data" in img) == sessions.HISTORY_IMAGES_MAX
    assert all(img.get("omitted") for img in images[:5]) and "data" in images[-2]
    assert images[-1] == {"mime": "image/png", "omitted": True, "bytes": len(BIG) * 3 // 4, "reason": "size"}


def test_history_images_byte_budget():
    big = "A" * 1_400_000
    events = [{"type": "tool", "id": f"t{i}", "images": [{"mime": "image/png", "data": big} for _ in range(4)]}
              for i in range(10)]
    sessions._cap_history_images(events)
    kept = [img for e in events for img in e["images"] if "data" in img]
    assert len(kept) * len(big) <= sessions.HISTORY_IMAGES_CHARS and len(kept) == 8
    assert "data" in events[-1]["images"][0]  # the newest keep their data
    assert events[0]["images"][0] == {"mime": "image/png", "omitted": True, "bytes": 1_050_000, "reason": "history"}
    assert len(json.dumps(events)) < 32 * 1024 * 1024


def test_image_entry_url_safe_base64_and_stub_reasons():
    raw = bytes(range(250, 256)) * 3
    url_safe = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    assert "-" in url_safe or "_" in url_safe
    assert sessions.image_entry("image/png", url_safe) == {"mime": "image/png", "data": base64.b64encode(raw).decode()}
    assert sessions.image_entry("image/svg+xml", PNG)["reason"] == "type"
    assert sessions.image_entry("image/png", "not base64!")["reason"] == "invalid"
    assert sessions.image_entry("image/png", BIG)["reason"] == "size"


def test_map_handle_devices():
    events = [{"type": "file_change", "path": "/a", "remote": True, "device": "f" * 32},
              {"type": "file_change", "path": "/b", "remote": True, "device": "other"},
              {"type": "file_change", "path": "/c", "device": "f" * 32}]
    sessions.map_handle_devices(events, [{"handle": "f" * 32, "device": "gw-pc", "name": "工作站"}])
    assert events[0] == {"type": "file_change", "path": "/a", "remote": True, "device": "gw-pc",
                         "device_name": "工作站", "workspace_id": "f" * 32}
    assert events[1]["device"] == "other" and events[2]["device"] == "f" * 32


def test_session_meta_keeps_run_handles(tmp_path):
    meta = sessions.SessionMeta(tmp_path / "root")
    for index in range(10):
        meta.set("claude", "s1", handle={"handle": f"h{index}", "device": "gw-pc", "name": "工作站"})
    meta.set("claude", "s1", handle=None)
    handles = meta.get("claude", "s1")["handles"]
    assert len(handles) == 8 and handles[-1] == {"handle": "h9", "device": "gw-pc", "name": "工作站"}


def test_api_store_history_caps_images(tmp_path):
    from agent_nexus.agents.api.store import SessionStore
    store = SessionStore(tmp_path)
    image = {"mime": "image/png", "data": PNG}
    records = [{"type": "event", "event": {"type": "tool", "id": f"c{i}", "name": "view_image", "status": "ok",
                                           "images": [image]}} for i in range(sessions.HISTORY_IMAGES_MAX + 3)]
    store.append("s1", records, meta={"kind": "api:p/m", "label": "M"})
    events = store.read_events("s1")
    images = [img for e in events if e["type"] == "tool" for img in e["images"]]
    assert sum(1 for img in images if "data" in img) == sessions.HISTORY_IMAGES_MAX
    assert images[0]["omitted"] is True and images[0]["reason"] == "history"


def test_acp_gemini_titled_gateway_edit():
    adapter = make("dsh")
    adapter.start()
    adapter.feed(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"agentCapabilities": {}}}))
    adapter.feed(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}))

    def update(body):
        return adapter.feed(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                                        "params": {"sessionId": "s1", "update": body}}))
    update({"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "edit_file (agent-nexus MCP Server)",
            "kind": "edit", "rawInput": EDIT_ARGS, "status": "in_progress"})
    events = update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed",
                     "content": [{"type": "content", "content": {"type": "text", "text": OK}}]})
    [change] = changes(events)
    assert change["path"] == "/srv/app/a.py" and change["device"] == "ws-1"
    # a bare name without the MCP suffix and without a workspace_id is not taken for the gateway's tool
    plain = {k: v for k, v in EDIT_ARGS.items() if k != "workspace_id"}
    update({"sessionUpdate": "tool_call", "toolCallId": "c2", "title": "edit_file", "kind": "edit",
            "rawInput": plain, "status": "in_progress"})
    events = update({"sessionUpdate": "tool_call_update", "toolCallId": "c2", "status": "completed",
                     "content": [{"type": "content", "content": {"type": "text", "text": OK}}]})
    assert changes(events) == []


def test_api_run_send_file_through_gateway():
    calls: list[tuple[str, dict]] = []

    async def gateway(op, args):
        calls.append((op, args))
        return {"message_id": "m1", "message": "Sent shot.png (1.0 KB) as a file card."}

    async def go():
        d = registry.AgentDef(kind="api:p/m", label="M", binaries=(), adapter="api")
        spec = {"provider": {"id": "p"}, "model": {"id": "m"}, "handle": "h-42", "gateway": gateway}
        adapter = ApiAdapter(d, adapters.AdapterOptions(binary="api", workdir="/w", permission="full",
                                                        extra={"api": spec}))
        emitted: list[dict] = []
        adapter._runs = types.SimpleNamespace(_push_all=lambda run, events: emitted.extend(events))
        adapter._run = types.SimpleNamespace(closed=False, token="t", workdir="/w")
        assert "send_file" in [s["name"] for s in adapter._offered()]
        await adapter._call_tool({"id": "c1", "name": "send_file", "args": {"path": "out/shot.png", "caption": "图"}})
        assert calls[0][0] == "agent_send_file"
        assert calls[0][1]["workspace_id"] == "h-42" and calls[0][1]["to"] == "me"
        assert calls[0][1]["path"].replace("\\", "/") == "/w/out/shot.png"
        done = [e for e in emitted if e["type"] == "tool"][-1]
        assert done["status"] == "ok" and "file card" in done["output"]
    asyncio.run(go())
