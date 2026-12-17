"""Client side of model_gateway/1. Never send a key to a selected runner or write it into api-gateway.json."""
from __future__ import annotations

import json
import re

import httpx
from starlette.responses import JSONResponse

from ... import features, remote
from ...inbox_web import NO_STORE
from ...lock import LockError
from . import config, protocols

PATH = "/api/gateway/model-providers"


async def local_admin(request, root, hub, lock, api):
    """From LocalOnly straight to this device's gateway, never through a selected runner."""
    def reject(message, status=409):
        return JSONResponse({"error": message}, status_code=status, headers=NO_STORE)

    writing = request.method == "POST"
    params = {}
    if writing:
        try:
            params = await request.json()
        except (ValueError, RecursionError):
            return reject("请求格式不正确", 400)
        if not isinstance(params, dict) or params.get("op") not in ("save", "delete", "test", "models"):
            return reject("未知网关操作", 400)
    try:
        lock.require_unlocked()
    except LockError:
        return reject("这台设备已锁定", 423)
    binding = hub.connection_id
    if not binding or not hub.available:
        return reject("未连接网关")
    if features.MODEL_GATEWAY not in hub.features:
        return reject("请先升级网关以使用共享模型")
    if writing and request.headers.get("X-ANX-Gateway") != binding:
        return reject("网关连接已变化，请刷新后重试")
    try:
        origin, device, token = remote.credentials(root)
        if origin != hub.gateway_origin:
            return reject("网关地址已变化，请重新连接")
        headers = {**remote.headers(device, token), "X-ANX": "1"}
        response = await remote.gateway_http().request(request.method, origin + PATH, headers=headers,
            json=params if writing else None, follow_redirects=False)
        if binding != hub.connection_id:
            return reject("网关连接已变化，请刷新并确认结果")
        if response.status_code not in (200, 400):
            return reject("网关拒绝访问，请检查连接和设备锁定状态")
        result = response.json()
        if not isinstance(result, dict):
            return reject("网关返回了无效配置")
    except (remote.RemoteError, httpx.HTTPError, ValueError):
        return reject("无法访问网关模型，请检查连接")
    if not writing:
        result.update(gateway_id=binding, gateway_origin=origin)
    elif result.get("ok") and api is not None:
        api.invalidate_managed()
    return JSONResponse(result, status_code=response.status_code, headers=NO_STORE)


def catalogue(result) -> list:
    """Validated in-memory descriptors, disjoint from all legacy local provider ids."""
    origin = result.get("model_origin")
    items = result.get("managed")
    if not isinstance(origin, str) or not origin or not isinstance(items, list):
        return []
    out = []
    for item in items[:config.MAX_PROVIDERS]:
        if not isinstance(item, dict) or not config.MANAGED_ID.fullmatch(str(item.get("id"))) or \
                not re.fullmatch("[0-9a-f]{32}", str(item.get("revision"))) or item.get("protocol") not in config.PROTOCOLS:
            continue
        try:
            models = [config.normalize_model(m) for m in item["models"][:config.MAX_MODELS]]
        except (ValueError, TypeError, KeyError):
            continue
        out.append({"source": "gateway_model", "id": item["id"], "revision": item["revision"],
                    "protocol": item["protocol"], "models": models, "ready": bool(item.get("ready")),
                    "label": "网关 · " + str(item.get("label") or "")[:80], "origin": origin})
    return out


async def turn(root, provider, model, system, history, tools, on_delta):
    """Gateway does HTTP+SSE and holds the key. Tools, permissions and session storage stay on the runner."""
    args = {"route": provider["id"], "revision": provider["revision"], "model": model["id"], "system": system,
            "history": history, "tools": tools}
    try:
        origin, device, token = remote.credentials(root)
        if origin != provider["origin"]:
            raise protocols.ApiError("网关已变化，请刷新后重新选择模型", code="gateway_changed")
        headers = {**remote.headers(device, token), "X-ANX": "1"}
        async with remote.gateway_http().stream("POST", origin + PATH + "/turn", headers=headers, json=args,
                                                 timeout=310, follow_redirects=False) as response:
            if response.status_code != 200:
                reason = {409: "网关模型已变化，请刷新后重新选择", 413: "当前上下文过大，请新建对话",
                          423: "设备已锁定"}.get(response.status_code, "网关模型不可用，请检查设备连接")
                raise protocols.ApiError(reason, code="unavailable")
            async for line in response.aiter_lines():
                part = json.loads(line)
                if "error" in part:
                    raise protocols.ApiError(part["error"], code=part.get("code", "api_error"),
                                             status=part.get("status", 0))
                if part.get("delta") in ("text", "thinking"):
                    on_delta(part["delta"], part["text"])
                elif "result" in part:
                    result = part["result"]
                    result["tool_calls"] = [protocols.ToolCall(**tool) for tool in result.get("tool_calls", [])]
                    return protocols.TurnResult(**result)
    except (remote.RemoteError, httpx.HTTPError, KeyError, ValueError, TypeError):
        pass
    raise protocols.ApiError("网关模型连接中断，请检查设备连接", code="unavailable")
