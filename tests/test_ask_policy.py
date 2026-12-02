"""When agents ask and when they mail (design §8.12 items 5-7): the prompt, the tool texts, the ask
reminder in the tool-result notice and the owner-presence guess behind ask_user's timeout result."""
from __future__ import annotations

import asyncio

from agent_nexus.mailbox import ME, NOTICE_PREFIX, Mailbox
from agent_nexus.store import GatewayStore


def _mailbox(tmp_path, now):
    store = GatewayStore(tmp_path / "gateway.sqlite3", clock=lambda: now[0])
    return store, Mailbox(store)


def test_notice_names_answers_and_open_questions(tmp_path):
    now = [1_000_000.0]
    store, mailbox = _mailbox(tmp_path, now)
    asker = mailbox.ensure_address("alpha", "dev-1")
    other = mailbox.ensure_address("beta", "dev-1")
    assert mailbox.notice_for(asker) is None

    # Only an open question: one line, no "unread" count.
    first = mailbox.ask_create(asker, "用哪个分支发版？", options=["main", "release"], recommended="release")
    notice = mailbox.notice_for(asker)
    assert notice.text.startswith(NOTICE_PREFIX) and "\n" not in notice.text
    assert "1 个提问「用哪个分支发版？」还在等主人回答" in notice.text and "kind=answer" in notice.text
    assert notice.meta["unread"] == 0 and notice.meta["asks"] == {"open": 1, "open_ids": [first["ask_id"]],
                                                                  "answered_unread": 0}
    assert mailbox.notice_for(asker) is None  # on_change: nothing new

    # Answered: the answer mail is the one unread line (named as the answer), not counted twice.
    mailbox.ask_answer(first["ask_id"], choice="release")
    notice = mailbox.notice_for(asker)
    assert "有 1 封未读" in notice.text and "你的提问「用哪个分支发版？」已有回答：用 mail_read 查看" in notice.text
    assert "还在等主人回答" not in notice.text
    assert notice.meta["asks"] == {"open": 0, "open_ids": [], "answered_unread": 1}
    assert notice.meta["latest"][0]["kind"] == "answer"

    # Mail, an unread answer and a new open question together.
    mailbox.send(other, asker, "构建好了", subject="构建结果")
    second = mailbox.ask_create(asker, "要推送吗？")
    notice = mailbox.notice_for(asker)
    lines = notice.text.splitlines()
    assert "有 2 封未读" in lines[0]
    assert any("来自 beta@dev-1「构建结果」" in line for line in lines)
    # the closing lines come last (they survive the max_chars cut): how to read, then the open question
    assert lines[-2].startswith("用 mail_read(")
    assert lines[-1].startswith("另有 1 个提问「要推送吗？」还在等主人回答")
    assert notice.meta["asks"]["open_ids"] == [second["ask_id"]]

    # Reading the mail does not repeat the line of a question already named: no unread left, same open question.
    for item in mailbox.inbox(asker)["messages"]:
        mailbox.mark_read(item["id"], asker)
    assert mailbox.notice_for(asker) is None
    # The instruction lines survive a short max_chars: the items are cut instead.
    mailbox.config["notice"]["max_chars"] = 260
    for index in range(3):
        mailbox.send(other, asker, "很长的正文" * 30, subject=f"很长的主题 {index} " + "字" * 60)
    lines = mailbox.notice_for(asker).text.splitlines()
    assert len("\n".join(lines)) <= 260
    assert lines[-2].startswith("用 mail_read(") and lines[-1].startswith("另有 1 个提问")

    # Everything read and answered (the answer read too): no notice at all.
    mailbox.ask_answer(second["ask_id"], text="推")
    for item in mailbox.inbox(asker)["messages"]:
        mailbox.mark_read(item["id"], asker)
    assert mailbox.notice_for(asker) is None
    store.close()


def test_owner_watching_follows_the_chat_windows_conversation_polls(tmp_path):
    now = [1_000_000.0]
    store, mailbox = _mailbox(tmp_path, now)
    asker = mailbox.ensure_address("alpha", "dev-1")
    assert mailbox.owner_watching(asker) is None          # never shown in a chat window: unknown
    mailbox.conversation(asker)
    assert mailbox.owner_watching(asker) is True
    now[0] += 30
    assert mailbox.owner_watching(asker) is True
    now[0] += 30
    assert mailbox.owner_watching(asker) is False         # the window stopped polling: probably away
    assert mailbox.owner_watching(ME) is None
    store.close()


