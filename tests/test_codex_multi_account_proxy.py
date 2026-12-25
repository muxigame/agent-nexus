import base64
import json
import time
from argparse import Namespace

import httpx
import pytest

from agent_nexus.agents.api import auto_login, codex_auth, local_proxy, proxy_cli


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def store(tmp_path):
    return local_proxy.Store(tmp_path / "proxy_state")


def test_totp_generation_and_uri_parsing():
    # RFC 6238 SHA-1 test vector ("12345678901234567890")
    import base64
    vector = base64.b32encode(b"12345678901234567890").decode("ascii")
    code, remaining = codex_auth.generate_totp(vector, for_time=59, digits=8)
    assert code == "94287082"
    assert 0 < remaining <= 30

    spaced = " ".join(vector[i:i + 4].lower() for i in range(0, len(vector), 4))
    uri = f"otpauth://totp/OpenAI:alice@example.com?secret={spaced}&issuer=OpenAI"
    assert codex_auth.parse_totp_secret(uri) == vector
    code6, _ = codex_auth.generate_totp(uri, for_time=59, digits=6)
    assert code6 == "287082"

    with pytest.raises(ValueError):
        codex_auth.parse_totp_secret("not-valid-base32!!!")


def test_jwt_identity_and_codex_auth_json_sync(tmp_path):
    exp = int(time.time()) + 3600
    access = _make_jwt({
        "email": "alice@example.com",
        "exp": exp,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct_12345",
            "chatgpt_plan_type": "plus",
        },
    })
    identity = codex_auth.extract_token_identity(access)
    assert identity.email == "alice@example.com"
    assert identity.chatgpt_account_id == "acct_12345"
    assert identity.plan_type == "plus"
    assert identity.expires_at == float(exp)

    tokens = codex_auth.OAuthTokens(
        access_token=access,
        refresh_token="rt_fixture",
        id_token=access,
        email=identity.email,
        chatgpt_account_id=identity.chatgpt_account_id,
        plan_type=identity.plan_type,
        expires_at=identity.expires_at,
    )
    codex_home = tmp_path / "profile-alice"
    codex_auth.write_codex_auth_json(codex_home, tokens)
    loaded = codex_auth.read_codex_auth_json(codex_home)
    assert loaded is not None
    assert loaded.access_token == access
    assert loaded.refresh_token == "rt_fixture"
    assert loaded.chatgpt_account_id == "acct_12345"


def test_oxylabs_pool_load_balancing_dedicated_and_sticky(store):
    # Dedicated ISP port range distributes ports across accounts
    isp = local_proxy.OxylabsConfig(
        mode="dedicated_isp",
        host="disp.oxylabs.io",
        username="oxy_user",
        password="oxy_pass",
        port_start=8001,
        port_end=8003,
        scheme="https",
    )
    store.set_oxylabs(isp)
    loaded_isp = store.get_oxylabs()
    a1 = local_proxy.Account("acc1", auth_mode="oauth")
    a2 = local_proxy.Account("acc2", auth_mode="oauth")
    a3 = local_proxy.Account("acc3", auth_mode="oauth")
    a4 = local_proxy.Account("acc4", auth_mode="oauth")
    assert str(a1.proxy(loaded_isp, 0).url) == "https://disp.oxylabs.io:8001"
    assert str(a2.proxy(loaded_isp, 1).url) == "https://disp.oxylabs.io:8002"
    assert str(a3.proxy(loaded_isp, 2).url) == "https://disp.oxylabs.io:8003"
    assert str(a4.proxy(loaded_isp, 3).url) == "https://disp.oxylabs.io:8001"

    # Residential sticky generates isolated sticky session username per account
    res = local_proxy.OxylabsConfig(
        mode="residential_sticky",
        host="pr.oxylabs.io",
        port=7777,
        username="myacct",
        password="secret",
        country="us",
        session_minutes=30,
        scheme="http",
    )
    store.set_oxylabs(res)
    p1 = a1.proxy(store.get_oxylabs(), 0)
    p2 = a2.proxy(store.get_oxylabs(), 1)
    assert str(p1.url) == "http://pr.oxylabs.io:7777"
    assert p1.auth[0].startswith("customer-myacct-cc-us-sessid-")
    assert p1.auth[0].endswith("-sesstime-30")
    assert p1.auth[0] != p2.auth[0]


