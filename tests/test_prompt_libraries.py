"""Shared template scope, signatures, owner CAS and actual TLS executions."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from agent_nexus.agents import prompt_library as words
from agent_nexus.agents.api.keys import origin_of
from agent_nexus.agents_bridge import AgentsBridge
from agent_nexus.federation import Hub
from agent_nexus.gateway import Gateway
from agent_nexus.peer_agents import reference
from agent_nexus.peer_trust import PeerError
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app


def candidate(text="assistant scope: $owner", preset="assistant"):
    return {"version": 1, "fragments": [{"id": "custom", "text": text}, {"id": "nexus_mcp", "text": "disable", "enabled": False}],
            "presets": [{"id": preset, "name": preset, "enabled": {"nexus_mcp": False}}]}


def edited(current, text="assistant scope: $owner", preset="assistant"):
    return {"revision": current["revision"], "digest": current["digest"], "doc": candidate(text, preset),
            **({"authority": current["authority"]} if "authority" in current else {})}


def test_cas_never_merges_private_fields_and_protects_the_runtime_explanation(tmp_path):
    first = words.Book("gateway", tmp_path / "first.json")
    other = words.Book("gateway", tmp_path / "other.json")
    initial, separate = first.read(initialize=True), other.read(initialize=True)
    assert initial["authority"] != separate["authority"] and initial["digest"] == separate["digest"]
    with pytest.raises(words.LibraryError, match="未同步"):
        words.resolve(separate, words.ref(initial, "default"))
    # Placeholder usernames keep these synthetic absolute paths safe to publish.
    for bad in ("open C:/Users/example/key.env", "api_key: sk-proj-testkeyfake_1234567890", "path = /home/example/private"):
        with pytest.raises(words.LibraryError) as refused:
            first.save(edited(initial, bad))
        assert refused.value.code == "private_content"
    result = first.save(edited(initial))
    assert result["revision"] == 2
    assert next(f for f in result["fragments"] if f["id"] == "nexus_mcp")["text"] == "$mcp_hint"
    assert next(p for p in result["presets"] if p["id"] == "assistant")["enabled"]["nexus_mcp"] is True
    with pytest.raises(words.LibraryError, match="未同步"):
        first.save(edited(initial, "stale edit"))
    with pytest.raises(words.LibraryError, match="预设不存在"):
        words.resolve(result, words.ref(result, "nonexistent"), "nonexistent")
    assert words.Book("gateway", tmp_path / "first.json").read() == first.read()
    assert "$owner" in str(result) and "stale edit" not in str(result)


def test_gateway_devices_read_while_owner_auth_is_required_to_write(tmp_path):
    async def scenario():
        gateway = Gateway(Hub())
        prompt = gateway.prompt_book
        device = SimpleNamespace(agent_id="fixture-device", locked=False)
        gateway.hub.peers[device.agent_id] = device
        initial = await gateway.hub_call(device, {"op": "prompt_library_get", "args": {}})
        assert not initial["writable"] and initial["revision"] == 1
        ok = [False]

        async def owner(_request):
            return "cookie" if ok[0] else None

        bridge = object.__new__(AgentsBridge)
        bridge.console = SimpleNamespace(owner=owner, facade=gateway, unauthorized=lambda: http_unauthorized())

        async def send():
            async def body():
                return {"type": "http.request", "body": json.dumps(edited(initial)).encode()}
            return await bridge.prompt_library(Request({"type": "http", "method": "POST", "headers": [],
                                                        "path_params": {"action": "save"}}, body))

        from starlette.responses import JSONResponse
        def http_unauthorized():
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        assert (await send()).status_code == 401
        assert prompt.read()["revision"] == 1
        ok[0] = True
        assert (await send()).status_code == 200
        assert (await gateway.hub_call(device, {"op": "prompt_library_get", "args": {}}))["revision"] == 2
        device.locked = True
        assert "fragments" not in await gateway.hub_call(device, {"op": "prompt_library_get", "args": {}})

    asyncio.run(scenario())


def test_signed_independent_same_network_pin_and_run_on_the_provider(tmp_path, monkeypatch):
    async def scenario():
        sett = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}
        root_paths = [tmp_path / x for x in ("owner", "provider", "delegated")]
        for path in root_paths:
            path.mkdir()
        apps = [build_app(Supervisor(path)) for path in root_paths]
        source, provider, child = [app.app.state.peer_runtime for app in apps]

        reqs = []
        model, fake, endpoint = "api:test/demo", "local-only-test-credential", "https://fixture.invalid/v1"

        async def inference(req):
            assert req.headers["Authorization"] == "Bearer " + fake
            reqs.append(json.loads(req.content))
            reply = {"choices": [{"delta": {"content": "fixture reply"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="data: " + json.dumps(reply) + "\n\ndata: [DONE]\n\n")

        try:
            for r in (source, provider, child):
                await r.prepare(dict(sett))
                r.config["contacts"] = [f"anx+tls://127.0.0.1:{r.listener[1]}"]
            one = source.store.create("网一")
            await provider.service.join(source.store.invite(one, source.contacts, can_invite=True))
            await child.service.join(provider.store.invite(one, provider.contacts))
            two = child.store.create("网二")
            await provider.service.join(child.store.invite(two, child.contacts))
            first = await source.prompts.read(one)
            owner_book, _, _ = await source.prompts.book(one)
            signed_initial = owner_book.exact()
            newer = await source.prompts.save(one, edited(first))
            assert (await provider.prompts.read(one))["digest"] == newer["digest"]
            assert (await child.prompts.read(one))["revision"] == 2  # delegated pull via provider, not the central gateway
            other = await child.prompts.save(two, edited(await child.prompts.read(two), "isolated network two"))
            assert other["digest"] != newer["digest"]
            assert "isolated network two" not in str(await provider.prompts.read(one))
            assert "assistant scope" not in str(await provider.prompts.read(two))
            with pytest.raises(words.LibraryError, match="所有者"):
                await provider.prompts.save(one, edited(newer))
            with pytest.raises(words.LibraryError, match="其他网络"):
                await provider.prompts.for_run(two, words.ref(newer, "assistant"))
            with pytest.raises(PeerError):
                await source.prompts.hosted(one, await asyncio.to_thread(child.store.identity), {"read": True, "hops": 1})
            replica, _, _ = await provider.prompts.book(one)
            with pytest.raises(words.LibraryError, match="回退"):
                replica.accept(signed_initial)
            tampered = {**await asyncio.to_thread(replica.exact), "revision": 9}
            with pytest.raises(words.LibraryError, match="签名"):
                replica.accept(tampered)
            provider.agents.host.api.config.save({"id": "test", "label": "Demo", "protocol": "openai", "base_url": endpoint,
                                                  "models": ["demo"]})
            provider.agents.host.api.keys.set("test", fake, origin=origin_of(endpoint))
            provider.agents.host.api.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(inference))
            provider.store.configure_models(one, [model])
            provider.store.configure_models(one, [model], source.device_id)
            target = reference(one, provider.device_id)
            params = {"kind": model, "prompt": "client message", "context": {"mode": "direct"},
                      "prompt_ref": words.ref(newer, "assistant")}
            value = await source.agents.owner_call(target, "agent_run_open", params)
            assert value.get("rid"), value
            async with asyncio.timeout(6):
                while not reqs:
                    await asyncio.sleep(.03)
            assert "assistant scope: 用户" in str(reqs[0]["messages"][0])
            assert fake not in str(value)
            await source.agents.owner_call(target, "agent_run_close", {"rid": value["rid"]})
            current = await source.prompts.save(one, edited(newer, "second version"))
            with pytest.raises(PeerError, match="已更新"):
                await source.agents.owner_call(target, "agent_run_open", params)
            assert len(reqs) == 1
            assert (await provider.prompts.read(one))["revision"] == current["revision"]
            source.store.revoke(one, provider.device_id)
            await source.prompts.save(one, edited(current, "after revocation, provider must not receive this"))
            still = await provider.prompts.read(one)
            assert still["stale"] and still["revision"] == 3
            assert "after revocation" not in str(still)
            await source.stop()
            assert (await provider.prompts.read(one))["stale"] is True
            assert (await child.prompts.read(one))["revision"] == 3
            # Same unchanged cache digest on all recipients when the owner is offline, never accepts edits.
            with pytest.raises(words.LibraryError, match="所有者"):
                await child.prompts.save(one, edited(current))
        finally:
            for r in (source, provider, child):
                await r.stop()
                r.agents.host.close()

    asyncio.run(scenario())


def test_gateway_prompt_is_rendered_on_worker_and_not_replaced_mid_run(tmp_path):
    async def scenario():
        gateway = Gateway(Hub())
        initial = gateway.prompt_book.read(initialize=True)
        first = gateway.prompt_book.save(edited(initial, "pinned template for $agent"))
        device = SimpleNamespace(agent_id="running-device", locked=False)
        gateway.hub.peers[device.agent_id] = device
        app = build_app(Supervisor(tmp_path))
        host = app.app.state.peer_runtime.agents.host

        async def official(op, args):
            if op == "prompt_library_get":
                return await gateway.hub_call(device, {"op": op, "args": args})
            return None

        used = []
        async def infer(req):
            used.append(json.loads(req.content))
            result = {"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text="data: " + json.dumps(result) + "\n\ndata: [DONE]\n\n")

        async def until(n):
            async with asyncio.timeout(6):
                while len(used) < n:
                    await asyncio.sleep(.05)

        host.gateway = official
        host.api.config.save({"id": "fixture", "base_url": "https://model.invalid/v1", "protocol": "openai", "models": ["demo"]})
        host.api.keys.set("fixture", "local-test-only-key", origin=origin_of("https://model.invalid/v1"))
        host.api.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(infer))
        host.prompts.save(candidate("private-device-only-template"))
        kind = "api:fixture/demo"
        base = {"kind": kind, "prompt": "first round", "prompt_ref": words.ref(first, "assistant")}
        try:
            answer = await host.agent_run_open(base)
            assert answer.get("rid"), answer
            await until(1)
            rid = answer["rid"]
            async with asyncio.timeout(6):
                while host.runs.runs[rid].busy:
                    await asyncio.sleep(.03)
            gateway.prompt_book.save(edited(first, "updated template"))
            sent = await host.handlers()["agent_run_send"]({"rid": rid, "prompt": "second round"})
            assert "error" not in sent, sent
            await until(2)
            assert all("pinned template" in str(row) and "updated template" not in str(row) and
                       "private-device-only-template" not in str(row) for row in used)
            assert (await host.agent_run_open(base))["code"] == "prompt_revision_changed"
        finally:
            host.close()

    asyncio.run(scenario())


def test_standalone_local_console_can_choose_a_joined_network_without_a_gateway(tmp_path, monkeypatch):
    async def scenario():
        app = build_app(Supervisor(tmp_path))
        runtime = app.app.state.peer_runtime
        net = runtime.store.create("Independent")
        starts = []

        async def opened(params, *, author=None, shared_prompt=None):
            starts.append((params, shared_prompt))
            return {"rid": "isolated"}

        monkeypatch.setattr(runtime.agents.host, "agent_run_open", opened)
        headers = {"X-ANX": "1", "X-ANX-Chat": "1"}
        root = f"/api/agents/prompt-libraries/{net}"
        try:
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8399",
                    transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 2000))) as web:
                scopes = (await web.get("/api/agents/prompt-libraries")).json()
                assert not scopes["gateway"] and scopes["networks"][0]["id"] == net
                initial = (await web.get(root + "/read")).json()
                saved = (await web.post(root + "/save", headers=headers, json=edited(initial))).json()
                spec = {"kind": "claude", "prompt_ref": words.ref(saved, "assistant"), "prompt": "fixture"}
                assert (await web.post("/api/agents/local/agent_run_open", headers=headers, json=spec)).json()["rid"] == "isolated"
                assert "prompt_ref" not in starts[0][0] and starts[0][1]["preset"] == "assistant"
                spec["prompt_ref"]["scope"] = "b" * 64
                denied = await web.post("/api/agents/local/agent_run_open", headers=headers, json=spec)
                assert denied.json()["code"] == "prompt_scope" and len(starts) == 1
        finally:
            runtime.agents.host.close()

    asyncio.run(scenario())


def test_trusted_prompt_write_is_opt_in_and_exact_peer_scoped():
    from agent_nexus.federation import Peer

    async def scenario():
        gateway = Gateway(Hub())
        prompt = gateway.prompt_book

        def arrive(ident, proof="invite", *, reported=True):
            peer=Peer(ident,None,{})
            peer.enrolled_via=proof
            peer.lock_reported=reported
            gateway.store.device_connected(ident,hostname=None,features=[],device=None,enrolled_via=proof)
            gateway.hub.peers[ident]=peer
            return peer

        async def get(peer):
            return await gateway.hub_call(peer,{"op":"prompt_library_get","args":{}})

        async def update(peer,base,action="save"):
            return await gateway.hub_call(peer,{"op":"prompt_library_manage","args":{
                "action":action,"data":edited(base,"isolation: test template") if action=="save"
                else {"doc":candidate(),"preset":"assistant","context":{}}}})

        peer=arrive("private")
        initial=await get(peer)
        assert initial["writable"] is False and (await update(peer,initial))["code"]=="forbidden"
        gateway.prompt_library_trusted_devices=True
        assert (await get(peer))["writable"]
        for denied in (None,arrive("shared","legacy_env"),arrive("unreported",reported=False)):
            assert (await update(denied,initial))["code"]=="forbidden"
        peer.locked=True
        assert (await update(peer,initial))["code"]=="forbidden"
        peer.locked=False
        assert "text" in await update(peer,initial,"preview")
        changed=await update(peer,initial)
        assert changed["revision"]==2 and prompt.read()["digest"]==changed["digest"]
        assert (await update(peer,initial))["code"]=="prompt_revision_changed"
        replacement=arrive("private")
        assert (await update(peer,changed))["code"]=="forbidden"
        gateway.store.revoke_device("private")
        assert (await update(replacement,changed))["code"]=="forbidden"
        checks=iter([True,False])
        with pytest.raises(words.LibraryError,match="权限已改变"):
            prompt.save(edited(changed,"denied at commit"),allowed=lambda:next(checks))
        assert prompt.read()["revision"]==2

    asyncio.run(scenario())


def test_current_mode_manager_http_pins_both_libraries(tmp_path, monkeypatch):
    from agent_nexus import features, paths
    from agent_nexus.federation import Peer

    async def scenario():
        config=paths.write_path(tmp_path)
        app=build_app(Supervisor(tmp_path))
        runtime=app.app.state.peer_runtime
        hub=app.app.state.hub
        gateway=Gateway(Hub())
        peer=Peer("private",None,{})
        peer.enrolled_via="invite"
        peer.lock_reported=True
        gateway.store.device_connected("private",hostname=None,features=[],device=None,enrolled_via="invite")
        gateway.hub.peers["private"]=peer
        gateway.prompt_library_trusted_devices=True

        async def rpc(op,args,**kwargs):
            return await gateway.hub_call(peer,{"op":op,"args":args})

        monkeypatch.setattr(hub,"call",rpc)
        prefix="/api/agents/prompt-library-active/"
        headers={"X-ANX":"1"}
        def bind(entry):
            return {**headers,"X-ANX-Prompt-Binding":entry["binding"]}
        def selected_cloud(on):
            config.write_text(json.dumps({"cloud":{"enabled":True,"url":"https://fixture.invalid","agent_id":"private"}} if on else {}))
        try:
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8399",transport=httpx.ASGITransport(app=app,
                    client=("127.0.0.1",2000))) as web:
                assert (await web.get(prefix+"scope")).status_code==403
                local=(await web.get(prefix+"scope",headers=headers)).json()
                assert local["scope"]=="local"
                start=(await web.get(prefix+"read",headers=bind(local))).json()
                assert start["writable"] and "authority" not in start
                original=await web.post(prefix+"save",headers=bind(local),json={
                    "fragments":[{"id":"same","title":"同名","text":"私人模板"}],"presets":[]})
                assert original.status_code==200
                selected_cloud(True)
                hub._send=object()
                hub.features=frozenset((features.HUB_CALL,features.PROMPT_LIBRARY))
                hub.connection_id="synthetic-1"
                chosen=(await web.get(prefix+"scope",headers=headers)).json()
                assert chosen["scope"]=="gateway"
                assert (await web.post(prefix+"save",headers=bind(local),json={})).json()["code"]=="prompt_scope"
                current=(await web.get(prefix+"read",headers=bind(chosen))).json()
                assert current["writable"] and current["authority"]
                write=edited(current,"共享模板")
                assert (await web.post(prefix+"save",headers=bind(chosen),json=write)).status_code==200
                hub.connection_id="synthetic-2"
                assert (await web.post(prefix+"save",headers=bind(chosen),json=write)).json()["code"]=="prompt_scope"
                hub._send=None
                unavailable=(await web.get(prefix+"scope",headers=headers)).json()
                assert unavailable["scope"]=="gateway"
                assert (await web.get(prefix+"read",headers=bind(unavailable))).status_code==409
                selected_cloud(False)
                local=(await web.get(prefix+"scope",headers=headers)).json()
                again=(await web.get(prefix+"read",headers=bind(local))).json()
                assert next(f for f in again["fragments"] if f["id"]=="same")["text"]=="私人模板"
        finally:
            runtime.agents.host.close()

    asyncio.run(scenario())
