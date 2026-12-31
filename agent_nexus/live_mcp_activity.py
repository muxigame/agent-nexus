"""Owner-only transient, accepted MCP activity."""
import asyncio
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from collections import deque
from secrets import token_urlsafe
from threading import RLock
from time import monotonic
from uuid import uuid4
import re

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult

from .live_exec_queue import ExecObservationQueue
from .live_texts import INPUT, OUTPUT, TITLE, answer, brief

_GROUP = "mcp_activity_group"
_SILENT = frozenset({"exec_tail", "exec_list", "fxjob_wait", "fxjob_status", "mail_poll",
                     "health", "ping", "workspace_status", "session_probe", "mcpdetail", "mcplist",
                    "curr_time", "watch_list", "watch_event", "watch_events", "companion_routes", "control_status"})
_FILES = frozenset({"file_read", "read_file", "file_write", "write_file", "file_edit", "edit_file", "file_list",
                   "list_files", "file_grep", "file_glob", "file_copy", "file_move", "file_stat", "apply_patch", "patch_file", "view_image", "view_audio"})
_JOBS = frozenset({"exec_wait", "exec_kill"})
_KNOWN = _FILES | _JOBS | {"exec_command", "write_stdin", "use_device", "set_workspace", "system_info", "search",
                           "device_list", "notify", "ask_user", "mail_send", "mail_read", "device_info", "update_plan",
                          "request_user_input", "request_user_input_async", "watch_create", "watch_cancel",
                          "start_control", "stop_control", "list_screens", "screenshot", "vision",
                          "read_ui", "element", "mouse", "keyboard", "agent_sessions"}
CURRENT = ContextVar("gateway_mcp_observation", default=None)
#: characters of inputs and outputs kept for all calls together; the oldest calls lose theirs first
KEPT = 8_000_000

def display_tool(tool, registered=False):
    """The name of a tool that exists; what a caller merely wrote there is not repeated."""
    return tool[:120] if isinstance(tool, str) and (registered or tool in _KNOWN) else "MCP tool"

def stable_transport(ctx, enabled):
    if enabled:
        with suppress(AttributeError, RuntimeError, TypeError):
            req = ctx.request_context
            sid = req.session._connection.session_id
            if (req.protocol_version < "2026-07-28" and isinstance(sid, str)
                    and re.fullmatch("[0-9a-f]{32}", sid)
                    and req.request.headers.get("mcp-session-id") == sid):
                return sid
    return None

@dataclass
class Attempt:
    activity: object
    actor: str
    grant: str
    transport: str | None
    started: float
    ticket: str | None = None
    routed: bool = False
    execution: bool = False
    reported: bool = False
    intent: str | None = None

    def route(self, peer, tool, args, handle, *, registered=False, execution=False):
        if self.routed:
            return
        self.routed = True
        if tool in _SILENT:
            return
        self.execution = execution and (tool == "exec_command" or tool in _JOBS)
        label = display_tool(tool, registered)
        cmd = str(args.get("cmd"))[:TITLE] if self.execution and tool == "exec_command" else label
        sid = args.get("session_id") if self.execution and tool in _JOBS else None
        if type(sid) is not int or sid <= 0:
            sid = None
        ticket = token_urlsafe(10)
        binding = self.transport, handle if isinstance(handle, str) and len(handle) <= 200 else None
        if self.activity.events.push(("start", ticket, self.actor, peer, binding, label, self.grant,
                                      (cmd, sid, self.execution, self.intent, brief(args, INPUT)), self.started)):
            self.ticket = ticket

    def sent(self):
        if self.ticket:
            self.activity.events.sent(self.ticket)

    def finish(self, result, *, final=True, confirmed=False):
        if not self.ticket or self.reported:
            return
        if final:
            self.reported = True
            text = answer(result)
            if text:
                self.activity.events.push(("answer", self.ticket, text))
        if self.execution:
            self.activity.events.finish(self.ticket, result, final=final)
            return
        body = result.get("structuredContent") if isinstance(result, dict) else None
        state = "unconfirmed"
        if isinstance(result, dict) and confirmed and type(result.get("isError")) is bool:
            failed = result["isError"] or isinstance(body, dict) and body.get("status") == "error"
            state = "tool_failed" if failed else "tool_succeeded"
        self.activity.events.push(("finish", self.ticket, state, None, None, final, self.activity.clock()))