@pytest.mark.asyncio
async def test_auto_login_oauth_callback_and_token_exchange(store):
    exp = int(time.time()) + 3600
    access_jwt = _make_jwt({
        "email": "bob@example.com",
        "exp": exp,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct_bob",
            "chatgpt_plan_type": "team",
        },
    })

    async def fake_cdp_driver(auth_url, email, password, totp_secret, callback_future, **_kwargs):
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(auth_url)
        qs = parse_qs(parsed.query)
        redirect_uri = qs["redirect_uri"][0]
        state = qs["state"][0]
        assert email == "bob@example.com"
        assert password == "pw123"
        assert totp_secret == "JBSWY3DPEHPK3PXP"
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(f"{redirect_uri}?code=auth_code_xyz&state={state}")
            assert resp.status_code == 200
        return await callback_future

    async def token_transport(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == codex_auth.TOKEN_ENDPOINT
        return httpx.Response(200, json={
            "access_token": access_jwt,
            "refresh_token": "rt_bob_1",
            "id_token": access_jwt,
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(token_transport)) as token_client:
        tokens = await auto_login.auto_login_oauth(
            "bob@example.com",
            "pw123",
            "JBSWY3DPEHPK3PXP",
            callback_ports=(0,),
            cdp_driver=fake_cdp_driver,
            token_client=token_client,
        )

    assert tokens.email == "bob@example.com"
    assert tokens.chatgpt_account_id == "acct_bob"
    assert tokens.plan_type == "team"

    store.put(local_proxy.Account("bob", auth_mode="oauth", email="bob@example.com", password="pw123", totp_secret="JBSWY3DPEHPK3PXP"))
    updated = store.update_tokens("bob", tokens)
    assert updated.is_ready()
    assert (store.profile_home("bob") / "auth.json").is_file()


@pytest.mark.asyncio
async def test_oauth_unified_proxy_chat_translation_auto_refresh_and_failover(store):
    expired = time.time() - 60
    fresh_exp = time.time() + 3600
    store.put(local_proxy.Account(
        "acc-a",
        auth_mode="oauth",
        email="a@example.com",
        access_token="expired_tok_a",
        refresh_token="rt_a",
        token_expires_at=expired,
        chatgpt_account_id="acct_a",
        quota_primary_used=10.0,
    ))
    store.put(local_proxy.Account(
        "acc-b",
        auth_mode="oauth",
        email="b@example.com",
        access_token="valid_tok_b",
        refresh_token="rt_b",
        token_expires_at=fresh_exp,
        chatgpt_account_id="acct_b",
        quota_primary_used=20.0,
    ))
    token = store.rotate_token()
    refreshed = []
    seen_accounts = []

    async def fake_refresh(refresh_token, *, current_id_token=None, proxy=None):
        refreshed.append(refresh_token)
        return codex_auth.OAuthTokens(
            access_token="fresh_tok_a",
            refresh_token="rt_a_2",
            id_token=current_id_token,
            chatgpt_account_id="acct_a",
            expires_at=fresh_exp,
        )

    def client_for(account, oxylabs=None, slot_index=0):
        async def send(request: httpx.Request) -> httpx.Response:
            seen_accounts.append((account.name, request.headers["authorization"], request.headers.get("chatgpt-account-id")))
            assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
            body = json.loads(request.content)
            assert body["stream"] is True
            assert body["store"] is False
            if account.name == "acc-a":
                # Simulate 429 on first account -> should failover to acc-b!
                return httpx.Response(429, text="rate limited", headers={"retry-after": "30"})
            sse = (
                b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Hello "}\n\n'
                b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"world"}\n\n'
                b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_1","model":"gpt-5.3-codex","output":[{"type":"message","content":[{"type":"output_text","text":"Hello world"}]}],"usage":{"input_tokens":5,"output_tokens":2}}}\n\n'
            )
            return httpx.Response(200, stream=ByteStream(sse), headers={"content-type": "text/event-stream"})

        return httpx.AsyncClient(transport=httpx.MockTransport(send))

    app = local_proxy.build_app(store, 8410, client_for=client_for, failover=True, refresh_fn=fake_refresh)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8410") as client:
        # /v1/models returns merged Codex catalog
        models = await client.get("/v1/models", headers=headers)
        assert models.status_code == 200
        assert any(m["id"] == "gpt-5.3-codex" for m in models.json()["data"])

        # Non-streaming /v1/chat/completions triggers refresh on acc-a, hits 429, fails over to acc-b, translates JSON
        resp = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "gpt-5.3-codex", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["object"] == "chat.completion"
        assert data["choices"][0]["message"]["content"] == "Hello world"
        assert data["usage"]["total_tokens"] == 7
        assert refreshed == ["rt_a"]
        assert [a[0] for a in seen_accounts] == ["acc-a", "acc-b"]

        # Streaming /v1/chat/completions skips cooled-down acc-a and streams chat.completion.chunk from acc-b
        stream_resp = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "gpt-5.3-codex", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert stream_resp.status_code == 200
        assert "chat.completion.chunk" in stream_resp.text
        assert "Hello " in stream_resp.text
        assert "[DONE]" in stream_resp.text

        # Admin status endpoint works
        status = await client.get("/admin/status", headers=headers)
        assert status.status_code == 200
        assert len(status.json()["accounts"]) == 2


def test_cli_batch_import_oxylabs_and_totp(tmp_path, capsys):
    state_dir = tmp_path / "state"
    import_file = tmp_path / "accounts.txt"
    import_file.write_text(
        "alice@example.com:pass1:JBSWY3DPEHPK3PXP\n"
        "bob@example.com:pass2:GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ:8005\n",
        encoding="utf-8",
    )
    rc = proxy_cli.main(
        Namespace(proxy_cmd="account-import", state_dir=state_dir, file=str(import_file), auto_login=False, headed=False, timeout=60.0),
        tmp_path,
    )
    assert rc == 0
    assert "alice" in capsys.readouterr().out

    rc = proxy_cli.main(
        Namespace(
            proxy_cmd="oxylabs-set",
            state_dir=state_dir,
            mode="residential_sticky",
            host=None,
            port=None,
            port_start=None,
            port_end=None,
            country="us",
            session_minutes=30,
            scheme=None,
            username="oxyuser",
            password="oxypwd",
        ),
        tmp_path,
    )
    assert rc == 0
    assert "Oxylabs" in capsys.readouterr().out

    rc = proxy_cli.main(Namespace(proxy_cmd="totp", state_dir=state_dir, name="alice"), tmp_path)
    assert rc == 0
    totp_out = capsys.readouterr().out.strip()
    assert len(totp_out.split()[0]) == 6

    rc = proxy_cli.main(Namespace(proxy_cmd="status", state_dir=state_dir), tmp_path)
    assert rc == 0
    status_out = capsys.readouterr().out
    assert "OXYLABS" in status_out
    assert "alice" in status_out
    assert "bob" in status_out


@pytest.mark.asyncio
async def test_claude_and_gemini_unified_proxy_routing_and_translation(store):
    store.put(local_proxy.Account("claude-1", key="sk-ant-fixture", auth_mode="api_key", provider="claude"))
    store.put(local_proxy.Account("gemini-1", key="AIza-fixture", auth_mode="api_key", provider="gemini"))
    token = store.rotate_token()
    seen = []

    def client_for(account, oxylabs=None, slot_index=0):
        async def send(request: httpx.Request) -> httpx.Response:
            seen.append((account.provider, str(request.url)))
            if account.provider == "claude":
                assert request.headers["x-api-key"] == "sk-ant-fixture"
                return httpx.Response(200, json={
                    "id": "msg_1",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "Hello from Claude"}],
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                })
            assert request.headers["x-goog-api-key"] == "AIza-fixture"
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "Hello from Gemini"}]}}],
                "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3},
            })

        return httpx.AsyncClient(transport=httpx.MockTransport(send))

    app = local_proxy.build_app(store, 8410, client_for=client_for, failover=True)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8410") as client:
        models = await client.get("/v1/models", headers=headers)
        ids = {m["id"] for m in models.json()["data"]}
        assert "claude-sonnet-4-6" in ids
        assert "gemini-2.5-flash" in ids

        r_claude = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "claude-sonnet-4-6", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_claude.status_code == 200
        assert r_claude.json()["choices"][0]["message"]["content"] == "Hello from Claude"

        r_gemini = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "gemini-2.5-flash", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_gemini.status_code == 200
        assert r_gemini.json()["choices"][0]["message"]["content"] == "Hello from Gemini"

    assert [s[0] for s in seen] == ["claude", "gemini"]


