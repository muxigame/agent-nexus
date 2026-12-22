"""Projects on the device (docs/projects.md §4.2, §5, §6.2, §8; slice S3): agent_nexus/agents/hub.py's project
handlers and project turns, runner.py's per-turn automatic approval and system-prompt swap, the ACP allow-only
choice, the session pointer, the ``project_team`` fragment and web.py's wiring.

The same fake CLIs as test_agents_hub.py. The gateway is a fake that answers ``project_take`` / ``project_ack`` /
``project_bind`` and checks every call it gets against schemas/project-wire.v1.json (S0); the gateway's own calls
are built from that file's examples.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import sys
import time

import pytest
from test_agents_hub import (  # noqa: F401 - box is a fixture
    FakeGateway,
    box,
    read_until,
    shim,
    turns_ended,
)
from test_project_wire import OPS as WIRE
from test_project_wire import valid

from agent_nexus.agents import adapters, prompts, sessions
from agent_nexus.agents import hub as hub_mod
from agent_nexus.agents.hub import AgentHub
from agent_nexus.agents.registry import definitions

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are /bin/sh shims")

#: sessions the fixture home already has (tests/fixtures/agent_sessions)
CODEX_SESSION = "019a6f2e-3c4d-7e8f-9a0b-1c2d3e4f5a6b"
PID, MID = "p_0a1b2c3d4e5f", "m_111111111111"


def snapshot(**changes) -> dict:
    base = copy.deepcopy(WIRE["agent_project_join"]["examples"][0]["params"]["project"])
    base.update(changes)
    return base


def lease(n: int) -> str:
    return f"pl_{n:020x}"


def job(n: int) -> str:
    return f"pj_{n:020x}"


def take(prompt: str, n: int = 1, permission: str = "full", hop: int = 0, **extra) -> dict:
    answer = {"prompt": prompt, "lease_id": lease(n), "permission": permission,
              "auto_approve": permission == "full", "hop": hop, "message_ids": [f"01J{n:023d}"], **extra}
    assert valid("/ops/project_take/result", answer), answer
    return answer


class ProjectGateway(FakeGateway):
    """A gateway with projects/1: hands out 32-hex handles, answers takes from ``takes[job_id]`` (a dict, or a
    callable of the args), and checks the device's project calls against the wire schema."""

    def __init__(self):
        super().__init__()
        self.takes: dict = {}
        self.mail: dict[str, str] = {}
        self.bind_answer: dict = {"ok": True}

    def of(self, op: str) -> list[dict]:
        return [args for name, args in self.calls if name == op]

    async def __call__(self, op: str, args: dict):
        if op in WIRE and WIRE[op]["direction"] == "device->gateway":
            assert valid(f"/ops/{op}/params", args), (op, args)
            self.calls.append((op, dict(args)))
            if op == "project_take":
                answer = self.takes.get(args["job_id"], {"prompt": None})
                if not callable(answer):
                    return copy.deepcopy(answer)
                answer = answer(args)
                return await answer if inspect.isawaitable(answer) else answer
            if op == "project_bind":
                return dict(self.bind_answer)
            return {"ok": True}
        if op == "agent_mail_take":
            self.calls.append((op, dict(args)))
            prompts_ = [self.mail.pop(j) for j in args["job_ids"] if j in self.mail]
            return {"prompt": "\n".join(prompts_) or None, "message_ids": []}
        result = await super().__call__(op, args)
        if op == "agent_handle" and isinstance(result, dict):
            result["workspace_id"] = f"{len(self.calls):032x}"
        return result


class Gate:
    """``agents.allow_full_remote`` that a test can flip while the hub runs."""

    def __init__(self, value: bool = True):
        self.value = value

    def __call__(self) -> bool:
        return self.value


@pytest.fixture
def gate():
    return Gate(True)


@pytest.fixture
def phub(box, gate, monkeypatch):  # noqa: F811 - the fixture imported above
    monkeypatch.setattr(hub_mod, "MAIL_GRACE_S", 0.05)
    shim(box["bin"], "dsh", "dsh")
    instance = AgentHub(box["root"], gateway=ProjectGateway(), workspaces=list, allow_full_remote=gate,
                        device=lambda: {"id": "pc-1", "name": "笔记本", "gateway": "https://gw.example"})
    yield instance
    instance.close()


