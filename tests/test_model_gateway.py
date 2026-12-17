"""Two isolated consoles, live links, test gateway + intercepted HTTPS model provider. Never use real keys."""
from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest

from agent_nexus import agent, agent_cli, remote
from agent_nexus.agents import registry
from agent_nexus.agents.api import managed, model_gateway, protocols
from agent_nexus.cloud import build_cloud_app
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

from test_connectors_m10 import serve, upstream
from test_remote_m19 import AS_A, SERVER_TOKEN, network_config

PATH = managed.PATH
KEY = "fake-model-key-not-a-credential"
PROVIDER = {"id": "demo", "label": "Demo", "protocol": "openai", "base_url": "https://api.openai.com/v1",
            "models": ["demo-1", {"id": "other", "enabled": False}]}
SAVE = {"op": "save", "provider": PROVIDER, "key": KEY}
WRITE = {"X-ANX": "1"}
OWNER = {"Authorization": "Bearer " + SERVER_TOKEN}


@contextlib.asynccontextmanager
async def runner(root, origin, suffix, monkeypatch):
    home = root / "home"
    home.mkdir(parents=True)
    cloud = {"enabled": True, "agent_id": "pc-" + suffix, "url": origin.replace("http://", "ws://"),
             "token_env": "TOKEN_" + suffix.upper(), "workspaces": {"projects": {"path": str(home), "mcp": "device"}}}
    (root / "agent-nexus.json").write_text(json.dumps({"manager": {"port": 8399}, "builtins": False, "scan": [],
        "cloud": cloud, "terminal": {"enabled": False}}), encoding="utf-8")
    sup = Supervisor(root)
    hub = agent.HubLink()
    with monkeypatch.context() as patch:
        patch.setattr(agent, "HubLink", lambda: hub)
        app = build_app(sup)
    ready = asyncio.Event()
    task = asyncio.create_task(agent.run_agent(root, cloud, ready=ready, hub=hub, transports={"device": upstream("device")}))
    try:
        await asyncio.wait_for(ready.wait(), 15)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=sup.cfg.base_url,
                                     trust_env=False) as client:
            yield client, hub
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _client(send):
    return httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False, follow_redirects=False,
                             event_hooks={"response": [model_gateway._guard]})