@pytest.mark.asyncio
async def test_proxy_ops_and_agent_hub_registration(tmp_path):
    from agent_nexus.agents import hub
    from agent_nexus.agents.api import proxy_ops

    for op in proxy_ops.OPS:
        assert op in hub.OPS

    ops = proxy_ops.ProxyOps(tmp_path)
    handlers = ops.handlers()
    assert set(handlers) == set(proxy_ops.OPS)

    res = await handlers["model_proxy_account_save"]({
        "name": "gem-1",
        "provider": "gemini",
        "auth_mode": "oauth",
        "email": "g@example.com",
        "password": "pw",
        "totp_secret": "JBSWY3DPEHPK3PXP",
    })
    assert res["ok"] is True
    assert res["accounts"][0]["provider"] == "gemini"
    assert res["accounts"][0]["has_2fa"] is True

    totp_res = await handlers["model_proxy_totp"]({"name": "gem-1"})
    assert totp_res["ok"] is True
    assert len(totp_res["code"]) == 6

    tok_res = await handlers["model_proxy_token_rotate"]({})
    assert tok_res["token"].startswith("anx-")

    custom_res = await handlers["model_proxy_token_rotate"]({"token": "my-custom-node-token"})
    assert custom_res["ok"] is True
    assert custom_res["token"] == "my-custom-node-token"
    assert ops._get_store().authorized("Bearer my-custom-node-token")