async def gateway_report(gateway, description, handle=None):
    from .display_intent import visible_intent
    attempt = CURRENT.get()
    if attempt:
        attempt.routed = True  # a refused report must not appear as a successful generic tool
    if attempt is None or attempt.activity.gateway is not gateway or not attempt.activity.allow_display_intent:
        return {"status":"unavailable"}
    text = visible_intent(description)
    if text is None:
        return {"status":"invalid_description"}
    peer = None
    if handle is not None:
        if not isinstance(handle, str) or not 0 < len(handle) <= 200:
            return {"status":"workspace_unavailable"}
        record = await asyncio.to_thread(attempt.activity._handle, attempt.actor, handle)
        if not record:
            return {"status":"workspace_unavailable"}
        peer = attempt.activity._online(record["agent_id"])
        if peer is None:
            return {"status":"workspace_unavailable"}
    ticket = token_urlsafe(10)
    queued = attempt.activity.events.push(("start", ticket, attempt.actor, peer, (attempt.transport,handle),
                                            "report_progress", attempt.grant, (text,None,False,text),
                                            attempt.started))
    return {"status":"accepted" if queued else "busy"}


def note_intent(value):
    attempt = CURRENT.get()
    if attempt and attempt.activity.allow_display_intent:
        from .display_intent import visible_intent
        attempt.intent = visible_intent(value)


def note_route(peer, tool, args, handle, *, registered=False, execution=False):
    attempt = CURRENT.get()
    if attempt:
        with suppress(Exception):
            attempt.route(peer, tool, args, handle, registered=registered, execution=execution)
    return attempt

def selected_meta(meta, client, explicit, previous):
    attempt = CURRENT.get()
    if attempt is None or attempt.actor != client:
        return meta
    old = (previous.get("meta") or {}).get(_GROUP) if explicit and previous and previous.get("client_id") == client else None
    return {**(meta or {}), _GROUP: old if isinstance(old, str) and re.fullmatch("[0-9a-f]{32}", old) else uuid4().hex}

class MCPActivityMiddleware(Middleware):
    def __init__(self, activity, auth_context, stateful):
        self.activity, self.auth_context, self.stateful = activity, auth_context, stateful

    async def on_call_tool(self, context, call_next):
        attempt = None
        with suppress(Exception):
            actor, grant = self.auth_context(get_access_token(),context.fastmcp_context)
            if actor and grant:
                sid = stable_transport(context.fastmcp_context, self.stateful)
                attempt = Attempt(self.activity, actor, grant, sid, self.activity.clock())
        if not attempt:
            return await call_next(context)
        slot = CURRENT.set(attempt)
        try:
            result = await call_next(context)
            if isinstance(result, ToolResult):
                with suppress(Exception):
                    if not attempt.routed:
                        message = context.message
                        if result.is_error and message.name not in _KNOWN:
                            return result
                        args = message.arguments or {}
                        attempt.route(None, message.name, args, args.get("workspace_id"), registered=True)
                    if not attempt.execution and attempt.ticket:
                        attempt.finish({"isError": bool(result.is_error), "structuredContent": result.structured_content,
                                        "content": result.content}, confirmed=True)
            return result
        except (Exception, asyncio.CancelledError):
            with suppress(Exception):
                attempt.finish(None)
            raise
        finally:
            CURRENT.reset(slot)

@dataclass
class Event:
    ident: str
    seq: int
    grant: str
    handle: str | None
    peer: object | None
    tool: str
    execution: bool
    summary: str
    start: float
    until: float
    state: str = "request_pending"
    finished: float | None = None
    sid: int | None = None
    code: int | None = None
    intent: str | None = None
    args: dict | None = None
    output: str = ""

    @property
    def device(self):
        return self.peer.agent_id if self.peer else None

    @property
    def size(self):
        return len(self.output) + (sum(len(x) if isinstance(x, str) else 100 for x in self.args.values()) if self.args else 0)

@dataclass
class Connection:
    ident: str
    events: deque
    report: Event | None = None


