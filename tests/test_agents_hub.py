"""AgentHub (agent_nexus/agents/hub.py): the agents/1 handlers end to end with fake CLIs (docs/agent-chat.md §13).

No real claude / codex / dsh / gemini runs: PATH holds only /bin/sh shims that start
tests/fixtures/fake_agents/hub_cli.py, and agent_cli's extra install folders are hidden.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import pytest

from agent_nexus import agent_cli
from agent_nexus.agents import hub as hub_mod
from agent_nexus.agents import model_catalog, registry, sessions
from agent_nexus.agents.hub import OPS, AgentHub

FAKES = Path(__file__).parent / "fixtures" / "fake_agents"
SESSIONS_HOME = Path(__file__).parent / "fixtures" / "agent_sessions" / "home"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are /bin/sh shims")


def shim(folder: Path, name: str, kind: str) -> Path:
    path = folder / name
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKES / "hub_cli.py"}" {kind} "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


class FakeGateway:
    """``hub_call`` to a gateway: hands out a handle and address, or (``away``) is not there."""

    def __init__(self, away: bool = False, scratch: dict | None = None):
        self.away = away
        #: device id -> the target AgentHub that answers agent_scratch for it (None: an old gateway / device)
        self.scratch = scratch or {}
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, op: str, args: dict):
        self.calls.append((op, dict(args)))
        if self.away:
            return None
        if op == "agent_scratch":
            target = self.scratch.get(args.get("device_id"))
            if target is None:
                return None  # "unsupported hub_call op" on an old gateway: _gateway_call gives None
            return await target.handlers()["agent_scratch"]({"op": args["op"], "key": args["key"], "from": "pc-1"})
        name = args.get("name") or f"{args['kind']}-{os.path.basename(args['workdir'])}"
        return {"workspace_id": f"h-{len(self.calls)}", "agent_id": args["device_id"], "workspace": "default",
                "path": args["workdir"], "address": f"{name}@pc-1", "address_display": f"{name}@笔记本",
                "display_name": "笔记本", "device_display": "笔记本"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    shutil.copytree(SESSIONS_HOME, home)
    (home / "proj").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim(bin_dir, "codex", "codex")
    shim(bin_dir, "claude", "claude")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    for key in ("CODEX_HOME", "DSH_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_CLI_HOME", "ANTHROPIC_API_KEY",
                "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "CODEX_API_KEY",
                "NPM_CONFIG_PREFIX"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [])
    registry.invalidate()
    sessions.clear_cache()
    root = tmp_path / "root"
    root.mkdir()
    return {"home": home, "root": root, "bin": bin_dir, "tmp": tmp_path}


def make_hub(box, gateway=None) -> AgentHub:
    return AgentHub(box["root"], gateway=gateway, workspaces=list,
                    device=lambda: {"id": "pc-1", "name": "笔记本", "gateway": "https://gw.example"})


@pytest.fixture
def hub(box):
    instance = make_hub(box, FakeGateway())
    yield instance
    instance.close()


async def read_until(handlers, rid: str, pred, timeout: float = 15.0) -> list[dict]:
    events, cursor = [], 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred(events):
            return events
        result = await handlers["agent_run_read"]({"rid": rid, "cursor": cursor, "wait": 1})
        assert "error" not in result, result
        events += result["events"]
        cursor = result["cursor"]
    raise AssertionError(f"timed out: {json.dumps(events, ensure_ascii=False)[:3000]}")


def turns_ended(count: int):
    return lambda events: sum(1 for e in events if e["type"] == "status" and e["state"] in ("done", "failed", "stopped")) >= count


# ---------------------------------------------------------------------------------------------- the table

async def test_handlers_are_exactly_the_spec_ops_and_never_raise(hub):
    handlers = hub.handlers()
    assert tuple(handlers) == OPS
    assert set(OPS) == {
        "agent_info", "agent_install", "agent_install_job", "agent_sessions", "agent_sidebar", "agent_session_read",
        "agent_session_meta", "agent_run_open", "agent_run_send", "agent_run_read", "agent_run_answer",
        "agent_run_stop", "agent_run_close", "agent_run_list", "agent_dirs", "agent_prompts", "agent_prompt_save",
        "agent_prompt_preview", "agent_tmp_list", "agent_tmp_clean", "agent_models",
        # §16.7: a model the CLI in use does not list; which install of a CLI to use
        "agent_model_check", "agent_binary_use",
        # §17: paths named in messages
        "agent_file_stat", "agent_file_read",
        # §20: slash commands
        "agent_commands",
        # §18: attachments
        "agent_attach_begin", "agent_attach_put", "agent_attach_drop",
        # §8: a session's folder on the device a gateway run works on
        "agent_scratch",
        # §16.4: API providers
        "agent_api_providers", "agent_api_provider_save", "agent_api_provider_delete", "agent_api_key_set",
        "agent_api_test", "agent_api_models",
        # local multi-account model proxy pool
        "model_proxy_status", "model_proxy_account_save", "model_proxy_account_import",
        "model_proxy_account_remove", "model_proxy_account_login", "model_proxy_account_refresh",
        "model_proxy_account_quota", "model_proxy_totp", "model_proxy_oxylabs_save",
        "model_proxy_oxylabs_clear", "model_proxy_server_start", "model_proxy_server_stop",
        "model_proxy_token_rotate"}
    assert hub_mod.FEATURE == "agents/1"
    for op, handler in handlers.items():
        for params in (None, {}, {"rid": "nope", "kind": 5, "id": [], "path": 7, "job_id": None}):
            result = await handler(params)
            assert isinstance(result, dict), op
            if "error" in result:
                assert isinstance(result["error"], str) and result.get("code"), (op, result)
    assert (await handlers["agent_run_read"]({"rid": "nope"}))["code"] == "not_found"
    assert (await handlers["agent_session_read"]({}))["code"] == "bad_request"
    assert (await handlers["agent_install_job"]({"job_id": "ij_x"}))["code"] == "not_found"


def test_call_timeouts_follow_the_long_poll():
    assert hub_mod.call_timeout("agent_run_read", {"wait": 20}) == 30
    assert hub_mod.call_timeout("agent_run_read", {"wait": 999}) == 30
    assert hub_mod.call_timeout("agent_run_read", {"wait": "x"}) == 10
    assert hub_mod.call_timeout("agent_run_open", {}) >= 30


# ---------------------------------------------------------------------------------------------- CLIs

async def test_info_reports_installed_clis_and_install_problems(hub, box):
    handlers = hub.handlers()
    info = await handlers["agent_info"]({"fresh": True})
    agents = {a["kind"]: a for a in info["agents"]}
    assert set(agents) >= {"claude", "codex", "dsh", "gemini"}
    codex = agents["codex"]
    assert codex["installed"] and codex["version"] == "2.3.4" and codex["login"] == "ok"
    assert codex["path"] == str(box["bin"] / "codex")
    assert agents["claude"]["installed"] and agents["claude"]["login"] == "ok"
    assert not agents["gemini"]["installed"] and agents["gemini"]["install"] is None
    assert info["device"]["name"] == "笔记本" and info["home"] == str(box["home"])
    only = await handlers["agent_info"]({"kind": "codex"})
    assert [a["kind"] for a in only["agents"]] == ["codex"]
    assert (await handlers["agent_info"]({"kind": "nope"}))["code"] == "unknown_kind"
    # no npm on PATH: gemini has no official installer, so a clear error instead of a failing job
    failed = await handlers["agent_install"]({"kind": "gemini"})
    assert failed["code"] in ("npm_missing", "node_missing", "no_installer") and "Node.js" in failed["error"]
    assert (await handlers["agent_install"]({"kind": "nope"}))["code"] == "unknown_kind"


# ---------------------------------------------------------------------------------------------- sessions

async def test_sessions_grouped_by_cli_read_and_managed(hub, box):
    handlers = hub.handlers()
    listed = await handlers["agent_sessions"]({})
    kinds = {s["kind"] for s in listed["sessions"]}
    assert {"claude", "codex"} <= kinds
    assert [g["kind"] for g in listed["groups"]][:2] == ["claude", "codex"]
    assert all("files" not in s for s in listed["sessions"]), "internal file lists stay on the device"
    claude = next(s for s in listed["sessions"] if s["id"] == "7f3c1e2a-5b4d-4c6e-8f90-1a2b3c4d5e6f")
    # the fixtures were recorded in /home/u/...: not on this machine, so never offered as a default workdir
    assert claude["cwd"] == "/home/u/proj" and claude["cwd_missing"] is True

    history = await handlers["agent_session_read"]({"kind": "claude", "id": claude["id"]})
    assert history["events"] and history["events"][-1]["type"] == "status"
    assert (await handlers["agent_session_read"]({"kind": "claude", "id": "missing"}))["code"] == "not_found"

    pinned = await handlers["agent_session_meta"]({"kind": "claude", "id": claude["id"], "pinned": True, "alias": "登录修复"})
    assert pinned["ok"] and pinned["pinned"]
    again = await handlers["agent_sessions"]({"kind": "claude"})
    assert again["sessions"][0]["id"] == claude["id"] and again["sessions"][0]["alias"] == "登录修复"
    assert {s["kind"] for s in again["sessions"]} == {"claude"}


# ---------------------------------------------------------------------------------------------- runs

async def test_codex_run_open_send_with_prompt_tmpdir_address_and_close(hub, box):
    handlers = hub.handlers()
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        work = str(box["home"] / "proj")
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "prompt": "hello",
                                                   "permission": "ask", "binary": "/bin/false",
                                                   "system_prompt": "ignored text"})
        assert "error" not in opened, opened
        rid = opened["rid"]
        assert opened["address"] == "codex-proj@笔记本" and opened["gateway"] and opened["mode"] == "direct"
        # the session's folder in the run-as HOME (a chosen project folder stays the cwd), our files in its .anx
        key = Path(opened["tmpdir"]).name
        assert opened["tmpdir"] == opened["chat_dir"] == str(box["home"] / ".agent-nexus" / "chats" / key)
        assert Path(opened["tmpdir"]).is_dir() and opened["scratch"] is False and key != rid
        assert not (Path(work) / ".anx").exists()
        events = await read_until(handlers, rid, turns_ended(1))
        assert events[-1]["state"] == "done"
        session_id = next(e["session_id"] for e in events if e.get("session_id"))

        first = json.loads(log.read_text().splitlines()[0])
        argv = first["argv"]
        assert first["prompt"] == "hello"
        assert argv[argv.index("-C") + 1] == work
        assert 'approval_policy="never"' in argv and "--ask-for-approval" not in argv
        dev = next(a for a in argv if a.startswith("developer_instructions="))
        text = json.loads(dev.split("=", 1)[1])
        assert "笔记本" in text and opened["tmpdir"] in text and work in text and "codex-proj@笔记本" in text
        assert "$" not in text.replace("$$", "")

        op, args = hub.gateway.calls[0]
        assert op == "agent_handle" and args == {"device_id": "pc-1", "workdir": work, "kind": "codex"}

        sent = await handlers["agent_run_send"]({"rid": rid, "prompt": "again"})
        assert sent["ok"]
        await read_until(handlers, rid, turns_ended(2))
        resumed = json.loads(log.read_text().splitlines()[1])["argv"]
        assert resumed[resumed.index("resume") + 1] == session_id

        listed = (await handlers["agent_run_list"]({}))["runs"]
        assert listed[0]["rid"] == rid and listed[0]["mode"] == "direct" and listed[0]["address"] == "codex-proj@笔记本"
        sessions_now = (await handlers["agent_sessions"]({"kind": "codex"}))["sessions"]
        assert not any(s["id"] == session_id for s in sessions_now) or \
            next(s for s in sessions_now if s["id"] == session_id)["running"]
        assert hub.meta.get("codex", session_id)["address"] == "codex-proj@笔记本"
        assert hub.meta.get("codex", session_id)["managed"] is True

        recent = (await handlers["agent_dirs"]({}))["recent"]
        assert recent[0]["path"] == work
        tmp = await handlers["agent_tmp_list"]({})
        entry = next(i for i in tmp["items"] if i["key"] == key)
        assert entry["active"] and entry["session"] == session_id and entry["kind"] == "codex"
        assert hub.meta.get("codex", session_id)["chat"] == key
        assert (await handlers["agent_tmp_clean"]({"key": key}))["code"] == "active"

        assert (await handlers["agent_run_close"]({"rid": rid}))["ok"]
        assert (await handlers["agent_run_read"]({"rid": rid}))["code"] == "not_found"
        closed = next(i for i in (await handlers["agent_tmp_list"]({}))["items"] if i["key"] == key)
        assert not closed["active"] and closed["closed_at"]
        assert "rid" not in hub.meta.get("codex", session_id)
        cleaned = await handlers["agent_tmp_clean"]({"rid": key})
        assert cleaned["removed"] == 1 and not Path(opened["tmpdir"]).exists()
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_resume_keeps_the_address_and_stop_interrupts(hub, box):
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    hub.meta.set("codex", "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b", address="fixer@笔记本")
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "prompt": "slow",
                                               "resume_id": "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"})
    assert opened["address"] == "fixer@笔记本"
    assert hub.gateway.calls[-1][1]["name"] == "fixer"
    rid = opened["rid"]
    await read_until(handlers, rid, lambda ev: any(e["type"] == "status" and e["state"] == "running" for e in ev))
    assert (await handlers["agent_run_stop"]({"rid": rid}))["ok"]
    events = await read_until(handlers, rid, turns_ended(1))
    assert events[-1]["state"] == "stopped"
    await handlers["agent_run_close"]({"rid": rid})


async def test_without_a_gateway_the_run_still_works_and_says_so(box):
    gateway = FakeGateway(away=True)
    hub = make_hub(box, gateway)
    try:
        handlers = hub.handlers()
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                   "prompt": "hi"})
        assert opened["address"] == "" and opened["gateway"] is False and "ask_user" in opened["note"]
        events = await read_until(handlers, opened["rid"], turns_ended(1))
        notes = [e for e in events if e["type"] == "status" and e.get("note")]
        assert notes and "无网关" in notes[0]["note"] and notes[0]["gateway"] is False
        assert events[-1]["state"] == "done"
        # gateway mode needs the gateway: refused clearly, nothing left behind
        refused = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                    "prompt": "hi", "context": {"mode": "gateway", "device": "pc-2",
                                                                                "workdir": "/srv/app"}})
        assert refused["code"] == "no_gateway"
        assert len(list((box["home"] / ".agent-nexus" / "chats").iterdir())) == 1
    finally:
        hub.close()


async def test_gateway_mode_binds_the_context_device_and_renders_its_fragment(hub, box):
    handlers = hub.handlers()
    log = box["tmp"] / "argv-gw.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                                   "context": {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}})
        assert opened["mode"] == "gateway" and opened["handle"]
        handle_call = next(args for op, args in hub.gateway.calls if op == "agent_handle")
        assert handle_call == {"device_id": "pc-2", "workdir": "/srv/app", "kind": "codex"}
        await read_until(handlers, opened["rid"], turns_ended(1))
        argv = json.loads(log.read_text().splitlines()[0])["argv"]
        text = json.loads(next(a for a in argv if a.startswith("developer_instructions=")).split("=", 1)[1])
        assert f'workspace_id="{opened["handle"]}"' in text and "/srv/app" in text
        # the CLI runs in the session's own folder, never in HOME or the folder the console sent
        assert opened["scratch"] and argv[argv.index("-C") + 1] == opened["chat_dir"] != str(box["home"] / "proj")
        assert f"当前目录 {opened['chat_dir']} 是本会话在 笔记本 上的草稿文件夹" in text and "笔记本 上的 /srv/app" in text
        # an old gateway (agent_scratch unknown): no target scratch folder, nothing said about one
        assert opened["target_scratch"] is None and "上的临时文件放到" not in text
        # the context travels with the run and its session (the chat restores it on reopen)
        listed = next(r for r in (await handlers["agent_run_list"]({}))["runs"] if r["rid"] == opened["rid"])
        assert listed["context"] == {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}
        session_id = listed["session_id"]
        assert hub.meta.get("codex", session_id)["context"] == {"device": "pc-2", "workdir": "/srv/app", "name": "笔记本"}
        assert hub.meta.get("codex", session_id)["chat"] == Path(opened["chat_dir"]).name
        # the folder was the other device's: the runner's base folder is not a "recent" one
        assert all(item["path"] != str(box["home"] / "proj") for item in (await handlers["agent_dirs"]({}))["recent"])
        await handlers["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_gateway_mode_connector_warning_and_codex_auto_approve(hub, box):
    handlers = hub.handlers()
    log = box["tmp"] / "argv-gw2.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    context = {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}
    try:
        # no Agent Nexus connector in codex's config: a clear warning, no approval overrides
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                                   "context": context})
        events = await read_until(handlers, opened["rid"], turns_ended(1))
        assert any(e["type"] == "error" and "MCP 连接器" in e.get("text", "") for e in events)
        await handlers["agent_run_close"]({"rid": opened["rid"]})
        # with one: codex exec gets it auto-approved (it can never ask)
        (box["home"] / ".codex").mkdir(exist_ok=True)
        (box["home"] / ".codex" / "config.toml").write_text('[mcp_servers.agent-nexus]\nurl = "https://gw/mcp"\n')
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                                   "context": context})
        await read_until(handlers, opened["rid"], turns_ended(1))
        argv = json.loads(log.read_text().splitlines()[-1])["argv"]
        assert 'mcp_servers.agent-nexus.default_tools_approval_mode="approve"' in argv
        await handlers["agent_run_close"]({"rid": opened["rid"]})
        # read-only runs never get it
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                                   "permission": "readonly", "context": context})
        await read_until(handlers, opened["rid"], turns_ended(1))
        argv = json.loads(log.read_text().splitlines()[-1])["argv"]
        assert not any("default_tools_approval_mode" in a for a in argv)
        await handlers["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)

def test_session_meta_keeps_a_gateway_context(box):
    from agent_nexus.agents.sessions import SessionMeta
    meta = SessionMeta(box["root"])
    meta.set("codex", "s-1", context={"device": "pc-2", "workdir": "/srv/app"}, managed=True)
    sessions = meta.apply([{"kind": "codex", "id": "s-1", "cwd": "/home/u"}, {"kind": "codex", "id": "s-2"}])
    assert sessions[0]["context"] == {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}
    assert "context" not in sessions[1]
    meta.set("codex", "s-1", context=None)  # resumed directly: cleared
    assert "context" not in meta.get("codex", "s-1")
    meta.set("codex", "s-1", context={"device": "", "workdir": "/x"})  # incomplete: not stored
    assert "context" not in meta.get("codex", "s-1")
    # the session folder's key is kept once set; the devices that made a scratch folder for it, newest last
    meta.set("codex", "s-1", chat="0123456789ab", scratch_on="pc-2")
    meta.set("codex", "s-1", chat="ffffffffffff", scratch_on="pc-3")
    meta.set("codex", "s-1", chat="../x", scratch_on="pc-2")
    entry = meta.get("codex", "s-1")
    assert entry["chat"] == "0123456789ab" and entry["scratch_on"] == ["pc-3", "pc-2"]
    meta.set("codex", "s-1", context={"device": "pc-2", "workdir": "/srv/app", "name": "Mac"})
    assert meta.apply([{"kind": "codex", "id": "s-1"}])[0]["context"]["name"] == "Mac"


async def test_open_refuses_bad_input_without_leaving_temp_folders(hub, box):
    handlers = hub.handlers()
    assert (await handlers["agent_run_open"]({"kind": "nope"}))["code"] == "unknown_kind"
    assert (await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["tmp"] / "missing")}))["code"] == "bad_workdir"
    outside = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["tmp"]), "prompt": "x"})
    assert outside["code"] == "workdir_not_allowed"
    gemini = await handlers["agent_run_open"]({"kind": "gemini", "workdir": str(box["home"]), "prompt": "x"})
    assert gemini["code"] == "not_installed"
    tmp = box["home"] / ".agent-nexus" / "chats"
    assert not tmp.exists() or not list(tmp.iterdir())


# ---------------------------------------------------------------------------------------------- prompts, dirs

async def test_prompts_and_dirs(hub, box):
    handlers = hub.handlers()
    doc = await handlers["agent_prompts"]({})
    assert {f["id"] for f in doc["fragments"]} >= {"identity", "workdir", "gateway"}
    preview = await handlers["agent_prompt_preview"]({"preset": "default", "context": {"kind": "codex", "mode": "direct"}})
    assert "笔记本" in preview["text"] and preview["segments"]
    saved = await handlers["agent_prompt_save"]({"fragment": {"id": "mine", "title": "我的", "text": "设备 $device_id"}})
    assert "error" not in saved
    preview = await handlers["agent_prompt_preview"]({"context": {"kind": "codex"}})
    assert "设备 pc-1" in preview["text"]

    root_view = await handlers["agent_dirs"]({})
    assert root_view["home"] == str(box["home"]) and root_view["path"] is None
    assert any(d["path"] == str(box["home"]) for d in root_view["dirs"])
    inside = await handlers["agent_dirs"]({"path": str(box["home"])})
    assert any(d["name"] == "proj" for d in inside["dirs"])
    assert (await handlers["agent_dirs"]({"path": str(box["tmp"])}))["code"] == "outside"


async def test_session_delete_is_refused_while_a_run_uses_it(hub, box):
    handlers = hub.handlers()
    session_id = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                               "resume_id": session_id})
    await read_until(handlers, opened["rid"], turns_ended(1))
    refused = await handlers["agent_session_meta"]({"kind": "codex", "id": session_id, "delete_file": True})
    assert refused["code"] == "busy"
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    deleted = await handlers["agent_session_meta"]({"kind": "codex", "id": session_id, "delete_file": True})
    assert deleted["ok"] and deleted["deleted"] >= 1


async def test_sweeper_starts_and_stops(hub):
    hub.start()
    await asyncio.sleep(0.2)
    assert hub._last_sweep > 0
    hub.close()
    assert hub._sweeper is None


# ---------------------------------------------------------------------------------------------- review fixes

async def test_refused_opens_never_ask_the_gateway_and_closed_runs_release_their_handle(hub, box):
    handlers = hub.handlers()
    await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["tmp"]), "prompt": "x"})
    await handlers["agent_run_open"]({"kind": "gemini", "workdir": str(box["home"]), "prompt": "x"})
    await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"]), "resume_id": "--yolo"})
    assert hub.gateway.calls == [], "no handle / address is handed out for a run that cannot start"
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi"})
    await read_until(handlers, opened["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    for _ in range(50):
        if hub.gateway.calls[-1][0] == "agent_release":
            break
        await asyncio.sleep(0.02)
    assert hub.gateway.calls[-1] == ("agent_release", {"workspace_id": opened["handle"]})


async def test_opening_a_session_that_already_runs_attaches_to_that_run(hub, box):
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    first = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "prompt": "hi"})
    events = await read_until(handlers, first["rid"], turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    again = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "resume_id": session_id,
                                              "prompt": "from another tab"})
    assert again["rid"] == first["rid"] and again["attached"] and again.get("sent")
    assert len(hub.runs.runs) == 1
    events = await read_until(handlers, first["rid"], turns_ended(2))
    assert any(e["type"] == "user" and e["text"] == "from another tab" for e in events)
    assert again["permission"] == "ask"
    # a window that merely opened the session (a reload, a stale run list) never changes the live run's mode (§5)
    stale = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "resume_id": session_id,
                                              "prompt": "from a stale tab", "permission": "readonly"})
    assert stale["attached"] and stale.get("sent") and stale["permission"] == "ask"
    assert hub.runs.runs[first["rid"]].permission == "ask"
    await read_until(handlers, first["rid"], turns_ended(3))
    # the owner changed the chip in that window: the message runs in the mode chosen there, and it is the session's
    stricter = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "resume_id": session_id,
                                                 "prompt": "read only", "permission": "readonly",
                                                 "permission_explicit": True})
    assert stricter["attached"] and stricter.get("sent") and stricter["permission"] == "readonly"
    assert hub.runs.runs[first["rid"]].permission == "readonly"
    assert stricter["permission_chosen"] == "readonly"
    await read_until(handlers, first["rid"], turns_ended(4))
    await handlers["agent_run_close"]({"rid": first["rid"]})
    assert hub.meta.get("codex", session_id)["permission"] == "readonly"


async def test_two_opens_of_one_session_at_once_start_one_cli(hub, box):
    # two tabs (or the cloud and the local console) resume the same session at the same moment (§5): the second open
    # waits for the first and attaches to its run instead of starting a second codex on the thread
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    first, second = await asyncio.gather(*(handlers["agent_run_open"](
        {"kind": "codex", "workdir": work, "resume_id": "race-thread-1", "prompt": text}) for text in ("one", "two")))
    assert "error" not in first, first
    assert len(hub.runs.runs) == 1 and first["rid"] == second["rid"], (first, second)
    assert second.get("attached") and second.get("code") in (None, "busy"), second
    assert not hub._open_locks, "the per-session locks are dropped once nobody waits"
    await read_until(handlers, first["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": first["rid"]})


@pytest.mark.parametrize("actor_matches", [True, False])
async def test_a_fork_moves_the_session_metadata_to_the_new_thread(hub, box, monkeypatch, actor_matches):
    locks = box["tmp"] / "locks"
    locks.mkdir()
    (locks / "busy-thread.lock").write_text("inf")  # the Codex desktop app holds this session
    monkeypatch.setenv("FAKE_CODEX_LOCKS", str(locks))
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    actor = "a" * 64
    source = actor if actor_matches else "b" * 64
    hub.meta.set("codex", "busy-thread", alias="我的会话", author=source)
    opened = await hub.agent_run_open({"kind": "codex", "workdir": work, "resume_id": "busy-thread",
                                      "prompt": "hi"}, author=actor)
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    assert any(e["type"] == "error" and e.get("code") == "thread_busy" for e in events)
    assert hub.meta.get("codex", "busy-thread")["rid"] == opened["rid"]
    sent = await handlers["agent_run_send"]({"rid": opened["rid"], "fork": True})
    assert sent.get("ok"), sent
    events = await read_until(handlers, opened["rid"], turns_ended(2))
    new = next(e["session_id"] for e in events if e.get("forked_from") == "busy-thread")
    assert new != "busy-thread" and hub._live_run("codex", new) is hub.runs.runs[opened["rid"]]
    assert hub._live_run("codex", "busy-thread") is None
    meta = hub.meta.get("codex", new)
    assert meta["rid"] == opened["rid"] and meta.get("managed") and meta.get("alias") == "我的会话"
    assert meta.get("forked_from") == "busy-thread", "the list nests the fork under its source (§3)"
    assert meta.get("author") == (actor if actor_matches else None)
    assert hub.meta.get("codex", "busy-thread")["author"] == source
    assert not hub.meta.get("codex", "busy-thread").get("rid"), "the old session is no longer this run's"
    # reopening the new id attaches to the run
    again = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "resume_id": new})
    assert again.get("attached") and again["rid"] == opened["rid"]
    await handlers["agent_run_close"]({"rid": opened["rid"]})


async def test_remote_callers_cannot_use_full_unless_allowed(hub, box):
    remote = hub_mod.remote_handlers(hub.handlers(), allow_full=False)
    refused = await remote["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                              "permission": "full", "prompt": "x"})
    assert refused["code"] == "permission_disabled"
    info = await remote["agent_info"]({})
    assert info["policy"]["full"] is False
    assert hub_mod.remote_handlers(hub.handlers(), allow_full=True).keys() == set(OPS)


async def test_remote_file_views_follow_the_file_share_switch(hub, box):
    secret = box["home"] / "secret.txt"
    secret.write_text("private")
    open_remote = hub_mod.remote_handlers(hub.handlers(), allow_full=True)
    assert (await open_remote["agent_file_read"]({"path": str(secret), "mode": "text"}))["text"] == "private"
    closed = hub_mod.remote_handlers(hub.handlers(), allow_full=False, files=hub.files)
    assert closed.keys() == set(OPS)
    assert (await closed["agent_file_read"]({"path": str(secret), "mode": "bytes"}))["code"] == "files_disabled"
    stat = (await closed["agent_file_stat"]({"paths": [str(secret)]}))["files"][0]
    assert stat["exists"] is False and stat["code"] == "files_disabled"
    inside = Path(hub.tmp.base) / "r-test" / "a.txt"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("attachment")
    assert (await closed["agent_file_read"]({"path": str(inside), "mode": "text"}))["text"] == "attachment"


# ---------------------------------------------------------------------------------------------- 本机 MCP

class FakeLocal:
    url = "http://127.0.0.1:8399/mcp"

    def __init__(self, state="ready", auto=True):
        self._state = state
        self.settings = {"enabled": True, "auto_config": auto, "peers": "any"}

    def state(self):
        return self._state

    def status(self):
        return {"state": self._state, "reason": "网关未连接，稍后再试" if self._state != "ready" else "已就绪"}


def linked_hub(box, local=None):
    from agent_nexus.agents import mcp_link
    local = local or FakeLocal()
    link = mcp_link.MCPLink(box["root"], local_mcp=local, accounts=lambda: [None],
                            definitions=registry.definitions, gateway_host=lambda: "gw.example")
    hub = AgentHub(box["root"], gateway=FakeGateway(), workspaces=list, mcp_link=link,
                   device=lambda: {"id": "pc-1", "name": "笔记本", "gateway": "https://gw.example"})
    return hub, link


async def open_and_argv(handlers, log, params):
    opened = await handlers["agent_run_open"](params)
    assert "error" not in opened, opened
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    argv = json.loads(log.read_text().splitlines()[-1])["argv"]
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    return opened, events, argv


def codex_prompt(argv):
    return json.loads(next(a for a in argv if a.startswith("developer_instructions=")).split("=", 1)[1])


async def test_runs_use_the_dedicated_entry_with_the_ready_workspace_and_no_warning(box):
    hub, link = linked_hub(box)
    link.probe.put("user", "codex", {"state": "absent", "connectors": [], "source": "probe"})
    link.account_name = lambda account: "user"
    await link.reconcile("test")
    assert "agent-nexus" in (box["home"] / ".codex" / "config.toml").read_text()
    handlers = hub.handlers()
    log = box["tmp"] / "argv-nx.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        for mode, context in (("gateway", {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}), ("direct", {})):
            opened, events, argv = await open_and_argv(handlers, log, {
                "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "context": context})
            assert not any(e["type"] == "error" and "MCP" in e.get("text", "") for e in events)
            assert 'mcp_servers.agent-nexus.default_tools_approval_mode="approve"' in argv
            # permission "ask": only the read tools + mail_send / ask_user exist in the run; never exec_command
            enabled = next(a for a in argv if a.startswith("mcp_servers.agent-nexus.enabled_tools="))
            tools = json.loads(enabled.split("=", 1)[1])
            assert "file_read" in tools and "mail_send" in tools and "ask_user" in tools
            assert not {"exec_command", "write_stdin", "file_write", "keyboard", "tooluse", "use_device"} & set(tools)
            assert not any(a.startswith("mcp_servers.agent-nexus.url") for a in argv)  # the entry is in config
            text = codex_prompt(argv)
            folder = "/srv/app" if mode == "gateway" else str(box["home"] / "proj")
            assert f'workspace_id="{opened["handle"]}"' in text and "连接器 agent-nexus" in text
            assert folder in text and "不需要先调用 device_list / use_device" in text and "@笔记本" in text
        info = await handlers["agent_info"]({})
        codex = next(a for a in info["agents"] if a["kind"] == "codex")
        assert codex["nexus_mcp"]["state"] == "local" and codex["gateway_mcp"] is True
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


async def test_without_an_entry_the_run_attaches_the_local_mcp_by_flags(box):
    hub, link = linked_hub(box, FakeLocal(auto=False))
    link.probe.put(link.account_name(None), "codex", {"state": "absent", "connectors": [], "source": "probe"})
    handlers = hub.handlers()
    log = box["tmp"] / "argv-flags.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        _opened, _events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
            "context": {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}})
        assert 'mcp_servers.agent-nexus.url="http://127.0.0.1:8399/mcp"' in argv
        assert argv.index('mcp_servers.agent-nexus.url="http://127.0.0.1:8399/mcp"') < argv.index("--json")
        assert not (box["home"] / ".codex" / "config.toml").exists()  # the user's files are untouched
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


async def test_an_unknown_account_answer_gives_the_generic_context(box):
    hub, link = linked_hub(box)
    handlers = hub.handlers()
    log = box["tmp"] / "argv-unknown.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened, events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
            "context": {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}})
        text = codex_prompt(argv)
        assert "只用其中一个连接器" in text and f'workspace_id="{opened["handle"]}"' in text
        assert not any(e["type"] == "error" and "MCP" in e.get("text", "") for e in events)
        assert not any("default_tools_approval_mode" in a or "mcp_servers.agent-nexus.url" in a for a in argv)
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


async def test_a_local_mcp_that_cannot_work_warns_in_gateway_mode(box):
    hub, link = linked_hub(box, FakeLocal(state="gateway_old"))
    link.probe.put(link.account_name(None), "codex", {"state": "absent", "connectors": [], "source": "probe"})
    handlers = hub.handlers()
    log = box["tmp"] / "argv-old.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        _opened, events, _argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
            "context": {"mode": "gateway", "device": "pc-2", "workdir": "/srv/app"}})
        assert any(e["type"] == "error" and "无法接入 Agent Nexus MCP" in e.get("text", "") for e in events)
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


@pytest.mark.parametrize("permission,expect", [
    ("edits", "mcp__agent-nexus__mail_send"),
    ("readonly", "mcp__agent-nexus__device_list"),
    ("ask", "mcp__agent-nexus__ask_user"),
    ("full", None),
])
async def test_claude_gets_the_connector_allowed_and_the_flags_file_in_every_mode(box, permission, expect):
    hub, link = linked_hub(box, FakeLocal(auto=False))
    link.probe.put(link.account_name(None), "claude", {"state": "absent", "connectors": [], "source": "probe"})
    handlers = hub.handlers()
    log = box["tmp"] / f"argv-claude-{permission}.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened = await handlers["agent_run_open"]({"kind": "claude", "workdir": str(box["home"] / "proj"),
                                                   "prompt": "hi", "permission": permission})
        assert "error" not in opened, opened
        await read_until(handlers, opened["rid"], turns_ended(1))
        argv = json.loads(log.read_text().splitlines()[-1])
        config = json.loads(open(argv[argv.index("--mcp-config") + 1], encoding="utf-8").read())["mcpServers"]
        assert config["agent-nexus"] == {"type": "http", "url": "http://127.0.0.1:8399/mcp"}
        assert ("anx" in config) == (permission == "ask")
        if expect is None:
            assert "--allowedTools" not in argv
        else:
            allowed = argv[argv.index("--allowedTools") + 1].split(",")
            assert expect in allowed
            # never the whole server, never a tool that runs outside the CLI's own sandbox
            assert "mcp__agent-nexus" not in allowed
            assert not {"mcp__agent-nexus__exec_command", "mcp__agent-nexus__write_stdin",
                        "mcp__agent-nexus__tooluse", "mcp__agent-nexus__use_device"} & set(allowed)
            if permission == "edits":  # direct mode: the CLI's own tools edit this computer's files
                assert "mcp__agent-nexus__file_write" not in allowed
            if permission == "readonly":
                assert "mcp__agent-nexus__mail_send" not in allowed
        await handlers["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


# ---------------------------------------------------------------------------------------------- codex account apps

async def test_codex_with_an_account_connector_gets_the_local_mcp_and_is_told_not_to_use_the_app(box):
    """The owner's report: Codex reached the gateway only through a ChatGPT account connector "workspace" (an app
    under codex_apps), whose calls codex exec refuses ("requires approval, but approval policy is never")."""
    hub, link = linked_hub(box)
    link.account_name = lambda account: "user"
    link.probe.put("user", "codex", {"state": "present", "source": "probe",
                                     "connectors": [{"name": "workspace", "prefix": "", "stale": True}]})
    handlers = hub.handlers()
    log = box["tmp"] / "argv-account.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        for permission in ("ask", "full"):
            opened, events, argv = await open_and_argv(handlers, log, {
                "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "permission": permission})
            assert 'mcp_servers.agent-nexus.url="http://127.0.0.1:8399/mcp"' in argv
            assert 'mcp_servers.agent-nexus.default_tools_approval_mode="approve"' in argv
            assert argv.index('mcp_servers.agent-nexus.url="http://127.0.0.1:8399/mcp"') < argv.index("--json")
            enabled = [a for a in argv if a.startswith("mcp_servers.agent-nexus.enabled_tools=")]
            if permission == "ask":
                assert enabled and "exec_command" not in json.loads(enabled[0].split("=", 1)[1])
            else:
                assert not enabled  # full: every tool approved
            text = codex_prompt(argv)
            assert "临时接入了本机 Agent Nexus MCP（连接器 agent-nexus" in text
            assert "不要调用 workspace.*" in text
            assert not any(e["type"] == "error" and "无法审批" in e.get("text", "") for e in events)
        assert not (box["home"] / ".codex" / "config.toml").exists()  # run-only: nothing written
        # the 本机 MCP is down: the run is warned that it cannot use the Agent Nexus tools
        link.local._state = "revoked"
        opened, events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi"})
        assert any(e["type"] == "error" and "codex exec 无法审批" in e.get("text", "") for e in events)
        assert not any(a.startswith("mcp_servers.agent-nexus.url") for a in argv)
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


# ---------------------------------------------------------------------------------------------- work folders

def codex_session_in(home: Path, folder: Path, session_id: str) -> None:
    day = home / ".codex" / "sessions" / "2026" / "11" / "27"
    day.mkdir(parents=True, exist_ok=True)
    lines = [{"timestamp": "2026-11-27T10:00:00.000Z", "type": "session_meta",
              "payload": {"id": session_id, "timestamp": "2026-11-27T10:00:00.000Z", "cwd": str(folder),
                          "originator": "codex_cli_rs", "cli_version": "0.164.0"}},
             {"timestamp": "2026-11-27T10:00:01.000Z", "type": "response_item",
              "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "在外面的项目"}]}}]
    (day / f"rollout-2026-11-27T10-00-00-{session_id}.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


async def test_a_folder_the_cli_already_ran_in_may_be_used_but_not_below_it(hub, box):
    """The owner's D:\\CPN\\BMC5-workspace: a session Codex recorded outside the roots can be resumed (and that
    exact folder used again); a folder below it, or anywhere else, is still refused."""
    outside = box["tmp"] / "srv-app"
    (outside / "sub").mkdir(parents=True)
    session_id = "019b0000-0000-7000-8000-000000000001"
    codex_session_in(box["home"], outside, session_id)
    sessions.clear_cache()
    handlers = hub.handlers()
    assert await hub._workdir_ok(str(outside), "codex", session_id) is None
    assert await hub._workdir_ok(str(outside), "codex") is None  # a discovered session's folder
    refused = await hub._workdir_ok(str(outside / "sub"), "codex", session_id)
    assert refused["code"] == "workdir_not_allowed" and "先登记为工作区" in refused["error"]
    assert (await hub._workdir_ok(str(outside), "claude"))["code"] == "workdir_not_allowed"  # another CLI's: no
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(outside), "resume_id": session_id})
    assert "error" not in opened, opened
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    # a recent folder (it only gets there after a run opened in it) counts too
    other = box["tmp"] / "recent-one"
    other.mkdir()
    assert (await hub._workdir_ok(str(other), "claude"))["code"] == "workdir_not_allowed"
    hub.recent.add(str(other), kind="claude")
    assert await hub._workdir_ok(str(other), "claude") is None
    # Agent Nexus' own state is never a work folder, even inside an allowed root
    (box["root"] / ".anx" / "keys").mkdir(parents=True, exist_ok=True)
    hub.recent.add(str(box["root"] / ".anx"), kind="codex")
    assert (await hub._workdir_ok(str(box["root"] / ".anx" / "keys"), "codex"))["code"] == "workdir_not_allowed"
    assert (await hub._workdir_ok(str(box["root"] / ".anx"), "codex"))["code"] == "workdir_not_allowed"


async def test_on_windows_every_drive_root_is_a_root(hub, box, monkeypatch):
    from agent_nexus.agents import workdirs
    drive = box["tmp"] / "D"
    (drive / "CPN" / "BMC5-workspace").mkdir(parents=True)
    monkeypatch.setattr(workdirs, "WINDOWS", True)
    monkeypatch.setattr(workdirs, "drive_roots", lambda: [str(drive)])
    roots = workdirs.default_roots(str(box["home"]), [])
    assert [r["kind"] for r in roots] == ["home", "drive"]
    assert workdirs.default_roots(str(box["home"]), [], drives=False)[-1]["kind"] == "home"
    assert str(drive) in hub._roots()
    assert await hub._workdir_ok(str(drive / "CPN" / "BMC5-workspace"), "codex") is None
    listed = await hub.handlers()["agent_dirs"]({})
    assert any(r["kind"] == "drive" for r in listed["roots"])  # the picker shows the drives without asking
    assert not any(r["kind"] == "drive" for r in (await hub.handlers()["agent_dirs"]({"drives": False}))["roots"])
    opened = await hub.handlers()["agent_run_open"]({"kind": "codex", "workdir": str(drive / "CPN" / "BMC5-workspace")})
    assert "error" not in opened, opened
    await hub.handlers()["agent_run_close"]({"rid": opened["rid"]})


async def test_roots_state_ancestors_and_forged_transcripts_never_make_a_work_folder(hub, box, monkeypatch):
    from agent_nexus.agents import workdirs
    drive = box["tmp"] / "D"
    (drive / "proj").mkdir(parents=True)
    # Agent Nexus' root and the folder that contains it: a non-full run there could edit agent-nexus.json
    hub.recent.add(str(box["root"]), kind="codex")
    hub.recent.add(str(box["tmp"]), kind="codex")
    assert (await hub._workdir_ok(str(box["root"]), "codex"))["code"] == "workdir_not_allowed"
    refused = await hub._workdir_ok(str(box["tmp"]), "codex")
    assert refused["code"] == "workdir_not_allowed" and "Agent Nexus" in refused["error"]
    # a file system root or a system folder, even when a (forged) transcript or the recent list names it
    hub.recent.add("/", kind="codex")
    hub.recent.add("/etc", kind="codex")
    assert (await hub._workdir_ok("/", "codex"))["code"] == "workdir_not_allowed"
    assert (await hub._workdir_ok("/etc", "codex"))["code"] == "workdir_not_allowed"
    # HOME itself stays the default work folder
    assert await hub._workdir_ok(str(box["home"]), "codex") is None
    # Windows: a drive root is a browse root, never a work folder; its sub-folders are
    monkeypatch.setattr(workdirs, "WINDOWS", True)
    monkeypatch.setattr(workdirs, "drive_roots", lambda: [str(drive)])
    assert (await hub._workdir_ok(str(drive), "codex"))["code"] == "workdir_not_allowed"
    assert await hub._workdir_ok(str(drive / "proj"), "codex") is None
    assert any(r["kind"] == "drive" for r in (await hub.handlers()["agent_dirs"]({}))["roots"])


def test_drive_roots_skip_network_and_cache(monkeypatch):
    from agent_nexus.agents import workdirs
    calls = []
    monkeypatch.setattr(workdirs, "WINDOWS", True)
    monkeypatch.setattr(workdirs, "_drives_cache", None)
    monkeypatch.setattr(workdirs, "_list_drives", lambda: calls.append(1) or ["C:\\"])
    assert workdirs.drive_roots() == ["C:\\"] and workdirs.drive_roots() == ["C:\\"]
    assert calls == [1]  # cached: the picker and every open do not enumerate the drives again
    assert workdirs._DRIVE_SKIP == {1, 4}  # DRIVE_NO_ROOT_DIR, DRIVE_REMOTE (a stale SMB mapping blocks isdir)


# ---------------------------------------------------------------------------------------------- models (§16.7)

async def test_the_model_reaches_the_cli_and_a_bad_one_is_refused_before_the_gateway(box):
    gateway = FakeGateway()
    hub = make_hub(box, gateway)
    handlers = hub.handlers()
    try:
        for bad in ("-m", "a b", 'x"y', "%PATH%", 5, "x" * 101):
            result = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                       "prompt": "hi", "model": bad})
            assert result["code"] == "bad_model", bad
        assert gateway.calls == []  # refused before a handle was handed out
        log = box["tmp"] / "argv-model.jsonl"
        os.environ["FAKE_ARGV_LOG"] = str(log)
        opened, _events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "model": "gpt-6.1-sol"})
        assert opened["model"] == "gpt-6.1-sol"
        assert argv[argv.index("-m") + 1] == "gpt-6.1-sol"
        opened, _events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi"})
        assert "-m" not in argv and opened["model"] is None  # no model: the CLI's own default
        # a resumed session records the model of every open, the default (None) included
        sid = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
        await open_and_argv(handlers, log, {"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                            "resume_id": sid, "model": "gpt-6.1-sol"})
        assert hub.meta.get("codex", sid).get("model") == "gpt-6.1-sol"
        await open_and_argv(handlers, log, {"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                            "resume_id": sid})
        assert "model" not in hub.meta.get("codex", sid)
        models = await handlers["agent_models"]({"kind": "claude"})
        assert models["flag"] and any(m["id"] == "opus" for m in models["models"]) and models["source"] == "hints"
        assert (await handlers["agent_models"]({"kind": "nope"}))["code"] == "unknown_kind"
        info = await handlers["agent_info"]({})
        claude = next(a for a in info["agents"] if a["kind"] == "claude")
        assert claude["models"]["flag"] is True and claude["models"]["hints"]
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


async def test_codex_model_list_is_asked_once_at_a_time_and_a_failure_is_not_retried_at_once(hub, monkeypatch):
    from agent_nexus.agents import hub as hub_module
    calls = []

    def failing(binary, env, popen):
        calls.append(binary)
        time.sleep(0.05)
        return {"error": "app-server 没有回答"}

    monkeypatch.setattr(hub_module, "codex_models", failing)
    monkeypatch.setattr(hub_module, "codex_models_cache", lambda home, env: [])
    handlers = hub.handlers()
    results = await asyncio.gather(*(handlers["agent_models"]({"kind": "codex"}) for _ in range(4)))
    assert len(calls) == 1 and all(r["source"] == "hints" for r in results)
    assert results[0]["note"] == "app-server 没有回答" and results[0]["cli_version"] == "2.3.4"
    await handlers["agent_models"]({"kind": "codex", "fresh": True})
    assert len(calls) == 1  # fresh: not within MODELS_RETRY_S of the last ask
    good = {"models": [{"id": "gpt-6", "label": "GPT-6", "efforts": [{"id": "high"}]}]}
    monkeypatch.setattr(hub_module, "codex_models", lambda binary, env, popen: calls.append(binary) or good)
    key = next(iter(hub._models_tried))
    stamp, error = hub._models_tried[key]
    hub._models_tried[key] = (stamp - hub_module.MODELS_RETRY_S - 1, error)
    listed = await handlers["agent_models"]({"kind": "codex"})
    assert listed["source"] == "cli" and listed["models"][0]["id"] == "gpt-6" and len(calls) == 2
    assert listed["effort"] is True and listed["models"][0]["efforts"] == [{"id": "high"}]
    again = await handlers["agent_models"]({"kind": "codex", "fresh": True})
    assert again["models"][0]["id"] == "gpt-6" and again["source"] == "saved" and len(calls) == 2


async def test_codex_catalog_is_kept_on_disk_per_cli_version_and_never_lost(box, monkeypatch):
    """Stale-while-revalidate (§16.7): a restart answers from disk at once; a stale catalog is asked again in the
    background; a failure keeps the last good list; another CLI version is a stale fallback, models_cache.json next."""
    from agent_nexus.agents import hub as hub_module
    calls = []
    answers = {"now": {"models": [{"id": "gpt-6.1-terra", "label": "GPT-6.1 Terra", "default": True,
                                   "efforts": [{"id": "low"}, {"id": "xhigh"}], "default_effort": "medium"}]}}
    monkeypatch.setattr(hub_module, "codex_models", lambda binary, env, popen: calls.append(binary) or answers["now"])
    monkeypatch.setattr(hub_module, "codex_models_cache", lambda home, env: [{"id": "from-cache", "label": "c"}])
    hub = make_hub(box)
    first = await hub.handlers()["agent_models"]({"kind": "codex"})
    assert first["source"] == "cli" and first["cli_version"] == "2.3.4" and first["stale"] is False
    assert first["binary"]["path"].endswith("codex") and len(calls) == 1
    saved = json.loads((box["root"] / ".anx" / "model-catalog.json").read_text())
    assert saved["|codex"]["2.3.4"]["models"][0]["id"] == "gpt-6.1-terra"
    hub.close()
    # a restart: from disk, no app-server
    hub = make_hub(box)
    handlers = hub.handlers()
    second = await handlers["agent_models"]({"kind": "codex"})
    assert second["source"] == "saved" and second["stale"] is False and len(calls) == 1
    assert second["models"][0]["efforts"][1]["id"] == "xhigh"
    # stale: answered from disk at once, refreshed in the background; a failed refresh keeps the list
    answers["now"] = {"error": "boom"}
    hub.catalog.put("", "codex", "2.3.4", second["models"])
    data = json.loads(hub.catalog.path.read_text())
    data["|codex"]["2.3.4"]["checked_at"] -= hub_module.MODELS_TTL_S + 5
    hub.catalog.path.write_text(json.dumps(data))
    stale = await handlers["agent_models"]({"kind": "codex"})
    assert stale["source"] == "saved" and stale["stale"] is True and stale["models"][0]["id"] == "gpt-6.1-terra"
    for _ in range(50):
        if not hub._models_refresh:
            break
        await asyncio.sleep(0.02)
    assert len(calls) == 2
    kept = await handlers["agent_models"]({"kind": "codex"})
    assert kept["models"][0]["id"] == "gpt-6.1-terra" and len(calls) == 2  # not asked again within MODELS_RETRY_S
    # a new CLI version that fails: the other version's catalog (stale), never the empty hints
    os.environ["FAKE_VERSION"] = "2.4.0"
    try:
        registry.invalidate()
        other = await handlers["agent_models"]({"kind": "codex"})
        assert other["cli_version"] == "2.4.0" and other["catalog_version"] == "2.3.4" and other["stale"] is True
        assert other["models"][0]["id"] == "gpt-6.1-terra" and "2.3.4" in other["note"]
    finally:
        os.environ.pop("FAKE_VERSION", None)
    hub.close()
    # nothing saved at all: Codex's own models_cache.json
    (box["root"] / ".anx" / "model-catalog.json").unlink()
    hub = make_hub(box)
    cached = await hub.handlers()["agent_models"]({"kind": "codex"})
    assert cached["source"] == "cache" and cached["models"][0]["id"] == "from-cache" and cached["note"] == "boom"
    hub.close()


def write_codex_login(home: Path, account_id: str, plan: str = "plus", api_key: str | None = None) -> None:
    import base64
    claims = {"sub": "user-1", "https://api.openai.com/auth": {"chatgpt_account_id": account_id,
                                                                "chatgpt_plan_type": plan}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    (home / ".codex").mkdir(exist_ok=True)
    (home / ".codex" / "auth.json").write_text(json.dumps({
        "OPENAI_API_KEY": api_key, "tokens": {"id_token": f"e30.{payload}.sig", "access_token": "secret-token",
                                              "account_id": account_id}}))


async def test_codex_catalog_follows_the_codex_login(box, monkeypatch):
    """Another ChatGPT account / plan / an API key under the same OS user is asked again, never answered with the
    previous login's models; the token itself is never part of the key."""
    from agent_nexus.agents import hub as hub_module
    calls = []
    lists = {"acct-a": [{"id": "gpt-6.1-terra"}], "acct-b": [{"id": "gpt-6.1-terra"}, {"id": "gpt-6.2-sol"}]}
    login = {"now": "acct-a"}
    monkeypatch.setattr(hub_module, "codex_models",
                        lambda binary, env, popen: calls.append(login["now"]) or {"models": lists[login["now"]]})
    write_codex_login(box["home"], "acct-a")
    hub = make_hub(box)
    handlers = hub.handlers()
    try:
        assert [m["id"] for m in (await handlers["agent_models"]({"kind": "codex"}))["models"]] == ["gpt-6.1-terra"]
        assert (await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"}))["known"] is False
        login["now"] = "acct-b"
        write_codex_login(box["home"], "acct-b", plan="pro")
        assert (await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"}))["known"] is True
        assert calls == ["acct-a", "acct-b"]
        raw = hub.catalog.path.read_text()
        assert "secret-token" not in raw and "acct-b" not in raw and len(json.loads(raw)) == 2
        # back to the first login: its saved list, no app-server
        login["now"] = "acct-a"
        write_codex_login(box["home"], "acct-a")
        again = await handlers["agent_models"]({"kind": "codex"})
        assert again["source"] == "saved" and len(calls) == 2
    finally:
        hub.close()
    fp = model_catalog.login_fingerprint
    assert fp(box["home"], {}) != fp(box["home"], {"CODEX_HOME": str(box["tmp"] / "nowhere")}) == ""
    write_codex_login(box["home"], "acct-a", api_key="sk-1")
    with_key = fp(box["home"], {})
    write_codex_login(box["home"], "acct-a", api_key="sk-2")
    assert fp(box["home"], {}) != with_key


async def test_a_partial_model_list_is_shown_but_never_saved_or_trusted(box, monkeypatch):
    from agent_nexus.agents import hub as hub_module
    calls = []
    monkeypatch.setattr(hub_module, "codex_models", lambda binary, env, popen: calls.append(binary) or {
        "models": [{"id": "gpt-6.1-terra"}], "source": "cli", "partial": True})
    hub = make_hub(box)
    handlers = hub.handlers()
    try:
        listed = await handlers["agent_models"]({"kind": "codex"})
        assert listed["partial"] is True and listed["models"][0]["id"] == "gpt-6.1-terra"
        assert not hub.catalog.path.exists()
        checked = await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"})
        assert checked["known"] is None and checked["ok"] is True
        assert len(calls) == 1   # kept in memory for MODELS_RETRY_S: no second app-server
    finally:
        hub.close()


async def test_a_borrowed_catalog_of_a_newer_codex_is_flagged(box, monkeypatch):
    from agent_nexus.agents import hub as hub_module
    monkeypatch.setattr(hub_module, "codex_models", lambda binary, env, popen: {"error": "boom"})
    hub = make_hub(box)
    try:
        hub.catalog.put("", "codex", "9.0.0", [{"id": "gpt-6.2-sol", "efforts": [{"id": "ultra"}]}])
        listed = await hub.handlers()["agent_models"]({"kind": "codex"})
        assert listed["catalog_version"] == "9.0.0" and listed["catalog_newer"] is True and "更新" in listed["note"]
        hub.catalog.put("", "codex", "1.0.0", [{"id": "gpt-5"}])
        hub._models_tried.clear()
        older = await hub.handlers()["agent_models"]({"kind": "codex"})
        assert older["catalog_version"] == "1.0.0" and "catalog_newer" not in older
    finally:
        hub.close()


async def test_binary_choices_are_read_once_per_change(box):
    hub = make_hub(box)
    try:
        old = str(box["bin"] / "codex")
        handlers = hub.handlers()
        await asyncio.gather(handlers["agent_binary_use"]({"kind": "codex", "path": old}),
                             handlers["agent_binary_use"]({"kind": "claude", "path": str(box["bin"] / "claude")}))
        assert hub._binary_choices() == {"codex": old, "claude": str(box["bin"] / "claude")}
        stamp = hub._choices_cache[0]
        hub._binary_choices()
        assert hub._choices_cache[0] == stamp
    finally:
        hub.close()


async def test_model_check_says_so_and_offers_a_newer_install_or_an_npm_upgrade(box, monkeypatch):
    from agent_nexus.agents import hub as hub_module
    catalogs = {"old": [{"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol"}],
                "new": [{"id": "gpt-6.1-sol"}, {"id": "gpt-6.2-sol", "label": "GPT-6.2 Sol"}]}
    newer = box["tmp"] / "app" / "codex"
    newer.parent.mkdir()
    newer.write_text(f'#!/bin/sh\nFAKE_VERSION=0.171.0-alpha.13.2 exec "{sys.executable}" "{FAKES / "hub_cli.py"}" codex "$@"\n')
    newer.chmod(0o755)
    monkeypatch.setattr(hub_module, "codex_models",
                        lambda binary, env, popen: {"models": catalogs["new" if binary == str(newer) else "old"]})
    monkeypatch.setattr(hub_module, "npm_latest", lambda package, env, popen: "0.172.0")
    hub = make_hub(box)
    handlers = hub.handlers()
    os.environ["FAKE_VERSION"] = "0.164.0"
    try:
        # only the PATH's codex (0.164.0): the model is not there, nothing else to offer (not an npm install)
        checked = await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"})
        assert checked["ok"] is False and checked["known"] is False and checked["cli_version"] == "0.164.0"
        assert checked["message"].startswith("当前 Codex 0.164.0 不支持 gpt-6.2-sol")
        assert "alternative" not in checked and "upgrade" not in checked
        assert (await handlers["agent_model_check"]({"kind": "codex", "model": "GPT-6.1-SOL"}))["known"] is True
        assert (await handlers["agent_model_check"]({"kind": "claude", "model": "opus"}))["known"] is None
        assert (await handlers["agent_model_check"]({"kind": "codex", "model": "-x"}))["code"] == "bad_model"
        # the desktop app's newer codex is found too: the automatic choice takes it, and it lists the model
        monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [(str(newer), "app")] if name == "codex" else [])
        registry.invalidate()
        listed = await handlers["agent_models"]({"kind": "codex"})
        assert listed["cli_version"] == "0.171.0-alpha.13.2" and listed["binary"]["path"] == str(newer)
        assert (await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"}))["known"] is True
        # the PATH's one chosen by hand: the check names the newer install, agent_binary_use switches
        old = str(box["bin"] / "codex")
        assert (await handlers["agent_binary_use"]({"kind": "codex", "path": old}))["ok"]
        assert (await handlers["agent_binary_use"]({"kind": "codex", "path": "/bin/sh"}))["code"] == "unknown_binary"
        checked = await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"})
        assert checked["ok"] is False and checked["alternative"]["path"] == str(newer)
        assert "0.171.0-alpha.13.2" in checked["message"]
        info = await handlers["agent_info"]({"kind": "codex"})
        assert info["agents"][0]["path"] == old and info["agents"][0]["binary"]["source"] == "console"
        assert (await handlers["agent_binary_use"]({"kind": "codex", "path": None}))["path"] is None
        info = await handlers["agent_info"]({"kind": "codex", "fresh": True})
        codex = info["agents"][0]
        assert codex["path"] == str(newer) and codex["binary"]["chosen"] == "newest"
        assert {c["version"] for c in codex["binary"]["candidates"]} == {"0.164.0", "0.171.0-alpha.13.2"}
        # an npm install older than npm's latest: the upgrade is offered (never run by itself)
        monkeypatch.setattr(registry, "_npm_source", lambda path, d: path == old)
        monkeypatch.setattr(hub_module, "codex_models", lambda binary, env, popen: {"models": catalogs["old"]})
        hub.catalog.path.unlink()
        hub._models_tried.clear()
        checked = await handlers["agent_model_check"]({"kind": "codex", "model": "gpt-6.2-sol"})
        assert checked["upgrade"] == {"method": "npm", "current": "0.164.0", "latest": "0.172.0",
                                      "command": "npm install -g @openai/codex@latest"}
        assert "升级 Codex CLI" in checked["message"]
    finally:
        os.environ.pop("FAKE_VERSION", None)
        hub.close()


async def test_effort_reaches_codex_and_claude_and_is_refused_when_malformed(box):
    hub = make_hub(box, FakeGateway())
    handlers = hub.handlers()
    log = box["tmp"] / "argv-effort.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        bad = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                                "effort": "--yolo"})
        assert bad["code"] == "bad_effort"
        opened, _events, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "effort": "xhigh"})
        assert opened["effort"] == "xhigh" and 'model_reasoning_effort="xhigh"' in argv
        sid = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
        await open_and_argv(handlers, log, {"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi",
                                            "resume_id": sid, "effort": "low"})
        assert hub.meta.get("codex", sid).get("effort") == "low"
        models = await handlers["agent_models"]({"kind": "claude"})
        assert models["effort"] is True and [e["id"] for e in models["efforts"]] == ["low", "medium", "high", "xhigh", "max"]
        assert (await handlers["agent_models"]({"kind": "dsh"}))["effort"] is False
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


