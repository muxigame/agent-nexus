"""Attribution is server-derived, scoped and exposed only as low-detail summaries."""
from __future__ import annotations

import asyncio

import httpx

from agent_nexus.agents import sidebar
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app


def test_source_authorization_and_pagination_never_expose_directory():
    network = "peer." + "a" * 64 + "." + "b" * 64
    mine, foreign = sidebar.LOCAL_ACTOR, sidebar.gateway_actor({"role": "owner", "device": None}, "https://one.invalid")
    rows = [{"kind": "claude", "id": str(i), "title": f"mine-{i}", "cwd": "/private/workspace",
             "context": {"workdir": "/somewhere"}, "files": ["/private/transcript"]} for i in range(51)]
    facts = {("claude", str(i)): {"author": mine} for i in range(51)}
    rows += [{"kind": "codex", "id": i, "title": i, "native_origin": origin} for i, origin in (
        ("terminal", "cli"), ("desktop", "desktop"), ("old", "cli"), ("other", None), ("peer", None))]
    facts.update({("codex", "other"): {"author": foreign}, ("codex", "peer"): {"peer_owner": network},
                  ("codex", "old"): {"managed": True}})
    first = sidebar.page(rows, facts, {"source": "mine"}, actor=mine, can_read_external=True)
    assert len(first["sessions"]) == 40 and first["next"] == 40
    last = sidebar.page(rows, facts, {"source": "mine", "cursor": first["next"]}, actor=mine)
    assert len(last["sessions"]) == 11 and last["next"] is None
    assert "/private" not in str(first) and "/somewhere" not in str(first) and mine not in str(first)
    for source, id in (("desktop", "desktop"), ("cli", "terminal"), ("unknown", "old"), ("other", "other")):
        assert sidebar.page(rows, facts, {"source": source}, actor=mine)["sessions"] == []
        allowed = sidebar.page(rows, facts, {"source": source}, actor=mine, can_read_external=True)
        assert [item["id"] for item in allowed["sessions"]] == [id]
    assert [s["id"] for s in sidebar.page(rows, facts, {}, peer_owner=network)["sessions"]] == ["peer"]
    assert sidebar.page(rows, facts, {}, peer_owner=network.replace("a" * 64, "c" * 64))["sessions"] == []
    assert sidebar.page(rows, facts, {}, actor=sidebar.gateway_actor({"role": "owner"}, "https://other.invalid"))["sessions"] == []


def test_sidebar_http_derives_this_installation_without_trusting_body(tmp_path, monkeypatch):
    app = build_app(Supervisor(tmp_path))
    runtime = app.app.state.peer_runtime
    host = runtime.agents.host
    mine = sidebar.LOCAL_ACTOR
    wrong = sidebar.gateway_actor({"role": "device", "device": "friend"}, "https://central.invalid")
    host.meta.set("claude", "mine", author=mine)
    host.meta.set("claude", "theirs", author=wrong)
    host.meta.set("claude", "old", managed=True)
    # A later participant does not gain authorship by reopening an existing run or editing meta.
    host.meta.set("claude", "theirs", author=mine)
    assert host.meta.get("claude", "theirs")["author"] == wrong

    async def listed(_, *, only_keys=None):
        return {"sessions": [{"kind": "claude", "id": sid, "title": sid, "cwd": "/not-a-summary-field"}
                             for sid in ("mine", "theirs", "old") if only_keys is None or f"claude:{sid}" in only_keys]}
    monkeypatch.setattr(host, "agent_sessions", listed)

    async def scenario():
        headers = {"X-ANX": "1"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
                                     base_url="http://127.0.0.1:8399") as http:
            data = {"source": "mine", "_session_identity": {"role": "owner"}, "actor": wrong}
            answer = await http.post("/api/agents/local/agent_sidebar", json=data, headers=headers)
            assert answer.status_code == 200
            assert [row["id"] for row in answer.json()["sessions"]] == ["mine"]
            assert "not-a-summary-field" not in answer.text
            unknown = await http.post("/api/agents/local/agent_sidebar", json={"source": "unknown"}, headers=headers)
            assert [row["id"] for row in unknown.json()["sessions"]] == ["old"]
            refused = await http.post("/api/agents/local/agent_sidebar", json={"source": []}, headers=headers)
            assert refused.json()["code"] == "bad_sidebar_filter"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.0.2.2", 1)),
                                     base_url="http://127.0.0.1:8399") as remote:
            refused = await remote.post("/api/agents/local/agent_sidebar", json={"source": "other"}, headers=headers)
            assert refused.json()["sessions"] == []
    try:
        asyncio.run(scenario())
    finally:
        host.close()


