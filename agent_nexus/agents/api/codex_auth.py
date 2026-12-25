"""Codex OAuth PKCE, TOTP 2FA, JWT identity, quota inspection and auth.json sync.

Ported from cockpit-tools (codex_oauth.rs, codex_quota.rs, codex_account_token_refresh.rs).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from mcpkit.config import ConfigError, protect

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
AUTH_ENDPOINT = "https://auth.openai.com/oauth/authorize"
TOKEN_ENDPOINT = "https://auth.openai.com/oauth/token"
SCOPES = "openid profile email offline_access api.connectors.read api.connectors.invoke"
ORIGINATOR = "Codex Desktop"
OAUTH_CALLBACK_PORT = 1455
OAUTH_FALLBACK_CALLBACK_PORT = 1457

# Multi-provider OAuth endpoints (Codex / Claude Code / Gemini CLI)
PROVIDER_OAUTH: dict[str, dict[str, Any]] = {
    "codex": {
        "client_id": CLIENT_ID,
        "auth_endpoint": AUTH_ENDPOINT,
        "token_endpoint": TOKEN_ENDPOINT,
        "scopes": SCOPES,
        "callback_ports": (1455, 1457),
        "callback_path": "/auth/callback",
    },
    "claude": {
        "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
        "auth_endpoint": "https://claude.ai/oauth/authorize",
        "token_endpoint": "https://console.anthropic.com/v1/oauth/token",
        "scopes": "org:create_api_key user:profile user:inference",
        "callback_ports": (54545, 54546),
        "callback_path": "/callback",
    },
    "gemini": {
        "client_id": "681255809395-oo8ft2oprdrnp9e3aqf6av3hmdib135j.apps.googleusercontent.com",
        "auth_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "scopes": "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile",
        "callback_ports": (8085, 8086),
        "callback_path": "/oauth2callback",
    },
}
DEVICE_USER_CODE_ENDPOINT = "https://auth.openai.com/api/accounts/deviceauth/usercode"
DEVICE_TOKEN_ENDPOINT = "https://auth.openai.com/api/accounts/deviceauth/token"
DEVICE_VERIFICATION_URL = "https://auth.openai.com/codex/device"
DEVICE_EXCHANGE_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CHATGPT_CODEX_BASE = "https://chatgpt.com/backend-api/codex"
TOKEN_REFRESH_SKEW_SECONDS = 300


class CodexAuthError(RuntimeError):
    """Raised when OAuth, token refresh, TOTP or quota inspection fails."""


@dataclass(frozen=True)
class TokenIdentity:
    email: str | None = None
    chatgpt_account_id: str | None = None
    plan_type: str | None = None
    expires_at: float | None = None


@dataclass(frozen=True)
class OAuthTokens:
    access_token: str
    refresh_token: str | None = None
    id_token: str | None = None
    email: str | None = None
    chatgpt_account_id: str | None = None
    plan_type: str | None = None
    expires_at: float | None = None


@dataclass(frozen=True)
class QuotaSnapshot:
    plan_type: str | None = None
    primary_used_percent: float | None = None
    primary_reset_at: float | None = None
    secondary_used_percent: float | None = None
    secondary_reset_at: float | None = None
    fetched_at: float = 0.0


def parse_totp_secret(raw: str) -> str:
    """Normalize a Base32 TOTP secret or otpauth://totp/... URI into clean uppercase Base32."""
    text = raw.strip()
    if not text:
        raise ValueError("2FA Key 不能为空")
    if text.lower().startswith("otpauth://"):
        parsed = urlparse(text)
        secret_values = parse_qs(parsed.query).get("secret")
        if not secret_values or not secret_values[0].strip():
            raise ValueError("otpauth URI 中缺少 secret 参数")
        text = secret_values[0].strip()
    cleaned = re.sub(r"[\s\-]+", "", text).upper()
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+=*", cleaned):
        raise ValueError("2FA Key 须为有效的 Base32 密钥或 otpauth:// 链接")
    pad = (-len(cleaned)) % 8
    padded = cleaned + ("=" * pad)
    try:
        base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise ValueError("2FA Key Base32 解码失败") from exc
    return cleaned.rstrip("=")