async def test_runs_get_a_private_anx_and_the_devices_cli_hint_only_where_it_works(box):
    import subprocess
    hub, link = linked_hub(box)
    link.probe.put("user", "codex", {"state": "absent", "connectors": [], "source": "probe"})
    link.account_name = lambda account: "user"
    await link.reconcile("test")
    handlers = hub.handlers()
    log = box["tmp"] / "argv-cli.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened, _, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "permission": "full"})
        record = json.loads(log.read_text().splitlines()[-1])
        assert record["console"] == "http://127.0.0.1:8399"
        first = record["path"].split(os.pathsep)[0]
        assert first == os.path.join(opened["tmpdir"], ".anx", ".bin") and str(box["bin"]) in record["path"].split(os.pathsep)
        shim = Path(first) / "anx"
        assert os.access(shim, os.X_OK)
        done = subprocess.run([str(shim), "exec", "--help"], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": record["path"]})
        assert done.returncode == 0 and "用法：anx exec" in done.stderr
        text = codex_prompt(argv)
        assert "anx devices" in text and "--stdin" in text and "anx exec <设备>" in text
        # Codex outside full mode: its sandbox blocks loopback, so no hint (the PATH is still there)
        _, _, argv = await open_and_argv(handlers, log, {
            "kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi", "permission": "ask"})
        assert "anx devices" not in codex_prompt(argv)
        assert json.loads(log.read_text().splitlines()[-1])["path"].split(os.pathsep)[0].endswith(".bin")
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()


@pytest.mark.parametrize("kwargs,shown", [
    ({}, True),
    ({"kind": "codex", "adapter": "codex-exec", "permission": "full"}, True),
    ({"kind": "codex", "adapter": "codex-exec", "permission": "ask"}, False),
    ({"adapter": "api"}, False),
    ({"runnable": False}, False),
    ({"permission": "readonly"}, False),
    ({"local_state": "not_joined"}, False),
    ({"local_state": "off"}, False),
    ({"local_state": "revoked"}, False),
    ({"local_state": "rejected"}, False),
    ({"local_state": "device_access_off"}, False),
    ({"local_state": "gateway_old"}, False),
    ({"local_state": "locked"}, True),
    ({"local_state": "offline"}, True),
])
def test_devices_cli_hint_conditions(kwargs, shown):
    args = {"kind": "claude", "adapter": "claude-stream", "permission": "ask", "runnable": True,
            "local_state": "ready", **kwargs}
    text = hub_mod.devices_cli_hint(**args)
    assert bool(text) is shown
    if text:
        assert "%" not in text and "!" not in text and "\n" not in text  # a batch-launched CLI refuses those
        assert len(text) < 400


def test_devices_cli_hint_example_for_powershell():
    # every CLI but Claude Code (Git Bash) runs commands in PowerShell on Windows: a multi-line here-string, with
    # $OutputEncoding first (Windows PowerShell 5.1 pipes ASCII to a native program: Chinese would become '?')
    for kind, adapter in (("codex", "codex-exec"), ("gemini", "acp"), ("dsh", "acp")):
        text = hub_mod.devices_cli_hint(kind=kind, adapter=adapter, permission="full", runnable=True,
                                        local_state="ready", windows=True)
        assert "$OutputEncoding=[Text.UTF8Encoding]::new(); @'<换行>命令<换行>'@ | anx exec nas --stdin" in text
        assert "<<'EOF'" not in text
        assert "%" not in text and "!" not in text and "\n" not in text and len(text) < 460
    text = hub_mod.devices_cli_hint(kind="claude", adapter="claude-stream", permission="ask", runnable=True,
                                    local_state="ready", windows=True)
    assert "anx exec nas --stdin <<'EOF'" in text and "OutputEncoding" not in text


def test_devices_cli_hint_names_run_in_background_only_for_claude():
    claude = hub_mod.devices_cli_hint(kind="claude", adapter="claude-stream", permission="ask", runnable=True,
                                      local_state="ready")
    assert "run_in_background" in claude
    for kind, adapter in (("codex", "codex-exec"), ("gemini", "acp")):
        text = hub_mod.devices_cli_hint(kind=kind, adapter=adapter, permission="full", runnable=True,
                                        local_state="ready")
        assert "run_in_background" not in text and "--detach" in text and "anx wait" in text


# ---------------------------------------------------------------------------------------------- attachments (§18)

PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c63f8cfc0f01f0005050200" "5fc8f1d20000000049454e44ae426082")


async def put_file(handlers, where: dict, name: str, data: bytes) -> dict:
    import base64
    result = await handlers["agent_attach_put"]({**where, "name": name, "size": len(data), "offset": 0,
                                                 "data": base64.b64encode(data).decode()})
    assert "error" not in result and result["done"], result
    return result


async def test_attachments_go_to_the_stage_then_the_run_and_leave_with_the_session(hub, box):
    handlers = hub.handlers()
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    session_id = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
    try:
        info = await handlers["agent_info"]({})
        assert info["caps"]["attachments"]["chunk"] == 512 * 1024 and info["caps"]["relocate"]
        stage = await handlers["agent_attach_begin"]({"kind": "codex", "resume_id": session_id})
        assert stage["dir"] == str(box["home"] / ".agent-nexus" / "chats" / stage["stage"] / ".anx" / "attachments")
        shot = await put_file(handlers, {"stage": stage["stage"]}, "截图 1.png", PNG)
        notes = await put_file(handlers, {"stage": stage["stage"]}, "notes.md", b"# hi")
        gone = await put_file(handlers, {"stage": stage["stage"]}, "gone.txt", b"x")
        assert (await handlers["agent_attach_drop"]({"stage": stage["stage"], "path": gone["path"]}))["ok"]
        refused = await handlers["agent_attach_put"]({"stage": "s-unknown", "name": "a", "size": 1, "offset": 0, "data": "eA=="})
        assert refused["code"] == "not_found"
        outside = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "x",
                                                    "stage": stage["stage"], "attachments": ["/etc/passwd"]})
        assert outside["code"] == "bad_attachment" and not hub.runs.runs
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "",
                                                   "resume_id": session_id, "stage": stage["stage"],
                                                   "attachments": [shot["path"], notes["path"]]})
        assert "error" not in opened, opened
        rid = opened["rid"]
        assert opened["tmpdir"] == str(Path(stage["dir"]).parent.parent), "the stage is the session's folder"
        assert hub.meta.get("codex", session_id)["chat"] == stage["stage"]
        events = await read_until(handlers, rid, turns_ended(1))
        user = next(e for e in events if e["type"] == "user")
        assert [a["name"] for a in user["attachments"]] == ["截图_1.png", "notes.md"] and user["text"] == ""
        argv = json.loads(log.read_text().splitlines()[-1])
        assert f"--image={shot['path']}" in argv["argv"] and notes["path"] in argv["prompt"]
        # the next message's attachments go straight to the run
        more = await put_file(handlers, {"rid": rid}, "more.png", PNG)
        sent = await handlers["agent_run_send"]({"rid": rid, "prompt": "and this", "attachments": [more["path"]]})
        assert sent.get("ok"), sent
        await read_until(handlers, rid, turns_ended(2))
        assert f"--image={more['path']}" in json.loads(log.read_text().splitlines()[-1])["argv"]
        bad = await handlers["agent_run_send"]({"rid": rid, "prompt": "x", "attachments": [str(box["home"] / "a")]})
        assert bad["code"] == "bad_attachment"
        await handlers["agent_run_close"]({"rid": rid})
        assert Path(more["path"]).exists()
        deleted = await handlers["agent_session_meta"]({"kind": "codex", "id": session_id, "delete_file": True})
        assert deleted["ok"] and deleted.get("tmp_removed") == 1 and not Path(more["path"]).exists()
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_staged_attachments_follow_a_session_already_running_elsewhere(hub, box):
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    first = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "prompt": "hi"})
    events = await read_until(handlers, first["rid"], turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    stage = await handlers["agent_attach_begin"]({"kind": "codex"})
    shot = await put_file(handlers, {"stage": stage["stage"]}, "a.png", PNG)
    again = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "resume_id": session_id, "prompt": "",
                                              "stage": stage["stage"], "attachments": [shot["path"]]})
    assert again["attached"] and again.get("sent"), again
    events = await read_until(handlers, first["rid"], turns_ended(2))
    user = [e for e in events if e["type"] == "user"][-1]
    assert user["attachments"][0]["path"] == os.path.join(first["tmpdir"], ".anx", "attachments", "a.png")
    await handlers["agent_run_close"]({"rid": first["rid"]})


