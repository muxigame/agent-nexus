"""Independent API routing with two real peer identities and a fake model provider."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx

from agent_nexus.agents.api.keys import origin_of
from agent_nexus.peer_agents import reference
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

MODEL = "api:fixture/demo"
KEY = "fake-test-secret-not-a-real-key"
URL = "https://model-fixture.invalid/v1"
SETTINGS = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}


def test_visible_is_not_authorized_provider_keeps_credentials_and_revocation_cancels(tmp_path, caplog):
    async def scenario():
        roots = [tmp_path / i for i in ("initiator", "provider", "other-provider")]
        for root in roots:
            root.mkdir()
        apps = [build_app(Supervisor(root)) for root in roots]
        a, b, c = [app.app.state.peer_runtime for app in apps]
        streams = []
        upstream = []
        official = []
        started, stopped = asyncio.Event(), asyncio.Event()

        async def blocked_gateway(*args):
            official.append(args[0])
            raise AssertionError("independent API path tried to use official gateway")

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                try:
                    yield b'data: {"choices":[{"delta":{"content":"partial-response"}}]}\n\n'
                    await asyncio.sleep(30)
                finally:
                    stopped.set()

        def provider(who):
            async def response(req):
                meta = json.loads(req.content)
                assert req.url == URL + "/chat/completions"
                assert req.headers.get("Authorization") == "Bearer " + KEY
                assert meta["model"] == "demo" and meta["stream"] is True
                assert "tools" not in meta
                upstream.append((who, meta))
                prompt = meta["messages"][-1]["content"]
                if prompt == "broken":
                    return httpx.Response(401, json={"error": {"message": f"{URL} Authorization: Bearer {KEY}"}})
                if prompt == "slow":
                    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Slow())
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                    text='data: {"choices":[{"delta":{"content":"isolated-model-answer"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
            return lambda: httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False)

        headers = {"X-ANX": "1"}
        mk_http = lambda core: httpx.AsyncClient(transport=httpx.ASGITransport(app=core, client=("127.0.0.1", 1234)),
                                                base_url="http://127.0.0.1:8399")
        try:
            for i, r in enumerate((a, b, c)):
                host = r.agents.host
                host.gateway = blocked_gateway
                host.api.gateway = blocked_gateway
                await r.prepare(dict(SETTINGS))
                r.config["contacts"] = [f"anx+tls://127.0.0.1:{r.listener[1]}"]
                if i:
                    host.api.config.save({"id": "fixture", "label": f"Provider {i}", "protocol": "openai", "base_url": URL,
                                          "models": ["demo"]})
                    host.api.keys.set("fixture", KEY, origin=origin_of(URL))
                    host.api.client = provider(i)
            net = a.store.create("工作网络")
            await b.service.join(a.store.invite(net, a.contacts))
            await c.service.join(a.store.invite(net, a.contacts))
            other = b.store.create("其他网络")
            await a.service.join(b.store.invite(other, b.contacts))
            aid, bid, cid = [i.device_id for i in (a, b, c)]
            p, q, unrelated = [reference(n, identity) for n, identity in ((net, bid), (net, cid), (other, bid))]
            wire = a.service.agent_request

            async def record(n, target, action, data):
                value = await wire(n, target, action, data)
                streams.append((target, action, data, value))
                return value

            a.service.agent_request = record
            async with mk_http(apps[0]) as requesting, mk_http(apps[1]) as offering, mk_http(apps[2]) as alternative:
                async def config(caller, op, network, include=None):
                    payload = {"network": network, "models": [MODEL], **(include or {})}
                    r = await caller.post("/api/peer-network/" + op, json=payload, headers=headers)
                    assert r.status_code == 200, r.text
                async def rpc(ref, method, data):
                    response = await requesting.post(f"/api/agents/remote/{ref}/{method}", json=data, headers=headers)
                    return response.json()
                async def turn(ref, text, **params):
                    return await rpc(ref, "agent_run_open", {"kind": MODEL, "context": {"mode": "direct"}, "prompt": text, **params})
                async def read_until(rid, text):
                    merged = ""
                    async with asyncio.timeout(6):
                        for _ in range(22):
                            merged += str(await rpc(p, "agent_run_read", {"rid": rid, "since": 0, "wait": .2}))
                            if text in merged:
                                break
                            await asyncio.sleep(.08)
                    assert text in merged, merged[-500:]
                    assert URL not in merged and KEY not in merged
                await config(offering, "models-share", net)
                await config(offering, "models-share", other)
                await config(alternative, "models-share", net)
                catalog = (await requesting.get("/api/agents/peer-catalog")).json()
                assert len(catalog["devices"]) == 3
                assert all(x["models"][0]["kind"] == MODEL and not x["models"][0]["allowed"] for x in catalog["devices"])
                assert URL not in str(catalog) and KEY not in str(catalog)
                assert "error" in await turn(p, "must-not-run")
                assert not upstream
                await config(offering, "models-grant", net, {"peer": aid})
                await config(alternative, "models-grant", net, {"peer": aid})
                assert "error" in await turn(unrelated, "wrong-network")
                assert "error" in await turn(p, "skip-binding", workdir=str(roots[0]))
                assert not upstream
                ok = await turn(p, "smoke", permission="readonly")
                assert ok.get("rid"), ok
                assert KEY not in str(ok) and URL not in str(ok) and "handle" not in ok
                await read_until(ok["rid"], "isolated-model-answer")
                assert upstream[0][0] == 1 and not a.agents.host.api.keys.path.exists()
                # Neither the normal gateway/local handlers nor another provider
                # can attach to the peer-owned run or continue its transcript.
                no = await offering.post("/api/agents/local/agent_run_read", json={"rid": ok["rid"]}, headers=headers)
                assert no.json()["code"] == "peer_model_scope"
                sessions = await vs(offering, headers, MODEL)
                assert sessions["sessions"] == []
                broken = await turn(p, "broken")
                await read_until(broken["rid"], "所选设备调用模型失败")
                slow = await turn(p, "slow")
                await asyncio.wait_for(started.wait(), 6)
                revoke = await offering.post("/api/peer-network/models-grant", json={"network": net, "peer": aid, "models": []}, headers=headers)
                assert revoke.status_code == 200
                await asyncio.wait_for(stopped.wait(), 5)
                assert "error" in await rpc(p, "agent_run_send", {"rid": slow["rid"], "prompt": "must-not-reroute"})
                await b.stop()
                assert "error" in await turn(p, "unavailable")
                assert [n for n, _ in upstream] == [1, 1, 1]
                assert not official
                assert KEY not in str(streams) and URL not in str(streams)
                assert KEY not in caplog.text
        finally:
            for r in (a, b, c):
                await r.stop()
                r.agents.host.close()

    async def vs(http, headers, kind):
        return (await http.post("/api/agents/local/agent_sessions", json={"kind": kind}, headers=headers)).json()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())


def test_peer_api_reads_only_explicitly_bound_origin_directory(tmp_path, monkeypatch):
    import contextlib
    from pathlib import Path

    import uvicorn
    from test_peer_agents import sock

    async def scenario():
        source, provider = tmp_path / "source", tmp_path / "provider"
        folder = source / "workspace"
        folder.mkdir(parents=True)
        provider.mkdir()
        (folder / "example.txt").write_text("isolated-source-file", encoding="utf-8")
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        listener = sock()
        state1, state2 = Supervisor(source), Supervisor(provider)
        state2.cfg.port = listener.getsockname()[1]
        first, second = build_app(state1), build_app(state2)
        a, b = [app.app.state.peer_runtime for app in (first, second)]
        server = uvicorn.Server(uvicorn.Config(second, lifespan="off", log_level="error", access_log=False))
        server.capture_signals = contextlib.nullcontext
        job = asyncio.create_task(server.serve(sockets=[listener]))
        seen = []
        reads = []

        async def invoke(name, args):
            assert name == "file_read"
            real = Path(args["path"]).resolve()
            assert real == folder / "example.txt"
            reads.append(real)
            return {"content": [{"type": "text", "text": real.read_text(encoding="utf-8")}], "isError": False}

        async def workdir_ok(path, _kind):
            assert Path(path).resolve() == folder.resolve()

        async def upstream(req):
            req = json.loads(req.content)
            tools = {f["function"]["name"] for f in req.get("tools", [])}
            assert tools <= {"file_list", "file_read", "nx_file_list", "nx_file_read"}
            if not seen:
                name = next(x for x in tools if x.endswith("file_read"))
                calls = [{"index": i, "id": f"read-{i}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps({"path": path})}}
                         for i, path in enumerate(("example.txt", "../not-allowed.txt"))]
                reply = {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}
            else:
                payload = str(req["messages"])
                assert "isolated-source-file" in payload and "not completed" in payload, payload
                reply = {"choices": [{"delta": {"content": "file-scope-ok"}, "finish_reason": "stop"}]}
            seen.append(req)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="data: " + json.dumps(reply) + "\n\ndata: [DONE]\n\n")

        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(.03)
            await a.prepare(dict(SETTINGS))
            await b.prepare(dict(SETTINGS))
            for peer in (a, b):
                peer.config["contacts"] = [f"anx+tls://127.0.0.1:{peer.listener[1]}"]
            a.service.tool.invoke = invoke
            a.agents.host._workdir_ok = workdir_ok
            b.agents.host.api.config.save({"id": "fixture", "label": "Fixture", "protocol": "openai", "base_url": URL,
                                           "models": ["demo"]})
            b.agents.host.api.keys.set("fixture", KEY, origin=origin_of(URL))
            b.agents.host.api.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            net = a.store.create("文件授权测试")
            await b.service.join(a.store.invite(net, a.contacts))
            b.store.configure_models(net, [MODEL])
            b.store.configure_models(net, [MODEL], a.device_id)
            a.store.grant(net, b.device_id, ["agents.workspace.read"])
            ref = reference(net, b.device_id)
            opened = await a.agents.owner_call(ref, "agent_run_open", {"kind": MODEL, "permission": "readonly",
                "prompt": "read my one file", "context": {"mode": "gateway", "device": reference(net, a.device_id), "workdir": str(folder)}})
            assert opened.get("rid"), opened
            deadline = asyncio.get_running_loop().time() + 8
            last = {}
            while asyncio.get_running_loop().time() < deadline:
                last = await a.agents.owner_call(ref, "agent_run_read", {"rid": opened["rid"], "wait": .25})
                if "file-scope-ok" in str(last):
                    break
                await asyncio.sleep(.1)
            assert "file-scope-ok" in str(last), last
            assert reads == [folder / "example.txt"]
            side = await a.agents.owner_call(ref, "agent_sidebar", {"source": "mine"})
            session, = side["sessions"]
            sid = session["id"]
            assert str(folder) not in str(side) and "cwd" not in session
            loaded = await a.agents.owner_call(ref, "agent_session_read", {"kind": MODEL, "id": sid, "restore_workspace": True})
            assert loaded["resume_binding"] == {"context": {"mode": "gateway", "device": reference(net, a.device_id),
                                                           "workdir": str(folder.resolve())}}
            assert str(provider) not in str(loaded["resume_binding"])
            await a.agents.owner_call(ref, "agent_run_close", {"rid": opened["rid"]})
            reopened = await a.agents.owner_call(ref, "agent_run_open", {"kind": MODEL, "resume_id": sid,
                "permission": "readonly", "prompt": "continue in the same folder", **loaded["resume_binding"]})
            assert reopened.get("rid"), reopened
            await a.agents.owner_call(ref, "agent_run_close", {"rid": reopened["rid"]})
        finally:
            await a.stop()
            await b.stop()
            a.agents.host.close()
            b.agents.host.close()
            server.should_exit = True
            await asyncio.wait_for(job, 12)

    asyncio.run(scenario())
