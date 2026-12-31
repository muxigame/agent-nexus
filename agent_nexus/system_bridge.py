"""Gateway side of the server desktop (``system/1``): ``POST /api/devices/{id}/system`` -> reverse RPC ``sys_call``.

Body and answer are one operation of ``sysdesk`` (``{"op", "args", "sudo"}`` -> ``{"ok"}`` or ``{"error", "code"}``).
Who may: the callers of the remote terminal (``terminal_bridge.py``). Nothing is stored or logged here.
"""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .features import SYSTEM
from .federation import RoutingError
from .inbox_web import NO_STORE
from .terminal_bridge import TerminalBridge

MAX_BODY = 6 * 1024 * 1024


class SystemBridge(TerminalBridge):
    async def call(self, request: Request) -> Response:
        try:
            device = self._device_caller(request) if request.headers.get("x-anx-device") else None
        except RoutingError as exc:
            return JSONResponse({"error": str(exc).removeprefix("locked: "), "code": "locked"}, status_code=423, headers=NO_STORE)
        if device is None and await self.console.owner(request) is None:
            return self.console.unauthorized()
        data = b""
        async for part in request.stream():
            data += part
            if len(data) > MAX_BODY:
                return JSONResponse({"error": "内容太大", "code": "large"}, status_code=413, headers=NO_STORE)
        try:
            import json
            body = json.loads(data)
            params = {"op": str(body["op"]), "args": body.get("args"), "sudo": body.get("sudo"), "by": device or "网关控制台"}
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "请求无效", "code": "bad_request"}, status_code=400, headers=NO_STORE)
        try:
            peer = self.console.hub.peer(self.console.facade.devices.resolve(request.path_params["device_id"]))
            if SYSTEM not in getattr(peer, "features", frozenset()):
                raise RoutingError("这台设备的客户端版本没有服务器桌面")
            result = await peer.call("sys_call", params)
        except RoutingError as exc:
            return JSONResponse({"error": str(exc), "code": "unavailable"}, status_code=409, headers=NO_STORE)
        return JSONResponse(result if isinstance(result, dict) else {"error": "设备没有回应", "code": "failed"}, headers=NO_STORE)

    def routes(self) -> list:
        return [Route("/api/devices/{device_id}/system", self.call, methods=["POST"])]
