# ruff: noqa: F811 - pytest fixtures imported from the sibling test modules
"""完全信任 (full trust) sticks and approves (docs/agent-chat.md §5).

* The owner's permission choice for a session -- full trust included -- is the session's: kept in its metadata on
  the run device, given back by ``agent_session_read``, reused by a resume without a mode, a reopen for the owner's
  mail and leaving a project; a window that merely opens the session never lowers a live run.
* The device's gate (``agents.allow_full_remote``) still decides each time for remote callers and for a full chosen
  remotely: the run goes lower, the chat says why, and the stored choice comes back once the gate allows it.
* In full trust, whatever approval the CLI still raises (Claude's approval server or ``can_use_tool``, an ACP
  ``session/request_permission``) is allowed at once and shown as allowed (``auto``, ``by: full``); a question
  (AskUserQuestion, ExitPlanMode) still goes to the owner.
"""
from __future__ import annotations

import asyncio
import json
import sys

import pytest
from test_agents_hub import (  # noqa: F401 - box is a fixture
    box,
    read_until,
    turns_ended,
)
from test_agents_mail import MailGateway, job, mail_turns
from test_agents_project import CODEX_SESSION, snapshot
from test_agents_runner import (  # noqa: F401 - fixtures
    ACP,
    CLAUDE,
    Reader,
    ended,
    runs,
    work,
)

from agent_nexus.agents import adapters
from agent_nexus.agents import hub as hub_mod
from agent_nexus.agents.hub import AgentHub

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are /bin/sh shims")


class Gate:
    def __init__(self, value: bool = True):
        self.value = value

    def __call__(self) -> bool:
        return self.value


@pytest.fixture
def gate():
    return Gate(True)


@pytest.fixture
def ghub(box, gate, monkeypatch):
    monkeypatch.setattr(hub_mod, "MAIL_GRACE_S", 0.05)
    instance = AgentHub(box["root"], gateway=MailGateway(), workspaces=list, allow_full_remote=gate,
                        device=lambda: {"id": "pc-1", "name": "笔记本", "gateway": "https://gw.example"})
    yield instance
    instance.close()


async def first_turn(handlers, box, permission: str, **extra) -> tuple[dict, str]:
    opened = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                               "prompt": "hello", "permission": permission, **extra})
    assert "error" not in opened, opened
    events = await read_until(handlers, opened["rid"], turns_ended(1))
    return opened, next(e["session_id"] for e in events if e.get("session_id"))


async def live(hub, session_id: str):
    for _ in range(200):
        run = hub._live_run("codex", session_id)
        if run is not None:
            return run
        await asyncio.sleep(0.05)
    raise AssertionError("the session was not reopened")


# ------------------------------------------------------------------------------------------ full trust approves

async def test_acp_in_full_trust_allows_its_permission_requests_without_a_card(runs, work):
    opened = await runs.open({"kind": "gemini", "workdir": work, "prompt": "perm", "permission": "full"},
                             binary=ACP, run_as=None)
    reader = Reader(runs, opened["rid"])
    events = await reader.until(ended(1))
    approvals = [e for e in events if e["type"] == "approval"]
    assert approvals and all(e["state"] == "allowed" for e in approvals), approvals
    assert approvals[0]["auto"] is True and approvals[0]["by"] == "full"
    assert reader.text().endswith("perm: yes"), "allow once was chosen"
    assert (await runs.list())["runs"][0]["pending_approvals"] == 0
    await runs.close({"rid": opened["rid"]})


async def test_acp_in_ask_mode_still_asks_the_owner(runs, work):
    opened = await runs.open({"kind": "gemini", "workdir": work, "prompt": "perm", "permission": "ask"},
                             binary=ACP, run_as=None)
    reader = Reader(runs, opened["rid"])
    events = await reader.until(lambda ev: any(e["type"] == "approval" for e in ev))
    assert next(e for e in events if e["type"] == "approval")["state"] == "pending"
    await runs.close({"rid": opened["rid"]})


