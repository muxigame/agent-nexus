"""send_file (design §8.5): a file on a device reaches the owner as a kind ``file`` message.

End to end over real WebSockets and the MCP endpoint, like test_mailbox_m6: the device is an in-process
FastMCP server whose ``file_stat`` answers from a table, so no real file system is involved.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastmcp import Client

from test_compat_matrix import AGENT_ID
from test_gateway_m4 import mcp_client, running_gateway
from test_mailbox_m6 import api, eventually, start, strict_device, use

FILES = {
    "shot.png": {"status": "ok", "path": "/home/user/project/shot.png", "exists": True, "type": "file",
                 "size": 123456, "modified": "2026-12-01T00:00:00Z", "readonly": False},
    "/home/user/project/report.md": {"status": "ok", "path": "/home/user/project/report.md", "exists": True,
                                     "type": "file", "size": 42, "modified": "2026-12-01T00:00:00Z",
                                     "readonly": False},
    "build": {"status": "ok", "path": "/home/user/project/build", "exists": True, "type": "dir", "size": 4096,
              "modified": "2026-12-01T00:00:00Z", "readonly": False},
}


def file_device(machine: str, calls: list):
    server = strict_device(machine)

    @server.tool
    async def file_stat(path: str) -> dict:
        calls.append(path)
        return FILES.get(path) or {"status": "ok", "path": f"/home/user/project/{path}", "exists": False}

    return server


async def test_send_file_mails_the_owner_a_file_card(tmp_path, monkeypatch):
    from agent_nexus.toast import FakeToaster
    toaster, calls = FakeToaster(), []
    async with running_gateway(tmp_path, monkeypatch) as (app, port, agents, _):
        await start(tmp_path, port, agents, toaster=toaster, transport=file_device(AGENT_ID, calls))
        async with mcp_client(port) as client, api(port) as http:
            handle, _ = await use(client, "alpha")
            sent = (await client.call_tool("send_file", {"workspace_id": handle, "path": "shot.png",
                                                         "caption": "登录页截图"})).data
            assert calls == ["shot.png"]
            attachment = {"type": "file", "device_id": AGENT_ID, "path": "/home/user/project/shot.png",
                          "name": "shot.png", "size": 123456, "mime": "image/png"}
            assert sent["file"] == attachment
            assert [d["to"] for d in sent["deliveries"]] == ["me"] and "downloads it" in sent["message"]
            # the owner's toast: "<from> 发来文件 <name>"
            assert await eventually(lambda: toaster.shown)
            assert toaster.shown[0]["title"].endswith("发来文件 shot.png")
            assert toaster.shown[0]["body"] == "登录页截图"
            # inbox listing, thread view and the chat's conversation view carry it with its attachment
            threads = (await http.get("/api/inbox/threads")).json()
            assert threads["threads"][0]["subject"] == "文件：shot.png"
            thread = (await http.get(f"/api/inbox/threads/{sent['thread_id']}")).json()
            assert thread["messages"][0]["kind"] == "file" and thread["messages"][0]["attachments"] == [attachment]
            conversation = (await http.get("/api/inbox/conversation", params={"address": f"alpha@{AGENT_ID}"})).json()
            message = conversation["messages"][-1]
            assert message["kind"] == "file" and message["direction"] == "in"
            assert message["body"] == "登录页截图" and message["attachments"] == [attachment]
            # an absolute path; a Markdown report gets its type even where mimetypes does not know .md
            report = (await client.call_tool("send_file", {"workspace_id": handle,
                                                           "path": "/home/user/project/report.md"})).data
            assert report["file"]["mime"] == "text/markdown" and report["file"]["name"] == "report.md"


async def test_send_file_refuses_directories_missing_files_and_offline_devices(tmp_path, monkeypatch):
    calls = []
    async with running_gateway(tmp_path, monkeypatch) as (app, port, agents, _):
        await start(tmp_path, port, agents, transport=file_device(AGENT_ID, calls))
        async with mcp_client(port) as client, api(port) as http:
            handle, _ = await use(client, "alpha")
            folder = await client.call_tool_mcp("send_file", {"workspace_id": handle, "path": "build"})
            assert folder.is_error and "is a directory" in folder.content[0].text
            missing = await client.call_tool_mcp("send_file", {"workspace_id": handle, "path": "gone.txt"})
            assert missing.is_error and "no such file" in missing.content[0].text
            assert (await http.get("/api/inbox/threads")).json()["threads"] == []
            agents[0].cancel()
            await asyncio.gather(agents[0], return_exceptions=True)
            assert await eventually(lambda: AGENT_ID not in app.state.hub.peers)
            calls.clear()
            offline = await client.call_tool_mcp("send_file", {"workspace_id": handle, "path": "shot.png"})
            assert offline.is_error and "offline" in offline.content[0].text and calls == []


def test_send_file_schema_is_published():
    from agent_nexus.federation import Hub
    from agent_nexus.gateway import Gateway
    published = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "mail-tools.v1.json")
                           .read_text(encoding="utf-8"))["tools"]["send_file"]

    async def live():
        async with Client(Gateway(Hub()).build()) as client:
            return {tool.name: tool for tool in await client.list_tools()}
    tool = asyncio.run(live())["send_file"]
    assert tool.input_schema == published["inputSchema"] and tool.title == published["title"]
    assert tool.annotations.read_only_hint is False and tool.annotations.destructive_hint is False


def test_file_mime_and_sizes():
    from agent_nexus.mail_tools import file_mime, human_size
    assert file_mime("a.PNG") == "image/png" and file_mime("notes.md") == "text/markdown"
    assert file_mime("blob") == "application/octet-stream" and file_mime("x.pdf") == "application/pdf"
    assert human_size(12) == "12 B" and human_size(2048) == "2.0 KB" and human_size(3 * 1024 ** 3) == "3.0 GB"
