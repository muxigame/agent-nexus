"""Real OAuth/MCP ingress with a test-only authenticated device wire fixture.

Directory canonicalization/identity and actual file open enforcement are covered by the
manager/device tests; the fixture here verifies the gateway never fabricates those decisions.
"""
from __future__ import annotations

import hashlib
import ntpath
from contextlib import contextmanager
from threading import Thread
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from test_console_m16 import ORIGIN, oauth_config
from test_gateway_device_mcp import ACCEPT, INIT, rpc


def descriptor(name):
    return {"name": name, "description": name,
            "inputSchema": {"type": "object", "additionalProperties": True,
                            "properties": {"path": {"type": "string"}, "workdir": {"type": "string"}}}}


CATALOG = {"workspaces": {"default": {"path": r"C:\Recommended", "mcp": "device"}},
           "mcps": {"device": {"tools": [descriptor(name) for name in ("file_read", "file_write", "edit_file", "exec_command")]},
                    "unity": {"tools": [descriptor("scene_change")]}}}
FEATURE = "workspace-write/1"
EDIT_FEATURE = "workspace-edit-existing/1"


class Target:
    def __init__(self, ws, *, account="account-a", device="pc-main"):
        self.ws, self.account, self.device = ws, account, device
        self.leases = {}
        self.closed = []
        self.calls = []
        self.requests = []
        self.thread = Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                payload = self.ws.receive_json()
            except Exception:
                return
            call_id, method = payload.get("id"), payload.get("method")
            args = payload.get("params", {})
            if not call_id:
                continue
            if method == "workspace_write_open":
                self.requests.append(args)
                workdir = ntpath.normcase(ntpath.normpath(args["workdir"]))
                if workdir.endswith(r"\denied"):
                    result = {"error": "目标不允许该目录"}
                elif ntpath.dirname(workdir) == workdir:
                    result = {"error": "不能选择磁盘根，请选择或创建子文件夹"}
                else:
                    key = hashlib.sha256(f"{self.device}:{self.account}:{workdir}".encode()).hexdigest()[:16]
                    lease = uuid4().hex
                    self.leases[lease] = args["scope"]
                    result = {"workdir": workdir, "cache_dir": "C:\\fixture-cache\\" + key, "lease_id": lease}
            elif method == "workspace_write_close":
                self.closed.append(args)
                if self.leases.get(args["lease_id"]) == args["scope"]:
                    self.leases.pop(args["lease_id"])
                result = {"closed": True}
            elif method == "tool_call":
                self.calls.append(args)
                bad = (args["mcp"] == "device" and args["tool"] in ("file_write", "exec_command")
                       and self.leases.get(args.get("storage_lease")) != args["scope"])
                result = {"content": [{"type": "text", "text": "mock device rejected lease" if bad else "ok"}],
                          "isError": bad}
            else:
                result = {}
            self.ws.send_json({"id": call_id, "result": result})


@contextmanager
def device(client, *, features=(FEATURE, EDIT_FEATURE), device_id="pc-main", account="account-a"):
    with client.websocket_connect(f"/ingress/{device_id}",
                                  headers={"Authorization": "Bearer " + "a" * 40}) as ws:
        ws.send_json({"protocol": 1, "agent_id": device_id, "catalog": CATALOG,
                      "anx": {"version": "0.9.0", "features": list(features)}})
        assert ws.receive_json()["method"] == "ready"
        yield Target(ws, account=account, device=device_id)


