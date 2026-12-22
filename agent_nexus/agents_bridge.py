"""Gateway side of the agent chat (``agents/1``, docs/agent-chat.md §9).

``POST /api/devices/{id}/agents/{op}``  JSON params -> the device's ``agent_*`` reverse RPC, answered as is
``POST /api/agents/handle``             ``{device_id, workdir, kind, name?}`` -> a workspace handle and mailbox
                                        address for a run (the same as ``hub_call agent_handle``)
``/api/agents/api_config_get|put``      the synced API provider config (§16.4; ``hub_call api_config_*``)

Who may: the same callers as the remote terminal (``terminal_bridge.py``): the owner (console cookie with
``X-ANX: 1``, or an owner bearer token), or a joined device of the network with its own credential while it is
online and not locked. Only the ops in :data:`agents.hub.OPS` pass. A handler's own ``{"error", "code"}`` comes
back with HTTP 200 (the chat shows it); transport problems use HTTP statuses: 401 not allowed, 404 unknown op,
409 device offline or too old, 423 the calling device is locked, 504 the device did not answer in time.

A device call is never cancelled: Peer.call retires the whole device link when its cancel notice cannot go out
within a second. A call that outlives the caller's patience keeps running in the background and is dropped
when it finishes.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .agents.hub import FEATURE, OPS, call_timeout
from .agents.sidebar import CATALOGUE_FIELDS, CATALOGUE_SOURCES
from .federation import RoutingError
from .inbox_web import CLIENT_ID, COOKIE, NO_STORE
from .terminal_bridge import TerminalBridge

log = logging.getLogger(__name__)
MAX_BODY = 1024 * 1024
#: device calls that outlived their HTTP request (kept referenced until they finish)
_INFLIGHT: set = set()


async def settle(call, timeout: float) -> tuple[bool, Any]:
    """Await ``call`` for at most ``timeout`` without ever cancelling it: (finished, result or exception)."""
    task = asyncio.ensure_future(call)
    _INFLIGHT.add(task)
    task.add_done_callback(_INFLIGHT.discard)
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        return False, None
    exc = task.exception()
    return True, exc if exc is not None else task.result()


class AgentsBridge(TerminalBridge):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._catalogue_loads = {}

    async def _catalogue_call(self, peer, source, legacy=False):
        # Owner refreshes share an in-flight read; bounded reverse RPC work
        # cannot pile up after the browser's patience expires.
        key = id(peer), source, legacy
        task = self._catalogue_loads.get(key)
        if task is None:
            if len(self._catalogue_loads) >= 64:
                return False, None
            identity = {"role":"owner", "device":None, "start":False}
            if not legacy:
                identity["catalogue"] = True
            params = {"source":source, "_session_identity":identity}
            if not legacy:
                params["page_size"] = 80
            task = asyncio.create_task(peer.call("agent_sidebar",params))
            self._catalogue_loads[key] = task
            def closed(t):
                if self._catalogue_loads.get(key) is t:
                    self._catalogue_loads.pop(key,None)
                if not t.cancelled():
                    t.exception()
            task.add_done_callback(closed)
        return await settle(task,5 if legacy else 8)

    def _peer(self, device_id: str):
        agent_id = self.console.facade.devices.resolve(device_id)
        peer = self.console.hub.peer(agent_id)  # RoutingError when offline
        if FEATURE not in getattr(peer, "features", frozenset()):
            raise RoutingError("这台设备的客户端版本不支持 Agent 对话，或已在设备上关闭（升级客户端后再试）")
        return peer

    async def _caller(self, request: Request) -> tuple[str | None, Response | None]:
        """(the calling device id or None for the owner, a refusal)."""
        try:
            device = self._device_caller(request) if request.headers.get("x-anx-device") else None
        except RoutingError as exc:
            return None, JSONResponse({"error": str(exc).removeprefix("locked: "), "code": "locked"},
                                      status_code=423, headers=NO_STORE)
        if device is None and await self.console.owner(request) is None:
            return None, self.console.unauthorized()
        return device, None

    @staticmethod
    async def _params(request: Request) -> dict | None:
        body = await request.body()
        if len(body) > MAX_BODY:
            return None
        if not body.strip():
            return {}
        try:
            params = json.loads(body)
        except ValueError:
            return None
        return params if isinstance(params, dict) else None

    async def _conversation_owner(self, request: Request) -> bool:
        # The console's generic tools scope is deliberately not enough to
        # authorize cross-device session summaries.
        provider = self.console.provider
        cookie = request.cookies.get(COOKIE)
        if provider is None or not cookie or request.headers.get("authorization"):
            return False
        if await self.console.owner(request) != "cookie":
            return False
        with contextlib.suppress(Exception):
            token = await provider.load_access_token(cookie)
            return bool(token and token.client_id == CLIENT_ID)
        return False

    def _trusted_device(self, agent_id):
        row = self.console.store.device(agent_id)
        if not row or row.get("revoked_at"):
            return None
        return row

    @staticmethod
    def _summary_rows(result, source, limit):
        out = []
        rows = result.get("sessions") if isinstance(result,dict) else None
        if not isinstance(rows,list):
            return out
        for row in rows[:limit]:
            if not isinstance(row,dict):
                continue
            sid,kind = row.get("id"),row.get("kind")
            if not isinstance(sid,str) or not 1 <= len(sid) <= 200 or not isinstance(kind,str) or not 1 <= len(kind) <= 120:
                continue
            item = {"id":sid,"kind":kind}
            for field in CATALOGUE_FIELDS:
                value = row.get(field)
                if field in {"created_at","updated_at","subagents"}:
                    if type(value) in (int,float) and -1e15 < value < 1e15:
                        item[field] = value
                elif field in {"pinned","archived","detached","running"}:
                    if type(value) is bool:
                        item[field] = value
                elif isinstance(value,str):
                    item[field] = value[:480]
            provenance = row.get("source")
            provenance = provenance if provenance in ("agent-nexus","external") else None
            if source == "all" or source == provenance:
                item["source"] = provenance
                out.append(item)
        return out

    async def conversations(self, request: Request) -> Response:
        if not await self._conversation_owner(request):
            return self.console.unauthorized()
        source = request.query_params.get("source","agent-nexus")
        wanted = request.query_params.get("device") or None
        if source not in CATALOGUE_SOURCES or wanted is not None and len(wanted)>120:
            return JSONResponse({"error":"invalid conversation filter"},status_code=400,headers=NO_STORE)
        stored = [row for row in await asyncio.to_thread(self.console.store.devices) if not row.get("revoked_at")]
        peers = self.console.hub.peers
        devices = []
        for row in stored:
            ident = row["agent_id"]
            peer = peers.get(ident)
            online = bool(peer and not peer._closed)
            devices.append({"device_id":ident,"display_name":row.get("alias") or row.get("hostname") or ident,
                            "online":online,"available":bool(online and not peer.locked and FEATURE in peer.features),
                            "next":None})
        if wanted and not any(item["device_id"]==wanted for item in devices):
            return JSONResponse({"error":"device not found"},status_code=404,headers=NO_STORE)
        selected = [item for item in devices if wanted is None or item["device_id"]==wanted]
        semaphore = asyncio.Semaphore(8)

        async def collect(item):
            ident = item["device_id"]
            if not item["available"]:
                return [], False
            async with semaphore:
                peer = peers.get(ident)
                if not peer or peer._closed or peer.locked:
                    item["available"] = False
                    return [], False
                done,result = await self._catalogue_call(peer,source)
            if not done or peers.get(ident) is not peer or peer._closed or peer.locked or not self._trusted_device(ident):
                item["available"] = False
                return [], False
            legacy_more = False
            summary_limit = 160
            if isinstance(result,dict) and result.get("code")=="bad_sidebar_filter":
                # Older devices understand only the five legacy sidebar panes.
                # Translate their proven provenance, not their viewer labels.
                scopes = {"agent-nexus":("mine","other"),"external":("cli","desktop"),
                          "all":("mine","other","cli","desktop","unknown")}[source]
                accum, cursors = [], {}
                for legacy in scopes:
                    async with semaphore:
                        ready,reply = await self._catalogue_call(peer,legacy,legacy=True)
                    if (not ready or not isinstance(reply,dict) or reply.get("available") is False
                            or not isinstance(reply.get("sessions"),list)):
                        continue
                    origin = "agent-nexus" if legacy in ("mine","other") else "external" if legacy in ("cli","desktop") else None
                    accum.extend({**row,"source":origin} for row in reply["sessions"][:40] if isinstance(row,dict))
                    cursor = reply.get("next")
                    cursors[legacy] = cursor if type(cursor) is int and 0 < cursor <= 2048 else None
                if not cursors or peers.get(ident) is not peer or peer._closed or peer.locked or not self._trusted_device(ident):
                    item["available"] = False
                    return [], False
                item["legacy_cursors"] = cursors
                legacy_more = any(cursor is not None for cursor in cursors.values())
                # A page from each legacy source can total 200. Dropping any
                # here would skip those rows when their cursors resume.
                summary_limit = 40 * len(scopes)
                result = {"sessions":accum,"available":True}
            if not isinstance(result,dict) or result.get("available") is not True:
                item["available"] = False
                return [], False
            cursor = result.get("next")
            item["next"] = cursor if type(cursor) is int and 0 < cursor <= 2048 else None
            rows = self._summary_rows(result,source,summary_limit)
            return ([{**row,"device_id":ident,"device_label":item["display_name"]} for row in rows],
                    item["next"] is not None or legacy_more)
        gathered = await asyncio.gather(*(collect(item) for item in selected))
        if not await self._conversation_owner(request):
            return self.console.unauthorized()
        sessions = [row for rows,_ in gathered for row in rows]
        sessions.sort(key=lambda row:(not row.get("pinned"), -(row.get("updated_at") or 0), row["device_id"],row["id"]))
        return JSONResponse({"sessions":sessions,"devices":devices,
                             "truncated":any(more for _,more in gathered)},headers=NO_STORE)

    async def call(self, request: Request) -> Response:
        _device, refused = await self._caller(request)
        if refused is not None:
            return refused
        op = request.path_params["op"]
        if op not in OPS:
            return JSONResponse({"error": f"不支持的操作：{op}", "code": "unknown_op"}, status_code=404, headers=NO_STORE)
        params = await self._params(request)
        if params is None:
            return JSONResponse({"error": "请求内容必须是 JSON 对象", "code": "bad_request"}, status_code=400,
                                headers=NO_STORE)
        try:
            peer = self._peer(request.path_params["device_id"])
        except RoutingError as exc:
            return JSONResponse({"error": str(exc), "code": "unavailable"}, status_code=409, headers=NO_STORE)
        if op == "agent_run_open" and params.get("prompt_ref") is not None:
            from .features import PROMPT_LIBRARY
            if PROMPT_LIBRARY not in getattr(peer, "features", ()):
                return JSONResponse({"error": "运行设备尚不支持网关提示词版本；未发送消息", "code": "prompt_library_unsupported"},
                                    status_code=409, headers=NO_STORE)
        # Network identity is derived from a verified device credential or the
        # explicit owner console. A request body may not impersonate a viewer.
        params.pop("_session_identity", None)
        source = params.get("source")
        catalogue = op == "agent_sidebar" and isinstance(source,str) and source in CATALOGUE_SOURCES
        if catalogue:
            if not self._trusted_device(peer.agent_id) or peer.locked:
                return self.console.unauthorized()
            if _device is not None:
                caller = self.console.hub.peers.get(_device)
                if not self._trusted_device(_device) or not caller or caller._closed or caller.locked:
                    return self.console.unauthorized()
            elif not await self._conversation_owner(request):
                return self.console.unauthorized()
        if op in ("agent_run_open", "agent_sidebar"):
            params["_session_identity"] = {"role": "device" if _device else "owner", "device": _device,
                                           "start": request.headers.get("X-ANX-Chat") == "1"}
            if catalogue:
                params["_session_identity"]["catalogue"] = True
        finished, result = await settle(peer.call(op, params), call_timeout(op, params))
        if not finished:
            return JSONResponse({"error": "设备没有及时回应，请稍后再试", "code": "timeout"}, status_code=504,
                                headers=NO_STORE)
        if isinstance(result, RoutingError):
            return JSONResponse({"error": f"设备连接中断：{result}", "code": "unavailable"}, status_code=409,
                                headers=NO_STORE)
        if isinstance(result, BaseException):
            log.warning("agents: %s on %s failed: %r", op, request.path_params["device_id"], result)
            return JSONResponse({"error": "设备没有回应", "code": "device_error"}, status_code=502, headers=NO_STORE)
        if not isinstance(result, dict):
            return JSONResponse({"error": "设备的回答格式不对", "code": "device_error"}, status_code=502,
                                headers=NO_STORE)
        if catalogue:
            if not self._trusted_device(peer.agent_id) or peer.locked or self.console.hub.peers.get(peer.agent_id) is not peer:
                return self.console.unauthorized()
            if _device is not None:
                caller = self.console.hub.peers.get(_device)
                if not self._trusted_device(_device) or not caller or caller._closed or caller.locked:
                    return self.console.unauthorized()
            elif not await self._conversation_owner(request):
                return self.console.unauthorized()
            if result.get("code") == "bad_sidebar_filter":
                return JSONResponse({"error":"设备仅支持旧版会话筛选","code":"bad_sidebar_filter"},headers=NO_STORE)
            if result.get("available") is not True:
                return JSONResponse({"sessions": [], "next": None, "available": False},headers=NO_STORE)
            next_cursor = result.get("next")
            return JSONResponse({"sessions": self._summary_rows(result,source,160),
                                 "next":next_cursor if type(next_cursor) is int and 0<=next_cursor<=2048 else None,
                                 "available":True},headers=NO_STORE)
        return JSONResponse(result, headers=NO_STORE)

    async def handle(self, request: Request) -> Response:
        device, refused = await self._caller(request)
        if refused is not None:
            return refused
        params = await self._params(request)
        if params is None:
            return JSONResponse({"error": "请求内容必须是 JSON 对象", "code": "bad_request"}, status_code=400,
                                headers=NO_STORE)
        try:
            result = self.console.facade.agent_handle(params, caller=device)
        except RoutingError as exc:
            message = str(exc)
            if message.startswith("locked: "):
                return JSONResponse({"error": message.removeprefix("locked: "), "code": "locked"}, status_code=423,
                                    headers=NO_STORE)
            return JSONResponse({"error": message, "code": "unavailable"}, status_code=409, headers=NO_STORE)
        return JSONResponse(result, headers=NO_STORE)

    async def api_config(self, request: Request) -> Response:
        """``GET|POST /api/agents/api_config_get`` and ``POST /api/agents/api_config_put``: the API providers the
        devices merge in (docs/agent-chat.md §16.4), non-secret fields only -- a body with a key-like field is
        refused (400) and nothing is stored. The owner, or a joined device that is not locked."""
        _device, refused = await self._caller(request)  # a locked device is refused there (423)
        if refused is not None:
            return refused
        facade = self.console.facade
        if request.url.path.endswith("_get"):
            return JSONResponse(facade.api_config_get(), headers=NO_STORE)
        params = await self._params(request)
        if params is None:
            return JSONResponse({"error": "请求内容必须是 JSON 对象", "code": "bad_request"}, status_code=400,
                                headers=NO_STORE)
        try:
            result = facade.api_config_put(params)
        except RoutingError as exc:
            return JSONResponse({"error": str(exc), "code": "bad_request"}, status_code=400, headers=NO_STORE)
        return JSONResponse(result, headers=NO_STORE)

    async def models(self, request: Request) -> Response:
        """Model administration for the owner or live devices. Inference is a separate, device-only stream."""
        from .agents.api.model_gateway import MAX_REQUEST, error
        stream = request.url.path.endswith("/turn")
        device, refused = await self._caller(request)
        if refused is not None:
            return refused
        if not device and (stream or request.headers.get("x-anx-device")):
            return self.console.unauthorized()
        peers = self.console.hub.peers
        peer = peers.get(device) if device else None

        def live():
            return not device or (peer is not None and peers.get(device) is peer and not peer.locked)

        def failure(message, status=400):
            return JSONResponse(error(message), status_code=status, headers=NO_STORE)

        args = {"op": "list"}
        if request.method == "POST":
            data = bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > (MAX_REQUEST if stream else MAX_BODY):
                    return failure("请求内容过长", 413)
            try:
                args = json.loads(data)
            except (ValueError, RecursionError):
                args = None
            if not isinstance(args, dict):
                return failure("请求内容必须是 JSON 对象")
        if not live():
            return failure("设备已离线或锁定", 423)
        registry = self.console.facade.models
        if not stream:
            response = await registry.admin(args, live)
            return JSONResponse(response, status_code=400 if "error" in response else 200, headers=NO_STORE)
        resolved = registry.resolve(args)
        if not resolved:
            return failure("模型未经授权或配置已改变，请刷新", 409)
        return StreamingResponse(registry.stream(resolved, args, live), media_type="application/x-ndjson",
                                 headers={**NO_STORE, "X-Accel-Buffering": "no"})

    async def prompt_library(self, request: Request) -> Response:
        from .agents import prompt_library
        if await self.console.owner(request) is None:
            return self.console.unauthorized()
        action = request.path_params["action"]
        try:
            if request.method == "GET" and action == "read":
                result = await asyncio.to_thread(self.console.facade.prompt_book.read, writable=True, initialize=True)
            elif request.method == "POST" and action in ("save", "preview"):
                body = await prompt_library.request_body(request)
                fn = self.console.facade.prompt_book.save if action == "save" else prompt_library.preview
                result = await asyncio.to_thread(fn, body)
            else:
                return JSONResponse({"error": "不支持的提示词操作"}, status_code=404, headers=NO_STORE)
        except prompt_library.LibraryError as exc:
            return JSONResponse({"error": str(exc), "code": exc.code},
                                status_code=409 if exc.code == "prompt_revision_changed" else 400, headers=NO_STORE)
        return JSONResponse(result, headers=NO_STORE)

    def routes(self) -> list:
        return [Route("/api/gateway/prompt-library/{action}", self.prompt_library, methods=["GET", "POST"]),
                Route("/api/gateway/model-providers", self.models, methods=["GET", "POST"]),
                Route("/api/gateway/model-providers/turn", self.models, methods=["POST"]),
                Route("/api/devices/{device_id}/agents/{op}", self.call, methods=["POST"]),
                Route("/api/agents/conversations", self.conversations, methods=["GET"]),
                Route("/api/agents/handle", self.handle, methods=["POST"]),
                Route("/api/agents/api_config_get", self.api_config, methods=["GET", "POST"]),
                Route("/api/agents/api_config_put", self.api_config, methods=["POST", "PUT"])]