async def until(pred, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


def project_turns(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "user" and e.get("origin") == "project"]


def acks(gateway: ProjectGateway, state: str | None = None) -> list[dict]:
    return [a for a in gateway.of("project_ack") if state is None or a["state"] == state]


async def open_run(phub, box, kind: str = "codex", prompt: str = "hello", **extra) -> tuple[dict, list[dict]]:
    handlers = phub.handlers()
    opened = await handlers["agent_run_open"]({"kind": kind, "workdir": str(box["home"] / "proj"), "prompt": prompt,
                                               "permission": "ask", **extra})
    assert "error" not in opened, opened
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    return opened, events


# ---------------------------------------------------------------------------------------------- remote_handlers

async def test_remote_handlers_force_full_off_and_strip_private_fields(gate):
    seen: dict[str, dict] = {}

    def recorder(name: str):
        async def handler(params=None):
            seen[name] = params
            return {"ok": True}
        return handler

    base = {name: recorder(name) for name in ("agent_info", "agent_run_send", "agent_run_open", *hub_mod.PROJECT_OPS)}
    gate.value = False
    remote = hub_mod.remote_handlers(base, allow_full=gate)
    assert set(remote) == set(base) | {"agent_sidebar"}
    # A caller-supplied identity is not authority in this adapter.
    assert await remote["agent_sidebar"]({"_session_identity": {"role": "owner"}}) == {
        "sessions": [], "available": False, "next": None}

    join = copy.deepcopy(WIRE["agent_project_join"]["examples"][0]["params"])
    assert join["project"]["full"] is True
    await remote["agent_project_join"]({**join, "_remote": True, "via": "x", "auto_approve": True,
                                        "project": {**join["project"], "auto_approve": True}})
    assert seen["agent_project_join"]["project"]["full"] is False
    assert valid("/ops/agent_project_join/params", seen["agent_project_join"])

    run_open = copy.deepcopy(WIRE["agent_run_open"]["examples"][0]["params"])
    run_open["project"]["full"] = True
    answer = await remote["agent_run_open"]({**run_open, "permission": "full", "auto_approve": True, "via": "m:x"})
    assert answer == {"ok": True}, "a project open ignores the permission instead of refusing it"
    sent = seen["agent_run_open"]
    assert sent["project"]["full"] is False and "permission" not in sent and valid("/ops/agent_run_open/params", sent)
    refused = await remote["agent_run_open"]({"kind": "codex", "permission": "full"})
    assert refused["code"] == "permission_disabled"
    assert (await remote["agent_run_send"]({"rid": "r", "permission": "full"}))["code"] == "permission_disabled"

    notice = copy.deepcopy(WIRE["agent_project_notice"]["examples"][2]["params"])
    await remote["agent_project_notice"]({**notice, "_remote": 1})
    assert seen["agent_project_notice"]["snapshot"]["full"] is False
    assert valid("/ops/agent_project_notice/params", seen["agent_project_notice"])
    await remote["agent_project_leave"]({"kind": "codex", "session_id": "s", "project_id": PID, "via": "x"})
    assert "via" not in seen["agent_project_leave"]

    # the setting as it is now: the next call follows a change
    gate.value = True
    await remote["agent_project_join"](join)
    assert seen["agent_project_join"]["project"]["full"] is True
    assert (await remote["agent_run_open"]({"kind": "codex", "permission": "full"})) == {"ok": True}
    # a plain bool still works (older callers)
    assert set(hub_mod.remote_handlers(base, allow_full=False)) == set(base) | {"agent_sidebar"}


# ---------------------------------------------------------------------------------------------- join / leave

async def test_join_switches_an_idle_run_reports_access_and_renders_the_prompt(phub, box, gate):
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened, events = await open_run(phub, box)
        session_id = next(e["session_id"] for e in events if e.get("session_id"))
        join = phub.project_handlers()["agent_project_join"]
        joined = await join({"kind": "codex", "rid": opened["rid"], "project": snapshot()})
        assert valid("/ops/agent_project_join/result", joined), joined
        assert joined == {"access": "full", "session_id": session_id, "rid": opened["rid"], "handle": opened["handle"]}
        run = phub.runs.runs[opened["rid"]]
        assert run.permission == "full" and run.project_id == PID and run.turn_auto_approve is False
        pointer = phub.meta.get("codex", session_id)["project"]
        assert pointer == {"id": PID, "member_id": MID, "name": "星图", "member_name": "前端", "rev": 3}
        assert phub.meta.apply([{"kind": "codex", "id": session_id}])[0]["project"]["name"] == "星图"
        # the next turn's system prompt has the project (Codex reads it from opts every turn)
        await phub.handlers()["agent_run_send"]({"rid": opened["rid"], "prompt": "again"})
        await read_until(phub.handlers(), opened["rid"], turns_ended(2))
        argv = json.loads(log.read_text().splitlines()[-1])["argv"]
        text = next(a for a in argv if a.startswith("developer_instructions="))
        assert "你是项目「星图」的成员 @前端" in text and "@后端 — Codex @ 台式机" in text and opened["handle"] in text
        # a second project: refused with the first one's name; the same project again is fine
        other = await join({"kind": "codex", "session_id": session_id, "project": snapshot(id="p_999999999999")})
        assert other["code"] == "in_other_project" and other["project_id"] == PID and other["project_name"] == "星图"
        assert valid("/ops/agent_project_join/result", other) is False  # an error, not a result
        gate.value = False  # the device says no: the fallback, with the reason
        again = await join({"kind": "codex", "session_id": session_id, "project": snapshot()})
        assert (again["access"], again["reason"]) == ("ask", "permission_disabled") and run.permission == "ask"
        assert phub.runs.runs[opened["rid"]].context["project"]["full"] is False
        await phub.handlers()["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_join_without_a_run_and_leave(phub, box):
    handlers = phub.project_handlers()
    assert set(handlers) == set(hub_mod.PROJECT_OPS) and not set(hub_mod.PROJECT_OPS) & set(hub_mod.OPS)
    missing = await handlers["agent_project_join"]({"kind": "codex", "session_id": "nope-1", "project": snapshot()})
    assert missing["code"] == "no_session"
    assert (await handlers["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION}))["code"] == "bad_request"
    joined = await handlers["agent_project_join"]({"kind": "dsh", "session_id": "nope-2", "project": snapshot()})
    assert joined["code"] == "no_session"
    joined = await handlers["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION,
                                                   "project": snapshot(fallback="edits")})
    assert joined == {"access": "full", "session_id": CODEX_SESSION, "rid": None, "handle": None}
    assert valid("/ops/agent_project_join/result", joined)
    leave = handlers["agent_project_leave"]
    other = await leave({"kind": "codex", "session_id": CODEX_SESSION, "project_id": "p_999999999999"})
    assert other == {"left": False, "session_id": CODEX_SESSION}
    left = await leave({"kind": "codex", "session_id": CODEX_SESSION, "project_id": PID})
    assert left == {"left": True, "session_id": CODEX_SESSION} and valid("/ops/agent_project_leave/result", left)
    assert "project" not in phub.meta.get("codex", CODEX_SESSION)
    assert (await leave({"kind": "codex", "session_id": CODEX_SESSION, "project_id": PID}))["left"] is False
    assert (await leave({"kind": "codex"}))["code"] == "bad_request"


async def test_dsh_has_no_full_mode_and_reports_it(phub, box):
    d = definitions()["dsh"]
    assert "full" not in d.permission_flags
    assert phub._project_permission(d, "full", "ask") == ("ask", True, "full", "no_full_mode")
    assert phub._project_permission(definitions()["codex"], "full", "edits") == ("full", True, "full", None)
    assert phub._project_permission(d, "edits", "edits")[:3] == ("ask", False, "ask")


# ---------------------------------------------------------------------------------------------- deliveries

async def test_a_delivery_for_an_idle_run_takes_sends_and_acks(phub, box, gate):
    gateway: ProjectGateway = phub.gateway
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened, _ = await open_run(phub, box)
        rid = opened["rid"]
        await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": rid, "project": snapshot()})
        notice = phub.project_handlers()["agent_project_notice"]
        params = {"type": "deliver", "job_id": job(1), "project_id": PID, "member_id": MID, "kind": "codex",
                  "rid": rid, "handle": opened["handle"]}
        assert valid("/ops/agent_project_notice/params", params)
        gate.value = False  # the gateway grants full, the device does not: the fallback, no automatic approval
        gateway.takes[job(1)] = take("── #01 · 来自 主人 → @前端 ──\n│ 改登录", 1)
        answer = await notice(params)
        assert answer == {"accepted": True, "state": "turn", "rid": rid}
        assert valid("/ops/agent_project_notice/result", answer)
        events = await read_until(phub.handlers(), rid, turns_ended(2))
        [turn] = project_turns(events)
        assert turn["origin_meta"]["project_name"] == "星图" and turn["origin_meta"]["lease_id"] == lease(1)
        assert gateway.of("project_take")[0] == {"job_id": job(1), "project_id": PID, "member_id": MID, "rid": rid,
                                                 "fresh": True, "snapshot_rev": 3}
        await until(lambda: acks(gateway, "ended"))
        assert [a["state"] for a in acks(gateway)] == ["started", "ended"]
        assert acks(gateway, "ended")[0]["final_text"].startswith("codex: ── #01")
        run = phub.runs.runs[rid]
        assert run.permission == "ask" and run.turn_auto_approve is False
        argv = json.loads(log.read_text().splitlines()[-1])["argv"]
        assert "--dangerously-bypass-approvals-and-sandbox" not in argv
        # the device's setting changes: the next turn follows it (full, and the approval is automatic for that turn)
        gate.value = True
        gateway.takes[job(2)] = take("下一条", 2)
        seen: list[bool] = []
        original = phub.runs.send

        async def spy(params, **kw):
            seen.append(kw.get("auto_approve"))
            return await original(params, **kw)
        phub.runs.send = spy
        assert (await notice({**params, "job_id": job(2)}))["state"] == "turn"
        await read_until(phub.handlers(), rid, turns_ended(3))
        await until(lambda: len(acks(gateway, "ended")) == 2)
        assert seen == [True] and run.permission == "full" and run.turn_auto_approve is False  # cleared at the end
        assert gateway.of("project_take")[1]["fresh"] is False
        # nothing to send (taken meanwhile): no turn, no ack
        assert (await notice({**params, "job_id": job(3)}))["state"] == "turn"
        await until(lambda: len(gateway.of("project_take")) == 3)
        await asyncio.sleep(0.3)
        assert len(project_turns(await read_until(phub.handlers(), rid, turns_ended(3)))) == 2
        assert len(acks(gateway)) == 4
        # an owner's turn is never approved automatically
        await phub.handlers()["agent_run_send"]({"rid": rid, "prompt": "owner"})
        assert run.turn_auto_approve is False
        await phub.handlers()["agent_run_close"]({"rid": rid})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_notice_errors_and_refresh(phub, box):
    notice = phub.project_handlers()["agent_project_notice"]
    base = {"type": "deliver", "job_id": job(1), "project_id": PID, "member_id": MID, "kind": "codex"}
    assert (await notice({**base, "session_id": "deleted-session-01"}))["code"] == "no_session"
    assert (await notice({**base, "session_id": CODEX_SESSION}))["code"] == "gone"  # not a member
    assert (await notice({**base, "job_id": "w_1", "session_id": CODEX_SESSION}))["code"] == "bad_request"
    assert (await notice({**base, "type": "nope", "session_id": CODEX_SESSION}))["code"] == "bad_request"
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION,
                                                         "project": snapshot()})
    assert (await notice({**base, "member_id": "m_222222222222", "session_id": CODEX_SESSION}))["code"] == "gone"
    refresh = {"type": "refresh", "project_id": PID, "member_id": MID, "kind": "codex", "session_id": CODEX_SESSION,
               "snapshot": snapshot(name="星图 2", rev=8)}
    answer = await notice(refresh)
    assert answer == {"accepted": True, "state": "refreshed", "session_id": CODEX_SESSION, "turn": None}
    assert valid("/ops/agent_project_notice/result", answer)
    assert phub.meta.get("codex", CODEX_SESSION)["project"]["name"] == "星图 2"
    bad = await notice({**refresh, "snapshot": snapshot(id="p_999999999999")})
    assert bad["code"] == "bad_request"
    # by handle only: the session that last ran with that handle
    phub.meta.set("codex", CODEX_SESSION, handle={"handle": "ab" * 16, "device": "pc-1"})
    by_handle = await notice({"type": "refresh", "project_id": PID, "member_id": MID, "kind": "codex",
                              "handle": "ab" * 16, "snapshot": snapshot(rev=9)})
    assert by_handle["state"] == "refreshed" and by_handle["session_id"] == CODEX_SESSION


async def test_a_closed_member_is_reopened_after_the_take_with_the_turns_permission(phub, box):
    gateway: ProjectGateway = phub.gateway
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        handlers = phub.handlers()
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                   "prompt": "hi", "resume_id": CODEX_SESSION, "permission": "ask"})
        await read_until(handlers, opened["rid"], turns_ended(1))
        await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": opened["rid"],
                                                             "project": snapshot()})
        await handlers["agent_run_close"]({"rid": opened["rid"]})  # the reaper took it: the gateway tells again
        gateway.calls.clear()
        gateway.takes[job(5)] = take("请看一下", 5, snapshot=snapshot(rev=4, member_prompt="负责 web 前端。"))
        answer = await phub.project_handlers()["agent_project_notice"](
            {"type": "deliver", "job_id": job(5), "project_id": PID, "member_id": MID, "kind": "codex",
             "session_id": CODEX_SESSION, "rid": opened["rid"]})
        assert answer == {"accepted": True, "state": "reopen", "session_id": CODEX_SESSION}
        await until(lambda: acks(gateway, "ended"))
        ops = [op for op, _ in gateway.calls]
        assert ops.index("project_take") < ops.index("agent_handle"), "take first, then open"
        assert gateway.of("project_take")[0]["fresh"] is True and gateway.of("project_take")[0]["snapshot_rev"] is None
        [bound] = gateway.of("project_bind")
        assert bound["state"] == "live" and bound["session_id"] == CODEX_SESSION and len(bound["handle"]) == 32
        assert [a["state"] for a in acks(gateway)] == ["started", "ended"]
        run = next(r for r in phub.runs.runs.values() if r.session_id == CODEX_SESSION)
        assert run.permission == "full" and run.context["project"]["rev"] == 4
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        assert lines[-1]["prompt"].endswith("请看一下") and "--dangerously-bypass-approvals-and-sandbox" in lines[-1]["argv"]
        events = await read_until(handlers, run.rid, turns_ended(1))
        assert project_turns(events)[0]["origin_meta"]["member_name"] == "前端"
        assert not any(e.get("type") == "error" and e.get("level") == "notice" and e.get("permission")
                       for e in events), "opened in the right mode: no switch"
        await handlers["agent_run_close"]({"rid": run.rid})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_take_gone_clears_the_pointer_and_a_full_device_fails_the_lease(phub, box, monkeypatch):
    gateway: ProjectGateway = phub.gateway
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION,
                                                         "project": snapshot()})
    phub.meta.set("codex", CODEX_SESSION, cwd=str(box["home"] / "proj"))
    notice = phub.project_handlers()["agent_project_notice"]
    params = {"type": "deliver", "job_id": job(6), "project_id": PID, "member_id": MID, "kind": "codex",
              "session_id": CODEX_SESSION}
    monkeypatch.setattr(phub.runs, "max_runs", 0)
    gateway.takes[job(6)] = take("hi", 6)
    assert (await notice(params))["state"] == "reopen"
    await until(lambda: acks(gateway, "failed"))
    assert acks(gateway, "failed")[0] == {"lease_id": lease(6), "state": "failed", "error": "too_many_runs"}
    gateway.takes[job(7)] = {"error": "这个成员已经移出项目", "code": "gone"}
    assert (await notice({**params, "job_id": job(7)}))["state"] == "reopen"
    await until(lambda: "project" not in phub.meta.get("codex", CODEX_SESSION))
    assert (await notice({**params, "job_id": job(8)}))["code"] == "gone"


