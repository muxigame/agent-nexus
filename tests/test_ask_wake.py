"""An answer to ask_user always reaches the asker (design §8.7 "回答", §8.12; docs/agent-chat.md §10).

The gateway side: the WakeRouter, the ``chat`` jobs that hand the owner's mail to an Agent Chat run, and the inbox
reply that answers an open question. A real Mailbox / WakeRouter on a GatewayStore with a moving clock; devices are
fakes that record their reverse RPCs.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_nexus.federation import RoutingError
from agent_nexus.inbox import InboxService
from agent_nexus.mail_tools import answer_wakes, ask_timeout_message
from agent_nexus.mailbox import ME, Mailbox
from agent_nexus.store import GatewayStore
from agent_nexus.wake import CHAT_ADAPTER, CHAT_MAIL, SESSION_PROBE, SESSION_WAKE, WakeRouter

DEV = "dev-1"
HUB = "hub-1"
RID = "0f6b2a6e-7c1d-4b8e-9a3f-2d5c8e1b4a70"


class Peer:
    """A device link: its features, and what it answers per reverse RPC (``live`` for session_probe)."""

    def __init__(self, agent_id: str, features, *, live: bool = False, reply: dict | None = None):
        self.agent_id = agent_id
        self.features = list(features)
        self.catalog = {"workspaces": {"w": {"path": "/w", "mcp": "device"}}, "mcps": {}}
        self.live = live
        self.reply = reply
        self.calls: list[tuple[str, dict]] = []

    async def call(self, method: str, params: dict):
        self.calls.append((method, params))
        if method == "session_probe":
            return {"live": self.live, "reason": "session file written 0 s ago" if self.live else ""}
        if method == "session_wake":
            return {"accepted": True}
        if method == "agent_mail_notice":
            return self.reply or {"accepted": True, "state": "turn"}
        return {}

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def setup(tmp_path, now, *peers: Peer):
    store = GatewayStore(tmp_path / "g.sqlite3", clock=lambda: now[0])
    table = {peer.agent_id: peer for peer in peers}
    mailbox = Mailbox(store, online=lambda agent: agent in table)
    gateway = SimpleNamespace(store=store, mailbox=mailbox, hub=SimpleNamespace(peers=table), mail_sent=lambda r: None)
    mailbox.router = WakeRouter(gateway)
    gateway.wake = mailbox.router
    return store, mailbox, mailbox.router


def jobs(router, address=None):
    return router.jobs(address)


def terminal_session(mailbox) -> str:
    """A Claude Code session in a terminal, connected through MCP with a resume id (wakeable)."""
    meta = {"session_name": "worker", "kind": "claude", "resume_id": RID}
    mailbox.store.put_handle("h" * 32, DEV, "w", meta=meta)
    return mailbox.bind("h" * 32, DEV, workdir="/w", meta=meta, client_id=None)["address"]


def chat_run(store, mailbox, *, runner: str | None = HUB, handle: str = "c" * 32) -> str:
    """An Agent Chat run's address, bound as gateway.agent_handle binds it (the chat on ``runner`` asked)."""
    meta = {"kind": "claude", "wake": "never", "console_run": True}
    if runner:
        meta["requested_by"] = runner
    store.put_handle(handle, DEV, "w", meta=meta)
    return mailbox.bind(handle, DEV, workdir="/srv/app", meta=meta, client_id=None, kind_hint="claude",
                        exclusive=True)["address"]


def ask_then_time_out(mailbox, now, address, **extra):
    """ask_user(blocking) that got no answer: the 50 s wait, then the notice middleware's touch() on its result."""
    ask = mailbox.ask_create(address, "继续吗？", options=["是", "否"], blocking=True, **extra)
    now[0] += 50
    mailbox.touch(address)
    return ask


def run(coro):
    return asyncio.run(coro)


# -- terminal / headless sessions: the WakeRouter ------------------------------------------------------------

