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
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .agents.hub import FEATURE, OPS, call_timeout
from .federation import RoutingError
from .inbox_web import NO_STORE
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
        if op in ("agent_run_open", "agent_sidebar"):
            params["_session_identity"] = {"role": "device" if _device else "owner", "device": _device,
                                           "start": request.headers.get("X-ANX-Chat") == "1"}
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
                Route("/api/agents/handle", self.handle, methods=["POST"]),
                Route("/api/agents/api_config_get", self.api_config, methods=["GET", "POST"]),
                Route("/api/agents/api_config_put", self.api_config, methods=["POST", "PUT"])]
