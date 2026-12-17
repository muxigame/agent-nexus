"""Device console → authenticated hub_call → owner registry, with no real device or configuration."""
from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest

from agent_nexus import agent, features
from agent_nexus.cloud import build_cloud_app
from agent_nexus.federation import RoutingError
from agent_nexus.lock import Lock
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

from test_connectors_m10 import API_KEY, HeaderGate, assert_no_secret, eventually, serve, upstream
from test_remote_m19 import AS_A, SERVER_TOKEN, network_config

BASE = "/api/gateway/connectors"
WRITE = {"X-ANX": "1"}


def console(root, hub, monkeypatch):
    # Exercise build_app's actual LocalOnly middleware and route table without
    # starting unrelated manager background jobs (CLI sync, updates, desktop).
    root.mkdir(exist_ok=True)
    (root / "agent-nexus.json").write_text(json.dumps({"manager": {"port": 8399}, "builtins": False, "scan": [],
        "cloud": {"enabled": False}, "terminal": {"enabled": False}}), encoding="utf-8")
    sup = Supervisor(root)
    with monkeypatch.context() as patch:
        patch.setattr(agent, "HubLink", lambda: hub)
        app = build_app(sup)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=sup.cfg.base_url, trust_env=False)


@contextlib.asynccontextmanager
async def device(root, origin, monkeypatch):
    home = root / "home"
    home.mkdir(parents=True)
    cloud = {"enabled": True, "agent_id": "pc-a", "url": origin.replace("http://", "ws://"),
             "token_env": "TOKEN_A", "workspaces": {"projects": {"path": str(home), "mcp": "device"}}}
    hub = agent.HubLink()
    ready = asyncio.Event()
    task = asyncio.create_task(agent.run_agent(root, cloud, ready=ready, hub=hub, transports={"device": upstream("device")}))
    try:
        await asyncio.wait_for(ready.wait(), 15)
        async with console(root, hub, monkeypatch) as client:
            yield client, hub
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_console_writes_one_registry_and_keeps_device_mcp_separate(tmp_path, monkeypatch):
    gate = HeaderGate(upstream("gateway").http_app(path="/mcp"), API_KEY)
    gateway = build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path)
    root = tmp_path / "pc-a"
    async with serve(gate) as up, serve(gateway) as origin, httpx.AsyncClient(
            base_url=origin, trust_env=False, headers={"Authorization": f"Bearer {SERVER_TOKEN}"}) as owner:
        # The HTTP owner API is still not available with a device token.
        assert (await owner.get("/api/connectors", headers=AS_A)).status_code == 401
        seeded = await owner.post("/api/connectors", json={"name": "old", "enabled": False,
            "url": f"{up}/mcp?key={API_KEY}", "auth": {"type": "bearer", "token": API_KEY}})
        assert seeded.status_code == 201
        async with device(root, origin, monkeypatch) as (client, hub):
            items = await client.get(BASE)
            assert items.status_code == 200 and "no-store" in items.headers["cache-control"]
            assert_no_secret(items.text)
            data = items.json()
            assert data["gateway_origin"] == origin and data["gateway_id"]
            assert data["connectors"][0]["url_hidden"] and data["connectors"][0]["url"] is None
            headers = {**WRITE, "X-ANX-Gateway": data["gateway_id"]}
            assert (await client.put(BASE + "/old", headers=headers, json={"title": "old API"})).status_code == 200
            assert (await client.post(BASE + "/old/login", headers=headers)).json()["code"] == "owner_login"
            assert (await owner.get("/api/connectors/old")).json()["connector"]["url"] == f"{up}/mcp?key={API_KEY}"
            assert (await client.delete(BASE + "/old", headers=headers)).status_code == 204
            assert (await owner.get("/api/connectors/old")).status_code == 404

            # Even a same-name device MCP is neither overwritten nor converted.
            local = "/api/local-connectors/weather"
            assert (await client.put(local, headers=WRITE, json={"url": f"{up}/local"})).status_code == 200
            before = (root / "agent-nexus.json").read_bytes()
            body = {"name": "weather", "url": f"{up}/mcp", "transport": "auto", "run_on": "gateway",
                    "auth": {"type": "headers", "headers": {"X-Api-Key": API_KEY}}}
            assert (await client.post(BASE, json=body)).status_code == 403
            assert (await client.post(BASE, headers={**headers, "Origin": "https://foreign.invalid"}, json=body)).status_code == 403
            assert (await client.post(BASE, headers=WRITE, json=body)).json()["code"] == "gateway_changed"
            probe = await client.post(BASE + "/probe", headers=headers, json={**body, "op": "create"})
            assert probe.json()["tools_count"] == 2
            assert not (await owner.get("/api/connectors")).json()["connectors"]
            created = await client.post(BASE, headers=headers, json=body)
            assert created.status_code == 201, created.text
            assert created.json()["connector"]["mcp_id"] == "hub/weather"
            assert created.json()["connector"]["run_on"] == "gateway"
            assert (await client.post(BASE, headers=headers, json=body)).status_code == 409
            edited = await client.put(BASE + "/weather", headers=headers, json={"title": "Weather API"})
            assert edited.status_code == 200
            tested = await client.post(BASE + "/weather/test", headers=headers)
            assert tested.json()["ok"] and tested.json()["tools_count"] == 2
            listed = await owner.get("/api/connectors")
            assert listed.json()["connectors"][0]["title"] == "Weather API"
            await owner.put("/api/connectors/weather", json={"title": "天气"})
            fetched = await client.get(BASE + "/weather")
            assert fetched.json()["connector"]["title"] == "天气"
            for response in (created, edited, tested, listed, fetched, await client.get(BASE)):
                assert_no_secret(response.text)
            assert (root / "agent-nexus.json").read_bytes() == before
            assert not (root / "secrets" / "connectors" / "weather").exists()
            assert (await client.get("/api/local-connectors")).json()["connectors"][0]["url"] == f"{up}/local"
            assert any(item.get("x-api-key") == API_KEY for item in gate.seen)

            # The gateway independently checks locked peers, even when a caller bypasses the UI.
            await hub.call("lock_report", {"locked": True})
            assert (await client.delete(BASE + "/weather", headers=headers)).status_code == 423
            with pytest.raises(RoutingError, match="locked"):
                await hub.call("connector_registry", {"op": "list"})
            await hub.call("lock_report", {"locked": False})
        assert await eventually(lambda: not gateway.state.hub.peers)
        # The upstream remains callable when the originating device is offline.
        assert (await owner.post("/api/connectors/weather/test")).json()["ok"]