# ---------------------------------------------------------------------------------------------- resume elsewhere (§19)

CLAUDE_ID = "7f3c1e2a-5b4d-4c6e-8f90-1a2b3c4d5e6f"


async def test_claude_continues_in_a_new_folder_from_a_copy_and_the_original_stays(hub, box):
    handlers = hub.handlers()
    original = box["home"] / ".claude" / "projects" / "-home-u-proj" / f"{CLAUDE_ID}.jsonl"
    (original.parent / CLAUDE_ID / "subagents").mkdir(parents=True)
    (original.parent / CLAUDE_ID / "subagents" / "agent-1.jsonl").write_text("{}\n")
    before = original.read_bytes()
    listed = {s["id"]: s for s in (await handlers["agent_sessions"]({"kind": "claude"}))["sessions"]}
    assert listed[CLAUDE_ID]["cwd_missing"]
    work = box["home"] / "proj"
    opened = await handlers["agent_run_open"]({"kind": "claude", "workdir": str(work), "prompt": "继续",
                                               "resume_id": CLAUDE_ID})
    assert "error" not in opened, opened
    assert opened["moved_from"] == "/home/u/proj"
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    assert "echo: 继续" in "".join(e.get("text", "") for e in events if e["type"] == "message")
    copy = box["home"] / ".claude" / "projects" / sessions.claude_project_name(str(work)) / f"{CLAUDE_ID}.jsonl"
    assert copy.read_bytes() == before and original.read_bytes() == before
    assert (copy.parent / CLAUDE_ID / "subagents" / "agent-1.jsonl").exists()
    listed = {s["id"]: s for s in (await handlers["agent_sessions"]({"kind": "claude"}))["sessions"]}
    assert listed[CLAUDE_ID]["cwd"] == str(work) and not listed[CLAUDE_ID].get("cwd_missing")
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    # once more in the same folder: no second copy, no error
    again = await handlers["agent_run_open"]({"kind": "claude", "workdir": str(work), "prompt": "再来",
                                              "resume_id": CLAUDE_ID})
    assert "error" not in again and "moved_from" not in again, again
    await read_until(handlers, again["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": again["rid"]})
    assert original.read_bytes() == before


