"""Port mapping verification with an innocuous loopback application only."""
from __future__ import annotations

import asyncio
import contextlib
import types

import pytest

from agent_nexus import port_mapping as ports
from agent_nexus.remote_hub import Path, RemoteHub

pytestmark = pytest.mark.asyncio


async def eventually(predicate):
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(.02)
    assert predicate()


@pytest.fixture
async def mesh():
    contexts = {"client": ("g1", "client"), "target": ("g2", "target")}
    connections = []
    target = ports.PortMaps(lambda: contexts["target"], None, lambda: (41001,))
    hub = RemoteHub(None, ports=target)

    async def app(reader, writer):
        connections.append(writer)
        try:
            length = await reader.readexactly(1)
            if length == b"!":  # Wait for a genuine TCP half-close before replying.
                payload = await reader.read()
                writer.write(b"after-eof:" + payload)
                await writer.drain()
            else:
                writer.write(b"reply:" + await reader.readexactly(length[0]))
                await writer.drain()
                await reader.read()
        finally:
            writer.close()

    app_server = await asyncio.start_server(app, ports.HOST, 0)
    app_port = app_server.sockets[0].getsockname()[1]
    await hub.start()

    def dial(caller, secure=True):
        async def open_(peer, context):
            assert (peer, context) == ("target", contexts["client"])
            result = await hub.issue({"service": "ports", "from": caller})
            if "ticket" not in result:
                raise ports.PortError("not authorized")
            return await Path(hub.port, resume=secure).open("ports", result["ticket"])
        return open_

    client = ports.PortMaps(lambda: contexts["client"], dial("client"))
    watchers = [asyncio.create_task(worker.watch()) for worker in (target, client)]
    yield target, client, app_port, connections, contexts, dial, hub
    client.clear()
    target.clear()
    for watcher in watchers:
        watcher.cancel()
    await asyncio.gather(*watchers, return_exceptions=True)
    app_server.close()
    await app_server.wait_closed()
    for writer in connections:
        writer.close()
    await hub.close()
    await asyncio.sleep(.05)


async def test_loopback_only_and_half_close(mesh):
    target, client, app_port, connections, *_ = mesh
    target.grant("client", app_port, "g2")
    value = await client.create("target", app_port, 0, "g1")
    mapping = client.mappings[value["id"]]
    assert [s.getsockname()[0] for s in mapping.server.sockets] == [ports.HOST]
    assert connections == []  # creating a lease never touches the target service
    reader, writer = await asyncio.open_connection(ports.HOST, value["local_port"])
    try:
        writer.write(b"!hello")
        await writer.drain()
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 3) == b"after-eof:hello"
        assert len(connections) == 1
        await eventually(lambda: client.view()["mappings"][0]["connections"] == 0)
    finally:
        writer.close()
        await writer.wait_closed()


async def test_granted_peer_exact_port_and_secure_only(mesh):
    target, client, app_port, connections, contexts, dial, legacy = mesh
    target.grant("client", app_port, "g2")
    denial = ports.PortMaps(lambda: contexts["client"], dial("unknown"))
    with pytest.raises(ports.PortError):
        await denial.create("target", app_port, 0, "g1")
    with pytest.raises(ports.PortError):
        await client.create("target", app_port + (1 if app_port < 65535 else -1), 0, "g1")
    plain = ports.PortMaps(lambda: contexts["client"], dial("client", secure=False))
    with pytest.raises((OSError, asyncio.IncompleteReadError)):
        await plain.create("target", app_port, 0, "g1")
    with pytest.raises(ports.PortError):
        target.grant("client", 41001, "g2")
    for bad in (True, "80", -1, 0, 65536, 80.2):
        with pytest.raises(ports.PortError):
            target.grant("client", bad, "g2")
    assert "ticket" not in await RemoteHub(None).issue({"service": "ports", "from": "client"})
    assert "ticket" not in await legacy.issue({"service": "terminal-no", "from": "client"})
    assert not client.view()["mappings"]
    assert not connections


