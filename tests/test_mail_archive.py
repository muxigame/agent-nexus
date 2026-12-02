"""归档与删除 in the owner's inbox (design §8.12): archive and delete marks per thread, auto-archive of answered
threads, 清空已归档, the synced setting, the inbox ops and the local console's proxy routes.

The mailbox runs on a temporary ``gateway.sqlite3`` with an injected clock; no gateway process is started.
"""
from __future__ import annotations

import asyncio

import pytest

from agent_nexus.federation import RoutingError
from agent_nexus.inbox import InboxService
from agent_nexus.mailbox import ME, Mailbox
from agent_nexus.store import GatewayStore

DEVICE = "dev-a"


@pytest.fixture
def env(tmp_path):
    now = [1_000_000.0]
    store = GatewayStore(tmp_path / "gateway.sqlite3", clock=lambda: now[0])
    mailbox = Mailbox(store)
    addresses = []
    for index, name in enumerate(("alpha", "beta")):
        store.put_handle(f"h{index}", DEVICE, "project")
        addresses.append(mailbox.bind(f"h{index}", DEVICE, workdir=None, meta={"session_name": name},
                                      client_id=None)["address"])
    yield mailbox, addresses, now, store
    store.close()


def ids(mailbox, folder="inbox"):
    return [thread["thread_id"] for thread in mailbox.threads(ME, folder=folder)]


def test_a_reply_archives_the_thread_until_new_mail_arrives(env):
    mailbox, (alpha, _beta), now, _store = env
    first = mailbox.send(alpha, ME, "build done", subject="build")
    thread = first["thread_id"]
    assert ids(mailbox) == [thread] and mailbox.unread_count(ME) == 1
    now[0] += 1
    reply = mailbox.send(ME, alpha, "thanks", reply_to=first["message_id"])
    assert reply["auto_archived"] is True
    assert ids(mailbox) == [] and ids(mailbox, "archive") == [thread]
    assert mailbox.archived_count() == 1 and mailbox.unread_count(ME) == 0
    archived = mailbox.threads(ME, folder="archive")[0]
    assert archived["archived"] is True and archived["archived_at"] == now[0]
    assert mailbox.thread(ME, thread)["archived"] is True
    # The agent's side is untouched: its reply is unread, its own message reads as read by me.
    assert mailbox.inbox(alpha)["messages"][0]["id"] == reply["message_id"]
    assert mailbox.status(first["message_id"])["recipients"][0]["status"] == "read"
    # New mail in the thread brings it back to the inbox (same clock tick: the ids decide, not the time).
    again = mailbox.send(alpha, ME, "one more thing", reply_to=reply["message_id"])
    assert ids(mailbox) == [thread] and ids(mailbox, "archive") == []
    assert mailbox.thread(ME, thread, mark_read=False)["archived"] is False
    assert mailbox.unread_count(ME) == 1
    # A new message the owner starts is not "answered": it stays in the inbox.
    started = mailbox.send(ME, alpha, "new topic", subject="topic")
    assert "auto_archived" not in started and started["thread_id"] in ids(mailbox)
    assert mailbox.send(ME, alpha, "follow-up", thread_id=started["thread_id"])["auto_archived"] is False
    del again


def test_answering_an_ask_archives_but_an_open_ask_keeps_the_thread(env):
    mailbox, (alpha, _beta), _now, _store = env
    ask = mailbox.ask_create(alpha, "合并吗？", options=["是", "否"])
    thread = ask["thread_id"]
    # A reply while the question is open does not file it away.
    assert mailbox.send(ME, alpha, "等我看一下", reply_to=ask["message_id"])["auto_archived"] is False
    assert ids(mailbox) == [thread]
    answered = mailbox.ask_answer(ask["ask_id"], choice="是")
    assert answered["auto_archived"] is True and ids(mailbox, "archive") == [thread]
    # Unarchive puts it back and leaves its mail read.
    assert mailbox.archive_thread(thread, archived=False) == {"thread_id": thread, "archived": False, "filed": True}
    assert ids(mailbox) == [thread] and mailbox.unread_count(ME) == 0
    with pytest.raises(RoutingError, match="unknown thread"):
        mailbox.archive_thread("t_nope")