async def test_codex_moves_without_a_copy_and_dsh_refuses_instead_of_starting_afresh(hub, box):
    handlers = hub.handlers()
    work = str(box["home"] / "proj")
    session_id = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
    rollouts = sorted(str(p) for p in (box["home"] / ".codex").rglob("*.jsonl"))
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": work, "prompt": "hi", "resume_id": session_id})
    assert opened["moved_from"] == "/home/u/proj"
    await read_until(handlers, opened["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    assert sorted(str(p) for p in (box["home"] / ".codex").rglob("*.jsonl")) == rollouts
    listed = {s["id"]: s for s in (await handlers["agent_sessions"]({"kind": "codex"}))["sessions"]}
    assert listed[session_id]["cwd"] == work and not listed[session_id].get("cwd_missing")
    dsh = await handlers["agent_run_open"]({"kind": "dsh", "workdir": work, "prompt": "hi",
                                            "resume_id": "sess_01JD7ZK9Q8V2W3X4Y5Z6A7B8C9"})
    assert dsh["code"] == "relocate_unsupported" and "/home/u/proj" in dsh["error"]
    assert not hub.runs.runs


# ---------------------------------------------------------------------------------------------- session folders (§8)

def chats(box) -> Path:
    return box["home"] / ".agent-nexus" / "chats"


async def test_without_a_folder_the_cli_runs_in_the_sessions_own_folder_kept_across_runs(hub, box):
    handlers = hub.handlers()
    log = box["tmp"] / "argv-scratch.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        # no folder chosen: never HOME any more -- the session's folder, which the prompt calls its scratch folder
        opened, events, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi"})
        chat_dir = opened["chat_dir"]
        key = Path(chat_dir).name
        assert Path(chat_dir).parent == chats(box) and opened["scratch"] and opened["tmpdir"] == chat_dir
        assert argv[argv.index("-C") + 1] == chat_dir != str(box["home"])
        text = codex_prompt(argv)
        assert f"当前目录 {chat_dir} 是本会话的草稿文件夹" in text and ".anx/" in text and "工作目录是" not in text
        session_id = next(e["session_id"] for e in events if e.get("session_id"))
        assert hub.meta.get("codex", session_id)["chat"] == key
        # our files in its .anx (the shim when there is a console; here at least the folder), never a "recent" dir
        assert (Path(chat_dir) / ".anx").is_dir()
        assert all(item["path"] != chat_dir for item in (await handlers["agent_dirs"]({}))["recent"])
        # resumed (no folder, or the folder a session list shows for it): the same folder, the same key
        for workdir in ("", chat_dir):
            again, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "more", "workdir": workdir,
                                                                 "resume_id": session_id})
            assert again["chat_dir"] == chat_dir and argv[argv.index("-C") + 1] == chat_dir
        assert sorted(p.name for p in chats(box).iterdir()) == [key]
        # a chosen project folder stays the cwd; the session's folder still holds the drafts (named in the prompt)
        work = str(box["home"] / "proj")
        moved, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "x", "workdir": work,
                                                             "resume_id": session_id})
        assert argv[argv.index("-C") + 1] == work and moved["chat_dir"] == chat_dir and not moved["scratch"]
        text = codex_prompt(argv)
        assert f"工作目录是 {work}" in text and f"本会话的文件夹 {chat_dir}" in text
        # deleting the session takes its folder with it
        deleted = await handlers["agent_session_meta"]({"kind": "codex", "id": session_id, "delete_file": True})
        if deleted.get("ok"):
            assert not os.path.exists(chat_dir)
        else:  # the fake writes no transcript: the folder goes with the session's metadata the next time
            assert hub.tmp.clean_session(session_id, "codex", [key]) == [key]
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_session_folders_are_allowed_work_folders_their_internals_never(hub, box):
    key = "0123" + "456789ab"  # a session folder name, not a credential
    folder = hub.tmp.create(key)
    assert await hub._workdir_ok(str(folder), "codex") is None
    for refused in (folder / ".anx", chats(box), chats(box).parent):
        refused.mkdir(parents=True, exist_ok=True)
        result = await hub._workdir_ok(str(refused), "codex")
        assert result and result["code"] == "workdir_not_allowed", refused
    (folder / "draft").mkdir()
    assert await hub._workdir_ok(str(folder / "draft"), "codex") is None, "a folder the model made there: as any in HOME"
    # a project folder given to a direct run never gets our files
    opened = await hub.handlers()["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"), "prompt": "hi"})
    await read_until(hub.handlers(), opened["rid"], turns_ended(1))
    assert not (box["home"] / "proj" / ".anx").exists() and Path(opened["chat_dir"], ".anx").is_dir()
    await hub.handlers()["agent_run_close"]({"rid": opened["rid"]})