def test_acp_full_trust_takes_allow_always_when_there_is_no_allow_once():
    acp = adapters.make(adapters_def("gemini"), adapters.AdapterOptions(binary="x", workdir="/tmp", permission="full"))
    acp._permissions["ap_1"] = {"rpc_id": 7, "options": [{"optionId": "always", "kind": "allow_always"},
                                                         {"optionId": "no", "kind": "reject_once"}]}
    acp._permissions["ap_2"] = {"rpc_id": 8, "options": [{"optionId": "no", "kind": "reject_once"}]}
    assert not acp.auto_allowable("ap_1"), "a project turn takes allow_once only"
    assert acp.auto_allowable("ap_1", any_allow=True)
    assert not acp.auto_allowable("ap_2", any_allow=True), "no allow option: the owner's card"
    assert acp.answer("ap_2", True, False, strict=True, any_allow=True) is None
    answered = acp.answer("ap_1", True, False, strict=True, any_allow=True)
    assert answered and answered[0]["state"] == "allowed"
    assert json.loads(acp.outbox[-1])["result"]["outcome"] == {"outcome": "selected", "optionId": "always"}


def adapters_def(kind: str):
    from agent_nexus.agents.registry import builtin_definitions
    return builtin_definitions()[kind]


async def test_claude_in_full_trust_allows_can_use_tool_but_asks_questions(runs, work):
    opened = await runs.open({"kind": "claude", "workdir": work, "prompt": "hi", "permission": "full"},
                             binary=CLAUDE, run_as=None)
    reader = Reader(runs, opened["rid"])
    await reader.until(ended(1))
    run = runs.runs[opened["rid"]]
    for request_id, tool in (("r1", "Write"), ("r2", "AskUserQuestion")):
        line = json.dumps({"type": "control_request", "request_id": request_id,
                           "request": {"subtype": "can_use_tool", "tool_name": tool, "input": {"file_path": "a"}}})
        runs._push_all(run, run.adapter.feed(line))
    events = await reader.until(lambda ev: sum(1 for e in ev if e["type"] == "approval") >= 2)
    cards = {e["id"]: e for e in events if e["type"] == "approval"}
    assert cards["cr_r1"]["state"] == "allowed" and cards["cr_r1"]["auto"] and cards["cr_r1"]["by"] == "full"
    assert cards["cr_r2"]["state"] == "pending", "a question still goes to the owner"
    await runs.close({"rid": opened["rid"]})


async def test_the_approval_server_allows_everything_but_questions_in_full_trust(runs, work):
    opened = await runs.open({"kind": "claude", "workdir": work, "prompt": "hi", "permission": "full"},
                             binary=CLAUDE, run_as=None)
    reader = Reader(runs, opened["rid"])
    await reader.until(ended(1))
    run = runs.runs[opened["rid"]]
    answer = await asyncio.wait_for(runs.approval_request(run.token, {"tool_name": "Bash",
                                                                      "input": {"command": "rm -rf build"}}), 5)
    assert answer == {"behavior": "allow", "updatedInput": {"command": "rm -rf build"}}
    events = await reader.until(lambda ev: any(e["type"] == "approval" for e in ev))
    card = next(e for e in events if e["type"] == "approval")
    assert (card["state"], card["auto"], card["by"]) == ("allowed", True, "full")
    plan = asyncio.ensure_future(runs.approval_request(run.token, {"tool_name": "ExitPlanMode", "input": {}}))
    events = await reader.until(lambda ev: any(e["type"] == "approval" and e["state"] == "pending" for e in ev))
    assert next(e for e in events if e.get("state") == "pending")["tool"] == "ExitPlanMode"
    plan.cancel()
    await runs.close({"rid": opened["rid"]})


# ------------------------------------------------------------------------------------------ full trust sticks

async def test_the_sessions_choice_is_read_back_and_a_resume_without_a_mode_keeps_it(ghub, box):
    handlers = ghub.handlers()
    session_id = CODEX_SESSION   # a session the CLI's own files know (agent_session_read reads them)
    opened, _ = await first_turn(handlers, box, "full", resume_id=session_id)
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    read = await handlers["agent_session_read"]({"kind": "codex", "id": session_id})
    assert read.get("permission") == "full", read
    again = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                              "resume_id": session_id, "prompt": "go on"})
    assert again["permission"] == "full" and again["permission_chosen"] == "full"
    await read_until(handlers, again["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": again["rid"]})


async def test_a_window_that_only_opens_the_session_never_lowers_a_full_run(ghub, box):
    handlers = ghub.handlers()
    opened, session_id = await first_turn(handlers, box, "full")
    stale = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                              "resume_id": session_id, "prompt": "from the phone",
                                              "permission": "ask"})
    assert stale["attached"] and stale["permission"] == "full" and stale["permission_chosen"] == "full"
    run = ghub.runs.runs[opened["rid"]]
    assert run.permission == "full"
    events = await read_until(handlers, opened["rid"], turns_ended(2))
    assert not any(e.get("level") == "notice" and e.get("permission") for e in events), "no switch at all"
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "full"