def test_owner_at_console_counts_any_chat_poll(tmp_path):
    now = [1_000_000.0]
    store, mailbox = _mailbox(tmp_path, now)
    asker = mailbox.ensure_address("alpha", "dev-1")
    other = mailbox.ensure_address("beta", "dev-1")
    assert mailbox.owner_at_console() is False
    mailbox.conversation(asker)
    now[0] += 60
    mailbox.conversation(other)                            # the owner moved on to another session
    assert mailbox.owner_watching(asker) is False and mailbox.owner_at_console() is True
    now[0] += 60
    mailbox.owner_polled()                                 # the 待回答 badge poll (asks?group=from)
    assert mailbox.owner_at_console() is True
    now[0] += 60
    assert mailbox.owner_at_console() is False
    store.close()


def test_ask_counts_and_waiting(tmp_path):
    now = [1_000_000.0]
    store, mailbox = _mailbox(tmp_path, now)
    asker = mailbox.ensure_address("alpha", "dev-1")
    asks = [mailbox.ask_create(asker, f"问题 {index}") for index in range(60)]
    assert mailbox.ask_counts() == [{"from_address": asker, "from": mailbox.display(asker), "open": 60}]
    assert len(mailbox.asks(state="open")) == 50          # the plain list stops at its limit; the counts do not
    first = asks[0]["ask_id"]
    assert mailbox.ask_get(first)["waiting"] is False      # blocking says how it was asked, not that it still waits
    mailbox.ask_wait(first, 50)
    assert mailbox.ask_get(first)["waiting"] is True
    now[0] += 51
    assert mailbox.ask_get(first)["waiting"] is False      # the wait ran out: the answer will come as mail
    mailbox.ask_wait(first, 50)
    mailbox.ask_wait_done(first)
    assert mailbox.ask_get(first)["waiting"] is False
    store.close()


def test_ask_timeout_message_by_presence():
    from agent_nexus.mail_tools import ask_timeout_message
    unknown, away, present = (ask_timeout_message(50, value) for value in (None, False, True))
    elsewhere = ask_timeout_message(50, False, elsewhere=True)
    for text in (unknown, away, present, elsewhere):
        assert "No answer in 50 s" in text and "kind=answer" in text and "do not ask the same question" in text
        assert "If nothing else can be done, end your turn" in text and "mail_wait" in text
    assert "probably away" in away and 'ONE mail to "me"' in away
    assert "probably" not in unknown and 'ONE mail to "me"' in unknown
    assert "Do not mail them" in present and "ONE mail" not in present
    assert "another session" in elsewhere and "Do not mail them" in elsewhere and "away" not in elsewhere


def test_ask_user_blocks_by_default_and_the_texts_prefer_asking_over_mail():
    from fastmcp import Client

    from agent_nexus.agents.api import tools
    from agent_nexus.agents.prompts import BUILTIN_FRAGMENTS
    from agent_nexus.federation import Hub
    from agent_nexus.gateway import INSTRUCTIONS, Gateway

    async def listed():
        async with Client(Gateway(Hub()).build()) as client:
            return {tool.name: tool for tool in await client.list_tools()}
    listing = asyncio.run(listed())
    assert listing["ask_user"].input_schema["properties"]["blocking"]["default"] is True
    assert "Waits up to timeout_s" in listing["ask_user"].description
    assert 'mail "me" only when ask_user timed out' in " ".join(listing["mail_send"].description.split())
    assert "not by mail" in INSTRUCTIONS and "ask_user (it waits)" in INSTRUCTIONS
    communicate = next(f for f in BUILTIN_FRAGMENTS if f["id"] == "communicate")["text"]
    assert "进展和结果直接写在回复里" in communicate and "只发一封" in communicate and "无人值守" in communicate
    assert "不需要立刻回答的进展" not in communicate
    specs = {spec["name"]: spec["description"] for spec in tools.GATEWAY_SPECS}
    assert "not by mail" in specs["ask_user"] and "one mail" in specs["mail_send"]