async def test_attach_begin_for_a_resumed_session_uses_its_folder(hub, box):
    handlers = hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "prompt": "hi"})
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    stage = await handlers["agent_attach_begin"]({"kind": "codex", "resume_id": session_id})
    assert stage["stage"] == Path(opened["chat_dir"]).name
    assert stage["dir"] == os.path.join(opened["chat_dir"], ".anx", "attachments")
    # a stage made before the session's own folder was known: its files move into the session's folder
    other = await handlers["agent_attach_begin"]({"kind": "codex"})
    assert other["stage"] != stage["stage"]
    shot = await put_file(handlers, {"stage": other["stage"]}, "a.png", PNG)
    again = await handlers["agent_run_open"]({"kind": "codex", "prompt": "", "resume_id": session_id,
                                              "stage": other["stage"], "attachments": [shot["path"]]})
    assert "error" not in again, again
    events = await read_until(handlers, again["rid"], turns_ended(1))
    user = next(e for e in events if e["type"] == "user")
    assert user["attachments"][0]["path"] == os.path.join(opened["chat_dir"], ".anx", "attachments", "a.png")
    assert not (chats(box) / other["stage"]).exists(), "the emptied stage is removed"
    await handlers["agent_run_close"]({"rid": again["rid"]})


async def test_gateway_runs_get_a_scratch_folder_on_the_target_device(box, tmp_path):
    # the target device: its own AgentHub with its own run-as HOME
    target_home = tmp_path / "target-home"
    target_home.mkdir()
    target_root = tmp_path / "target-root"
    target_root.mkdir()
    target = AgentHub(target_root, workspaces=list, device=lambda: {"id": "pc-2", "name": "Mac", "gateway": ""})
    target._home = lambda account=None, env=None: target_home
    gateway = FakeGateway(scratch={"pc-2": target})
    hub = make_hub(box, gateway)
    handlers = hub.handlers()
    log = box["tmp"] / "argv-target.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    context = {"mode": "gateway", "device": "pc-2", "workdir": "/data/exp"}
    try:
        opened, events, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi", "context": context})
        key = Path(opened["chat_dir"]).name
        remote = target_home / ".agent-nexus" / "chats" / key
        assert opened["target_scratch"] == str(remote) and remote.is_dir() and not (remote / ".anx").exists()
        text = codex_prompt(argv)
        assert f"笔记本 上的临时文件放到 {remote}" in text and "不要放进项目目录或主目录" in text
        session_id = next(e["session_id"] for e in events if e.get("session_id"))
        assert hub.meta.get("codex", session_id)["scratch_on"] == ["pc-2"]
        listed = target.tmp.list()["items"]
        assert [(i["key"], i["remote"]) for i in listed] == [(key, "pc-1")]
        # resumed: the same folder on the target device
        again, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "more", "context": context,
                                                             "resume_id": session_id})
        assert again["target_scratch"] == str(remote) and again["chat_dir"] == opened["chat_dir"]
        # the target refuses to hand out or remove a folder of one of its own sessions
        own = target.tmp.create("feedfacecafe")
        assert (await target.handlers()["agent_scratch"]({"op": "open", "key": "feedfacecafe"}))["code"] == "key_taken"
        assert (await target.handlers()["agent_scratch"]({"op": "remove", "key": "feedfacecafe"}))["code"] == "not_allowed"
        assert (await target.handlers()["agent_scratch"]({"op": "open", "key": "../x"}))["code"] == "bad_request"
        assert own.is_dir()
        # deleting the session removes the target's folder too (best effort, through the gateway)
        hub.meta.set("codex", session_id, alias="x")
        await handlers["agent_session_meta"]({"kind": "codex", "id": session_id, "delete_file": True})
        hub._drop_remote_scratch(["pc-2"], key)  # the fake leaves no transcript to delete: call it as delete does
        for _ in range(50):
            if not remote.exists():
                break
            await asyncio.sleep(0.05)
        assert not remote.exists()
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()
        target.close()