@pytest.mark.asyncio
async def test_proxy_auto_syncs_to_api_agents_and_windows_service_sid_check(tmp_path, monkeypatch):
    from agent_nexus import accounts, winsession, workspace_storage
    from agent_nexus.agents.api import proxy_ops, service as api_service

    api_agents = api_service.ApiAgents(tmp_path)
    ops = proxy_ops.ProxyOps(tmp_path, api_agents=api_agents)
    ops._sync_api_provider(token="my-custom-node-token", enabled=True)
    providers = api_agents.config.providers()
    synced = next((p for p in providers if p["id"] == "model-proxy"), None)
    assert synced is not None
    assert synced["label"] == "合并反代节点"
    assert synced["enabled"] is True
    assert api_agents.keys.status("model-proxy", {}, origin=proxy_ops.origin_of(synced["base_url"]))["set"] is True

    # Verify Windows service mode _account() validates TokenUser SID + LUID via session_logon_scope
    fake_acc = accounts.Account("alice", 2, 0, str(tmp_path), "cmd.exe", (), session=2, principal="HOST\\alice")
    monkeypatch.setattr(accounts, "switching_supported", lambda: True)
    monkeypatch.setattr(accounts, "effective", lambda root, purpose: fake_acc)
    monkeypatch.setattr(winsession, "session_logon_scope", lambda session: ("S-1-5-21-1001", session, 11, 22))
    identity, eff = workspace_storage._account(tmp_path)
    assert eff is fake_acc
    assert identity[3] == "S-1-5-21-1001"
    assert identity[4:] == (11, 22)

    # Fails closed if session_logon_scope cannot prove SID
    monkeypatch.setattr(winsession, "session_logon_scope", lambda session: None)
    with pytest.raises(workspace_storage.StorageError):
        workspace_storage._account(tmp_path)


