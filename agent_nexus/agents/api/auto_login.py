"""Automated internal OpenAI/Codex OAuth login with email, password and 2FA TOTP.

Uses local OAuth PKCE callback listener + system Chrome/Edge over Chrome DevTools
Protocol (CDP via ``websockets``) with authenticated upstream proxy support (Oxylabs).
"""
from __future__ import annotations

import asyncio
import base64
import html as html_lib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import websockets

from .codex_auth import (
    OAUTH_CALLBACK_PORT,
    OAUTH_FALLBACK_CALLBACK_PORT,
    PROVIDER_OAUTH,
    CodexAuthError,
    OAuthTokens,
    build_auth_url,
    exchange_code,
    generate_pkce,
    generate_totp,
)


class AutoLoginError(CodexAuthError):
    """Raised when automated browser OAuth login fails."""


_CODE_KEYS = ("code", "otp", "verification_code", "verify_code", "mail_code", "captcha", "pin", "token")
_TEXT_KEYS = ("text", "body", "content", "html", "message", "subject", "data", "result")


def _parse_iso_ts(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _extract_code_from_text(text: str) -> str | None:
    cleaned = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", text)
    cleaned = re.sub(r"(?s)<!--.*?-->", " ", cleaned)
    cleaned = html_lib.unescape(re.sub(r"<[^>]+>", " ", cleaned))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    near = re.search(
        r"(?:code|verification|verify|otp|login|temporary|c[oó]digo|verificaci[oó]n|验证码|校验码|动态码)[^0-9]{0,40}(?<![#0-9a-fA-F])(\d{6})(?![0-9a-fA-F])",
        cleaned,
        re.IGNORECASE,
    )
    if near:
        return near.group(1)
    exact = re.fullmatch(r"\d{6}", cleaned)
    if exact:
        return exact.group(0)
    any6 = re.search(r"(?<![#0-9a-fA-F])(\d{6})(?![0-9a-fA-F])", cleaned)
    return any6.group(1) if any6 else None


def extract_mail_code(body: str, *, content_type: str = "") -> tuple[str | None, float | None, str | None]:
    """Extract (6-digit code, received_timestamp, fingerprint) from JSON, plain text or HTML."""
    text = (body or "").strip()
    if not text:
        return None, None, None

    if "json" in content_type.lower() or text.startswith("{") or text.startswith("["):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if obj is not None:
            def _walk(node: Any) -> tuple[str | None, float | None, str | None]:
                if isinstance(node, list):
                    for item in node:
                        found = _walk(item)
                        if found[0]:
                            return found
                    return None, None, None
                if not isinstance(node, dict):
                    return None, None, None
                ts = (
                    _parse_iso_ts(node.get("received_at"))
                    or _parse_iso_ts(node.get("timestamp"))
                    or _parse_iso_ts(node.get("created_at"))
                    or _parse_iso_ts(node.get("date"))
                )
                fp = str(node.get("message_id") or node.get("id") or node.get("received_at") or "") or None
                for key in _CODE_KEYS:
                    val = node.get(key)
                    if isinstance(val, int) and 100000 <= val <= 999999:
                        return str(val), ts, fp or str(val)
                    if isinstance(val, str):
                        m = re.search(r"(?<!\d)(\d{6})(?!\d)", val.strip())
                        if m:
                            return m.group(1), ts, fp or m.group(1)
                for key in _TEXT_KEYS:
                    val = node.get(key)
                    if isinstance(val, (dict, list)):
                        found = _walk(val)
                        if found[0]:
                            return found[0], found[1] or ts, found[2] or fp
                    elif isinstance(val, str):
                        code = _extract_code_from_text(val)
                        if code:
                            return code, ts, fp or code
                return None, None, None

            found = _walk(obj)
            if found[0]:
                return found

    code = _extract_code_from_text(text)
    return (code, None, code) if code else (None, None, None)


async def poll_mail_code(
    mail_code_url: str,
    *,
    not_before: float | None = None,
    exclude_codes: set[str] | None = None,
    timeout_s: float = 45.0,
    interval_s: float = 2.5,
    client: httpx.AsyncClient | None = None,
    on_status: Callable[[str], None] | None = None,
) -> str:
    """Poll a mail-code API URL until a fresh 6-digit verification code arrives."""
    url = (mail_code_url or "").strip()
    if not url:
        raise AutoLoginError("页面要求邮箱验证码，但未配置接码地址")
    excluded = exclude_codes or set()
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(trust_env=False, follow_redirects=True, timeout=httpx.Timeout(15, connect=10))
    deadline = time.monotonic() + timeout_s
    fallback_code: str | None = None
    try:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(url)
                if 200 <= resp.status_code < 300:
                    code, received_at, _ = extract_mail_code(resp.text, content_type=resp.headers.get("content-type", ""))
                    if code and code not in excluded:
                        # Fresh if received after (not_before - 90s) or no timestamp provided
                        if received_at is None or not_before is None or received_at >= (not_before - 90.0):
                            return code
                        fallback_code = code
            except httpx.HTTPError:
                pass
            if on_status:
                on_status("等待邮箱验证码到达…")
            await asyncio.sleep(interval_s)
        if fallback_code and fallback_code not in excluded:
            return fallback_code
        raise AutoLoginError("等待邮箱验证码超时，接码地址未返回有效 6 位验证码")
    finally:
        if owns_client:
            await client.aclose()


def find_chromium_binary(explicit: str | None = None) -> str | None:
    """Locate an installed Chrome, Edge or Chromium executable."""
    if explicit and Path(explicit).is_file():
        return explicit
    candidates: list[str] = []
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            str(Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ])
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalProxyBridge:
    """Loopback HTTP/CONNECT forwarder that injects upstream Oxylabs Proxy-Authorization.

    Guarantees both headless and headed Chrome/Edge exit 100% through the assigned
    Oxylabs proxy (including HTTPS-to-proxy ``disp.oxylabs.io`` and HTTP ``pr.oxylabs.io``)
    without auth popups, subresource auth drops, or fallback to the local IP.
    """

    def __init__(self, upstream: httpx.Proxy):
        self.upstream = upstream
        self.port: int = 0
        self._server: asyncio.AbstractServer | None = None
        self._ssl_ctx = ssl.create_default_context()
        self._auth_header = ""
        if upstream.auth:
            raw = f"{upstream.auth[0]}:{upstream.auth[1]}".encode("utf-8")
            self._auth_header = "Proxy-Authorization: Basic " + base64.b64encode(raw).decode("ascii") + "\r\n"

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    async def _handle(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        up_w: asyncio.StreamWriter | None = None
        try:
            head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=15)
            head_text = head.decode("latin-1")
            lines = head_text.split("\r\n")
            req_line = lines[0]
            parts = req_line.split(" ", 2)
            if len(parts) < 3:
                return
            method, target, version = parts

            host = self.upstream.url.host
            port = self.upstream.url.port or (443 if self.upstream.url.scheme == "https" else 80)
            use_tls = self.upstream.url.scheme == "https"
            up_r, up_w = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=self._ssl_ctx if use_tls else None, server_hostname=host if use_tls else None),
                timeout=15,
            )

            filtered = [
                ln for ln in lines[1:]
                if ln and not ln.lower().startswith("proxy-authorization:")
            ]
            if method.upper() == "CONNECT":
                out = f"CONNECT {target} {version}\r\n"
                if filtered:
                    out += "\r\n".join(filtered) + "\r\n"
                out += self._auth_header + "\r\n"
                up_w.write(out.encode("latin-1"))
                await up_w.drain()
                resp_head = await asyncio.wait_for(up_r.readuntil(b"\r\n\r\n"), timeout=15)
                client_w.write(resp_head)
                await client_w.drain()
                if b" 200 " not in resp_head.split(b"\r\n", 1)[0]:
                    return
                await asyncio.gather(self._pipe(client_r, up_w), self._pipe(up_r, client_w))
            else:
                out = f"{method} {target} {version}\r\n"
                if filtered:
                    out += "\r\n".join(filtered) + "\r\n"
                out += self._auth_header + "\r\n"
                up_w.write(out.encode("latin-1"))
                await up_w.drain()
                await asyncio.gather(self._pipe(client_r, up_w), self._pipe(up_r, client_w))
        except Exception:
            try:
                client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                await client_w.drain()
            except Exception:
                pass
        finally:
            for w in (up_w, client_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class OAuthCallbackServer:
    """One-shot loopback HTTP server capturing OAuth ``?code=...&state=...``."""

    def __init__(
        self,
        expected_state: str,
        ports: tuple[int, ...] = (OAUTH_CALLBACK_PORT, OAUTH_FALLBACK_CALLBACK_PORT),
        callback_path: str = "/auth/callback",
    ):
        self.expected_state = expected_state
        self.ports = ports
        self.callback_path = callback_path
        self.port: int = 0
        self._server: asyncio.AbstractServer | None = None
        self.future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    @property
    def redirect_uri(self) -> str:
        return f"http://localhost:{self.port}{self.callback_path}"

    async def start(self) -> int:
        last_err: OSError | None = None
        for port in self.ports:
            try:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", port)
                self.port = int(self._server.sockets[0].getsockname()[1])
                return self.port
            except OSError as exc:
                last_err = exc
        raise AutoLoginError(f"无法监听 OAuth 回调端口 {self.ports}: {last_err}")

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.read(8192), timeout=5)
            request_line = raw.decode("utf-8", errors="replace").splitlines()[0] if raw else ""
            parts = request_line.split(" ")
            target = parts[1] if len(parts) >= 2 else "/"
            parsed = urlparse(target)
            if parsed.path != self.callback_path:
                body = b"Not Found"
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\nConnection: close\r\n\r\n" + body)
                await writer.drain()
                return
            query = parse_qs(parsed.query)
            err = query.get("error", [None])[0]
            code = query.get("code", [None])[0]
            state = query.get("state", [None])[0]
            if err:
                desc = query.get("error_description", [err])[0]
                if not self.future.done():
                    self.future.set_exception(AutoLoginError(f"OAuth 授权被拒绝: {desc}"))
                html = b"<html><body><h3>Authorization failed.</h3></body></html>"
            elif state != self.expected_state:
                if not self.future.done():
                    self.future.set_exception(AutoLoginError("OAuth 回调 state 不匹配"))
                html = b"<html><body><h3>Invalid OAuth state.</h3></body></html>"
            elif not code:
                if not self.future.done():
                    self.future.set_exception(AutoLoginError("OAuth 回调缺少 code"))
                html = b"<html><body><h3>Missing authorization code.</h3></body></html>"
            else:
                if not self.future.done():
                    self.future.set_result(code)
                html = b"<html><body><h3>Login complete. You may close this window.</h3></body></html>"
            header = (
                f"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(html)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(header + html)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class CDPClient:
    """Minimal async Chrome DevTools Protocol client with proxy auth support."""

    def __init__(self, ws_url: str, *, proxy_auth: tuple[str, str] | None = None):
        self.ws_url = ws_url
        self.proxy_auth = proxy_auth
        self._ws: Any = None
        self._seq = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None

    async def connect(self) -> None:
        self._ws = await websockets.connect(self.ws_url, max_size=16 * 1024 * 1024)
        self._reader_task = asyncio.create_task(self._read_loop())
        await self.call("Page.enable")
        await self.call("Runtime.enable")
        if self.proxy_auth is not None:
            await self.call("Fetch.enable", {"handleAuthRequests": True, "patterns": [{"urlPattern": "*"}]})

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(int(msg["id"]), None)
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(AutoLoginError(f"CDP error: {msg['error']}"))
                        else:
                            fut.set_result(msg.get("result", {}))
                elif msg.get("method") == "Fetch.authRequired" and self.proxy_auth is not None:
                    req_id = msg.get("params", {}).get("requestId")
                    if req_id:
                        user, pwd = self.proxy_auth
                        asyncio.create_task(
                            self._safe_call(
                                "Fetch.continueWithAuth",
                                {
                                    "requestId": req_id,
                                    "authChallengeResponse": {
                                        "response": "ProvideCredentials",
                                        "username": user,
                                        "password": pwd,
                                    },
                                },
                            )
                        )
                elif msg.get("method") == "Fetch.requestPaused":
                    req_id = msg.get("params", {}).get("requestId")
                    if req_id:
                        asyncio.create_task(self._safe_call("Fetch.continueRequest", {"requestId": req_id}))
        except Exception:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AutoLoginError("CDP 连接已断开"))
            self._pending.clear()

    async def _safe_call(self, method: str, params: dict[str, Any] | None = None) -> None:
        try:
            await self.call(method, params)
        except Exception:
            pass

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self._ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        return await asyncio.wait_for(fut, timeout=timeout)

    async def evaluate(self, expression: str, timeout: float = 15.0) -> Any:
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        remote = result.get("result", {})
        return remote.get("value")

    async def navigate(self, url: str) -> None:
        await self.call("Page.navigate", {"url": url})

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except BaseException:
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass


