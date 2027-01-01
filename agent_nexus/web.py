"""HTTP API and web console."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__, desktop, features, logs, wallpaper
from . import paths as anx_paths
from .registry import ICON_TYPES, RegistryError
from .supervisor import Supervisor, SupervisorError
from .ui_assets import static_dir_route, ui_route, vendor_route

STATIC_DIR = Path(__file__).parent / "static"
ACTIONS = {"start", "stop", "restart"}
#: How long a P2P request waits for a dropped gateway link to come back (a keepalive
#: timeout reconnects in a few seconds) before it gives up.
HUB_RECONNECT_WAIT_S = 10.0
TERMINAL_RECONNECT_WAIT_S = 40.0  # a terminal does not ask again by itself: outlast a gateway update
LINK_TEXT = {"updating": "网关正在更新", "reconnecting": "正在重连网关", "connecting": "正在连接网关"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
ICON_HEADERS = {
    "Cache-Control": "max-age=300",
    "X-Content-Type-Options": "nosniff",
    # An SVG opened directly would otherwise run its scripts with the
    # console's origin, which is allowed to start and kill processes.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}

#: what a file of another device may be shown as in a page (the server desktop's 文件)
INLINE_FILES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
                ".ico": "image/x-icon", ".avif": "image/avif", ".svg": "image/svg+xml", ".pdf": "application/pdf"}

log = logging.getLogger(__name__)


class LocalOnly:
    """Same-machine, same-origin use only.

    The console starts and kills processes, and binding to 127.0.0.1 does not
    stop a web page in the user's browser from sending requests to localhost
    (DNS rebinding can even make them look same-origin). So the Host header
    must be a loopback name, and state-changing requests must carry
    ``X-ANX: 1`` (or the legacy ``X-MCPM: 1``) - a custom header forces a CORS
    preflight this server never approves - plus, when the browser sends one, a
    matching Origin.
    """

    def __init__(self, app: Any, host: str, port: int, mcp_path: str | None = "/mcp"):
        self.app = app
        self.hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]", host)}
        #: the 本机 MCP's path: MCP clients send no X-ANX, so its own, stricter guard decides there
        #: (agent_nexus.local_mcp.LocalMcp.guard: loopback peer, exact loopback Host, Origin, JSON only)
        self.mcp_paths = {mcp_path, mcp_path + "/", mcp_path + "/self", mcp_path + "/peers"} if mcp_path else set()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            origin = headers.get("origin")
            if headers.get("host") not in self.hosts or (origin and origin.split("://", 1)[-1] not in self.hosts):
                await send({"type": "websocket.close", "code": 1008})
                return
        if scope["type"] == "http" and scope.get("path") not in self.mcp_paths and not (
                self.mcp_paths and scope.get("path", "").startswith("/mcp/peer-run/")):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            reason = self._reject(scope["method"], headers)
            if reason:
                await PlainTextResponse(reason, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _reject(self, method: str, headers: dict[str, str]) -> str | None:
        if headers.get("host") not in self.hosts:
            return "forbidden: unexpected Host header"
        if method not in SAFE_METHODS:
            if headers.get("x-anx") != "1" and headers.get("x-mcpm") != "1":
                return "forbidden: missing X-ANX header"
            origin = headers.get("origin")
            if origin and origin.split("://", 1)[-1] not in self.hosts:
                return "forbidden: foreign Origin"
        return None


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, SupervisorError) and str(exc).startswith("unknown "):
        status = 404
    elif isinstance(exc, RegistryError):
        status = 400
    else:
        status = 409
    return JSONResponse({"error": str(exc)}, status_code=status)


def _bounded_int(raw: str | None, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(raw))) if raw is not None else default
    except ValueError:
        return default


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def manager_info(sup: Supervisor) -> dict[str, Any]:
    return {
        # Both keys: the legacy desktop shell waits for "mcpm" before it shows the console.
        "anx": __version__,
        "mcpm": __version__,
        "root": str(sup.cfg.root),
        "config": str(sup.cfg.path),
        "config_exists": sup.cfg.path.exists(),
        "scan": sup.cfg.scan,
        "url": sup.cfg.base_url,
        "platform": sys.platform,
        "pid": sup.pid,  # the process whose end is the end of all of it (guard.py)
        "frozen": anx_paths.is_frozen(),
        "builtins": sup.cfg.builtins,
        "tray_visible": bool(getattr(sup, "tray_visible", False)),
        # The core is the system service (Ubuntu root / Windows LocalSystem): it starts with the
        # machine and its windows are per user; quitting it only restarts it.
        "system_service": _system_service(),
    }


def _system_service() -> bool:
    from . import accounts
    try:
        return accounts.switching_supported()
    except Exception:
        return False


def build_app(sup: Supervisor, request_exit: Callable[..., None] | None = None, lifecycle: Any = None) -> LocalOnly:
    cloud_status: dict[str, Any] = {"state": "disabled"}
    from .wait_urls import install_log_redaction
    install_log_redaction()  # wait URL tokens (/wait/<token>) never reach an access log
    # The tray shows the gateway link as its green / grey dot (decision D7).
    sup.cloud_status = cloud_status
    from .agent import HubLink
    from . import join as joining
    hub = HubLink()  # device -> gateway requests (hub_call/1), across reconnects
    from . import storage_policy
    storage = storage_policy.Storage(sup.cfg.root)
    hub.storage_policy = storage
    #: The cloud link task; joining or leaving a gateway restarts it (design §11.5).
    link: dict[str, Any] = {"task": None}

    async def connector():
        from . import agent as agent_module
        while True:
            try:
                if sup.cfg.path.exists():
                    await agent_module.run_configured_agent(sup.cfg.root, cloud_status, hub=hub)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # This used to end the agent silently: the tray kept
                # running while the machine stayed offline for good.
                cloud_status.update(state="error", error=type(exc).__name__)
                log.exception("cloud agent stopped (%s); restarting it in 30s", type(exc).__name__)
                await asyncio.sleep(30)

    async def stop_link() -> None:
        task = link.get("task")
        link["task"] = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait((task,), timeout=15)

    async def restart_link() -> None:
        await stop_link()
        cloud_status.clear()  # the tray holds this very dict
        cloud_status["state"] = "connecting"
        link["task"] = asyncio.create_task(connector())

    from . import auto_update
    from .local_mcp_busy import LocalMcpBusy
    hub.update_mcp_activity = LocalMcpBusy()

    def update_busy(*, strict: bool = False) -> list[str]:
        return auto_update.busy_reasons(agents=agents_state.get("hub"), remote=p2p_state.get("hub"),
                                        terminals=terminals, copies=copy_jobs, pulls=getattr(hub, "local_copy_pull", None),
                                        share=file_share, system=server_desktop,
                                        transfers=lambda: file_moves["n"] + server_copies.running() + (clips.busy() if clips is not None else 0), mcp_local=local_mcp,
                                        mcp_gateway=hub.update_mcp_activity, strict=strict)

    @asynccontextmanager
    async def lifespan(_app):
        await peer_runtime.boot()
        link["task"] = asyncio.create_task(connector())
        tasks = []
        # Installing can restart this device; wait while one of its local activity sources is busy.
        tasks.append(asyncio.create_task(auto_update.loop(sup.cfg.root, busy=update_busy)))
        tasks.append(asyncio.create_task(port_maps.watch()))
        if lifecycle is not None:
            tasks.append(asyncio.create_task(lifecycle.beat_loop()))
        mcp_link.start()  # the agent-nexus entries: shortly after start, then every 6 hours
        if agents_state.get("hub") is not None:
            agents_state["hub"].start()  # sweeps old temp folders now and every few hours
        if screens is not None and screens.service is not None:
            screens.begin()  # this computer's screen can be asked for from now on
        if sys.platform == "win32":
            from . import accounts as anx_accounts
            if anx_accounts.switching_supported():
                tasks.append(asyncio.create_task(follow_active_session()))
        try:
            yield
        finally:
            await peer_runtime.stop()
            if link.get("task") is not None:
                tasks.append(link["task"])
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await server_copies.close()
            if clips is not None:
                with contextlib.suppress(Exception):
                    await clips.close()
            if copy_jobs is not None:
                with contextlib.suppress(Exception):
                    await copy_jobs.close()  # running copies end as "interrupted" (re-running resumes them)
            if agents_state.get("hub") is not None:
                with contextlib.suppress(Exception):
                    agents_state["hub"].close()  # no agent CLI outlives the manager
            mcp_link.close()
            port_maps.clear()
            await system_links.close()
            if server_desktop is not None:
                server_desktop.close()
            # No orphaned tunnel processes after the manager exits.
            if p2p_state.get("sidecar") is not None:
                with contextlib.suppress(Exception):
                    await p2p_state["sidecar"].stop()
            if p2p_state.get("connector") is not None:
                p2p_state["connector"].close()
            if p2p_state.get("daemon") is not None:
                p2p_state["daemon"].close()
            if p2p_state.get("hub") is not None:
                with contextlib.suppress(Exception):
                    await p2p_state["hub"].close()
            if screens is not None:
                with contextlib.suppress(Exception):
                    await screens.stop()

    def link_note() -> str | None:
        """Why the gateway is away just now ("updating", "reconnecting", "connecting"), for a link that heals by
        itself; None while it is up, or when there is none to wait for."""
        if hub.available or cloud_status.get("state") in (None, "disabled", "revoked", "connected"):
            return None
        if cloud_status.get("updating"):
            return "updating"
        if hub.gateway_id:
            return "reconnecting"
        return None if cloud_status.get("error") else "connecting"

    def cloud_view(info: dict) -> dict:
        """``GET /api/cloud`` (docs/ui-spec.md §4.3): the live link plus what is configured."""
        live = cloud_status.get("state", "disabled")
        state, note = live, link_note()
        if live != "revoked" and (not info["joined"] or live == "disabled"):
            state = "not_joined"
        elif live == "disconnected":
            brief = note and time.time() - cloud_status.get("down_since", 0) < 60
            state = "error" if cloud_status.get("error") not in (None, "") and not brief else "connecting"
        return {**cloud_status, **info, "state": state, "link_state": live, "link": note,
                "features": cloud_status.get("gateway_features", []), "display_name": cloud_status.get("display_name"),
                "hostname": joining.local_hostname()}

    async def cloud_info(_request):
        return JSONResponse(cloud_view(await run_in_threadpool(joining.describe, sup.cfg.root)))

    async def cloud_join(request: Request) -> JSONResponse:
        """``POST /api/cloud/join {invite, agent_id?}``: redeem an invite and restart the link (design §11.5)."""
        body = await json_body(request)
        if body is None or not isinstance(body.get("invite"), str):
            return JSONResponse({"error": "需要邀请码", "code": "invalid_invite"}, status_code=400)
        agent_id = body.get("agent_id") if isinstance(body.get("agent_id"), str) and body.get("agent_id").strip() else None
        live = cloud_status.get("state")
        # A link that is up (or trying) must be left first; a revoked or broken one is simply replaced.
        replace = live not in ("connected", "connecting")
        try:
            result = await run_in_threadpool(lambda: joining.join(sup.cfg.root, body["invite"],
                                                                  agent_id=agent_id and agent_id.strip(),
                                                                  replace=replace))
        except joining.JoinError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        hub.forget()
        await restart_link()
        for _ in range(40):  # report the first outcome of the new link (connected, revoked, error)
            if cloud_status.get("state") not in ("connecting", None):
                break
            await asyncio.sleep(0.25)
        info = await run_in_threadpool(joining.describe, sup.cfg.root)
        return JSONResponse({**cloud_view(info), **result, "state": cloud_view(info)["state"]})

    async def cloud_leave(_request: Request) -> JSONResponse:
        try:
            await run_in_threadpool(joining.leave, sup.cfg.root)
        except joining.JoinError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        await stop_link()
        hub.forget()
        cloud_status.clear()
        cloud_status["state"] = "disabled"
        return JSONResponse({"state": "not_joined"})

    from .lock import Lock, LockError
    from . import remote
    from .term_sessions import GONE_CODE, TerminalSessions

    lock = Lock(sup.cfg.root)

    async def report_lock() -> None:
        from .features import REMOTE
        if hub.available and REMOTE in hub.features:
            with contextlib.suppress(Exception):
                await hub.call("lock_report", {"locked": lock.locked}, timeout=10)

    hub.on_attach.append(report_lock)

    # -- 本机 MCP (local_mcp.py) and the agent-nexus entry in the CLIs' own config (agents/mcp_link.py) --
    from .local_mcp import LocalMcp
    from .agents import mcp_link as mcp_link_mod
    local_mcp = LocalMcp(sup.cfg, cloud_status, hub, lock)

    async def storage_settings(request: Request) -> JSONResponse:
        if (not peer_runtime._private(request) or request.headers.get("host") not in local_mcp.hosts
                or (request.headers.get("origin") and request.headers["origin"] not in local_mcp.origins)):
            return peer_runtime.response({"error": "只能在本机设置存储目录"}, 403)
        from . import accounts
        from .lock import LockError
        try:
            lock.require_unlocked()
            if request.method == "PUT":
                if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    return peer_runtime.response({"error": "需要 JSON"}, 415)
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > 16384:
                        return peer_runtime.response({"error": "目录设置太长"}, 413)
                    body.extend(chunk)
                await asyncio.to_thread(storage.save, json.loads(body))
            account = accounts.effective(sup.cfg.root, "terminal")
            return peer_runtime.response(await asyncio.to_thread(storage.view, getattr(account, "home", None)
                                                                or Path.home(), account))
        except LockError as exc:
            return peer_runtime.response(exc.body(), exc.status)
        except (ValueError, OSError) as exc:
            return peer_runtime.response({"error": str(exc) if isinstance(exc, storage_policy.StorageError)
                                          else "存储目录无法保存", "code": "storage_invalid"}, 400)

    from .peer_console import PEER_MCP, PeerRuntime
    peer_runtime = PeerRuntime(sup.cfg.root, local_mcp, lock)

    def link_accounts() -> list:
        from . import accounts as anx_accounts
        if anx_accounts.switching_supported():
            account = anx_accounts.effective(sup.cfg.root, "terminal")
            return [account] if account is not None else [None]
        return [None]

    def link_definitions() -> dict:
        from .agents import registry as agents_registry
        try:
            return agents_registry.definitions(agents_registry.load_config(sup.cfg.root))
        except Exception:  # noqa: BLE001
            return agents_registry.definitions()

    def gateway_host() -> str:
        from urllib.parse import urlsplit
        cloud = joining.cloud_config(sup.cfg.root)
        url = cloud.get("url") if isinstance(cloud.get("url"), str) else ""
        with contextlib.suppress(Exception):
            url = joining.hub_url(url) or url
        return (urlsplit(url).hostname or "").lower() if url else ""

    mcp_link = mcp_link_mod.MCPLink(sup.cfg.root, local_mcp=local_mcp, accounts=link_accounts,
                                    definitions=link_definitions, gateway_host=gateway_host)
    local_mcp.listeners.append(lambda: mcp_link.soon("local mcp state"))

    async def link_on_attach() -> None:
        mcp_link.soon("gateway connected")
    hub.on_attach.append(link_on_attach)

    async def mcp_local_api(request: Request) -> JSONResponse:
        """``GET|PUT /api/mcp/local``: the 本机 MCP's switches, URL, state and each CLI's connector."""
        if request.method == "PUT":
            if local_mcp.settings["peers"] == "accounts" and \
                    not await run_in_threadpool(local_mcp.peer_allowed, request.scope):
                # "accounts" limits the 本机 MCP to some local accounts: another account must not just switch it
                # back to "any" (the rest of the console stays open to every local account, docs/design.md)
                return JSONResponse({"error": "这个账户不能修改本机 MCP 的设置（mcp_local.peers = accounts）",
                                     "code": "forbidden_account"}, status_code=403)
            body = await json_body(request)
            if body is None:
                return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
            changes = {}
            for key in ("enabled", "auto_config", "extended_wait"):
                if key in body:
                    if not isinstance(body[key], bool):
                        return JSONResponse({"error": f"{key} must be true or false"}, status_code=400)
                    changes[key] = body[key]
            if "peers" in body:
                if body["peers"] not in ("any", "accounts"):
                    return JSONResponse({"error": "peers must be any or accounts"}, status_code=400)
                changes["peers"] = body["peers"]

            def save() -> dict:
                from . import paths as anx_paths
                data = anx_paths.read_config(sup.cfg.root) if sup.cfg.path.exists() else {}
                section = dict(data.get("mcp_local") or {}) if isinstance(data.get("mcp_local"), dict) else {}
                section.update(changes)
                data["mcp_local"] = section
                target = sup.cfg.write_path
                temporary = target.with_suffix(".json.mcp.tmp")
                temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                temporary.replace(target)
                return section
            try:
                sup.cfg.mcp_local = await run_in_threadpool(save)
            except OSError as exc:
                return JSONResponse({"error": f"无法保存设置：{exc}"}, status_code=500)
            mcp_link.soon("settings")
        view = local_mcp.status()
        try:
            view["clis"] = await mcp_link.status()
        except Exception as exc:  # noqa: BLE001
            log.warning("mcp link status failed: %s", exc)
            view["clis"] = []
        return JSONResponse(view)

    async def mcp_local_unlink(_request: Request) -> JSONResponse:
        """``POST /api/mcp/local/unlink``: the uninstaller -- remove every entry we wrote (as each CLI's user) and
        add none again while this process runs."""
        done = await mcp_link.unlink_all(suspend=True)
        return JSONResponse({"removed": [{k: d.get(k) for k in ("kind", "ok", "path", "error")} for d in done]})

    async def mcp_local_clis(request: Request) -> JSONResponse:
        """``POST /api/mcp/local/clis {kind, account?, action, force?}``: 接入 / 移除 / 重新检测 / 我已连接."""
        body = await json_body(request)
        if body is None or not isinstance(body.get("kind"), str) or not isinstance(body.get("action"), str):
            return JSONResponse({"error": "kind and action are required"}, status_code=400)
        account = body.get("account") if isinstance(body.get("account"), str) else None
        result = await mcp_link.action(body["kind"], account, body["action"], force=body.get("force") is True)
        status = int(result.pop("status", 200)) if "error" in result else 200
        return JSONResponse(result, status_code=status)

    # -- the CLI config editor (设置 → CLI 配置文件; agents/cli_config.py) ------------------------------------
    from .agents import cli_config
    CONFIG_STATUS = {"invalid": 400, "bad_op": 400, "stale": 409, "unknown_file": 404, "bad_backup": 404,
                     "unknown_account": 404, "too_large": 413, "not_utf8": 415, "forbidden_account": 403}

    async def config_gate(request: Request) -> JSONResponse | None:
        """These files hold the account's tokens, and config.toml runs commands: only the accounts the 本机 MCP
        trusts (core user, run-as accounts, the logged-in user), whatever mcp_local.peers says, and only when the
        console listens on loopback."""
        from .local_mcp import is_loopback
        if not is_loopback(getattr(sup.cfg, "host", "127.0.0.1")):
            return JSONResponse({"error": "只在控制台监听本机地址时可用", "code": "exposed"}, status_code=403)
        if not await run_in_threadpool(local_mcp.peer_allowed, request.scope):
            return JSONResponse({"error": "这个账户不能查看或修改 CLI 配置文件", "code": "forbidden_account"},
                                status_code=403)
        return None

    def config_account(name: Any) -> tuple[bool, Any]:
        for account in mcp_link._accounts():
            if name in (None, "", mcp_link.account_name(account)):
                return True, account
        return False, None

    def config_answer(result: dict) -> JSONResponse:
        if result.get("ok") is False:
            return JSONResponse(result, status_code=CONFIG_STATUS.get(str(result.get("code")), 500))
        return JSONResponse(result)

    async def config_call(account: Any, op: str, file_id: str, **kwargs: Any) -> dict:
        return await run_in_threadpool(lambda: cli_config.run_as(account, op, file_id, **kwargs))

    async def cli_config_list(request: Request) -> JSONResponse:
        """``GET /api/cli-config``: every editable file of every run-as account (no content)."""
        refused = await config_gate(request)
        if refused is not None:
            return refused
        rows = []
        for account in mcp_link._accounts():
            name = mcp_link.account_name(account)
            for file_id, (label_text, fmt) in cli_config.FILES.items():
                info = await config_call(account, "read", file_id)
                rows.append({"id": file_id, "label": label_text, "format": fmt, "account": name,
                             "readonly_default": file_id in cli_config.READONLY_DEFAULT,
                             **{key: info.get(key) for key in ("ok", "path", "exists", "size", "mtime", "too_large",
                                                               "error")}})
        return JSONResponse({"files": rows})

    async def cli_config_file(request: Request) -> JSONResponse:
        """``GET /api/cli-config/file?id&account``: the text; ``PUT {id, account, text, base_sha256}``: save it."""
        refused = await config_gate(request)
        if refused is not None:
            return refused
        if request.method == "GET":
            body = dict(request.query_params)
        else:
            body = await json_body(request)
            if body is None or not isinstance(body.get("text"), str):
                return JSONResponse({"error": "text is required", "code": "bad_request"}, status_code=400)
        file_id = body.get("id")
        if file_id not in cli_config.FILES:
            return JSONResponse({"error": "不认识的配置文件", "code": "unknown_file"}, status_code=404)
        found, account = config_account(body.get("account"))
        if not found:
            return JSONResponse({"error": "不认识的账户", "code": "unknown_account"}, status_code=404)
        if request.method == "GET":
            return config_answer(await config_call(account, "read", file_id))
        result = await config_call(account, "save", file_id, text=body["text"],
                                   base_sha256=body.get("base_sha256") or None)
        log.info("cli config: saved %s for %s (%s bytes)", file_id, mcp_link.account_name(account), len(body["text"]))
        return config_answer(result)

    async def cli_config_preview(request: Request) -> JSONResponse:
        """``POST /api/cli-config/preview {id, account, text | backup, base_sha256}``: valid? the diff; stale?"""
        refused = await config_gate(request)
        if refused is not None:
            return refused
        body = await json_body(request)
        if body is None or body.get("id") not in cli_config.FILES:
            return JSONResponse({"error": "不认识的配置文件", "code": "unknown_file"}, status_code=404)
        found, account = config_account(body.get("account"))
        if not found:
            return JSONResponse({"error": "不认识的账户", "code": "unknown_account"}, status_code=404)
        current = await config_call(account, "read", body["id"])
        if current.get("ok") is False:
            return config_answer(current)
        if isinstance(body.get("backup"), str):
            loaded = await config_call(account, "backup_text", body["id"], backup=body["backup"])
            if loaded.get("ok") is False:
                return config_answer(loaded)
            text = loaded["text"]
        elif isinstance(body.get("text"), str):
            text = body["text"]
        else:
            return JSONResponse({"error": "text or backup is required", "code": "bad_request"}, status_code=400)
        checked = cli_config.validate(body["id"], text)
        old = current.get("text") or ""
        return JSONResponse({"valid": checked["ok"], "error": checked["error"], "line": checked["line"],
                             "col": checked["col"], "warning": checked["warning"],
                             "diff": cli_config.diff(old, text, current.get("path") or ""),
                             "changed": old != text.replace("\r\n", "\n"),
                             "stale": (body.get("base_sha256") or None) != current.get("sha256"),
                             "sha256": current.get("sha256")})

    async def cli_config_backups(request: Request) -> JSONResponse:
        """``GET /api/cli-config/backups?id&account``; ``POST /api/cli-config/restore {id, account, backup,
        base_sha256}``."""
        refused = await config_gate(request)
        if refused is not None:
            return refused
        body = dict(request.query_params) if request.method == "GET" else (await json_body(request) or {})
        if body.get("id") not in cli_config.FILES:
            return JSONResponse({"error": "不认识的配置文件", "code": "unknown_file"}, status_code=404)
        found, account = config_account(body.get("account"))
        if not found:
            return JSONResponse({"error": "不认识的账户", "code": "unknown_account"}, status_code=404)
        if request.method == "GET":
            return config_answer(await config_call(account, "backups", body["id"]))
        if not isinstance(body.get("backup"), str):
            return JSONResponse({"error": "backup is required", "code": "bad_request"}, status_code=400)
        result = await config_call(account, "restore", body["id"], backup=body["backup"],
                                   base_sha256=body.get("base_sha256") or None)
        log.info("cli config: restored %s for %s", body["id"], mcp_link.account_name(account))
        return config_answer(result)

    async def cli_path_api(request: Request) -> JSONResponse:
        """``GET|POST /api/cli-path {action: link|unlink}``: ``anx`` in the owner's own terminals (macOS; Windows and
        the deb put it on PATH at install)."""
        from . import owner_cli
        if not owner_cli.supported():
            return JSONResponse({"supported": False, "platform": sys.platform})
        if request.method == "POST":
            body = await json_body(request) or {}
            if body.get("action") not in ("link", "unlink"):
                return JSONResponse({"error": "action must be link or unlink"}, status_code=400)
            action = owner_cli.link if body["action"] == "link" else owner_cli.unlink
            result = await run_in_threadpool(action, sup.cfg.root)
            if not result.get("ok"):
                return JSONResponse(result, status_code=409)
        view = await run_in_threadpool(owner_cli.status, sup.cfg.root)
        return JSONResponse(view)

    def lock_error(exc: LockError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status)

    async def device_admin(args: dict) -> JSONResponse:
        """The console's device page, served by the gateway (``hub_call device_admin``)."""
        from .federation import RoutingError
        if args.get("op") not in ("list", "topology"):  # reading is fine while locked
            try:
                lock.require_unlocked()  # 锁定: this client may be operated on, not operate on others
            except LockError as exc:
                return lock_error(exc)
        if not hub.available:
            return JSONResponse({"error": "the gateway is not connected or does not support device administration"},
                                status_code=409)
        try:
            return JSONResponse(await hub.call("device_admin", args))
        except RoutingError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except asyncio.TimeoutError:
            return JSONResponse({"error": "the gateway did not answer"}, status_code=504)

    async def local_active_exec(request: Request, *, self_only=False) -> JSONResponse:
        from ipaddress import ip_address
        from .federation import RoutingError

        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        #: one call of the list, whole (its input and its output)
        event = {"event": request.query_params["event"][:80]} if request.query_params.get("event") else {}
        def error(status, code):
            return JSONResponse({"error": code, "code": code}, status_code=status, headers=headers)
        try:
            loopback = request.client is not None and ip_address(request.client.host).is_loopback
        except ValueError:
            loopback = False
        origin = request.headers.get("origin")
        expected_origin = str(request.base_url).rstrip("/")
        if (not loopback or request.headers.get("x-anx") != "1"
                or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                or (origin and origin != expected_origin)):
            return error(403, "active_exec_denied")
        try:
            lock.require_unlocked()
        except LockError:
            return error(403, "active_exec_denied")
        if self_only:
            from .local_mcp import is_loopback
            if (not is_loopback(sup.cfg.host) or request.headers.get("host") not in local_mcp.hosts
                    or cloud_status.get("state") == "revoked"):
                return error(403, "active_exec_denied")
            if local_mcp.settings["peers"] == "accounts" and not await run_in_threadpool(local_mcp.peer_allowed, request.scope):
                return error(403, "active_exec_denied")
            if lock.locked:
                return error(403, "active_exec_denied")
            if not local_mcp.settings["enabled"]:
                return error(503, "active_exec_unavailable")
            ident, name = self_device()
            if event:
                found = local_mcp.activity.detail(event["event"])
                return JSONResponse(found, headers=headers) if found else error(404, "event_gone")
            return JSONResponse({**local_mcp.activity.payload(ident, name), "remote": [
                {"id": row["id"], "service": row["service"], "age_ms": round(row["age_s"] * 1000), "way": {},
                 "target_device_id": ident, "target_device_label": name,
                 "caller_device_id": row["caller"], "caller_device_label": row["name"]} for row in visits()]}, headers=headers)
        binding = hub.connection_id
        if not binding or not hub.available:
            return error(503, "active_exec_unavailable")
        try:
            reply = await hub.call("active_mcp_connections", {**request.path_params, **event}, timeout=5)
        except (RoutingError, asyncio.TimeoutError):
            return error(503, "active_exec_unavailable")
        try:
            lock.require_unlocked()
        except LockError:
            return error(403, "active_exec_denied")
        if not hub.available or binding != hub.connection_id:
            return error(503, "active_exec_unavailable")
        if not isinstance(reply, dict):
            return error(503, "active_exec_unavailable")
        status = reply.get("status")
        if status == 200 and isinstance(reply.get("data"), dict):
            return JSONResponse(reply["data"], headers=headers)
        if status == 403:
            return error(403, "active_exec_denied")
        if status == 404:
            return error(404, "event_gone" if event else "device_not_found")
        return error(503, "active_exec_unavailable")

    def self_device():
        ident = joining.cloud_config(sup.cfg.root).get("agent_id")
        return (ident if isinstance(ident, str) and ident else "local-self"), joining.local_hostname()

    async def self_active_exec(request: Request) -> JSONResponse:
        return await local_active_exec(request, self_only=True)

    listed: dict[str, Any] = {}  # the last answer of list_devices, shown while the link to that gateway is away

    async def list_devices(_request: Request) -> JSONResponse:
        from .local_mcp import is_loopback
        gateway = hub.gateway_id
        self_enabled = (local_mcp.settings["enabled"] and is_loopback(sup.cfg.host)
                        and not lock.locked and cloud_status.get("state") != "revoked")
        response = await device_admin({"op": "list", "include_offline": True}) if hub.available else None
        if not hub.available:  # (or it went while the gateway was asked)
            note = link_note()
            if note and gateway and listed.get("gateway_id") == gateway:
                body = {key: value for key, value in listed.items() if key not in ("active_exec_local", "owner_exec_origin")}
            else:
                ident, name = self_device()
                body = {"devices": [{"device_id": ident, "display_name": name, "hostname": name,
                                     "self": True, "online": True}], "gateway_id": None, "remote": False}
            if note:
                body["link"] = note
            return JSONResponse({**body, "active_exec_self": self_enabled, "lock": lock.state()},
                                headers={"Cache-Control": "no-store"})
        if response.status_code != 200:
            return response
        body = json.loads(response.body)
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        for device in body.get("devices", []):
            device["self"] = device.get("device_id") == me or device.get("agent_id") == me
        body["lock"] = lock.state()
        body["active_exec_self"] = self_enabled and not body["lock"].get("locked")
        from .features import REMOTE
        body["remote"] = REMOTE in hub.features
        # Never attach another gateway's identity to a preceding gateway's list.
        same = gateway is not None and gateway == hub.gateway_id
        body["gateway_id"] = gateway if same else None
        # Owner records stay on the gateway. Publish a navigation hint, not credentials,
        # only for the same authenticated gateway that produced this catalog.
        if same and body.pop("active_exec_shares", False) is True:
            body["owner_exec_origin"] = hub.gateway_origin
        else:
            body.pop("active_exec_shares", None)
            body.pop("owner_exec_origin", None)
        if not same or body["lock"].get("locked"):
            body.pop("active_exec_local", None)
        listed.clear()
        if same:
            listed.update(body)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def network_topology(_request: Request) -> JSONResponse:
        """Every device's links as the gateway sees them (``links/1``): the 设备 page's 全网 view."""
        from .features import LINKS
        if hub.available and LINKS not in hub.features:
            return JSONResponse({"error": "网关版本较旧，还不能汇总全网连接", "code": "unsupported_gateway"}, status_code=409)
        response = await device_admin({"op": "topology"})
        if response.status_code != 200:
            return response
        body = json.loads(response.body)
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        for device in body.get("devices", []):
            device["self"] = device.get("device_id") == me or device.get("agent_id") == me
        return JSONResponse(body)

    # -- 锁定 and operating on other devices (private-network model, remote/1) --
    async def lock_api(request: Request) -> JSONResponse:
        if request.method == "GET":
            return JSONResponse(lock.state())
        body = await json_body(request) or {}
        try:
            if request.method == "PUT":  # /api/lock/password
                state = await run_in_threadpool(lock.set_password, body.get("new") or None, body.get("current") or None)
            elif body.get("action") == "lock":
                state = await run_in_threadpool(lock.lock)
            elif body.get("action") == "unlock":
                state = await run_in_threadpool(lock.unlock, body.get("password") or None)
            else:
                return JSONResponse({"error": "action must be lock or unlock"}, status_code=400)
        except LockError as exc:
            return lock_error(exc)
        port_identity["checked"] = -1.0
        peer_runtime.ports.lock_checked = -1.0
        if state["locked"]:
            port_maps.clear()
            peer_runtime.ports.clear()
        await report_lock()
        return JSONResponse(state)

    # -- 执行账户: who plugins and remote terminals run as, when the core is root (accounts.py) --
    def restart_running_plugins() -> None:
        """Running plugins start again as the account they should run as now."""
        for name in list(sup.specs):
            try:
                if sup.running(name):
                    sup.restart(name)
            except Exception as exc:  # one plugin failing must not stop the rest
                log.warning("restart %s after the account change: %s", name, exc)

    async def follow_active_session() -> None:
        """Windows system service: plugins follow the logged-on user (log on, log off, switch user)."""
        from . import accounts as anx_accounts, winsession
        last = await asyncio.to_thread(winsession.user_session)
        if last is not None:  # an update closed the windows: bring back the user's
            await asyncio.to_thread(winsession.ensure_window, os.environ.get("ANX_GUI_EXE"), last["uid"])
        while True:
            await asyncio.sleep(5)
            try:
                now = await asyncio.to_thread(winsession.user_session)
                if (now or {}).get("uid") != (last or {}).get("uid"):
                    log.info("the active session changed (%s -> %s)", (last or {}).get("user"), (now or {}).get("user"))
                    last = now
                    if anx_accounts.configured(sup.cfg.root).get("mcp", anx_accounts.ACTIVE).upper() != "SYSTEM":
                        await run_in_threadpool(restart_running_plugins)
            except Exception as exc:
                log.warning("following the active session: %s", exc)

    async def accounts_api(request: Request) -> JSONResponse:
        from . import accounts as anx_accounts
        if request.method == "PUT":
            if not anx_accounts.switching_supported():
                return JSONResponse({"error": "只有以系统服务（root）运行的 Linux 核心可以切换执行账户"}, status_code=409)
            body = await json_body(request) or {}
            changes = {key: body[key] for key in ("default", *anx_accounts.PURPOSES) if key in body}
            try:
                before = anx_accounts.configured(sup.cfg.root)
                after = await run_in_threadpool(anx_accounts.save, sup.cfg.root, changes)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            if before.get("mcp") != after.get("mcp"):
                await run_in_threadpool(restart_running_plugins)  # running plugins move to the new account now
        return JSONResponse({"supported": anx_accounts.switching_supported(),
                             "accounts": anx_accounts.configured(sup.cfg.root),
                             "users": await run_in_threadpool(anx_accounts.local_users)})

    #: device id -> (monotonic time, its shells and CLIs): the 终端 page shows them at once and
    #: they are refreshed behind it (through the gateway: a round trip abroad and back)
    terminal_infos: dict[str, tuple[float, dict]] = {}

    async def remote_terminal_info(request: Request) -> JSONResponse:
        import time as _time
        try:
            lock.require_unlocked()
            device_id = request.path_params["device_id"]
            if device_id.startswith("peer."):
                path = peer_path(device_id, request)
                return peer_runtime.response(await path.peer_service.probe(path.network, path.target, "terminal_info"))
            refresh = request.query_params.get("refresh") == "1"
            prefetch_ticket(device_id, "terminal")  # the page opens its socket next
            connector = p2p_state["connector"]
            link = connector.links.get(device_id) if connector is not None else None
            mesh = p2p_state.get("mesh")
            if (link is None or not link.alive) and mesh is not None and mesh.preferred():
                prefetch_ticket(mesh.preferred()[0], "relay")  # likely through the home relay

            async def fetch() -> dict:
                info = await remote.terminal_info(sup.cfg.root, device_id, refresh=refresh)
                terminal_infos[device_id] = (_time.monotonic(), info)
                return info

            cached = terminal_infos.get(device_id)
            if cached is not None and not refresh and _time.monotonic() - cached[0] < 600:
                if _time.monotonic() - cached[0] > 30:
                    task = asyncio.ensure_future(fetch())
                    task.add_done_callback(lambda done: done.cancelled() or done.exception())
                return JSONResponse(cached[1])
            return JSONResponse(await fetch())
        except LockError as exc:
            return lock_error(exc)
        except remote.RemoteError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        except PeerError as exc:
            return peer_runtime.response({"error": str(exc)}, 409)

    #: terminals belong to the core, not to the page showing them: a tab moves between windows (term_sessions.py)
    terminal_sessions = TerminalSessions()

    async def remote_terminal_socket(socket) -> None:
        await socket.accept()
        try:
            lock.require_unlocked()
        except LockError as exc:
            await socket.send_text(json.dumps({"type": "error", "error": exc.message}, ensure_ascii=False))
            await socket.close(code=4423)
            return
        device_id = socket.path_params["device_id"]
        query = dict(socket.query_params)
        taken = query.pop("session", None)
        if taken is not None:  # another page takes over a running terminal
            session = terminal_sessions.get(taken, device_id)
            if session is None:
                await socket.send_text(json.dumps({"type": "gone"}))
                await socket.close(code=GONE_CODE)
                return
            await session.attach(socket)
            return
        session = terminal_sessions.open(device_id, cols=query.get("cols"), rows=query.get("rows"))
        if device_id.startswith("peer."):
            try:
                path = peer_path(device_id, socket)
            except PeerError:
                path = None
            session.start(lambda local: bridge_peer_terminal(local, path, query))
        else:
            session.start(lambda local: bridge_terminal(local, device_id, query))
        await session.attach(socket)

    async def bridge_peer_terminal(local, path, query: dict) -> None:
        try:
            if path is None:
                raise OSError("no path")
            await remote.p2p_terminal(local, path, "", query, "独立组网")
        except (PeerError, OSError, asyncio.TimeoutError):
            await local.send_text(json.dumps({"type": "error", "error": "独立终端不可用或未授权"}, ensure_ascii=False))
            await local.close(code=4404)

    async def bridge_terminal(local, device_id: str, query: dict) -> None:
        """One terminal on ``device_id`` for ``local`` (a term_sessions.TerminalSession), until either side ends."""
        # A detached central viewer belongs to the selected enrollment, including on reconnect.
        binding = query.pop("gateway_id", None)

        async def current_viewer(wait: bool = False):
            try:
                if binding is not None:
                    same_gateway(binding)
                    if wait:
                        await gateway_ready(TERMINAL_RECONNECT_WAIT_S)
                        same_gateway(binding)
                return True
            except remote.RemoteError as exc:
                await local.send_text(json.dumps({"type": "error", "error": exc.message}, ensure_ascii=False))
                await local.close(code=4409 if exc.code == "gateway_changed" else 4404)
                return False

        if not hub.available and link_note():
            await local.send_bytes(f"\x1b[2m{LINK_TEXT[link_note()]}…\x1b[0m\r\n".encode())
        if not await current_viewer(wait=True):
            return
        relay_note = "网关中转"
        connector = p2p_state["connector"]
        if connector is not None and query.get("route") != "relay":
            # Direct first (or through a relay device), then the gateway relay.
            try:
                with contextlib.ExitStack() as holds:
                    async def reach():
                        if binding is not None:
                            same_gateway(binding)
                        path, route, ticket = await p2p_link(device_id, "terminal")
                        holds.close()  # after a drop: the link in use is the new one
                        holds.enter_context(connector.hold(device_id))
                        return path, route, ticket, connector.udp_port_for(device_id)
                    path, route, ticket, udp_port = await reach()
                    if not await current_viewer():
                        return
                    await remote.p2p_terminal(local, path, ticket, query, route, udp_port=udp_port, reach=reach)
                return
            except Exception as exc:  # any failure: the relay still works
                log.info("p2p terminal to %s unavailable (%s); using the gateway relay", device_id, exc)
                relay_note = f"网关中转（直连失败：{str(exc)[:80]}）"
                note_route(device_id, "gateway", relay_note)
                connector.forget(device_id)
        try:
            if not await current_viewer():
                return
            await remote.proxy_terminal(local, sup.cfg.root, device_id, query, relay_note)
        except remote.RemoteError as exc:
            await local.send_text(json.dumps({"type": "error", "error": exc.message}, ensure_ascii=False))
            await local.close(code=4404)

    async def tunnel_port(device_id: str) -> tuple[int, str]:
        """(loopback port, route) of this device's P2P tunnel to ``device_id`` (built on demand)."""
        connector = p2p_state["connector"]
        if connector is None:
            raise remote.RemoteError(409, "这台电脑缺少直连组件（muxi-p2p-agent）", "no_p2p")
        config = await p2p_config()
        if config is None:
            raise remote.RemoteError(409, "网关未开启直连（需要 0.5.0 以上）", "no_p2p")
        _origin, agent_id, token = remote.credentials(sup.cfg.root)
        try:
            generation = (hub.connection_id, agent_id) if hub.available and hub.connection_id else None
            headers = remote.headers(agent_id, token)
            bound = getattr(connector, "port_for_bound", None)
            if bound is None:
                return await connector.port_for(config, device_id, headers)
            return await bound(config, device_id, headers, diagnostic_generation=generation)
        except (RuntimeError, OSError, asyncio.TimeoutError) as exc:
            connector.forget(device_id)
            raise remote.RemoteError(502, f"无法直连：{exc}", "p2p_failed") from None

    async def relay_connect(target: str, via: str, caller: str):
        """On a relay: the onward stream for the ``relay`` service (to the target, or the next relay)."""
        hop = via or target
        port, _route = await tunnel_port(hop)
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 10)
        from .remote_hub import set_tcp_nodelay
        set_tcp_nodelay(writer)
        if not via:
            return reader, writer
        try:
            ticket = await hub.call("remote_ticket", {"device_id": via, "service": "relay"}, timeout=20)
            writer.write(rh_hello("relay", ticket["ticket"], target=target))
            await writer.drain()
            kind, payload = await asyncio.wait_for(rh_read_frame(reader), 45)
            if kind != rh_READY:
                raise ConnectionError(json.loads(payload).get("error", "next relay refused") if kind == rh_ERROR
                                      else "next relay: bad answer")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    #: on a relay: member -> monotonic time of its last warm request
    relay_members: dict[str, float] = {}
    RELAY_MEMBER_TTL_S = 900.0

    async def relay_warm(member: str) -> None:
        """A member chose this relay: a standing tunnel back to it, kept while it keeps asking."""
        import time as _time
        most = relay_state["max_members"]
        if member not in relay_members and most and len(relay_members) >= most:
            raise ConnectionError(f"this relay already serves {most} devices")
        await tunnel_port(member)
        connector = p2p_state["connector"]
        relay_members[member] = _time.monotonic()
        connector.pin(member)

        def expire() -> None:
            if _time.monotonic() - relay_members.get(member, 0) >= RELAY_MEMBER_TTL_S - 1:
                relay_members.pop(member, None)
                connector.unpin(member)
        asyncio.get_running_loop().call_later(RELAY_MEMBER_TTL_S, expire)

    #: this device's relay role (relay_policy.py): its own relay.mode, what the gateway decided, the
    #: limit on members it keeps tunnels to, and the NAT type the tunnel agent last logged
    relay_state: dict[str, Any] = {"local": getattr(sup.cfg, "relay", "auto"), "on": False,
                                   "max_members": None, "nat": None, "memory_mb": None,
                                   # on a public address (the reflector saw one of its own interfaces), looked
                                   # for whatever the role: the gateway's automatic pick needs it to choose
                                   # this device in the first place (relay_policy.nat_class 0)
                                   "public": None, "public_at": float("-inf")}

    def apply_relay_role(payload: Any) -> bool:
        """Relay for the other devices, or stop: the gateway's decision (``relay_role``, the
        ``links_report`` reply). This device's own ``relay.mode: off`` always wins."""
        from .remote_hub import RELAY_MAX_STREAMS
        payload = payload if isinstance(payload, dict) else {}
        remote_hub = p2p_state.get("hub")
        if remote_hub is None:
            return False
        on = bool(payload.get("relay")) and relay_state["local"] != "off"
        streams, members = payload.get("max_streams"), payload.get("max_members")
        remote_hub.relay_max_streams = streams if isinstance(streams, int) and streams > 0 else RELAY_MAX_STREAMS
        relay_state["max_members"] = members if isinstance(members, int) and members > 0 else None
        if on != relay_state["on"]:
            relay_state["on"] = on
            remote_hub.relay = (lambda target, via, caller: relay_connect(target, via, caller)) if on else None
            remote_hub.relay_warm = (lambda member: relay_warm(member)) if on else None
            if not on:  # the standing tunnels back to members go with the role (streams in flight finish)
                connector = p2p_state.get("connector")
                for member in list(relay_members):
                    relay_members.pop(member, None)
                    if connector is not None:
                        connector.unpin(member)
            mesh = p2p_state.get("mesh")
            if mesh is not None:
                mesh.set_role(on)
            log.info("relay: %s", "forwarding other devices' streams" if on else "not relaying for other devices")
        return on

    async def relay_role_call(params: dict) -> dict:
        """``relay_role`` from the gateway (relay/2): the owner changed something, or the pick moved."""
        on = apply_relay_role(params)
        task = asyncio.ensure_future(sync_udp_relay())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return {"relay": on}

    #: relay-udp/1 (udp_relay.py): the UDP media lane's forwarder while this device relays (``relay.udp``),
    #: when its public address was last looked for and when it last failed to listen
    udp_state: dict[str, Any] = {"relay": None, "found_at": float("-inf"), "failed_at": float("-inf"),
                                 "lock": None}
    UDP_RELAY_RETRY_S = 300.0

    async def sync_udp_relay() -> None:
        """Run the forwarder while this device relays (and ``relay.udp`` is not false), else stop it; look for
        its public address (the gateway's reflector) until found, every UDP_RELAY_RETRY_S."""
        import time as _time
        from . import udp_relay
        if udp_state["lock"] is None:
            udp_state["lock"] = asyncio.Lock()
        async with udp_state["lock"]:
            relay = udp_state["relay"]
            if not (relay_state["on"] and getattr(sup.cfg, "relay_udp", True)):
                if relay is not None:
                    relay.close()
                    udp_state.update(relay=None, found_at=float("-inf"))
                    log.info("relay udp: forwarder stopped")
                await probe_public()
                return
            now = _time.monotonic()
            if relay is None:
                if now - udp_state["failed_at"] < UDP_RELAY_RETRY_S:
                    return
                try:
                    relay = await udp_relay.UdpRelay.start(
                        "0.0.0.0", getattr(sup.cfg, "relay_udp_port", udp_relay.PORT),
                        core=udp_relay.RelayCore(max_allocs=getattr(sup.cfg, "relay_udp_max", udp_relay.MAX_ALLOCS)))
                except OSError as exc:
                    udp_state["failed_at"] = now
                    log.warning("relay udp: cannot listen on UDP %s: %s", getattr(sup.cfg, "relay_udp_port", ""), exc)
                    return
                udp_state["relay"] = relay
            if relay.public is None and now - udp_state["found_at"] >= UDP_RELAY_RETRY_S:
                udp_state["found_at"] = now
                try:
                    config = await p2p_config()
                    if config is not None:
                        await relay.discover(config.get("reflectors") or [])
                except Exception as exc:  # noqa: BLE001 -- tried again later
                    log.info("relay udp: public address not known yet: %s", exc)
            if relay.public is not None:
                relay_state.update(public=relay.on_public_interface, public_at=now)

    async def probe_public() -> None:
        """Not relaying: ask the gateway's reflector once every UDP_RELAY_RETRY_S whether this device is on a
        public address (a throwaway socket), so the automatic pick can rank it as a cloud relay."""
        import time as _time

        from . import udp_relay
        now = _time.monotonic()
        if relay_state["local"] == "off" or now - relay_state["public_at"] < UDP_RELAY_RETRY_S:
            return
        relay_state["public_at"] = now
        probe = None
        try:
            config = await p2p_config()
            if config is None:
                return
            probe = await udp_relay.UdpRelay.start("0.0.0.0", 0)
            await probe.discover(config.get("reflectors") or [])
            relay_state["public"] = probe.public is not None and probe.on_public_interface
        except Exception as exc:  # noqa: BLE001 -- tried again later
            log.info("relay: public address check failed: %s", exc)
        finally:
            if probe is not None:
                probe.close()

    async def relay_udp_alloc_call(params: dict) -> dict:
        """``relay_udp_alloc`` from the gateway (relay-udp/1): an allocation on this relay's UDP forwarder for
        one lane, scoped to the two devices' addresses the gateway gave (udp_relay.UdpRelay.allocate)."""
        from .udp_relay import RelayFull
        relay = udp_state["relay"]
        if not relay_state["on"] or relay is None:
            return {"error": "not_relay: 这台设备现在不做 UDP 转发"}
        try:
            return relay.allocate((params or {}).get("scope"), owner=(params or {}).get("owner"))
        except (LookupError, ValueError, RelayFull) as exc:
            return {"error": f"no_udp: {exc}"}

    def relay_report() -> dict:
        """What decides this device's relay role (``links_report``'s ``relay``): its own mode, NAT
        type and memory; as a relay, its streams and members too."""
        if relay_state["memory_mb"] is None:
            try:
                import psutil
                relay_state["memory_mb"] = int(psutil.virtual_memory().total // (1024 * 1024))
            except Exception:  # noqa: BLE001
                relay_state["memory_mb"] = 0
        sidecar = p2p_state.get("sidecar")
        relay_state["nat"] = p2p_mod.nat_label(getattr(sidecar, "log_file", None)) or relay_state["nat"]
        remote_hub = p2p_state.get("hub")
        report = {"mode": relay_state["local"], "memory_mb": relay_state["memory_mb"],
                  "streams": getattr(remote_hub, "relaying", 0) if relay_state["on"] else 0,
                  "members": sorted(relay_members) if relay_state["on"] else []}
        if relay_state["nat"]:
            report["nat"] = relay_state["nat"]
        udp = udp_state["relay"]
        if relay_state["on"] and udp is not None and udp.public is not None:
            report["udp"] = {"ip": udp.public[0], "port": udp.public[1]}  # relay-udp/1
        if relay_state["public"]:
            report["public"] = True  # its own interface is public: NAT class 0 (a cloud relay)
        return report

    async def mesh_warm(relay_id: str) -> None:
        """Member side: ask a home relay to keep a tunnel back to us."""
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        port, _route = await tunnel_port(relay_id)
        ticket = await hub.call("remote_ticket", {"device_id": relay_id, "service": "relay"}, timeout=20)
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 10)
        try:
            writer.write(rh_hello("relay", ticket["ticket"], target=me, warm=True))
            await writer.drain()
            kind, payload = await asyncio.wait_for(rh_read_frame(reader), 50)
            if kind != rh_READY:
                raise ConnectionError(json.loads(payload).get("error", "warm refused") if kind == rh_ERROR else "bad answer")
        finally:
            writer.close()

    async def mesh_devices() -> list[dict]:
        listing = await hub.call("device_admin", {"op": "list"}, timeout=20)
        return list((listing or {}).get("devices", []))

    #: relay device id -> monotonic time it last failed us (skip it for a while)
    relay_failed: dict[str, float] = {}
    RELAY_RETRY_S = 120.0

    #: the device list relay_candidates last fetched: relays change seldom, and a relay that
    #: fails is skipped through relay_failed anyway (each stream fetched the whole list: ~0.5 s)
    relay_listing: dict = {"at": float("-inf"), "rows": []}
    RELAY_LISTING_S = 15.0

    from .mesh import fast_grace, relay_order_key

    def live_links() -> set[str]:
        """Devices this one has a live tunnel to now (a stream through one starts at once)."""
        connector = p2p_state["connector"]
        links = getattr(connector, "links", {}) or {}
        return {target for target, link in links.items() if getattr(link, "alive", True)}

    async def relay_candidates(exclude: set[str]) -> list[dict]:
        """Online relay devices: the mesh's home relays first (its pick: pinned, warm), then cloud relays
        (relay-tier/1; an older gateway gives no tiers and every relay ranks alike), then the mesh's order,
        then the ones we already have a live tunnel to."""
        import time as _time
        now = _time.monotonic()
        if now - relay_listing["at"] > RELAY_LISTING_S:
            listing = await hub.call("device_admin", {"op": "list"}, timeout=20)
            relay_listing.update(at=now, rows=list((listing or {}).get("devices", [])))
        rows = [d for d in relay_listing["rows"]
                if d.get("relay") and d.get("online") and d.get("device_id") not in exclude
                and now - relay_failed.get(d.get("device_id"), -1e9) > RELAY_RETRY_S]
        mesh = p2p_state.get("mesh")
        tiered = any(d.get("relay_tier") is not None for d in relay_listing["rows"] if d.get("relay"))
        rows.sort(key=relay_order_key(mesh.preferred() if mesh is not None else [], live_links(),
                                      home=list(mesh.home) if mesh is not None else (), tiered=tiered))
        return rows

    #: target -> the direct punch running in the background (see p2p_link)
    direct_pending: dict[str, asyncio.Task] = {}
    #: target -> monotonic time its last direct punch failed: streams go through a relay at once
    #: (no 3-second wait, no new punch) for DIRECT_RETRY_S
    direct_failed: dict[str, float] = {}
    DIRECT_RETRY_S = 120.0
    #: target -> seconds its last direct punch took to get through. A cold tunnel to most devices
    #: takes 3-5 s (probing the NAT ~1 s, signalling ~1 s, warming the hole ~1 s): longer than
    #: DIRECT_GRACE_S, so waiting for it only delayed the relay. Such a target (or one whose last
    #: punch failed) gets a relay at once, and the punch carries on for the streams after it.
    direct_took: dict[str, float] = {}
    #: device id -> what its last stream actually used (the 设备 page shows it)
    route_seen: dict[str, dict] = {}

    def note_route(device_id: str, kind: str, route: str, via: str = "", via_id: str = "") -> None:
        import time as _time
        route_seen[device_id] = {"kind": kind, "route": route, "via": via, "via_id": via_id, "at": _time.time()}
    #: how long a request waits for a direct tunnel before taking a relay; LAN, IPv6 and cone
    #: NATs connect well within it, a symmetric pair needs 2-20 s and goes through a relay meanwhile
    DIRECT_GRACE_S = 2.0

    def fast_relay_on(service: str, resume: bool) -> bool:
        """Whether a stream may take a ready cloud relay after FAST_GRACE_S: ``remote.fast_relay`` true --
        every stream; false -- none; unset (the default) -- a desktop stream to a target with resume/1,
        which moves to the direct tunnel once the punch is through (DesktopSession.migrate)."""
        setting = getattr(sup.cfg, "remote_fast_relay", None)
        if setting is None:
            return service == "desktop" and resume
        return bool(setting)

    async def direct_grace(device_id: str, service: str = "", resume: bool = False) -> float:
        """DIRECT_GRACE_S, or FAST_GRACE_S (fast_relay_on) when the relay a stream would take is a cloud
        relay with a live tunnel (the relayed stream starts at once)."""
        if not fast_relay_on(service, resume):
            return DIRECT_GRACE_S
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        try:
            candidates = await relay_candidates({device_id, me})
        except Exception:  # noqa: BLE001 -- no listing: wait as long as before
            return DIRECT_GRACE_S
        mesh = p2p_state.get("mesh")
        return fast_grace(candidates[:1], live_links(), DIRECT_GRACE_S, home=list(mesh.home) if mesh is not None else ())

    from .resume import FEATURE as RESUME_FEATURE

    async def refresh_listing(timeout: float) -> None:
        import time as _time
        now = _time.monotonic()
        listing = await hub.call("device_admin", {"op": "list"}, timeout=timeout)
        relay_listing.update(at=now, rows=list((listing or {}).get("devices", [])))

    async def device_features(device_id: str) -> list[str]:
        """What a device announces, from the device list (which a tunnel's choice keeps too)."""
        import time as _time
        if _time.monotonic() - relay_listing["at"] > RELAY_LISTING_S:
            with contextlib.suppress(Exception):
                await refresh_listing(5)
        return next((d.get("features") or [] for d in relay_listing["rows"] if d.get("device_id") == device_id), [])

    async def target_resume(target: str, ticket: dict, wait: bool = True) -> bool:
        """Whether ``target``'s hub has resume/1 (end-to-end on direct streams, resumable desktop sessions):
        the ticket says so on a gateway that passes the target's features on, else the device list (cached
        as relay_candidates keeps it; an older gateway or no list: no). ``wait`` False: a stale list is
        refreshed in the background and the cached one answers (a stream on a live link does not wait)."""
        features = ticket.get("features")
        if isinstance(features, list):
            return RESUME_FEATURE in features
        import time as _time
        now = _time.monotonic()
        if now - relay_listing["at"] > RELAY_LISTING_S:
            if wait:
                try:
                    await refresh_listing(5)
                except Exception:  # noqa: BLE001 -- no list: a plain stream, as before
                    return False
            else:
                running = relay_listing.get("refreshing")
                if running is None or running.done():
                    task = asyncio.ensure_future(refresh_listing(20))
                    task.add_done_callback(lambda t: t.cancelled() or t.exception())
                    relay_listing["refreshing"] = task
        row = next((d for d in relay_listing["rows"] if d.get("device_id") == target), None)
        return bool(row and RESUME_FEATURE in (row.get("features") or ()))

    def direct_task(target: str) -> asyncio.Task:
        task = direct_pending.get(target)
        if task is None or task.done():
            import time as _time
            task = asyncio.ensure_future(tunnel_port(target))
            started = _time.monotonic()

            def settled(t: asyncio.Task) -> None:
                failed = t.cancelled() or t.exception() is not None  # also retrieves the exception
                if failed:
                    direct_failed[target] = _time.monotonic()
                else:
                    direct_failed.pop(target, None)
                    direct_took[target] = _time.monotonic() - started
            task.add_done_callback(settled)
            direct_pending[target] = task
        return task

    async def relay_path_any(device_id: str, ticket: str, note: str, resume: bool = False,
                         skip: set | None = None) -> tuple | None:
        """(path, route, ticket) through the first relay that answers; ``resume``: the target has resume/1
        (Path.resume); ``skip``: relay ids not to use (one that just dropped a session)."""
        import time as _time
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        for relay in await relay_candidates({device_id, me, *(skip or ())}):
            relay_id = relay["device_id"]
            try:
                port, _route = await tunnel_port(relay_id)
                relay_ticket = await take_ticket(relay_id, "relay")
                prefetch_ticket(relay_id, "relay")  # ready for the next stream through it
            except Exception as exc:
                relay_failed[relay_id] = _time.monotonic()
                log.info("relay %s unavailable for %s: %s", relay_id, device_id, exc)
                continue
            name = relay.get("display_name") or relay_id
            route = f"经 {name} 中转（端到端加密；{note}）"
            note_route(device_id, "relay", route, name, relay_id)
            return (HubPath(port, relay_ticket=relay_ticket["ticket"], target=device_id, label=name, resume=resume,
                            relay_id=relay_id), route, ticket)
        return None

    relay_path = relay_path_any

    from .remote_tickets import WarmTickets
    # Warm tickets are one-use and tied to the current authenticated gateway link.
    warm_tickets = WarmTickets(hub)
    fetch_ticket, prefetch_ticket, take_ticket = warm_tickets.fetch, warm_tickets.prefetch, warm_tickets.take

    async def p2p_link(device_id: str, service: str, direct: bool = True, *,
                       ticket: dict | None = None) -> tuple["Path", str, str]:
        """(path, route, ticket) for a stream to ``device_id``'s remote hub.

        A direct tunnel when there is one. Otherwise the punch starts in the background and the
        request waits ``DIRECT_GRACE_S`` for it; if it is not through by then the stream goes
        through a relay at once and the punch carries on, so the next stream is direct.
        ``direct=False`` (``route=mesh`` on the API, for diagnosis) takes a relay straight away.
        """
        if ticket is None:
            ticket = await take_ticket(device_id, service)
        target = ticket["server_id"]
        connector = p2p_state["connector"]
        link = connector.links.get(target) if connector is not None else None
        # on the live link a stream starts at once: no device-list round trip first (target_resume)
        resume = await target_resume(target, ticket, wait=not (direct and link is not None and link.alive))

        async def relay_path(device_id, ticket, note):  # noqa: F811 -- every relayed path knows resume
            return await relay_path_any(device_id, ticket, note, resume)
        if not direct:
            relayed = await relay_path(device_id, ticket["ticket"], "按要求不直连")
            if relayed is None:
                raise remote.RemoteError(502, "没有可用的中转设备", "no_relay")
            return relayed
        import time as _time
        if link is not None and link.alive:  # the connection already there: every service shares it
            if link.tcp and service == "desktop":  # its picture goes through a relay until UDP is through
                relayed = await relay_path(device_id, ticket["ticket"], "UDP 直连未打通")
                if relayed is not None:
                    return relayed
            port, route = await tunnel_port(target)
            note_route(device_id, "direct", route)
            return HubPath(port, resume=resume), route, ticket["ticket"]
        pending = direct_pending.get(target)
        recently_failed = _time.monotonic() - direct_failed.get(target, -1e9) < DIRECT_RETRY_S
        if recently_failed and (pending is None or pending.done()):
            # the punch failed a moment ago: no new punch, no wait, the relay right away
            relayed = await relay_path(device_id, ticket["ticket"], "直连刚失败过，稍后再试直连")
            if relayed is not None:
                return relayed
        if pending is not None and not pending.done():
            # a punch an earlier request started is still going (a symmetric pair takes up to
            # 20 s): only that first request waits for it, every later one takes a relay at once
            relayed = await relay_path(device_id, ticket["ticket"], "直连在后台打洞，打通后新连接自动走直连")
            if relayed is not None:
                return relayed
        task = direct_task(target)
        if direct_took.get(target, 0.0) > DIRECT_GRACE_S or target in direct_failed:
            # its punch is known to take longer than the grace (or failed last time): no wait
            relayed = await relay_path(device_id, ticket["ticket"], "直连在后台打洞，打通后新连接自动走直连")
            if relayed is not None:
                return relayed
        await asyncio.wait({task}, timeout=await direct_grace(device_id, service, resume))
        if not task.done():
            relayed = await relay_path(device_id, ticket["ticket"], "直连在后台打洞，打通后新连接自动走直连")
            if relayed is not None:
                return relayed
        try:
            port, route = await asyncio.shield(task)
            note_route(device_id, "direct", route)
            return HubPath(port, resume=resume), route, ticket["ticket"]
        except remote.RemoteError as exc:
            if exc.code == "no_p2p":
                raise
            failure = exc
        relayed = await relay_path(device_id, ticket["ticket"], f"直连失败：{failure.message[:60]}")
        if relayed is None:
            raise failure
        return relayed

    #: relay-udp/1: target -> an allocation on a cloud relay's UDP forwarder fetched ahead (remote_warm), for the
    #: lane of the desktop session that follows; good while the relay keeps an unbound one (30 s)
    udp_allocs: dict[str, asyncio.Future] = {}
    UDP_ALLOC_FRESH_S = 20.0

    async def fetch_udp_alloc(device_id: str) -> dict | None:
        """An allocation for a lane to ``device_id`` on the first cloud relay with a UDP forwarder (the device
        list's ``relay_udp``), through the gateway (``hub_call relay_udp_alloc``); None: no such relay, or a
        gateway without relay-udp/1."""
        import time as _time
        from .features import RELAY_UDP
        if RELAY_UDP not in hub.features or not hub.available:
            return None
        me = joining.cloud_config(sup.cfg.root).get("agent_id")
        rows = await relay_candidates({device_id, me})
        relay = next((r for r in rows if r.get("relay_udp") and r.get("relay_tier") == "cloud"), None)
        if relay is None:
            return None
        started = _time.monotonic()
        result = await hub.call("relay_udp_alloc", {"relay_id": relay["device_id"], "device_id": device_id},
                                timeout=10)
        return {**result, "_at": started} if isinstance(result, dict) else None

    def prefetch_udp_alloc(device_id: str) -> None:
        import time as _time
        stashed = udp_allocs.get(device_id)
        if stashed is not None and not (stashed.done() and (stashed.cancelled() or stashed.exception() is not None
                                                             or not stashed.result()
                                                             or _time.monotonic() - stashed.result()["_at"]
                                                             >= UDP_ALLOC_FRESH_S)):
            return
        task = asyncio.ensure_future(fetch_udp_alloc(device_id))
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        udp_allocs[device_id] = task

    async def take_udp_alloc(device_id: str) -> dict | None:
        """The allocation fetched ahead when it is still fresh, else a new one (each lane hello takes one)."""
        import time as _time
        stashed = udp_allocs.pop(device_id, None)
        if stashed is not None:
            try:
                alloc = await stashed
                if alloc and _time.monotonic() - alloc["_at"] < UDP_ALLOC_FRESH_S:
                    return alloc
            except Exception:  # noqa: BLE001
                pass
        return await fetch_udp_alloc(device_id)

    async def remote_warm(request: Request) -> JSONResponse:
        """The pointer is on a device's 终端 / 远程桌面 button: fetch the ticket the page will need
        (a gateway round trip) and start the direct tunnel, a moment before the click."""
        import time as _time
        try:
            lock.require_unlocked()
        except LockError as exc:
            return lock_error(exc)
        device_id = request.path_params["device_id"]
        service = request.query_params.get("service") or "terminal"
        if service not in ("terminal", "desktop", "files", "system"):
            return JSONResponse({"error": "unknown service"}, status_code=400)
        connector = p2p_state["connector"]
        if connector is None or not hub.available:
            return JSONResponse({"warming": False})
        prefetch_ticket(device_id, service)
        if service == "desktop":
            screens.begin()
            if lane_mode_now() == "on":
                prefetch_udp_alloc(device_id)  # the lane's relay candidate exists before the click (relay-udp/1)
        link = connector.links.get(device_id)
        if link is None or not link.alive:
            mesh = p2p_state.get("mesh")
            relay_id = mesh.preferred_cloud() if mesh is not None else None
            if relay_id:  # the cloud relay the stream will take: its tunnel is standing (pinned), the ticket ready
                prefetch_ticket(relay_id, "relay")
            if _time.monotonic() - direct_failed.get(device_id, -1e9) >= DIRECT_RETRY_S:
                direct_task(device_id)
        return JSONResponse({"warming": True})

    def tunnel_ends(device_id: str, path: Any) -> list[str] | None:
        """[this machine's, the peer's] address and port of the tunnel ``path`` leaves through (to the first
        relay when it is relayed), for the desktop page."""
        connector = p2p_state["connector"]
        link = connector.links.get(path.relay_id if path.relayed else device_id) if connector is not None else None
        return list(link.ends) if link is not None and link.alive and link.ends else None

    async def remote_desktop_route(request: Request) -> JSONResponse:
        """The route a device's desktop sessions use now: the page asks while connected, so its route badge
        follows a session that moved from a relay to the direct tunnel (resume/1)."""
        device_id = request.path_params["device_id"]
        paths = screens.paths(device_id) if screens is not None else []
        path = next((path for path in paths if path.relayed), paths[0] if paths else None)
        if path is None:
            return JSONResponse({"relayed": None})
        return JSONResponse({"relayed": path.relayed, "tunnel": tunnel_ends(device_id, path)})

    def same_gateway(binding: str | None) -> None:
        """Refuse a page opened from another gateway's device list. A reconnect to the same one changes nothing."""
        if not binding or (hub.gateway_id is not None and binding != hub.gateway_id):
            raise remote.RemoteError(409, "网关已更换，请从设备列表重新打开", "gateway_changed")

    async def gateway_ready(timeout: float = HUB_RECONNECT_WAIT_S) -> None:
        """Wait out a reconnect; what the page is told when it takes longer (it goes on asking)."""
        if not hub.available and cloud_status.get("state") in ("disabled", "revoked"):
            raise remote.RemoteError(409, "这台电脑没有连接网关", "no_gateway")
        if not await hub.wait_available(timeout):
            raise remote.RemoteError(503, LINK_TEXT[link_note() or "reconnecting"], "hub_reconnecting")

    def page_binding(binding: str | None) -> None:
        lock.require_unlocked()
        same_gateway(binding)

    async def page_ready(binding: str | None, wait: float = HUB_RECONNECT_WAIT_S) -> None:
        page_binding(binding)
        await gateway_ready(wait)
        page_binding(binding)  # (the first connection of this run tells which gateway it is)
        if features.REMOTE not in hub.features:
            raise remote.RemoteError(409, "网关版本较旧，不支持远程操作", "unsupported_gateway")

    async def passive_desktop_binding(device_id: str) -> tuple[str, str]:
        generation = hub.connection_id
        if not generation or not hub.available:
            raise remote.RemoteError(409, "passive desktop unavailable", "unsupported_passive_desktop")
        rows = await mesh_devices()
        matching = [row for row in rows if isinstance(row, dict) and row.get("device_id") == device_id]
        if (generation != hub.connection_id or not hub.available or len(matching) != 1
                or matching[0].get("online") is not True or matching[0].get("desktop") is not True
                or matching[0].get("passive_desktop_version") != __version__
                or matching[0].get("version") != __version__
                or not isinstance(matching[0].get("passive_generation"), str)
                or len(matching[0]["passive_generation"]) != 32):
            raise remote.RemoteError(409, "passive desktop unavailable", "unsupported_passive_desktop")
        return generation, matching[0]["passive_generation"]

    async def remote_desktop_prepare(request: Request) -> JSONResponse:
        """Build (or reuse) the tunnel first, so the page can say which route it got."""
        from .federation import RoutingError
        binding = request.headers.get("X-ANX-Gateway")
        try:
            lock.require_unlocked()
            device_id = request.path_params["device_id"]
            if request.url.path.endswith("/desktop/passive/prepare"):
                if device_id.startswith("peer."):
                    raise remote.RemoteError(409, "invalid passive desktop request", "unsupported_passive_desktop")
                if binding is not None:
                    await page_ready(binding, wait=0)
                await passive_desktop_binding(device_id)
                socket = await screens.offer(Viewing(device_id, passive=True, binding=binding))
                if binding is not None:
                    page_binding(binding)
                return JSONResponse({"passive_desktop": True, "socket": socket}, headers={"Cache-Control": "no-store"})
            if device_id.startswith("peer."):
                path = peer_path(device_id, request)
                caps = await path.peer_service.probe(path.network, path.target, "capabilities")
                if "desktop" not in caps.get("services", []):
                    raise PeerError("独立远程桌面未授权或不可用")
                return peer_runtime.response({"route": "独立组网", "relayed": False})
            if binding is not None:
                await page_ready(binding, wait=0)  # the page says what it waits for, and asks again
            connector = p2p_state["connector"]
            if connector is None:
                raise remote.RemoteError(409, "这台电脑缺少直连组件（muxi-p2p-agent）", "no_p2p")
            config = await p2p_config()
            if config is None:
                raise remote.RemoteError(409, "网关未开启直连（需要 0.5.0 以上）", "no_p2p")
            # The route for the page, and the ticket for the socket that follows (saves a round trip).
            screens.begin()  # its process starts meanwhile
            ticket_binding = hub.connection_id
            path, route, ticket = await p2p_link(device_id, "desktop")
            if binding is not None:
                page_binding(binding)
            warm_tickets.stash(device_id, "desktop", ticket, ticket_binding)
            socket = await screens.offer(Viewing(device_id, binding=binding))
            return JSONResponse({"route": route, "relayed": path.relayed, "tunnel": tunnel_ends(device_id, path), "socket": socket})
        except LockError as exc:
            return lock_error(exc)
        except remote.RemoteError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        except (RoutingError, PeerError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except LinkError as exc:
            log.warning("the remote desktop process is not available: %s", exc)
            return JSONResponse({"error": "远程桌面进程没有启动，请重试", "code": "desktop_process"}, status_code=503)

    peer_desktops: set = set()

    async def peer_desktop_video(socket) -> None:
        """The pictures of such a session for the app, which draws them (desktop_video.py)."""
        from . import desktop_video
        await socket.accept()
        await desktop_video.answer(socket, peer_desktops)

    async def remote_desktop_socket(socket) -> None:
        """The desktop socket of an independent network's device: its streams end in this process. Every other
        session has its socket in the remote desktop process."""
        from .federation import RoutingError
        protocols = socket.scope.get("subprotocols") or []
        await socket.accept(subprotocol="binary" if "binary" in protocols else None)
        try:
            lock.require_unlocked()
            device_id = socket.path_params["device_id"]
            if device_id.startswith("peer."):
                try:
                    path = peer_path(device_id, socket)
                    from .vnc import screen_index
                    session = remote.DesktopSession(path, "", screen=screen_index(dict(socket.query_params)),
                                                    picture=remote.picture_sid(socket))
                    peer_desktops.add(session)
                    try:
                        await session.run(socket)
                    finally:
                        peer_desktops.discard(session)
                except (PeerError, OSError, asyncio.TimeoutError):
                    with contextlib.suppress(Exception):
                        await socket.close(code=4404, reason="peer desktop unavailable")
                return
            raise remote.RemoteError(409, "this device's desktop has a socket of its own: prepare it first", "no_session")
        except LockError as exc:
            await socket.close(code=4423, reason=remote.desktop_close_reason(exc.message))
        except remote.RemoteError as exc:
            await socket.close(code=4404, reason=remote.desktop_close_reason(exc.message, exc.code))
        except RoutingError as exc:
            await socket.close(code=4404, reason=remote.desktop_close_reason(exc, "routing"))

    async def passive_desktop_connect(device_id: str) -> tuple["Path", str]:
        """(path, ticket) of a view-only session: bound to this gateway connection and that device's own version."""
        generation, target_generation = await passive_desktop_binding(device_id)
        service = features.PASSIVE_SERVICE
        bound = await hub.call("remote_ticket", {"device_id": device_id, "service": service, "target_version": __version__,
                                                 "target_generation": target_generation}, timeout=20)
        if (generation != hub.connection_id or not hub.available or not isinstance(bound, dict)
                or bound.get("server_id") != device_id or bound.get("passive_desktop_version") != __version__
                or bound.get("passive_generation") != target_generation
                or RESUME_FEATURE not in (bound.get("features") or ()) or not bound.get("ticket")):
            raise remote.RemoteError(409, "passive desktop ticket unavailable", "unsupported_passive_desktop")
        path, _route, token = await p2p_link(device_id, service, ticket=bound)
        if generation != hub.connection_id or not hub.available:
            raise remote.RemoteError(409, "gateway changed", "gateway_changed")
        lock.require_unlocked()
        return path, token

    async def desktop_connect(viewing: Viewing) -> tuple["Path", str]:
        """(path, ticket) for a page's desktop session, asked by its process when the page opens the socket."""
        lock.require_unlocked()
        if viewing.binding is not None:
            await page_ready(viewing.binding)
        if viewing.passive:
            return await passive_desktop_connect(viewing.device_id)
        path, _route, ticket = await p2p_link(viewing.device_id, "desktop")
        if viewing.binding is not None:
            page_binding(viewing.binding)
        return path, ticket

    async def desktop_ticket(viewing: Viewing) -> str:
        if viewing.binding is not None:
            await page_ready(viewing.binding)
        ticket = (await take_ticket(viewing.device_id, "desktop"))["ticket"]
        if viewing.binding is not None:
            page_binding(viewing.binding)
        return ticket

    async def desktop_redial(viewing: Viewing, direct: bool, relay_id: str) -> "Path | None":
        """A new path for a session whose transport dropped: the direct tunnel when it is up, else the next relay
        (not the one that just failed)."""
        # the relay that carried it is skipped for this re-dial only: a drop is as likely the host or the
        # viewer's network as the relay, and relay_failed would take that relay from every other stream
        # (relay_path_any marks a relay whose tunnel or ticket really fails)
        if viewing.binding is not None:
            page_binding(viewing.binding)
        device_id = viewing.device_id
        connector = p2p_state["connector"]
        link = connector.links.get(device_id) if connector is not None else None
        tunnel = link is not None and link.alive
        if direct or not tunnel or link.tcp:
            relayed = await relay_path_any(device_id, "", "会话断线后经中转续上", True, {relay_id} if relay_id else None)
            if relayed:
                return relayed[0]
            if not tunnel:
                return None
            # no relay, and the tunnel the session came through still stands: what dropped is the process over there
        port, route = await tunnel_port(device_id)
        note_route(device_id, "direct", route)
        return HubPath(port, resume=True)

    def desktop_direct(device_id: str) -> None:
        link = getattr(p2p_state["connector"], "links", {}).get(device_id)
        note_route(device_id, "direct", link.route if link is not None else "直连")

    # -- file transfer with another device: P2P first, else the gateway relays ---------------
    from . import file_transfer

    #: device id -> (until, label): neither a tunnel nor a relay device a moment ago. A copy asks for each of its steps
    #: and the gateway always works, so it does not wait for another punch each time.
    files_gateway: dict[str, tuple[float, str]] = {}

    async def files_link(device_id: str, route: str = "") -> tuple[tuple | None, str]:
        """((path, route, ticket) or None, route label): the shared route selection (direct, or a
        relay device); None means the gateway relays. ``route``: "mesh" = through a relay only."""
        import time as _time
        until, label = files_gateway.get(device_id, (0.0, ""))
        live = getattr(p2p_state["connector"], "links", {}).get(device_id)
        if not route and _time.monotonic() < until and not (live is not None and live.alive):
            return None, label
        try:
            link = await p2p_link(device_id, "files", direct=route != "mesh")
        except Exception as exc:  # no direct tunnel and no relay device: the gateway still works
            reason = exc.message if isinstance(exc, remote.RemoteError) else str(exc)
            log.info("p2p files to %s unavailable (%s); using the gateway relay", device_id, reason)
            label = f"网关中转（直连和中转设备都不可用：{reason[:80]}）"
            note_route(device_id, "gateway", label)
            files_gateway[device_id] = (_time.monotonic() + DIRECT_RETRY_S, label)
            return None, label
        return link, link[1]

    def files_drop(device_id: str) -> None:
        """A P2P transfer broke: drop that tunnel and use the relay for a while.

        The connector keeps a tunnel while its local process lives, which says nothing about
        the far end: after the peer's agent restarts, the cached tunnel is dead and every
        transfer on it fails at once. Forgetting it makes the next attempt punch anew.
        """
        import time as _time
        direct_failed[device_id] = _time.monotonic()
        connector = p2p_state["connector"]
        if connector is not None:
            connector.forget(device_id)

    def files_error(exc: Exception) -> JSONResponse:
        if isinstance(exc, LockError):
            return lock_error(exc)
        if isinstance(exc, remote.RemoteError):
            return JSONResponse(exc.body(), status_code=exc.status)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)

    async def remote_files_list(request: Request) -> JSONResponse:
        device_id = request.path_params["device_id"]
        path = request.query_params.get("path", "")
        try:
            lock.require_unlocked()
            if device_id.startswith("peer."):
                peer = peer_path(device_id, request)
                listing = await file_transfer.p2p_list(peer, "", path)
                return peer_runtime.response({**listing, "route": "独立组网"})
            link, route = await files_link(device_id, request.query_params.get("route", ""))
            if link is not None:
                try:
                    listing = await file_transfer.p2p_list(link[0], link[2], path)
                    return JSONResponse({**listing, "route": route})
                except file_transfer.TransferError as exc:
                    if exc.status == 422:  # the other side answered: a real error, not the path
                        raise
                    files_drop(device_id)
                    route = f"网关中转（直连中断：{exc.message[:60]}）"
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
                    files_drop(device_id)
                    route = f"网关中转（直连中断：{type(exc).__name__}）"
            listing = await file_transfer.relay_list(sup.cfg.root, device_id, path)
            return JSONResponse({**listing, "route": route})
        except Exception as exc:
            return files_error(exc)

    # -- the server desktop of another device: its stream (sysdesk/link.py), else the gateway ---------
    from .sysdesk.link import SystemLinks
    system_links = SystemLinks(sup.cfg.root, lambda device_id: p2p_link(device_id, "system"), lambda device_id: (
        p2p_state["connector"].hold(device_id) if p2p_state["connector"] is not None else contextlib.nullcontext()))

    async def remote_system(request: Request) -> JSONResponse:
        device_id = request.path_params["device_id"]
        try:
            lock.require_unlocked()
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("op"), str):
                return JSONResponse({"error": "请求无效", "code": "bad_request"}, status_code=400)
            if screens is not None:
                screens.looked_at(device_id)
            answer = await system_links.call(device_id, {key: body.get(key) for key in ("op", "args", "sudo")})
        except Exception as exc:
            return files_error(exc)
        return JSONResponse(answer)

    async def remote_copies(request: Request) -> JSONResponse:
        """Copies into a server desktop's folder (server_copies.py)."""
        ident = request.path_params.get("copy_id", "")
        try:
            if request.method == "POST":
                lock.require_unlocked()
                return JSONResponse(server_copies.start(await json_body(request) or {}))
            if request.method == "DELETE":
                return JSONResponse({"stopped": server_copies.stop(ident)})
            wait = request.query_params.get("wait", "")
            found = await server_copies.status(ident, int(wait) / 1000 if wait.isdigit() else 0)
            return JSONResponse(found or {"error": "没有这个复制任务"}, status_code=200 if found else 404)
        except Exception as exc:
            if isinstance(exc, CopyError):
                return JSONResponse({"error": str(exc), "code": exc.code}, status_code=400)
            return files_error(exc)

    async def remote_clipboard(request: Request) -> JSONResponse:
        """``{"do": "take", "device", "paths"}``: these were copied over there; ``{"do": "give", "device"}``: a paste over
        there comes next; ``{"do": "now"}``: what this computer's clipboard holds (clip_share.py)."""
        try:
            lock.require_unlocked()
            body = await json_body(request) or {}
            device_id, do = str(body.get("device") or ""), body.get("do")
            if clips is None or do not in ("take", "give", "now") or do != "now" and not device_id:
                return JSONResponse({"error": "请求无效", "code": "bad_request"}, status_code=400)
            answer = await (clips.now() if do == "now" else clips.give(device_id, bool(body.get("again"))) if do == "give" else
                            clips.take(device_id, body.get("paths") or []))
        except LinkError as exc:
            return JSONResponse({"error": str(exc), "code": "clipboard"}, status_code=503)
        except asyncio.TimeoutError:
            return JSONResponse({"error": "那台电脑没有回应", "code": "clipboard"}, status_code=504)
        except OSError as exc:
            from .clip_source import SourceError
            log.warning("clipboard (%s): %s", do, exc)
            return JSONResponse({"error": str(exc) if isinstance(exc, SourceError) else "这台电脑放不了复制的文件", "code": "clipboard"},
                                status_code=502)
        except Exception as exc:
            return files_error(exc)
        return JSONResponse(answer)

    #: downloads / uploads this console runs to another device right now (auto_update: not while busy)
    file_moves = {"n": 0}

    async def counted(chunks):
        file_moves["n"] += 1
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            file_moves["n"] -= 1

    async def remote_files_download(request: Request):
        from urllib.parse import quote as _quote
        device_id = request.path_params["device_id"]
        path = request.query_params.get("path", "")
        try:
            lock.require_unlocked()
            if device_id.startswith("peer."):
                link, route = (peer_path(device_id, request), None, ""), "独立组网"
            else:
                link, route = await files_link(device_id, request.query_params.get("route", ""))
            opened = None
            if link is not None:
                try:
                    opened = await file_transfer.p2p_get(link[0], link[2], path)
                except file_transfer.TransferError as exc:
                    if exc.status == 422 or device_id.startswith("peer."):
                        raise
                    files_drop(device_id)
                    route = f"网关中转（直连中断：{exc.message[:60]}）"
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
                    if device_id.startswith("peer."):
                        raise
                    files_drop(device_id)
                    route = f"网关中转（直连中断：{type(exc).__name__}）"
            if opened is None:
                opened = await file_transfer.relay_get(sup.cfg.root, device_id, path)
        except Exception as exc:
            return files_error(exc)
        meta, chunks = opened
        name = meta.get("name") or "download"
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(name)}",
                   "Content-Length": str(int(meta.get("size") or 0)), "X-ANX-Route": _quote(route),
                   "Cache-Control": "no-store"}
        shown = INLINE_FILES.get(os.path.splitext(name.lower())[1]) if request.query_params.get("inline") else None
        if shown:  # a picture or a PDF in a page: never as something that could run as this console
            headers |= {"Content-Disposition": f"inline; filename*=UTF-8''{_quote(name)}", "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'" + ("" if shown == "application/pdf" else "; sandbox")}
        return StreamingResponse(counted(chunks), media_type=shown or "application/octet-stream", headers=headers)

    async def remote_files_upload(request: Request) -> JSONResponse:
        file_moves["n"] += 1
        try:
            return await _remote_files_upload(request)
        finally:
            file_moves["n"] -= 1

    async def _remote_files_upload(request: Request) -> JSONResponse:
        device_id = request.path_params["device_id"]
        query = request.query_params
        name = query.get("name", "")
        try:
            size = int(query["size"]) if query.get("size") not in (None, "") else None
        except ValueError:
            size = None
        started = False

        async def body():
            nonlocal started
            async for chunk in request.stream():
                started = True
                yield chunk

        try:
            lock.require_unlocked()
            if device_id.startswith("peer."):
                path = peer_path(device_id, request)
                answer = await file_transfer.p2p_put(path, "", query.get("dir", ""), name, size, body())
                return peer_runtime.response({**answer, "route": "独立组网"})
            link, route = await files_link(device_id, request.query_params.get("route", ""))
            if link is not None:
                try:
                    result = await file_transfer.p2p_put(link[0], link[2], query.get("dir", ""), name, size, body())
                    return JSONResponse({**result, "route": route})
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                        file_transfer.TransferError) as exc:
                    if isinstance(exc, file_transfer.TransferError) and exc.status == 422:
                        raise
                    files_drop(device_id)
                    # Once the body started flowing it cannot be replayed; before that (a dead
                    # tunnel fails at the handshake) the relay can still take the whole upload.
                    if started:
                        return JSONResponse({"error": f"直连传输中断（{type(exc).__name__}），请重试：会改走网关中转"},
                                            status_code=502)
                    log.info("p2p upload to %s broke before any data (%s); using the gateway relay", device_id, exc)
                    route = f"网关中转（直连中断：{type(exc).__name__}）"
            result = await file_transfer.relay_put(sup.cfg.root, device_id, query.get("dir", ""), name, size, body())
            return JSONResponse({**result, "route": route})
        except Exception as exc:
            return files_error(exc)

    async def remote_terminal_external(request: Request) -> JSONResponse:
        body = await json_body(request) or {}
        try:
            lock.require_unlocked()
            remote.credentials(sup.cfg.root)  # joined, with a readable credential
            shell = body.get("shell") if isinstance(body.get("shell"), str) and len(body.get("shell")) <= 64 else None
            title = body.get("title") if isinstance(body.get("title"), str) else None
            # through this client (its route and credential): the console's own address, which
            # the guard in front of it has already checked is this machine's
            result = await run_in_threadpool(remote.open_external, sup.cfg.root, request.path_params["device_id"],
                                             shell=shell, title=title, console=f"http://{request.url.netloc}")
        except LockError as exc:
            return lock_error(exc)
        except remote.RemoteError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        except OSError as exc:
            return JSONResponse({"error": f"无法打开终端：{exc}"}, status_code=500)
        return JSONResponse(result)

    async def end_visit(params: dict) -> dict:
        """Show one of :func:`visits` out."""
        remote_hub, ident = p2p_state.get("hub"), str(params.get("id") or "")
        return {"ended": remote_hub is not None and remote_hub.end(ident) or await screens.end_visit(ident)}

    async def end_remote_session(request: Request) -> JSONResponse:
        """The same for one of the active connections: this device's own also while it is locked or offline."""
        ended = await end_visit(request.path_params)
        return JSONResponse(ended) if ended["ended"] else await device_admin({"op": "end_session", "id": request.path_params["id"]})

    async def delete_device(request: Request) -> JSONResponse:
        return await device_admin({"op": "delete", "device_id": request.path_params["device_id"]})

    async def revoke_device(request: Request) -> JSONResponse:
        return await device_admin({"op": "revoke", "device_id": request.path_params["device_id"]})

    async def invites_api(request: Request) -> JSONResponse:
        """The local console's invite list and "邀请新设备" (``hub_call device_admin``, design §11.5)."""
        if request.method == "GET":
            return await device_admin({"op": "invite_list", "state": request.query_params.get("state", "unused")})
        if request.method == "DELETE":
            return await device_admin({"op": "invite_revoke", "invite_id": request.path_params["invite_id"]})
        body = await json_body(request)
        if body is None:
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        return await device_admin({"op": "invite_create", "label": body.get("label"), "ttl_s": body.get("ttl_s"),
                                   "agent_id": body.get("agent_id")})

    async def put_device_alias(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(body, dict) or "alias" not in body:
            return JSONResponse({"error": "body must be an object with an alias (string or null)"}, status_code=400)
        return await device_admin({"op": "set_alias", "device_id": request.path_params["device_id"],
                                   "alias": body["alias"]})

    async def put_device_location(request: Request) -> JSONResponse:
        """A device's position on the map, set by hand ({"lat", "lon", "label"?}), or null for automatic."""
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(body, dict) or "location" not in body:
            return JSONResponse({"error": "body must be an object with a location (object or null)"}, status_code=400)
        try:
            lock.require_unlocked()
        except LockError as exc:
            return lock_error(exc)
        return await device_admin({"op": "set_location", "device_id": request.path_params["device_id"],
                                   "location": body["location"]})

    async def put_device_relay(request: Request) -> JSONResponse:
        """中转设置 for a device ({"relay": {"mode", "allow", "max_streams", "max_members"}}), kept by the gateway."""
        body = await json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("relay"), dict):
            return JSONResponse({"error": "body must be an object with a relay object"}, status_code=400)
        try:
            lock.require_unlocked()
        except LockError as exc:
            return lock_error(exc)
        return await device_admin({"op": "set_relay", "device_id": request.path_params["device_id"],
                                   "relay": body["relay"]})

    # -- the inbox page and asks (decision D11, design §8.12), served by the gateway --
    async def gateway_call(op: str, args: dict, feature: str) -> JSONResponse:
        from .federation import RoutingError
        if not hub.available or feature not in hub.features:
            return JSONResponse({"error": "the gateway is not connected or has no inbox"}, status_code=409)
        try:
            return JSONResponse(await hub.call(op, args))
        except RoutingError as exc:
            status = 404 if str(exc).startswith("unknown ") else 400
            return JSONResponse({"error": str(exc)}, status_code=status)
        except asyncio.TimeoutError:
            return JSONResponse({"error": "the gateway did not answer"}, status_code=504)

    async def json_body(request: Request) -> dict | None:
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def inbox_api(request: Request) -> JSONResponse:
        name = request.scope["route_name"]
        params, query = request.path_params, request.query_params
        args: dict[str, Any] = {}
        if "viewer" in query:
            args["viewer"] = query["viewer"]
        if request.method in ("POST", "PUT"):
            body = await json_body(request)
            if body is None:
                return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        else:
            body = {}
        if name == "thread":
            args.update(thread_id=params["thread_id"], mark_read=query.get("mark_read", "1") not in ("0", "false"))
        elif name == "threads":
            if query.get("folder"):
                args["folder"] = query["folder"]
        elif name == "send":
            args.update(body)
        elif name == "archive":
            args.update(thread_id=params["thread_id"], archived=body.get("archived", True) is not False,
                        **{key: body[key] for key in ("upto",) if key in body})
        elif name == "delete":
            args.update(thread_id=params["thread_id"], **{key: body[key] for key in ("upto",) if key in body})
        elif name == "clear_archive":
            args.update({key: body[key] for key in ("as_of",) if key in body})
        elif name == "settings" and request.method == "PUT":
            args.update({key: body[key] for key in ("auto_archive",) if key in body})
        elif name == "asks":
            args["state"] = query.get("state", "open")
            if query.get("group") == "from":
                args["group"] = "from"
        elif name == "ask":
            args["ask_id"] = params["ask_id"]
        elif name == "answer":
            args.update(body, ask_id=params["ask_id"])
        elif name == "conversation":
            args.update(address=query.get("address", ""), limit=query.get("limit") or 200,
                        mark_read=query.get("mark_read") in ("1", "true"))
        elif name == "addresses":
            args["include_ended"] = query.get("include_ended") in ("1", "true")
        elif name == "set_address":
            args.update(address=params["address"], fields=body)
        args["op"] = name
        return await gateway_call("mail_local", args, features.INBOX)

    # projects (docs/projects.md §4.1, §11): the same routes as the cloud console's, through hub_call project_local
    # ({op, args}); without a gateway that has projects/1 every route answers {"code": "no_gateway"} (the page then
    # asks to connect)
    from . import projects_web as anx_projects_web
    project_routes = anx_projects_web.ProjectsWeb(call=anx_projects_web.local_call(hub)).routes()

    def inbox_route(path: str, name: str, methods: list[str]) -> Route:
        async def endpoint(request: Request, name=name):
            request.scope["route_name"] = name
            return await inbox_api(request)
        return Route(path, endpoint, methods=methods)

    async def asks_status(_request: Request) -> JSONResponse:
        """Whether the device plugin's request_user_input can go through the gateway."""
        return JSONResponse({"available": hub.available and features.ASK in hub.features})

    async def asks_create(request: Request) -> JSONResponse:
        body = await json_body(request)
        if body is None:
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        allowed = {"question", "title", "kind", "options", "allow_custom", "recommended", "context"}
        return await gateway_call("ask_create", {**{k: v for k, v in body.items() if k in allowed},
                                                 "origin": "request_user_input"}, features.ASK)

    async def agents_presence(request: Request) -> JSONResponse:
        """``anx hook claude|codex``: a session's id and prompt time (design §8.3 source 1).

        Recorded locally for ``session_probe`` and reported to the gateway
        (``hub_call presence_report``) when it takes them (``wake/1``).
        """
        body = await json_body(request)
        if body is None or body.get("kind") not in ("claude", "codex") or not isinstance(body.get("cwd"), str):
            return JSONResponse({"error": "body needs kind (claude or codex) and cwd"}, status_code=400)
        session_id = body.get("session_id") if isinstance(body.get("session_id"), str) else None
        event = str(body.get("event") or "")[:64]
        from .link.wake import probe as wake_probe
        if event in ("prompt", "UserPromptSubmit", "SessionStart", "turn"):
            wake_probe.hook_seen(body["kind"], body["cwd"], session_id)
        args = {"kind": body["kind"], "cwd": body["cwd"][:1000], "session_id": session_id, "event": event}
        if isinstance(body.get("title"), str) and body["title"].strip():
            # The session title (design §8.3); the gateway cleans and clips it.
            args["title"] = body["title"][:200]
            args["title_source"] = "prompt" if body.get("title_source") == "prompt" else "session"
        return await gateway_call("presence_report", args, "wake/1")

    async def asks_get(request: Request) -> JSONResponse:
        return await gateway_call("ask_get", {"ask_id": request.path_params["ask_id"]}, features.ASK)

    async def toast_answer(request: Request):
        """A toast button: a signed link that answers the question (via: toast)."""
        from starlette.responses import HTMLResponse
        from . import toast as toast_mod
        import html as html_mod
        ask_id, choice = request.query_params.get("ask", ""), request.query_params.get("choice", "")
        secret = await run_in_threadpool(toast_mod.link_secret, sup.cfg.state_dir)
        if not ask_id or not toast_mod.verify(secret, ask_id, choice, request.query_params.get("sig", "")):
            message = "这个回答链接无效；请在收件箱里作答。"
        else:
            response = await gateway_call("ask_answer", {"ask_id": ask_id, "choice": choice, "via": "toast"}, features.ASK)
            data = json.loads(response.body)
            if response.status_code != 200:
                message = f"没有记录回答：{data.get('error', '')}"
            elif data.get("already"):
                message = data.get("message") or "这个问题已经回答过了。"
            else:
                message = f"已回答：{choice}"
        page = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>agent-nexus</title>'
                f'<p>{html_mod.escape(message)}</p><p><a href="/#/inbox">打开收件箱</a></p></html>')
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    async def index(request: Request) -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    async def favicon(request: Request) -> FileResponse:
        return FileResponse(STATIC_DIR / "icon.png", media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    async def ping(request: Request) -> JSONResponse:
        return JSONResponse(manager_info(sup))

    async def shutdown(request: Request) -> JSONResponse:
        if request_exit is None:
            return JSONResponse({"error": "this manager has no shutdown hook"}, status_code=409)
        # Answer first; the server stops after the response has been sent.
        return JSONResponse({"message": "mcpm stopping; managed servers are stopping too"},
                            background=BackgroundTask(request_exit, "console API /api/manager/shutdown"))

    async def list_services(request: Request) -> JSONResponse:
        services = await run_in_threadpool(sup.snapshots)
        update = await run_in_threadpool(desktop.read_update, sup.cfg.root)
        from . import auto_update
        update = {**update, "deferral": auto_update.deferral_status(sup.cfg.root)}  # the Overview's 应用 card
        return JSONResponse({"manager": {**manager_info(sup), "cloud": dict(cloud_status), "app_update": update},
                             "services": services})

    # -- the desktop shell (design sections 9.2, 9.4, 9.6): read what it records,
    # ask it to act through `agent-nexus.exe <verb>` --
    async def app_update(_request: Request) -> JSONResponse:
        from . import auto_update
        # ``deferral``: an automatic install waiting for the device to be idle (auto_update.Deferral)
        return JSONResponse({**await run_in_threadpool(desktop.update_status, sup.cfg.root),
                             "deferral": auto_update.deferral_status(sup.cfg.root)})

    # -- 连接器: local MCP servers agent-nexus does not run, offered to the gateway --
    from . import local_connectors
    from .connectors.local import GatewayConnectors

    async def connectors_api(request: Request) -> JSONResponse:
        name = request.path_params.get("name")
        try:
            if request.method == "GET":
                return JSONResponse({"connectors": await run_in_threadpool(local_connectors.list_connectors, sup.cfg.root)})
            if request.method == "DELETE":
                await run_in_threadpool(local_connectors.delete, sup.cfg.root, name)
                return JSONResponse({"deleted": name})
            body = await json_body(request)
            if body is None:
                return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
            return JSONResponse({"connector": await run_in_threadpool(local_connectors.save, sup.cfg.root, name, body)})
        except local_connectors.ConnectorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)

    async def connector_test(request: Request) -> JSONResponse:
        try:
            return JSONResponse(await local_connectors.test(sup.cfg.root, request.path_params["name"]))
        except local_connectors.ConnectorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)

    async def app_update_mode(request: Request) -> JSONResponse:
        """``PUT /api/app/update/mode`` {mode: auto|notify|off}: the 自动更新 switch."""
        from . import auto_update
        body = await json_body(request) or {}
        try:
            mode = await run_in_threadpool(auto_update.set_mode, sup.cfg.root, str(body.get("mode") or ""))
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"mode": mode})

    async def app_update_verb(request: Request) -> JSONResponse:
        verb = "--apply-update" if request.url.path.endswith("/apply") else "--check-update"
        from . import auto_update
        if verb == "--check-update":
            return await _app_update_verb(verb)
        if auto_update.installing(sup.cfg.root):
            return JSONResponse({"error": "自动更新正在安装，请稍候"}, status_code=409)
        # The owner's 立即更新 never waits for the device to be idle; the automatic round stands
        # aside meanwhile (and keeps the start of its wait, should this install fail).
        with auto_update.by_hand(sup.cfg.root):
            return await _app_update_verb(verb)

    async def _app_update_verb(verb: str) -> JSONResponse:
        from . import linux_update
        if desktop.desktop_app() is None and linux_update.supported():
            # The Ubuntu package: check through the gateway, install with pkexec apt-get.
            try:
                if verb == "--check-update":
                    return JSONResponse({"started": "check-update",
                                         **await run_in_threadpool(linux_update.check, sup.cfg.root)})
                return JSONResponse(await run_in_threadpool(linux_update.apply, sup.cfg.root))
            except linux_update.UpdateError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
        if verb == "--apply-update" and not desktop.read_update(sup.cfg.root).get("available"):
            return JSONResponse({"error": "no update is known; check for updates first"}, status_code=409)
        if not await run_in_threadpool(desktop.run_verb, verb):
            return JSONResponse({"error": "the Agent Nexus desktop app was not found"}, status_code=409)
        return JSONResponse({"started": verb.removeprefix("--")})

    async def app_autostart(request: Request) -> JSONResponse:
        if _system_service():
            # The system service starts with the machine, and the window at every logon.
            return JSONResponse({"enabled": True, "system": True})
        if request.method == "PUT":
            body = await json_body(request)
            if body is None or not isinstance(body.get("enabled"), bool):
                return JSONResponse({"error": "body must be {\"enabled\": true|false}"}, status_code=400)
            switch = "on" if body["enabled"] else "off"
            if not await run_in_threadpool(desktop.run_verb, f"--set-autostart={switch}"):
                return JSONResponse({"error": "the Agent Nexus desktop app was not found"}, status_code=409)
            for _ in range(20):  # the shell writes the Run value; report what it did
                if await run_in_threadpool(desktop.autostart_enabled) == body["enabled"]:
                    break
                await asyncio.sleep(0.25)
        return JSONResponse({"enabled": await run_in_threadpool(desktop.autostart_enabled)})

    async def desktop_permissions(request: Request) -> JSONResponse:
        """This Mac's 屏幕录制 / 辅助功能 permissions for the remote desktop (docs/design.md §22.1): GET the
        state, POST ``{"action": ...}`` to ask macOS (``request`` / ``request_screen`` /
        ``request_accessibility``, through the desktop app) or open the pane (``open_screen`` /
        ``open_accessibility``): ``via`` app / core / pane, or none (nothing was missing); 409 when a
        permission is missing and nothing could ask. Elsewhere ``{"supported": false}``."""
        if sys.platform != "darwin":
            return JSONResponse({"supported": False})
        from . import vnc_mac
        if request.method == "POST":
            body = await json_body(request)
            action = (body or {}).get("action")
            if action in ("request", "request_screen", "request_accessibility"):
                kind = {"request": "all"}.get(action, action.removeprefix("request_"))
                how = await run_in_threadpool(vnc_mac.request, kind)
            elif action in ("open_screen", "open_accessibility"):
                how = "pane" if await run_in_threadpool(vnc_mac.open_pane, action.removeprefix("open_")) else ""
            else:
                return JSONResponse({"error": "action must be request, request_screen, request_accessibility, "
                                              "open_screen or open_accessibility"}, status_code=400)
            if not how:  # ("none": nothing asked for is missing -- granted already, a 200)
                return JSONResponse({"error": "nothing could ask macOS here", "supported": True,
                                     **await run_in_threadpool(vnc_mac.permissions)}, status_code=409)
            return JSONResponse({"supported": True, "via": how, **await run_in_threadpool(vnc_mac.permissions)})
        return JSONResponse({"supported": True, "desktop_app": desktop.desktop_app() is not None,
                             **await run_in_threadpool(vnc_mac.permissions)})

    async def rescan(request: Request) -> JSONResponse:
        await run_in_threadpool(sup.rescan)
        return JSONResponse({"services": await run_in_threadpool(sup.snapshots)})

    # -- plugins (design §6.5, docs/ui-spec.md §4.2): the user view of /api/services --
    from .plugins import installer as plugin_installer, manage as plugin_manage
    jobs = plugin_manage.Jobs(sup)

    def plugin_failure(exc: Exception) -> JSONResponse:
        if isinstance(exc, plugin_manage.PluginError):
            return JSONResponse({"error": str(exc), **exc.extra}, status_code=exc.status)
        if isinstance(exc, plugin_installer.InstallError):
            status = 404 if exc.code == "unknown" else 409 if exc.code in ("builtin", "not_managed", "busy", "name_taken") else 400
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)
        return _error(exc)

    async def plugins_list(_request: Request) -> JSONResponse:
        return JSONResponse({"plugins": await run_in_threadpool(plugin_manage.plugin_views, sup)})

    # -- the gateway's plugin repository (插件库, design §6.12) --
    from .plugins import hub_source

    async def repo_install_rpc(params: dict) -> dict:
        """Reverse RPC ``plugin_repo_install`` from the gateway console's "安装到…" or Git URL install."""
        try:
            if params.get("source") == "git" or params.get("url"):
                git_url = str(params.get("url") or "").strip()
                if not git_url:
                    return {"error": "请提供 Git 仓库地址", "code": "invalid_request"}
                source = plugin_installer.Source("git", url=git_url, ref=str(params.get("ref") or "").strip())
                job_id = jobs.start(source, enable=params.get("enable", True) is not False)
            else:
                job_id = jobs.start_hub(str(params.get("name") or ""), str(params.get("version") or ""),
                                        sha256=str(params.get("sha256") or ""), path=str(params.get("path") or ""),
                                        enable=params.get("enable", True) is not False, origin="gateway",
                                        size=params.get("size"))
        except (plugin_manage.PluginError, plugin_installer.InstallError) as exc:
            return {"error": str(exc), "code": "invalid_request"}
        return {"job_id": job_id}

    async def repo_job_rpc(params: dict) -> dict:
        """Reverse RPC ``plugin_repo_job``: the progress of an install the gateway started."""
        job = jobs.get(str(params.get("job_id") or ""), _bounded_int(str(params.get("since", 0)), 0, 0, 10**6))
        return job if job is not None else {"error": "没有这个安装任务（设备重启后任务记录会清空）"}

    hub.handlers.update(plugin_repo_install=repo_install_rpc, plugin_repo_job=repo_job_rpc)
    hub.extra_features = ("plugin_repo/1",)

    # -- remote terminal (term/1): the gateway console's 终端 and `agent-nexus term` --
    from . import terminal as anx_terminal

    terminals = None
    if getattr(sup.cfg, "terminal", True) and anx_terminal.available():
        from . import accounts as anx_accounts
        terminals = anx_terminal.Terminals(account=lambda: anx_accounts.effective(sup.cfg.root, "terminal"))
        hub.handlers.update(terminals.handlers())
        hub.on_attach.append(terminals.warm)  # the first 终端 must not wait for the shell / CLI scan
        hub.extra_features = (*hub.extra_features, anx_terminal.FEATURE, anx_terminal.FEATURE_PIPELINED)

    # -- the server desktop (system/1): what the remote terminal may do, as a desktop (sysdesk/) --
    from . import sysdesk
    server_desktop = None
    if terminals is not None and sysdesk.available():
        server_desktop = sysdesk.ServerDesktop(account=lambda: anx_accounts.effective(sup.cfg.root, "terminal"),
                                               history=sup.cfg.root / "state" / "server-desktop.jsonl")
        hub.handlers["sys_call"] = server_desktop.rpc
        hub.extra_features = (*hub.extra_features, sysdesk.FEATURE)

    # -- file transfer (files/1): this device's files for the others, relay and P2P --
    from . import file_share as anx_file_share
    file_share = None
    if getattr(sup.cfg, "files", True):
        from . import accounts as anx_accounts_files
        file_share = anx_file_share.FileShare(account=lambda: anx_accounts_files.effective(sup.cfg.root, "terminal"))
        file_share.made[wallpaper.PATH] = lambda: wallpaper.picture(sup.cfg.root)
        hub.handlers.update(file_share.handlers())
        hub.workspace_copy_unlocked = lambda: not lock.locked
        hub.extra_features = (*hub.extra_features, anx_file_share.FEATURE, anx_file_share.FEATURE_V2)

    # -- the wallpapers on the device page (wallpaper.py) --
    async def fetch_wallpaper(device_id: str) -> bytes | None:
        try:
            _meta, chunks = await file_transfer.relay_get(sup.cfg.root, device_id, wallpaper.PATH)
            return b"".join([chunk async for chunk in chunks])
        except file_transfer.TransferError as exc:
            if exc.status == 422:  # the device's own answer: it has none, or does not know the question
                return None
            raise

    wallpapers = wallpaper.Wallpapers(sup.cfg.root, fetch_wallpaper)

    async def device_wallpaper(request: Request) -> Response:
        """``GET /api/devices/{id}/wallpaper``: the picture on a device's desktop; nothing (204) when there is none to show."""
        device_id = request.path_params["device_id"]
        file = None
        with contextlib.suppress(OSError):
            if device_id == self_device()[0]:
                file = await asyncio.to_thread(wallpaper.picture, sup.cfg.root)
            elif not lock.locked:
                file = await wallpapers.get(device_id)
        if file is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        return FileResponse(file, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"})

    # -- copy jobs (fxjob/1, docs/design.md §18): file_copy runs here, the bytes go straight to the other device --
    from .file_copy_device import CopyJobs, FEATURE as FXJOB_FEATURE, Links

    def copy_hold(device_id: str):
        connector = p2p_state["connector"]
        return connector.hold(device_id) if connector is not None else contextlib.nullcontext()

    async def copy_link(device_id: str):
        """The 文件 page's route choice: a direct tunnel or a relay device, else None (the gateway relays)."""
        if p2p_state["connector"] is None:
            return None, "网关中转（这台设备没有直连组件）"
        if not await hub.wait_available(HUB_RECONNECT_WAIT_S):
            return None, "网关中转（与网关的连接正在重连）"
        return await files_link(device_id)

    copy_links = Links(copy_link, files_drop, copy_hold)
    def files_relay(device_id: str):
        return file_transfer.RelayClient(sup.cfg.root, device_id)

    # -- a server desktop's page: what the clipboard holds into a folder of its server
    from .file_copy import CopyError
    from .server_copies import ServerCopies
    server_copies = ServerCopies(copy_links, files_relay, file_share)

    # -- one clipboard for this computer and the ones a person works on from here (clip/1)
    clips = None
    if file_share is not None:
        from . import session_helper as anx_session
        from .clip_share import ClipShare
        served = sys.platform.startswith("linux") and os.geteuid() == 0  # a service: the login must get to the folder
        clips = ClipShare(anx_session.SOCKET_DIR if served else Path(sup.cfg.root), share=file_share, links=copy_links,
                          client=files_relay, clip=lambda do, **args: screens.clip(do, **args), features=device_features)
        hub.extra_features = (*hub.extra_features, features.CLIP)
    copy_jobs = None
    if file_share is not None and getattr(sup.cfg, "files_jobs", True):
        copy_jobs = CopyJobs(sup.cfg.root, file_share, links=copy_links,
                             me=lambda: joining.cloud_config(sup.cfg.root).get("agent_id") or "", lock=lock)
        hub.handlers.update(copy_jobs.handlers())
        hub.workspace_copy_routes = copy_jobs
        hub.extra_features = (*hub.extra_features, FXJOB_FEATURE)

    # -- the agent chat (agents/1, docs/agent-chat.md): CLIs, sessions and runs of this device --
    from .agents import hub as agents_hub_mod
    agents_state: dict[str, Any] = {"hub": None}
    if getattr(sup.cfg, "agents", True):
        from . import accounts as anx_accounts_agents
        from .federation import RoutingError as _AgentsRoutingError

        async def agents_gateway(op: str, args: dict) -> dict | None:
            """``hub_call`` for the hub (agent_handle); None when the gateway is away or too old."""
            if not hub.available or agents_hub_mod.FEATURE not in hub.features:
                return None
            if op == "prompt_library_get" and features.PROMPT_LIBRARY not in hub.features:
                return None
            try:
                binding = hub.connection_id
                result = await hub.call(op, args, timeout=15)
                if op == "prompt_library_get" and binding != hub.connection_id:
                    return None
                if op == "api_config_get" and isinstance(result, dict):
                    if binding != hub.connection_id:
                        return None
                    result["model_origin"] = hub.gateway_origin
                return result
            except _AgentsRoutingError as exc:
                return {"error": str(exc).removeprefix("locked: "), "code": "refused"}

        def agents_device() -> dict:
            cloud = joining.cloud_config(sup.cfg.root)
            gateway_url = cloud.get("url") if isinstance(cloud.get("url"), str) else ""
            with contextlib.suppress(Exception):
                gateway_url = joining.hub_url(gateway_url) or gateway_url
            return {"id": cloud.get("agent_id") or "", "gateway": gateway_url,
                    "name": joining.local_hostname()}

        def allow_full_remote() -> bool:
            """``agents.allow_full_remote`` as it is now (docs/projects.md §8.1): never changed from here, read on
            every remote open and every project turn."""
            return bool(getattr(sup.cfg, "agents_allow_full_remote", True))

        agents = agents_hub_mod.AgentHub(sup.cfg.root, account=lambda: anx_accounts_agents.effective(sup.cfg.root, "terminal"),
                                         gateway=agents_gateway, device=agents_device, mcp_link=mcp_link,
                                         allow_full_remote=allow_full_remote, storage=storage)
        agents_state["hub"] = agents
        agents_state["handlers"] = agents.handlers()
        # The owner's mail to a chat run's address becomes a turn of that run (docs/agent-chat.md §10): only the
        # gateway calls it, whether or not other devices may drive the chat here (agents.remote).
        hub.handlers.update(agents.mail_handlers())
        hub.extra_features = (*hub.extra_features, agents_hub_mod.MAIL_FEATURE)
        # Other devices and the cloud console only when allowed: an agent runs commands like a terminal does,
        # so ``agents.remote`` follows ``terminal.enabled`` unless set (registry.load_manager_config).
        if getattr(sup.cfg, "agents_remote", True):
            hub.handlers.update(agents_hub_mod.remote_handlers(
                # projects (docs/projects.md §4.2): join / leave / notice only from the gateway, only when other
                # devices may drive the chat here -- a device with agents.remote off hosts no project member
                {**agents_state["handlers"], **agents.project_handlers()}, allow_full=allow_full_remote,
                # files.enabled off: remote file views only reach the chat's attachments (managed tmp area)
                files=None if getattr(sup.cfg, "files", True) else agents.files,
                session_hub=agents, session_identity=lambda mark: verify_gateway_session_actor(mark)))
            hub.extra_features = (*hub.extra_features, agents_hub_mod.FEATURE, agents_hub_mod.PROJECT_FEATURE,
                                  features.PROMPT_LIBRARY)

    def verify_gateway_session_actor(mark):
        from .agents.sidebar import gateway_actor
        return gateway_actor(mark, hub.gateway_origin) if features.SESSION_OWNER in hub.features else None

    from .peer_agents import PeerAgents
    from .peer_trust import PeerError
    peer_runtime.agents = PeerAgents(peer_runtime, agents_state["hub"] if getattr(sup.cfg, "agents_remote", True) else None, lock)

    async def peer_agents_catalog(request: Request):
        if not peer_runtime._private(request):
            return peer_runtime.response({"devices": []}, 403)
        return peer_runtime.response(await peer_runtime.agents.catalog())

    async def agents_body(request: Request) -> dict | None:
        raw = await request.body()
        if not raw.strip():
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def prompt_libraries(request: Request):
        from .agents import prompt_library as library
        from .federation import RoutingError
        from .lock import LockError
        if not peer_runtime._private(request):
            return peer_runtime.response({"error": "只能在本机管理提示词库", "code": "forbidden"}, 403)
        action, scope = request.path_params.get("action"), request.path_params.get("scope")
        try:
            lock.require_unlocked()
            has_gateway = bool(hub.available and features.PROMPT_LIBRARY in hub.features)
            if scope is None:
                status = await asyncio.to_thread(peer_runtime.store.status)
                return peer_runtime.response({"gateway": has_gateway, "gateway_connected": bool(hub.available),
                    "networks": [{"id": n["id"], "name": n["name"], "owner": n["owner"]} for n in status["networks"]]})
            if action == "read" and request.method == "GET":
                if scope == "gateway":
                    if not has_gateway:
                        return peer_runtime.response({"error": "网关未连接或版本不支持共享提示词；不会改用其他库",
                            "code": "prompt_library_unsupported" if hub.available else "prompt_library_unavailable"}, 409)
                    epoch = hub.connection_id
                    result = await hub.call("prompt_library_get", {}, timeout=7)
                    if epoch != hub.connection_id or not isinstance(result, dict):
                        raise library.LibraryError("网关连接已改变", "prompt_library_unavailable")
                else:
                    result = await peer_runtime.prompts.read(scope)
            elif request.method == "POST" and action in ("save", "preview"):
                body = await library.request_body(request)
                if scope == "gateway":
                    raise library.LibraryError("请通过网关管理页面的所有者账户编辑共享模板", "forbidden")
                await peer_runtime.prompts.book(scope)
                result = await peer_runtime.prompts.save(scope, body) if action == "save" else await asyncio.to_thread(library.preview, body)
            else:
                return peer_runtime.response({"error": "不支持的提示词操作"}, 404)
            lock.require_unlocked()
            return peer_runtime.response(result, 409 if result.get("error") else 200)
        except LockError as exc:
            return peer_runtime.response(exc.body(), exc.status)
        except library.LibraryError as exc:
            return peer_runtime.response({"error": str(exc), "code": exc.code}, 403 if exc.code == "forbidden"
                                         else 409 if exc.code in ("prompt_library_unavailable", "prompt_revision_changed") else 400)
        except (PeerError, RoutingError, OSError, TimeoutError):
            return peer_runtime.response({"error": "无法确认此范围的提示词库", "code": "prompt_library_unavailable"}, 409)

    async def active_prompt_library(request: Request):
        """Same-origin editor. A mode/binding from the read cannot target a different library."""
        from .agents import prompt_library as library
        from .agents.prompts import PromptError
        from .federation import RoutingError
        from .network_mode import change, mode, NetworkModeError
        origin = request.headers.get("origin")
        if (not peer_runtime._private(request) or request.headers.get("X-ANX") != "1"
                or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                or (origin and origin != str(request.base_url).rstrip("/"))):
            return peer_runtime.response({"error": "只能在本机管理提示词库", "code": "forbidden"}, 403)

        def reject(message, code="prompt_scope", status=409):
            return peer_runtime.response({"error": message, "code": code}, status)

        def selection():
            lock.require_unlocked()
            network = mode(sup.cfg.root)
            if network == "gateway":
                binding = hub.connection_id or ""
                return {"scope": "gateway", "binding": "gateway:" + binding}
            if network in ("none", "peer"):
                return {"scope": "local", "binding": "local:" + network}
            raise NetworkModeError("网络模式冲突，请先确认使用的网络")

        action = request.path_params["action"]
        if ((request.method == "GET" and action not in ("scope", "read"))
                or (request.method == "POST" and action not in ("save", "preview"))):
            return reject("不支持的提示词操作", "unknown_op", 404)
        try:
            selected = selection()
            scope = selected["scope"]
            if action == "scope":
                return peer_runtime.response(selected)
            if request.headers.get("X-ANX-Prompt-Binding") != selected["binding"]:
                return reject("连接或网络模式已改变，请重新读取提示词库")
            payload = await library.request_body(request) if request.method == "POST" else {}
            if not isinstance(payload, dict):
                return reject("请求内容必须是 JSON 对象", "bad_request", 400)
            if selection() != selected:
                return reject("连接或网络模式已改变，请重新读取提示词库")
            if scope == "gateway":
                if not hub.available or not hub.connection_id or features.PROMPT_LIBRARY not in hub.features:
                    return reject("网关未连接或不支持提示词库，没有改用本机", "prompt_library_unavailable")
                args = {} if action == "read" else {"action": action, "data": payload}
                if action == "save":
                    with change(sup.cfg.root):
                        if selection() != selected or not hub.available:
                            return reject("连接或网络模式已改变，请重新读取提示词库")
                        result = await hub.call("prompt_library_manage", args, timeout=7)
                else:
                    result = await hub.call("prompt_library_get" if action == "read" else "prompt_library_manage", args, timeout=7)
            else:
                agent = agents_state["hub"]
                if agent is None:
                    return reject("本机未开启 Agent 提示词库", "disabled")
                prompts = agent.prompts
                if action == "read":
                    result = {**await asyncio.to_thread(prompts.op_prompts, {}), "writable": True}
                elif action == "preview":
                    result = await asyncio.to_thread(prompts.op_preview, payload)
                else:
                    def allowed():
                        try:
                            return selection() == selected
                        except (LockError, NetworkModeError, OSError):
                            return False
                    def save_local():
                        with change(sup.cfg.root):
                            if not allowed():
                                return {"error": "网络模式已改变", "code": "prompt_scope"}
                            if set(payload) == {"reset"} and isinstance(payload["reset"], str):
                                return prompts.reset(payload["reset"], allowed=allowed)
                            if set(payload) == {"fragments", "presets"}:
                                return prompts.save(payload, allowed=allowed)
                            return {"error": "请保存当前本机文档", "code": "bad_request"}
                    result = await asyncio.to_thread(save_local)
            if selection() != selected:
                return reject("连接或网络模式已改变，请重新读取并确认结果")
            if not isinstance(result, dict):
                return reject("提示词库返回了无效内容", "prompt_library_unavailable")
            return peer_runtime.response(result, 403 if result.get("code") == "forbidden" else 409 if result.get("error") else 200)
        except LockError as exc:
            return peer_runtime.response(exc.body(), exc.status)
        except NetworkModeError:
            return reject("无法确认网络模式，请检查网关或本机组网设置")
        except (library.LibraryError, PromptError) as exc:
            return reject(str(exc), exc.code)
        except (PeerError, RoutingError, OSError, TimeoutError):
            return reject("当前提示词库暂不可用，没有改用其他库", "prompt_library_unavailable")

    async def gateway_models(request: Request) -> JSONResponse:
        from .agents.api.managed import local_admin
        return await local_admin(request, sup.cfg.root, hub, lock, getattr(agents_state["hub"], "api", None))

    async def agents_local(request: Request) -> JSONResponse:
        """``POST /api/agents/local/{op}``: this device's agent chat, in process (no gateway needed).
        A handler's own ``{"error", "code"}`` comes back with HTTP 200."""
        op = request.path_params["op"]
        if op not in agents_hub_mod.OPS:
            return JSONResponse({"error": f"不支持的操作：{op}", "code": "unknown_op"}, status_code=404)
        if agents_state["hub"] is None:
            return JSONResponse({"error": "这台设备关闭了 Agent 对话（agent-nexus.json 里 agents.enabled 为 false）",
                                 "code": "disabled"}, status_code=409)
        params = await agents_body(request)
        if params is None:
            return JSONResponse({"error": "请求内容必须是 JSON 对象", "code": "bad_request"}, status_code=400)
        if op in ("agent_sidebar", "agent_run_open") and peer_runtime._private(request):
            from .agents.sidebar import LOCAL_ACTOR
            agent = agents_state["hub"]
            if op == "agent_sidebar":
                from .agents.sidebar import CATALOGUE_SOURCES
                source = params.get("source", "mine")
                grouped = isinstance(source,str) and source in CATALOGUE_SOURCES
                return peer_runtime.response(await agent.agent_sidebar(params, actor=LOCAL_ACTOR, can_read_external=True,
                                                                        catalogue=grouped))
            reference = params.get("prompt_ref")
            net = reference.get("scope") if isinstance(reference, dict) else None
            if isinstance(net, str) and net != "gateway":
                from .agents.prompt_library import LibraryError
                from .lock import LockError
                if params.get("project") is not None:
                    return peer_runtime.response({"error": "项目不能使用独立网络的提示词库", "code": "prompt_scope"}, 403)
                try:
                    doc = await peer_runtime.prompts.for_run(net, reference)
                except LockError as exc:
                    return peer_runtime.response(exc.body(), exc.status)
                except LibraryError as exc:
                    return peer_runtime.response({"error": str(exc), "code": exc.code}, 409)
                except PeerError:
                    return peer_runtime.response({"error": "未加入所选提示词网络", "code": "prompt_scope"}, 409)
                params.pop("prompt_ref")
                return peer_runtime.response(await agent.agent_run_open(params,
                    author=LOCAL_ACTOR if request.headers.get("X-ANX-Chat") == "1" else None,
                    shared_prompt={"doc": doc, "preset": reference["preset"], "peer": True}))
            if request.headers.get("X-ANX-Chat") == "1":
                return peer_runtime.response(await agent.agent_run_open(params, author=LOCAL_ACTOR))
        return JSONResponse(await agents_state["handlers"][op](params), headers={"Cache-Control": "no-store"})

    async def agents_remote(request: Request) -> JSONResponse:
        """``POST /api/agents/remote/{device_id}/{op}``: another device's agent chat through the gateway, with
        this device's credential (refused while this client is locked)."""
        op = request.path_params["op"]
        if op not in agents_hub_mod.OPS:
            return JSONResponse({"error": f"不支持的操作：{op}", "code": "unknown_op"}, status_code=404)
        try:
            lock.require_unlocked()
        except LockError as exc:
            return lock_error(exc)
        params = await agents_body(request)
        if params is None:
            return JSONResponse({"error": "请求内容必须是 JSON 对象", "code": "bad_request"}, status_code=400)
        try:
            device_id = request.path_params["device_id"]
            if device_id.startswith("peer."):
                if not peer_runtime._private(request):
                    return JSONResponse({"error": "只能通过本机控制台使用独立组网"}, status_code=403)
                result = await peer_runtime.agents.owner_call(device_id, op, params)
            else:
                chat = op == "agent_run_open" and request.headers.get("X-ANX-Chat") == "1" and peer_runtime._private(request)
                if chat:
                    result = await remote.agents_call(sup.cfg.root, device_id, op, params, chat=True)
                else:
                    result = await remote.agents_call(sup.cfg.root, device_id, op, params)
        except PeerError as exc:
            return peer_runtime.response({"error": str(exc), "code": "peer_unavailable"}, 409)
        except remote.RemoteError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    # -- P2P tunnels (muxi-p2p): this device's remote hub + tunnel agent, and connect-side links --
    from . import p2p as p2p_mod
    from .features import P2P as P2P_FEATURE
    from .remote_hub import FEATURE as REMOTE_HUB_FEATURE, RemoteHub
    from .remote_hub import Path as HubPath, hello as rh_hello, read_frame as rh_read_frame
    from .remote_hub import READY as rh_READY, ERROR as rh_ERROR

    # Windows: from <root>\tools\p2p, a path that survives updates (Windows Firewall asks per program path)
    from . import p2p_firewall
    p2p_exe = p2p_firewall.launch_path(p2p_mod.binary(sup.cfg.root), sup.cfg.root)
    p2p_daemon = None
    if p2p_exe:  # one process for both halves, however many devices are connected
        from .lifecycle import log_path as manager_log_path
        log_dir = manager_log_path(sup.cfg.root).parent
        p2p_daemon = p2p_mod.Daemon(p2p_exe, log_dir=log_dir / "p2p-connect", agent_log=log_dir / "p2p-agent.log",
                                    prepare=lambda: p2p_firewall.ensure(p2p_exe))
    p2p_state: dict[str, Any] = {"config": None, "daemon": p2p_daemon, "sidecar": None, "connector": None, "hub": None}

    from . import port_mapping
    import time as port_clock

    port_identity: dict[str, Any] = {"binding": None, "me": None, "locked": True, "checked": -1.0}

    def port_context():
        binding = hub.connection_id
        if not hub.available or not binding or features.REMOTE not in hub.features:
            return None
        now = port_clock.monotonic()
        if binding != port_identity["binding"] or now - port_identity["checked"] >= 0.25:
            # E2E data callbacks need an inexpensive guard. The local lock API
            # invalidates the cache synchronously; externally written state is
            # observed on the next quarter-second check.
            port_identity.update(binding=binding, checked=now, locked=lock.locked,
                                 me=joining.cloud_config(sup.cfg.root).get("agent_id"))
        me = port_identity["me"]
        return (binding, me) if me and not port_identity["locked"] else None

    async def port_dial(device_id, context):
        if port_context() != context:
            raise port_mapping.PortError("网关连接已变化", "gateway_changed")
        ticket = await fetch_ticket(device_id, "ports")
        if port_context() != context or ticket.get("server_id") != device_id:
            raise port_mapping.PortError("网关连接已变化", "gateway_changed")
        path, _, token = await p2p_link(device_id, "ports", ticket=ticket)
        if not path.secure or port_context() != context:
            raise port_mapping.PortError("缺少端到端连接或网关已变化", "port_unsupported")
        connector = p2p_state.get("connector")
        holder = connector.hold(path.relay_id or device_id) if connector else contextlib.nullcontext()
        with contextlib.ExitStack() as cleanup:
            cleanup.enter_context(holder)
            reader, writer = await path.open("ports", token)
            if port_context() != context:
                writer.close()
                raise port_mapping.PortError("网关连接已变化", "gateway_changed")
            return reader, port_mapping.HeldWriter(writer, cleanup.pop_all())

    def protected_ports():
        return (sup.cfg.port, getattr(p2p_state.get("hub"), "port", 0))

    port_maps = port_mapping.PortMaps(port_context, port_dial, protected_ports)
    port_cleanup_tasks = set()

    def release_port_intent(target, port, intent, context):
        if len(port_cleanup_tasks) >= 24 or port_context() != context:
            return  # the authenticated control or short startup expiry still owns cleanup
        async def close():
            if port_context() == context:
                with contextlib.suppress(Exception):
                    await hub.call("port_map_intent", {"action":"close","target":target,"port":port,"intent":intent},timeout=8)
        task = asyncio.create_task(close())
        port_cleanup_tasks.add(task)
        task.add_done_callback(port_cleanup_tasks.discard)

    def mapping_stopped(mapping):
        release_port_intent(mapping.peer,mapping.port,mapping.intent,mapping.context)

    port_maps.on_stop = mapping_stopped

    async def private_port_intent(args):
        # This reverse method exists only on the authenticated central
        # gateway connection, not as a local/public MCP or HTTP method.
        try:
            if not isinstance(args,dict) or set(args)!={"action","caller","port","intent"}:
                raise port_mapping.PortError("invalid mapping intent","bad_port_intent",400)
            current = port_context()
            if not current or p2p_state.get("hub") is None:
                raise port_mapping.PortError("device offline or locked","port_denied",403)
            args_binding = (args["caller"],args["port"],args["intent"],current[0])
            if args["action"]=="open":
                port_maps.auto_grant(*args_binding)
            elif args["action"]=="close":
                port_maps.auto_revoke(*args_binding)
            else:
                raise port_mapping.PortError("invalid mapping intent","bad_port_intent",400)
            return {"ok":True}
        except port_mapping.PortError as exc:
            return {"ok":False,"code":exc.code}

    async def port_mapping_api(request: Request) -> JSONResponse:
        import ipaddress
        from .federation import RoutingError

        def respond(data, status=200):
            return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

        try:
            address = ipaddress.ip_address(request.client.host if request.client else "")
        except ValueError:
            return respond({"error": "仅本机可管理端口映射"}, 403)
        address = getattr(address, "ipv4_mapped", None) or address
        if not address.is_loopback:
            return respond({"error": "仅本机可管理端口映射"}, 403)
        try:
            lock.require_unlocked()
            if request.method == "GET":
                return respond(port_maps.view())
            kind = request.path_params["kind"]
            if kind not in ("grants", "mappings"):
                return respond({"error": "无此操作"}, 404)
            binding = request.headers.get("X-ANX-Gateway")
            context = port_context()
            if not binding or binding != hub.gateway_id:
                raise port_mapping.PortError("网关已更换，请从设备列表重新打开", "gateway_changed")
            if not context:
                raise port_mapping.PortError(LINK_TEXT[link_note() or "reconnecting"], "hub_reconnecting")
            connection = context[0]
            if request.method == "DELETE":
                id = request.path_params["id"]
                (port_maps.revoke if kind == "grants" else port_maps.stop)(id)
                return respond(port_maps.view())
            body = await json_body(request)
            fields = {"peer", "port"} if kind == "grants" else {"peer", "port", "local_port"}
            allowed = (fields, fields | {"ttl_seconds"}) if kind == "grants" else (fields, fields | {"auto_grant"})
            if not isinstance(body, dict) or set(body) not in allowed:
                raise port_mapping.PortError("请求参数不符", "bad_request", 400)
            ttl = port_mapping.short_ttl(body["ttl_seconds"]) if "ttl_seconds" in body else None
            automatic = body.get("auto_grant",False)
            if type(automatic) is not bool:
                raise port_mapping.PortError("auto_grant must be boolean","bad_request",400)
            device_id = port_mapping.peer_id(body["peer"])
            port = port_mapping.port_number(body["port"])
            devices = await hub.call("device_admin", {"op": "list", "include_offline": False}, timeout=10)
            if port_context() != context:
                raise port_mapping.PortError("网关连接刚刚断开过，请重试", "gateway_changed")
            device = next((item for item in devices.get("devices", []) if item.get("device_id") == device_id
                           and item.get("online") and not item.get("revoked")), None)
            if device is None or device_id == context[1]:
                raise port_mapping.PortError("请选择仍在线的已授权设备", "port_device")
            if kind == "grants":
                if p2p_state.get("hub") is None:
                    raise port_mapping.PortError("本机不支持端口映射", "port_unsupported")
                return respond(port_maps.grant(device_id, port, connection, ttl_seconds=ttl), 201)
            if not device.get("port_mapping") or p2p_state.get("connector") is None:
                raise port_mapping.PortError("两端客户端及网关需支持端口映射", "port_unsupported")
            local_port = port_mapping.port_number(body["local_port"], automatic=True)
            if not automatic:
                return respond(await port_maps.create(device_id,port,local_port,connection),201)
            if device.get("port_mapping_auto") is not True:
                raise port_mapping.PortError("automatic grant unavailable; authorize the port on the target device",
                                             "port_auto_unavailable")
            import secrets
            intent = secrets.token_hex(16)
            mapped = False
            try:
                try:
                    result = await hub.call("port_map_intent",
                                            {"action":"open","target":device_id,"port":port,"intent":intent},timeout=12)
                except (RoutingError, asyncio.TimeoutError) as exc:
                    if str(exc) == "protected_port":
                        raise port_mapping.PortError("target port is protected","protected_port",403) from None
                    raise port_mapping.PortError("target did not authorize the exact mapping","port_auto_denied") from None
                if port_context() != context or not isinstance(result,dict) or result.get("ok") is not True:
                    raise port_mapping.PortError("automatic port grant could not be verified","port_auto_denied")
                response = await port_maps.create(device_id,port,local_port,connection,intent=intent)
                mapped = True
                return respond(response,201)
            finally:
                if not mapped:
                    release_port_intent(device_id,port,intent,context)
        except LockError as exc:
            return respond(exc.body(), exc.status)
        except port_mapping.PortError as exc:
            return respond({"error": str(exc), "code": exc.code}, exc.status)
        except (RoutingError, remote.RemoteError, asyncio.TimeoutError, OSError, ValueError, KeyError, AttributeError):
            return respond({"error": "无法建立映射，请确认设备在线且目标端已授权此端口", "code": "port_unavailable"}, 409)


    # -- the UDP lane's rollout (lane-metrics/1, lane_metrics.py / lane_rollout.py)
    lane_metrics_modes = ("off", "lan", "on")
    #: the stage the gateway names for a device with remote.udp_lane ``auto`` (off until it says otherwise)
    lane_rollout_state = {"mode": "off"}

    def lane_mode_now() -> str:
        """This device's lane mode now: remote.udp_lane, or for ``auto`` the gateway's stage."""
        configured = getattr(sup.cfg, "remote_udp_lane", "on")
        if configured == "auto":
            return lane_rollout_state["mode"]
        return configured if configured in lane_metrics_modes else "off"

    # -- remote desktop: a process of its own (desktop_process.py), this computer's screen and the viewers here
    from .child import LinkError
    from .desktop_process import SERVICES as DESKTOP_SERVICES
    from .desktop_process import DesktopProcess, Viewing

    def screen_service() -> str | None:
        """What shares this computer's screen (desktop_part.DesktopPart.start), or None."""
        from . import session_helper, vnc
        if not getattr(sup.cfg, "desktop", True):
            return None
        if session_helper.supported() and session_helper.graphical_target():
            return "helpers"  # the core is the system service: the person's own session shares the screen
        ok, why, code = vnc.available()
        if ok or code in vnc.GRANTABLE:
            # a missing macOS permission is still offered: the viewer gets the code and the guidance
            return "own"
        log.info("remote desktop not offered here: %s", why)
        return None

    def desktop_lane() -> dict:
        config = p2p_state["config"] or {}
        return {"mode": lane_mode_now(), "setting": getattr(sup.cfg, "remote_udp_lane", "on"),
                "reflectors": [r for r in config.get("reflectors") or [] if isinstance(r, str)]}

    def route_tunnel() -> None:
        """Which process of this device takes which of the tunnel's streams and media packets."""
        if p2p_state["sidecar"] is not None:
            p2p_state["sidecar"].route(screens.ports, [*terminal_media, *screens.media])

    #: the UDP port of this process's own lane endpoint (term_fast.py), once there is one
    terminal_media: list[int] = []
    screens = None
    from .lifecycle import log_path as manager_log_path
    screens = DesktopProcess(sup.cfg.root, name=joining.local_hostname(), service=screen_service(), host=sup.cfg.host,
                             console_port=sup.cfg.port, lane=desktop_lane, connector=lambda: p2p_state["connector"],
                             routes_changed=route_tunnel,
                             stderr=manager_log_path(sup.cfg.root).with_name("remote-desktop.stderr.log"))
    screens.connect, screens.fresh_ticket, screens.redial = desktop_connect, desktop_ticket, desktop_redial
    screens.relay_alloc, screens.direct_now = take_udp_alloc, desktop_direct
    if p2p_exe and getattr(sup.cfg, "terminal", True) and anx_terminal.available():
        remote_hub = RemoteHub(terminals, files=file_share, ports=port_maps, system=server_desktop, clips=clips)
        # relay/2: the gateway decides whether this device relays (relay_policy.py, docs/relay-mesh.md);
        # relay/1 as well when its own relay.mode is on, for a gateway older than that
        from .features import RELAY as RELAY_FEATURE, RELAY2 as RELAY2_FEATURE
        hub.extra_features = (*hub.extra_features, RELAY2_FEATURE)
        if relay_state["local"] == "on":
            hub.extra_features = (*hub.extra_features, RELAY_FEATURE)
        if screens.service is not None:
            hub.extra_features = (*hub.extra_features, "desktop/1", "desktop/2", "desktop/3", "desktop/4")
            if sys.platform == "win32":
                hub.extra_features = (*hub.extra_features, features.PASSIVE_DESKTOP)
        p2p_state["hub"] = remote_hub
        screens.hosting = remote_hub.active
        remote_hub.on_visits = screens.on_visits = lambda: links_task["wake"].set()
        apply_relay_role({"relay": relay_state["local"] == "on"})  # until the gateway says otherwise

        async def remote_ticket(params: dict) -> dict:
            return await (screens.ticket if params.get("service") in DESKTOP_SERVICES else remote_hub.issue)(params)
        hub.handlers["remote_ticket"] = remote_ticket
        hub.handlers["visit_end"] = end_visit
        hub.handlers["private_port_intent"] = private_port_intent
        hub.handlers["relay_role"] = relay_role_call
        hub.handlers["relay_udp_alloc"] = relay_udp_alloc_call
        if getattr(sup.cfg, "relay_udp", True):  # relay-udp/1: the lane's forwarder while it relays
            from .features import RELAY_UDP as RELAY_UDP_FEATURE
            hub.extra_features = (*hub.extra_features, RELAY_UDP_FEATURE)
        # resume/1: end-to-end on direct streams too, resumable desktop sessions (resume.py)
        hub.extra_features = (*hub.extra_features, REMOTE_HUB_FEATURE, RESUME_FEATURE, port_mapping.FEATURE, port_mapping.AUTO_FEATURE)
        # lane/1: the desktop's video over a direct UDP lane (lane.py), when remote.udp_lane is lan / on
        # (auto: the stage the gateway names, lane-metrics/1 -- off until it says otherwise)
        if getattr(sup.cfg, "remote_udp_lane", "on") in ("lan", "on", "auto"):
            hub.extra_features = (*hub.extra_features, "lane/1")
        p2p_state["sidecar"] = p2p_mod.AgentSidecar(p2p_daemon)
    if p2p_daemon is not None:
        p2p_state["connector"] = p2p_mod.Connector(p2p_daemon)
        p2p_state["connector"].on_change = screens.tunnel_changed

    from .peer_streams import PeerPath, RemoteStreams, nonprivileged_terminal
    from .peer_agents import parse_ref

    def peer_path(ref, request):
        if not peer_runtime._private(request):
            raise PeerError("只能通过本机控制台操作独立组网设备")
        network, target = parse_ref(ref)
        return PeerPath(peer_runtime.require_service(), network, target)

    async def peer_device_catalog(request):
        ref = request.path_params["ref"]
        try:
            lock.require_unlocked()
            path = peer_path(ref, request)
            caps = await path.peer_service.probe(path.network, path.target, "capabilities")
            services = caps.get("services", [])
            return peer_runtime.response({"devices": [{"device_id": ref, "display_name": caps.get("name") or path.target[:8],
                "online": True, "terminal": "terminal" in services, "desktop": "desktop" in services,
                "files": "files.read" in services, "files_write": "files.write" in services,
                "port_mapping": "ports" in services,
                "os_family": caps.get("os_family")}], "lock": lock.state()})
        except (PeerError, LockError):
            return peer_runtime.response({"devices": [], "lock": lock.state()}, 409)

    from .peer_ports import PeerPorts
    peer_runtime.ports = PeerPorts(peer_runtime, lambda: (*protected_ports(), (peer_runtime.listener or (None, 0))[1]))
    peer_runtime.remote = RemoteStreams(sup.cfg.root, terminals=nonprivileged_terminal(sup.cfg.root, terminals),
                                        desktop=screens if screens is not None and screens.service else None,
                                        files=file_share is not None, ports=peer_runtime.ports)

    async def p2p_config() -> dict | None:
        await gateway_ready()
        if P2P_FEATURE not in hub.features:
            return None
        if p2p_state["config"] is None:
            p2p_state["config"] = await hub.call("p2p_config", {}, timeout=20)
        return p2p_state["config"]

    async def start_tunnel_agent() -> None:
        remote_hub, sidecar = p2p_state["hub"], p2p_state["sidecar"]
        if remote_hub is None or sidecar is None:
            return
        p2p_state["config"] = None  # a reconnect may mean another gateway
        try:
            config = await p2p_config()
            if config is None:
                return
            if not remote_hub.port:
                await remote_hub.start()
            screens.lane_changed()
            if lane_mode_now() != "off":
                try:
                    from . import lane as lane_mod
                    terminal_media[:] = [(await lane_mod.LaneEndpoint.get()).local_udp_port]
                except Exception as exc:
                    log.debug("p2p udp target endpoint unavailable: %s", exc)
            route_tunnel()
            sidecar.apply(config, remote_hub.port)
        except Exception as exc:
            log.warning("p2p tunnel agent not started: %s", exc)

    hub.on_attach.append(start_tunnel_agent)

    async def p2p_firewall_api(request: Request) -> JSONResponse:
        """``GET|POST /api/p2p/firewall {action: allow|remove}``: the inbound rule for the tunnel agent
        (Windows; p2p_firewall.py). POST: the service does it itself, any other core asks through UAC."""
        program = Path(p2p_exe or p2p_firewall.stable_dir(sup.cfg.root) / p2p_firewall.EXE)
        if request.method == "POST":
            body = await json_body(request) or {}
            if body.get("action") not in ("allow", "remove"):
                return JSONResponse({"error": "action must be allow or remove"}, status_code=400)
            result = await run_in_threadpool(p2p_firewall.request, sup.cfg.root, program, body["action"] == "allow")
            if not result.get("ok"):
                return JSONResponse(result, status_code=409)
        return JSONResponse(await run_in_threadpool(p2p_firewall.status, program), headers={"Cache-Control": "no-store"})

    # -- relay mesh (docs/relay-mesh.md): standing tunnels to the nearest relays --
    if p2p_state["connector"] is not None and getattr(sup.cfg, "mesh", True):
        from .mesh import MeshManager
        p2p_state["mesh"] = MeshManager(
            me=lambda: joining.cloud_config(sup.cfg.root).get("agent_id") or "",
            is_relay=relay_state["on"],
            list_devices=mesh_devices, tunnel_port=tunnel_port, warm=mesh_warm,
            connector=p2p_state["connector"])

        async def start_mesh() -> None:
            mesh = p2p_state.get("mesh")
            try:
                if mesh is not None and await p2p_config() is not None:
                    mesh.start()
            except Exception as exc:
                log.info("relay mesh not started: %s", exc)

        hub.on_attach.append(start_mesh)

    links_task: dict[str, Any] = {"task": None, "wake": asyncio.Event()}

    def visits() -> list[dict]:
        """Who controls this device now, for the gateway's active connections."""
        import time as _time
        now, remote_hub = _time.time(), p2p_state.get("hub")
        rows = [*(remote_hub.visits.values() if remote_hub is not None else ()), *screens.visits]
        return [{"id": row["id"], "service": row["service"], "caller": row["caller"], "name": row["name"],
                 "age_s": max(0.0, now - row["since"])} for row in rows]

    def apply_lane_rollout(value) -> None:
        """The gateway's stage for a device with remote.udp_lane ``auto`` (lane_rollout.py): off / lan / on."""
        mode = value.get("mode") if isinstance(value, dict) else None
        mode = mode if mode in lane_metrics_modes else "off"
        if mode != lane_rollout_state["mode"]:
            log.info("UDP lane: the gateway's rollout stage is %s (was %s)", mode, lane_rollout_state["mode"])
            lane_rollout_state["mode"] = mode
            screens.lane_changed()

    async def report_links_forever() -> None:
        """Tell the gateway how this device reaches the others and who controls it (``links/1``), every 30 s and
        when somebody came or left.

        The gateway console draws everyone's reports as one picture; the call's own round trip
        is this device's latency to the gateway, shown next to 在线 everywhere.
        """
        import time as _time
        from .features import LANE_METRICS, LINKS
        while True:
            links_task["wake"].clear()
            try:
                if hub.available and LINKS in hub.features:
                    links = [{"peer": peer, "kind": link["state"], "via": link.get("via_id") or "",
                              "rtt_ms": link.get("rtt_ms"), "pinned": bool(link.get("pinned"))}
                             for peer, link in (await connection_snapshot()).items()]
                    args: dict[str, Any] = {"links": links, "gateway_rtt_ms": gateway_rtt["ms"], "visits": visits()}
                    if LANE_METRICS in hub.features and getattr(sup.cfg, "remote_udp_lane", "on") != "off":
                        args.update(await screens.report())  # lanes, lane_totals (lane_metrics.py)
                    if p2p_state.get("hub") is not None:
                        with contextlib.suppress(Exception):
                            await sync_udp_relay()
                        args["relay"] = await asyncio.to_thread(relay_report)  # reads the tunnel agent's log
                    started = _time.monotonic()
                    reply = await hub.call("links_report", args, timeout=10)
                    gateway_rtt["ms"] = (_time.monotonic() - started) * 1000
                    if isinstance(reply, dict) and LANE_METRICS in hub.features:
                        apply_lane_rollout(reply.get("lane_rollout"))
                    elif lane_rollout_state["mode"] != "off":
                        apply_lane_rollout(None)  # a gateway without lane-metrics/1 names no stage: off
                    if isinstance(reply, dict) and isinstance(reply.get("relay_role"), dict):
                        apply_relay_role(reply["relay_role"])
                        if p2p_state.get("hub") is not None:
                            with contextlib.suppress(Exception):
                                await sync_udp_relay()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("links report failed: %s", exc)
            await asyncio.sleep(0.3)  # several changes at once are one report
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(links_task["wake"].wait(), 30)

    async def start_links_report() -> None:
        if links_task["task"] is None or links_task["task"].done():
            links_task["task"] = asyncio.ensure_future(report_links_forever())

    hub.on_attach.append(start_links_report)

    #: device id -> (monotonic time, round trip ms) through its direct tunnel
    rtt_cache: dict[str, tuple[float, float]] = {}

    #: the round trip of the last ``links_report`` call: this device's latency to the gateway
    gateway_rtt: dict[str, float | None] = {"ms": None}

    async def connection_snapshot() -> dict[str, dict]:
        """How this device reaches every other one right now (device id -> state, route, rtt)."""
        import time as _time
        from .mesh import ping as mesh_ping
        connector = p2p_state["connector"]
        now = _time.monotonic()
        devices: dict[str, dict] = {}
        direct: dict[str, int] = {}
        for target, link in list(getattr(connector, "links", {}).items()):
            if link.alive:
                devices[target] = {"state": "direct", "route": link.route,
                                   "pinned": target in getattr(connector, "pinned", set())}
                direct[target] = link.port
        for target, task in direct_pending.items():
            if not task.done() and target not in devices:
                devices[target] = {"state": "punching", "route": "正在打洞直连"}
        for target, seen in route_seen.items():
            if target not in devices and _time.time() - seen["at"] < 600 and seen["kind"] in ("relay", "gateway"):
                devices[target] = {"state": seen["kind"], "route": seen["route"], "via": seen.get("via", ""),
                                   "via_id": seen.get("via_id", "")}

        async def measure(target: str, port: int) -> None:
            cached = rtt_cache.get(target)
            if cached and now - cached[0] < 20:
                devices[target]["rtt_ms"] = round(cached[1])
                return
            try:
                ms = await mesh_ping(port, count=1, timeout=2.0)
            except Exception:
                return
            rtt_cache[target] = (now, ms)
            devices[target]["rtt_ms"] = round(ms)

        await asyncio.gather(*(measure(t, port) for t, port in direct.items()))
        return devices

    async def remote_connections(_request: Request) -> JSONResponse:
        """This device's connection to every other one, for the 设备 page and its topology view."""
        devices = await connection_snapshot()
        mesh = p2p_state.get("mesh")
        rtt = gateway_rtt["ms"]
        origin = ""
        with contextlib.suppress(Exception):
            origin = remote.credentials(sup.cfg.root)[0]
        return JSONResponse({"me": joining.cloud_config(sup.cfg.root).get("agent_id"),
                             "gateway": {"origin": origin, "online": hub.available, "link": link_note(),
                                         "rtt_ms": round(rtt) if rtt is not None else None},
                             "relay": relay_state["on"],
                             "mesh": mesh.status() if mesh is not None else None,
                             "devices": devices})

    peer_diagnostic_active = False

    async def remote_peer_diagnostic(request: Request) -> JSONResponse:
        from . import peer_diagnostic
        from .mesh import ping as mesh_ping
        nonlocal peer_diagnostic_active

        def reply(data, status=200):
            return JSONResponse(data, status_code=status, headers={"Cache-Control":"no-store"})

        if not peer_diagnostic.local_only(request.client.host if request.client else None):
            return reply(peer_diagnostic.unavailable("local_only"), 403)
        try:
            lock.require_unlocked()
        except LockError:
            return reply(peer_diagnostic.unavailable("locked"), 423)
        if peer_diagnostic_active:
            return reply(peer_diagnostic.unavailable("busy"), 429)

        async def permitted(peer):
            devices = await hub.call("device_admin", {"op":"list","include_offline":False}, timeout=2)
            return any(d.get("device_id")==peer and d.get("online") and not d.get("revoked")
                       for d in devices.get("devices", ()))

        peer_diagnostic_active = True
        gateway = request.headers.get("X-ANX-Gateway")
        try:
            return reply(await peer_diagnostic.measure(
                request.path_params["device_id"], hub.connection_id if gateway and gateway == hub.gateway_id else None,
                current=port_context, get_connector=lambda:p2p_state["connector"],
                permitted=permitted, ping=mesh_ping))
        finally:
            peer_diagnostic_active = False

    async def remote_connect(request: Request) -> JSONResponse:
        """Build (or reuse) the connection to a device now, so the first 终端 / 文件 / 桌面 is instant."""
        try:
            lock.require_unlocked()
            path, route, _ticket = await p2p_link(request.path_params["device_id"], "terminal")
            return JSONResponse({"route": route, "relayed": path.relayed})
        except LockError as exc:
            return lock_error(exc)
        except remote.RemoteError as exc:
            return JSONResponse(exc.body(), status_code=exc.status)
        except Exception as exc:
            return JSONResponse({"error": str(exc)[:200]}, status_code=502)

    async def mesh_status(_request: Request) -> JSONResponse:
        mesh = p2p_state.get("mesh")
        if mesh is None:
            return JSONResponse({"enabled": False})
        return JSONResponse({"enabled": True, **mesh.status()})

    async def repo_listing() -> tuple[dict | None, JSONResponse | None]:
        try:
            hub_source.link(sup.cfg.root)
        except hub_source.HubError as exc:
            if exc.code == "not_joined":  # the install dialog then has no 插件库 tab
                return None, JSONResponse({"available": False, "packages": [], **exc.body()}, status_code=exc.status)
        if not hub.available:
            return None, JSONResponse({"available": False, "packages": [], "code": "not_connected",
                                       "error": "没有连上网关：连上之后才能看到插件库"}, status_code=409)
        if "plugin_repo/1" not in hub.features:
            return None, JSONResponse({"available": False, "packages": [], "code": "unsupported_gateway",
                                       "error": "网关版本太旧，还没有插件库"}, status_code=409)
        views = await run_in_threadpool(plugin_manage.plugin_views, sup)
        try:
            return await run_in_threadpool(hub_source.packages, sup.cfg.root, views), None
        except hub_source.HubError as exc:
            return None, JSONResponse({"available": False, "packages": [], **exc.body()}, status_code=exc.status)

    async def repo_list(_request: Request) -> JSONResponse:
        data, failure = await repo_listing()
        return failure if failure is not None else JSONResponse(data)

    async def repo_install(request: Request) -> JSONResponse:
        """``POST /api/plugin-repo/install {name, version?}``: install from the 插件库 on this device."""
        body = await json_body(request)
        if body is None or not isinstance(body.get("name"), str):
            return JSONResponse({"error": "需要插件名"}, status_code=400)
        data, failure = await repo_listing()
        if failure is not None:
            return failure
        matches = [p for p in data["packages"] if p["name"] == body["name"]
                   and (not body.get("version") or p["version"] == body["version"])]
        if body.get("version") is None:
            matches = [p for p in matches if p.get("latest")] or matches
        if not matches:
            return JSONResponse({"error": f"插件库里没有 {body['name']} {body.get('version') or ''}".strip(),
                                 "code": "unknown_package"}, status_code=404)
        package = matches[0]
        try:
            job_id = jobs.start_hub(package["name"], package["version"], sha256=package["sha256"],
                                    path=f"/api/plugin-repo/{package['name']}/{package['version']}/download",
                                    enable=body.get("enable", True) is not False, size=package.get("size"))
        except plugin_manage.PluginError as exc:
            return plugin_failure(exc)
        return JSONResponse({"job_id": job_id, "name": package["name"], "version": package["version"]}, status_code=202)

    async def plugin_get(request: Request) -> JSONResponse:
        try:
            return JSONResponse({"plugin": await run_in_threadpool(plugin_manage.plugin_view, sup, request.path_params["name"])})
        except SupervisorError as exc:
            return _error(exc)

    async def plugin_upload(request: Request) -> JSONResponse:
        """``POST /api/plugins/uploads?filename=x.zip`` with the archive as the body → ``{upload_id}``."""
        data = await request.body()
        if not data:
            return JSONResponse({"error": "没有收到文件"}, status_code=400)
        try:
            upload_id = await run_in_threadpool(jobs.save_upload, request.query_params.get("filename", ""), data)
        except plugin_manage.PluginError as exc:
            return plugin_failure(exc)
        return JSONResponse({"upload_id": upload_id, "size": len(data)})

    async def plugin_suggestions(_request: Request) -> JSONResponse:
        return JSONResponse({"folders": await run_in_threadpool(plugin_manage.suggestions, sup.cfg.root)})

    async def plugin_inspect(request: Request) -> JSONResponse:
        body = await json_body(request)
        if body is None:
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        try:
            source = plugin_installer.source_from_body(body, jobs.uploads_dir())
            return JSONResponse(await run_in_threadpool(plugin_installer.inspect, sup.cfg.root, source))
        except (plugin_installer.InstallError, plugin_manage.PluginError) as exc:
            return plugin_failure(exc)

    async def plugin_install(request: Request) -> JSONResponse:
        body = await json_body(request)
        if body is None:
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        try:
            source = plugin_installer.source_from_body(body, jobs.uploads_dir())
            port = body.get("port")
            port = int(port) if port not in (None, "") else None
        except plugin_installer.InstallError as exc:
            return plugin_failure(exc)
        except (TypeError, ValueError):
            return JSONResponse({"error": "端口必须是数字"}, status_code=400)
        job_id = jobs.start(source, enable=body.get("enable", True) is not False, port=port)
        return JSONResponse({"job_id": job_id}, status_code=202)

    async def plugin_job(request: Request) -> JSONResponse:
        job = jobs.get(request.path_params["job_id"], _bounded_int(request.query_params.get("since"), 0, 0, 10**6))
        if job is None:
            return JSONResponse({"error": "没有这个安装任务"}, status_code=404)
        return JSONResponse(job)

    async def plugin_act(request: Request) -> JSONResponse:
        name, action = request.path_params["name"], request.path_params["action"]
        try:
            if action in ("enable", "disable"):
                return JSONResponse(await run_in_threadpool(plugin_manage.set_enabled, sup, name, action == "enable"))
            if action not in ACTIONS:
                return JSONResponse({"error": f"unknown action: {action}"}, status_code=404)
            kwargs = {} if action == "start" else {"takeover": request.query_params.get("takeover") in ("1", "true")}
            message = await run_in_threadpool(getattr(sup, action), name, **kwargs)
            await run_in_threadpool(sup.tick)
            return JSONResponse({"message": message, "plugin": await run_in_threadpool(plugin_manage.plugin_view, sup, name)})
        except (SupervisorError, plugin_manage.PluginError) as exc:
            return plugin_failure(exc)

    async def plugins_enable_many(request: Request) -> JSONResponse:
        body = await json_body(request)
        names = body.get("names") if body else None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return JSONResponse({"error": "body must be {\"names\": [...]}"}, status_code=400)
        done, errors = [], []
        for name in names:
            try:
                done.append((await run_in_threadpool(plugin_manage.set_enabled, sup, name, True))["plugin"])
            except (SupervisorError, plugin_manage.PluginError) as exc:
                errors.append({"name": name, "error": str(exc)})
        return JSONResponse({"plugins": done, "errors": errors})

    async def plugin_config(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            if request.method == "GET":
                return JSONResponse(await run_in_threadpool(plugin_manage.get_config, sup, name))
            body = await json_body(request)
            if body is None:
                return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
            return JSONResponse(await run_in_threadpool(plugin_manage.put_config, sup, name, body))
        except (SupervisorError, plugin_manage.PluginError) as exc:
            return plugin_failure(exc)

    async def plugin_delete(request: Request) -> JSONResponse:
        purge = request.query_params.get("purge") in ("1", "true")
        try:
            return JSONResponse(await run_in_threadpool(jobs.uninstall, request.path_params["name"], purge))
        except (plugin_installer.InstallError, SupervisorError) as exc:
            return plugin_failure(exc)

    async def local_page(_request: Request) -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


    async def get_service(request: Request) -> JSONResponse:
        try:
            return JSONResponse(await run_in_threadpool(sup.snapshot, request.path_params["name"]))
        except SupervisorError as exc:
            return _error(exc)

    async def get_icon(request: Request) -> Response:
        try:
            spec = sup.spec(request.path_params["name"])
        except SupervisorError as exc:
            return _error(exc)
        path, problem = await run_in_threadpool(spec.icon_file)
        if path is None:
            return JSONResponse({"error": problem or "no icon"}, status_code=404)
        return FileResponse(path, media_type=ICON_TYPES[path.suffix.lower()], headers=ICON_HEADERS)

    async def act(request: Request) -> JSONResponse:
        name, action = request.path_params["name"], request.path_params["action"]
        if action not in ACTIONS:
            return JSONResponse({"error": f"unknown action: {action}"}, status_code=404)
        kwargs = {} if action == "start" else {"takeover": request.query_params.get("takeover") in ("1", "true")}
        try:
            message = await run_in_threadpool(getattr(sup, action), name, **kwargs)
            await run_in_threadpool(sup.tick)
            return JSONResponse({"message": message, "service": await run_in_threadpool(sup.snapshot, name)})
        except SupervisorError as exc:
            return _error(exc)

    async def put_config(request: Request) -> JSONResponse:
        from .service_config import configure_service
        name = request.path_params["name"]
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        result = await run_in_threadpool(configure_service,sup,name,body)
        return JSONResponse(result["body"],status_code=result["status"])

    async def get_logs(request: Request) -> JSONResponse:
        try:
            path = sup.log_path(request.path_params["name"], request.query_params.get("source", "stdout"))
        except SupervisorError as exc:
            return _error(exc)
        lines = _bounded_int(request.query_params.get("lines"), 400, 1, 5000)
        text, offset = await run_in_threadpool(logs.tail, path, lines)
        return JSONResponse({"path": str(path), "text": text, "offset": offset})

    async def stream_logs(request: Request) -> StreamingResponse | JSONResponse:
        try:
            path = sup.log_path(request.path_params["name"], request.query_params.get("source", "stdout"))
        except SupervisorError as exc:
            return _error(exc)
        lines = _bounded_int(request.query_params.get("lines"), 400, 1, 5000)

        def size() -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0

        async def events():
            text, offset = await run_in_threadpool(logs.tail, path, lines)
            yield _sse({"reset": True, "text": text, "offset": offset, "path": str(path)})
            quiet = 0.0
            while not await request.is_disconnected():
                if await run_in_threadpool(size) < offset:  # rotated or truncated
                    text, offset = await run_in_threadpool(logs.tail, path, lines)
                    yield _sse({"reset": True, "text": text, "offset": offset, "path": str(path)})
                    quiet = 0.0
                    continue
                text, offset = await run_in_threadpool(logs.read_from, path, offset)
                if text:
                    yield _sse({"text": text, "offset": offset})
                    quiet = 0.0
                else:
                    quiet += 0.5
                    if quiet >= 15:
                        yield ": keep-alive\n\n"
                        quiet = 0.0
                await asyncio.sleep(0.5)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    routes = [
        Route("/", index),
        Route("/favicon.png", favicon),
        Route("/favicon.ico", favicon),
        Route("/api/ping", ping),
        Route("/api/cloud", cloud_info),
        Route("/api/cloud/join", cloud_join, methods=["POST"]),
        Route("/api/cloud/leave", cloud_leave, methods=["POST"]),
        Route("/cloud", local_page),
        Route("/api/devices", list_devices),
        Route("/api/active-exec", local_active_exec),
        Route("/api/active-exec-self", self_active_exec),
        Route("/api/storage", storage_settings, methods=["GET", "PUT"]),
        Route("/api/active-exec/{device}", local_active_exec),
        Route("/api/remote-sessions/{id}/end", end_remote_session, methods=["POST"]),
        Route("/api/topology", network_topology),
        Route("/api/devices/{device_id}/alias", put_device_alias, methods=["PUT"]),
        Route("/api/devices/{device_id}/wallpaper", device_wallpaper),
        Route("/api/devices/{device_id}/location", put_device_location, methods=["PUT"]),
        Route("/api/devices/{device_id}/relay", put_device_relay, methods=["PUT"]),
        Route("/api/devices/{device_id}/revoke", revoke_device, methods=["POST"]),
        Route("/api/devices/{device_id}", delete_device, methods=["DELETE"]),
        Route("/api/invites", invites_api, methods=["GET", "POST"]),
        Route("/api/invites/{invite_id}", invites_api, methods=["DELETE"]),
        ui_route(),  # the shared design system (docs/ui-spec.md)
        static_dir_route("local", STATIC_DIR / "local"),  # the local console's pages
        Route("/toast/answer", toast_answer),
        inbox_route("/api/inbox/summary", "summary", ["GET"]),
        inbox_route("/api/inbox/threads", "threads", ["GET"]),
        inbox_route("/api/inbox/threads/{thread_id}", "thread", ["GET"]),
        inbox_route("/api/inbox/threads/{thread_id}/archive", "archive", ["POST"]),
        inbox_route("/api/inbox/threads/{thread_id}/delete", "delete", ["POST"]),
        inbox_route("/api/inbox/archive/clear", "clear_archive", ["POST"]),
        inbox_route("/api/inbox/settings", "settings", ["GET", "PUT"]),
        inbox_route("/api/inbox/conversation", "conversation", ["GET"]),
        inbox_route("/api/inbox/send", "send", ["POST"]),
        inbox_route("/api/inbox/asks", "asks", ["GET"]),
        inbox_route("/api/inbox/asks/{ask_id}", "ask", ["GET"]),
        inbox_route("/api/inbox/asks/{ask_id}/answer", "answer", ["POST"]),
        inbox_route("/api/inbox/addresses", "addresses", ["GET"]),
        inbox_route("/api/inbox/addresses/{address}", "set_address", ["PUT"]),
        *project_routes,
        Route("/api/agents/presence", agents_presence, methods=["POST"]),
        Route("/api/asks/status", asks_status),
        Route("/api/asks", asks_create, methods=["POST"]),
        Route("/api/asks/{ask_id}", asks_get),
        Route("/api/manager/shutdown", shutdown, methods=["POST"]),
        Route("/api/app/update", app_update),
        Route("/api/app/update/check", app_update_verb, methods=["POST"]),
        Route("/api/app/update/apply", app_update_verb, methods=["POST"]),
        Route("/api/app/update/mode", app_update_mode, methods=["PUT"]),
        *GatewayConnectors(hub, lock).routes(),
        Route("/api/gateway/model-providers", gateway_models, methods=["GET", "POST"]),
        Route("/api/local-connectors", connectors_api, methods=["GET"]),
        Route("/api/local-connectors/{name}", connectors_api, methods=["PUT", "DELETE"]),
        Route("/api/local-connectors/{name}/test", connector_test, methods=["POST"]),
        Route("/api/app/autostart", app_autostart, methods=["GET", "PUT"]),
        Route("/api/desktop/permissions", desktop_permissions, methods=["GET", "POST"]),
        Route("/api/services", list_services),
        Route("/api/rescan", rescan, methods=["POST"]),
        Route("/api/services/{name}", get_service),
        Route("/api/services/{name}/config", put_config, methods=["PUT"]),
        Route("/api/services/{name}/icon", get_icon),
        Route("/api/services/{name}/logs", get_logs),
        Route("/api/services/{name}/logs/stream", stream_logs),
        Route("/api/services/{name}/{action}", act, methods=["POST"]),
        Route("/api/plugins", plugins_list),
        Route("/api/plugin-repo", repo_list),
        Route("/api/plugin-repo/install", repo_install, methods=["POST"]),
        Route("/api/plugins/uploads", plugin_upload, methods=["POST"]),
        Route("/api/plugins/inspect", plugin_inspect, methods=["POST"]),
        Route("/api/plugins/install", plugin_install, methods=["POST"]),
        Route("/api/plugins/enable", plugins_enable_many, methods=["POST"]),
        Route("/api/plugins/suggestions", plugin_suggestions),
        Route("/api/plugins/jobs/{job_id}", plugin_job),
        Route("/api/plugins/{name}", plugin_get),
        Route("/api/plugins/{name}", plugin_delete, methods=["DELETE"]),
        Route("/api/plugins/{name}/config", plugin_config, methods=["GET", "PUT"]),
        Route("/api/plugins/{name}/logs", get_logs),
        Route("/api/plugins/{name}/logs/stream", stream_logs),
        Route("/api/plugins/{name}/{action}", plugin_act, methods=["POST"]),
    ]
    from starlette.routing import WebSocketRoute
    routes += [
        # the 本机 MCP: no X-ANX (LocalOnly leaves /mcp to LocalMcp.guard)
        Route("/mcp", local_mcp),
        Route("/mcp/", local_mcp),
        # this computer's own device plugin for `anx exec .` (same guard; works without the gateway)
        Route("/mcp/self", local_mcp.self_app),
        Route(PEER_MCP, peer_runtime.mcp, methods=["POST"]),
        Route("/mcp/peer-run/{handle}", peer_runtime.mcp, methods=["POST"]),
        Route("/api/agents/peer-catalog", peer_agents_catalog, methods=["GET"]),
        Route("/api/agents/prompt-libraries", prompt_libraries, methods=["GET"]),
        Route("/api/agents/prompt-library-active/{action}", active_prompt_library, methods=["GET", "POST"]),
        Route("/api/agents/prompt-libraries/{scope}/{action}", prompt_libraries, methods=["GET", "POST"]),
        Route("/api/peer-network/device/{ref}", peer_device_catalog, methods=["GET"]),
        Route("/api/peer-network/ports/{network}", peer_runtime.ports.admin, methods=["GET"]),
        Route("/api/peer-network/ports/{network}/{kind}", peer_runtime.ports.admin, methods=["POST"]),
        Route("/api/peer-network/ports/{network}/{kind}/{id}", peer_runtime.ports.admin, methods=["DELETE"]),
        Route("/api/peer-network", peer_runtime.admin, methods=["GET"]),
        Route("/api/peer-network/{op}", peer_runtime.admin, methods=["POST"]),
        # wait URLs handed out through the 本机 MCP: relayed to the gateway with this device's credential
        Route("/wait/{token}", local_mcp.wait_app),
        Route("/api/mcp/local", mcp_local_api, methods=["GET", "PUT"]),
        Route("/api/mcp/local/clis", mcp_local_clis, methods=["POST"]),
        Route("/api/mcp/local/unlink", mcp_local_unlink, methods=["POST"]),
        Route("/api/cli-path", cli_path_api, methods=["GET", "POST"]),
        Route("/api/p2p/firewall", p2p_firewall_api, methods=["GET", "POST"]),
        Route("/api/cli-config", cli_config_list),
        Route("/api/cli-config/file", cli_config_file, methods=["GET", "PUT"]),
        Route("/api/cli-config/preview", cli_config_preview, methods=["POST"]),
        Route("/api/cli-config/backups", cli_config_backups),
        Route("/api/cli-config/restore", cli_config_backups, methods=["POST"]),
        Route("/api/lock", lock_api, methods=["GET", "POST"]),
        Route("/api/accounts", accounts_api, methods=["GET", "PUT"]),
        Route("/api/lock/password", lock_api, methods=["PUT"]),
        Route("/api/mesh", mesh_status),
        Route("/api/remote/connections", remote_connections),
        Route("/api/remote/connections/{device_id}/diagnostic", remote_peer_diagnostic),
        Route("/api/port-mapping", port_mapping_api, methods=["GET"]),
        Route("/api/port-mapping/{kind}", port_mapping_api, methods=["POST"]),
        Route("/api/port-mapping/{kind}/{id}", port_mapping_api, methods=["DELETE"]),
        Route("/api/remote/devices/{device_id}/connect", remote_connect, methods=["POST"]),
        Route("/api/agents/local/{op}", agents_local, methods=["POST"]),
        Route("/api/agents/remote/{device_id}/{op}", agents_remote, methods=["POST"]),
        Route("/api/remote/devices/{device_id}/terminal", remote_terminal_info),
        Route("/api/remote/devices/{device_id}/terminal/external", remote_terminal_external, methods=["POST"]),
        WebSocketRoute("/api/remote/devices/{device_id}/terminal/ws", remote_terminal_socket),
        Route("/api/remote/devices/{device_id}/desktop/prepare", remote_desktop_prepare, methods=["POST"]),
        Route("/api/remote/devices/{device_id}/desktop/passive/prepare", remote_desktop_prepare, methods=["POST"]),
        Route("/api/remote/devices/{device_id}/desktop/route", remote_desktop_route),
        Route("/api/remote/devices/{device_id}/warm", remote_warm, methods=["POST"]),
        Route("/api/remote/devices/{device_id}/system", remote_system, methods=["POST"]),
        Route("/api/remote/clipboard", remote_clipboard, methods=["POST"]),
        Route("/api/remote/copies", remote_copies, methods=["POST"]),
        Route("/api/remote/copies/{copy_id}", remote_copies, methods=["GET", "DELETE"]),
        Route("/api/remote/devices/{device_id}/files", remote_files_list),
        Route("/api/remote/devices/{device_id}/files/download", remote_files_download),
        Route("/api/remote/devices/{device_id}/files/upload", remote_files_upload, methods=["POST"]),
        WebSocketRoute("/api/remote/devices/{device_id}/desktop/ws", remote_desktop_socket),
        WebSocketRoute("/api/remote/desktop/video", peer_desktop_video),
        vendor_route("novnc", STATIC_DIR / "vendor" / "novnc"),
    ]
    from .features import UPDATE_NOTICE
    hub.extra_features = (*hub.extra_features, UPDATE_NOTICE)
    hub.update_notice = lambda: auto_update.pending_mcp_notice(sup.cfg.root,
        activity=lambda: update_busy(strict=True), mcp_label=auto_update.BUSY_MCP)
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.sup = sup
    app.state.hub = hub
    app.state.lock = lock
    app.state.p2p = p2p_state
    app.state.desktop = screens
    app.state.local_mcp = local_mcp
    app.state.peer_runtime = peer_runtime
    app.state.mcp_link = mcp_link
    return LocalOnly(app, sup.cfg.host, sup.cfg.port)