@pytest.mark.parametrize("end", ["stop", "revoke", "gateway", "target_gateway", "expiry"])
async def test_bridge_and_listener_are_torn_down(mesh, end):
    target, client, app_port, connections, contexts, *_ = mesh
    grant = target.grant("client", app_port, "g2")
    mapping = await client.create("target", app_port, 0, "g1")
    reader, writer = await asyncio.open_connection(ports.HOST, mapping["local_port"])
    try:
        writer.write(b"\x05hello")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(11), 3) == b"reply:hello"
        if end == "stop":
            client.stop(mapping["id"])
        elif end == "revoke":
            target.revoke(grant["id"])
        elif end == "gateway":
            contexts["client"] = ("different", "client")
        elif end == "target_gateway":
            contexts["target"] = None
        else:
            target.grants[grant["id"]].until = 0
        await eventually(lambda: not client.view()["mappings"])
        await eventually(lambda: connections[0].is_closing())
        assert await asyncio.wait_for(reader.read(1), 3) == b""
        with pytest.raises(OSError):
            await asyncio.open_connection(ports.HOST, mapping["local_port"])
    finally:
        writer.close()
        await writer.wait_closed()


async def test_resources_are_bounded(mesh):
    target, client, app_port, connections, *_ = mesh
    target.grant("client", app_port, "g2")
    first = await client.create("target", app_port, 0, "g1")
    with pytest.raises(ports.PortError, match="无法绑定"):
        await client.create("target", app_port, first["local_port"], "g1")
    await eventually(lambda: len(next(iter(target.grants.values())).leases) == 1)
    clients = []
    try:
        for _ in range(ports.CONNECTIONS):
            reader, writer = await asyncio.open_connection(ports.HOST, first["local_port"])
            clients.append(writer)
            writer.write(b"\x01a")
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(7), 3) == b"reply:a"
        reader, writer = await asyncio.open_connection(ports.HOST, first["local_port"])
        clients.append(writer)
        assert await asyncio.wait_for(reader.read(1), 3) == b""
        assert len(connections) == ports.CONNECTIONS
    finally:
        for writer in clients:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def test_http_endpoints_are_loopback_gated_and_generation_bound(monkeypatch, tmp_path):
    import httpx
    from agent_nexus import agent, features, p2p, p2p_firewall, terminal, vnc
    from agent_nexus import join as joining
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app

    link = agent.HubLink()
    link.features = frozenset((features.HUB_CALL, features.REMOTE))
    link._send, link.connection_id, link.gateway_id = object(), "current", "gateway"
    devices = [{"device_id": "peer", "online": True, "port_mapping": True},
               {"device_id": "old", "online": True}, {"device_id": "gone", "online": True, "revoked": True}]
    rotate = False

    async def call(op, args, **_kw):
        assert op == "device_admin"
        if rotate:
            link.connection_id = "changed"
        return {"devices": devices}

    link.call = call
    monkeypatch.setattr(agent, "HubLink", lambda: link)
    monkeypatch.setattr(terminal, "available", lambda: True)
    monkeypatch.setattr(vnc, "available", lambda: (False, "test", "test"))
    monkeypatch.setattr(p2p_firewall, "launch_path", lambda *_: "fake")
    monkeypatch.setattr(p2p, "AgentSidecar", lambda *_, **__: None)
    monkeypatch.setattr(p2p, "Connector", lambda *_, **__: types.SimpleNamespace(close=lambda: None))
    config = joining.cloud_config
    monkeypatch.setattr(joining, "cloud_config", lambda root: {**config(root), "agent_id": "self"})
    sup = Supervisor(tmp_path)
    app = build_app(sup)
    url = f"http://127.0.0.1:{sup.cfg.port}"
    prefix = "/api/port-mapping"
    headers = {"X-ANX": "1", "X-ANX-Gateway": "gateway"}
    body = {"peer": "peer", "port": 3000}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.0.2.10", 1)), base_url=url) as c:
        assert (await c.post(prefix + "/grants", json=body, headers=headers)).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)), base_url=url) as c:
        assert (await c.post(prefix + "/grants", json=body)).status_code == 403
        assert (await c.post(prefix + "/grants", json=body, headers={**headers, "Origin": "https://invalid"})).status_code == 403
        assert (await c.post(prefix + "/grants", json=body, headers={**headers, "X-ANX-Gateway": "other"})).status_code == 409
        assert (await c.post(prefix + "/grants", json={**body, "host": "example.invalid"}, headers=headers)).status_code == 400
        assert (await c.post(prefix + "/grants", json={**body, "peer": "gone"}, headers=headers)).status_code == 409
        assert (await c.post(prefix + "/mappings", json={"peer": "old", "port": 3000, "local_port": 0},
                             headers=headers)).json()["code"] == "port_unsupported"
        for invalid in (None, True, 480.0, 481):
            response = await c.post(prefix + "/grants", json={**body, "ttl_seconds": invalid}, headers=headers)
            assert response.status_code == 400 and response.json()["code"] == "bad_ttl"
        short = await c.post(prefix + "/grants", json={**body, "ttl_seconds": 4}, headers=headers)
        assert short.status_code == 201 and 1 <= short.json()["remaining_s"] <= 4
        assert (await c.delete(prefix + f"/grants/{short.json()['id']}", headers=headers)).status_code == 200
        assert (await c.post(prefix + "/mappings", json={**body, "local_port": 0, "ttl_seconds": 4}, headers=headers)).status_code == 400
        granted = await c.post(prefix + "/grants", json=body, headers=headers)
        assert granted.status_code == 201, granted.text
        assert granted.headers["cache-control"] == "no-store"
        assert (await c.get(prefix)).json()["grants"][0]["peer"] == "peer"
        assert (await c.delete(prefix + f"/grants/{granted.json()['id']}", headers=headers)).json()["grants"] == []
        rotate = True
        assert (await c.post(prefix + "/grants", json=body, headers=headers)).status_code == 409
        rotate = False
        link.connection_id = "current"
        assert (await c.post(prefix + "/grants", json=body, headers=headers)).status_code == 201
        # Make the lock update route exercise its synchronous cancellation, not
        # merely the background clock (the test hasn't started ASGI lifespan).
        async def report(op, _args, **_):
            return {} if op != "device_admin" else {"devices": devices}
        link.call = report
        assert (await c.post("/api/lock", json={"action": "lock"}, headers=headers)).status_code == 200
        assert (await c.get(prefix)).status_code == 423
        assert (await c.post("/api/lock", json={"action": "unlock"}, headers=headers)).status_code == 200
        assert not (await c.get(prefix)).json()["grants"]