@pytest.mark.asyncio
async def test_local_proxy_bridge_injects_oxylabs_auth_and_fails_closed():
    import asyncio

    received_headers = []

    async def fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        raw = await reader.readuntil(b"\r\n\r\n")
        received_headers.append(raw.decode("latin-1"))
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        data = await reader.read(64)
        writer.write(b"ECHO:" + data)
        await writer.drain()
        writer.close()

    up_srv = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
    up_port = up_srv.sockets[0].getsockname()[1]
    bridge = auto_login.LocalProxyBridge(
        httpx.Proxy(f"http://127.0.0.1:{up_port}", auth=("customer-oxy-sessid-abc", "secret123"))
    )
    await bridge.start()
    try:
        r, w = await asyncio.open_connection("127.0.0.1", bridge.port)
        w.write(b"CONNECT auth.openai.com:443 HTTP/1.1\r\nHost: auth.openai.com:443\r\n\r\n")
        await w.drain()
        resp = await r.readuntil(b"\r\n\r\n")
        assert b"200 Connection Established" in resp
        w.write(b"PING")
        await w.drain()
        echoed = await r.read(64)
        assert echoed == b"ECHO:PING"
        w.close()
    finally:
        await bridge.close()
        up_srv.close()
        await up_srv.wait_closed()

    expected_auth = base64.b64encode(b"customer-oxy-sessid-abc:secret123").decode("ascii")
    assert received_headers and f"Proxy-Authorization: Basic {expected_auth}" in received_headers[0]


def test_mail_code_universal_parser_and_4field_import():
    # Exact API format observed from /api/plus/v4/getcode
    code, ts, fp = auto_login.extract_mail_code(
        '{"code":"691075","message_id":"7677697","received_at":"2026-12-25T09:56:16+00:00","success":true}',
        content_type="application/json",
    )
    assert code == "691075"
    assert ts is not None
    assert fp == "7677697"

    # Nested JSON
    code2, _, _ = auto_login.extract_mail_code('{"data":{"result":{"otp": "482910"}}}')
    assert code2 == "482910"

    # HTML / plain text fallback — must ignore CSS hex colors inside <style>
    code3, _, _ = auto_login.extract_mail_code(
        "<html><head><style>body{color:#000000;background:#123456;}</style></head>"
        "<body><p>Your temporary verification code is <b>905123</b></p></body></html>",
        content_type="text/html",
    )
    assert code3 == "905123"
    assert auto_login.extract_mail_code(
        "<html><head><style>body{color:#000000}</style></head><body>Welcome to ChatGPT!</body></html>",
        content_type="text/html",
    )[0] is None

    # 4-field ---- import format
    recs = proxy_cli._parse_import_records(
        "user-demo@example.invalid----demo-pass-123----JBSWY3DPEHPK3PXP----https://mail.example.invalid/api/getcode?id=user-demo@example.invalid"
    )
    assert len(recs) == 1
    assert recs[0]["email"] == "user-demo@example.invalid"
    assert recs[0]["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert recs[0]["mail_code_url"] == "https://mail.example.invalid/api/getcode?id=user-demo@example.invalid"


def test_local_ip_pool_detection_and_round_robin(store):
    import ipaddress

    ip1 = str(ipaddress.IPv4Address(0x01020304))
    ip2 = str(ipaddress.IPv4Address(0x01020305))
    ip3 = str(ipaddress.IPv4Address(0x01020306))
    cgnat = str(ipaddress.IPv4Address(0x64400102))

    assert local_proxy._is_public_ip(ip1) is not None
    assert local_proxy._is_public_ip("192.168.1.10") is None
    assert local_proxy._is_public_ip("127.0.0.1") is None
    assert local_proxy._is_public_ip(cgnat) is None

    cfg = local_proxy.OxylabsConfig(
        mode="local_ip_pool",
        local_ips=f"{ip1}, {ip2}, {ip3}",
    )
    store.set_oxylabs(cfg)
    loaded = store.get_oxylabs()
    assert loaded.is_enabled() is True
    a1 = local_proxy.Account("acc1", auth_mode="oauth")
    a2 = local_proxy.Account("acc2", auth_mode="oauth")
    a3 = local_proxy.Account("acc3", auth_mode="oauth")
    a4 = local_proxy.Account("acc4", auth_mode="oauth")
    assert a1.local_address(loaded, 0) == ip1
    assert a2.local_address(loaded, 1) == ip2
    assert a3.local_address(loaded, 2) == ip3
    assert a4.local_address(loaded, 3) == ip1
    assert a1.public_summary(loaded, 0)["proxy_route"] == f"local-ip:{ip1}"