def initialize(client, headers):
    response, _ = rpc(client, "/mcp", "initialize", INIT, headers)
    assert response.status_code == 200
    if session_id := response.headers.get("mcp-session-id"):
        headers = {**headers, "mcp-session-id": session_id}
        done = client.post("/mcp", headers={**headers, **ACCEPT},
                           json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert done.status_code in (200, 202)
    return headers


def tool(client, auth, name, **arguments):
    response, body = rpc(client, "/mcp", "tools/call", {"name": name, "arguments": arguments}, auth)
    assert response.status_code == 200
    assert isinstance(body, dict)
    return body.get("result", body.get("error"))


def ok(result):
    assert not result.get("isError"), result
    return result["structuredContent"]


def denied(result, text):
    assert result.get("isError") is True, result
    assert text in str(result["content"]), result


def invoke(client, auth, mcp, name, handle=None, **arguments):
    args = {"mcp_id": "pc-main/" + mcp, "tool": name, "arguments": arguments}
    if handle:
        args["workspace_id"] = handle
    return tool(client, auth, "tooluse", **args)


@pytest.mark.parametrize("stateless", [True, False])
def test_oauth_use_workspace_is_distinct_from_device_selection(tmp_path, monkeypatch, stateless):
    cfg = oauth_config(tmp_path, monkeypatch, stateless=stateless)
    app = build_cloud_app(cfg, tmp_path)
    provider = InboxWeb(app.state.gateway, app.state.mcp, cfg).provider
    first = {"Authorization": "Bearer " + provider.issue("same-client", ["tools"]).access_token}
    outsider = {"Authorization": "Bearer " + provider.issue("another-client", ["tools"]).access_token}

    with TestClient(app, base_url=ORIGIN) as client, device(client) as target:
        same_oauth_new_connection = initialize(client, first)
        first, outsider = initialize(client, first), initialize(client, outsider)
        sel = ok(tool(client, first, "use_device", device_id="pc-main"))
        old = sel["workspace_id"]
        assert sel["access"] == "device_read" and sel["existing_file_edit"] is True and "cache_dir" not in sel
        assert not target.requests
        read = invoke(client, first, "device", "file_read", old, path=r"C:\read-anywhere.txt")
        assert not read.get("isError")
        assert "storage_lease" not in target.calls[-1]
        direct_edit = invoke(client, first, "device", "edit_file", old, path=r"C:\old.txt",
                             old_string="old", new_string="new")
        assert not direct_edit.get("isError") and "storage_lease" not in target.calls[-1]
        before = len(target.calls)
        denied(invoke(client, first, "device", "file_write", old, path=r"C:\a"), "use_workspace")
        denied(invoke(client, first, "device", "exec_command", old), "use_workspace")
        denied(invoke(client, first, "device", "file_write", old, storage_lease="x" * 32), "授权")
        assert len(target.calls) == before
        denied(tool(client, outsider, "use_workspace", workspace_id=old, workdir=r"C:\Alpha"), "不属于")
        denied(tool(client, first, "use_workspace", workspace_id=old, workdir="relative"), "绝对目录")
        assert not target.requests
        denied(tool(client, first, "use_workspace", workspace_id=old, workdir=r"C:\denied"), "目标不允许")
        selected = ok(tool(client, first, "use_workspace", workspace_id=old, workdir=r"C:\Alpha"))
        handle = selected["workspace_id"]
        assert selected["workdir"] == r"c:\alpha" and "fixture-cache" in selected["cache_dir"]
        assert "lease_id" not in selected and handle != old
        assert selected["write_tools"] == ["edit_file", "file_write"] and selected["shell_execution"] is False
        sent_before = len(target.calls)
        denied(invoke(client, first, "device", "exec_command", handle), "外部 shell")
        assert len(target.calls) == sent_before
        assert target.requests[-1] == {"workdir": r"C:\Alpha", "scope": handle}
        denied(invoke(client, first, "device", "file_write", old), "expired")
        denied(invoke(client, outsider, "device", "file_write", handle), "已认证连接")
        if not stateless:
            denied(invoke(client, same_oauth_new_connection, "device", "file_write", handle), "已认证连接")
        other = ok(tool(client, same_oauth_new_connection, "use_device", device_id="pc-main"))
        other_grant = ok(tool(client, same_oauth_new_connection, "use_workspace", workspace_id=other["workspace_id"],
                              workdir="c:/alpha"))
        assert other_grant["cache_dir"] == selected["cache_dir"] and other_grant["workspace_id"] != handle
        assert not invoke(client, first, "device", "file_write", handle, path=r"C:\Alpha\a").get("isError")
        frame = target.calls[-1]
        assert frame["storage_lease"] in target.leases and frame["scope"] == handle
        assert "storage_lease" not in frame["arguments"] and frame["arguments"]["workdir"] == selected["workdir"]

        pas = invoke(client, first, "unity", "scene_change", handle, storage_lease="ordinary plugin vocabulary")
        assert not pas.get("isError")
        assert "storage_lease" not in target.calls[-1] and target.calls[-1]["arguments"]["storage_lease"] == "ordinary plugin vocabulary"

        same = ok(tool(client, first, "use_workspace", workspace_id=handle, workdir="c:/alpha/."))
        assert same["cache_dir"] == selected["cache_dir"] and same["workspace_id"] != handle
        assert target.closed[-1] == {"lease_id": frame["storage_lease"], "scope": handle}
        denied(tool(client, first, "use_workspace", workspace_id=same["workspace_id"], workdir="C:/"), "子文件夹")
        assert ok(tool(client, first, "release_workspace", workspace_id=same["workspace_id"]))["released"]
        denied(invoke(client, first, "device", "file_write", same["workspace_id"]), "expired")
        denied(tool(client, first, "file_copy", src_device="pc-main", src_path="C:/a",
                    dst_device="pc-main", dst_path="C:/b"), "不支持文件传输")
        # Replacing the logical connection with use_device retires the prior write grant.
        renewed = ok(tool(client, same_oauth_new_connection, "use_device", device_id="pc-main",
                          workspace_id=other_grant["workspace_id"]))
        assert renewed["access"] == "device_read"
        denied(invoke(client, same_oauth_new_connection, "device", "file_write", other_grant["workspace_id"]), "expired")
        denied(invoke(client, same_oauth_new_connection, "device", "file_write", renewed["workspace_id"]), "use_workspace")

    with TestClient(app, base_url=ORIGIN) as client, device(client, features=()) as legacy:
        first = initialize(client, {"Authorization": "Bearer " + provider.issue("same-client", ["tools"]).access_token})
        sel = ok(tool(client, first, "use_device", device_id="pc-main"))
        denied(tool(client, first, "use_workspace", workspace_id=sel["workspace_id"], workdir=r"C:\Alpha"), "尚不支持")
        denied(invoke(client, first, "device", "file_write", sel["workspace_id"]), "use_workspace")
        assert sel["existing_file_edit"] is False
        denied(invoke(client, first, "device", "edit_file", sel["workspace_id"]), "use_workspace")
        assert not legacy.requests and not legacy.calls