async def test_an_owners_switch_is_the_sessions_choice_and_says_so(ghub, box):
    handlers = ghub.handlers()
    opened, session_id = await first_turn(handlers, box, "ask")
    sent = await handlers["agent_run_send"]({"rid": opened["rid"], "prompt": "now full", "permission": "full"})
    assert sent["permission"] == "full" and sent["permission_chosen"] == "full"
    events = await read_until(handlers, opened["rid"], turns_ended(2))
    notice = next(e for e in events if e.get("level") == "notice" and e.get("permission"))
    assert notice["permission"] == "full" and notice["chosen"] is True
    # a project's or the hub's own switch is never the owner's: no "chosen"
    run = ghub.runs.runs[opened["rid"]]
    await ghub.runs._switch_permission(run, "edits")
    events = await read_until(handlers, opened["rid"], lambda ev: any(e.get("permission") == "edits" for e in ev))
    assert "chosen" not in next(e for e in events if e.get("permission") == "edits")
    assert run.chosen_permission == "full"
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "full"


async def test_a_mail_reopen_keeps_full_unless_a_remote_choice_meets_a_closed_gate(ghub, box, gate):
    handlers = ghub.handlers()
    remote = hub_mod.remote_handlers(handlers, allow_full=gate)
    notice = ghub.mail_handlers()["agent_mail_notice"]
    # chosen from another device while the gate allowed it
    opened, session_id = await first_turn(remote, box, "full")
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    entry = ghub.meta.get("codex", session_id)
    assert entry["permission"] == "full" and entry["permission_remote"] is True
    gate.value = False
    ghub.gateway.mail[job(1)] = "[agent-nexus] 主人的邮件到了。"
    assert (await notice({"job_id": job(1), "address": opened["address"]}))["state"] == "reopen"
    run = await live(ghub, session_id)
    assert run.permission == "ask" and run.chosen_permission == "full"
    events = await read_until(handlers, run.rid, lambda ev: mail_turns(ev) and turns_ended(1)(ev))
    assert any(e.get("level") == "warn" and e.get("text") == hub_mod.GATE_NOTE for e in events), "said, never silent"
    await handlers["agent_run_close"]({"rid": run.rid})
    assert ghub.meta.get("codex", session_id)["permission"] == "full", "the choice survives the gate"
    # the gate allows again: the stored choice applies again
    gate.value = True
    ghub.gateway.mail[job(2)] = "[agent-nexus] 又一封。"
    assert (await notice({"job_id": job(2), "address": opened["address"]}))["state"] == "reopen"
    run = await live(ghub, session_id)
    assert run.permission == "full"
    await read_until(handlers, run.rid, lambda ev: mail_turns(ev) and turns_ended(1)(ev))
    await handlers["agent_run_close"]({"rid": run.rid})