def test_an_answer_right_after_the_ask_timed_out_still_wakes_the_asker(tmp_path):
    """Before: the asker counted as "active" for idle_after_s after ask_user returned, so the answer was only
    "noticed on the next call" -- a call that never came, because the agent had ended its turn."""
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE])
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    now[0] += 20
    answered = mailbox.ask_answer(ask["ask_id"], choice="是", via="inbox")
    assert mailbox.status(answered["message_id"])["recipients"][0]["status"] == "delivered"
    [job] = jobs(router, address)
    assert job["state"] == "queued" and job["message_ids"] == [answered["message_id"]]
    # due once the asker counts as idle (120 s after its last call), not before
    assert job["next_at"] == pytest.approx(now[0] - 20 + 120)
    run(router.tick())
    assert peer.calls == []
    now[0] += 101
    run(router.tick())
    assert peer.methods() == ["session_probe", "session_wake"]
    assert peer.calls[1][1]["message_ids"] == [answered["message_id"]]
    # the answer stays unread for the woken session (its prompt points at the mail)
    assert mailbox.unread_count(address) == 1
    store.close()


def test_an_asker_that_went_on_working_is_not_forked_and_reading_the_answer_ends_the_job(tmp_path):
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE])
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    answered = mailbox.ask_answer(ask["ask_id"], text="先别推", via="pwa")
    [job] = jobs(router, address)
    now[0] += 119
    mailbox.touch(address)          # still calling tools: it sees the notice there
    now[0] += 2
    run(router.tick())
    assert peer.calls == [] and jobs(router, address)[0]["state"] == "queued"
    assert jobs(router, address)[0]["reason"] == "the session is still active"
    mailbox.read(address, message_id=answered["message_id"])   # it read the answer
    now[0] += 200
    run(router.tick())
    assert peer.calls == []
    assert router.job(job["id"])["state"] == "skipped"
    store.close()


def test_an_asker_still_blocked_in_ask_user_gets_the_answer_there_without_a_wake(tmp_path):
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]))
    address = terminal_session(mailbox)
    ask = mailbox.ask_create(address, "继续吗？", options=["是", "否"], blocking=True)
    with mailbox.in_use("h" * 32):
        answered = mailbox.ask_answer(ask["ask_id"], choice="否", via="inbox")
    assert jobs(router) == []
    sent = mailbox.status(answered["message_id"])["recipients"][0]
    assert sent["status"] == "delivered" and sent["wake"] is None
    store.close()


def test_a_session_in_use_is_probed_again_for_an_answer_instead_of_dropping_it(tmp_path):
    """Before: a live probe ended the job (skipped_active, final) and the answer waited for a next call."""
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE], live=True)
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    now[0] += 300                    # idle by presence, but the terminal still has the session open
    mailbox.ask_answer(ask["ask_id"], choice="是", via="inbox")
    now[0] += 10
    run(router.tick())
    [job] = jobs(router, address)
    assert peer.methods() == ["session_probe"] and job["state"] == "queued" and job["finished_at"] is None
    assert job["reason"].startswith("in use")
    peer.live = False
    now[0] = job["next_at"] + 1
    run(router.tick())
    assert peer.methods() == ["session_probe", "session_probe", "session_wake"]
    assert router.job(job["id"])["state"] == "dispatched"
    store.close()


def test_other_mail_to_a_session_in_use_is_still_skipped(tmp_path):
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE], live=True)
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    now[0] += 300
    mailbox.send(ME, address, "随便看看")
    now[0] += 10
    run(router.tick())
    assert [job["state"] for job in jobs(router, address)] == ["skipped_active"]
    store.close()


# -- Agent Chat runs: the owner's mail becomes a turn of the same chat ---------------------------------------