def test_central_uses_verified_device_not_caller_stamp_or_shared_owner(monkeypatch):
    import json
    from types import SimpleNamespace

    from starlette.requests import Request
    from agent_nexus.agents.hub import remote_handlers
    from agent_nexus.agents_bridge import AgentsBridge

    stored = []
    gateway = "https://central.invalid"

    async def base(args):
        stored.append(("base", None))
        return {"ok": True}

    async def open_as(args, *, author=None):
        stored.append(("new", author))
        assert "_session_identity" not in args
        return {"ok": True}

    async def list_as(args, *, actor=None, can_read_external=False):
        stored.append(("list", actor, can_read_external))
        return {"sessions": [], "available": True}

    host = SimpleNamespace(agent_run_open=open_as, agent_sidebar=list_as)
    handlers = remote_handlers({"agent_run_open": base, "agent_info": base, "agent_run_send": base},
                               allow_full=False, session_identity=lambda mark: sidebar.gateway_actor(mark, gateway),
                               session_hub=host)
    gateway_bridge = object.__new__(AgentsBridge)
    actor = ["authenticated-device"]

    async def caller(req):
        return actor[0], None

    async def forward(op, params):
        return await handlers[op](params)

    gateway_bridge._caller = caller
    gateway_bridge._peer = lambda _: SimpleNamespace(call=forward)

    async def send(op):
        raw = json.dumps({"_session_identity": {"role": "device", "device": "spoofed", "start": True}}).encode()

        async def receive():
            return {"type": "http.request", "body": raw}

        return await gateway_bridge.call(Request({"type": "http", "headers": [(b"x-anx-chat", b"1")],
                                                  "path_params": {"device_id": "host", "op": op}}, receive))

    async def scenario():
        assert (await send("agent_run_open")).status_code == 200
        assert (await send("agent_sidebar")).status_code == 200
        authorized = sidebar.gateway_actor({"role": "device", "device": actor[0]}, gateway)
        assert stored == [("new", authorized), ("list", authorized, False)]
        actor[0] = None  # gateway owner login is shared; it is not a verified individual initiator
        await send("agent_run_open")
        assert stored[-1] == ("base", None)
        await send("agent_sidebar")
        assert stored[-1] == ("list", sidebar.gateway_actor({"role": "owner"}, gateway), True)

    asyncio.run(scenario())


def test_native_source_labels_and_owned_scan_do_not_read_unrelated_transcripts(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from agent_nexus.agents import sessions

    own = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    unrelated = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    defined = {"codex": SimpleNamespace(label="Codex", session_globs=[".codex/sessions/*.jsonl"])}
    directory = tmp_path / ".codex" / "sessions"
    directory.mkdir(parents=True)
    for sid, source, origin in ((own, "cli", "codex_cli_rs"), (unrelated, "desktop", "Codex Desktop")):
        path = directory / f"rollout-{sid}.jsonl"
        records = [{"type": "session_meta", "payload": {"id": sid, "source": source, "originator": origin}},
                   {"type": "event_msg", "payload": {"type": "user_message", "message": "fixture title"}}]
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    parsed = sessions.discover(defined, tmp_path)
    assert {s["id"]: s["native_origin"] for s in parsed} == {own: "cli", unrelated: "desktop"}
    underlying = sessions._summaries

    def observe(kind, path, *args):
        assert unrelated[:8] not in path.name, "mine must not open another origin's transcript"
        return underlying(kind, path, *args)

    monkeypatch.setattr(sessions, "_summaries", observe)
    focused = sessions.discover(defined, tmp_path, only_keys={f"codex:{own}"})
    assert [s["id"] for s in focused] == [own]

    gemini = tmp_path / ".gemini" / "tmp" / "project" / "chats"
    gemini.mkdir(parents=True)
    defined = {"gemini": SimpleNamespace(label="Gemini", session_globs=[".gemini/tmp/*/chats/*.json"])}
    for sid in (own, unrelated):
        (gemini / f"session-2026-12-17T00-10-{sid[:8]}.json").write_text(
            json.dumps({"sessionId": sid, "messages": [{"type": "user", "content": "gemini fixture"}]}), encoding="utf-8")
    focused = sessions.discover(defined, tmp_path, only_keys={f"gemini:{own}"})
    assert [s["id"] for s in focused] == [own]


def test_fork_keeps_original_author_boundary(tmp_path, monkeypatch):
    from types import SimpleNamespace

    app = build_app(Supervisor(tmp_path))
    host = app.app.state.peer_runtime.agents.host
    assert host is not None
    author = sidebar.LOCAL_ACTOR
    other = "f" * 64
    host.meta.set("claude", "root", author=author)
    monkeypatch.setattr(host, "_chosen_meta", lambda *_: {})
    monkeypatch.setattr(host, "_run_key", lambda *_: None)

    def opened(identifier, initiator):
        return SimpleNamespace(kind="claude", session_id=identifier, rid="fixture-rid", address=None,
                               opts=SimpleNamespace(resume_id="root"), adapter=SimpleNamespace(forked_from="root"),
                               context={"author": initiator})

    try:
        host._on_session(opened("my-fork", author))
        host._on_session(opened("not-mine", other))
        assert host.meta.get("claude", "my-fork")["author"] == author
        assert host.meta.get("claude", "my-fork")["forked_from"] == "root"
        assert "author" not in host.meta.get("claude", "not-mine")
        assert host.meta.get("claude", "root")["author"] == author
    finally:
        host.close()
