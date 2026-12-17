"""Owner-managed model endpoints. Only the gateway sees the upstream credential.

This registry is separate from legacy api_config_put: no implicit migration,
and no device's local keys, endpoint overrides or environment are consulted.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ...connectors.registry import SecretStore
from . import config, protocols

# A joined device can configure a preset, not choose a gateway network target.
# A self-hosted endpoint needs an exact protocol/base pair in gateway.json.
PRESETS = (
    ("openai", "https://api.openai.com/v1"),
    ("openai", "https://api.deepseek.com/v1"),
    ("openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ("openai", "https://api.moonshot.cn/v1"),
    ("openai", "https://openrouter.ai/api/v1"),
    ("anthropic", "https://api.anthropic.com"),
    ("gemini", "https://generativelanguage.googleapis.com"),
)
MAX_REQUEST = 8 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
MAX_OUTPUT = 2 * 1024 * 1024
MAX_REGISTRY = 1024 * 1024
CHANGED = "网关模型已变更，请刷新后重试"


def error(message: str, code: str = "bad_request") -> dict:
    return {"error": message, "code": code}


def endpoints(extra: Any) -> tuple:
    if not isinstance(extra, list):
        raise ValueError
    pairs = list(PRESETS)
    for item in extra:
        if not isinstance(item, dict) or set(item) != {"protocol", "base_url"}:
            raise ValueError
        provider = config.normalize_provider({**item, "id": "custom"})
        url = provider["base_url"]
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or "\\" in url or "%" in url or \
                any(p in (".", "..") for p in parts.path.split("/")):
            raise ValueError
        pairs.append((provider["protocol"], url))
    return tuple(dict.fromkeys(pairs))


def _exposed(provider: dict) -> dict:
    # Positive field list, not a redacted copy of a secret-bearing record.
    view = {k: provider[k] for k in ("id", "label", "protocol", "base_url", "models", "enabled", "route", "revision")}
    return {**view, "key": {"set": bool(provider.get("credential"))}, "source": "gateway_model"}


class _Limited(httpx.AsyncByteStream):
    """Bound both SSE and whole-response providers; do not transparently inflate compressed data."""

    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        left = MAX_RESPONSE
        async for chunk in self.stream:
            left -= len(chunk)
            if left < 0:
                raise ValueError
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def _guard(response):
    if not 200 <= response.status_code < 300 or response.headers.get("content-encoding", "identity") != "identity":
        raise protocols.ApiError("上游服务商拒绝了请求", status=response.status_code)
    response.stream = _Limited(response.stream)


def _client():
    return httpx.AsyncClient(trust_env=False, follow_redirects=False, headers={"Accept-Encoding": "identity"},
                             timeout=httpx.Timeout(180, connect=15), event_hooks={"response": [_guard]})


def _failure(exc):
    status = getattr(exc, "status", 0)
    if status == 429:
        return {**error("网关模型请求过于频繁", "rate_limit"), "status": 429}
    if status in (401, 403):
        return error("服务商拒绝访问，请检查网关上的密钥", "auth")
    return error("网关调用模型失败，请检查服务商配置或稍后重试", "model_error")


class ModelGateway:
    def __init__(self, state_dir):
        self.vault = SecretStore(state_dir / "models" if state_dir else None)
        self.endpoints = PRESETS
        self.client = _client
        self.active = 0

    def _all(self):
        return self.vault.read("registry", "providers", strict=True)

    def _allowed(self, provider):
        return (provider["protocol"], provider["base_url"]) in self.endpoints

    def catalogue(self) -> list:
        """Run descriptors only. Never put credentials or even the upstream URL into a run."""
        return [{"id": p["route"], "label": p["label"], "models": p["models"], "protocol": p["protocol"],
                 "ready": bool(p.get("credential")), "revision": p["revision"]}
                for p in self._all().values() if p["enabled"] and self._allowed(p)]

    def _save(self, args, all_providers):
        if set(args) - {"op", "provider", "revision", "key"}:
            return error("请检查服务商字段")
        try:
            provider = config.normalize_provider(args.get("provider"))
        except (ValueError, TypeError):
            return error("服务商格式不正确，请检查地址、模型 ID 及密钥字段")
        if not self._allowed(provider) or provider.get("headers"):
            return error("网关只允许受信任的协议和完整 HTTPS 地址，不支持附加请求头", "not_allowed")
        pid = provider["id"]
        old = all_providers.get(pid, {})
        if old.get("revision") != args.get("revision"):
            return error(CHANGED, "conflict")
        if old and (old["base_url"], old["protocol"]) != (provider["base_url"], provider["protocol"]):
            return error("已有服务商不能切换地址或协议，请新增服务商", "not_allowed")
        if not old and len(all_providers) >= config.MAX_PROVIDERS:
            return error("网关服务商数量已达上限")
        key = args.get("key", old.get("credential"))
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key)
                                or "env:" in key.lower() or _contains(provider, key)):
            return error("请单独填写有效的网关密钥，不支持引用环境变量")
        provider.update(route=old.get("route") or "gw." + uuid4().hex, revision=uuid4().hex, credential=key)
        all_providers[pid] = provider
        if len(json.dumps(all_providers).encode()) > MAX_REGISTRY:
            return error("模型目录过大，请减少模型数量")
        # One atomic write for the provider, endpoint and key. No transient key/address mismatch.
        self.vault.write("registry", "providers", all_providers)
        return {"ok": True, "provider": _exposed(provider)}

    async def admin(self, args: dict, live) -> dict:
        if not live():
            return error("设备已离线或锁定", "locked")
        try:
            providers = self._all()
            op = args.get("op")
            if op == "list":
                return {"providers": [_exposed(p) for p in providers.values()],
                        "endpoints": [{"protocol": a, "base_url": b} for a, b in self.endpoints]}
            if op == "save":
                return self._save(args, providers)
            if op not in ("delete", "test", "models") or set(args) - {"op", "id", "revision", "model"}:
                return error("未知网关模型操作")
            pid = args.get("id")
            provider = providers.get(pid) if isinstance(pid, str) else None
            if not provider or provider["revision"] != args.get("revision"):
                return error(CHANGED, "conflict")
            if op == "delete":
                providers.pop(pid)
                self.vault.write("registry", "providers", providers)
                return {"ok": True}
        except (OSError, ValueError):
            return error("无法读写网关模型配置", "io_error")
        key = provider.get("credential")
        if not key or not provider["enabled"] or not self._allowed(provider):
            return error("请先启用受信任的服务商并填写网关密钥", "unavailable")
        started = time.monotonic()
        try:
            async with asyncio.timeout(30), self.client() as http:
                if op == "models":
                    models = await protocols.list_models(http, provider, key)
                    if not live() or _contains(models, key):
                        return error("无法读取模型列表")
                    return {"models": [m for m in models if config.MODEL_ID.fullmatch(m["id"])][:config.MAX_MODELS]}
                model = _model(provider, args.get("model"))
                if not model:
                    return error("请先添加并启用这个模型")
                reply = await protocols.stream_turn(http, provider, {**model, "thinking": False}, key, "",
                    [{"role": "user", "text": "Reply with the single word: pong"}], [], max_output=16)
                if not live() or not (reply.text or reply.thinking):
                    return error("未收到有效的模型回复")
                return {"ok": True, "latency_ms": round((time.monotonic() - started) * 1000)}
        except Exception as exc:  # Never expose request headers, provider error bodies or raw exception messages.
            return _failure(exc)

    def resolve(self, args: dict):
        if set(args) != {"route", "revision", "model", "system", "history", "tools"} or \
                not isinstance(args["system"], str) or not all(isinstance(args[k], list) and
                all(isinstance(m, dict) for m in args[k]) for k in ("history", "tools")):
            return None
        for provider in self._all().values():
            if (provider["route"] == args["route"] and provider["revision"] == args["revision"]
                    and provider["enabled"] and provider.get("credential") and self._allowed(provider)):
                model = _model(provider, args["model"])
                if model:
                    return provider, model
        return None

    async def stream(self, resolved, args: dict, live):
        """One model step, not a proxy. Parse upstream SSE here; only neutral events leave the gateway."""
        if self.active >= 16 or not live():
            yield _line(error("网关繁忙或设备不可用", "unavailable"))
            return
        provider, model = resolved
        key = provider["credential"]
        ready = asyncio.Event()
        partial = _Deltas(key, ready)
        self.active += 1

        async def run():
            async with self.client() as http:
                if not live():
                    raise ValueError
                return await protocols.stream_turn(http, provider, model, key, args["system"], args["history"],
                    args["tools"] if model.get("tools") else [], partial.append)

        task = asyncio.create_task(run())
        task.add_done_callback(lambda _: ready.set())
        try:
            async with asyncio.timeout(300):
                while True:
                    if not ready.is_set():
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(ready.wait(), 0.5)
                    if not live():
                        yield _line(error("设备已离线或锁定", "locked"))
                        return
                    ready.clear()
                    if task.done():
                        result = asdict(task.result())
                        if _contains(result, key) or len(json.dumps(result).encode()) > MAX_OUTPUT:
                            raise ValueError
                        for item in partial.take(final=True):
                            yield _line(item)
                        yield _line({"result": result})
                        return
                    for item in partial.take():
                        yield _line(item)
        except Exception as exc:
            yield _line(_failure(exc))
        finally:
            self.active -= 1
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _line(data):
    return (json.dumps(data, ensure_ascii=False) + "\n").encode()


def _contains(obj, key):
    return json.dumps(key)[1:-1] in json.dumps(obj)


def _model(provider, name):
    return next((m for m in provider["models"] if m["enabled"] and m["id"] == name), None)


class _Deltas:
    """Coalesce deltas under backpressure. Retain possible key prefixes split between SSE events."""
    def __init__(self, key, ready):
        self.key, self.ready = key, ready
        self.left = MAX_OUTPUT
        self.parts = {"text": [], "thinking": []}

    def append(self, kind, text):
        self.left -= len(text.encode())
        if self.left < 0:
            raise ValueError
        self.parts[kind].append(text)
        self.ready.set()

    def take(self, final=False):
        for kind in ("thinking", "text"):
            text = "".join(self.parts[kind])
            if not text:
                continue
            if self.key in text:
                raise ValueError
            stop = len(text)
            if not final:
                start = text.find(self.key[0], max(0, len(text) - len(self.key) + 1))
                while start != -1:
                    if self.key.startswith(text[start:]):
                        stop = start
                        break
                    start = text.find(self.key[0], start + 1)
            self.parts[kind] = [text[stop:]]
            if stop:
                yield {"delta": kind, "text": text[:stop]}