async def test_two_device_console_model_stream_and_local_tools(tmp_path, monkeypatch, caplog):
    gateway = build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path)
    seen = []
    root_a, root_b = tmp_path / "pc-a", tmp_path / "pc-b"
    monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [])
    monkeypatch.setenv("HOME", str(tmp_path))
    registry.invalidate()

    def send(request):
        assert request.headers.get("authorization") == "Bearer " + KEY
        assert "x-anx-device" not in request.headers
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "demo-1"}]})
        assert str(request.url) == PROVIDER["base_url"] + "/chat/completions"
        seen.append(json.loads(request.content))
        call = {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"demo.txt"}'}}
        message = [{"content": "pong"}, {"content": "reading", "tool_calls": [call]}, {"content": "finished"}][len(seen)-1]
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 12, "completion_tokens": 7}})

    gateway.state.gateway.models.client = lambda: _client(send)
    async with serve(gateway) as origin, runner(root_a, origin, "a", monkeypatch) as (a, hub_a), \
            runner(root_b, origin, "b", monkeypatch) as (b, hub_b), \
            httpx.AsyncClient(base_url=origin, trust_env=False) as cloud:
        headers = {**WRITE, "X-ANX-Gateway": (await a.get(PATH)).json()["gateway_id"]}
        assert (await a.post(PATH, json=SAVE, headers=WRITE)).status_code == 409
        assert (await a.post(PATH, json=SAVE)).status_code == 403
        saved = await a.post(PATH, json=SAVE, headers=headers)
        assert saved.status_code == 200, saved.text
        view = saved.json()["provider"]
        assert view["key"] == {"set": True} and view["source"] == "gateway_model"
        assert (await b.get(PATH)).json()["providers"] == [view]
        assert (await cloud.get(PATH, headers=OWNER)).json()["providers"] == [view]
        assert (await cloud.get(PATH)).status_code == 401
        assert (await cloud.post(PATH + "/turn", headers=OWNER, json={})).status_code == 401
        ref = {"id": "demo", "revision": view["revision"]}
        assert (await a.post(PATH, json={**ref, "op": "models"}, headers=headers)).json()["models"][0]["id"] == "demo-1"
        tested = await a.post(PATH, json={**ref, "op": "test", "model": "demo-1"}, headers=headers)
        assert tested.json()["ok"], tested.text
        assert len(seen) == 1
        responses = [saved, tested]

        async def rpc(console, op, **params):
            response = await console.post("/api/agents/local/" + op, json=params, headers=WRITE)
            assert response.status_code == 200, response.text
            responses.append(response)
            return response.json()

        # Exact same id on B: the old key and runner-local route are never read by the gateway.
        local = await rpc(b, "agent_api_provider_save", provider=PROVIDER)
        assert local["provider"]["source"] == "local"
        kind = "api:" + view["route"] + "/demo-1"
        for console in (a, b):
            info = await rpc(console, "agent_info", kind=kind, fresh=True)
            assert info["agents"][0]["login"] == "ok" and info["agents"][0]["source"] == "gateway_model"
        assert (await rpc(b, "agent_info", kind="api:demo/demo-1"))["agents"][0]["login"] == "missing"
        project = root_b / "home"
        (project / "demo.txt").write_text("from device b")
        opened = await rpc(b, "agent_run_open", kind=kind, prompt="read demo.txt", workdir=str(project),
                           permission="readonly")
        assert "rid" in opened, opened
        events, cursor = [], 0
        async with asyncio.timeout(25):
            while True:
                value = await rpc(b, "agent_run_read", rid=opened["rid"], cursor=cursor, wait=1)
                events += value["events"]
                cursor = value["cursor"]
                if any(e["type"] == "status" and e.get("state") in ("done", "failed") for e in events):
                    break
        await rpc(b, "agent_run_close", rid=opened["rid"])
        assert events[-1]["state"] == "done", events[-3:]
        assert any(e["type"] == "message" and e.get("delta") and e.get("text") == "finished" for e in events)
        assert any(e["type"] == "tool" and "from device b" in str(e.get("output")) for e in events)
        assert "from device b" in json.dumps(seen[-1])
        assert KEY not in json.dumps(await hub_b.call("api_config_get", {"managed": True}))
        assert all(KEY not in r.text for r in responses)
        assert KEY not in caplog.text
        for root in (root_a, root_b):
            assert all(KEY.encode() not in path.read_bytes() for path in root.rglob("*") if path.is_file())

        payload = {"route": view["route"], "revision": view["revision"], "model": "demo-1",
                   "history": [{"role": "user", "text": "hello"}], "system": "", "tools": []}
        for change in ({"url": "https://other.invalid"}, {"headers": {}}, {"protocol": "anthropic"},
                       {"model": "other"}, {"model": "unknown"}, {"revision": "stale"}):
            rejected = await cloud.post(PATH + "/turn", headers=AS_A, json={**payload, **change})
            assert rejected.status_code == 409
        await hub_a.call("lock_report", {"locked": True})
        assert "managed" not in await hub_a.call("api_config_get", {"managed": True})
        assert (await cloud.post(PATH + "/turn", headers=AS_A, json=payload)).status_code == 423
        assert (await cloud.post(PATH, headers=AS_A, json=SAVE)).status_code == 423
        assert len(seen) == 3
    assert not gateway.state.hub.peers
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://test") as cloud:
        assert (await cloud.post(PATH + "/turn", headers=AS_A, json=payload)).status_code == 401