async def test_one_kind_per_turn_project_first_then_mail(phub, box):
    gateway: ProjectGateway = phub.gateway
    opened, _ = await open_run(phub, box)
    rid = opened["rid"]
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": rid, "project": snapshot()})
    gateway.takes[job(9)] = take("项目消息", 9)
    gateway.mail["w_" + "0" * 19 + "1"] = "[agent-nexus] 主人的邮件"
    phub._mail[rid] = [{"project": job(9), "project_id": PID, "member_id": MID}, {"job": "w_" + "0" * 19 + "1"}]
    await phub._mail_drain(phub.runs.runs[rid])
    events = await read_until(phub.handlers(), rid, lambda ev: turns_ended(3)(ev))
    users = [e for e in events if e["type"] == "user"]
    assert [u.get("origin") for u in users] == [None, "project", "mail"]
    assert "主人的邮件" not in users[1]["text"] and "项目消息" not in users[2]["text"]
    await phub.handlers()["agent_run_close"]({"rid": rid})


async def test_a_notice_told_again_during_the_take_does_not_take_the_job_twice(phub, box):
    """The gateway tells a job again (its retell) while the device still waits on ``project_take`` for it: one
    drain per run, so the job is taken once and its turn runs -- not a second take whose lease steals the
    messages and then fails as busy (the gateway would hold them back for its backoff)."""
    gateway: ProjectGateway = phub.gateway
    opened, _ = await open_run(phub, box)
    rid = opened["rid"]
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": rid, "project": snapshot()})
    released = asyncio.Event()

    async def slow_take(_args):
        await released.wait()
        return take("慢慢取", 10)

    gateway.takes[job(10)] = slow_take
    notice = phub.project_handlers()["agent_project_notice"]
    params = {"type": "deliver", "job_id": job(10), "project_id": PID, "member_id": MID, "kind": "codex", "rid": rid}
    assert (await notice(params))["state"] == "turn"
    await until(lambda: gateway.of("project_take"))
    assert (await notice(params))["state"] == "turn"   # told again while the take is out
    await asyncio.sleep(0.2)
    released.set()
    events = await read_until(phub.handlers(), rid, turns_ended(2))
    assert len(project_turns(events)) == 1
    await asyncio.sleep(0.3)
    assert not acks(gateway, "failed"), acks(gateway, "failed")
    # the second notice is taken after the turn, finds nothing more and starts no turn
    assert len(gateway.of("project_take")) <= 2
    await phub.handlers()["agent_run_close"]({"rid": rid})


