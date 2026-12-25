import asyncio
import json

import httpx
import pytest
from starlette.requests import ClientDisconnect

from agent_nexus.agents.api import local_proxy, proxy_cli


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def store(tmp_path):
    return local_proxy.Store(tmp_path / "private")


def test_live_config_and_fixed_oxylabs_exit(store):
    store.put(local_proxy.Account("one", "fixture-one", 8001, "fixture-user", "fixture-password"))
    first = store.rotate_token()
    second = store.rotate_token()
    other_process = local_proxy.Store(store.directory)
    assert not other_process.authorized("Bearer " + first)
    assert other_process.authorized("Bearer " + second)
    account, = other_process.accounts()
    proxy = account.proxy()
    assert str(proxy.url) == "https://disp.oxylabs.io:8001"
    assert proxy.auth == ("fixture-user", "fixture-password")
    assert "fixture-password" not in repr(account)
    assert other_process.remove("one")
    assert store.accounts() == []


@pytest.mark.asyncio
async def test_proxy_streams_with_isolated_credentials_and_keeps_429(store):
    store.put(local_proxy.Account("one", "fixture-one", 8001, "fixture-user", "fixture-password"))
    store.put(local_proxy.Account("two", "fixture-two"))
    token = store.rotate_token()
    calls, streams = [], []

    def client_for(account):
        async def send(request):
            calls.append(account.name)
            assert request.headers["authorization"] == "Bearer " + account.key
            assert "openai-organization" not in request.headers
            assert request.url.host == "api.openai.com"
            assert request.url.query == b""
            if account.name == "two":
                return httpx.Response(429, text="private upstream detail", headers={"retry-after": "5"})
            assert json.loads(request.content)["store"] is False
            stream = ByteStream(b'data: {"type":"response.created"}\n\n', b"data: [DONE]\n\n")
            streams.append(stream)
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

        return httpx.AsyncClient(transport=httpx.MockTransport(send))

    app = local_proxy.build_app(store, 8410, client_for=client_for)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8410") as client:
        url = "/v1/responses"
        headers = {"Authorization": "Bearer " + token, "OpenAI-Organization": "untrusted"}
        body = {"model": "example", "stream": True, "input": "hello"}
        assert (await client.post(url, json=body)).status_code == 401
        assert (await client.post(url, json=body, headers={**headers, "Origin": "https://example.test"})).status_code == 403
        assert (await client.post(url, json={**body, "previous_response_id": "resp_1"}, headers=headers)).status_code == 400
        assert (await client.get("/v1/files", headers=headers)).status_code == 404
        result = await client.post(url + "?untrusted=true", json=body, headers=headers)
        assert result.status_code == 200
        assert result.content == b'data: {"type":"response.created"}\n\ndata: [DONE]\n\n'
        assert streams[0].closed
        result = await client.post(url, json=body, headers=headers)
        assert result.status_code == 429
        assert result.headers["retry-after"] == "5"
        assert "private upstream detail" not in result.text
        assert calls == ["one", "two"]


@pytest.mark.asyncio
async def test_busy_account_is_skipped_and_disconnected_stream_releases_it(store):
    store.put(local_proxy.Account("one", "fixture-one"))
    store.put(local_proxy.Account("two", "fixture-two"))
    token = store.rotate_token()
    opened = asyncio.Event()
    disconnect = asyncio.Event()
    calls = []
    clients = []

    def client_for(account):
        async def send(request):
            calls.append(account.name)
            return httpx.Response(200, stream=ByteStream(b"{}"), headers={"content-type": "application/json"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        clients.append(client)
        return client

    app = local_proxy.build_app(store, 8410, client_for=client_for)
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET", "path": "/v1/models",
             "headers": [(b"host", b"127.0.0.1:8410"), (b"authorization", f"Bearer {token}".encode())]}

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        if message["type"] == "http.response.start":
            opened.set()
            await disconnect.wait()
            raise OSError("client disconnected")

    first = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(opened.wait(), 5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8410") as client:
            headers = {"Authorization": "Bearer " + token}
            second = await client.get("/v1/models", headers=headers)
            assert second.status_code == 200
            assert calls == ["one", "two"]
    finally:
        disconnect.set()
        with pytest.raises(ClientDisconnect):
            await first
    assert all(client.is_closed for client in clients)


def test_profile_login_passes_api_key_by_stdin_and_isolates_home(store, tmp_path, monkeypatch):
    from argparse import Namespace
    from subprocess import CompletedProcess

    store.put(local_proxy.Account("one", "fixture-one"))
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-credential")
    monkeypatch.setattr(proxy_cli, "_codex", lambda *_: (None, {"path": "codex"}))
    invocations = []

    def run(argv, **kwargs):
        invocations.append((argv, kwargs))
        return CompletedProcess(argv, 0)

    monkeypatch.setattr(proxy_cli.subprocess, "run", run)
    monkeypatch.setattr(proxy_cli, "protect", lambda path: None)
    args = Namespace(proxy_cmd="profile-login", name="one", method="api-key")
    assert proxy_cli._profile(args, tmp_path, store) == 0
    (argv, kwargs), = invocations
    assert argv == ["codex", "login", "--with-api-key"]
    assert kwargs["input"] == b"fixture-one\n"
    assert "OPENAI_API_KEY" not in kwargs["env"]
    assert kwargs["env"]["CODEX_HOME"] == str(store.directory / "profiles" / "profile-one")