async def test_gateway_revision_destination_and_credential_guards(tmp_path):
    reg = model_gateway.ModelGateway(tmp_path)

    async def admin(params):
        return await reg.admin(params, lambda: True)

    for update in ({"base_url": "https://host.invalid/v1"}, {"base_url": "https://api.openai.com/v1/moved"},
                   {"base_url": "http://127.0.0.1"}, {"base_url": "https://api.openai.com/v1?key=" + KEY},
                   {"protocol": "gemini"}, {"headers": {"X-Title": "anything"}}, {"headers": {"Host": "other"}},
                   {"label": KEY}, {"token": KEY}):
        result = await admin({**SAVE, "provider": {**PROVIDER, **update}})
        assert result.get("error") and KEY not in json.dumps(result)
    assert (await admin({**SAVE, "key": "env:NAME"})).get("error")
    assert not (tmp_path / "models").exists()  # rejected before writing a credential
    saved = (await admin(SAVE))["provider"]
    # Read back after restarting; an old version, route redirect, or source-level secret is never accepted.
    reg = model_gateway.ModelGateway(tmp_path)
    assert (await admin({"op": "list"}))["providers"] == [saved]
    assert (await admin(SAVE))["code"] == "conflict"
    rev = saved["revision"]
    changed = {**PROVIDER, "base_url": "https://api.deepseek.com/v1"}
    assert (await admin({"op": "save", "provider": changed, "revision": rev}))["code"] == "not_allowed"
    clear = await admin({**SAVE, "key": None, "revision": rev})
    assert not clear["provider"]["key"]["set"] and not reg.catalogue()[0]["ready"]
    assert KEY not in json.dumps(reg._all())
    delete = {"op": "delete", "id": "demo", "revision": rev}
    assert (await admin(delete))["code"] == "conflict"
    assert (await admin({**delete, "revision": clear["provider"]["revision"]}))["ok"]
    assert (await admin(SAVE))["provider"]["route"] != saved["route"]
    assert not (await reg.admin({"op": "list"}, lambda: False)).get("providers")
    assert ("openai", "https://example.invalid/custom") in model_gateway.endpoints(
        [{"protocol": "openai", "base_url": "https://example.invalid/custom/"}])
    with pytest.raises(ValueError):
        model_gateway.endpoints([{"protocol": "openai", "base_url": "http://example.invalid"}])


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "gemini"])
async def test_protocol_sse_tool_calls_and_no_upstream_key_echo(protocol):
    from fixtures.fake_api_server import FakeApiServer, call, reply

    reg = model_gateway.ModelGateway(None)
    endpoint = next(url for name, url in reg.endpoints if name == protocol)
    provider = {**PROVIDER, "protocol": protocol, "base_url": endpoint}
    saved = (await reg.admin({**SAVE, "provider": provider}, lambda: True))["provider"]
    args = {"route": saved["route"], "revision": saved["revision"], "system": "system", "tools": [],
            "history": [{"role": "user", "text": "test"}], "model": "demo-1"}

    class Parts(httpx.AsyncByteStream):
        async def __aiter__(self):
            for event, data in getattr(FakeApiServer, "_" + protocol)(step, {"model": "demo-1"}):
                payload = data if isinstance(data, str) else json.dumps(data)
                yield ((f"event: {event}\n" if event else "") + f"data: {payload}\n\n").encode()
                await asyncio.sleep(0.002)

    async def send(request):
        assert KEY in str(dict(request.headers))
        if status != 200:
            return httpx.Response(status, headers={"location": "https://other.invalid"}, json={"error": KEY})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Parts())

    async def run():
        return [json.loads(chunk) async for chunk in reg.stream(reg.resolve(args), args, lambda: True)]

    reg.client = lambda: _client(send)
    status = 200
    step = reply("streaming", thinking="reasoning", tool_calls=[call("read_file", {"path": "test"}, "tool")])
    parts = await run()
    assert "".join(p["text"] for p in parts if p.get("delta") == "text") == "streaming"
    assert parts[-1]["result"]["tool_calls"][0]["args"] == {"path": "test"}
    assert parts[-1]["result"]["usage"]["input"] == 100
    assert KEY not in json.dumps(parts)
    step = reply(KEY)
    parts = await run()
    assert "error" in parts[-1] and not any("delta" in p for p in parts)
    for status in (301, 401, 500):
        parts = await run()
        assert "error" in parts[-1] and KEY not in json.dumps(parts)
    assert not reg.active


async def test_gateway_live_stream_cancels_on_disconnect_without_blocking_control(tmp_path, monkeypatch):
    gateway = build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path)
    reg = gateway.state.gateway.models
    released = asyncio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            await asyncio.Event().wait()

        async def aclose(self):
            released.set()

    def send(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Waiting())

    reg.client = lambda: _client(send)
    async with serve(gateway) as origin, runner(tmp_path / "pc-b", origin, "b", monkeypatch) as (client, hub):
        headers = {**WRITE, "X-ANX-Gateway": (await client.get(PATH)).json()["gateway_id"]}
        saved = (await client.post(PATH, json=SAVE, headers=headers)).json()["provider"]
        payload = {"route": saved["route"], "revision": saved["revision"], "model": "demo-1",
                   "history": [{"role": "user", "text": "hello"}], "system": "", "tools": []}
        _, device, token = remote.credentials(tmp_path / "pc-b")
        async with httpx.AsyncClient(base_url=origin, trust_env=False, headers=remote.headers(device, token)) as cloud:
            for lock in (False, True):
                released.clear()
                async with cloud.stream("POST", PATH + "/turn", json=payload) as response:
                    lines = response.aiter_lines()
                    assert json.loads(await anext(lines))["text"] == "first"
                    assert reg.active == 1 and not released.is_set()
                    # A blocked upstream read must not starve the device link.
                    assert "managed" in await hub.call("api_config_get", {"managed": True}, timeout=2)
                    if lock:
                        await hub.call("lock_report", {"locked": True}, timeout=2)
                        assert json.loads(await anext(lines))["code"] == "locked"
                await asyncio.wait_for(released.wait(), 3)
                assert reg.active == 0


async def test_runner_refuses_changed_gateway_before_sending_content(monkeypatch, tmp_path):
    monkeypatch.setattr(remote, "credentials", lambda root: ("https://new.invalid", "dev", "token"))
    monkeypatch.setattr(remote, "gateway_http", lambda: pytest.fail("must not send to a different gateway"))
    with pytest.raises(protocols.ApiError, match="网关已变化"):
        await managed.turn(tmp_path, {"origin": "https://old.invalid", "id": "demo", "revision": "1"},
                           {"id": "demo-1"}, "system", [], [], None)