# ---------------------------------------------------------------------------------------------- new member

async def test_a_new_member_opens_with_its_intro_turn_and_binds(phub, box, gate):
    gateway: ProjectGateway = phub.gateway
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        params = copy.deepcopy(WIRE["agent_run_open"]["examples"][0]["params"])
        params.update(workdir=str(box["home"] / "proj"), permission="full")
        params["project"]["full"] = True
        gate.value = False
        opened = await phub.handlers()["agent_run_open"](params)
        assert "error" not in opened, opened
        assert valid("/ops/agent_run_open/result", opened)
        assert (opened["access"], opened["reason"]) == ("ask", "permission_disabled") and opened["permission"] == "ask"
        events = await read_until(phub.handlers(), opened["rid"], turns_ended(1))
        [intro] = project_turns(events)
        assert intro["origin_meta"]["intro"] is True and intro["origin_meta"]["member_name"] == "后端"
        session_id = next(e["session_id"] for e in events if e.get("session_id"))
        bound = await until(lambda: gateway.of("project_bind"))
        assert bound[0] == {"project_id": PID, "member_id": "m_222222222222", "kind": "codex", "session_id": session_id,
                            "rid": opened["rid"], "handle": opened["handle"], "state": "live"}
        assert phub.meta.get("codex", session_id)["project"]["member_name"] == "后端"
        assert not acks(gateway), "the intro turn has no lease"
        argv = json.loads(log.read_text().splitlines()[0])["argv"]
        text = next(a for a in argv if a.startswith("developer_instructions="))
        assert "你是项目「星图」的成员 @后端" in text and "台式机:/srv/api — 后端代码" in text
        # a bad snapshot
        assert (await phub.handlers()["agent_run_open"]({**params, "project": {"id": "x"}}))["code"] == "bad_request"
        await phub.handlers()["agent_run_close"]({"rid": opened["rid"]})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_fork_moves_the_pointer_and_delete_reports_gone(phub, box):
    gateway: ProjectGateway = phub.gateway
    opened, events = await open_run(phub, box)
    old = next(e["session_id"] for e in events if e.get("session_id"))
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": opened["rid"], "project": snapshot()})
    run = phub.runs.runs[opened["rid"]]
    run.context["project_bound"] = old
    run.adapter.forked_from = old
    run.adapter.session_id = "019a0000-0000-7000-8000-000000000001"
    phub._on_session(run)
    forked = await until(lambda: gateway.of("project_bind"))
    assert forked[0]["state"] == "forked" and forked[0]["old_session_id"] == old
    assert "project" not in phub.meta.get("codex", old)
    assert phub.meta.get("codex", run.adapter.session_id)["project"]["id"] == PID
    await phub.handlers()["agent_run_close"]({"rid": opened["rid"]})
    # the fixture session joined, then deleted on the device
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION,
                                                         "project": snapshot(member_id="m_333333333333")})
    deleted = await phub.handlers()["agent_session_meta"]({"kind": "codex", "id": CODEX_SESSION, "delete_file": True})
    assert deleted["ok"]
    gone = await until(lambda: [b for b in gateway.of("project_bind") if b["state"] == "gone"])
    assert gone[0] == {"project_id": PID, "member_id": "m_333333333333", "kind": "codex", "session_id": CODEX_SESSION,
                       "rid": None, "handle": None, "state": "gone"}