def test_an_answer_to_a_chat_run_goes_to_its_chat_as_a_turn(tmp_path):
    """Before: chat runs were bound wake=never and nothing else handed them the answer."""
    now = [1_000_000.0]
    runner = Peer(HUB, [CHAT_MAIL])
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]), runner)
    address = chat_run(store, mailbox)
    assert mailbox.address_row(address)["wake_policy"] == "never"   # never a second, headless process
    assert router.wakeable(mailbox.address_row(address), owner=True) is True
    # another agent's mail does not reach it: mail_who must not tell agents it is wakeable
    assert router.wakeable(mailbox.address_row(address)) is False
    assert mailbox.address_view(mailbox.address_row(address))["wakeable"] is False
    ask = ask_then_time_out(mailbox, now, address)
    answered = mailbox.ask_answer(ask["ask_id"], text="先发到测试环境", via="pwa")
    [job] = jobs(router, address)
    assert job["adapter"] == CHAT_ADAPTER and job["agent_id"] == HUB and job["state"] == "queued"
    run(router.tick())
    assert runner.methods() == ["agent_mail_notice"]
    params = runner.calls[0][1]
    assert params["job_id"] == job["id"] and params["address"] == address and params["handles"] == ["c" * 32]
    # told, not handed: the mail stays unread until the chat takes it for the turn
    assert mailbox.unread_count(address) == 1 and router.job(job["id"])["state"] == "dispatched"

    with pytest.raises(RoutingError):
        router.chat_take("someone-else", {"job_ids": [job["id"]]})
    taken = router.chat_take(HUB, {"job_ids": [job["id"]]})
    assert taken["message_ids"] == [answered["message_id"]]
    assert "继续吗？" in taken["prompt"] and "先发到测试环境" in taken["prompt"]
    assert mailbox.unread_count(address) == 0 and router.job(job["id"])["state"] == "done"
    assert router.chat_take(HUB, {"job_ids": [job["id"]]})["prompt"] is None   # taken once
    store.close()


def test_owner_mail_while_the_chat_turn_runs_merges_and_mail_read_meanwhile_is_not_sent_again(tmp_path):
    now = [1_000_000.0]
    runner = Peer(HUB, [CHAT_MAIL], reply={"accepted": True, "state": "queued"})
    store, mailbox, router = setup(tmp_path, now, runner)
    address = chat_run(store, mailbox)
    first = mailbox.send(ME, address, "先跑测试", subject="说明")
    run(router.tick())
    second = mailbox.send(ME, address, "再看看日志")
    [job] = jobs(router, address)
    assert job["message_ids"] == [first["message_id"], second["message_id"]]
    assert second["deliveries"][0]["action"] == "wake_queued"
    mailbox.read(address, message_id=first["message_id"])       # its busy turn's notice showed it
    taken = router.chat_take(HUB, {"job_ids": [job["id"]]})
    assert taken["message_ids"] == [second["message_id"]] and "再看看日志" in taken["prompt"]
    assert "先跑测试" not in taken["prompt"]
    store.close()


def test_chat_runs_blocked_in_a_call_mail_from_agents_and_old_clients(tmp_path):
    now = [1_000_000.0]
    old = Peer(HUB, [])                                        # a chat client without agent_mail/1
    store, mailbox, router = setup(tmp_path, now, old, Peer(DEV, [SESSION_WAKE]))
    address = chat_run(store, mailbox)
    ask = mailbox.ask_create(address, "继续吗？", blocking=True)
    with mailbox.in_use("c" * 32):                             # still in its blocking ask_user
        mailbox.ask_answer(ask["ask_id"], text="继续", via="pwa")
    assert jobs(router, address) == []
    other = terminal_session(mailbox)
    sent = mailbox.send(other, address, "agent mail")
    assert sent["deliveries"][0]["action"] == "noticed_on_next_call" and jobs(router, address) == []
    owner = mailbox.send(ME, address, "主人的邮件")
    assert owner["deliveries"][0]["action"] == "wake_unsupported"
    assert jobs(router, address)[0]["state"] == "unsupported"
    store.close()


def test_a_chat_without_a_runner_device_and_a_refusing_runner(tmp_path):
    now = [1_000_000.0]
    runner = Peer(HUB, [CHAT_MAIL], reply={"accepted": False, "code": "no_run", "error": "no such chat"})
    store, mailbox, router = setup(tmp_path, now, runner)
    owner_console = chat_run(store, mailbox, runner=None, handle="d" * 32)
    assert mailbox.send(ME, owner_console, "x")["deliveries"][0]["action"] == "noticed_on_next_call"
    address = chat_run(store, mailbox, handle="e" * 32)
    mailbox.send(ME, address, "x")
    run(router.tick())
    [job] = jobs(router, address)
    assert job["state"] == "skipped" and job["reason"] == "no such chat"
    assert mailbox.unread_count(address) == 1          # kept: the notice shows it when the session runs again
    store.close()


# -- the inbox: a reply to an open question is its answer ----------------------------------------------------

