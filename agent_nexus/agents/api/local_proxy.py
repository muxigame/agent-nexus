"""Loopback unified OpenAI / Codex multi-account reverse proxy API node.

Supports:
- Multiple Codex OAuth accounts (email + password + 2FA TOTP auto-login & token refresh)
- Multiple OpenAI API Key accounts
- Per-account or global Oxylabs upstream proxy pool (Dedicated ISP port range & Residential Sticky)
- Quota-aware least-active load balancing with cooldowns & pre-stream failover
- Unified /v1/models, /v1/responses, and /v1/chat/completions (with Responses <-> Chat translation)
- Loopback token-authenticated /admin/* management API
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcpkit.config import ConfigError, protect
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .codex_auth import (
    CHATGPT_CODEX_BASE,
    CodexAuthError,
    OAuthTokens,
    QuotaSnapshot,
    fetch_quota,
    refresh_access_token,
    token_needs_refresh,
    write_codex_auth_json,
)
from .keys import PROVIDER_ID

OPENAI = "https://api.openai.com"
ANTHROPIC = "https://api.anthropic.com"
GEMINI = "https://generativelanguage.googleapis.com"
OXYLABS = "disp.oxylabs.io"
OXYLABS_RESIDENTIAL = "pr.oxylabs.io"
MAX_REQUEST = 8 * 1024 * 1024
MAX_ACCOUNTS = 64
MAX_ACTIVE = 64

PROVIDERS: tuple[str, ...] = ("codex", "claude", "gemini")

CODEX_MODELS: tuple[str, ...] = (
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "gpt-5.1-codex",
    "gpt-5-codex",
    "gpt-5",
    "o3",
    "o4-mini",
)

CLAUDE_MODELS: tuple[str, ...] = (
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
)

GEMINI_MODELS: tuple[str, ...] = (
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
)

PROVIDER_MODELS: dict[str, tuple[str, ...]] = {
    "codex": CODEX_MODELS,
    "claude": CLAUDE_MODELS,
    "gemini": GEMINI_MODELS,
}


def provider_for_model(model: str | None) -> str:
    m = (model or "").strip().lower()
    if m.startswith("claude"):
        return "claude"
    if m.startswith("gemini"):
        return "gemini"
    return "codex"


_CGNAT_NET = ipaddress.IPv4Network((0x64400000, 10))


def _is_public_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = (raw or "").strip().split("%", 1)[0]
    if not text:
        return None
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if not addr.is_global:
        return None
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return None
    return addr


def detect_local_public_ips(*, include_ipv6: bool = False) -> list[str]:
    """Return globally routable public IPs bound to local network interfaces."""
    found_v4: list[str] = []
    found_v6: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        addr = _is_public_ip(raw)
        if addr is None:
            return
        if isinstance(addr, ipaddress.IPv6Address) and not include_ipv6:
            return
        text = str(addr)
        if text in seen:
            return
        seen.add(text)
        if isinstance(addr, ipaddress.IPv4Address):
            found_v4.append(text)
        else:
            found_v6.append(text)

    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for item in addrs:
                if item.family in (socket.AF_INET, socket.AF_INET6):
                    _add(item.address)
    except Exception:
        try:
            out = subprocess.check_output(["ip", "-o", "addr", "show"], text=True, timeout=5)
            for line in out.splitlines():
                parts = line.split()
                for idx, tok in enumerate(parts):
                    if tok in ("inet", "inet6") and idx + 1 < len(parts):
                        _add(parts[idx + 1].split("/", 1)[0])
        except Exception:
            pass

    found_v4.sort(key=lambda s: tuple(int(x) for x in s.split(".")))
    found_v6.sort()
    return found_v4 + found_v6


@dataclass(frozen=True)
class OxylabsConfig:
    """Global upstream proxy / local multi-public-IP pool configuration."""

    mode: str = "direct"  # direct | residential_sticky | dedicated_isp | local_ip_pool
    host: str = OXYLABS
    port: int = 8000
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    country: str | None = None
    session_minutes: int = 30
    port_start: int | None = None
    port_end: int | None = None
    scheme: str = "https"
    local_ips: str | None = None

    def resolved_local_ips(self) -> list[str]:
        if self.local_ips and self.local_ips.strip():
            ips = [str(ip) for raw in self.local_ips.split(",") if (ip := _is_public_ip(raw)) is not None]
            if ips:
                return list(dict.fromkeys(ips))
        return detect_local_public_ips()

    def is_enabled(self) -> bool:
        if self.mode == "local_ip_pool":
            return bool(self.resolved_local_ips())
        return self.mode in ("residential_sticky", "dedicated_isp") and bool(self.username and self.password)

    def local_address_for_account(self, account_name: str, slot_index: int = 0) -> str | None:
        if self.mode != "local_ip_pool":
            return None
        ips = self.resolved_local_ips()
        if not ips:
            return None
        return ips[slot_index % len(ips)]

    def proxy_for_account(self, account_name: str, slot_index: int = 0) -> httpx.Proxy | None:
        if not self.is_enabled():
            return None
        user = self.username or ""
        pwd = self.password or ""
        if self.mode == "dedicated_isp":
            host = self.host or OXYLABS
            if self.port_start is not None:
                end = self.port_end if self.port_end is not None and self.port_end >= self.port_start else self.port_start
                span = end - self.port_start + 1
                port = self.port_start + (slot_index % span)
            else:
                port = self.port
            scheme = self.scheme or "https"
            return httpx.Proxy(f"{scheme}://{host}:{port}", auth=(user, pwd))
        if self.mode == "residential_sticky":
            host = self.host or OXYLABS_RESIDENTIAL
            port = self.port or 7777
            scheme = self.scheme or "http"
            sess_id = hashlib.sha256(account_name.encode("utf-8")).hexdigest()[:12]
            base_user = user if user.startswith(("customer-", "user-")) else f"customer-{user}"
            parts = [base_user]
            if self.country:
                parts.append(f"cc-{self.country.lower()}")
            parts.append(f"sessid-{sess_id}")
            if self.session_minutes > 0:
                parts.append(f"sesstime-{self.session_minutes}")
            sticky_user = "-".join(parts)
            return httpx.Proxy(f"{scheme}://{host}:{port}", auth=(sticky_user, pwd))
        return None


@dataclass(frozen=True)
class Account:
    name: str
    key: str = field(default="", repr=False)
    proxy_port: int | None = None
    proxy_user: str | None = field(default=None, repr=False)
    proxy_password: str | None = field(default=None, repr=False)
    auth_mode: str = "api_key"  # api_key | oauth
    email: str | None = None
    password: str | None = field(default=None, repr=False)
    totp_secret: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    id_token: str | None = field(default=None, repr=False)
    token_expires_at: float | None = None
    chatgpt_account_id: str | None = None
    plan_type: str | None = None
    proxy_host: str | None = None
    quota_primary_used: float | None = None
    quota_secondary_used: float | None = None
    quota_reset_at: float | None = None
    quota_updated_at: float | None = None
    cooldown_until: float = 0.0
    last_error: str | None = None
    enabled: bool = True
    provider: str = "codex"  # codex | claude | gemini
    mail_code_url: str | None = None

    def proxy(self, oxylabs: OxylabsConfig | None = None, slot_index: int = 0) -> httpx.Proxy | None:
        if self.proxy_port is not None:
            host = self.proxy_host or OXYLABS
            auth = (self.proxy_user, self.proxy_password) if self.proxy_user is not None else None
            return httpx.Proxy(f"https://{host}:{self.proxy_port}", auth=auth)
        if oxylabs is not None:
            return oxylabs.proxy_for_account(self.name, slot_index=slot_index)
        return None

    def is_ready(self) -> bool:
        if not self.enabled:
            return False
        if self.auth_mode == "oauth":
            return bool(self.access_token or self.refresh_token)
        return bool(self.key)

    def remaining_quota(self) -> float:
        values: list[float] = []
        if self.quota_primary_used is not None:
            values.append(max(0.0, 100.0 - self.quota_primary_used))
        if self.quota_secondary_used is not None:
            values.append(max(0.0, 100.0 - self.quota_secondary_used))
        return min(values) if values else 100.0

    def is_quota_exhausted(self) -> bool:
        if self.quota_primary_used is not None and self.quota_primary_used >= 100.0:
            if self.quota_reset_at is None or self.quota_reset_at > time.time():
                return True
        if self.quota_secondary_used is not None and self.quota_secondary_used >= 100.0:
            return True
        return False

    def local_address(self, oxylabs: OxylabsConfig | None = None, slot_index: int = 0) -> str | None:
        if self.proxy_port is not None:
            return None
        if oxylabs is not None:
            return oxylabs.local_address_for_account(self.name, slot_index=slot_index)
        return None

    def public_summary(self, oxylabs: OxylabsConfig | None = None, slot_index: int = 0) -> dict[str, Any]:
        resolved = self.proxy(oxylabs, slot_index=slot_index)
        bind_ip = self.local_address(oxylabs, slot_index=slot_index)
        route = str(resolved.url) if resolved else (f"local-ip:{bind_ip}" if bind_ip else "direct")
        return {
            "name": self.name,
            "provider": self.provider,
            "auth_mode": self.auth_mode,
            "email": self.email,
            "has_password": bool(self.password),
            "has_2fa": bool(self.totp_secret),
            "has_mail_code": bool(self.mail_code_url),
            "mail_code_url": self.mail_code_url or "",
            "logged_in": self.is_ready(),
            "plan_type": self.plan_type,
            "chatgpt_account_id": self.chatgpt_account_id,
            "token_expires_at": self.token_expires_at,
            "proxy_route": route,
            "quota_primary_used": self.quota_primary_used,
            "quota_secondary_used": self.quota_secondary_used,
            "quota_reset_at": self.quota_reset_at,
            "quota_updated_at": self.quota_updated_at,
            "cooldown_until": self.cooldown_until,
            "last_error": self.last_error,
            "enabled": self.enabled,
        }


_ACCOUNT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("name", "TEXT PRIMARY KEY"),
    ("key", "TEXT NOT NULL DEFAULT ''"),
    ("proxy_port", "INTEGER"),
    ("proxy_user", "TEXT"),
    ("proxy_password", "TEXT"),
    ("auth_mode", "TEXT NOT NULL DEFAULT 'api_key'"),
    ("email", "TEXT"),
    ("password", "TEXT"),
    ("totp_secret", "TEXT"),
    ("access_token", "TEXT"),
    ("refresh_token", "TEXT"),
    ("id_token", "TEXT"),
    ("token_expires_at", "REAL"),
    ("chatgpt_account_id", "TEXT"),
    ("plan_type", "TEXT"),
    ("proxy_host", "TEXT"),
    ("quota_primary_used", "REAL"),
    ("quota_secondary_used", "REAL"),
    ("quota_reset_at", "REAL"),
    ("quota_updated_at", "REAL"),
    ("cooldown_until", "REAL NOT NULL DEFAULT 0"),
    ("last_error", "TEXT"),
    ("enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("provider", "TEXT NOT NULL DEFAULT 'codex'"),
    ("mail_code_url", "TEXT"),
)

_ACCOUNT_COL_NAMES = tuple(col for col, _ in _ACCOUNT_COLUMNS)
_ACCOUNT_SELECT = "SELECT " + ", ".join(_ACCOUNT_COL_NAMES) + " FROM accounts"


def _row_to_account(row: tuple[Any, ...]) -> Account:
    data = dict(zip(_ACCOUNT_COL_NAMES, row, strict=True))
    data["enabled"] = bool(data["enabled"])
    data["cooldown_until"] = float(data["cooldown_until"] or 0.0)
    data["key"] = data["key"] or ""
    data["auth_mode"] = data["auth_mode"] or "api_key"
    data["provider"] = data["provider"] or "codex"
    return Account(**data)


def _safe_protect(path: Path) -> None:
    try:
        protect(path)
    except (ConfigError, OSError):
        pass


class Store:
    """A private directory and one transaction per update, including credential changes."""

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _safe_protect(directory)
        self.directory = directory
        self.path = directory / "accounts.sqlite3"
        with self.connect() as db:
            cols_sql = ", ".join(f"{name} {typedef}" for name, typedef in _ACCOUNT_COLUMNS)
            db.execute(f"CREATE TABLE IF NOT EXISTS accounts ({cols_sql})")
            existing = {row[1] for row in db.execute("PRAGMA table_info(accounts)")}
            for col_name, col_def in _ACCOUNT_COLUMNS:
                if col_name not in existing:
                    db.execute(f"ALTER TABLE accounts ADD COLUMN {col_name} {col_def}")
            db.execute("CREATE TABLE IF NOT EXISTS node (id INTEGER PRIMARY KEY, digest TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS oxylabs (
                id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'direct',
                host TEXT NOT NULL DEFAULT 'disp.oxylabs.io',
                port INTEGER NOT NULL DEFAULT 8000,
                username TEXT,
                password TEXT,
                country TEXT,
                session_minutes INTEGER NOT NULL DEFAULT 30,
                port_start INTEGER,
                port_end INTEGER,
                scheme TEXT NOT NULL DEFAULT 'https',
                local_ips TEXT
            )""")
            oxy_cols = {row[1] for row in db.execute("PRAGMA table_info(oxylabs)")}
            if "local_ips" not in oxy_cols:
                db.execute("ALTER TABLE oxylabs ADD COLUMN local_ips TEXT")
        _safe_protect(self.path)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA secure_delete = ON")
            with db:
                yield db
        finally:
            db.close()

    def profile_home(self, name: str) -> Path:
        return self.directory / "profiles" / ("profile-" + name)

    def put(self, account: Account) -> None:
        if not PROVIDER_ID.fullmatch(account.name):
            raise ValueError("账号名须为 1–32 位小写字母、数字、下划线或连字符，首位须为字母或数字")
        values = (
            account.name,
            account.key,
            account.proxy_port,
            account.proxy_user,
            account.proxy_password,
            account.auth_mode,
            account.email,
            account.password,
            account.totp_secret,
            account.access_token,
            account.refresh_token,
            account.id_token,
            account.token_expires_at,
            account.chatgpt_account_id,
            account.plan_type,
            account.proxy_host,
            account.quota_primary_used,
            account.quota_secondary_used,
            account.quota_reset_at,
            account.quota_updated_at,
            account.cooldown_until,
            account.last_error,
            1 if account.enabled else 0,
            account.provider if account.provider in PROVIDERS else "codex",
            account.mail_code_url,
        )
        placeholders = ", ".join("?" for _ in _ACCOUNT_COL_NAMES)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM accounts WHERE name = ?", (account.name,)).fetchone()
            if not exists and db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] >= MAX_ACCOUNTS:
                raise ValueError(f"最多可配置 {MAX_ACCOUNTS} 个上游账号")
            db.execute(
                f"INSERT OR REPLACE INTO accounts ({', '.join(_ACCOUNT_COL_NAMES)}) VALUES ({placeholders})",
                values,
            )

    def get(self, name: str) -> Account | None:
        with self.connect() as db:
            row = db.execute(f"{_ACCOUNT_SELECT} WHERE name = ?", (name,)).fetchone()
            return _row_to_account(row) if row else None

    def remove(self, name: str) -> bool:
        with self.connect() as db:
            return db.execute("DELETE FROM accounts WHERE name = ?", (name,)).rowcount == 1

    def accounts(self) -> list[Account]:
        with self.connect() as db:
            return [_row_to_account(row) for row in db.execute(f"{_ACCOUNT_SELECT} ORDER BY name")]

    def update_tokens(self, name: str, tokens: OAuthTokens, *, sync_cli_profile: bool = True) -> Account:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"{_ACCOUNT_SELECT} WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise ValueError(f"账号不存在: {name}")
            current = _row_to_account(row)
            db.execute(
                """UPDATE accounts SET
                    auth_mode = 'oauth',
                    access_token = ?,
                    refresh_token = ?,
                    id_token = ?,
                    token_expires_at = ?,
                    chatgpt_account_id = ?,
                    plan_type = ?,
                    email = COALESCE(?, email),
                    cooldown_until = 0,
                    last_error = NULL
                WHERE name = ?""",
                (
                    tokens.access_token,
                    tokens.refresh_token or current.refresh_token,
                    tokens.id_token or current.id_token,
                    tokens.expires_at,
                    tokens.chatgpt_account_id or current.chatgpt_account_id,
                    tokens.plan_type or current.plan_type,
                    tokens.email,
                    name,
                ),
            )
            updated_row = db.execute(f"{_ACCOUNT_SELECT} WHERE name = ?", (name,)).fetchone()
        updated = _row_to_account(updated_row)
        if sync_cli_profile and updated.provider == "codex":
            write_codex_auth_json(self.profile_home(name), tokens)
        return updated

    def update_quota(self, name: str, quota: QuotaSnapshot) -> None:
        with self.connect() as db:
            db.execute(
                """UPDATE accounts SET
                    plan_type = COALESCE(?, plan_type),
                    quota_primary_used = ?,
                    quota_secondary_used = ?,
                    quota_reset_at = ?,
                    quota_updated_at = ?,
                    last_error = NULL
                WHERE name = ?""",
                (
                    quota.plan_type,
                    quota.primary_used_percent,
                    quota.secondary_used_percent,
                    quota.primary_reset_at or quota.secondary_reset_at,
                    quota.fetched_at or time.time(),
                    name,
                ),
            )

    def record_cooldown(self, name: str, seconds: float, error_msg: str | None = None) -> None:
        until = time.time() + max(0.0, seconds)
        with self.connect() as db:
            db.execute(
                "UPDATE accounts SET cooldown_until = ?, last_error = ? WHERE name = ?",
                (until, error_msg, name),
            )

    def set_oxylabs(self, cfg: OxylabsConfig) -> None:
        with self.connect() as db:
            db.execute(
                """INSERT OR REPLACE INTO oxylabs
                   (id, mode, host, port, username, password, country, session_minutes, port_start, port_end, scheme, local_ips)
                   VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cfg.mode,
                    cfg.host,
                    cfg.port,
                    cfg.username,
                    cfg.password,
                    cfg.country,
                    cfg.session_minutes,
                    cfg.port_start,
                    cfg.port_end,
                    cfg.scheme,
                    cfg.local_ips,
                ),
            )

    def get_oxylabs(self) -> OxylabsConfig:
        with self.connect() as db:
            row = db.execute(
                "SELECT mode, host, port, username, password, country, session_minutes, port_start, port_end, scheme, local_ips "
                "FROM oxylabs WHERE id = 1"
            ).fetchone()
        if not row:
            return OxylabsConfig()
        return OxylabsConfig(*row)

    def clear_oxylabs(self) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM oxylabs WHERE id = 1")

    def has_token(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM node WHERE id = 1").fetchone() is not None

    def rotate_token(self, custom_token: str | None = None) -> str:
        raw = (custom_token or "").strip()
        if raw:
            if not raw.isascii() or any(ch.isspace() for ch in raw) or not (8 <= len(raw) <= 256):
                raise ValueError("自定义 Token 须为 8–256 位不含空格的 ASCII 字符")
            token = raw
        else:
            token = "anx-" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO node VALUES (1, ?)", (digest,))
        return token

    def authorized(self, authorization: str) -> bool:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.isascii() or not (8 <= len(token) <= 256):
            return False
        with self.connect() as db:
            row = db.execute("SELECT digest FROM node WHERE id = 1").fetchone()
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        return bool(row and secrets.compare_digest(row[0], digest))


class Pool:
    """Quota-aware least-active load balancer with cooldown tracking."""

    def __init__(self):
        self.active: Counter[str] = Counter()
        self.cooldowns: dict[str, float] = {}
        self.sequence = 0

    def mark_cooldown(self, name: str, seconds: float) -> None:
        self.cooldowns[name] = max(self.cooldowns.get(name, 0.0), time.time() + max(0.0, seconds))

    def acquire(self, accounts: list[Account], *, exclude: set[str] | None = None) -> tuple[Account, int] | None:
        if not accounts or self.active.total() >= MAX_ACTIVE:
            return None
        now = time.time()
        excluded = exclude or set()
        indexed = [(idx, acc) for idx, acc in enumerate(accounts) if acc.name not in excluded and acc.is_ready()]
        if not indexed:
            return None
        healthy = [
            (idx, acc)
            for idx, acc in indexed
            if max(acc.cooldown_until, self.cooldowns.get(acc.name, 0.0)) <= now and not acc.is_quota_exhausted()
        ]
        candidates = healthy if healthy else []
        if not candidates:
            return None

        def _score(item: tuple[int, Account]) -> tuple[int, int]:
            _, acc = item
            quota_bucket = int(acc.remaining_quota() // 10)
            return (self.active[acc.name], -quota_bucket)

        best_score = min(_score(item) for item in candidates)
        tied = [item for item in candidates if _score(item) == best_score]
        slot_index, account = tied[self.sequence % len(tied)]
        self.sequence += 1
        self.active[account.name] += 1
        return account, slot_index

    def release(self, name: str) -> None:
        self.active[name] -= 1
        if self.active[name] <= 0:
            self.active.pop(name, None)


def error(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "agent_nexus_proxy_error"}},
                        status_code=status, headers=headers)


async def payload_for(request: Request) -> dict | JSONResponse:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        return error(415, "Expected application/json")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REQUEST:
                return error(413, "Request body too large")
            body.extend(chunk)
        payload = json.loads(body)
    except (ValueError, RecursionError, ClientDisconnect):
        return error(400, "Invalid JSON body")
    if not isinstance(payload, dict):
        return error(400, "Expected a JSON object")
    if payload.get("store") is True or any(payload.get(key) for key in (
            "previous_response_id", "conversation", "background")):
        return error(400, "This node supports stateless requests. Send the full history with store=false.")
    return {**payload, "store": False}


def make_client(account: Account, oxylabs: OxylabsConfig | None = None, slot_index: int = 0) -> httpx.AsyncClient:
    proxy = account.proxy(oxylabs, slot_index=slot_index)
    if proxy is not None:
        return httpx.AsyncClient(
            proxy=proxy,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(180, connect=15),
        )
    bind_ip = account.local_address(oxylabs, slot_index=slot_index)
    transport = httpx.AsyncHTTPTransport(local_address=bind_ip) if bind_ip else None
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(180, connect=15),
    )


def _chat_to_codex_responses(payload: dict[str, Any]) -> dict[str, Any]:
    """Convert OpenAI /v1/chat/completions payload to ChatGPT Codex /responses payload."""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = []
    instructions_parts: list[str] = []
    input_items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user"))
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                instructions_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        instructions_parts.append(part["text"])
            continue
        if role == "tool":
            input_items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": content if isinstance(content, str) else json.dumps(content or ""),
            })
            continue
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            if isinstance(content, str) and content:
                input_items.append({"role": "assistant", "content": content})
            for tc in msg["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                input_items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "arguments": str(fn.get("arguments") or "{}"),
                })
            continue
        input_items.append({"role": role, "content": content if content is not None else ""})

    body: dict[str, Any] = {
        "model": payload.get("model") or "gpt-5.3-codex",
        "instructions": "\n\n".join(instructions_parts) or "You are a helpful assistant.",
        "input": input_items,
        "store": False,
        "stream": True,
    }
    tools = payload.get("tools")
    if isinstance(tools, list):
        mapped_tools: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                fn = tool["function"]
                mapped_tools.append({
                    "type": "function",
                    "name": fn.get("name"),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                })
            else:
                mapped_tools.append(tool)
        if mapped_tools:
            body["tools"] = mapped_tools
    if "tool_choice" in payload:
        body["tool_choice"] = payload["tool_choice"]
    if "reasoning_effort" in payload:
        body["reasoning"] = {"effort": payload["reasoning_effort"]}
    return body


def _codex_response_to_chat_completion(resp_obj: dict[str, Any], requested_model: str) -> dict[str, Any]:
    """Convert a Responses API completed object into an OpenAI chat.completion object."""
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for item in resp_obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    if isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
        elif itype == "function_call":
            tool_calls.append({
                "id": item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}",
                "type": "function",
                "function": {
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "{}",
                },
            })
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts) if text_parts else (None if tool_calls else ""),
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage_in = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
    prompt_tokens = int(usage_in.get("input_tokens") or 0)
    completion_tokens = int(usage_in.get("output_tokens") or 0)
    return {
        "id": f"chatcmpl-{resp_obj.get('id') or secrets.token_hex(8)}",
        "object": "chat.completion",
        "created": int(resp_obj.get("created_at") or time.time()),
        "model": resp_obj.get("model") or requested_model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "tool_calls" if tool_calls else "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


async def _iter_sse_json(upstream: httpx.Response):
    """Yield parsed JSON data payloads from an upstream SSE stream."""
    buf = ""
    async for raw in upstream.aiter_text():
        buf += raw.replace("\r\n", "\n")
        while "\n\n" in buf:
            frame, buf = buf.split("\n\n", 1)
            data_lines = [line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:")]
            if not data_lines:
                continue
            data_str = "\n".join(data_lines).strip()
            if data_str == "[DONE]":
                return
            try:
                parsed = json.loads(data_str)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                yield parsed


async def _collect_codex_response(upstream: httpx.Response) -> dict[str, Any]:
    """Drain a Codex SSE response and return the final completed response object."""
    completed: dict[str, Any] | None = None
    fallback_text: list[str] = []
    async for event in _iter_sse_json(upstream):
        etype = event.get("type")
        if etype == "response.output_text.delta" and isinstance(event.get("delta"), str):
            fallback_text.append(event["delta"])
        elif etype in ("response.completed", "response.done") and isinstance(event.get("response"), dict):
            completed = event["response"]
    if completed is not None:
        return completed
    return {
        "id": f"resp_{secrets.token_hex(8)}",
        "object": "response",
        "status": "completed",
        "output": [{
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "".join(fallback_text)}],
        }],
    }


async def _stream_codex_to_chat_sse(upstream: httpx.Response, requested_model: str):
    """Translate Codex Responses SSE events into OpenAI chat.completion.chunk SSE bytes."""
    cmpl_id = f"chatcmpl-{secrets.token_hex(8)}"
    created = int(time.time())
    sent_role = False
    tool_index = -1
    has_tool_calls = False
    async for event in _iter_sse_json(upstream):
        etype = event.get("type")
        if etype == "response.output_text.delta" and isinstance(event.get("delta"), str):
            delta: dict[str, Any] = {"content": event["delta"]}
            if not sent_role:
                delta["role"] = "assistant"
                sent_role = True
            chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        elif etype == "response.output_item.added":
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            if item.get("type") == "function_call":
                tool_index += 1
                has_tool_calls = True
                delta = {
                    "tool_calls": [{
                        "index": tool_index,
                        "id": item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}",
                        "type": "function",
                        "function": {"name": item.get("name") or "", "arguments": ""},
                    }]
                }
                if not sent_role:
                    delta["role"] = "assistant"
                    sent_role = True
                chunk = {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        elif etype == "response.function_call_arguments.delta" and isinstance(event.get("delta"), str):
            chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{"index": max(0, tool_index), "function": {"arguments": event["delta"]}}]},
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        elif etype in ("response.completed", "response.done"):
            done_chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if has_tool_calls else "stop"}],
            }
            yield f"data: {json.dumps(done_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


class RelayResponse(StreamingResponse):
    def __init__(self, content, status_code, headers, upstream, client, release):
        super().__init__(content, status_code=status_code, headers=headers)
        self.upstream = upstream
        self.client = client
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                with anyio.CancelScope(shield=True):
                    try:
                        await self.upstream.aclose()
                    finally:
                        await self.client.aclose()
            finally:
                self.release()


def _invoke_client_for(client_for, account: Account, oxylabs: OxylabsConfig, slot_index: int) -> httpx.AsyncClient:
    try:
        return client_for(account, oxylabs, slot_index)
    except TypeError:
        return client_for(account)


async def _ensure_fresh_oauth(
    account: Account,
    store: Store,
    oxylabs: OxylabsConfig,
    slot_index: int,
    *,
    force: bool = False,
    refresh_fn=refresh_access_token,
) -> Account:
    if account.auth_mode != "oauth":
        return account
    if not force and account.access_token and not token_needs_refresh(account.token_expires_at):
        return account
    if not account.refresh_token:
        return account
    proxy = account.proxy(oxylabs, slot_index=slot_index)
    try:
        tokens = await refresh_fn(
            account.refresh_token,
            provider=account.provider,
            current_id_token=account.id_token,
            proxy=proxy,
        )
    except TypeError:
        tokens = await refresh_fn(account.refresh_token, current_id_token=account.id_token, proxy=proxy)
    return await run_in_threadpool(store.update_tokens, account.name, tokens)


def _chat_to_anthropic_messages(payload: dict[str, Any]) -> dict[str, Any]:
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    system_parts: list[str] = []
    out_msgs: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user"))
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                system_parts.append(content)
            continue
        out_msgs.append({"role": "assistant" if role == "assistant" else "user", "content": content or ""})
    body: dict[str, Any] = {
        "model": payload.get("model") or "claude-sonnet-4-6",
        "max_tokens": int(payload.get("max_tokens") or 4096),
        "messages": out_msgs or [{"role": "user", "content": ""}],
        "stream": bool(payload.get("stream")),
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    return body


def _anthropic_to_chat_completion(data: dict[str, Any], requested_model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    return {
        "id": f"chatcmpl-{data.get('id') or secrets.token_hex(8)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": data.get("model") or requested_model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "".join(text_parts)},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok, "total_tokens": in_tok + out_tok},
    }


async def _stream_anthropic_to_chat_sse(upstream: httpx.Response, requested_model: str):
    cmpl_id = f"chatcmpl-{secrets.token_hex(8)}"
    created = int(time.time())
    sent_role = False
    async for event in _iter_sse_json(upstream):
        etype = event.get("type")
        if etype == "content_block_delta":
            delta_obj = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            text = delta_obj.get("text")
            if isinstance(text, str) and text:
                delta: dict[str, Any] = {"content": text}
                if not sent_role:
                    delta["role"] = "assistant"
                    sent_role = True
                chunk = {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        elif etype == "message_stop":
            chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


def _chat_to_gemini_body(payload: dict[str, Any]) -> dict[str, Any]:
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user"))
        content = msg.get("content")
        text = content if isinstance(content, str) else json.dumps(content or "", ensure_ascii=False)
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text)
            continue
        contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]})
    body: dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": ""}]}]}
    if system_parts:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    return body


def _gemini_to_chat_completion(data: dict[str, Any], requested_model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    if candidates and isinstance(candidates[0], dict):
        content = candidates[0].get("content") if isinstance(candidates[0].get("content"), dict) else {}
        for part in content.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
    usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    in_tok = int(usage.get("promptTokenCount") or 0)
    out_tok = int(usage.get("candidatesTokenCount") or 0)
    return {
        "id": f"chatcmpl-{secrets.token_hex(8)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "".join(text_parts)},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok, "total_tokens": in_tok + out_tok},
    }


async def _stream_gemini_to_chat_sse(upstream: httpx.Response, requested_model: str):
    cmpl_id = f"chatcmpl-{secrets.token_hex(8)}"
    created = int(time.time())
    sent_role = False
    async for event in _iter_sse_json(upstream):
        candidates = event.get("candidates") if isinstance(event.get("candidates"), list) else []
        if not candidates or not isinstance(candidates[0], dict):
            continue
        content = candidates[0].get("content") if isinstance(candidates[0].get("content"), dict) else {}
        for part in content.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                delta: dict[str, Any] = {"content": part["text"]}
                if not sent_role:
                    delta["role"] = "assistant"
                    sent_role = True
                chunk = {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
    done_chunk = {
        "id": cmpl_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": requested_model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(done_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


def build_app(
    store: Store,
    port: int,
    *,
    client_for=make_client,
    failover: bool = False,
    refresh_fn=refresh_access_token,
    quota_fn=fetch_quota,
) -> Starlette:
    pool = Pool()
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def _check_access(request: Request) -> JSONResponse | None:
        if request.headers.get("host") not in hosts or "origin" in request.headers:
            return error(403, "This node accepts local API clients")
        try:
            allowed = await run_in_threadpool(store.authorized, request.headers.get("authorization", ""))
        except sqlite3.Error:
            return error(503, "Node configuration is unavailable")
        if not allowed:
            return error(401, "Invalid node token", {"WWW-Authenticate": "Bearer"})
        return None

    async def health(request: Request):
        if request.headers.get("host") not in hosts:
            return error(403, "This node accepts local API clients")
        accounts = await run_in_threadpool(store.accounts)
        ready = sum(1 for a in accounts if a.is_ready())
        return JSONResponse({"status": "ok", "accounts_total": len(accounts), "accounts_ready": ready})

    async def admin_status(request: Request):
        denied = await _check_access(request)
        if denied is not None:
            return denied
        accounts = await run_in_threadpool(store.accounts)
        oxylabs = await run_in_threadpool(store.get_oxylabs)
        return JSONResponse({
            "oxylabs": {
                "mode": oxylabs.mode,
                "host": oxylabs.host,
                "port": oxylabs.port,
                "country": oxylabs.country,
                "session_minutes": oxylabs.session_minutes,
                "port_start": oxylabs.port_start,
                "port_end": oxylabs.port_end,
                "configured": oxylabs.is_enabled(),
            },
            "active_requests": dict(pool.active),
            "accounts": [acc.public_summary(oxylabs, idx) for idx, acc in enumerate(accounts)],
        })

    async def admin_quota_refresh(request: Request):
        denied = await _check_access(request)
        if denied is not None:
            return denied
        accounts = await run_in_threadpool(store.accounts)
        oxylabs = await run_in_threadpool(store.get_oxylabs)
        results: list[dict[str, Any]] = []
        for idx, acc in enumerate(accounts):
            if acc.auth_mode != "oauth" or not acc.is_ready():
                continue
            try:
                acc = await _ensure_fresh_oauth(acc, store, oxylabs, idx, refresh_fn=refresh_fn)
                snap = await quota_fn(acc.access_token or "", acc.chatgpt_account_id, proxy=acc.proxy(oxylabs, idx))
                await run_in_threadpool(store.update_quota, acc.name, snap)
                results.append({
                    "name": acc.name,
                    "ok": True,
                    "plan_type": snap.plan_type,
                    "primary_used_percent": snap.primary_used_percent,
                    "secondary_used_percent": snap.secondary_used_percent,
                })
            except CodexAuthError as exc:
                results.append({"name": acc.name, "ok": False, "error": str(exc)})
        return JSONResponse({"results": results})

    async def relay(request: Request):
        denied = await _check_access(request)
        if denied is not None:
            return denied
        if request.method == "HEAD":
            return error(405, "Use GET")
        try:
            payload = await payload_for(request) if request.method == "POST" else None
            if isinstance(payload, JSONResponse):
                return payload
            accounts = await run_in_threadpool(store.accounts)
            oxylabs = await run_in_threadpool(store.get_oxylabs)
        except sqlite3.Error:
            return error(503, "Node configuration is unavailable")

        # Unified /v1/models when OAuth, Claude or Gemini accounts are present in the pool
        has_non_legacy = any(
            a.is_ready() and (a.auth_mode == "oauth" or a.provider in ("claude", "gemini"))
            for a in accounts
        )
        if request.url.path == "/v1/models" and has_non_legacy:
            now_ts = int(time.time())
            ready_providers = {a.provider for a in accounts if a.is_ready()}
            items = []
            for prov in PROVIDERS:
                if prov not in ready_providers:
                    continue
                owner = {"codex": "openai-codex", "claude": "anthropic", "gemini": "google"}[prov]
                for mid in PROVIDER_MODELS[prov]:
                    items.append({"id": mid, "object": "model", "created": now_ts, "owned_by": owner})
            return JSONResponse({"object": "list", "data": items})

        # Select target provider pool based on path or requested model
        path = request.url.path
        if path == "/v1/messages":
            target_provider = "claude"
        elif path.startswith("/v1beta/models/"):
            target_provider = "gemini"
        elif path == "/v1/chat/completions" and isinstance(payload, dict):
            target_provider = provider_for_model(payload.get("model"))
        else:
            target_provider = "codex"

        provider_accounts = [a for a in accounts if a.provider == target_provider]
        if not provider_accounts and path == "/v1/chat/completions":
            provider_accounts = accounts

        tried: set[str] = set()
        max_attempts = len(provider_accounts) if failover else 1
        last_error_response: JSONResponse | None = None

        for _ in range(max(1, max_attempts)):
            picked = pool.acquire(provider_accounts, exclude=tried)
            if picked is None:
                return last_error_response or error(503, f"No upstream {target_provider} account is available")
            account, slot_index = picked
            tried.add(account.name)

            client = upstream = None
            streamed = False
            try:
                if account.auth_mode == "oauth":
                    try:
                        account = await _ensure_fresh_oauth(account, store, oxylabs, slot_index, refresh_fn=refresh_fn)
                    except CodexAuthError as exc:
                        pool.mark_cooldown(account.name, 60.0)
                        await run_in_threadpool(store.record_cooldown, account.name, 60.0, str(exc))
                        last_error_response = error(401, f"OAuth token refresh failed: {exc}")
                        if failover:
                            continue
                        return last_error_response

                client = _invoke_client_for(client_for, account, oxylabs, slot_index)
                is_oauth = account.auth_mode == "oauth"
                is_chat = path == "/v1/chat/completions"
                client_wants_stream = bool(payload.get("stream")) if isinstance(payload, dict) else False

                if account.provider == "claude":
                    target_url = f"{ANTHROPIC}/v1/messages"
                    outgoing_json = _chat_to_anthropic_messages(payload) if (is_chat and isinstance(payload, dict)) else payload
                    req_headers = {
                        "anthropic-version": "2023-06-01",
                        "Accept-Encoding": "identity",
                    }
                    if is_oauth:
                        req_headers["Authorization"] = "Bearer " + (account.access_token or "")
                        req_headers["anthropic-beta"] = "oauth-2025-04-20"
                    else:
                        req_headers["x-api-key"] = account.key
                elif account.provider == "gemini":
                    if path.startswith("/v1beta/models/"):
                        query_suffix = f"?{request.url.query}" if request.url.query else ""
                        target_url = f"{GEMINI}{path}{query_suffix}"
                        outgoing_json = payload
                    else:
                        req_model = str((payload or {}).get("model") or "gemini-2.5-flash")
                        action = "streamGenerateContent?alt=sse" if client_wants_stream else "generateContent"
                        target_url = f"{GEMINI}/v1beta/models/{req_model}:{action}"
                        outgoing_json = _chat_to_gemini_body(payload or {})
                    req_headers = {"Accept-Encoding": "identity"}
                    if is_oauth:
                        req_headers["Authorization"] = "Bearer " + (account.access_token or "")
                    else:
                        req_headers["x-goog-api-key"] = account.key
                elif is_oauth:
                    target_url = f"{CHATGPT_CODEX_BASE}/responses"
                    if is_chat and isinstance(payload, dict):
                        outgoing_json = _chat_to_codex_responses(payload)
                    elif isinstance(payload, dict):
                        outgoing_json = {
                            **payload,
                            "store": False,
                            "stream": True,
                            "instructions": payload.get("instructions") or "You are a helpful assistant.",
                        }
                    else:
                        outgoing_json = None
                    req_headers = {
                        "Authorization": "Bearer " + (account.access_token or ""),
                        "Accept": "text/event-stream",
                        "Accept-Encoding": "identity",
                        "originator": "codex_cli_rs",
                    }
                    if account.chatgpt_account_id:
                        req_headers["chatgpt-account-id"] = account.chatgpt_account_id
                else:
                    target_url = OPENAI + path
                    outgoing_json = payload
                    req_headers = {
                        "Authorization": "Bearer " + account.key,
                        "Accept-Encoding": "identity",
                    }

                outgoing = client.build_request(request.method, target_url, json=outgoing_json, headers=req_headers)
                upstream = await client.send(outgoing, stream=True)

                # One automatic refresh retry on 401 for OAuth accounts
                if is_oauth and upstream.status_code == 401 and account.refresh_token:
                    await upstream.aclose()
                    upstream = None
                    try:
                        account = await _ensure_fresh_oauth(
                            account, store, oxylabs, slot_index, force=True, refresh_fn=refresh_fn
                        )
                        req_headers["Authorization"] = "Bearer " + (account.access_token or "")
                        outgoing = client.build_request(request.method, target_url, json=outgoing_json, headers=req_headers)
                        upstream = await client.send(outgoing, stream=True)
                    except CodexAuthError as exc:
                        pool.mark_cooldown(account.name, 120.0)
                        await run_in_threadpool(store.record_cooldown, account.name, 120.0, str(exc))
                        last_error_response = error(401, f"OAuth token refresh failed: {exc}")
                        if failover:
                            continue
                        return last_error_response

                headers = {name: upstream.headers[name] for name in ("retry-after", "x-request-id")
                           if name in upstream.headers}
                status = upstream.status_code
                if not 200 <= status < 300:
                    if status == 429 or status >= 500 or status == 401:
                        retry_after = 30.0
                        if "retry-after" in upstream.headers:
                            try:
                                retry_after = max(5.0, float(upstream.headers["retry-after"]))
                            except ValueError:
                                pass
                        pool.mark_cooldown(account.name, retry_after)
                        await run_in_threadpool(store.record_cooldown, account.name, retry_after, f"HTTP {status}")
                    last_error_response = error(
                        status if 400 <= status < 600 else 502,
                        f"Upstream returned HTTP {status}",
                        headers,
                    )
                    if failover and status in (401, 403, 429, 500, 502, 503, 504):
                        continue
                    return last_error_response

                content_type = upstream.headers.get("content-type", "")
                media_type = content_type.partition(";")[0].strip().lower()
                if (media_type not in ("application/json", "text/event-stream")
                        or upstream.headers.get("content-encoding", "identity").lower() != "identity"):
                    return error(502, "Unexpected upstream response format")

                if is_chat and account.provider == "claude":
                    requested_model = str((payload or {}).get("model") or "claude-sonnet-4-6")
                    if client_wants_stream:
                        headers.update({"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store", "x-accel-buffering": "no"})
                        response = RelayResponse(
                            _stream_anthropic_to_chat_sse(upstream, requested_model),
                            200, headers, upstream, client, lambda name=account.name: pool.release(name),
                        )
                        streamed = True
                        return response
                    raw_body = await upstream.aread()
                    return JSONResponse(_anthropic_to_chat_completion(json.loads(raw_body), requested_model), headers=headers)

                if is_chat and account.provider == "gemini":
                    requested_model = str((payload or {}).get("model") or "gemini-2.5-flash")
                    if client_wants_stream:
                        headers.update({"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store", "x-accel-buffering": "no"})
                        response = RelayResponse(
                            _stream_gemini_to_chat_sse(upstream, requested_model),
                            200, headers, upstream, client, lambda name=account.name: pool.release(name),
                        )
                        streamed = True
                        return response
                    raw_body = await upstream.aread()
                    return JSONResponse(_gemini_to_chat_completion(json.loads(raw_body), requested_model), headers=headers)

                if is_oauth and account.provider == "codex" and is_chat:
                    requested_model = str((payload or {}).get("model") or "gpt-5.3-codex")
                    if client_wants_stream:
                        headers.update({
                            "content-type": "text/event-stream; charset=utf-8",
                            "cache-control": "no-store",
                            "x-accel-buffering": "no",
                        })
                        response = RelayResponse(
                            _stream_codex_to_chat_sse(upstream, requested_model),
                            200,
                            headers,
                            upstream,
                            client,
                            lambda name=account.name: pool.release(name),
                        )
                        streamed = True
                        return response
                    resp_obj = await _collect_codex_response(upstream)
                    return JSONResponse(_codex_response_to_chat_completion(resp_obj, requested_model), headers=headers)

                if is_oauth and account.provider == "codex" and not client_wants_stream and media_type == "text/event-stream":
                    resp_obj = await _collect_codex_response(upstream)
                    return JSONResponse(resp_obj, headers=headers)

                headers.update({"content-type": content_type, "cache-control": "no-store", "x-accel-buffering": "no"})
                response = RelayResponse(
                    upstream.aiter_raw(),
                    upstream.status_code,
                    headers,
                    upstream,
                    client,
                    lambda name=account.name: pool.release(name),
                )
                streamed = True
                return response
            except httpx.TimeoutException:
                pool.mark_cooldown(account.name, 15.0)
                last_error_response = error(504, "Upstream timed out")
                if failover:
                    continue
                return last_error_response
            except (httpx.HTTPError, ValueError):
                pool.mark_cooldown(account.name, 15.0)
                last_error_response = error(502, "Unable to reach upstream")
                if failover:
                    continue
                return last_error_response
            finally:
                if not streamed:
                    try:
                        with anyio.CancelScope(shield=True):
                            try:
                                if upstream is not None:
                                    await upstream.aclose()
                            finally:
                                if client is not None:
                                    await client.aclose()
                    finally:
                        pool.release(account.name)

        return last_error_response or error(503, "No upstream account is available")

    return Starlette(routes=[
        Route("/health", health, methods=["GET"]),
        Route("/admin/status", admin_status, methods=["GET"]),
        Route("/admin/quota/refresh", admin_quota_refresh, methods=["POST"]),
        Route("/v1/models", relay, methods=["GET"]),
        Route("/v1/responses", relay, methods=["POST"]),
        Route("/v1/chat/completions", relay, methods=["POST"]),
        Route("/v1/messages", relay, methods=["POST"]),
        Route("/v1beta/models/{model_action:path}", relay, methods=["POST"]),
    ])


class ProxyRuntime:
    """In-process background uvicorn controller so the UI/RPC can start and stop the proxy node."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._port: int = 8410
        self._failover: bool = True
        self._error: str | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = bool(self._thread and self._thread.is_alive() and self._server and not self._server.should_exit)
            return {
                "running": running,
                "port": self._port,
                "failover": self._failover,
                "base_url": f"http://127.0.0.1:{self._port}/v1" if running else "",
                "anthropic_url": f"http://127.0.0.1:{self._port}" if running else "",
                "gemini_url": f"http://127.0.0.1:{self._port}/v1beta" if running else "",
                "error": self._error,
            }

    def start(self, port: int = 8410, failover: bool = True) -> dict[str, Any]:
        import uvicorn

        if not 1 <= int(port) <= 65535:
            raise ValueError("端口须为 1–65535")
        with self._lock:
            if self._thread and self._thread.is_alive() and self._server and not self._server.should_exit:
                if self._port == port and self._failover == failover:
                    return self.status()
                self._stop_locked()
            self._port = int(port)
            self._failover = bool(failover)
            self._error = None
            app = build_app(self.store, self._port, failover=self._failover)
            config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self._port,
                proxy_headers=False,
                access_log=False,
                ws="none",
                log_level="warning",
            )
            server = uvicorn.Server(config)
            server.install_signal_handlers = lambda: None
            self._server = server

            def _run():
                try:
                    server.run()
                except BaseException as exc:
                    with self._lock:
                        self._error = str(exc)

            thread = threading.Thread(target=_run, name=f"anx-model-proxy-{self._port}", daemon=True)
            self._thread = thread
            thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if getattr(server, "started", False):
                break
            if not thread.is_alive():
                break
            time.sleep(0.05)
        return self.status()

    def _stop_locked(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        thread = self._thread
        self._server = None
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_locked()
        return self.status()