_INSPECT_JS = r"""
(() => {
  const visible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const inputs = Array.from(document.querySelectorAll('input')).filter(visible);
  const buttons = Array.from(document.querySelectorAll('button, input[type="submit"]')).filter(visible);
  const text = (document.body ? document.body.innerText : '').slice(0, 4000);
  const hasPassword = inputs.some(i => i.type === 'password');
  const hasOtp = inputs.some(i =>
    i.autocomplete === 'one-time-code'
    || /code|otp|totp|mfa|token/i.test(i.name || '')
    || /code|otp|totp/i.test(i.id || '')
    || (i.inputMode === 'numeric' && (i.maxLength === 6 || !hasPassword))
  );
  const hasEmail = !hasPassword && !hasOtp && inputs.some(i =>
    i.type === 'email'
    || /email|username/i.test(i.name || '')
    || /email|username/i.test(i.autocomplete || '')
    || (i.type === 'text' && /email/i.test(i.placeholder || ''))
  );
  const btnTexts = buttons.map(b => (b.innerText || b.value || '').trim()).filter(Boolean);
  const alerts = Array.from(document.querySelectorAll('[role="alert"], .error, [data-error]'))
    .filter(visible)
    .map(el => (el.innerText || '').trim())
    .filter(Boolean);
  return {
    url: location.href,
    hasEmail,
    hasPassword,
    hasOtp,
    buttons: btnTexts.slice(0, 12),
    alerts: alerts.slice(0, 5),
    textSnippet: text.slice(0, 800),
  };
})()
"""