def test_a_reply_in_the_question_thread_answers_the_question(tmp_path):
    """Before: the reply was a plain message; the question stayed open and no answer mail was sent."""
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE])
    store, mailbox, router = setup(tmp_path, now, peer)
    answers = []

    async def answer_ask(ask_id, **kwargs):
        answers.append(kwargs)
        return mailbox.ask_answer(ask_id, **kwargs)

    inbox = InboxService(SimpleNamespace(mailbox=mailbox, answer_ask=answer_ask, mail_sent=lambda r: None))
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    now[0] += 600
    result = run(inbox.call("send", {"reply_to": ask["message_id"], "body": "是"}, via="pwa"))
    assert result["answered_ask"] == ask["ask_id"] and answers == [{"via": "pwa", "choice": "是"}]
    assert mailbox.ask_get(ask["ask_id"])["state"] == "answered"
    assert [job["state"] for job in jobs(router, address)] == ["queued"]
    # free text where the question takes it; a plain reply once nothing is open
    second = ask_then_time_out(mailbox, now, address)
    run(inbox.call("send", {"reply_to": second["message_id"], "body": "  都行，你定  "}))
    assert mailbox.ask_get(second["ask_id"])["answer"]["text"] == "都行，你定"
    plain = run(inbox.call("send", {"reply_to": second["message_id"], "body": "谢谢"}))
    assert "answered_ask" not in plain and plain["deliveries"][0]["to"] == address
    # a question that takes only its options stays open for anything else
    strict = mailbox.ask_create(address, "选一个", options=["A", "B"], allow_other=False)
    run(inbox.call("send", {"reply_to": strict["message_id"], "body": "C"}))
    assert mailbox.ask_get(strict["ask_id"])["state"] == "open"
    store.close()


# -- what ask_user tells the agent ------------------------------------------------------------------------------

def test_the_timeout_message_says_how_the_answer_will_reach_the_agent(tmp_path):
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]), Peer(HUB, [CHAT_MAIL]))
    terminal = terminal_session(mailbox)
    chat = chat_run(store, mailbox)
    unroutable = mailbox.bind("u" * 32, DEV, workdir="/x", meta={"kind": "claude"}, client_id=None,
                              kind_hint="claude")["address"]           # automatic name, no resume id
    assert answer_wakes(mailbox, terminal) is True
    assert answer_wakes(mailbox, chat) == "chat"
    assert answer_wakes(mailbox, unroutable) is False
    chat_text = ask_timeout_message(50, None, wakes="chat")
    assert "sent to this chat as your next turn" in chat_text
    stuck = ask_timeout_message(50, None, wakes=False)
    assert "not woken by mail" in stuck and "mail_wait" in stuck and "end your turn saying" not in stuck
    assert "(the answer mail wakes you)" in ask_timeout_message(50, None, wakes=True)
    store.close()


def test_an_api_run_that_polled_the_answer_gets_no_second_turn_for_it(tmp_path):
    """An API model run waits by polling ask_get (gateway ``hub_call ask_get``): once a poll hands it the answer,
    the answer mail is read, so the chat job finds nothing to start a turn with."""
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(HUB, [CHAT_MAIL], reply={"accepted": True, "state": "queued"}))
    address = chat_run(store, mailbox)
    ask = mailbox.ask_create(address, "用哪个模型？", blocking=True)
    mailbox.ask_answer(ask["ask_id"], text="默认的", via="pwa")
    [job] = jobs(router, address)
    run(router.tick())
    mailbox.answer_taken(ask["ask_id"])           # what the ask_get poll that returned "answered" does
    assert mailbox.unread_count(address) == 0
    assert router.chat_take(HUB, {"job_ids": [job["id"]]})["prompt"] is None
    assert router.job(job["id"])["state"] == "skipped"
    store.close()


# -- review findings ---------------------------------------------------------------------------------------------

def test_an_answer_job_whose_answer_was_read_does_not_wake_for_mail_routed_noticed_only(tmp_path):
    """Review: the job made for an answer went on to session_probe / session_wake once the answer was read, for
    other unread mail that had been routed "noticed on the next call" (and past max_wakes_per_hour)."""
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE])
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    other = mailbox.bind("o" * 32, DEV, workdir="/o", meta={"session_name": "other", "kind": "claude"},
                         client_id=None)["address"]
    note = mailbox.send(other, address, "顺便说一下")
    assert note["deliveries"][0]["action"] == "noticed_on_next_call" and jobs(router, address) == []
    answered = mailbox.ask_answer(ask["ask_id"], text="可以", via="pwa")
    [job] = jobs(router, address)
    mailbox.touch(address)
    mailbox.read(address, message_id=answered["message_id"])     # its next call read the answer, then it ended
    assert mailbox.unread_count(address) == 1                     # the other agent's note is still unread
    now[0] += 400
    run(router.tick())
    assert peer.calls == []
    assert router.job(job["id"])["state"] == "skipped" and router.job(job["id"])["reason"] == "the answer was read"
    store.close()