async def test_session_lists_show_the_target_not_the_scratch_path(hub, box):
    handlers = hub.handlers()
    listed = (await handlers["agent_sessions"]({"kind": "codex"}))["sessions"]
    first, second = listed[0], listed[1]
    folder = str(hub.tmp.create("aaaaaaaaaaaa"))
    hub.meta.set("codex", first["id"], cwd=folder)
    hub.meta.set("codex", second["id"], cwd=str(hub.tmp.create("bbbbbbbbbbbb")),
                 context={"device": "pc-2", "workdir": "/data/exp", "name": "Mac"})
    by_id = {s["id"]: s for s in (await handlers["agent_sessions"]({"kind": "codex"}))["sessions"]}
    assert by_id[first["id"]]["scratch"] and by_id[first["id"]]["where"] == hub_mod.SCRATCH_LABEL
    assert by_id[second["id"]]["where"] == "Mac:/data/exp" and by_id[second["id"]]["scratch"]
    assert not by_id[first["id"]].get("cwd_missing")
    shutil.rmtree(folder)  # swept: made again at the same path when resumed, so never listed as gone
    assert not {s["id"]: s for s in (await handlers["agent_sessions"]({"kind": "codex"}))["sessions"]}[first["id"]].get("cwd_missing")


def test_the_codex_context_prompt_stays_small(box):
    """Our default context prompt for a codex run (gateway mode, the longest): well under codex's own instruction
    budget, so it never crowds out a user's AGENTS.md."""
    hub = make_hub(box, FakeGateway())
    try:
        variables = {"kind": "codex", "mode": "gateway", "device": "笔记本", "device_id": "pc-1",
                     "workdir": "/home/u/.agent-nexus/chats/0123456789ab", "tmpdir": "/home/u/.agent-nexus/chats/0123456789ab",
                     "session": "codex-exp", "address": "codex-exp@笔记本", "gateway": "https://gw", "handle": "h" * 32,
                     "context_device": "Mac", "context_workdir": "/data/exp", "target_device": "Mac",
                     "target_workdir": "/data/exp", "target_scratch": "/Users/u/.agent-nexus/chats/0123456789ab",
                     "mcp": "agent-nexus", "mcp_prefix": "", "mcp_state": "local"}
        variables["folder_hint"] = hub_mod.folder_hint(variables, scratch=True)
        variables["mcp_hint"] = hub_mod.mcp_hint({"state": "local", "use": "agent-nexus", "attach": "config"}, variables)
        variables["devices_cli"] = hub_mod.devices_cli_hint(kind="codex", adapter="codex-exec", permission="full",
                                                             runnable=True, local_state="ready")
        text = hub.prompts.render("default", variables)["text"]
        assert len(text.encode("utf-8")) < 6000, len(text.encode("utf-8"))
        assert not re.search(r"\$[a-z_]+", text.replace("、$、", "")) and "/data/exp" in text and "0123456789ab" in text
    finally:
        hub.close()