def _fill_and_submit_js(kind: str, value: str) -> str:
    encoded = json.dumps(value)
    return f"""
(() => {{
  const visible = (el) => {{
    if (!el) return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }};
  const setVal = (el, val) => {{
    el.focus();
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (proto && proto.set) proto.set.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
  }};
  const inputs = Array.from(document.querySelectorAll('input')).filter(visible);
  let target = null;
  if ({json.dumps(kind)} === 'email') {{
    target = inputs.find(i => i.type === 'email' || /email|username/i.test(i.name || '') || /email/i.test(i.autocomplete || '') || i.type === 'text');
  }} else if ({json.dumps(kind)} === 'password') {{
    target = inputs.find(i => i.type === 'password');
  }} else if ({json.dumps(kind)} === 'otp') {{
    target = inputs.find(i => i.autocomplete === 'one-time-code' || /code|otp|totp|mfa/i.test(i.name || '') || i.inputMode === 'numeric' || i.type === 'text');
  }}
  if (!target) return false;
  setVal(target, {encoded});
  const form = target.closest('form');
  const btns = Array.from((form || document).querySelectorAll('button, input[type="submit"]')).filter(visible);
  const submit = btns.find(b => b.type === 'submit' || /continue|log in|sign in|verify|next|submit|继续|登录|验证/i.test((b.innerText || b.value || '').trim()));
  if (submit) submit.click();
  else if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
  return true;
}})()
"""