async def test_a_remote_console_keeps_the_owners_full_while_the_gate_runs_it_lower(ghub, box, gate):
    handlers = ghub.handlers()
    remote = hub_mod.remote_handlers(handlers, allow_full=gate)
    opened, session_id = await first_turn(handlers, box, "full")   # chosen on this device's own console
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    gate.value = False
    refused = await remote["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                              "resume_id": session_id, "prompt": "x", "permission": "full"})
    assert refused["code"] == "permission_disabled", "the gate itself is unchanged"
    # the console runs it in ask and says what the owner wants (permission_wanted)
    again = await remote["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                            "resume_id": session_id, "prompt": "x", "permission": "ask",
                                            "permission_wanted": "full"})
    assert again["permission"] == "ask" and again["permission_chosen"] == "full"
    events = await read_until(handlers, again["rid"], turns_ended(1))
    assert any(e.get("text") == hub_mod.GATE_NOTE for e in events)
    await handlers["agent_run_close"]({"rid": again["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "full"
    # a remote resume without a mode: lowered by the gate, the choice kept
    bare = await remote["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                           "resume_id": session_id, "prompt": "y"})
    assert bare["permission"] == "ask" and bare["permission_chosen"] == "full"
    await read_until(handlers, bare["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": bare["rid"]})


async def test_leaving_a_project_goes_back_to_the_owners_choice(ghub, box, gate):
    handlers = ghub.handlers()
    opened, session_id = await first_turn(handlers, box, "edits")
    run = ghub.runs.runs[opened["rid"]]
    project = ghub.project_handlers()
    joined = await project["agent_project_join"]({"kind": "codex", "rid": opened["rid"], "project": snapshot()})
    assert joined["access"] == "full" and run.permission == "full"
    left = await project["agent_project_leave"]({"kind": "codex", "rid": opened["rid"],
                                                 "project_id": snapshot()["id"]})
    assert left["left"] is True
    assert run.permission == "edits", "the owner's own choice, not ask"
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "edits"


async def test_a_switch_the_gate_lowers_tells_other_windows_the_owners_full(ghub, box, gate):
    # review: the notice said only the lowered mode, so other windows remembered "ask" as the session's choice
    handlers = ghub.handlers()
    remote = hub_mod.remote_handlers(handlers, allow_full=gate)
    gate.value = False
    opened, session_id = await first_turn(remote, box, "edits")
    sent = await remote["agent_run_send"]({"rid": opened["rid"], "prompt": "full please", "permission": "ask",
                                           "permission_wanted": "full"})
    assert sent["permission"] == "ask" and sent["permission_chosen"] == "full"
    events = await read_until(handlers, opened["rid"], turns_ended(2))
    notice = next(e for e in events if e.get("level") == "notice" and e.get("permission"))
    assert notice["permission"] == "ask" and notice["chosen"] is True and notice["wanted"] == "full"
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    entry = ghub.meta.get("codex", session_id)
    assert entry["permission"] == "full" and entry["permission_remote"] is True


async def test_a_stale_window_without_a_live_run_never_overwrites_the_stored_choice(ghub, box):
    # review: with no live run, the chip of a window the owner did not touch (possibly stale) won over the stored full
    handlers = ghub.handlers()
    opened, session_id = await first_turn(handlers, box, "full")
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    base = {"kind": "codex", "workdir": str(box["home"] / "proj"), "resume_id": session_id, "permission": "ask"}
    stale = await handlers["agent_run_open"]({**base, "prompt": "from an old tab", "permission_explicit": False})
    assert stale["permission"] == "full" and stale["permission_chosen"] == "full"
    await read_until(handlers, stale["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": stale["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "full"
    # changed in that window: the owner's new choice
    chosen = await handlers["agent_run_open"]({**base, "prompt": "ask now", "permission_explicit": True})
    assert chosen["permission"] == "ask" and chosen["permission_chosen"] == "ask"
    await read_until(handlers, chosen["rid"], turns_ended(1))
    await handlers["agent_run_close"]({"rid": chosen["rid"]})
    assert ghub.meta.get("codex", session_id)["permission"] == "ask"


async def test_a_local_resume_keeps_a_remote_full_under_the_gate(ghub, box, gate):
    # review: a local resume naming no mode dropped "chosen remotely", so a later mail reopen ran full past the gate
    handlers = ghub.handlers()
    remote = hub_mod.remote_handlers(handlers, allow_full=gate)
    notice = ghub.mail_handlers()["agent_mail_notice"]
    opened, session_id = await first_turn(remote, box, "full")
    await handlers["agent_run_close"]({"rid": opened["rid"]})
    gate.value = False
    for extra in ({}, {"permission": "ask", "permission_explicit": False}):
        bare = await handlers["agent_run_open"]({"kind": "codex", "workdir": str(box["home"] / "proj"),
                                                 "resume_id": session_id, "prompt": "y", **extra})
        assert bare["permission"] == "ask" and bare["permission_chosen"] == "full"
        await read_until(handlers, bare["rid"], turns_ended(1))
        await handlers["agent_run_close"]({"rid": bare["rid"]})
        entry = ghub.meta.get("codex", session_id)
        assert entry["permission"] == "full" and entry["permission_remote"] is True
    ghub.gateway.mail[job(1)] = "[agent-nexus] mail"
    assert (await notice({"job_id": job(1), "address": opened["address"]}))["state"] == "reopen"
    run = await live(ghub, session_id)
    assert run.permission == "ask"
    await read_until(handlers, run.rid, lambda ev: mail_turns(ev) and turns_ended(1)(ev))
    await handlers["agent_run_close"]({"rid": run.rid})


def test_who_allows_without_a_card():
    from types import SimpleNamespace

    from agent_nexus.agents.runner import Runs
    run = lambda **kw: SimpleNamespace(**{"turn_auto_approve": False, "permission": "ask", "project_id": None, **kw})
    assert Runs._auto_by(run(permission="full")) == "full"
    assert Runs._auto_by(run()) is None
    assert Runs._auto_by(run(turn_auto_approve=True)) == "project"
    # a project member's run follows its project alone (docs/projects.md §8.2), whatever mode it was left in
    assert Runs._auto_by(run(permission="full", project_id="p_0a1b2c3d4e5f")) is None