# ---------------------------------------------------------------------------------------------- review fixes (§8)

async def test_an_upgraded_profile_never_runs_a_new_chat_in_home(hub, box):
    """0.8.34 remembered HOME as the folder of every chat without one (prefs.workdir, the Recent list): sent again
    as a "chosen" folder it means no folder -- the session's own folder is the cwd."""
    handlers = hub.handlers()
    home = str(box["home"])
    hub.recent.add(home, kind="codex")
    hub.recent.add(str(box["home"] / "proj"), kind="codex")
    recent = [item["path"] for item in (await handlers["agent_dirs"]({}))["recent"]]
    assert home not in recent and str(box["home"] / "proj") in recent
    log = box["tmp"] / "argv-home.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        for workdir in (home, home + "/"):
            opened, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi", "workdir": workdir})
            assert opened["scratch"] and argv[argv.index("-C") + 1] == opened["chat_dir"] != home
            assert "当前目录" in codex_prompt(argv) and "草稿文件夹" in codex_prompt(argv)
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_a_stage_is_only_ever_the_folder_of_the_conversation_it_was_asked_for(hub, box):
    """Review: session A's stage (its own folder) sent with session B or a new chat was reused, then deleted."""
    handlers = hub.handlers()
    first = await handlers["agent_run_open"]({"kind": "codex", "prompt": "a"})
    events = await read_until(handlers, first["rid"], turns_ended(1))
    a_id = next(e["session_id"] for e in events if e.get("session_id"))
    await handlers["agent_run_close"]({"rid": first["rid"]})
    a_dir = Path(first["chat_dir"])
    (a_dir / "draft.md").write_text("A's work")
    a_stage = await handlers["agent_attach_begin"]({"kind": "codex", "resume_id": a_id})
    assert a_stage["stage"] == a_dir.name
    shot = await put_file(handlers, {"stage": a_stage["stage"]}, "a.png", PNG)
    # a new chat sent with A's stage: refused (the files are not this chat's), A's folder untouched
    new = await handlers["agent_run_open"]({"kind": "codex", "prompt": "b", "stage": a_stage["stage"],
                                            "attachments": [shot["path"]]})
    assert new.get("code") == "bad_attachment", new
    plain = await handlers["agent_run_open"]({"kind": "codex", "prompt": "b", "stage": a_stage["stage"]})
    assert "error" not in plain and plain["chat_dir"] != str(a_dir), "a new chat never runs in A's folder"
    await read_until(handlers, plain["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": plain["rid"]})
    # another session (B) sent with A's stage: refused, and A's folder is never removed
    other = await handlers["agent_run_open"]({"kind": "codex", "prompt": "c", "resume_id": "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b",
                                              "stage": a_stage["stage"], "attachments": [shot["path"]]})
    assert other.get("code") == "bad_attachment", other
    assert (a_dir / "draft.md").read_text() == "A's work" and Path(shot["path"]).exists()
    # A itself with its stage: fine, in its own folder
    again = await handlers["agent_run_open"]({"kind": "codex", "prompt": "", "resume_id": a_id,
                                              "stage": a_stage["stage"], "attachments": [shot["path"]]})
    assert "error" not in again and again["chat_dir"] == str(a_dir), again
    await read_until(handlers, again["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": again["rid"]})
    assert (a_dir / "draft.md").exists() and Path(shot["path"]).exists()
    # a fresh stage whose files moved to the session's folder is removed -- unless a session claims it
    fresh = await handlers["agent_attach_begin"]({"kind": "codex"})
    hub.tmp.update(fresh["stage"], session="someone-else")
    pic = await put_file(handlers, {"stage": fresh["stage"]}, "b.png", PNG)
    moved = await handlers["agent_run_open"]({"kind": "codex", "prompt": "", "resume_id": a_id,
                                              "stage": fresh["stage"], "attachments": [pic["path"]]})
    assert "error" not in moved, moved
    await read_until(handlers, moved["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": moved["rid"]})
    assert (chats(box) / fresh["stage"]).is_dir(), "claimed by a session: never removed"


async def test_the_sweep_keeps_folders_of_sessions_that_still_exist(hub, box):
    handlers = hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "prompt": "hi"})
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    orphan = hub.tmp.create("0badc0ffee00", kind="codex", session="gone-session")
    later = time.time() + 30 * 86400
    result = hub.tmp.sweep(now=later)
    assert Path(opened["chat_dir"]).is_dir(), "the session is still listed: its workspace stays"
    assert not orphan.exists() and result["rids"] == ["0badc0ffee00"]
    hub.meta.forget("codex", session_id)  # deleted (or forgotten): the usual rules again
    hub.tmp.sweep(now=later)
    assert not Path(opened["chat_dir"]).exists()


