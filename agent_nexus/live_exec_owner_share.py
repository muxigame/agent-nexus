"""Private owner console bridge; mount only on the observer's own Gateway app."""
import asyncio

from starlette.responses import JSONResponse
from starlette.routing import Route


def owner_exec_share_route(console, observer, *, authorize=None, global_view=False):
    if observer.gateway is not console.facade:
        raise ValueError("cannot bind owner projection across gateways")

    owner = authorize or console.owner

    async def shared(request):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if await owner(request) not in {"cookie", "bearer"}:
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)
        device = None if global_view else request.path_params["device"]
        if not global_view and (not device or len(device) > 200):
            return JSONResponse({"error": "not found"}, status_code=404, headers=headers)
        if observer.enabled is not True:
            return JSONResponse({"error": "unavailable"}, status_code=503, headers=headers)
        if authorize:
            await observer.events.drain_for_owner()
            if request.query_params.get("event"):
                found = await asyncio.to_thread(observer.detail, request.query_params["event"], device)
                return JSONResponse(found or {"error": "not found"}, status_code=200 if found else 404, headers=headers)
            return await asyncio.to_thread(lambda: JSONResponse(observer.owner_payload(device), headers=headers))
        return JSONResponse({"sessions": observer.shared_for_owner(device)}, headers=headers)

    return Route("/api/owner/active-exec" if global_view else "/api/owner/active-exec/{device}", shared, methods=["GET"])


def owner_exec_share_page(console, observer, *, authorize=None, global_view=False, connections=False):
    from html import escape
    from urllib.parse import quote, urlencode
    from starlette.responses import HTMLResponse, RedirectResponse
    from .inbox_web import COOKIE

    if observer.gateway is not console.facade:
        raise ValueError("cannot bind owner page across gateways")

    owner = authorize or console.owner

    async def page(request):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'"}
        device = None if global_view else request.path_params["device"]
        if not global_view and (not device or len(device) > 200):
            return HTMLResponse("Not found", status_code=404, headers=headers)
        if await owner(request) not in {"cookie", "bearer"}:
            if authorize and not request.headers.get("authorization") and not request.cookies.get(COOKIE):
                back = "/active-exec" if global_view else "/devices/" + quote(device, safe="") + "/active-exec"
                return RedirectResponse("/auth/login?" + urlencode({"next": back}), status_code=302, headers=headers)
            return HTMLResponse("Unauthorized", status_code=401, headers=headers)
        label = "&#27963;&#36291;&#36830;&#25509;" if connections else "&#27963;&#36291;&#20250;&#35805;"
        mode = "workspace" if authorize else "share"
        scope = "gateway" if global_view else "device"
        api_path = "/api/owner/active-exec" if global_view else "/api/owner/active-exec/" + quote(device, safe="")
        device_label = "" if global_view else console.facade.devices.display_name(device) if authorize else device
        extra_css = '<link rel="stylesheet" href="/console/owner-exec.css">' if authorize else ""
        html = (
            '<!doctype html><html lang="zh-CN"><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{label}</title><link rel="stylesheet" href="/ui/ui.css">{extra_css}'
            '<body><main class="page"><a href="/#/devices">&#35774;&#22791;</a>'
            f'<h1>{label}</h1><p>{escape(device_label)}</p>'
            f'<div id="owner-exec" data-route="{api_path}" data-scope="{scope}" '
            f'data-device="{escape(device or "", quote=True)}" data-mode="{mode}" aria-live="polite"></div>'
            '<script type="module" src="/console/owner-exec.js"></script></main></body></html>'
        )
        return HTMLResponse(html, headers=headers)

    return Route("/active-exec" if global_view else "/devices/{device}/active-exec", page, methods=["GET"])