def test_an_answer_job_with_more_owner_mail_merged_in_still_wakes_once_idle(tmp_path):
    now = [1_000_000.0]
    peer = Peer(DEV, [SESSION_WAKE, SESSION_PROBE])
    store, mailbox, router = setup(tmp_path, now, peer)
    address = terminal_session(mailbox)
    ask = ask_then_time_out(mailbox, now, address)
    answered = mailbox.ask_answer(ask["ask_id"], text="可以", via="pwa")
    later = mailbox.send(ME, address, "另外，顺便把日志也看一下")
    [job] = jobs(router, address)
    assert job["message_ids"] == [answered["message_id"], later["message_id"]]
    mailbox.read(address, message_id=answered["message_id"])
    now[0] += 400
    run(router.tick())
    assert peer.methods() == ["session_probe", "session_wake"]
    store.close()


def test_the_answer_branch_keeps_max_wakes_per_hour(tmp_path):
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]))
    mailbox.config["limits"]["max_wakes_per_hour"] = 1
    address = terminal_session(mailbox)
    mailbox.event("wake_dispatched", address, DEV, job_id="w_" + "1" * 20, adapter="claude")
    ask = ask_then_time_out(mailbox, now, address)
    answered = mailbox.ask_answer(ask["ask_id"], text="好", via="pwa")
    assert jobs(router, address) == [] and answered["reaches"] == "next_call"
    store.close()


def test_a_chat_job_stays_open_until_the_chat_takes_it_and_is_told_again_after_the_ack_timeout(tmp_path):
    """Review: the chat run's own tool calls (the notice middleware's ack) finished the job while its mail only
    sat in the device's memory: a chat closed or a manager restarted meanwhile lost the answer, and the next mail
    made a second job."""
    now = [1_000_000.0]
    runner = Peer(HUB, [CHAT_MAIL], reply={"accepted": True, "state": "queued"})
    store, mailbox, router = setup(tmp_path, now, runner)
    address = chat_run(store, mailbox)
    first = mailbox.send(ME, address, "回答一")
    run(router.tick())
    [job] = jobs(router, address)
    assert job["state"] == "dispatched"
    now[0] += 5
    router.ack(address)                                   # a tool call of its busy turn
    assert router.job(job["id"])["state"] == "dispatched" and router.job(job["id"])["finished_at"] is None
    second = mailbox.send(ME, address, "回答二")
    assert second["deliveries"][0]["action"] == "wake_queued" and len(jobs(router, address)) == 1
    # not taken within ack_timeout_s: told again, as often as it takes (not an attempt), until expire_s
    for _ in range(25):
        now[0] += float(router.cfg["ack_timeout_s"]) + 1
        run(router.tick())
        run(router.tick())
    view = router.job(job["id"])
    assert view["state"] == "dispatched" and view["attempts"] == 0
    assert runner.methods().count("agent_mail_notice") == 26
    assert not [m for m in mailbox.inbox(ME)["messages"] if m.get("kind") == "system"]   # no "唤醒失败" mail
    taken = router.chat_take(HUB, {"job_ids": [job["id"]]})
    assert taken["message_ids"] == [first["message_id"], second["message_id"]]
    assert router.job(job["id"])["state"] == "done"
    now[0] = view["expires_at"] + 1
    mailbox.send(ME, address, "过期")
    [newest] = [j for j in jobs(router, address) if j["id"] != job["id"]]
    run(router.tick())
    now[0] = router.job(newest["id"])["expires_at"] + 1
    run(router.tick())
    assert router.job(newest["id"])["state"] == "expired"
    store.close()


