"""``/api/projects/*`` for both consoles (docs/projects.md §4.1, §10.3).

:class:`ProjectsWeb` turns HTTP requests into ``call(op, args)`` and is independent of how ``call`` reaches the
projects service:

* the cloud console: ``ProjectsWeb(call=gateway.projects.call, owner=console.owner)`` -- in-process;
* the local console: ``ProjectsWeb(call=local_call(hub))`` -- through ``hub_call project_local`` to the gateway
  (``{op, args}``); without a gateway that has ``projects/1`` every route answers ``{"code": "no_gateway"}``.

Every route needs the owner (``owner(request)``: bearer or console cookie; cookie writes need ``X-ANX: 1``). Without
an ``owner`` function (the local console, which its ``LocalOnly`` middleware already guards) non-GET requests must
still carry ``X-ANX: 1``. JSON answers are ``no-store``; errors are ``{"error", "code", ...}`` with an HTTP status.

``GET …/docs/{doc}/view`` is not JSON: :func:`view_response` returns the sandboxed page with the security headers
of §10.3, the same in both consoles (``Content-Security-Policy: sandbox …; default-src 'none'``).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .federation import RoutingError

log = logging.getLogger(__name__)

NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
VIEW_CSP = ("sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; img-src data:; "
            "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
VIEW_HEADERS = {"Content-Security-Policy": VIEW_CSP, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer", "X-Frame-Options": "SAMEORIGIN"}
FEATURE = "projects/1"
#: HTTP status for error codes when the error did not carry one (errors that crossed ``hub_call`` as text).
CODE_STATUS = {"not_found": 404, "no_section": 404, "unknown_device": 404, "no_session": 404, "forbidden": 403,
               "not_member": 403, "attachment_outside_project": 403, "conflict": 409, "name_taken": 409,
               "in_other_project": 409, "agents_remote_off": 409, "archived": 409, "doc_exists": 409,
               "dir_exists": 409, "too_many_projects": 409, "too_many_members": 409, "too_many_dirs": 409,
               "too_many_docs": 409, "no_secretary": 409, "nothing_to_consolidate": 409, "nothing_to_forward": 409,
               "section_exists": 409, "rate_limited": 429, "body_too_large": 413, "doc_too_large": 413,
               "storage_full": 507, "no_gateway": 503, "gateway_timeout": 504, "gone": 409, "unknown_member": 400}
_CODED = re.compile(r"^([a-z_]{2,40}): (.*)$", re.DOTALL)

Call = Callable[[str, dict], Awaitable[Any]]
Owner = Callable[[Request], Awaitable[Any]]


def view_response(html: str) -> Response:
    """The sandboxed document page (§10.3): no script can run in it, it has no origin of its own, it loads nothing
    but ``data:`` images, and only the console's own origin may frame it."""
    return Response(html, media_type="text/html; charset=utf-8", headers=dict(VIEW_HEADERS))


def error_response(error: str, code: str, status: int | None = None, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, "code": code, **extra}, status_code=status or CODE_STATUS.get(code, 400),
                        headers=NO_STORE)


def _from_exception(exc: Exception) -> JSONResponse:
    payload = getattr(exc, "payload", None)
    if callable(payload):
        body = payload()
        return JSONResponse(body, status_code=getattr(exc, "status", None) or CODE_STATUS.get(body.get("code"), 400),
                            headers=NO_STORE)
    text = str(exc)
    match = _CODED.match(text)
    if match:
        return error_response(match.group(2), match.group(1))
    return error_response(text, "not_found" if text.startswith("unknown ") else "bad_request")


def local_call(hub: Any, *, timeout: float = 40.0) -> Call:
    """``call`` for the local console: ``hub_call project_local {op, args}`` when the gateway has ``projects/1``,
    otherwise an answer with ``code: no_gateway``. A refused operation comes back from the gateway either as a
    ``{"error", "code", "status"?}`` result or as a ``RoutingError("code: message")``; both reach the page the same
    way."""

    async def call(op: str, args: dict) -> Any:
        if not getattr(hub, "available", False) or FEATURE not in (getattr(hub, "features", None) or ()):
            return {"error": "项目需要连接云端", "code": "no_gateway", "status": 503}
        try:
            return await hub.call("project_local", {"op": op, "args": args}, timeout=timeout)
        except TimeoutError:
            return {"error": "网关没有回答", "code": "gateway_timeout", "status": 504}

    return call


