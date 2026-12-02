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
    assert any(line.startswith("- 另有 1 个提问「要推送吗？」还在等主人回答") for line in lines)
    assert lines[-1].startswith("用 mail_read(")
    assert notice.meta["asks"]["open_ids"] == [second["ask_id"]]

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


def test_ask_timeout_message_by_presence():
    from agent_nexus.mail_tools import ask_timeout_message
    unknown, away, present = (ask_timeout_message(50, value) for value in (None, False, True))
    for text in (unknown, away, present):
        assert "No answer in 50 s" in text and "kind=answer" in text and "do not ask the same question" in text
    assert "probably away" in away and 'ONE mail to "me"' in away
    assert "probably" not in unknown and 'ONE mail to "me"' in unknown
    assert "Do not mail them" in present and "ONE mail" not in present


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
