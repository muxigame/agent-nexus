"""The owner's mail as a turn of an Agent Chat run (agent_nexus/agents/hub.py ``agent_mail_notice``; docs/agent-chat.md
§10): the answer to the run's ask_user, or a reply, starts a new turn in the same run -- at once when it is idle,
after the turn when it is busy, in the session reopened when its run is gone -- and the chat shows that turn.

The same fake CLIs as test_agents_hub.py; the gateway is a fake that hands out the mail of its jobs.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from agent_nexus.agents import hub as hub_mod
from test_agents_hub import FakeGateway, box, make_hub, read_until, turns_ended  # noqa: F401 - box is a fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are /bin/sh shims")


class MailGateway(FakeGateway):
    """Also the gateway's side of the owner's mail: ``agent_mail_take`` hands out (once) the prompt of each job."""

    def __init__(self):
        super().__init__()
        self.mail: dict[str, str] = {}

    async def __call__(self, op: str, args: dict):
        if op == "agent_mail_take":
            self.calls.append((op, dict(args)))
            prompts = [self.mail.pop(job) for job in args["job_ids"] if job in self.mail]
            return {"prompt": "\n".join(prompts) or None, "message_ids": []}
        if op == "wake_report":
            self.calls.append((op, dict(args)))
            return {"job_id": args["job_id"], "state": args["state"]}
        return await super().__call__(op, args)


def job(n: int) -> str:
    return f"w_{n:020x}"


def mail_turns(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "user" and e.get("origin") == "mail"]


@pytest.fixture
def mail_hub(box, monkeypatch):  # noqa: F811 - the fixture imported above
    monkeypatch.setattr(hub_mod, "MAIL_GRACE_S", 0.05)
    instance = make_hub(box, MailGateway())
    yield instance
    instance.close()


async def test_an_answer_for_an_idle_chat_run_starts_its_next_turn(mail_hub, box):
    handlers = mail_hub.handlers()
    log = box["tmp"] / "argv.jsonl"
    os.environ["FAKE_ARGV_LOG"] = str(log)
    try:
        opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                   "prompt": "hello", "permission": "ask"})
        rid = opened["rid"]
        await read_until(handlers, rid, turns_ended(1))
        mail_hub.gateway.mail[job(1)] = "[agent-nexus] 主人回答了你的提问「继续吗？」：\n继续"
        notice = mail_hub.mail_handlers()["agent_mail_notice"]
        # by its address (the display form the run knows) -- and by its handle
        answer = await notice({"job_id": job(1), "address": "codex-proj@pc-1", "address_display": opened["address"],
                               "handles": ["h-unknown"]})
        assert answer == {"accepted": True, "state": "turn", "rid": rid}
        events = await read_until(handlers, rid, turns_ended(2))
        [turn] = mail_turns(events)
        assert "继续吗？" in turn["text"] and "继续" in turn["text"]
        assert json.loads(log.read_text().splitlines()[1])["prompt"] == turn["text"]
        assert ("agent_mail_take", {"job_ids": [job(1)]}) in mail_hub.gateway.calls
        # a job whose mail was read meanwhile starts nothing
        again = await notice({"job_id": job(2), "address": "x", "handles": [opened["handle"]]})
        assert again["state"] == "turn"
        await asyncio.sleep(0.3)
        assert len(log.read_text().splitlines()) == 2
        assert (await notice({"job_id": "nope", "address": "x"}))["code"] == "bad_request"
        unknown = await notice({"job_id": job(3), "address": "nobody@pc-9"})
        assert unknown["accepted"] is False and unknown["code"] == "no_run"
        await handlers["agent_run_close"]({"rid": rid})
    finally:
        os.environ.pop("FAKE_ARGV_LOG", None)


async def test_mail_for_a_busy_run_waits_for_its_turn_to_end_but_not_for_a_stop(mail_hub, box):
    handlers = mail_hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                               "prompt": "slow", "permission": "ask"})
    rid = opened["rid"]
    await read_until(handlers, rid, lambda ev: any(e["type"] == "status" and e["state"] == "running" for e in ev))
    mail_hub.gateway.mail[job(4)] = "[agent-nexus] 主人的邮件到了。"
    notice = mail_hub.mail_handlers()["agent_mail_notice"]
    first = await notice({"job_id": job(4), "address": opened["address"], "handles": [opened["handle"]]})
    assert first["state"] == "queued"
    assert (await notice({"job_id": job(4), "address": opened["address"]}))["state"] == "queued"  # once
    assert (await handlers["agent_run_stop"]({"rid": rid}))["ok"]
    events = await read_until(handlers, rid, turns_ended(1))
    await asyncio.sleep(0.3)
    assert not mail_turns(events) and not any(op == "agent_mail_take" for op, _ in mail_hub.gateway.calls)
    # the owner's next message runs first; the mail starts when that turn has ended
    assert (await handlers["agent_run_send"]({"rid": rid, "prompt": "hello"}))["ok"]
    events = await read_until(handlers, rid, lambda ev: turns_ended(3)(ev) and mail_turns(ev))
    users = [e for e in events if e["type"] == "user"]
    assert [u.get("origin") for u in users] == [None, None, "mail"]
    await handlers["agent_run_close"]({"rid": rid})


async def test_mail_for_a_closed_chat_reopens_its_session(mail_hub, box):
    handlers = mail_hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                               "prompt": "hello", "permission": "readonly"})
    rid = opened["rid"]
    events = await read_until(handlers, rid, turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    await handlers["agent_run_close"]({"rid": rid})
    assert mail_hub.meta.get("codex", session_id)["permission"] == "readonly"
    mail_hub.gateway.mail[job(5)] = "[agent-nexus] 主人回答了你的提问「推不推？」：\n推"
    answer = await mail_hub.mail_handlers()["agent_mail_notice"](
        {"job_id": job(5), "address": "codex-proj@pc-1", "address_display": opened["address"]})
    assert answer == {"accepted": True, "state": "reopen", "session_id": session_id}
    for _ in range(100):
        run = mail_hub._live_run("codex", session_id)
        if run is not None:
            break
        await asyncio.sleep(0.05)
    assert run is not None and run.rid != rid and run.permission == "readonly"
    events = await read_until(handlers, run.rid, lambda ev: mail_turns(ev) and turns_ended(1)(ev))
    assert "推不推？" in mail_turns(events)[0]["text"]
    assert not any(op == "wake_report" for op, _ in mail_hub.gateway.calls)
    await handlers["agent_run_close"]({"rid": run.rid})


def test_the_mail_rpc_is_not_one_the_consoles_can_forward(box):  # noqa: F811
    hub = make_hub(box, MailGateway())
    try:
        assert "agent_mail_notice" not in hub_mod.OPS and set(hub.mail_handlers()) == {"agent_mail_notice"}
        assert hub_mod.MAIL_FEATURE == "agent_mail/1"
    finally:
        hub.close()


async def test_mail_held_after_a_stop_starts_when_the_gateway_tells_it_again(mail_hub, box):
    """Review: after a stop the run sat idle with the answer queued; the gateway's re-notice (its ack timeout) was
    answered "queued" and did nothing, round after round, until the job failed with a misleading system mail."""
    handlers = mail_hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                               "prompt": "slow", "permission": "ask"})
    rid = opened["rid"]
    await read_until(handlers, rid, lambda ev: any(e["type"] == "status" and e["state"] == "running" for e in ev))
    mail_hub.gateway.mail[job(6)] = "[agent-nexus] 主人回答了你的提问「要继续吗？」：\n继续"
    notice = mail_hub.mail_handlers()["agent_mail_notice"]
    assert (await notice({"job_id": job(6), "address": opened["address"]}))["state"] == "queued"
    assert (await handlers["agent_run_stop"]({"rid": rid}))["ok"]
    await read_until(handlers, rid, turns_ended(1))
    await asyncio.sleep(0.2)
    assert not any(op == "agent_mail_take" for op, _ in mail_hub.gateway.calls)    # the stop holds it
    again = await notice({"job_id": job(6), "address": opened["address"]})       # told again: now
    assert again == {"accepted": True, "state": "turn", "rid": rid}
    events = await read_until(handlers, rid, lambda ev: mail_turns(ev) and turns_ended(2)(ev))
    assert "要继续吗？" in mail_turns(events)[0]["text"]
    assert [op for op, _ in mail_hub.gateway.calls].count("agent_mail_take") == 1
    await handlers["agent_run_close"]({"rid": rid})


async def test_a_reopened_session_keeps_the_owners_full_trust_and_a_failed_reopen_is_reported(mail_hub, box):
    handlers = mail_hub.handlers()
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                               "prompt": "hello", "permission": "full"})
    rid = opened["rid"]
    events = await read_until(handlers, rid, turns_ended(1))
    session_id = next(e["session_id"] for e in events if e.get("session_id"))
    await handlers["agent_run_close"]({"rid": rid})
    assert mail_hub.meta.get("codex", session_id)["permission"] == "full"
    notice = mail_hub.mail_handlers()["agent_mail_notice"]

    # reopening fails: the gateway hears it (wake_report failed), the job does not wait for its ack timeout
    async def refuse(params):
        return {"error": "这个目录不存在了"}
    mail_hub._open_one = refuse
    assert (await notice({"job_id": job(7), "address": opened["address"]}))["state"] == "reopen"
    for _ in range(100):
        reports = [args for op, args in mail_hub.gateway.calls if op == "wake_report"]
        if reports:
            break
        await asyncio.sleep(0.05)
    assert reports == [{"job_id": job(7), "state": "failed", "error": "没能重新打开会话：这个目录不存在了"}]
    del mail_hub._open_one                                  # the class's own again

    # the owner chose full trust for this session (docs/agent-chat.md §5): the reopened session keeps it
    mail_hub.gateway.mail[job(8)] = "[agent-nexus] 主人的邮件到了。"
    assert (await notice({"job_id": job(8), "address": opened["address"]}))["state"] == "reopen"
    for _ in range(100):
        run = mail_hub._live_run("codex", session_id)
        if run is not None:
            break
        await asyncio.sleep(0.05)
    assert run is not None and run.permission == "full" and run.chosen_permission == "full"
    await read_until(handlers, run.rid, lambda ev: mail_turns(ev) and turns_ended(1)(ev))
    await handlers["agent_run_close"]({"rid": run.rid})
    assert mail_hub.meta.get("codex", session_id)["permission"] == "full", "the reopen never overwrites the choice"