async def test_gateway_guards_apply_to_raw_device_calls(tmp_path, monkeypatch):
    gateway = build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path)
    async with serve(gateway) as origin, device(tmp_path / "client", origin, monkeypatch) as (client, hub):
        headers = {**WRITE, "X-ANX-Gateway": (await client.get(BASE)).json()["gateway_id"]}
        definition = {"name": "one", "url": "https://example.invalid/mcp", "enabled": False,
                      "auth": {"type": "bearer", "token": API_KEY}}
        for auth in ({"type": "bearer", "token": "{env:FAKE}"},
                     {"type": "headers", "headers": {"X-API-Key": "prefix {env:FAKE}"}}):
            with pytest.raises(RoutingError, match="owner_required"):
                await hub.call("connector_registry", {"op": "create", "connector": {**definition, "auth": auth}})
        for url in ("https://example.invalid/mcp?access_token=" + API_KEY, "https://" + API_KEY + "@example.invalid/mcp"):
            result = await client.post(BASE, headers=headers, json={**definition, "url": url})
            assert result.status_code == 400
            assert_no_secret(result.text)
        assert (await client.post(BASE, headers=headers, json=definition)).status_code == 201
        refused = await client.put(BASE + "/one", headers=headers, json={"url": "https://other.invalid/mcp"})
        assert refused.status_code == 403 and refused.json()["code"] == "owner_required"
        assert (await client.get(BASE + "/one")).json()["connector"]["url"] == definition["url"]
        assert (await client.post(BASE + "/one/delete", headers=headers)).status_code == 404
        assert (await client.put(BASE + "/one", headers=headers, json={"run_on": "device:pc-a"})).status_code == 501


async def test_unsupported_offline_reconnected_locked_and_timeouts_never_fall_back(tmp_path, monkeypatch):
    hub = agent.HubLink()
    sent = []
    root = tmp_path / "pc"

    async def send(message):
        sent.append(message["params"]["args"]["op"])
        if sent[-1] == "list":
            hub.resolve({"id": message["id"], "result": {"connectors": []}})
        else:
            raise asyncio.TimeoutError

    async with console(root, hub, monkeypatch) as client:
        assert (await client.get(BASE)).json()["code"] == "no_gateway"
        hub.attach(send, {"features": ["hub_call/1"]})
        assert (await client.get(BASE)).json()["code"] == "unsupported_gateway"
        hub.attach(send, features.gateway_anx("a"), url="wss://one.invalid")
        old = (await client.get(BASE)).json()["gateway_id"]
        hub.detach()
        hub.attach(send, features.gateway_anx("b"), url="wss://two.invalid")
        before = (root / "agent-nexus.json").read_bytes()
        body = {"name": "other", "url": "https://example.invalid/mcp"}
        stale = await client.post(BASE, headers={**WRITE, "X-ANX-Gateway": old}, json=body)
        assert stale.status_code == 409 and stale.json()["code"] == "gateway_changed"
        new = (await client.get(BASE)).json()["gateway_id"]
        headers = {**WRITE, "X-ANX-Gateway": new}
        Lock(root).lock()
        assert (await client.post(BASE, headers=headers, json=body)).status_code == 423
        Lock(root).unlock(None)
        assert (await client.post(BASE, headers=headers, json=body)).status_code == 504
        assert sent == ["list", "list", "create"]  # no retry after ambiguous timeout
        assert (root / "agent-nexus.json").read_bytes() == before
        assert not (root / "secrets" / "connectors").exists()


async def test_reconnect_during_upload_or_rpc_cannot_write_to_new_gateway(tmp_path, monkeypatch):
    hub = agent.HubLink()
    calls = []

    async def second(_):
        pytest.fail("must not replay a pending edit on the replacement gateway")

    def reconnect():
        hub.detach()
        hub.attach(second, features.gateway_anx("new"), url="wss://two.invalid")

    async def first(message):
        calls.append(message["params"]["args"]["op"])
        if calls[-1] == "list":
            hub.resolve({"id": message["id"], "result": {"connectors": []}})
        else:
            reconnect()  # the old gateway might commit, but the replacement must not

    async def slow_body():
        yield b'{"name":"one",'
        reconnect()
        yield b'"url":"https://example.invalid/mcp"}'

    async with console(tmp_path / "pc", hub, monkeypatch) as client:
        for body in (slow_body(), b'{"name":"one","url":"https://example.invalid/mcp"}'):
            hub.attach(first, features.gateway_anx("first"), url="wss://one.invalid")
            binding = (await client.get(BASE)).json()["gateway_id"]
            result = await client.post(BASE, headers={**WRITE, "X-ANX-Gateway": binding}, content=body)
            assert result.status_code == 409 and result.json()["code"] == "gateway_changed"
    assert calls == ["list", "list", "create"]