# ---------------------------------------------------------------------------------------------- approvals

async def test_automatic_approval_only_in_a_project_turn_and_never_for_questions(phub, box):
    handlers = phub.handlers()
    opened, _ = await open_run(phub, box, kind="claude")
    run = phub.runs.runs[opened["rid"]]
    assert run.permission == "ask"
    # a project turn with turn_auto_approve: the approval MCP's request is allowed at once, by the project
    await phub.runs.send({"rid": run.rid, "prompt": "approve"}, origin="project", auto_approve=True)
    assert run.turn_auto_approve is True
    events = await read_until(handlers, run.rid, turns_ended(2))
    approvals = [e for e in events if e["type"] == "approval"]
    assert approvals and all(a["state"] == "allowed" for a in approvals)
    assert approvals[-1].get("auto") is True and approvals[-1].get("by") == "project"
    assert run.turn_auto_approve is False, "cleared when the turn ended"
    # the owner's own turn: the card waits for the owner
    await handlers["agent_run_send"]({"rid": run.rid, "prompt": "approve"})
    pending = await read_until(handlers, run.rid, lambda ev: any(e["type"] == "approval" and e["state"] == "pending"
                                                                 for e in ev))
    card = next(e for e in pending if e["type"] == "approval" and e["state"] == "pending")
    await handlers["agent_run_answer"]({"rid": run.rid, "approval_id": card["id"], "allow": True})
    await read_until(handlers, run.rid, turns_ended(3))
    # a question is never answered for the owner, even in a project turn
    run.turn_auto_approve = True
    waiting: list[str] = []
    phub.runs.on_waiting = lambda r, what: waiting.append(what)
    task = asyncio.ensure_future(phub.runs.approval_request(run.token, {"tool_name": "AskUserQuestion",
                                                                         "input": {"questions": []}}))
    await until(lambda: run.approvals)
    assert waiting == ["question"]
    [approval_id] = list(run.approvals)
    await handlers["agent_run_answer"]({"rid": run.rid, "approval_id": approval_id, "allow": False})
    assert (await task)["behavior"] == "deny"
    allowed = await asyncio.wait_for(
        phub.runs.approval_request(run.token, {"tool_name": "Bash", "input": {"command": "ls"}}), 5)
    assert allowed["behavior"] == "allow"
    # switching the permission clears it
    await phub.runs._switch_permission(run, "edits")
    assert run.turn_auto_approve is False
    await handlers["agent_run_close"]({"rid": run.rid})


