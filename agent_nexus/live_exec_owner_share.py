"""Private owner console bridge; mount only on the observer's own Gateway app."""
from starlette.responses import JSONResponse
from starlette.routing import Route


def owner_exec_share_route(console, observer):
    if observer.gateway is not console.facade:
        raise ValueError("cannot bind owner projection across gateways")

    async def shared(request):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if await console.owner(request) not in {"cookie", "bearer"}:
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)
        device = request.path_params["device"]
        if not device or len(device) > 200:
            return JSONResponse({"error": "not found"}, status_code=404, headers=headers)
        if observer.enabled is not True:
            return JSONResponse({"error": "unavailable"}, status_code=503, headers=headers)
        return JSONResponse({"sessions": observer.shared_for_owner(device)}, headers=headers)

    return Route("/api/owner/active-exec/{device}", shared, methods=["GET"])


def owner_exec_share_page(console, observer):
    from html import escape
    from urllib.parse import quote
    from starlette.responses import HTMLResponse

    if observer.gateway is not console.facade:
        raise ValueError("cannot bind owner page across gateways")

    async def page(request):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'"}
        if await console.owner(request) not in {"cookie", "bearer"}:
            return HTMLResponse("Unauthorized", status_code=401, headers=headers)
        device = request.path_params["device"]
        if not device or len(device) > 200:
            return HTMLResponse("Not found", status_code=404, headers=headers)
        label = "&#27963;&#36291;&#20250;&#35805;"
        html = (
            '<!doctype html><html lang="zh-CN"><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{label}</title><link rel="stylesheet" href="/ui/ui.css">'
            '<body><main class="page"><a href="/#/devices">&#35774;&#22791;</a>'
            f'<h1>{label}</h1><p>{escape(device)}</p>'
            f'<div id="owner-exec" data-route="/api/owner/active-exec/{quote(device, safe="")}" '
            f'data-device="{escape(device, quote=True)}" aria-live="polite"></div>'
            '<script type="module" src="/console/owner-exec.js"></script></main></body></html>'
        )
        return HTMLResponse(html, headers=headers)

    return Route("/devices/{device}/active-exec", page, methods=["GET"])