_FOCUS_OTP_JS = r"""
(() => {
  const visible = (el) => {
    if (!el) return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const inputs = Array.from(document.querySelectorAll('input')).filter(visible);
  const otpInputs = inputs.filter(i =>
    i.autocomplete === 'one-time-code'
    || /code|otp|totp|mfa|token/i.test(i.name || '')
    || /code|otp|totp/i.test(i.id || '')
    || i.inputMode === 'numeric'
    || (i.maxLength === 1 && i.type !== 'password')
  );
  const target = otpInputs[0] || inputs.find(i => i.type === 'text' || i.type === 'tel');
  if (!target) return false;
  const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
  for (const inp of (otpInputs.length > 1 ? otpInputs : [target])) {
    if (proto && proto.set) proto.set.call(inp, '');
    else inp.value = '';
    inp.dispatchEvent(new Event('input', { bubbles: true }));
  }
  target.focus();
  target.select?.();
  return true;
})()
"""


_CLICK_SUBMIT_JS = r"""
(() => {
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const btns = Array.from(document.querySelectorAll('button, input[type="submit"], [role="button"]')).filter(visible);
  const ignore = /resend|another|back|cancel|google|apple|microsoft|phone|passkey|重新发送|返回|取消/i;
  const match = btns.find(b => {
    const txt = (b.innerText || b.value || '').trim();
    if (ignore.test(txt)) return false;
    return b.type === 'submit' || /^(continue|verify|next|submit|log in|sign in|继续|验证|下一步|确认|登录)$/i.test(txt);
  }) || btns.find(b => {
    const txt = (b.innerText || b.value || '').trim();
    return !ignore.test(txt) && /continue|verify|submit|next|继续|验证/i.test(txt);
  });
  if (match) {
    match.focus();
    match.click();
    return (match.innerText || match.value || 'clicked').trim();
  }
  return '';
})()
"""