async def test_dsh_full_runs_as_ask_with_in_band_approvals_allowed(phub, box):
    gateway: ProjectGateway = phub.gateway
    handlers = phub.handlers()
    opened, _ = await open_run(phub, box, kind="dsh")
    rid = opened["rid"]
    await phub.project_handlers()["agent_project_join"]({"kind": "dsh", "rid": rid, "project": snapshot()})
    gateway.takes[job(11)] = take("perm please", 11)
    await phub.project_handlers()["agent_project_notice"]({"type": "deliver", "job_id": job(11), "project_id": PID,
                                                           "member_id": MID, "kind": "dsh", "rid": rid})
    events = await read_until(handlers, rid, turns_ended(2))
    run = phub.runs.runs[rid]
    assert run.permission == "ask"
    approvals = [e for e in events if e["type"] == "approval"]
    assert [a["state"] for a in approvals] == ["allowed"] and approvals[0]["by"] == "project"
    assert any(e["type"] == "message" and "perm: yes" in e.get("text", "") for e in events), "allow_once was chosen"
    await until(lambda: acks(gateway, "ended"))
    assert "perm: yes" in acks(gateway, "ended")[0]["final_text"]
    # the owner's turn on the same run: a card, and the project turn's member card says nothing about it
    await handlers["agent_run_send"]({"rid": rid, "prompt": "perm again"})
    pending = await read_until(handlers, rid, lambda ev: any(e["type"] == "approval" and e["state"] == "pending"
                                                             for e in ev))
    card = next(e for e in pending if e["type"] == "approval" and e["state"] == "pending")
    await handlers["agent_run_answer"]({"rid": rid, "approval_id": card["id"], "allow": False})
    await read_until(handlers, rid, turns_ended(3))
    assert not acks(gateway, "waiting")
    await handlers["agent_run_close"]({"rid": rid})


def test_acp_automatic_answer_picks_only_an_allow_option():
    d = definitions()["dsh"]
    acp = adapters.make(d, adapters.AdapterOptions(binary="dsh", workdir="."))

    def ask(options: list[dict]) -> str:
        acp._approval_n += 1
        approval_id = f"ap_{acp._approval_n}"
        acp._permissions[approval_id] = {"rpc_id": acp._approval_n, "options": options}
        return approval_id

    rejecting = ask([{"optionId": "no", "kind": "reject_once"}, {"optionId": "x", "kind": "other"}])
    assert acp.auto_allowable(rejecting) is False
    assert acp.answer(rejecting, True, False, strict=True) is None and rejecting in acp.pending_approvals()
    acp.outbox.clear()
    allowing = ask([{"optionId": "no", "kind": "reject_once"}, {"optionId": "yes", "kind": "allow_once"}])
    assert acp.auto_allowable(allowing)
    assert acp.answer(allowing, True, False, strict=True)[0]["state"] == "allowed"
    assert json.loads(acp.outbox[-1])["result"]["outcome"]["optionId"] == "yes"
    # the owner's own answer still falls back as before
    assert acp.answer(rejecting, True, False)[0]["state"] == "allowed"
    # only allow_always: the grant would outlive the project turn -- the owner's card, never automatic
    always = ask([{"optionId": "no", "kind": "reject_once"}, {"optionId": "ever", "kind": "allow_always"}])
    assert acp.auto_allowable(always) is False
    assert acp.answer(always, True, False, strict=True) is None and always in acp.pending_approvals()


async def test_waiting_is_reported_for_a_project_turn_at_most_every_5_seconds(phub, box):
    gateway: ProjectGateway = phub.gateway
    opened, _ = await open_run(phub, box, kind="claude")
    run = phub.runs.runs[opened["rid"]]
    turn = {"lease_id": lease(12), "project_id": PID, "member_id": MID}
    run.context["project_turn"] = turn
    phub._on_waiting(run, "approval")
    phub._on_waiting(run, "question")
    await until(lambda: acks(gateway, "waiting"))
    await asyncio.sleep(0.1)
    assert acks(gateway, "waiting") == [{"lease_id": lease(12), "state": "waiting", "what": "approval"}]
    turn["waiting_at"] = time.monotonic() - 6
    phub._on_waiting(run, "question")
    await until(lambda: len(acks(gateway, "waiting")) == 2)
    assert acks(gateway, "waiting")[1]["what"] == "question"
    run.context.pop("project_turn")
    await phub.handlers()["agent_run_close"]({"rid": run.rid})