class ProjectsWeb:
    def __init__(self, call: Call, owner: Owner | None = None):
        self.call = call
        self.owner = owner

    async def _authorized(self, request: Request) -> JSONResponse | None:
        if self.owner is not None:
            if await self.owner(request) is None:
                return JSONResponse({"error": "unauthorized", "code": "unauthorized"}, status_code=401,
                                    headers={**NO_STORE, "WWW-Authenticate": "Bearer"})
        elif request.method not in ("GET", "HEAD") and request.headers.get("x-anx") != "1" \
                and request.headers.get("x-mcpm") != "1":
            return error_response("missing X-ANX header", "forbidden", 403)
        return None

    async def _invoke(self, op: str, args: dict) -> tuple[Any, JSONResponse | None]:
        try:
            result = await self.call(op, args)
        except RoutingError as exc:
            return None, _from_exception(exc)
        except TimeoutError:
            return None, error_response("网关没有回答", "gateway_timeout", 504)
        if isinstance(result, dict) and "error" in result and "code" in result:
            body = dict(result)
            status = body.pop("status", None)
            return None, error_response(body.pop("error"), body.pop("code"), status if isinstance(status, int) else None,
                                        **body)
        return result, None

    async def api(self, request: Request) -> Response:
        refused = await self._authorized(request)
        if refused is not None:
            return refused
        route = request.scope.get("route_name") or ""
        params = dict(request.path_params)
        query = request.query_params
        body: dict = {}
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            raw = await request.body()
            if raw.strip():
                try:
                    body = await request.json()
                except ValueError:
                    return error_response("body must be JSON", "bad_request")
                if not isinstance(body, dict):
                    return error_response("body must be a JSON object", "bad_request")
        args: dict[str, Any] = {}
        if "pid" in params:
            args["project_id"] = params["pid"]
        op = route
        if route in ("create", "update", "dir_add", "dir_update", "member_add", "member_update", "send",
                     "doc_create", "doc_put", "doc_draft", "resume", "delete", "doc_revert"):
            args = {**body, **args}
        if route == "delete" and "confirm" in query:
            args["confirm"] = True if query["confirm"] in ("1", "true") else query["confirm"]
        if route in ("dir_update", "dir_remove"):
            args["dir_id"] = params["did"]
        elif route in ("member_update", "member_remove"):
            args["member_id"] = params["mid"]
        elif route == "messages":
            args.update({key: query[key] for key in ("before", "after", "limit", "wait", "tick") if key in query})
            if query.get("mark_read") in ("0", "false"):
                args["mark_read"] = False
        elif route == "forward":
            args["message_id"] = params["msg"]
        elif route == "search":
            args.update(q=query.get("q", ""), limit=query.get("limit") or 20)
        elif route in ("doc_get", "doc_put", "doc_revs", "doc_revert", "doc_draft", "doc_delete", "doc_view"):
            args["doc"] = params["doc"]
            if route in ("doc_get", "doc_view") and query.get("rev"):
                args["rev"] = query["rev"]
            if route == "doc_view":
                args["theme"] = query.get("theme") if query.get("theme") in ("light", "dark") else "light"
                if query.get("draft"):
                    args["draft"] = query["draft"]
        result, error = await self._invoke(op, args)
        if error is not None:
            return error
        if route == "doc_view":
            html = result.get("html") if isinstance(result, dict) else None
            if not isinstance(html, str):
                return error_response("no page", "not_found", 404)
            return view_response(html)
        status = 201 if route in ("create", "dir_add", "member_add", "send", "doc_create", "doc_draft") else 200
        return JSONResponse(result, status_code=status, headers=NO_STORE)

    def routes(self) -> list[Route]:
        def api(path: str, name: str, methods: list[str]) -> Route:
            async def endpoint(request: Request, name=name):
                request.scope["route_name"] = name
                return await self.api(request)
            return Route(path, endpoint, methods=methods, name=f"projects_{name}_{methods[0].lower()}")

        base = "/api/projects/{pid}"
        doc = base + "/docs/{doc}"
        return [
            api("/api/projects", "list", ["GET"]),
            api("/api/projects", "create", ["POST"]),
            api("/api/projects/mentions", "mentions", ["GET"]),
            api(base, "get", ["GET"]),
            api(base, "update", ["PATCH"]),
            api(base, "delete", ["DELETE"]),
            api(base + "/resume", "resume", ["POST"]),
            api(base + "/dirs", "dir_add", ["POST"]),
            api(base + "/dirs/{did}", "dir_update", ["PATCH"]),
            api(base + "/dirs/{did}", "dir_remove", ["DELETE"]),
            api(base + "/members", "member_add", ["POST"]),
            api(base + "/members/{mid}", "member_update", ["PATCH"]),
            api(base + "/members/{mid}", "member_remove", ["DELETE"]),
            api(base + "/messages", "messages", ["GET"]),
            api(base + "/messages", "send", ["POST"]),
            api(base + "/messages/{msg}/forward", "forward", ["POST"]),
            api(base + "/search", "search", ["GET"]),
            api(base + "/memory/consolidate", "memory_consolidate", ["POST"]),
            api(base + "/docs", "docs", ["GET"]),
            api(base + "/docs", "doc_create", ["POST"]),
            api(doc, "doc_get", ["GET"]),
            api(doc, "doc_put", ["PUT"]),
            api(doc, "doc_delete", ["DELETE"]),
            api(doc + "/revs", "doc_revs", ["GET"]),
            api(doc + "/revert", "doc_revert", ["POST"]),
            api(doc + "/drafts", "doc_draft", ["POST"]),
            api(doc + "/view", "doc_view", ["GET"]),
        ]
