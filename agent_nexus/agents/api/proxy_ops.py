"""AgentHub reverse RPC handlers for multi-account model proxy (Codex / Claude / Gemini).

Mounted into ``agents/1`` so both the local console (``/api/agents/local/{op}``)
and the cloud gateway console (``/api/devices/{id}/agents/{op}``) share one UI and API.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .auto_login import auto_login_oauth
from .codex_auth import (
    CodexAuthError,
    fetch_quota,
    generate_totp,
    parse_totp_secret,
    refresh_access_token,
    token_needs_refresh,
)
from .keys import PROVIDER_ID, origin_of
from .local_proxy import (
    OXYLABS,
    OXYLABS_RESIDENTIAL,
    PROVIDER_MODELS,
    PROVIDERS,
    Account,
    OxylabsConfig,
    ProxyRuntime,
    Store,
    detect_local_public_ips,
)
from .proxy_cli import _parse_import_records

OPS: tuple[str, ...] = (
    "model_proxy_status",
    "model_proxy_account_save",
    "model_proxy_account_import",
    "model_proxy_account_remove",
    "model_proxy_account_login",
    "model_proxy_account_refresh",
    "model_proxy_account_quota",
    "model_proxy_totp",
    "model_proxy_oxylabs_save",
    "model_proxy_oxylabs_clear",
    "model_proxy_server_start",
    "model_proxy_server_stop",
    "model_proxy_token_rotate",
)


def _err(message: str, code: str = "bad_request") -> dict[str, Any]:
    return {"error": message, "code": code}


class ProxyOps:
    """State + async RPC handlers for the device's multi-account model proxy pool."""

    def __init__(self, root: Path, *, api_agents: Any = None):
        self.root = Path(root)
        self.api_agents = api_agents
        self.directory = (self.root / ".anx" / "model-proxy").resolve()
        self._store: Store | None = None
        self._runtime: ProxyRuntime | None = None
        self._login_tasks: dict[str, dict[str, Any]] = {}

    def _sync_api_provider(self, *, token: str | None = None, enabled: bool | None = None) -> None:
        """Auto-register or update the merged reverse proxy node in Model & API / Chat."""
        if self.api_agents is None:
            return
        try:
            store = self._get_store()
            srv = self._get_runtime().status()
            is_running = bool(srv.get("running"))
            if enabled is None:
                enabled = is_running
            port = int(srv.get("port") or 8410)
            base_url = f"http://127.0.0.1:{port}/v1"
            accounts = store.accounts()
            ready_providers = {a.provider for a in accounts if a.is_ready()}
            active_providers = [p for p in PROVIDERS if p in ready_providers] or list(PROVIDERS)
            models = [
                {"id": mid, "label": mid, "enabled": True, "tools": True}
                for prov in active_providers
                for mid in PROVIDER_MODELS[prov]
            ]
            self.api_agents.config.save({
                "id": "model-proxy",
                "label": "合并反代节点",
                "protocol": "openai",
                "base_url": base_url,
                "models": models,
                "enabled": bool(enabled),
            })
            if token:
                self.api_agents.keys.set("model-proxy", token, origin=origin_of(base_url))
        except Exception:
            pass

    def _get_store(self) -> Store:
        if self._store is None:
            self._store = Store(self.directory)
        return self._store

    def _get_runtime(self) -> ProxyRuntime:
        if self._runtime is None:
            self._runtime = ProxyRuntime(self._get_store())
        return self._runtime

    def _status_payload(self) -> dict[str, Any]:
        store = self._get_store()
        runtime = self._get_runtime()
        oxylabs = store.get_oxylabs()
        accounts = store.accounts()
        public_ips = detect_local_public_ips()
        return {
            "server": runtime.status(),
            "local_public_ips": public_ips,
            "oxylabs": {
                "mode": oxylabs.mode,
                "host": oxylabs.host,
                "port": oxylabs.port,
                "country": oxylabs.country or "",
                "session_minutes": oxylabs.session_minutes,
                "port_start": oxylabs.port_start,
                "port_end": oxylabs.port_end,
                "scheme": oxylabs.scheme,
                "local_ips": oxylabs.local_ips or "",
                "configured": oxylabs.is_enabled(),
                "has_credentials": bool(oxylabs.username and oxylabs.password),
            },
            "accounts": [
                {
                    **acc.public_summary(oxylabs, idx),
                    "login_job": self._login_tasks.get(acc.name),
                }
                for idx, acc in enumerate(accounts)
            ],
            "providers": list(PROVIDERS),
        }

    async def op_status(self, params: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._status_payload)

    async def op_account_save(self, params: dict[str, Any]) -> dict[str, Any]:
        def _save() -> dict[str, Any]:
            name = str(params.get("name") or "").strip().lower()
            if not PROVIDER_ID.fullmatch(name):
                return _err("账号名须为 1–32 位小写字母、数字、下划线或连字符，首位须为字母或数字")
            provider = str(params.get("provider") or "codex").strip().lower()
            if provider not in PROVIDERS:
                return _err(f"不支持的平台: {provider}（可选 codex / claude / gemini）")
            auth_mode = str(params.get("auth_mode") or "oauth").strip().lower()
            if auth_mode not in ("oauth", "api_key"):
                return _err("认证方式须为 oauth 或 api_key")
            store = self._get_store()
            existing = store.get(name)

            raw_port = params.get("oxylabs_port")
            proxy_port = None
            if raw_port is not None and str(raw_port).strip() != "":
                try:
                    proxy_port = int(raw_port)
                except ValueError:
                    return _err("Oxylabs 端口须为数字")
                if not 1 <= proxy_port <= 65535:
                    return _err("端口须为 1–65535")

            proxy_host = str(params.get("oxylabs_host") or "").strip() or (OXYLABS if proxy_port else None)
            proxy_user = params.get("oxylabs_user")
            if proxy_user is None and existing:
                proxy_user = existing.proxy_user
            elif isinstance(proxy_user, str) and not proxy_user.strip():
                proxy_user = existing.proxy_user if existing and params.get("keep_secrets") else None
            proxy_password = params.get("oxylabs_password")
            if proxy_password is None and existing:
                proxy_password = existing.proxy_password
            elif isinstance(proxy_password, str) and not proxy_password:
                proxy_password = existing.proxy_password if existing and params.get("keep_secrets") else None

            if auth_mode == "api_key":
                api_key = str(params.get("api_key") or "").strip()
                if not api_key and existing:
                    api_key = existing.key
                if not api_key:
                    return _err("请输入 API Key")
                acc = Account(
                    name=name,
                    key=api_key,
                    proxy_port=proxy_port,
                    proxy_host=proxy_host,
                    proxy_user=proxy_user,
                    proxy_password=proxy_password,
                    auth_mode="api_key",
                    provider=provider,
                    enabled=bool(params.get("enabled", True)),
                )
            else:
                email = str(params.get("email") or (existing.email if existing else "") or "").strip()
                password = params.get("password")
                if not password and existing:
                    password = existing.password
                raw_totp = params.get("totp_secret")
                if raw_totp is None:
                    totp_secret = existing.totp_secret if existing else None
                elif str(raw_totp).strip() == "":
                    totp_secret = existing.totp_secret if (existing and params.get("keep_secrets")) else None
                else:
                    try:
                        totp_secret = parse_totp_secret(str(raw_totp))
                    except ValueError as exc:
                        return _err(str(exc))
                raw_mail_url = params.get("mail_code_url")
                if raw_mail_url is None:
                    mail_code_url = existing.mail_code_url if existing else None
                else:
                    mail_code_url = str(raw_mail_url).strip() or None
                if not email:
                    return _err("请输入登录邮箱")
                acc = Account(
                    name=name,
                    key=existing.key if existing else "",
                    proxy_port=proxy_port,
                    proxy_host=proxy_host,
                    proxy_user=proxy_user,
                    proxy_password=proxy_password,
                    auth_mode="oauth",
                    provider=provider,
                    email=email,
                    password=str(password) if password else None,
                    totp_secret=totp_secret,
                    mail_code_url=mail_code_url,
                    access_token=existing.access_token if existing else None,
                    refresh_token=existing.refresh_token if existing else None,
                    id_token=existing.id_token if existing else None,
                    token_expires_at=existing.token_expires_at if existing else None,
                    chatgpt_account_id=existing.chatgpt_account_id if existing else None,
                    plan_type=existing.plan_type if existing else None,
                    quota_primary_used=existing.quota_primary_used if existing else None,
                    quota_secondary_used=existing.quota_secondary_used if existing else None,
                    quota_reset_at=existing.quota_reset_at if existing else None,
                    quota_updated_at=existing.quota_updated_at if existing else None,
                    enabled=bool(params.get("enabled", True)),
                )
            try:
                store.put(acc)
            except ValueError as exc:
                return _err(str(exc))
            return {"ok": True, "name": name, **self._status_payload()}

        return await asyncio.to_thread(_save)

    async def op_account_import(self, params: dict[str, Any]) -> dict[str, Any]:
        def _imp() -> dict[str, Any]:
            raw_text = str(params.get("text") or "")
            default_provider = str(params.get("provider") or "codex").strip().lower()
            if default_provider not in PROVIDERS:
                return _err(f"不支持的平台: {default_provider}")
            try:
                records = _parse_import_records(raw_text)
            except Exception as exc:
                return _err(f"导入解析失败: {exc}")
            if not records:
                return _err("导入内容为空")
            store = self._get_store()
            imported: list[str] = []
            for rec in records:
                name = str(rec.get("name") or "").strip().lower()
                if not PROVIDER_ID.fullmatch(name):
                    return _err(f"账号名无效: {name}")
                prov = str(rec.get("provider") or default_provider).strip().lower()
                if prov not in PROVIDERS:
                    prov = default_provider
                totp_raw = rec.get("totp_secret")
                try:
                    totp_clean = parse_totp_secret(str(totp_raw)) if totp_raw else None
                except ValueError as exc:
                    return _err(f"{name}: {exc}")
                port = int(rec["oxylabs_port"]) if rec.get("oxylabs_port") is not None else None
                existing = store.get(name)
                store.put(Account(
                    name=name,
                    key=existing.key if existing else "",
                    proxy_port=port,
                    proxy_host=rec.get("oxylabs_host") or (OXYLABS if port else None),
                    proxy_user=rec.get("oxylabs_user"),
                    proxy_password=rec.get("oxylabs_password"),
                    auth_mode="oauth",
                    provider=prov,
                    email=str(rec.get("email") or "").strip(),
                    password=str(rec.get("password") or ""),
                    totp_secret=totp_clean,
                    mail_code_url=str(rec.get("mail_code_url") or "").strip() or (existing.mail_code_url if existing else None),
                    access_token=existing.access_token if existing else None,
                    refresh_token=existing.refresh_token if existing else None,
                    id_token=existing.id_token if existing else None,
                    token_expires_at=existing.token_expires_at if existing else None,
                    chatgpt_account_id=existing.chatgpt_account_id if existing else None,
                    plan_type=existing.plan_type if existing else None,
                ))
                imported.append(name)
            return {"ok": True, "imported": imported, **self._status_payload()}

        return await asyncio.to_thread(_imp)

    async def op_account_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        if not name:
            return _err("缺少账号名")
        removed = await asyncio.to_thread(self._get_store().remove, name)
        self._login_tasks.pop(name, None)
        return {"ok": removed, **(await asyncio.to_thread(self._status_payload))}

    async def _run_single_login(self, name: str, headed: bool, timeout_s: float) -> dict[str, Any]:
        store = self._get_store()
        accounts = await asyncio.to_thread(store.accounts)
        pair = next(((i, a) for i, a in enumerate(accounts) if a.name == name), None)
        if pair is None:
            return _err(f"账号不存在: {name}")
        idx, account = pair
        if not account.email or not account.password:
            return _err(f"账号 {name} 缺少邮箱或密码")
        oxylabs = await asyncio.to_thread(store.get_oxylabs)
        proxy = account.proxy(oxylabs, slot_index=idx)
        self._login_tasks[name] = {"state": "running", "message": "正在启动内部自动登录…", "updated_at": time.time()}
        try:
            tokens = await auto_login_oauth(
                account.email,
                account.password,
                account.totp_secret,
                mail_code_url=account.mail_code_url,
                provider=account.provider,
                proxy=proxy,
                headed=headed,
                timeout_s=timeout_s,
                on_status=lambda msg: self._login_tasks.__setitem__(
                    name, {"state": "running", "message": msg, "updated_at": time.time()}
                ),
            )
            updated = await asyncio.to_thread(store.update_tokens, name, tokens, sync_cli_profile=True)
            if updated.provider == "codex":
                try:
                    snap = await fetch_quota(updated.access_token or "", updated.chatgpt_account_id, proxy=proxy)
                    await asyncio.to_thread(store.update_quota, name, snap)
                except CodexAuthError:
                    pass
            self._login_tasks[name] = {"state": "done", "message": "登录成功", "updated_at": time.time()}
            return {"ok": True, "name": name}
        except Exception as exc:
            self._login_tasks[name] = {"state": "failed", "message": str(exc), "updated_at": time.time()}
            return _err(str(exc), "login_failed")

    async def op_account_login(self, params: dict[str, Any]) -> dict[str, Any]:
        headed = bool(params.get("headed", True))
        timeout_s = float(params.get("timeout", 120.0))
        name = str(params.get("name") or "").strip()
        if name:
            res = await self._run_single_login(name, headed=headed, timeout_s=timeout_s)
            if "error" in res:
                return res
            return {"ok": True, **(await asyncio.to_thread(self._status_payload))}

        # Login all pending OAuth accounts sequentially (callback port is shared per provider)
        force = bool(params.get("force", False))
        accounts = await asyncio.to_thread(self._get_store().accounts)
        targets = [
            a.name for a in accounts
            if a.auth_mode == "oauth" and a.email and a.password and (force or not a.is_ready())
        ]
        results = []
        for target in targets:
            results.append(await self._run_single_login(target, headed=headed, timeout_s=timeout_s))
        return {"ok": True, "results": results, **(await asyncio.to_thread(self._status_payload))}

    async def op_account_refresh(self, params: dict[str, Any]) -> dict[str, Any]:
        target = str(params.get("name") or "").strip() or None
        force = bool(params.get("force", True))
        store = self._get_store()
        accounts = await asyncio.to_thread(store.accounts)
        oxylabs = await asyncio.to_thread(store.get_oxylabs)
        results = []
        for idx, acc in enumerate(accounts):
            if target and acc.name != target:
                continue
            if acc.auth_mode != "oauth" or not acc.refresh_token:
                continue
            if not force and acc.access_token and not token_needs_refresh(acc.token_expires_at):
                results.append({"name": acc.name, "ok": True, "skipped": True})
                continue
            try:
                tokens = await refresh_access_token(
                    acc.refresh_token,
                    provider=acc.provider,
                    current_id_token=acc.id_token,
                    proxy=acc.proxy(oxylabs, slot_index=idx),
                )
                await asyncio.to_thread(store.update_tokens, acc.name, tokens, sync_cli_profile=True)
                results.append({"name": acc.name, "ok": True})
            except CodexAuthError as exc:
                await asyncio.to_thread(store.record_cooldown, acc.name, 60.0, str(exc))
                results.append({"name": acc.name, "ok": False, "error": str(exc)})
        return {"ok": True, "results": results, **(await asyncio.to_thread(self._status_payload))}

    async def op_account_quota(self, params: dict[str, Any]) -> dict[str, Any]:
        target = str(params.get("name") or "").strip() or None
        store = self._get_store()
        accounts = await asyncio.to_thread(store.accounts)
        oxylabs = await asyncio.to_thread(store.get_oxylabs)
        results = []
        for idx, acc in enumerate(accounts):
            if target and acc.name != target:
                continue
            if acc.provider != "codex" or acc.auth_mode != "oauth" or not acc.is_ready():
                continue
            proxy = acc.proxy(oxylabs, slot_index=idx)
            try:
                if acc.refresh_token and (not acc.access_token or token_needs_refresh(acc.token_expires_at)):
                    tokens = await refresh_access_token(
                        acc.refresh_token, provider="codex", current_id_token=acc.id_token, proxy=proxy
                    )
                    acc = await asyncio.to_thread(store.update_tokens, acc.name, tokens, sync_cli_profile=True)
                snap = await fetch_quota(acc.access_token or "", acc.chatgpt_account_id, proxy=proxy)
                await asyncio.to_thread(store.update_quota, acc.name, snap)
                results.append({
                    "name": acc.name,
                    "ok": True,
                    "plan_type": snap.plan_type,
                    "primary_used_percent": snap.primary_used_percent,
                    "secondary_used_percent": snap.secondary_used_percent,
                })
            except CodexAuthError as exc:
                results.append({"name": acc.name, "ok": False, "error": str(exc)})
        return {"ok": True, "results": results, **(await asyncio.to_thread(self._status_payload))}

    async def op_totp(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        acc = await asyncio.to_thread(self._get_store().get, name)
        if acc is None or not acc.totp_secret:
            return _err("该账号未配置 2FA TOTP Key")
        code, remaining = generate_totp(acc.totp_secret)
        return {"ok": True, "name": name, "code": code, "remaining_seconds": round(remaining, 1)}

    async def op_oxylabs_save(self, params: dict[str, Any]) -> dict[str, Any]:
        def _save() -> dict[str, Any]:
            store = self._get_store()
            mode = str(params.get("mode") or "direct").strip().lower()
            if mode not in ("direct", "residential_sticky", "dedicated_isp", "local_ip_pool"):
                return _err("代理模式无效")
            if mode == "direct":
                store.clear_oxylabs()
                return {"ok": True, **self._status_payload()}
            if mode == "local_ip_pool":
                detected = detect_local_public_ips()
                raw_ips = str(params.get("local_ips") or "").strip()
                cfg = OxylabsConfig(
                    mode="local_ip_pool",
                    local_ips=raw_ips or ",".join(detected),
                )
                if not cfg.resolved_local_ips():
                    return _err("当前设备未检测到可用公网 IP，无法启用本机公网 IP 负载均衡")
                store.set_oxylabs(cfg)
                return {"ok": True, **self._status_payload()}
            existing = store.get_oxylabs()
            host = str(params.get("host") or "").strip() or (
                OXYLABS_RESIDENTIAL if mode == "residential_sticky" else OXYLABS
            )
            port = int(params.get("port") or (7777 if mode == "residential_sticky" else 8000))
            if not 1 <= port <= 65535:
                return _err("端口须为 1–65535")
            port_start = params.get("port_start")
            port_end = params.get("port_end")
            ps = int(port_start) if port_start is not None and str(port_start).strip() != "" else None
            pe = int(port_end) if port_end is not None and str(port_end).strip() != "" else ps
            if ps is not None and pe is not None and pe < ps:
                return _err("结束端口不能小于起始端口")
            username = str(params.get("username") or "").strip() or existing.username
            password = str(params.get("password") or "") or existing.password
            if not username or not password:
                return _err("请填写 Oxylabs 用户名与密码")
            scheme = str(params.get("scheme") or ("http" if mode == "residential_sticky" else "https")).strip().lower()
            cfg = OxylabsConfig(
                mode=mode,
                host=host,
                port=port,
                username=username,
                password=password,
                country=str(params.get("country") or "").strip() or None,
                session_minutes=int(params.get("session_minutes") or 30),
                port_start=ps,
                port_end=pe,
                scheme=scheme,
            )
            store.set_oxylabs(cfg)
            return {"ok": True, **self._status_payload()}

        return await asyncio.to_thread(_save)

    async def op_oxylabs_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.to_thread(self._get_store().clear_oxylabs)
        return {"ok": True, **(await asyncio.to_thread(self._status_payload))}

    async def op_server_start(self, params: dict[str, Any]) -> dict[str, Any]:
        port = int(params.get("port") or 8410)
        failover = bool(params.get("failover", True))
        custom_token = str(params.get("token") or "").strip() or None
        generated_token: str | None = None
        try:
            store = await asyncio.to_thread(self._get_store)
            if custom_token or not await asyncio.to_thread(store.has_token):
                generated_token = await asyncio.to_thread(store.rotate_token, custom_token)
            await asyncio.to_thread(self._get_runtime().start, port, failover)
            await asyncio.to_thread(self._sync_api_provider, token=generated_token, enabled=True)
        except ValueError as exc:
            return _err(str(exc))
        payload = {"ok": True, **(await asyncio.to_thread(self._status_payload))}
        if generated_token:
            payload["token"] = generated_token
        return payload

    async def op_server_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.to_thread(self._get_runtime().stop)
        await asyncio.to_thread(self._sync_api_provider, enabled=False)
        return {"ok": True, **(await asyncio.to_thread(self._status_payload))}

    async def op_token_rotate(self, params: dict[str, Any]) -> dict[str, Any]:
        custom_token = str(params.get("token") or "").strip() or None
        try:
            token = await asyncio.to_thread(self._get_store().rotate_token, custom_token)
        except ValueError as exc:
            return _err(str(exc))
        await asyncio.to_thread(self._sync_api_provider, token=token)
        return {"ok": True, "token": token, **(await asyncio.to_thread(self._status_payload))}

    def handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        return {
            "model_proxy_status": self.op_status,
            "model_proxy_account_save": self.op_account_save,
            "model_proxy_account_import": self.op_account_import,
            "model_proxy_account_remove": self.op_account_remove,
            "model_proxy_account_login": self.op_account_login,
            "model_proxy_account_refresh": self.op_account_refresh,
            "model_proxy_account_quota": self.op_account_quota,
            "model_proxy_totp": self.op_totp,
            "model_proxy_oxylabs_save": self.op_oxylabs_save,
            "model_proxy_oxylabs_clear": self.op_oxylabs_clear,
            "model_proxy_server_start": self.op_server_start,
            "model_proxy_server_stop": self.op_server_stop,
            "model_proxy_token_rotate": self.op_token_rotate,
        }