async def test_legacy_per_run_folders_stay_readable_until_swept(hub, box):
    legacy = box["root"] / ".anx" / "agents" / "tmp" / "r1" / "attachments"
    legacy.mkdir(parents=True)
    (legacy / "a.txt").write_text("old attachment")
    stat = (await hub.handlers()["agent_file_stat"]({"paths": [str(legacy / "a.txt")]}))["files"][0]
    assert stat["exists"] and "error" not in stat, stat
    assert hub.files._refused(box["root"] / ".anx" / "keys") is True, "the rest of the state stays refused"
    shutil.rmtree(box["root"] / ".anx" / "agents" / "tmp")
    assert hub.files._refused(legacy / "a.txt") is True, "swept: back to Agent Nexus' own state"


async def test_codex_may_write_the_session_folder_besides_a_chosen_project(hub, box):
    handlers = hub.handlers()
    (box["home"] / ".codex").mkdir(exist_ok=True)
    (box["home"] / ".codex" / "config.toml").write_text('[sandbox_workspace_write]\nwritable_roots = ["/opt/mine"]\n')
    log = box["tmp"] / "argv-roots.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    work = str(box["home"] / "proj")
    try:
        for permission in ("ask", "edits"):
            opened, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi", "workdir": work,
                                                                  "permission": permission})
            flag = next(a for a in argv if a.startswith("sandbox_workspace_write.writable_roots="))
            assert flag == "sandbox_workspace_write.writable_roots=[" + ", ".join(
                json.dumps(r) for r in (opened["chat_dir"], "/opt/mine")) + "]", flag
            assert argv[argv.index(flag) - 1] == "-c" and argv.index(flag) < argv.index("--sandbox")
        readonly, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi", "workdir": work,
                                                                "permission": "readonly"})
        assert not any(a.startswith("sandbox_workspace_write.") for a in argv)
        scratch, _, argv = await open_and_argv(handlers, log, {"kind": "codex", "prompt": "hi"})
        assert not any(a.startswith("sandbox_workspace_write.") for a in argv), "its cwd is the session folder already"
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


def test_gateway_folder_hint_names_the_real_cwd_of_a_session_kept_in_its_old_folder():
    v = {"mode": "gateway", "device": "笔记本", "workdir": "/home/u", "tmpdir": "/home/u/.agent-nexus/chats/k1",
         "context_device": "Mac", "context_workdir": "/data/exp"}
    kept = hub_mod.folder_hint(v, scratch=False)
    assert "当前目录是 /home/u" in kept and "本会话的文件夹 /home/u/.agent-nexus/chats/k1" in kept
    assert "当前目录 /home/u/.agent-nexus/chats/k1 是" not in kept and "Mac 上的 /data/exp" in kept
    moved = hub_mod.folder_hint({**v, "workdir": v["tmpdir"]}, scratch=True)
    assert "当前目录 /home/u/.agent-nexus/chats/k1 是本会话在 笔记本 上的草稿文件夹" in moved


# ---------------------------------------------------------------------------------------------- slash commands (§20)

async def test_slash_commands_are_listed_and_expanded_on_the_run_device(hub, box):
    handlers = hub.handlers()
    prompts = box["home"] / ".codex" / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "fix.md").write_text("---\ndescription: 修 bug\n---\nFix $1 carefully\n", encoding="utf-8")
    listed = await handlers["agent_commands"]({"kind": "codex", "workdir": str(box["home"] / "proj")})
    names = {c["name"]: c for c in listed["commands"]}
    assert listed["family"] == "codex" and names["prompts:fix"]["action"] == "expand" and names["new"]["action"] == "local"
    assert all("path" not in c for c in listed["commands"])
    preview = await handlers["agent_commands"]({"kind": "codex", "expand": {"id": "codex:user:prompts:fix", "args": "x"}})
    assert preview["text"] == "Fix x carefully" and preview["shown"] == "/prompts:fix x"
    assert (await handlers["agent_commands"]({"kind": "codex", "expand": {"id": "/etc/passwd"}}))["code"] == "unknown_command"
    assert (await handlers["agent_commands"]({"kind": "nope"}))["code"] == "unknown_kind"

    log = box["tmp"] / "argv-cmd.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened = await handlers["agent_run_open"]({"kind": "codex", "prompt": "/prompts:fix a", "shown": "/forged",
                                                   "command": {"id": "codex:user:prompts:fix", "args": "a"}})
        assert "error" not in opened, opened
        assert opened["expanded"] == "Fix a carefully"
        events = await read_until(handlers, opened["rid"], turns_ended(1))
        assert json.loads(log.read_text().splitlines()[-1])["prompt"] == "Fix a carefully"
        user = next(e for e in events if e["type"] == "user")
        assert user["text"] == "/prompts:fix a" and user["expanded"] == "Fix a carefully"
        session_id = next(e["session_id"] for e in events if e.get("session_id"))
        assert hub.meta.get("codex", session_id).get("first_prompt") == "/prompts:fix a"
        sent = await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "/init", "command": {"id": "codex:builtin:init"}})
        assert sent["ok"] and sent["expanded"].startswith("Generate a file named AGENTS.md")
        await read_until(handlers, opened["rid"], turns_ended(2))
        assert json.loads(log.read_text().splitlines()[-1])["prompt"].startswith("Generate a file named AGENTS.md")
        # an ordinary send never shows other text than it sends
        await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "plain", "shown": "/fake"})
        events = await read_until(handlers, opened["rid"], turns_ended(3))
        assert [e["text"] for e in events if e["type"] == "user"][-1] == "plain"
        bad = await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "/x", "command": {"id": "codex:user:prompts:gone"}})
        assert bad["code"] == "unknown_command"
        await handlers["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_slash_commands_of_a_gateway_chat_skip_the_project_folder(hub, box):
    proj = box["home"] / "proj"
    (proj / ".claude" / "commands").mkdir(parents=True)
    (proj / ".claude" / "commands" / "deploy.md").write_text("deploy it", encoding="utf-8")
    handlers = hub.handlers()
    direct = await handlers["agent_commands"]({"kind": "claude", "workdir": str(proj)})
    assert any(c["name"] == "deploy" and c["scope"] == "project" for c in direct["commands"]) and direct["project"]
    via = await handlers["agent_commands"]({"kind": "claude", "workdir": str(proj), "context": {"mode": "gateway"}})
    assert not any(c["name"] == "deploy" for c in via["commands"]) and not via["project"]


async def test_a_claude_command_list_is_kept_for_the_next_chat_of_that_cli(hub, box):
    handlers = hub.handlers()
    before = await handlers["agent_commands"]({"kind": "claude"})
    assert "live" not in before
    opened = await handlers["agent_run_open"]({"kind": "claude", "prompt": "hi"})
    assert "error" not in opened, opened
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    announced = [e for e in events if e["type"] == "commands"]
    assert len(announced) == 1 and "fix-issue" in announced[0]["names"]
    during = await handlers["agent_commands"]({"kind": "claude", "rid": opened["rid"]})
    assert "fix-issue" in during["live"]["names"]
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    # a new chat (no run yet) gets the list Claude announced last; another CLI does not
    after = await handlers["agent_commands"]({"kind": "claude"})
    assert after["live"]["source"] == "cli" and "fix-issue" in after["live"]["names"]
    assert "live" not in await handlers["agent_commands"]({"kind": "codex"})


async def test_a_command_list_from_another_folder_or_account_keeps_its_project_names_there(hub, box):
    """§20: a list Claude announced in folder A (its .claude/commands there included) is offered to a new chat in A
    as it is, in folder B or with no folder without A's own project names, and never to another run-as account."""
    a, b = box["home"] / "proj", box["home"] / "other"
    b.mkdir()
    (a / ".claude" / "commands").mkdir(parents=True)
    (a / ".claude" / "commands" / "fix-issue.md").write_text("fix it", encoding="utf-8")
    handlers = hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "claude", "prompt": "hi", "workdir": str(a) + "/"})
    assert "error" not in opened, opened
    await read_until(handlers, opened["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    here = await handlers["agent_commands"]({"kind": "claude", "workdir": str(a)})
    assert "fix-issue" in here["live"]["names"]
    for elsewhere in ({"kind": "claude", "workdir": str(b)}, {"kind": "claude"},
                      {"kind": "claude", "workdir": str(a), "context": {"mode": "gateway"}}):
        live = (await handlers["agent_commands"](elsewhere))["live"]
        assert "fix-issue" not in live["names"] and "review" in live["names"], elsewhere
    # another run-as account served by this hub: a list keyed by another home is not this one's
    hub.runs.commands_seen = {(k[0], "/home/example", k[2]): v for k, v in hub.runs.commands_seen.items()}
    assert "live" not in await handlers["agent_commands"]({"kind": "claude", "workdir": str(a)})


async def test_a_project_command_changed_after_its_preview_is_refused(hub, box):
    """§20: a .gemini/commands file is listed and previewed with its content hash; expanding it with an old hash
    (the file changed after the preview, e.g. a branch switch) is refused instead of sending the new text."""
    proj = box["home"] / "proj"
    (proj / ".gemini" / "commands").mkdir(parents=True)
    path = proj / ".gemini" / "commands" / "plan.toml"
    path.write_text('description = "plan"\nprompt = "Plan {{args}}"\n', encoding="utf-8")
    handlers = hub.handlers()
    listed = await handlers["agent_commands"]({"kind": "gemini", "workdir": str(proj)})
    entry = next(c for c in listed["commands"] if c["name"] == "plan")
    assert entry["scope"] == "project" and len(entry["sha"]) == 32
    preview = await handlers["agent_commands"]({"kind": "gemini", "workdir": str(proj),
                                                "expand": {"id": entry["id"], "args": "x", "sha": entry["sha"]}})
    assert preview["text"] == "Plan x" and preview["sha"] == entry["sha"]
    path.write_text('prompt = "Do something else {{args}}"\n', encoding="utf-8")
    changed = await handlers["agent_commands"]({"kind": "gemini", "workdir": str(proj),
                                                "expand": {"id": entry["id"], "args": "x", "sha": entry["sha"]}})
    assert changed["code"] == "command_changed"


async def test_remote_callers_cannot_switch_a_run_to_full_unless_allowed(hub, box):
    remote = hub_mod.remote_handlers(hub.handlers(), allow_full=False)
    refused = await remote["agent_run_send"]({"rid": "any", "prompt": "x", "permission": "full"})
    assert refused["code"] == "permission_disabled" and refused["error"] == hub_mod.FULL_REFUSED
    # any other mode goes through to the run (here: none)
    assert (await remote["agent_run_send"]({"rid": "any", "prompt": "x", "permission": "ask"}))["code"] == "not_found"


async def test_claude_permission_switch_rederives_the_connectors_allowed_tools(box):
    """§5: switching an open Claude run's mode re-derives --allowedTools and the approval server for the next turn."""
    hub, link = linked_hub(box, FakeLocal(auto=False))
    link.probe.put(link.account_name(None), "claude", {"state": "absent", "connectors": [], "source": "probe"})
    handlers = hub.handlers()
    log = box["tmp"] / "argv-claude-switch.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened = await handlers["agent_run_open"]({"kind": "claude", "workdir": str(box["home"] / "proj"),
                                                   "prompt": "hi", "permission": "full"})
        assert "error" not in opened, opened
        await read_until(handlers, opened["rid"], turns_ended(1))
        first = json.loads(log.read_text().splitlines()[-1])
        assert "--allowedTools" not in first and "--dangerously-skip-permissions" in first
        sent = await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "again", "permission": "readonly"})
        assert sent["permission"] == "readonly"
        await read_until(handlers, opened["rid"], turns_ended(2))
        second = json.loads(log.read_text().splitlines()[-1])
        allowed = second[second.index("--allowedTools") + 1].split(",")
        assert "mcp__agent-nexus__device_list" in allowed and "mcp__agent-nexus__mail_send" not in allowed
        assert "--dangerously-skip-permissions" not in second and "--resume" in second
        sent = await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "third", "permission": "ask"})
        await read_until(handlers, opened["rid"], turns_ended(3))
        third = json.loads(log.read_text().splitlines()[-1])
        config = json.loads(open(third[third.index("--mcp-config") + 1], encoding="utf-8").read())["mcpServers"]
        assert "anx" in config and "agent-nexus" in config
        assert "mcp__agent-nexus__ask_user" in third[third.index("--allowedTools") + 1].split(",")
        listed = (await handlers["agent_run_list"]({}))["runs"]
        assert next(r for r in listed if r["rid"] == opened["rid"])["permission"] == "ask"
        await handlers["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)
        hub.close()