_CLICK_CONSENT_JS = r"""
(() => {
  const visible = (el) => {
    if (!el) return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const btns = Array.from(document.querySelectorAll('button, input[type="submit"]')).filter(visible);
  const match = btns.find(b => /allow|authorize|continue|accept|confirm|同意|允许|授权|继续/i.test((b.innerText || b.value || '').trim()));
  if (match) { match.click(); return true; }
  return false;
})()
"""


async def _wait_cdp_ws_url(debug_port: int, timeout_s: float = 15.0) -> str:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(trust_env=False, timeout=3.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"http://127.0.0.1:{debug_port}/json/list")
                if resp.status_code == 200:
                    pages = resp.json()
                    for page in pages:
                        if page.get("type") == "page" and page.get("webSocketDebuggerUrl"):
                            return str(page["webSocketDebuggerUrl"])
            except Exception:
                pass
            await asyncio.sleep(0.25)
    raise AutoLoginError("浏览器 DevTools 调试端口启动超时")


async def _drive_cdp_login(
    auth_url: str,
    email: str,
    password: str,
    totp_secret: str | None,
    callback_future: asyncio.Future[str],
    *,
    mail_code_url: str | None = None,
    proxy: httpx.Proxy | None = None,
    headed: bool = True,
    timeout_s: float = 120.0,
    browser_path: str | None = None,
    on_status: Callable[[str], None] | None = None,
) -> str:
    binary = find_chromium_binary(browser_path)
    if not binary:
        raise AutoLoginError("未找到本机 Chrome / Edge / Chromium 浏览器，无法自动登录")

    debug_port = _free_port()
    user_data_dir = tempfile.mkdtemp(prefix="anx-oauth-login-")
    bridge: LocalProxyBridge | None = None
    args = [
        binary,
        f"--remote-debugging-port={debug_port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={user_data_dir}",
        "--no-sandbox",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-popup-blocking",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "about:blank",
    ]
    if not headed:
        args.insert(1, "--headless=new")
    if proxy is not None:
        # Route 100% of external browser traffic & DNS through the local authenticated
        # bridge to the assigned Oxylabs proxy; only loopback OAuth callback bypasses it.
        bridge = LocalProxyBridge(proxy)
        await bridge.start()
        args.insert(1, f"--proxy-server={bridge.local_url}")
        args.insert(2, "--proxy-bypass-list=127.0.0.1;localhost")
        args.insert(3, "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1")

    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp: CDPClient | None = None
    try:
        ws_url = await _wait_cdp_ws_url(debug_port)
        cdp = CDPClient(ws_url, proxy_auth=None)
        await cdp.connect()
        if on_status:
            exit_hint = f"（已锁定出口 {proxy.url.host}:{proxy.url.port}）" if proxy is not None else "（直连）"
            on_status(f"打开 OAuth 授权页{exit_hint}")
        await cdp.navigate(auth_url)

        email_submitted = False
        password_submitted = False
        login_started_wall = time.time()
        last_otp_code: str | None = None
        otp_attempts = 0
        otp_submitted_at = 0.0
        email_otp_attempts = 0
        email_otp_used: set[str] = set()
        email_otp_submitted_at = 0.0
        last_consent_at = 0.0
        deadline = time.monotonic() + timeout_s

        while not callback_future.done():
            if time.monotonic() > deadline:
                raise AutoLoginError("自动登录超时，未收到 OAuth 回调")
            try:
                state = await cdp.evaluate(_INSPECT_JS)
            except Exception:
                await asyncio.sleep(0.5)
                continue
            if not isinstance(state, dict):
                await asyncio.sleep(0.5)
                continue

            snippet_lower = str(state.get("textSnippet") or "").lower()
            alerts = state.get("alerts") or []
            alerts_lower = "; ".join(str(a) for a in alerts).lower()
            if "too many attempts" in snippet_lower or "too many tries" in snippet_lower or "too many attempts" in alerts_lower:
                raise AutoLoginError("OpenAI 触发频率限制（Too many attempts），请等待几分钟后重试")

            if not headed and any(
                marker in snippet_lower
                for marker in (
                    "performing security verification",
                    "verify you are human",
                    "just a moment",
                    "checking your browser",
                )
            ):
                raise AutoLoginError("登录页触发人机安全验证（Cloudflare），请使用可视浏览器窗口手动完成验证")

            if state.get("hasEmail") and not email_submitted:
                if on_status:
                    on_status(f"自动填入账号 {email}")
                if await cdp.evaluate(_fill_and_submit_js("email", email)):
                    await asyncio.sleep(0.3)
                    await cdp.evaluate(_CLICK_SUBMIT_JS)
                    email_submitted = True
                    await asyncio.sleep(1.5)
                    continue

            if state.get("hasPassword") and not password_submitted:
                if on_status:
                    on_status("自动填入密码")
                if await cdp.evaluate(_fill_and_submit_js("password", password)):
                    await asyncio.sleep(0.3)
                    await cdp.evaluate(_CLICK_SUBMIT_JS)
                    password_submitted = True
                    await asyncio.sleep(1.5)
                    continue

            if state.get("hasOtp"):
                is_email_otp = any(
                    marker in snippet_lower
                    for marker in (
                        "check your inbox",
                        "sent to ",
                        "emailed",
                        "email code",
                        "查收邮件",
                        "发送到邮箱",
                        "验证您的邮箱",
                    )
                )
                if is_email_otp:
                    if not mail_code_url:
                        raise AutoLoginError("登录页要求邮箱验证码（Check your inbox），但未配置接码地址")
                    if email_otp_attempts >= 2:
                        raise AutoLoginError("邮箱验证码连续 2 次未通过，请检查接码地址是否返回最新邮件")
                    if email_otp_attempts == 0 or (time.monotonic() - email_otp_submitted_at >= 10.0):
                        if on_status:
                            on_status("检测到邮箱验证码，正在从接码地址拉取…")
                        mail_code = await poll_mail_code(
                            mail_code_url,
                            not_before=login_started_wall,
                            exclude_codes=email_otp_used,
                            timeout_s=min(45.0, max(10.0, deadline - time.monotonic())),
                            on_status=on_status,
                        )
                        if on_status:
                            on_status(f"已获取邮箱验证码，自动填入并点击继续（第 {email_otp_attempts + 1} 次）")
                        focused = await cdp.evaluate(_FOCUS_OTP_JS)
                        if focused:
                            await cdp.call("Input.insertText", {"text": mail_code})
                            await asyncio.sleep(0.35)
                            clicked = await cdp.evaluate(_CLICK_SUBMIT_JS)
                            if not clicked:
                                await cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                                await cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                            email_otp_used.add(mail_code)
                            email_otp_attempts += 1
                            email_otp_submitted_at = time.monotonic()
                            await asyncio.sleep(2.5)
                            continue
                else:
                    if not totp_secret:
                        raise AutoLoginError("账号触发 2FA 验证，但未配置 2FA Key")
                    if otp_attempts >= 2:
                        raise AutoLoginError("2FA 验证码连续 2 次未通过，请核对 2FA Key 是否与该账号绑定一致")
                    if otp_attempts == 0 or (time.monotonic() - otp_submitted_at >= 10.0):
                        code, remaining = generate_totp(totp_secret)
                        if remaining < 5.0 or code == last_otp_code:
                            wait_s = max(0.5, remaining + 0.8)
                            if on_status:
                                on_status(f"等待下一个 2FA 时间窗口 ({wait_s:.0f}s)")
                            await asyncio.sleep(wait_s)
                            code, _ = generate_totp(totp_secret)
                        if on_status:
                            on_status(f"自动填入 2FA 验证码并点击继续（第 {otp_attempts + 1} 次）")
                        focused = await cdp.evaluate(_FOCUS_OTP_JS)
                        if focused:
                            await cdp.call("Input.insertText", {"text": code})
                            await asyncio.sleep(0.35)
                            clicked = await cdp.evaluate(_CLICK_SUBMIT_JS)
                            if not clicked:
                                await cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                                await cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                            last_otp_code = code
                            otp_attempts += 1
                            otp_submitted_at = time.monotonic()
                            await asyncio.sleep(2.5)
                            continue

            if not state.get("hasEmail") and not state.get("hasPassword") and not state.get("hasOtp"):
                if time.monotonic() - last_consent_at > 3.0 and state.get("buttons"):
                    clicked = await cdp.evaluate(_CLICK_CONSENT_JS)
                    if clicked:
                        last_consent_at = time.monotonic()
                        await asyncio.sleep(1.5)
                        continue

            if alerts and (email_submitted or password_submitted):
                joined = "; ".join(str(a) for a in alerts)
                if any(word in joined.lower() for word in ("incorrect", "invalid", "wrong", "suspended", "blocked", "错误", "无效")):
                    raise AutoLoginError(f"登录页返回错误: {joined}")

            await asyncio.sleep(0.7)

        return await callback_future
    finally:
        if cdp is not None:
            await cdp.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if bridge is not None:
            await bridge.close()
        shutil.rmtree(user_data_dir, ignore_errors=True)


