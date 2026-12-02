"""The gateway's native mailbox tools (design §8.5; schemas in ``schemas/mail-tools.v1.json``).

``mail_inbox``/``mail_read``/``mail_wait``/``mail_who``/``mail_status`` change
nothing and carry the routing tools' read-only annotations; ``mail_send``,
``mail_bye`` and ``ask_user`` write but destroy nothing; ``mail_recall`` is
destructive (a recalled message cannot be restored).
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal

from fastmcp import Context
from mcp_types import ToolAnnotations

from .federation import RoutingError
from .mailbox import ANON_SENDER

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from .gateway import Gateway

MAIL_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
MAIL_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
MAIL_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)
MAIL_TOOL_NAMES = ("mail_send", "mail_inbox", "mail_read", "mail_wait", "mail_who", "mail_bye",
                   "mail_status", "mail_recall", "ask_user")


def register(server: "FastMCP", gateway: "Gateway") -> None:
    mailbox = gateway.mailbox

    async def me(workspace_id: str | None, *, required: bool = True) -> str | None:
        address = await gateway.caller_address(workspace_id)
        if address is None and required:
            raise RoutingError("no mailbox address: call use_device first and pass the workspace_id it "
                               "returns (it identifies your address)")
        return address

    @server.tool(title="Send mail", annotations=MAIL_WRITE)
    async def mail_send(to: str | list[str], body: str, workspace_id: str | None = None, subject: str = "",
                        thread_id: str | None = None, reply_to: str | None = None,
                        kind: Literal["message", "task", "result"] = "message",
                        priority: Literal["normal", "urgent"] = "normal",
                        wake: Literal["auto", "always", "never"] = "auto",
                        attachments: list[dict[str, Any]] | None = None) -> dict:
        """Send mail to other sessions or the owner. to: name@device, a bare name, "me", @all, @device:<d>,
        @kind:<k>, @team:<t>, or a list. Pass workspace_id so it comes from your address; reply_to answers
        in its thread. wake: auto (wakes idle recipients), always, never. The owner reads your reply in the
        chat: mail "me" only when ask_user timed out or says they are away, they asked for mail, or you run
        unattended; for a decision use ask_user."""
        sender = await me(workspace_id, required=False) or ANON_SENDER
        if kind not in ("message", "task", "result"):
            raise RoutingError("kind must be message, task or result")
        if wake not in ("auto", "always", "never"):
            raise RoutingError("wake must be auto, always or never")
        result = mailbox.send(sender, to, body, subject=subject, thread_id=thread_id, reply_to=reply_to,
                              kind=kind, priority=priority, attachments=attachments, wake=wake)
        gateway.mail_sent(result)
        return result

    @server.tool(title="Check your inbox", annotations=MAIL_READ_ONLY)
    async def mail_inbox(workspace_id: str | None = None, unread_only: bool = True, thread_id: str | None = None,
                         limit: int = 20, before: str | None = None) -> dict:
        """List your mail (newest first): id, thread, sender, subject, snippet, priority, kind and state.
        Use mail_read to read a message in full."""
        return mailbox.inbox(await me(workspace_id), unread_only=unread_only, thread_id=thread_id,
                             limit=limit, before=before)

    @server.tool(title="Read mail", annotations=MAIL_READ_ONLY)
    async def mail_read(workspace_id: str | None = None, message_id: str | None = None, thread_id: str | None = None,
                        mark_read: bool = True) -> dict:
        """Read a message in full (or a whole thread), with attachments; marks it read.
        Without message_id and thread_id, reads your oldest unread message."""
        return mailbox.read(await me(workspace_id), message_id=message_id, thread_id=thread_id, mark_read=mark_read)

    @server.tool(title="Wait for new mail", annotations=MAIL_READ_ONLY)
    async def mail_wait(workspace_id: str | None = None, timeout_s: int = 50, thread_id: str | None = None) -> dict:
        """Wait for unread mail (optionally in one thread), up to timeout_s (max 50); returns like mail_inbox."""
        address = await me(workspace_id)
        return await gateway.wait_for_mail(address, timeout_s, thread_id,
                                           handle=await gateway.caller_handle(workspace_id))

    @server.tool(title="List mailbox addresses", annotations=MAIL_READ_ONLY)
    async def mail_who(workspace_id: str | None = None, agent_id: str | None = None, kind: str | None = None,
                       include_ended: bool = False) -> dict:
        """List mailbox addresses (name@device) with kind, presence and unread counts, and the devices."""
        address = await me(workspace_id, required=False)
        resolved = gateway.devices.resolve(agent_id) if agent_id else None
        devices = [{"agent_id": item["device_id"], "display_name": item["display_name"], "online": item["online"],
                    "form": item["form"], "capabilities": item["capabilities"],
                    "agent_runtimes": item["agent_runtimes"], "features": item["features"]}
                   for item in gateway.devices.list(include_offline=True)
                   if resolved is None or item["device_id"] == resolved]
        return {"me": address, "me_display": mailbox.display(address) if address else None, "devices": devices,
                "addresses": mailbox.addresses(agent_id=resolved, kind=kind, include_ended=include_ended),
                "counters": mailbox.counters()}

    @server.tool(title="End this session", annotations=MAIL_WRITE)
    async def mail_bye(workspace_id: str | None = None) -> dict:
        """End this session's mailbox presence: it will not be woken again; mail is kept."""
        return mailbox.bye(await me(workspace_id))

    @server.tool(title="Check delivery status", annotations=MAIL_READ_ONLY)
    async def mail_status(message_id: str, workspace_id: str | None = None) -> dict:
        """Per-recipient status of a message you sent: delivered, woken, read, expired or recalled."""
        await me(workspace_id, required=False)
        return mailbox.status(message_id)

    @server.tool(title="Recall mail", annotations=MAIL_DESTRUCTIVE)
    async def mail_recall(message_id: str, workspace_id: str | None = None, to: str | list[str] | None = None) -> dict:
        """Recall a message you sent from recipients who have not read it yet (all, or only those in to).
        Already-read deliveries are reported in not_recalled."""
        return mailbox.recall(await me(workspace_id), message_id, to)

    @server.tool(title="Ask the owner", annotations=MAIL_WRITE)
    async def ask_user(question: str, workspace_id: str | None = None, options: list[str] | None = None,
                       recommended: str | None = None, context: str = "", blocking: bool = True,
                       timeout_s: int = 50) -> dict:
        """Ask the owner for a decision or information (chat card, inbox and toast): one question, 2-4
        options and the one you recommend. Waits up to timeout_s (max 50) for the answer; if none comes, the
        result says whether the owner seems away, and the answer later arrives as mail (kind=answer).
        blocking=false returns at once."""
        sender = await me(workspace_id, required=False) or ANON_SENDER
        if sender == ANON_SENDER:
            raise RoutingError("ask_user needs your workspace_id: call use_device first and pass the workspace_id it "
                               "returns (the answer is mailed back to that address)")
        created = mailbox.ask_create(sender, question, options=options, recommended=recommended,
                                     context=context, blocking=blocking)
        gateway.ask_created(created["ask_id"])
        if not blocking:
            return created
        loop = asyncio.get_running_loop()
        started = loop.time()
        # While it blocks, the asker is in use: nobody takes its address (and the answer mail) over.
        with mailbox.in_use(await gateway.caller_handle(workspace_id)):
            answered = await gateway.wait_for_answer(created["ask_id"], timeout_s)
        if answered is None:
            present = mailbox.owner_watching(sender)
            # at the console but looking at another session: they see the 待回答 badge, not away
            elsewhere = present is not True and mailbox.owner_at_console()
            return {**created, "state": "open", "owner_present": True if elsewhere else present,
                    **({"owner_view": "other_session"} if elsewhere else {}),
                    "message": ask_timeout_message(round(loop.time() - started), present, elsewhere=elsewhere)}
        return {"ask_id": created["ask_id"], "message_id": created["message_id"], "state": "answered",
                "answer": answered}


def ask_timeout_message(waited_s: int, present: bool | None, *, elsewhere: bool = False) -> str:
    """What a blocking ask_user that got no answer tells the agent (design §8.12): where the answer will
    come from, to go on meanwhile, what to do when nothing else can be done, and when (not) to mail the owner.
    ``elsewhere``: the owner's console is open on another session (they see this one's 待回答 badge)."""
    if present is True:
        head = (f"No answer in {waited_s} s; the owner's chat window is open, so they are probably busy. "
                "Do not mail them about it: they see the question.")
    elif elsewhere:
        head = (f"No answer in {waited_s} s; the owner is at the console but looking at another session (they "
                "see that you are waiting). Do not mail them about it.")
    else:
        head = f"No answer in {waited_s} s" + ("; the owner is probably away." if present is False else ".")
        head += (" If there is something they must know when they are back, send ONE mail to \"me\" "
                 "(mail_send), not repeated mails.")
    return (head + " The question stays in their inbox; the answer will arrive as mail (kind=answer) and in the "
            "mailbox notice. Continue with work that does not depend on it; do not ask the same question again. "
            "If nothing else can be done, end your turn saying what you are waiting for (the answer mail wakes "
            "you), or wait with mail_wait.")
