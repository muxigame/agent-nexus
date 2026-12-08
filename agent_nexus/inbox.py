"""The owner's inbox (decision D11, design §8.12): one set of operations for every surface.

The local console and desktop reach it through ``hub_call mail_local``; the
gateway's own web inbox and PWA through ``/api/inbox/*``. Both call
:meth:`InboxService.call`, which acts as ``me`` (the owner). Viewing another
address's mailbox is read-only: nothing is marked read on its behalf, and only
``me``'s own threads can be archived or deleted (``archive``, ``delete``,
``clear_archive``; design §8.12 "归档与删除").
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .federation import RoutingError
from .mailbox import ANSWER_VIA, FOLDERS, ME

if TYPE_CHECKING:
    from .gateway import Gateway

OPS = ("summary", "threads", "thread", "send", "answer", "asks", "ask", "addresses", "set_address", "conversation",
       "archive", "delete", "clear_archive", "settings")


class InboxService:
    def __init__(self, gateway: "Gateway"):
        self.gateway = gateway
        self.mailbox = gateway.mailbox

    def _viewer(self, args: dict) -> str:
        viewer = args.get("viewer") or ME
        if not isinstance(viewer, str) or (viewer != ME and self.mailbox.address_row(viewer) is None):
            raise RoutingError(f"unknown address {viewer!r}")
        return viewer

    async def call(self, op: Any, args: Any, *, via: str = "inbox") -> dict:
        if op not in OPS:
            raise RoutingError(f"unsupported inbox op {op!r}")
        args = args if isinstance(args, dict) else {}
        mailbox = self.mailbox
        if op == "summary":
            return {"unread": mailbox.unread_count(ME), "open_asks": len(mailbox.asks(state="open"))}
        if op == "threads":
            viewer = self._viewer(args)
            folder = args.get("folder") or "inbox"
            if folder not in FOLDERS:
                raise RoutingError(f"folder must be one of {', '.join(FOLDERS)}")
            try:
                limit = max(1, min(int(args.get("limit") or 50), 200))
            except (TypeError, ValueError):
                limit = 50
            result = {"viewer": viewer, "viewer_display": mailbox.display(viewer), "folder": folder,
                      "threads": mailbox.threads(viewer, limit=limit, folder=folder),
                      "open_asks": mailbox.asks(state="open"), "unread": mailbox.unread_count(viewer)}
            if viewer == ME:
                # present only for the owner: the page shows 归档/删除 when the gateway has them
                result["archive"] = {"count": mailbox.archived_count(), "auto_archive": mailbox.auto_archive(),
                                     "as_of": mailbox.clock()}   # 清空已归档 sends it back
            return result
        if op in ("archive", "delete", "clear_archive") and args.get("viewer") not in (None, "", ME):
            raise RoutingError("only me's own mail can be archived or deleted (other mailboxes are read-only)")
        if op == "archive":
            return mailbox.archive_thread(args.get("thread_id"), archived=args.get("archived", True) is not False,
                                          upto=args.get("upto"))
        if op == "delete":
            return mailbox.delete_thread(args.get("thread_id"), upto=args.get("upto"))
        if op == "clear_archive":
            return mailbox.clear_archive(args.get("as_of"))
        if op == "settings":
            if "auto_archive" in args:
                mailbox.set_auto_archive(args.get("auto_archive"))
            return {"auto_archive": mailbox.auto_archive()}
        if op == "conversation":
            # me <-> one address, mail and asks in time order: the agent chat's timeline (docs/agent-chat.md §10)
            try:
                limit = int(args.get("limit") or 200)
            except (TypeError, ValueError):
                limit = 200
            return mailbox.conversation(args.get("address"), limit=limit,
                                        mark_read=args.get("mark_read") in (True, "1", "true"))
        if op == "thread":
            viewer = self._viewer(args)
            thread_id = args.get("thread_id")
            if not isinstance(thread_id, str) or not thread_id:
                raise RoutingError("thread_id is required")
            view = mailbox.thread(viewer, thread_id, mark_read=viewer == ME and args.get("mark_read", True) is not False)
            if viewer == ME and isinstance(view, dict) and view.get("messages"):
                # what a reply to the thread's last message does (the reply box says it): answers this question
                ask = self.reply_target(view["messages"][-1].get("id"))
                view["reply_ask"] = None if ask is None else {
                    "ask_id": ask["ask_id"], "question": ask["question"], "options": ask["options"],
                    "free_text": bool(ask["allow_other"] or not ask["options"])}
            return view
        if op == "send":
            ask = self.reply_ask(args)
            if ask is not None:
                # A reply to an agent's open question IS its answer (§8.12): the ask closes, and the asker gets
                # it as kind=answer -- which wakes it, or reaches its blocked ask_user / its Agent Chat turn.
                answer_via = args.get("via") if args.get("via") in ANSWER_VIA else via if via in ANSWER_VIA else "inbox"
                result = await self.gateway.answer_ask(ask["ask_id"], via=answer_via, **ask["answer"])
                if not result.get("already"):
                    return {**result, "answered_ask": ask["ask_id"]}
            return self.send(args)
        if op == "answer":
            if via not in ANSWER_VIA:
                via = "inbox"
            ask_id = args.get("ask_id")
            if not isinstance(ask_id, str):
                raise RoutingError("ask_id is required")
            return await self.gateway.answer_ask(ask_id, choice=args.get("choice"), text=args.get("text"),
                                                 choices=args.get("choices"), via=args.get("via") or via)
        if op == "asks":
            if args.get("group") == "from":
                # the agent chat's 待回答 badges (docs/agent-chat.md §3): every open ask counted per asker; the
                # chat polls this while it is shown, so the owner is at the console (Mailbox.owner_at_console)
                mailbox.owner_polled()
                return {"counts": mailbox.ask_counts()}
            state = args.get("state", "open")
            return {"asks": mailbox.asks(state=state if state in ("open", "answered", "expired", "cancelled") else None)}
        if op == "ask":
            return mailbox.ask_get(str(args.get("ask_id") or ""))
        if op == "addresses":
            return {"addresses": mailbox.addresses(include_ended=bool(args.get("include_ended")))}
        address = args.get("address")
        fields = args.get("fields")
        if not isinstance(address, str) or not isinstance(fields, dict):
            raise RoutingError("set_address needs address and fields")
        return {"address": mailbox.set_address(address, fields)}

    def reply_target(self, reply_to: Any) -> dict | None:
        """The open question a reply to ``reply_to`` answers (:meth:`reply_ask`), or None: the asker is the other
        side of that message, and it has exactly one open question in the thread (or ``reply_to`` is the question
        itself). The thread view shows it (``reply_ask``), so the reply box says what a reply does."""
        if not isinstance(reply_to, str) or not reply_to:
            return None
        with self.mailbox.store._lock:
            db = self.mailbox._db()
            parent = db.execute("SELECT thread_id, from_addr FROM messages WHERE id = ?", (reply_to,)).fetchone()
            if parent is None:
                return None
            if parent["from_addr"] == ME:
                recipients = [row["to_addr"] for row in db.execute(
                    "SELECT to_addr FROM deliveries WHERE message_id = ?", (reply_to,))]
                asker = recipients[0] if len(recipients) == 1 else None
            else:
                asker = parent["from_addr"]
        if asker is None:
            return None
        open_asks = [ask for ask in self.mailbox.asks(state="open", thread_id=parent["thread_id"])
                     if ask["from_address"] == asker]
        direct = [ask for ask in open_asks if ask["message_id"] == reply_to]
        if direct:
            open_asks = direct
        return open_asks[0] if len(open_asks) == 1 else None

    def reply_ask(self, args: dict) -> dict | None:
        """The open question a reply answers, as ``{ask_id, answer: {choice} | {text}}``, or None (send it as mail):
        a reply (``reply_to``, no other recipients, not a task) whose :meth:`reply_target` is a question. A body
        that is one of the options is that choice; free text only where the question takes it."""
        body = args.get("body")
        if args.get("to") or args.get("kind") == "task" or not isinstance(body, str) or not body.strip():
            return None
        ask = self.reply_target(args.get("reply_to"))
        if ask is None:
            return None
        text = body.strip()
        if ask["options"] and text in ask["options"] and ask["kind"] == "single":
            return {"ask_id": ask["ask_id"], "answer": {"choice": text}}
        if ask["options"] and text in ask["options"] and ask["kind"] == "multi":
            return {"ask_id": ask["ask_id"], "answer": {"choices": [text]}}
        if ask["allow_other"] or not ask["options"]:
            return {"ask_id": ask["ask_id"], "answer": {"text": text}}
        return None

    def send(self, args: dict) -> dict:
        """Mail as ``me``: a reply (reply_to, recipients default to the other side) or a new message."""
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            raise RoutingError("body is required")
        to = args.get("to")
        reply_to = args.get("reply_to") or None
        if not to and reply_to:
            with self.mailbox.store._lock:
                parent = self.mailbox._db().execute("SELECT from_addr, to_expr FROM messages WHERE id = ?",
                                                    (reply_to,)).fetchone()
                if parent is None:
                    raise RoutingError(f"unknown reply_to message {reply_to!r}")
                if parent["from_addr"] == ME:
                    to = [row["to_addr"] for row in self.mailbox._db().execute(
                        "SELECT to_addr FROM deliveries WHERE message_id = ?", (reply_to,))]
                else:
                    to = parent["from_addr"]
        if not to:
            raise RoutingError("to is required for a new message")
        result = self.mailbox.send(ME, to, body, subject=str(args.get("subject") or ""),
                                   thread_id=args.get("thread_id") or None, reply_to=reply_to,
                                   kind=args.get("kind") if args.get("kind") in ("message", "task") else "message",
                                   priority="urgent" if args.get("priority") == "urgent" else "normal")
        self.gateway.mail_sent(result)
        return result