def generate_totp(
    secret: str,
    *,
    for_time: float | None = None,
    step: int = 30,
    digits: int = 6,
) -> tuple[str, float]:
    """Compute an RFC 6238 SHA-1 TOTP code and seconds remaining in the current window."""
    normalized = parse_totp_secret(secret)
    pad = (-len(normalized)) % 8
    key = base64.b32decode(normalized + ("=" * pad), casefold=True)
    now = time.time() if for_time is None else float(for_time)
    counter = int(now // step)
    remaining = step - (now % step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code_int:0{digits}d}", remaining


def _b64url_decode(segment: str) -> bytes:
    pad = (-len(segment)) % 4
    return base64.urlsafe_b64decode(segment + ("=" * pad))


def parse_jwt_claims(token: str | None) -> dict[str, Any]:
    """Decode JWT payload claims without signature verification (read-only metadata)."""
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = _b64url_decode(token.split(".")[1])
        data = json.loads(payload.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def extract_token_identity(access_token: str | None, id_token: str | None = None) -> TokenIdentity:
    """Extract email, chatgpt_account_id, plan_type, and expiry from OpenAI JWTs."""
    access_claims = parse_jwt_claims(access_token)
    id_claims = parse_jwt_claims(id_token)
    auth_access = access_claims.get("https://api.openai.com/auth")
    auth_id = id_claims.get("https://api.openai.com/auth")
    auth_access = auth_access if isinstance(auth_access, dict) else {}
    auth_id = auth_id if isinstance(auth_id, dict) else {}
    profile_access = access_claims.get("https://api.openai.com/profile")
    profile_access = profile_access if isinstance(profile_access, dict) else {}

    email = (
        id_claims.get("email")
        or access_claims.get("email")
        or profile_access.get("email")
    )
    account_id = (
        auth_access.get("chatgpt_account_id")
        or auth_id.get("chatgpt_account_id")
        or access_claims.get("chatgpt_account_id")
        or id_claims.get("chatgpt_account_id")
    )
    plan_type = (
        auth_access.get("chatgpt_plan_type")
        or auth_id.get("chatgpt_plan_type")
        or access_claims.get("chatgpt_plan_type")
    )
    exp_raw = access_claims.get("exp") or id_claims.get("exp")
    expires_at = float(exp_raw) if isinstance(exp_raw, (int, float)) else None
    return TokenIdentity(
        email=str(email) if email else None,
        chatgpt_account_id=str(account_id) if account_id else None,
        plan_type=str(plan_type) if plan_type else None,
        expires_at=expires_at,
    )


def token_needs_refresh(expires_at: float | None, *, skew_s: float = TOKEN_REFRESH_SKEW_SECONDS) -> bool:
    if expires_at is None:
        return False
    return time.time() + skew_s >= expires_at


def generate_pkce() -> tuple[str, str, str]:
    """Return (code_verifier, code_challenge_s256, state)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = base64.urlsafe_b64encode(secrets.token_bytes(24)).rstrip(b"=").decode("ascii")
    return verifier, challenge, state


def build_auth_url(redirect_uri: str, code_challenge: str, state: str, *, provider: str = "codex") -> str:
    cfg = PROVIDER_OAUTH.get(provider, PROVIDER_OAUTH["codex"])
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "scope": cfg["scopes"],
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if provider == "codex":
        params.update({
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "codex_streamlined_login": "true",
            "originator": ORIGINATOR,
        })
    elif provider == "gemini":
        params.update({
            "access_type": "offline",
            "prompt": "consent",
        })
    elif provider == "claude":
        params["code"] = "true"
    return f"{cfg['auth_endpoint']}?{urlencode(params)}"


def _auth_headers() -> dict[str, str]:
    return {
        "User-Agent": f"{ORIGINATOR}/1.0 (agent-nexus)",
        "originator": ORIGINATOR,
    }


def _tokens_from_response(data: dict[str, Any], fallback_refresh: str | None = None,
                          fallback_id: str | None = None) -> OAuthTokens:
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise CodexAuthError("OAuth 响应缺少 access_token")
    id_token = data.get("id_token")
    if not isinstance(id_token, str) or not id_token.strip():
        id_token = fallback_id
    refresh_token = data.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        refresh_token = fallback_refresh
    identity = extract_token_identity(access_token, id_token)
    expires_at = identity.expires_at
    if expires_at is None and isinstance(data.get("expires_in"), (int, float)):
        expires_at = time.time() + float(data["expires_in"])
    return OAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        id_token=id_token,
        email=identity.email,
        chatgpt_account_id=identity.chatgpt_account_id,
        plan_type=identity.plan_type,
        expires_at=expires_at,
    )


async def exchange_code(
    code: str,
    redirect_uri: str,
    code_verifier: str,
    *,
    provider: str = "codex",
    proxy: httpx.Proxy | None = None,
    client: httpx.AsyncClient | None = None,
) -> OAuthTokens:
    """Exchange an authorization code for OAuth tokens."""
    cfg = PROVIDER_OAUTH.get(provider, PROVIDER_OAUTH["codex"])
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=httpx.Timeout(30, connect=15))
    try:
        form_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cfg["client_id"],
            "code_verifier": code_verifier,
        }
        if provider == "claude":
            response = await client.post(cfg["token_endpoint"], json=form_data)
        else:
            response = await client.post(cfg["token_endpoint"], data=form_data)
        if response.status_code < 200 or response.status_code >= 300:
            raise CodexAuthError(f"OAuth Token 交换失败 ({provider}): HTTP {response.status_code}")
        data = response.json()
        if not isinstance(data, dict):
            raise CodexAuthError("OAuth Token 响应格式无效")
        return _tokens_from_response(data)
    except httpx.HTTPError as exc:
        raise CodexAuthError(f"OAuth Token 请求失败: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()


async def refresh_access_token(
    refresh_token: str,
    *,
    provider: str = "codex",
    current_id_token: str | None = None,
    proxy: httpx.Proxy | None = None,
    client: httpx.AsyncClient | None = None,
) -> OAuthTokens:
    """Refresh an expired OAuth access_token using refresh_token (Codex / Claude / Gemini)."""
    token = (refresh_token or "").strip()
    if not token:
        raise CodexAuthError("缺少 refresh_token，无法自动续期")
    cfg = PROVIDER_OAUTH.get(provider, PROVIDER_OAUTH["codex"])
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=httpx.Timeout(25, connect=15))
    try:
        payload = {
            "client_id": cfg["client_id"],
            "grant_type": "refresh_token",
            "refresh_token": token,
        }
        if provider == "gemini":
            response = await client.post(cfg["token_endpoint"], data=payload)
        else:
            response = await client.post(
                cfg["token_endpoint"],
                headers=_auth_headers() if provider == "codex" else {},
                json=payload,
            )
        if response.status_code < 200 or response.status_code >= 300:
            code_hint = ""
            try:
                err_body = response.json()
                if isinstance(err_body, dict):
                    err_val = err_body.get("error")
                    if isinstance(err_val, str):
                        code_hint = f" ({err_val})"
                    elif isinstance(err_val, dict) and isinstance(err_val.get("code"), str):
                        code_hint = f" ({err_val['code']})"
            except Exception:
                pass
            raise CodexAuthError(f"Token 刷新失败: HTTP {response.status_code}{code_hint}")
        data = response.json()
        if not isinstance(data, dict):
            raise CodexAuthError("Token 刷新响应格式无效")
        return _tokens_from_response(data, fallback_refresh=token, fallback_id=current_id_token)
    except httpx.HTTPError as exc:
        raise CodexAuthError(f"Token 刷新网络异常: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()


async def fetch_quota(
    access_token: str,
    chatgpt_account_id: str | None = None,
    *,
    proxy: httpx.Proxy | None = None,
    client: httpx.AsyncClient | None = None,
) -> QuotaSnapshot:
    """Query ChatGPT wham/usage endpoint for 5h/weekly quota & plan type."""
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=httpx.Timeout(25, connect=15))
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "originator": ORIGINATOR,
        "User-Agent": f"{ORIGINATOR}/1.0 (agent-nexus)",
    }
    if chatgpt_account_id:
        headers["chatgpt-account-id"] = chatgpt_account_id
    try:
        response = await client.get(USAGE_URL, headers=headers)
        if response.status_code == 401:
            raise CodexAuthError("配额查询返回 401，Token 已失效")
        if response.status_code < 200 or response.status_code >= 300:
            raise CodexAuthError(f"配额查询失败: HTTP {response.status_code}")
        data = response.json()
        if not isinstance(data, dict):
            raise CodexAuthError("配额响应格式无效")
        plan_type = data.get("plan_type")
        rate_limit = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
        primary = rate_limit.get("primary_window") if isinstance(rate_limit.get("primary_window"), dict) else {}
        secondary = rate_limit.get("secondary_window") if isinstance(rate_limit.get("secondary_window"), dict) else {}

        def _num(val: Any) -> float | None:
            return float(val) if isinstance(val, (int, float)) else None

        return QuotaSnapshot(
            plan_type=str(plan_type) if plan_type else None,
            primary_used_percent=_num(primary.get("used_percent")),
            primary_reset_at=_num(primary.get("reset_at")),
            secondary_used_percent=_num(secondary.get("used_percent")),
            secondary_reset_at=_num(secondary.get("reset_at")),
            fetched_at=time.time(),
        )
    except httpx.HTTPError as exc:
        raise CodexAuthError(f"配额查询网络异常: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()


def write_codex_auth_json(codex_home: Path, tokens: OAuthTokens, *, api_key: str | None = None) -> Path:
    """Write Codex CLI compatible auth.json into a profile's CODEX_HOME."""
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        protect(codex_home)
    except (ConfigError, OSError):
        pass
    payload: dict[str, Any] = {
        "OPENAI_API_KEY": api_key,
        "tokens": {
            "id_token": tokens.id_token,
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "account_id": tokens.chatgpt_account_id,
        },
        "last_refresh": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    auth_path = codex_home / "auth.json"
    auth_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    try:
        protect(auth_path)
    except (ConfigError, OSError):
        pass
    return auth_path


def read_codex_auth_json(codex_home: Path) -> OAuthTokens | None:
    """Read OAuth tokens from an existing CODEX_HOME/auth.json if present."""
    auth_path = codex_home / "auth.json"
    if not auth_path.is_file():
        return None
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, dict):
        return None
    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return None
    id_token = tokens.get("id_token") if isinstance(tokens.get("id_token"), str) else None
    refresh_token = tokens.get("refresh_token") if isinstance(tokens.get("refresh_token"), str) else None
    identity = extract_token_identity(access_token, id_token)
    account_id = tokens.get("account_id") if isinstance(tokens.get("account_id"), str) else identity.chatgpt_account_id
    return OAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        id_token=id_token,
        email=identity.email,
        chatgpt_account_id=account_id,
        plan_type=identity.plan_type,
        expires_at=identity.expires_at,
    )