# ---------------------------------------------------------------------------------------------- the prompt

async def test_prompt_changes_reach_claude_idle_at_once_and_busy_after_the_turn(phub, box):
    handlers = phub.handlers()
    opened, _ = await open_run(phub, box, kind="claude")
    rid = opened["rid"]
    run = phub.runs.runs[rid]
    assert run.proc is not None  # Claude keeps its process between turns
    await phub.project_handlers()["agent_project_join"]({"kind": "claude", "rid": rid,
                                                         "project": snapshot(full=False)})
    assert run.permission == "ask", "the permission did not change"
    assert run.proc is None, "idle: the process ends now, the next turn starts with the new prompt"
    await handlers["agent_run_send"]({"rid": rid, "prompt": "sysprompt"})
    await read_until(handlers, rid, turns_ended(2))
    said = phub._final_text(run)  # the whole reply (the stream comes in pieces)
    assert said.startswith("system: ")
    assert "你是项目「星图」的成员 @前端" in said
    # busy: after the turn
    await handlers["agent_run_send"]({"rid": rid, "prompt": "slow"})
    await read_until(handlers, rid, lambda ev: any(e["type"] == "message" and "working" in e.get("text", "")
                                                   for e in ev) or run.busy, timeout=5)
    refreshed = await phub.project_handlers()["agent_project_notice"](
        {"type": "refresh", "project_id": PID, "member_id": MID, "kind": "claude", "rid": rid,
         "snapshot": snapshot(name="星图 2", rev=9, full=False)})
    assert refreshed["state"] == "refreshed"
    assert run.restart_after_turn and run.proc is not None
    await handlers["agent_run_stop"]({"rid": rid})
    await until(lambda: run.proc is None)
    await handlers["agent_run_send"]({"rid": rid, "prompt": "sysprompt"})
    await read_until(handlers, rid, turns_ended(4))
    assert "你是项目「星图 2」的成员" in phub._final_text(run)
    assert run.permission == "ask"
    # leaving: the fragment is gone again
    await phub.project_handlers()["agent_project_leave"]({"kind": "claude", "rid": rid, "project_id": PID})
    assert "你是项目" not in run.opts.system_prompt and run.project_id is None
    await handlers["agent_run_close"]({"rid": rid})


def test_project_team_is_forced_on_and_empty_outside_a_project(tmp_path):
    store = prompts.Prompts(tmp_path)
    values = {"kind": "codex", **prompts.project_variables(snapshot(prompt="第一行\n\u202e第二行", member_prompt=""),
                                                           "ab" * 16)}
    minimal = store.render("minimal", values, force=(prompts.PROJECT_FRAGMENT,))
    assert "你是项目「星图」的成员 @前端" in minimal["text"]
    assert "第一行\n第二行" in minimal["text"] and "\u202e" not in minimal["text"]
    assert "你的职责：（主人没有另外说明）" in minimal["text"] and 'workspace_id="' + "ab" * 16 in minimal["text"]
    store.set_enabled("minimal", prompts.PROJECT_FRAGMENT, False)
    assert "你是项目" in store.render("minimal", values, force=(prompts.PROJECT_FRAGMENT,))["text"]
    assert "你是项目" not in store.render("minimal", values)["text"]
    outside = store.render("default", {"kind": "codex"})
    assert "你是项目" not in outside["text"]
    assert {"id": "project_team", "title": "项目协作", "reason": "empty"} in outside["skipped"]
    assert prompts.one_line("a\nb\u2066c\x00d", 5) == "a bc…"
    assert prompts.project_variables(None)["project"] == ""


def test_session_meta_keeps_only_a_clean_pointer(tmp_path):
    meta = sessions.SessionMeta(tmp_path)
    meta.set("codex", "s1", project={"id": PID, "member_id": MID, "name": "星\n图", "member_name": "前端", "rev": "3",
                                     "full": True})
    assert meta.get("codex", "s1")["project"] == {"id": PID, "member_id": MID, "name": "星 图", "member_name": "前端",
                                                  "rev": 3}
    meta.set("codex", "s1", project={"id": "bad", "member_id": MID})
    assert "project" not in meta.get("codex", "s1")
    meta.set("codex", "s2", project={"id": PID, "member_id": MID, "name": "星图"}, alias="x")
    listed = meta.apply([{"kind": "codex", "id": "s2"}])
    assert listed[0]["project"] == {"id": PID, "name": "星图", "member_id": MID, "member_name": ""}
    meta.set("codex", "s2", project=None)
    assert "project" not in meta.get("codex", "s2")


# ---------------------------------------------------------------------------------------------- web.py

def _app(tmp_path, monkeypatch, **agents):
    import socket

    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    data = {"manager": {"port": port}, "builtins": False, "scan": [], "cloud": {"enabled": False},
            "agents": agents}
    (root / "agent-nexus.json").write_text(json.dumps(data), encoding="utf-8")
    sup = Supervisor(root)
    return sup, build_app(sup)