def test_the_auto_archive_setting_is_stored_on_the_gateway(env, tmp_path):
    mailbox, (alpha, _beta), _now, store = env
    assert mailbox.auto_archive() is True
    assert mailbox.set_auto_archive(False) is False
    first = mailbox.send(alpha, ME, "hi")
    assert mailbox.send(ME, alpha, "hello", reply_to=first["message_id"])["auto_archived"] is False
    assert ids(mailbox) == [first["thread_id"]]
    # Every device reads the same switch: it lives in the gateway's settings table.
    assert Mailbox(store).auto_archive() is False
    with pytest.raises(RoutingError):
        mailbox.set_auto_archive("off")
    # The config default applies while nothing was chosen.
    fresh = GatewayStore(tmp_path / "other.sqlite3")
    config = {**mailbox.config, "inbox": {**mailbox.config["inbox"], "auto_archive": False}}
    assert Mailbox(fresh, config).auto_archive() is False
    fresh.close()


def test_delete_hides_the_thread_from_me_only_and_cancels_open_asks(env):
    mailbox, (alpha, beta), _now, _store = env
    note = mailbox.send(alpha, [ME, beta], "status report", subject="report")
    thread = note["thread_id"]
    mine = mailbox.send(ME, alpha, "noted", reply_to=note["message_id"])
    ask = mailbox.ask_create(alpha, "继续吗？", options=["继续", "停"])
    asked_thread = ask["thread_id"]
    result = mailbox.delete_thread(thread)
    assert result == {"thread_id": thread, "deleted": True, "cancelled_asks": 0, "upto": mine["message_id"]}
    assert thread not in ids(mailbox) and thread not in ids(mailbox, "archive")
    with pytest.raises(RoutingError, match="unknown thread"):
        mailbox.thread(ME, thread)
    with pytest.raises(RoutingError, match="unknown message"):
        mailbox.read(ME, message_id=note["message_id"])
    with pytest.raises(RoutingError, match="unknown message"):
        mailbox.read(ME, message_id=mine["message_id"])
    assert all(m["id"] not in (note["message_id"], mine["message_id"])
               for m in mailbox.conversation(alpha)["messages"])
    # Senders and other recipients keep their copies; mail_status says "read".
    assert [m["body"] for m in mailbox.read(alpha, thread_id=thread, mark_read=False)["messages"]] == \
        ["status report", "noted"]
    assert mailbox.inbox(beta)["messages"][0]["id"] == note["message_id"]
    assert {r["to"]: r["status"] for r in mailbox.status(note["message_id"])["recipients"]}[ME] == "read"
    # A deleted thread with an open question: the ask is cancelled and the asker told.
    cancelled = mailbox.delete_thread(asked_thread)
    assert cancelled["cancelled_asks"] == 1
    assert mailbox.ask_get(ask["ask_id"])["state"] == "cancelled"
    assert mailbox.ask_answer(ask["ask_id"], choice="继续")["already"] is True
    notice = mailbox.inbox(alpha)["messages"][0]
    assert notice["kind"] == "system" and "已被主人删除" in mailbox.read(alpha, message_id=notice["id"])["messages"][0]["body"]
    assert mailbox.asks(state="open") == [] and mailbox.conversation(alpha)["asks"] == []
    # New mail in a deleted thread shows again, with only what came after.
    later = mailbox.send(alpha, ME, "one more", reply_to=note["message_id"])
    assert ids(mailbox) == [thread]
    assert [m["id"] for m in mailbox.thread(ME, thread)["messages"]] == [later["message_id"]]
    assert mailbox.unread_count(ME) == 0


def test_clear_archive_deletes_only_archived_threads_and_retention_forgets_them(env):
    mailbox, (alpha, beta), now, _store = env
    kept = mailbox.send(alpha, ME, "keep me")["thread_id"]
    filed = [mailbox.send(sender, ME, "file me")["thread_id"] for sender in (alpha, beta)]
    for thread in filed:
        mailbox.archive_thread(thread)
    assert sorted(ids(mailbox, "archive")) == sorted(filed) and mailbox.unread_count(ME) == 1
    assert mailbox.clear_archive() == {"deleted": 2, "cancelled_asks": 0}
    assert ids(mailbox) == [kept] and ids(mailbox, "archive") == [] and mailbox.archived_count() == 0
    # Deleted deliveries and the marks of threads that are gone age out with the read mail.
    now[0] += 91 * 86400
    removed = mailbox.retention()
    assert removed["deliveries"] >= 2 and removed["thread_marks"] == 2
    assert ids(mailbox) == [kept]


def test_other_mailboxes_have_no_archive(env):
    mailbox, (alpha, beta), _now, _store = env
    mailbox.send(beta, alpha, "hello")
    assert mailbox.threads(alpha, folder="archive") == []
    assert "archived" not in mailbox.threads(alpha)[0]
    with pytest.raises(RoutingError, match="folder"):
        mailbox.threads(ME, folder="trash")


