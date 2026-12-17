"""LocalOnly console → the connected gateway's connector registry (design §7.1).

The device has its own local MCP collection. Never read or write it here, even
if the gateway is unavailable. No owner cookie, device token or gateway URL
is supplied by the browser; the one authenticated link does the routing.
"""
from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from websockets.exceptions import ConnectionClosed

from ..features import CONNECTOR_REGISTRY
from ..federation import RoutingError
from ..inbox_web import NO_STORE
from ..lock import LockError
from .registry import ConnectorError, device_error, valid_name


class GatewayConnectors:
    def __init__(self, hub, lock):
        self.hub = hub
        self.lock = lock

    @staticmethod
    def _error(code: str, message: str, status: int = 409) -> JSONResponse:
        return JSONResponse({"code": code, "error": message}, status_code=status, headers=NO_STORE)

    async def _call(self, request: Request, op: str) -> Response:
        """Build a fixed, narrow RPC. No arbitrary op, gateway, or path override via request fields."""
        hub = self.hub
        args = {"op": op}
        if "name" in request.path_params:
            try:
                args["name"] = valid_name(request.path_params["name"])
            except ConnectorError as exc:
                return self._error(exc.code, exc.message, exc.status)
        if op in ("create", "update", "probe"):
            try:
                body = await request.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._error("invalid_input", "请求体必须是 JSON 对象", 400)
            if op == "probe":
                args.update({k: body[k] for k in ("url", "transport", "auth") if k in body})
            else:
                args["connector"] = body

        # After reading the body, check the *current* lock and connection. HubLink.call
        # acquires its socket-bound send callable before yielding, and never retries.
        try:
            self.lock.require_unlocked()
        except LockError:
            return self._error("locked", "这台设备已锁定，解锁后才能管理网关连接器", 423)
        if not hub.connection_id:
            return self._error("no_gateway", "请先连接网关，再管理网关连接器")
        if not hub.available or CONNECTOR_REGISTRY not in hub.features:
            return self._error("unsupported_gateway", "请先升级网关，或在网关控制台管理连接器")
        binding, origin = hub.connection_id, hub.gateway_origin
        if op not in ("list", "get") and request.headers.get("X-ANX-Gateway") != binding:
            return self._error("gateway_changed", "网关连接已变化，请刷新列表确认后再操作")
        try:
            result = await hub.call("connector_registry", args, timeout=60.0)
        except asyncio.TimeoutError:
            return self._error("gateway_timeout", "网关响应超时，请刷新列表确认结果", 504)
        except RoutingError as exc:
            if binding != hub.connection_id:
                return self._error("gateway_changed", "网关连接已变化，请刷新列表确认结果")
            error = device_error(str(exc).partition(":")[0])
            return self._error(error.code, error.message, error.status)
        except (ConnectionClosed, OSError):
            return self._error("no_gateway", "网关连接已断开，请重新连接后刷新列表确认结果")
        if binding != hub.connection_id:
            return self._error("gateway_changed", "网关连接已变化，请刷新列表确认结果")
        if not isinstance(result, dict):
            return self._error("invalid_reply", "网关响应异常，请刷新列表确认结果", 502)
        if op == "delete":
            return Response(status_code=204, headers=NO_STORE)
        if op == "list":
            result = {**result, "gateway_id": binding, "gateway_origin": origin}
        return JSONResponse(result, status_code=201 if op == "create" else 200, headers=NO_STORE)

    async def collection(self, request: Request) -> Response:
        return await self._call(request, "create" if request.method == "POST" else "list")

    async def item(self, request: Request) -> Response:
        return await self._call(request, {"PUT": "update", "DELETE": "delete"}.get(request.method, "get"))

    async def probe(self, request: Request) -> Response:
        return await self._call(request, "probe")

    async def action(self, request: Request) -> Response:
        action = request.path_params["action"]
        if action not in ("test", "login", "logout"):
            return self._error("unknown_action", "不支持的连接器操作", 404)
        return await self._call(request, action)

    def routes(self) -> list[Route]:
        path = "/api/gateway/connectors"
        return [
            Route(path, self.collection, methods=["GET", "POST"]),
            Route(path + "/probe", self.probe, methods=["POST"]),
            Route(path + "/{name}", self.item, methods=["GET", "PUT", "DELETE"]),
            Route(path + "/{name}/{action}", self.action, methods=["POST"]),
        ]