def test_the_answer_result_says_how_it_reaches_the_asker(tmp_path):
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]), Peer(HUB, [CHAT_MAIL]))
    terminal = terminal_session(mailbox)
    chat = chat_run(store, mailbox)
    unroutable = mailbox.bind("u" * 32, DEV, workdir="/x", meta={"kind": "claude"}, client_id=None,
                              kind_hint="claude")["address"]
    blocked = mailbox.ask_create(terminal, "a", blocking=True)
    with mailbox.in_use("h" * 32):
        assert mailbox.ask_answer(blocked["ask_id"], text="x", via="pwa")["reaches"] == "waiting"
    now[0] += 600
    assert mailbox.ask_answer(mailbox.ask_create(terminal, "b")["ask_id"], text="x", via="pwa")["reaches"] == "wake"
    assert mailbox.ask_answer(mailbox.ask_create(chat, "c")["ask_id"], text="x", via="pwa")["reaches"] == "chat"
    assert mailbox.ask_answer(mailbox.ask_create(unroutable, "d")["ask_id"], text="x", via="pwa")["reaches"] \
        == "next_call"
    store.close()


def test_the_thread_view_says_which_question_a_reply_answers(tmp_path):
    """Review: the reply box said "a reply answers the question" for any open ask in the thread, while the reply
    answers only the asker's ONE open question (two open ones: a plain mail)."""
    now = [1_000_000.0]
    store, mailbox, router = setup(tmp_path, now, Peer(DEV, [SESSION_WAKE]))

    async def answer_ask(ask_id, **kwargs):
        return mailbox.ask_answer(ask_id, **kwargs)

    inbox = InboxService(SimpleNamespace(mailbox=mailbox, answer_ask=answer_ask, mail_sent=lambda r: None))
    address = terminal_session(mailbox)
    first = mailbox.ask_create(address, "先做哪个？", options=["A", "B"], allow_other=False)
    view = run(inbox.call("thread", {"thread_id": first["thread_id"]}))
    assert view["reply_ask"] == {"ask_id": first["ask_id"], "question": "先做哪个？", "options": ["A", "B"],
                                 "free_text": False}
    second = mailbox.ask_create(address, "什么时候发？")
    assert second["thread_id"] == first["thread_id"]
    progress = mailbox.send(address, ME, "进度：做了一半", reply_to=second["message_id"])
    view = run(inbox.call("thread", {"thread_id": first["thread_id"]}))
    assert view["messages"][-1]["id"] == progress["message_id"] and view["reply_ask"] is None
    plain = run(inbox.call("send", {"reply_to": progress["message_id"], "body": "明天"}))
    assert "answered_ask" not in plain
    assert mailbox.ask_get(first["ask_id"])["state"] == mailbox.ask_get(second["ask_id"])["state"] == "open"
    store.close()


def test_the_ask_get_poll_of_an_api_run_marks_its_answer_read(tmp_path, monkeypatch):
    """Review: the gateway's ``hub_call ask_get`` path itself (an API-model chat run polls it): an "answered"
    poll marks the answer mail read, so the chat job finds nothing and no duplicate turn follows."""
    from starlette.testclient import TestClient
    from test_agents_gateway import CATALOG, connect
    from test_console_m16 import ORIGIN
    from test_remote_m19 import TOKEN_A, hub_call, network_config

    from agent_nexus.cloud import build_cloud_app

    with TestClient(build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        a = connect(client, "pc-a", TOKEN_A, ["agents/1"], CATALOG)
        try:
            mailbox = client.app.state.gateway.mailbox
            bound = hub_call(a, "agent_handle", {"device_id": "pc-a", "workdir": "/srv/work/app", "kind": "other"})
            handle, address = bound["result"]["workspace_id"], bound["result"]["address"]
            asked = hub_call(a, "agent_ask", {"workspace_id": handle, "question": "用哪个模型？"})["result"]
            assert hub_call(a, "ask_get", {"ask_id": asked["ask_id"]})["result"]["state"] == "open"
            mailbox.ask_answer(asked["ask_id"], text="默认的", via="pwa")
            assert mailbox.unread_count(address) == 1
            polled = hub_call(a, "ask_get", {"ask_id": asked["ask_id"]})["result"]
            assert polled["state"] == "answered" and polled["answer"]["text"] == "默认的"
            assert mailbox.unread_count(address) == 0
        finally:
            a.__exit__(None, None, None)