class FakeGateway:
    def __init__(self, mailbox):
        self.mailbox = mailbox
        self.sent = []

    def mail_sent(self, result):
        self.sent.append(result)

    async def answer_ask(self, ask_id, **kwargs):
        return self.mailbox.ask_answer(ask_id, **kwargs)


def test_inbox_ops_archive_delete_clear_and_settings(env):
    mailbox, (alpha, _beta), now, _store = env
    service = InboxService(FakeGateway(mailbox))
    call = lambda op, args=None: asyncio.run(service.call(op, args or {}))
    first = mailbox.send(alpha, ME, "hi", subject="greeting")
    listing = call("threads")
    assert listing["folder"] == "inbox" and listing["archive"] == {"count": 0, "auto_archive": True, "as_of": now[0]}
    replied = call("send", {"reply_to": first["message_id"], "body": "hello"})
    assert replied["auto_archived"] is True
    archive = call("threads", {"folder": "archive"})
    assert [t["thread_id"] for t in archive["threads"]] == [first["thread_id"]] and archive["archive"]["count"] == 1
    assert call("archive", {"thread_id": first["thread_id"], "archived": False})["archived"] is False
    assert call("archive", {"thread_id": first["thread_id"]})["archived"] is True
    assert call("settings") == {"auto_archive": True}
    assert call("settings", {"auto_archive": False}) == {"auto_archive": False}
    assert call("threads")["archive"]["auto_archive"] is False
    # Only me's own mail: another viewer's mailbox stays read-only and has no archive block.
    with pytest.raises(RoutingError, match="read-only"):
        call("delete", {"thread_id": first["thread_id"], "viewer": alpha})
    assert "archive" not in call("threads", {"viewer": alpha})
    with pytest.raises(RoutingError, match="folder"):
        call("threads", {"folder": "spam"})
    assert call("clear_archive") == {"deleted": 1, "cancelled_asks": 0}
    second = mailbox.send(alpha, ME, "again")
    assert call("delete", {"thread_id": second["thread_id"]})["deleted"] is True
    assert call("threads")["threads"] == []


def test_the_local_console_proxies_the_archive_routes(tmp_path):
    from starlette.testclient import TestClient

    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    app = build_app(Supervisor(tmp_path))
    calls = []

    async def fake_call(op, args=None, **_):
        calls.append((op, args))
        return {"ok": True}

    headers = {"X-ANX": "1"}
    with TestClient(app, base_url="http://127.0.0.1:8399") as client:
        hub = app.app.state.hub
        hub.attach(lambda message: None, {"features": ["hub_call/1", "ask/1", "inbox/1"]})
        hub.call = fake_call
        client.get("/api/inbox/threads", params={"folder": "archive"})
        assert calls[-1] == ("mail_local", {"op": "threads", "folder": "archive"})
        assert client.post("/api/inbox/threads/t_1/archive", json={"archived": False}, headers=headers).status_code == 200
        assert calls[-1] == ("mail_local", {"op": "archive", "thread_id": "t_1", "archived": False})
        client.post("/api/inbox/threads/t_1/delete", json={}, headers=headers)
        assert calls[-1] == ("mail_local", {"op": "delete", "thread_id": "t_1"})
        client.post("/api/inbox/archive/clear", json={}, headers=headers)
        assert calls[-1] == ("mail_local", {"op": "clear_archive"})
        client.put("/api/inbox/settings", json={"auto_archive": False, "other": 1}, headers=headers)
        assert calls[-1] == ("mail_local", {"op": "settings", "auto_archive": False})
        client.get("/api/inbox/settings")
        assert calls[-1] == ("mail_local", {"op": "settings"})
        assert client.post("/api/inbox/archive/clear", json={}).status_code == 403  # X-ANX required


# -- review fixes: marks never cover mail the owner did not see -------------------------------------------------------
def test_delete_and_archive_stop_at_the_newest_message_shown(env):
    mailbox, (alpha, _beta), now, _store = env
    ask = mailbox.ask_create(alpha, "还要继续吗？", options=["是", "否"])
    thread, shown = ask["thread_id"], ask["message_id"]
    # While the confirm dialog is open the agent adds a message to the thread.
    now[0] += 1
    late = mailbox.send(alpha, ME, "补充：日志在 /tmp/x", reply_to=shown)
    result = mailbox.delete_thread(thread, upto=shown)
    assert result["upto"] == shown and result["cancelled_asks"] == 1   # the question the owner saw
    assert ids(mailbox) == [thread] and mailbox.unread_count(ME) == 1
    assert [m["id"] for m in mailbox.thread(ME, thread, mark_read=False)["messages"]] == [late["message_id"]]
    # Archive: mail newer than what was shown keeps the thread in the inbox, unread.
    first = mailbox.send(alpha, ME, "status", subject="status")
    newer = mailbox.send(alpha, ME, "one more", reply_to=first["message_id"])
    filed = mailbox.archive_thread(first["thread_id"], upto=first["message_id"])
    assert filed["filed"] is False and first["thread_id"] in ids(mailbox)
    assert newer["message_id"] in [m["id"] for m in mailbox.inbox(ME)["messages"]]
    with pytest.raises(RoutingError, match="upto"):
        mailbox.archive_thread(thread, upto=5)