async def auto_login_oauth(
    email: str,
    password: str,
    totp_secret: str | None = None,
    *,
    mail_code_url: str | None = None,
    provider: str = "codex",
    proxy: httpx.Proxy | None = None,
    headed: bool = True,
    timeout_s: float = 120.0,
    browser_path: str | None = None,
    callback_ports: tuple[int, ...] | None = None,
    on_status: Callable[[str], None] | None = None,
    cdp_driver: Callable[..., Any] | None = None,
    token_client: httpx.AsyncClient | None = None,
) -> OAuthTokens:
    """Run full internal OAuth PKCE login with email, password, 2FA TOTP, mail-code URL and proxy."""
    if not email.strip() or not password:
        raise AutoLoginError("自动登录需要提供邮箱和密码")
    cfg = PROVIDER_OAUTH.get(provider, PROVIDER_OAUTH["codex"])
    ports = callback_ports if callback_ports is not None else tuple(cfg["callback_ports"])
    callback_path = str(cfg["callback_path"])
    verifier, challenge, state = generate_pkce()
    server = OAuthCallbackServer(state, ports=ports, callback_path=callback_path)
    await server.start()
    try:
        auth_url = build_auth_url(server.redirect_uri, challenge, state, provider=provider)
        driver = cdp_driver or _drive_cdp_login
        driver_kwargs: dict[str, Any] = dict(
            proxy=proxy,
            headed=headed,
            timeout_s=timeout_s,
            browser_path=browser_path,
            on_status=on_status,
        )
        if cdp_driver is None:
            driver_kwargs["mail_code_url"] = mail_code_url
        code = await driver(
            auth_url,
            email,
            password,
            totp_secret,
            server.future,
            **driver_kwargs,
        )
        if on_status:
            on_status("收到 OAuth 回调，正在交换 Token")
        tokens = await exchange_code(
            code,
            server.redirect_uri,
            verifier,
            provider=provider,
            proxy=proxy,
            client=token_client,
        )
        return tokens
    finally:
        await server.close()