def test_web_registers_project_handlers_only_with_agents_remote(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    sup, app = _app(tmp_path, monkeypatch, remote=True, allow_full_remote=False)
    hub = app.app.state.hub
    assert set(hub_mod.PROJECT_OPS) <= set(hub.handlers) and hub_mod.PROJECT_FEATURE in hub.extra_features
    assert "agent_mail_notice" in hub.handlers
    with TestClient(app, base_url=sup.cfg.base_url) as client:
        answer = client.get("/api/projects")
        assert answer.status_code == 503 and answer.json()["code"] == "no_gateway"
        assert client.post("/api/projects", json={"name": "x"}, headers={"X-ANX": "1"}).json()["code"] == "no_gateway"
    _sup2, app2 = _app(tmp_path / "b", monkeypatch, remote=False)
    hub2 = app2.app.state.hub
    assert not set(hub_mod.PROJECT_OPS) & set(hub2.handlers)
    assert hub_mod.PROJECT_FEATURE not in hub2.extra_features


async def test_the_web_gate_is_read_every_time(tmp_path, monkeypatch):
    sup, app = _app(tmp_path, monkeypatch, remote=True, allow_full_remote=False)
    hub = app.app.state.hub
    join = copy.deepcopy(WIRE["agent_project_join"]["examples"][0]["params"])
    join["session_id"] = "nope-session"
    # no such session here; what matters is that the call passed the gate (no crash) and that the hub's own view of
    # the setting follows the configuration as it is now
    assert (await hub.handlers["agent_project_join"](join))["code"] == "no_session"
    sup.cfg.agents_allow_full_remote = True
    info = await hub.handlers["agent_info"]({"kind": "codex"})
    assert (info.get("policy") or {}).get("full") is not False
    sup.cfg.agents_allow_full_remote = False
    info = await hub.handlers["agent_info"]({"kind": "codex"})
    assert info["policy"]["full"] is False


# ---------------------------------------------------------------------------------------------- review fixes

async def test_acks_are_sent_again_while_the_gateway_cannot_be_reached(phub, box, monkeypatch):
    monkeypatch.setattr(hub_mod, "PROJECT_ACK_RETRY_S", (0.05, 0.05, 0.05))
    gateway: ProjectGateway = phub.gateway
    real = gateway.__call__
    down = {"left": 2}

    async def flaky(op, args):
        if op == "project_ack" and down["left"] > 0:
            down["left"] -= 1
            raise ConnectionError("link down")
        return await real(op, args)

    phub.gateway = flaky
    turn = {"lease_id": lease(9), "project_id": PID, "member_id": MID}
    phub._ack_later(turn, "started")
    phub._ack_later(turn, "ended", final_text="好了")
    await until(lambda: acks(gateway, "ended"))
    assert [a["state"] for a in acks(gateway)] == ["started", "ended"]       # in order, after the link came back
    # waiting is not worth sending again
    down["left"] = 1
    phub._ack_later(turn, "waiting", what="approval")
    await asyncio.sleep(0.3)
    assert not acks(gateway, "waiting")


async def test_an_acp_run_that_cannot_lower_its_permission_fails_the_turn(phub, box, gate):
    gateway: ProjectGateway = phub.gateway
    opened, _ = await open_run(phub, box)
    rid = opened["rid"]
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "rid": rid, "project": snapshot()})
    run = phub.runs.runs[rid]
    assert run.permission == "full"
    sent: list[dict] = []

    async def refuse(params, **kw):
        sent.append(params)
        from agent_nexus.agents.runner import RunError
        raise RunError("不支持续接会话", "permission_switch_unsupported")

    monkeypatch_send = phub.runs.send
    phub.runs.send = refuse
    try:
        gate.value = False      # the device turned remote full trust off: this turn must not run in full
        gateway.takes[job(11)] = take("改登录", 11)
        notice = phub.project_handlers()["agent_project_notice"]
        await notice({"type": "deliver", "job_id": job(11), "project_id": PID, "member_id": MID, "kind": "codex",
                      "rid": rid})
        await until(lambda: acks(gateway, "failed"))
        assert acks(gateway, "failed")[0] == {"lease_id": lease(11), "state": "failed", "error": "restart_needed"}
        assert len(sent) == 1 and sent[0]["permission"] == "ask"         # never sent again in the run's own mode
    finally:
        phub.runs.send = monkeypatch_send
    await phub.handlers()["agent_run_close"]({"rid": rid})


async def test_a_notice_told_while_the_session_reopens_follows_the_reopen(phub, box):
    await phub.project_handlers()["agent_project_join"]({"kind": "codex", "session_id": CODEX_SESSION,
                                                         "project": snapshot()})
    taken: list[str] = []
    release = asyncio.Event()

    async def slow_take(item, **_kw):       # the reopen waits on its take; nothing to send in the end
        taken.append(item["project"])
        await release.wait()

    phub._project_take = slow_take
    notice = phub.project_handlers()["agent_project_notice"]
    params = {"type": "deliver", "project_id": PID, "member_id": MID, "kind": "codex", "session_id": CODEX_SESSION}
    assert (await notice({**params, "job_id": job(1)}))["state"] == "reopen"
    await until(lambda: taken)
    assert (await notice({**params, "job_id": job(1)}))["state"] == "reopen"        # the same job: nothing kept
    assert (await notice({**params, "job_id": job(2)}))["state"] == "reopen"
    assert [item["project"] for item in phub._reopen_waiting[("codex", CODEX_SESSION)]] == [job(2)]
    release.set()
    await until(lambda: len(taken) == 2)
    assert taken == [job(1), job(2)]                                                  # not lost until a retell
    await until(lambda: ("codex", CODEX_SESSION) not in phub._reopening)