@pytest.mark.parametrize("value", [None, True, False, 0, -1, 481, 2.0, "3", [], {}])
async def test_optional_ttl_rejects_noninteger_or_over_limit(value):
    with pytest.raises(ports.PortError) as exc:
        ports.short_ttl(value)
    assert exc.value.code == "bad_ttl" and exc.value.status == 400
    assert ports.short_ttl(1) == 1 and ports.short_ttl(480) == 480


async def test_short_ttl_expires_without_request_receipts_or_sweep(mesh):
    target, client, app_port, connections, contexts, *_ = mesh
    neighbor = target.grant("neighbor", app_port, contexts["target"][0])
    assert target.grants[neighbor["id"]].expiry is None
    assert 895 <= neighbor["remaining_s"] <= 900
    target.grant("client", app_port, contexts["target"][0], ttl_seconds=3)  # receipt intentionally discarded
    entry = next(g for g in target.grants.values() if g.peer == "client")
    assert entry.expiry is not None
    await client.create("target", app_port, 0, contexts["client"][0])  # receipt deliberately discarded
    mapping = next(iter(client.mappings.values()))
    assert mapping.expiry is not None and mapping.until <= entry.until
    address = mapping.server.sockets[0].getsockname()
    reader, writer = await asyncio.open_connection(*address)
    try:
        writer.write(b"\x05hello")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(11), 1) == b"reply:hello"
        # Disable sweep after active flow: exact timers and control EOF must
        # work with no polling, no HTTP, and the original caller absent.
        original_target_sweep, original_client_sweep = target.sweep, client.sweep
        target.sweep = client.sweep = lambda: None
        try:
            assert await asyncio.wait_for(reader.read(1), 4) == b""
            with pytest.raises(OSError):
                await asyncio.open_connection(*address)
            while entry.id in target.grants:
                await asyncio.wait_for(asyncio.sleep(.025), .2)
                if ports.time.monotonic() > entry.until + .5:
                    pytest.fail("hard target expiry did not fire")
            assert mapping.id not in client.mappings and connections[0].is_closing()
            assert list(target.grants) == [neighbor["id"]]
        finally:
            target.sweep, client.sweep = original_target_sweep, original_client_sweep
    finally:
        writer.close()
        await writer.wait_closed()
