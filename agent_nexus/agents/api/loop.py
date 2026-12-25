"""The agent loop of an API model (docs/agent-chat.md §16.4), as a runner adapter without a process.

:class:`ApiAdapter` is what :func:`agents.adapters.make` returns for adapter ``api``. The runner attaches it to its
run (:meth:`ApiAdapter.attach`) and, instead of spawning a CLI, calls :meth:`begin_turn`, which starts an asyncio
task on the runner's loop. One turn:

1. the user message goes into the conversation (and the session file, :mod:`.store`);
2. the provider is asked, streaming (:func:`.protocols.stream_turn`); text / thinking deltas become ``message`` /
   ``thinking`` events as they arrive;
3. each tool call becomes a ``tool`` event; in the modes that need it (:func:`.tools.needs_approval`) it waits for
   an approval card through the runner's own mechanism (:meth:`Runs.approval_request`: the same ``approval``
   events, ``agent_run_answer``, "always allow" scope and 10-minute timeout as the CLIs), runs locally
   (:class:`.tools.Toolbox`) and its result goes back to the model;
4. repeat until the model calls no tool (at most :data:`MAX_STEPS` requests), then a ``usage`` event (§16.3) and
   ``status done``.

Errors (§16.4): 401/403 say the key is wrong; 429 is shown and retried once after ``retry-after``; network errors
name the provider's host. :meth:`stop` cancels the task (a running command is killed); the tool calls of the
step that already ran keep their results and the rest are answered "stopped", so the next turn's history is
valid (and :func:`.store.repair` runs over it at the start of every turn as a backstop).

Every step's finished text and thinking are also emitted whole (non-delta, the same ``id`` as its deltas), so a
console that re-attaches after the run's event buffer dropped the oldest deltas still shows the full reply.
Tool-call ids are made unique in the session (a provider that numbers its calls per request, or gives none).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import ntpath
import os
import time
import uuid
from collections.abc import Callable
from typing import Any

from ...display_intent import MARKER, visible_intent
from .. import sessions as cli_sessions
from ..adapters import DIFF_MAX, Adapter, AdapterOptions, _small, tool_title, trunc
from ..registry import AgentDef
from . import models as model_table
from . import protocols, tools
from .protocols import ApiError, TurnResult
from .store import SessionStore, new_id, repair

log = logging.getLogger(__name__)

MAX_STEPS = 50
RETRY_AFTER_DEFAULT_S = 5.0
RETRY_AFTER_MAX_S = 60.0
TOOL_OUTPUT_MAX = 8000  # in the chat event; the model gets up to tools.OUTPUT_MAX
ASK_WAIT_S = 600.0  # ask_user waits this long for the owner's answer, like an approval card
ASK_POLL_S = 3.0
STOPPED = "（用户停止了这一轮，没有执行）"
MCP_RETRY_S = 30.0  # a run whose 本机 MCP listing failed or was degraded lists again after this


class ApiAdapter(Adapter):
    name = "api"
    persistent = False
    in_band_stop = True
    #: driven in-process by the runner: no argv, no process
    in_process = True

    def __init__(self, d: AgentDef, opts: AdapterOptions):
        super().__init__(d, opts)
        self._prefix_pending = False  # the system prompt goes into the protocol's system field
        spec = opts.extra.get("api") if isinstance(opts.extra.get("api"), dict) else {}
        self._managed_turn = spec.get("managed_turn")
        self.restricted = spec.get("restricted") is True
        self._peer_permit = spec.get("peer_permit")
        self.provider: dict = spec.get("provider") or {}
        self.model: dict = spec.get("model") or {}
        self._key: Callable[[], str | None] = spec.get("key") or (lambda: None)
        self.store: SessionStore | None = spec.get("store")
        self._client_factory: Callable[[], Any] = spec.get("client") or protocols.client
        self.retry_cap_s: float = float(spec.get("retry_cap_s") or RETRY_AFTER_MAX_S)
        self.max_steps: int = int(spec.get("max_steps") or MAX_STEPS)
        self.storage_roots = tuple(spec.get("storage_roots") or ())
        self.storage_deny = tuple(spec.get("storage_deny") or ())
        self.deny: list[str] = list(spec.get("deny") or [])
        #: the run's gateway handle (its mailbox address) and ``hub_call``: ask_user / mail_send
        self.handle: str = str(spec.get("handle") or "")
        self._gateway: Callable[[str, dict], Any] | None = spec.get("gateway") if self.handle else None
        #: the 本机 MCP (docs/design.md "本机 MCP"): the gateway's tools, this run's workspace handle filled in
        self.mcp_url: str = str(spec.get("mcp_url") or "") if self.handle else ""
        self.mode: str = str(spec.get("mode") or "direct")
        self._mcp_client_factory: Callable[[str], Any] | None = spec.get("mcp_client")
        self._mcp_specs: list[dict] | None = None  # offered specs (None: not loaded yet, or not usable yet)
        self._mcp_retry_at = 0.0  # a failed or degraded listing is tried again from this time on
        self._mcp_warned = False
        self._mcp_open: Any = None  # one MCP client session for the whole run (opened on first use)
        self._mcp_tools: dict[str, dict] = {}  # offered name -> {name, read_only, workspace}
        self.ask_wait_s: float = float(spec.get("ask_wait_s") or ASK_WAIT_S)
        self.ask_poll_s: float = float(spec.get("ask_poll_s") or ASK_POLL_S)
        self._uid = uuid.uuid4().hex[:6]  # event ids of this run never collide with a resumed session's
        self.session_id = opts.resume_id or new_id()
        self._history: list[dict] | None = None
        self._task: asyncio.Task | None = None
        self._stopping_task: asyncio.Task | None = None
        self._runs = None
        self._run = None
        self._toolbox: tools.Toolbox | None = None
        self.last_used: int | None = None
        self._last_usage: dict | None = None

    # -- wiring
    def attach(self, runs: Any, run: Any) -> None:
        self._runs, self._run = runs, run
        if not self.restricted:
            self._toolbox = tools.Toolbox(run.workdir, run.tmpdir, env=run.env, run_as=run.run_as, deny=self.deny,
                                          storage_roots=self.storage_roots, storage_deny=self.storage_deny)

    def argv(self, prompt: str | None = None) -> list[str]:  # never spawned
        return []

    def _emit(self, events: list[dict]) -> None:
        if self._runs is not None and self._run is not None and not self._run.closed:
            self._runs._push_all(self._run, events)

    def _save(self, *, events: list[dict] = (), messages: list[dict] = ()) -> None:
        if self.store is None:
            return
        records = [{"type": "event", "event": {**e, "t": e.get("t") or round(time.time(), 3)}} for e in events] + \
                  [{"type": "msg", "msg": m} for m in messages]
        try:
            self.store.append(self.session_id, records, meta={
                "kind": self.d.kind, "label": self.d.label, "provider": self.provider.get("id"),
                "model": self.model.get("id"), "cwd": self.opts.workdir})
        except (OSError, LookupError) as exc:
            log.warning("agents: could not save API session %s: %s", self.session_id, exc)

    def _load(self) -> list[dict]:
        if self._history is None:
            self._history = []
            if self.opts.resume_id and self.store is not None:
                try:
                    _meta, self._history = self.store.load(self.opts.resume_id)
                except (LookupError, OSError):
                    self._history = []
        return self._history

    # -- turns
    def begin_turn(self, prompt: str) -> list[dict]:
        self.turn_active, self.stopping = True, False
        self.turns += 1
        previous, self._stopping_task = self._stopping_task, None
        self._task = asyncio.get_running_loop().create_task(self._turn(prompt, self.turns, previous))
        return [{"type": "status", "state": "running", "session_id": self.session_id}]

    def stop(self) -> list[dict]:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            self._stopping_task = task  # the next turn waits until it has tidied the history up
        was = self.turn_active
        self.turn_active = self.stopping = False
        return [{"type": "status", "state": "stopped", "session_id": self.session_id}] if was else []

    def shutdown(self) -> None:
        """The run closed: end the turn without telling anybody."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
        self.turn_active = False
        if self._mcp_open is not None:
            with contextlib.suppress(RuntimeError):  # no running loop: the process is going away anyway
                asyncio.get_running_loop().create_task(self._mcp_drop())

    def exited(self, code: int | None, stderr_tail: str) -> list[dict]:
        return []

    def _limit(self) -> int | None:
        return self.model.get("context_window") or model_table.context_window(self.model.get("id"))

    def _offered(self) -> list[dict]:
        if self.model.get("tools") is False:
            return []
        mcp = self._mcp_specs or []
        if self.storage_roots:
            return [tool for tool in tools.specs(self.opts.permission, gateway=self._gateway is not None)
                    if tool.get("name") in {"read_file", "list_dir", "write_file", "edit_file"}]
        if self.restricted:
            return list(mcp)
        if mcp:
            if self.mode == "gateway":  # the target is another device: only the gateway's tools act on it
                return list(mcp)
            return tools.specs(self.opts.permission, gateway=False) + list(mcp)
        return tools.specs(self.opts.permission, gateway=self._gateway is not None)

    def _mcp_client(self):
        if self._mcp_client_factory is not None:
            return self._mcp_client_factory(self.mcp_url)
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport
        return Client(StreamableHttpTransport(self.mcp_url), timeout=900)

    async def _mcp_session(self) -> Any:
        """The run's MCP client session, opened once (initialize + initialized), reopened when it dropped."""
        client = self._mcp_open
        if client is not None:
            connected = getattr(client, "is_connected", None)
            if callable(connected) and not connected():
                await self._mcp_drop()
                client = None
        if client is None:
            client = self._mcp_client()
            await client.__aenter__()
            self._mcp_open = client
        return client

    async def _mcp_drop(self) -> None:
        client, self._mcp_open = self._mcp_open, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.__aexit__(None, None, None)

    async def _load_mcp(self) -> None:
        """List the 本机 MCP's tools: ``workspace_id`` is hidden (the run's handle is filled in), the legacy names
        are dropped, a name that clashes with a local tool gets ``nx_`` in front. A listing that failed, or that
        offers only ``nexus_status`` (the 本机 MCP is not ready: the gateway reconnecting, locked...), is not kept:
        the run goes on with its own tools and tries again after :data:`MCP_RETRY_S`."""
        if self._mcp_specs is not None or not self.mcp_url or self.model.get("tools") is False:
            return
        if time.monotonic() < self._mcp_retry_at:
            return
        listed = None
        error: Exception | None = None
        for _attempt in range(2):  # listing is idempotent: one reconnect
            try:
                client = await self._mcp_session()
                listed = await client.list_tools()
                break
            except Exception as exc:  # noqa: BLE001 - the chat goes on with its own tools
                error = exc
                await self._mcp_drop()
        if listed is None or not [t for t in listed if getattr(t, "name", "") not in ("", "nexus_status")]:
            self._mcp_retry_at = time.monotonic() + MCP_RETRY_S
            if not self._mcp_warned:
                self._mcp_warned = True
                why = "发起端授权目录暂不可用" if self.restricted else (
                    f"没能连接 Agent Nexus 本机 MCP（{error}）" if listed is None else "Agent Nexus 本机 MCP 暂时不可用")
                log.info("agents: the 本机 MCP is unavailable for an API run (%s)", error or "degraded")
                note = f"{why}，暂不使用文件工具" if self.restricted else f"{why}，先只用本地工具，稍后自动重试"
                self._emit([{"type": "error", "level": "warn", "text": note}])
            return
        specs: list[dict] = []
        local = {spec["name"] for spec in tools.SPECS}
        for tool in listed:
            name = getattr(tool, "name", "")
            if not name or name in ("workspace_list", "set_workspace", "nexus_status"):
                continue
            if self.restricted and name not in ("file_read", "file_list", "file_write"):
                continue
            schema = dict(getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
                          or {"type": "object", "properties": {}})
            props = dict(schema.get("properties") or {})
            workspace = "workspace_id" in props
            props.pop("workspace_id", None)
            schema["properties"] = props
            if isinstance(schema.get("required"), list):
                schema["required"] = [r for r in schema["required"] if r != "workspace_id"]
            annotations = getattr(tool, "annotations", None)
            read_only = bool(getattr(annotations, "read_only_hint", None) if hasattr(annotations, "read_only_hint")
                             else getattr(annotations, "readOnlyHint", False)) if annotations is not None else False
            if self.opts.permission == "readonly" and not read_only and name != "ask_user":
                continue
            offered = f"nx_{name}" if name in local else name
            meta = getattr(tool, "meta", None)
            self._mcp_tools[offered] = {"name": name, "read_only": read_only, "workspace": workspace,
                                        "display_intent": isinstance(meta,dict) and meta.get(MARKER) is True
                                                          and "intent" in props}
            specs.append({"name": offered, "description": str(getattr(tool, "description", "") or "")[:2000],
                          "parameters": schema})
        self._mcp_specs = specs

    async def _mcp_call(self, entry: dict, args: dict) -> tools.Outcome:
        arguments = dict(args)
        if entry["workspace"]:
            arguments["workspace_id"] = self.handle
        try:
            client = await self._mcp_session()
        except Exception as exc:  # noqa: BLE001 - could not even connect: nothing was called
            await self._mcp_drop()
            return tools.Outcome(f"调用 {entry['name']} 失败：{exc}", error=True)
        try:
            result = await client.call_tool_mcp(entry["name"], arguments)
        except Exception as exc:  # noqa: BLE001 - never retried (the call may have run); the next one reconnects
            await self._mcp_drop()
            return tools.Outcome(f"调用 {entry['name']} 失败：{exc}", error=True)
        content = getattr(result, "content", None) or []
        parts = []
        images: list[dict] = []
        for block in content:
            text = getattr(block, "text", None)
            if getattr(block, "type", None) == "image":
                image = cli_sessions.image_entry(getattr(block, "mime_type", None) or getattr(block, "mimeType", None),
                                                 getattr(block, "data", None))
                if image is not None and len(images) < cli_sessions.IMAGES_PER_TOOL:
                    images.append(image)
            parts.append(text if isinstance(text, str) else f"[{getattr(block, 'type', 'content')}]")
        error = bool(getattr(result, "is_error", None) if hasattr(result, "is_error") else getattr(result, "isError", False))
        output = "\n".join(parts) or "（无输出）"
        changes = cli_sessions.gateway_file_changes(entry["name"], args, output=output, failed=error, bare=True,
                                                    device=self.handle or None, diff_max=DIFF_MAX)
        return tools.Outcome(output, error=error, events=changes, images=images)

    async def _scoped_stream(self, result):
        if not self.restricted:
            return await result

        async def check():
            while await self._peer_permit():
                await asyncio.sleep(0.5)
            raise ApiError("模型授权已撤销、设备切换或模型配置已变化", code="peer_model_revoked")

        stream, check_task = asyncio.create_task(result), asyncio.create_task(check())
        try:
            completed, _ = await asyncio.wait((stream, check_task), return_when=asyncio.FIRST_COMPLETED)
            if check_task in completed:
                await check_task
            return await stream
        finally:
            for task in (stream, check_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stream, check_task, return_exceptions=True)

    async def _request(self, http: Any, history: list[dict], ids: dict, partial: dict) -> TurnResult:
        """One streamed request, retried once on 429 after ``retry-after``."""
        def on_delta(kind: str, text: str) -> None:
            partial[kind] = partial.get(kind, "") + text
            if kind == "text":
                self._emit([{"type": "message", "role": "assistant", "text": text, "delta": True, "id": ids["text"]}])
            else:
                self._emit([{"type": "thinking", "text": text, "delta": True, "id": ids["thinking"]}])

        for attempt in (1, 2):
            try:
                if self._managed_turn is not None:
                    return await self._managed_turn(self.opts.system_prompt, history, self._offered(), on_delta)
                if self.restricted and not await self._peer_permit():
                    raise ApiError("模型未获授权或不可用", code="peer_model_revoked")
                return await self._scoped_stream(protocols.stream_turn(http, self.provider, self.model, self._key(),
                    self.opts.system_prompt, history, self._offered(), on_delta))
            except ApiError as exc:
                if exc.status != 429 or attempt == 2:
                    raise
                wait = exc.retry_after if exc.retry_after is not None else RETRY_AFTER_DEFAULT_S
                wait = max(0.0, min(wait, self.retry_cap_s))
                self._emit([{"type": "error", "level": "warn",
                             "text": f"{'模型服务繁忙' if self.restricted else exc}；{wait:.0f} 秒后自动重试一次"}])
                await asyncio.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _turn(self, prompt: str, turn_no: int, previous: asyncio.Task | None = None) -> None:
        if previous is not None and not previous.done():
            await asyncio.wait([previous], timeout=10)
        await self._load_mcp()
        history = self._load()
        history[:] = repair(history)  # a tool call left without its result never reaches the provider
        user_msg = {"role": "user", "text": prompt}
        history.append(user_msg)
        self._save(events=[{"type": "user", "text": prompt}], messages=[user_msg])
        totals = {"input": 0, "output": 0, "cached": 0}
        # the step in progress, where the stop handler sees it: the calls still to run and the results so far
        step_state: dict = {"pending": [], "results": []}
        partial: dict = {"text": "", "thinking": ""}
        seen = {c.get("id") for m in history if m.get("role") == "assistant" for c in m.get("tool_calls") or []}
        try:
            async with self._client_factory() as http:
                for step in range(1, self.max_steps + 1):
                    ids = {"text": f"{self._uid}.t{turn_no}.{step}:text",
                           "thinking": f"{self._uid}.t{turn_no}.{step}:thinking"}
                    partial["text"] = partial["thinking"] = ""
                    result = await self._request(http, history, ids, partial)
                    for call in result.tool_calls:  # unique in the session: tool cards are keyed by it
                        if not call.id or call.id in seen:
                            call.id = protocols.call_id()
                        seen.add(call.id)
                        call.args = self._safe_display_args(call.name, call.args)
                    usage = result.usage or {}
                    for name in totals:
                        totals[name] += int(usage.get(name) or 0)
                    if usage.get("input") or usage.get("output"):
                        self.last_used = int(usage.get("input") or 0) + int(usage.get("output") or 0)
                    message = result.message()
                    history.append(message)
                    partial["text"] = partial["thinking"] = ""
                    finished = [e for e in ({"type": "thinking", "text": result.thinking, "id": ids["thinking"]}
                                            if result.thinking else None,
                                            {"type": "message", "role": "assistant", "text": result.text,
                                             "id": ids["text"]} if result.text else None) if e]
                    self._save(events=finished, messages=[message])
                    # whole, after the deltas: a console re-reading a buffer that lost the first deltas still
                    # gets the full text (chat.js replaces the block of the same id)
                    self._emit(finished + self._usage_events(totals, result.model))
                    if not result.tool_calls:
                        if result.stop_reason in ("length", "max_tokens", "MAX_TOKENS"):
                            self._emit([{"type": "error", "level": "warn", "text": "回答达到了输出长度上限，被截断了"}])
                        break
                    step_state["pending"] = [call.neutral() for call in result.tool_calls]
                    step_state["results"] = []
                    while step_state["pending"]:
                        step_state["results"].append(await self._call_tool(step_state["pending"][0]))
                        step_state["pending"].pop(0)
                    tool_msg = {"role": "tool", "results": step_state["results"]}
                    step_state["results"] = []
                    history.append(tool_msg)
                    self._save(messages=[tool_msg])
                else:
                    self._emit([{"type": "error", "level": "warn",
                                 "text": f"已经连续调用工具 {self.max_steps} 步，这一轮先停在这里；可以发消息让它继续"}])
            self._finish("done", totals)
        except asyncio.CancelledError:
            self._stopped(history, step_state, partial)
            raise
        except ApiError as exc:
            self._fail(str(exc) if not self.restricted or exc.code == "peer_model_revoked" else "所选设备调用模型失败，请检查本机模型设置。", totals, code=exc.code)
        except Exception as exc:
            if self.restricted:
                log.warning("agents: independent API turn failed (%s)", type(exc).__name__)
                self._fail("所选设备调用模型失败", totals, code="internal")
            else:
                log.exception("agents: API turn failed")
                self._fail(f"出错了：{exc}", totals, code="internal")

    def _usage_events(self, totals: dict, model: str) -> list[dict]:
        from .. import sessions
        turn = {k: v for k, v in totals.items() if v}
        self._last_usage = sessions.usage_event(self.last_used, self._limit(), model or self.model.get("id"), turn or None)
        return [self._last_usage]

    def _finish(self, state: str, totals: dict) -> None:
        self.turn_active = False
        self._task = None
        status = {"type": "status", "state": state, "session_id": self.session_id,
                  "usage": {"input": totals["input"], "output": totals["output"], "cost_usd": 0}}
        usage, self._last_usage = self._last_usage, None
        self._save(events=[usage, status] if usage else [status])
        self._emit([status])

    def _fail(self, text: str, totals: dict, *, code: str) -> None:
        error = {"type": "error", "text": text, "code": code}
        self._save(events=[error])
        self._emit([error])
        self._finish("failed", totals)

    def _stopped(self, history: list[dict], step_state: dict, partial: dict) -> None:
        """Cancelled (stop / close): keep the history valid for the next turn (and what was already shown).

        The streamed part of the answer is kept (an assistant turn only when it has text: providers refuse empty
        ones); the calls of the step that already ran keep their real results, the rest are answered "stopped"
        -- one tool message matching the assistant's tool_calls."""
        events = [e for e in ({"type": "thinking", "text": partial["thinking"]} if partial.get("thinking") else None,
                              {"type": "message", "role": "assistant", "text": partial["text"]}
                              if partial.get("text") else None) if e]
        messages: list[dict] = []
        if partial.get("text"):
            messages.append({"role": "assistant", "text": partial["text"]})
        done = list(step_state.get("results") or [])
        pending = list(step_state.get("pending") or [])
        if done or pending:
            answered = {r["id"] for r in done}
            messages.append({"role": "tool", "results": done + [
                {"id": c["id"], "name": c["name"], "output": STOPPED, "error": True}
                for c in pending if c["id"] not in answered]})
        history.extend(messages)
        step_state["pending"], step_state["results"] = [], []
        self._save(events=[*events, {"type": "status", "state": "stopped", "session_id": self.session_id}],
                   messages=messages)

    def _accepts_display_intent(self, name):
        entry = self._mcp_tools.get(name)
        return name == "run_command" if entry is None else bool(entry.get("display_intent"))

    def _safe_display_args(self, name, args):
        if not self._accepts_display_intent(name) or "intent" not in args:
            return args
        clean = dict(args)
        display = visible_intent(clean.pop("intent"))
        if display is not None:
            clean["intent"] = display
        return clean

    async def _call_tool(self, call: dict) -> dict:
        name, args, call_id = call["name"], call.get("args") or {}, call["id"]
        args = self._safe_display_args(name, args)
        displayed = dict(args)
        intent = displayed.pop("intent", None) if self._accepts_display_intent(name) else None
        title = tool_title(name, displayed)
        running = {"type": "tool", "id": call_id, "name": name, "title": title, "input": _small(displayed),
                   "status": "running"}
        if intent is not None:
            running["intent"] = intent
        self._emit([running])
        permission = self.opts.permission
        entry = self._mcp_tools.get(name)
        if entry is not None:
            denied = None
            if not entry["read_only"] and entry["name"] != "ask_user" and permission != "full" and \
                    (permission == "ask" or entry["name"] not in ("mail_send", "send_file", "project_send",
                                                                    "project_doc_write")):
                denied = await self._approve(name, args, call_id)
            outcome = tools.Outcome(denied, error=True) if denied is not None else await self._mcp_call(entry, args)
        elif self.restricted or not tools.allowed(name, permission) or (self.model.get("tools") is False):
            outcome = tools.Outcome(f"当前权限模式下不能使用 {name}", error=True)
        else:
            denied = None
            if tools.needs_approval(name, permission):
                denied = await self._approve(name, args, call_id)
            if denied is not None:
                outcome = tools.Outcome(denied, error=True)
            elif name in tools.GATEWAY_TOOLS:
                outcome = await self._gateway_tool(name, args)
            else:
                outcome = await self._toolbox.run(name, displayed) if self._toolbox else \
                    tools.Outcome("工具不可用", error=True)
        done = {"type": "tool", "id": call_id, "name": name, "title": title, "status": "error" if outcome.error else "ok",
                "output": trunc(outcome.output, TOOL_OUTPUT_MAX)}
        if intent is not None:
            done["intent"] = intent
        if outcome.images:
            done["images"] = outcome.images
        self._emit([done, *outcome.events])
        self._save(events=[{**running, **done}, *outcome.events])
        return {"id": call_id, "name": name, "output": outcome.output, "error": outcome.error}

    async def _gateway_tool(self, name: str, args: dict) -> tools.Outcome:
        """ask_user / mail_send / send_file through the gateway, as this run's mailbox address (§10, §16.4)."""
        if name in tools.PROJECT_TOOLS:  # docs/projects.md §4.3: hub_call agent_project_*, as this run's handle
            return await tools.project_tool(self._gateway, self.handle, name, args)
        if self._gateway is None:
            return tools.Outcome("这个对话没有网关邮箱，ask_user / mail_send / send_file 不可用", error=True)
        if name == "send_file":
            path = args.get("path")
            if not isinstance(path, str) or not path.strip():
                return tools.Outcome("缺少 path", error=True)
            path = path.strip()
            workdir = getattr(self._run, "workdir", "") or self.opts.workdir
            if self.mode != "gateway" and workdir and not (os.path.isabs(path) or ntpath.isabs(path)):
                path = os.path.join(workdir, path)  # direct: the handle is this device's, the file in the work folder
            sent = await self._gateway("agent_send_file", {
                "workspace_id": self.handle, "path": path, "caption": args.get("caption") or "",
                "to": args.get("to") or "me"})
            if not isinstance(sent, dict) or "error" in sent:
                return tools.Outcome(f"发送失败：{(sent or {}).get('error') or '网关不可达'}", error=True)
            return tools.Outcome(str(sent.get("message") or f"已发送文件（message_id {sent.get('message_id') or '?'}）"))
        if name == "mail_send":
            sent = await self._gateway("agent_mail_send", {
                "workspace_id": self.handle, "to": args.get("to"), "body": args.get("body"),
                "subject": args.get("subject") or "", "kind": args.get("kind") or "message"})
            if not isinstance(sent, dict) or "error" in sent:
                return tools.Outcome(f"发送失败：{(sent or {}).get('error') or '网关不可达'}", error=True)
            to = "、".join(str(d.get("to_display") or d.get("to")) for d in sent.get("deliveries") or []
                          if isinstance(d, dict)) or str(args.get("to"))
            unknown = sent.get("unknown_recipients") or []
            return tools.Outcome(f"已发送给 {to}（message_id {sent.get('message_id') or '?'}）"
                                 + (f"；这些地址不存在：{'、'.join(map(str, unknown))}" if unknown else ""))
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return tools.Outcome("缺少 question", error=True)
        options = [str(o) for o in args.get("options") or [] if isinstance(o, (str, int, float))] \
            if isinstance(args.get("options"), list) else []
        created = await self._gateway("agent_ask", {
            "workspace_id": self.handle, "question": question, "options": options or None,
            "recommended": args.get("recommended"), "context": args.get("context") or ""})
        if not isinstance(created, dict) or "error" in created or not created.get("ask_id"):
            return tools.Outcome(f"提问失败：{(created or {}).get('error') or '网关不可达'}", error=True)
        ask_id = created["ask_id"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.ask_wait_s
        while loop.time() < deadline:
            await asyncio.sleep(self.ask_poll_s)
            state = await self._gateway("ask_get", {"ask_id": ask_id})
            if not isinstance(state, dict) or "error" in state or state.get("state") == "open":
                continue
            answer = state.get("answer") if isinstance(state.get("answer"), dict) else {}
            if state.get("state") != "answered":
                return tools.Outcome(f"这个问题已{state.get('state')}，没有回答", error=True)
            text = answer.get("text") or answer.get("choice") or "、".join(answer.get("choices") or []) or ""
            if answer.get("choice") and answer.get("text"):
                text = f"{answer['choice']}：{answer['text']}"
            return tools.Outcome(f"主人回答：{text}")
        return tools.Outcome(f"主人 {int(self.ask_wait_s // 60)} 分钟内没有回答，可能不在（问题还在收件箱里）。"
                             "先做不依赖这个回答的事，不要重复提问；有必须让主人回来后看到的事，用 mail_send 给 \"me\" "
                             "发一封（只发一封）。没有别的事可做时，结束这一轮并在回复里说明你在等什么"
                             "（主人回答后会以邮件送到）", error=True)

    async def _approve(self, name: str, args: dict, call_id: str) -> str | None:
        """None when allowed, else the reason the model is told."""
        if self._runs is None or self._run is None:
            return "无法请求审批"
        answer = await self._runs.approval_request(self._run.token, {"tool_name": name, "input": args,
                                                                     "tool_use_id": call_id})
        if answer.get("behavior") == "allow":
            return None
        return str(answer.get("message") or "用户拒绝了这个操作")


__all__ = ["MAX_STEPS", "ApiAdapter"]