class MCPActivity:
    enabled = True

    def __init__(self, gateway, valid_grant, *, clock=monotonic, allow_display_intent=False):
        self.gateway = gateway
        self.valid_grant = valid_grant
        self.clock = clock
        self.allow_display_intent = allow_display_intent
        self.transport_live = lambda sid: True
        self.lock = RLock()
        self.runs = {}
        self.events = ExecObservationQueue(self)

    def _handle(self, actor, handle):
        row = self.gateway.store.handle_record(handle) if handle else None
        return row if row and row["client_id"] == actor and row["expires_at"] > self.gateway.store.clock() else None

    def _history_handle(self, actor, handle, peer):
        row = self._handle(actor, handle)
        if row or not handle or peer is None:
            return row
        writes = getattr(self.gateway, "_workspace_writes", None)
        return writes.historical_activity(handle, actor, peer) if writes else None

    def _purge(self, now):
        for key, row in list(self.runs.items()):
            for item in row.events:
                if item.finished is None and item.until <= now:
                    item.state, item.finished, item.until = "unconfirmed", item.until, item.until + 45
            # A report can keep an otherwise idle connection alive only for its
            # own normal duration. While other calls are active it stays pinned,
            # even after it has aged out of the normal 40-entry history.
            report_active = row.report is not None and row.report.until > now
            if not any(x.until > now for x in row.events) and not report_active:
                del self.runs[key]

    def begin_prepared(self, actor, peer, binding, tool, grant, value, *, observed_at):
        transport, handle = binding
        summary, sid, execution, intent, args = (*value, None, None)[:5]
        if not self.valid_grant(actor, grant):
            return None
        now = self.clock()
        target = peer.agent_id if peer is not None else None
        row = self._handle(actor, handle) if tool == "report_progress" else self._history_handle(actor, handle, peer)
        if tool == "report_progress" and handle is not None and (
                not row or not peer or row["agent_id"] != target or self._online(target) is not peer):
            return None
        group = (row.get("meta") or {}).get(_GROUP) if row and (target is None or row["agent_id"] == target) else None
        if not isinstance(group, str) or not re.fullmatch("[0-9a-f]{32}", group):
            group, handle = None, None
        if transport:
            source, identity, handle = "mcp-session", transport, None
        elif group:
            source, identity = "workspace-context", group
        else:
            source, identity = "unlinked-mcp-call", token_urlsafe(12)
        with self.lock:
            self._purge(now)
            key = actor, source, identity
            run = self.runs.get(key)
            if execution and tool in _JOBS:
                matches = [x for x in run.events if x.peer is peer and x.sid == sid and sid and x.grant == grant
                           and x.finished is None] if run else []
                if len(matches) == 1:
                    return key, matches[0].ident, tool, grant
                # Stateles calls without a trusted association are distinct.
                # An unmatched explicit kill is an observed tool, not a claimed job exit.
                if tool != "exec_kill":
                    return None
            if run is None:
                if len(self.runs) >= 128:
                    return None
                run = self.runs[key] = Connection(token_urlsafe(12), deque(maxlen=40))
            seq = run.events[0].seq + 1 if run.events else 1
            item = Event(token_urlsafe(10), seq, grant, handle, peer, tool, execution, summary, observed_at, observed_at + 300, intent=intent, args=args)
            run.events.appendleft(item)
            self._trim()
            if tool == "report_progress":
                item.state, item.finished, item.until = "reported", observed_at, observed_at + 45
                run.report = item
                return None  # no running command or async receipt to track
            route = "unmatched-kill" if execution and tool in _JOBS else "exec_command" if execution else "tool"
            return key, item.ident, route, grant

    def _find(self, marker, observed_at=None):
        key, ident, _, grant = marker
        run = self.runs.get(key)
        if not run or not self.valid_grant(key[0], grant):
            return None
        moment = self.clock() if observed_at is None else observed_at
        return next((x for x in run.events if x.ident == ident and x.grant == grant and x.until > moment), None)

    def sent(self, marker):
        with self.lock:
            item = self._find(marker)
            if item and item.state == "request_pending":
                item.state = "gateway_sent"

    def answered(self, marker, text):
        """What a call answered; a command's later answers (``exec_wait``) go on where the last one ended."""
        with self.lock:
            item = self._find(marker)
            if item is not None:
                item.output += text
                if len(item.output) > 2 * OUTPUT:
                    item.output = "…（前面的输出没有保留）\n" + item.output[-OUTPUT:]
                self._trim()

    def _trim(self):
        held = [x for run in self.runs.values() for x in run.events if x.args or x.output]
        total = sum(x.size for x in held)
        for x in sorted(held, key=lambda x: x.start) if total > KEPT else ():
            total -= x.size
            x.args, x.output = None, ""
            if total <= KEPT:
                break

    def finish_prepared(self, marker, state, code, session, *, observed_at):
        with self.lock:
            item = self._find(marker, observed_at)
            if item is None or item.finished is not None:
                return
            if marker[2] == "exec_kill":
                state = "device_terminated" if state == "device_exit" else "unconfirmed"
            elif marker[2] == "unmatched-kill":
                state, code = ("tool_succeeded" if state == "device_exit" else "unconfirmed"), None
            item.state = state
            if state == "device_running":
                item.sid, item.until = session, observed_at + 300
            else:
                item.finished, item.code, item.until = observed_at, code, observed_at + 45

    def _online(self, device):
        peer = self.gateway.hub.peers.get(device)
        return None if not peer or peer._closed or peer.locked else peer

    def owner_payload(self, device=None):
        now = self.clock()
        with self.lock:
            self._purge(now)
            rows, grants, handles, labels = [], {}, {}, {}
            def granted(actor, g):
                if (actor, g) not in grants:
                    grants[actor, g] = self.valid_grant(actor, g)
                return grants[actor, g]
            def visible_handle(actor, handle, peer):
                if handle is None:
                    return True
                key = (actor, handle, id(peer))
                if key not in handles:
                    handles[key] = bool(self._history_handle(actor, handle, peer))
                return handles[key]
            for key, run in list(self.runs.items()):
                actor, source, ident = key
                if source == "mcp-session" and not self.transport_live(ident):
                    del self.runs[key]
                    continue
                usable = [x for x in run.events if granted(actor, x.grant) and visible_handle(actor, x.handle, x.peer)]
                report = run.report
                if report and (not granted(actor, report.grant) or not visible_handle(actor, report.handle, report.peer)):
                    run.report = report = None
                if report and report not in usable:
                    usable.append(report)
                if not any(x.until > now for x in usable):
                    del self.runs[key]
                    continue
                chosen = [x for x in usable if device is None or x.device == device]
                if not chosen:
                    continue
                def project(x):
                    state = x.state
                    if x.finished is None and (x.until <= now or x.peer and self._online(x.device) is not x.peer):
                        state = "unconfirmed"
                    kind = "report" if x.tool == "report_progress" else "file" if x.tool in _FILES else "exec" if x.execution else "tool"
                    event = {"id": x.ident, "seq": x.seq, "summary": x.summary, "state":state, "tool_name":x.tool,
                             "kind":kind,"target_device_id":x.device,"age_ms":max(0,int((now-x.start)*1000))}
                    if x.intent is not None:
                        event["intent"] = x.intent
                    if x.args is not None or x.output:
                        # "detail": there is more to fetch by its id; another number: it answered since
                        event["input"], event["detail"] = brief(x.args or {}), 1 + len(x.output)
                    label_for = getattr(getattr(self.gateway, "devices", None), "display_name", None)
                    if x.device and label_for:
                        if x.device not in labels:
                            labels[x.device] = label_for(x.device)
                        event["target_device_label"] = labels[x.device]
                    if x.finished is not None:
                        event["completed_age_ms"] = max(0,int((now-x.finished)*1000))
                        if state not in {"unconfirmed", "reported"}:
                            event["duration_ms"] = max(0,int((x.finished-x.start)*1000))
                    if x.code is not None:
                        event["exit_code"] = x.code
                    return event
                history = [project(x) for x in chosen]
                visible_report = project(report) if report and report in chosen else None
                rows.append({"id":run.ident,"state":"active","source":source,"device_id":device,
                             "task_label":{"mcp-session":"MCP connection","workspace-context":"Workspace connection",
                                           "unlinked-mcp-call":"Unlinked MCP call"}[source],
                             "device_ids":sorted({x.device for x in usable if x.device}),
                             "commands":history[:1],"history":history,
                             **({"report":visible_report} if visible_report else {})})
            availability = "ready" if device is None or self._online(device) else "offline"
            remote = getattr(getattr(self.gateway, "devices", None), "remote_sessions", None)
            return {"enabled":True,"availability":availability,"sessions":rows,
                    "remote":remote(device) if remote else []}

    def detail(self, ident, device=None):
        """One call's input and output, for a reader who was given its id by :meth:`owner_payload`."""
        with self.lock:
            for (actor, *_), run in self.runs.items():
                for x in run.events:
                    if (x.ident == ident and (device is None or x.device == device) and (x.args is not None or x.output)
                            and self.valid_grant(actor, x.grant)
                            and (x.handle is None or self._history_handle(actor, x.handle, x.peer))):
                        return {"id": ident, "input": x.args or {}, "output": x.output}
        return None