def test_clear_archive_only_deletes_what_was_archived_when_listed(env):
    mailbox, (alpha, beta), now, _store = env
    old = mailbox.send(alpha, ME, "old")["thread_id"]
    mailbox.archive_thread(old)
    listed_at = now[0]
    now[0] += 5
    late = mailbox.send(beta, ME, "archived on another device meanwhile")["thread_id"]
    mailbox.archive_thread(late)
    assert mailbox.clear_archive(listed_at) == {"deleted": 1, "cancelled_asks": 0}
    assert ids(mailbox, "archive") == [late]
    with pytest.raises(RoutingError):
        mailbox.clear_archive("yesterday")


def test_undo_archive_brings_unread_mail_back_unread(env):
    mailbox, (alpha, _beta), _now, _store = env
    first = mailbox.send(alpha, ME, "unread one")
    thread = first["thread_id"]
    seen = mailbox.send(alpha, ME, "read one")
    mailbox.read(ME, message_id=seen["message_id"])
    assert mailbox.unread_count(ME) == 1
    mailbox.archive_thread(thread)
    mailbox.archive_thread(seen["thread_id"])
    assert mailbox.unread_count(ME) == 0
    mailbox.archive_thread(thread, archived=False)
    mailbox.archive_thread(seen["thread_id"], archived=False)
    assert mailbox.unread_count(ME) == 1
    assert mailbox.inbox(ME)["messages"][0]["id"] == first["message_id"]
    # Opened while archived: it was seen, so moving it back leaves it read.
    mailbox.archive_thread(thread)
    mailbox.thread(ME, thread)
    mailbox.archive_thread(thread, archived=False)
    assert mailbox.unread_count(ME) == 0


def test_auto_archive_leaves_threads_with_unread_mail_from_others(env):
    mailbox, (alpha, beta), now, _store = env
    first = mailbox.send(alpha, [ME, beta], "plan", subject="plan")
    thread = first["thread_id"]
    mailbox.read(ME, message_id=first["message_id"])
    beta_note = mailbox.send(beta, [ME, alpha], "I disagree", reply_to=first["message_id"])
    # The owner answers alpha only: beta's unread note was not answered.
    reply = mailbox.send(ME, alpha, "ok", reply_to=first["message_id"])
    assert reply["auto_archived"] is False and ids(mailbox) == [thread] and mailbox.unread_count(ME) == 1
    # Answering both files it, up to that reply.
    both = mailbox.send(ME, [alpha, beta], "both fine", reply_to=beta_note["message_id"])
    assert both["auto_archived"] is True and ids(mailbox, "archive") == [thread]
    del now


def test_ids_stay_ordered_after_a_restart_with_the_clock_set_back(env):
    from agent_nexus import mailbox as module
    mailbox, (alpha, _beta), now, store = env
    first = mailbox.send(alpha, ME, "before")
    thread = first["thread_id"]
    mailbox.delete_thread(thread)
    # The gateway restarts and the wall clock stepped back 5 s (NTP).
    module._ulid_last[:] = [0, 0]
    now[0] -= 5
    restarted = Mailbox(store)
    later = restarted.send(alpha, ME, "after", thread_id=thread)
    assert later["message_id"] > first["message_id"]
    assert ids(restarted) == [thread] and restarted.unread_count(ME) == 1
    module.seed_ulid("garbage")  # ignored


def test_deleted_mail_leaves_me_s_inbox_listing(env):
    mailbox, (alpha, _beta), _now, _store = env
    first = mailbox.send(alpha, ME, "hello")
    mailbox.delete_thread(first["thread_id"])
    assert mailbox.inbox(ME, unread_only=False)["messages"] == [] and mailbox.unread_count(ME) == 0
    # The agent's own copy is unaffected.
    assert mailbox.read(alpha, message_id=first["message_id"])["messages"][0]["id"] == first["message_id"]
