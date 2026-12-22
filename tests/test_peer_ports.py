"""Temporary, target-side loopback leases over real peer TLS and console HTTP."""
from __future__ import annotations

import asyncio
import contextlib

import httpx

from agent_nexus import port_mapping
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app


def test_peer_port_scope_target_approval_expiry_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setattr(port_mapping, "TTL", 4)

    async def scenario():
        def app(name):
            root = tmp_path / name
            root.mkdir()
            return build_app(Supervisor(root))

        caller, owner = app("caller"), app("owner")
        a, b = [i.app.state.peer_runtime for i in (caller, owner)]
        cfg = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}
        seen = []

        async def fixture(reader, writer):
            try:
                while data := await reader.read(1024):
                    seen.append(data)
                    writer.write(data.upper())
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                writer.close()

        echo = await asyncio.start_server(fixture, "127.0.0.1", 0)
        dest = echo.sockets[0].getsockname()[1]
        config = lambda r: {**cfg, "contacts": [f"anx+tls://127.0.0.1:{r.listener[1]}"]}
        try:
            await a.prepare(cfg)
            await b.prepare(cfg)
            a.config, b.config = config(a), config(b)
            # The same pair belongs to two distinct signed networks. A port grant
            # for one cannot be reused in the other, or by the legacy route.
            net, other = b.store.create("测试网络 A"), a.store.create("测试网络 B")
            await a.service.join(b.store.invite(net, b.contacts))
            await b.service.join(a.store.invite(other, a.contacts))
            ah = {"X-ANX": "1", "X-ANX-Peer": a.epoch}
            bh = {"X-ANX": "1", "X-ANX-Peer": b.epoch}
            main, unrelated = (f"/api/peer-network/ports/{n}" for n in (net, other))
            transport = lambda core: httpx.ASGITransport(app=core, client=("127.0.0.1", 1234))
            async with httpx.AsyncClient(transport=transport(caller), base_url="http://127.0.0.1:8399") as ca, \
                       httpx.AsyncClient(transport=transport(owner), base_url="http://127.0.0.1:8399") as cb:
                grant = {"peer": a.device_id, "port": dest}
                wanted = {"peer": b.device_id, "port": dest, "local_port": 0}
                assert (await ca.get("/api/cloud")).json()["state"] == "not_joined"
                assert (await cb.get("/api/cloud")).json()["state"] == "not_joined"
                assert (await ca.post(main + "/mappings", headers=ah, json=wanted)).status_code == 409
                assert (await cb.post(main + "/grants", headers={**bh, "X-ANX-Peer": a.epoch}, json=grant)).status_code == 409
                assert (await cb.post(main + "/grants", headers=bh, json={**grant, "port": b.listener[1]})).status_code == 403
                assert (await cb.post(main + "/grants", headers=bh, json={**grant, "host": "127.0.0.2"})).status_code == 400
                assert (await cb.post("/api/port-mapping/grants", headers=bh, json=grant)).status_code == 409

                lasting = (await cb.post(main + "/grants", headers=bh, json=grant)).json()
                assert lasting["peer"] == a.device_id and 0 < lasting["remaining_s"] <= 4
                assert (await ca.post(unrelated + "/mappings", headers=ah, json=wanted)).status_code == 409
                assert (await ca.post(main + "/mappings", headers=ah, json={**wanted, "port": dest % 65535 + 1})).status_code == 403
                assert seen == []

                async def mapped_roundtrip(payload):
                    resp = await ca.post(main + "/mappings", headers=ah, json=wanted)
                    assert resp.status_code == 201, resp.text
                    m = resp.json()
                    assert a.ports.group(net).mappings[m["id"]].server.sockets[0].getsockname()[0] == "127.0.0.1"
                    r, w = await asyncio.open_connection("127.0.0.1", m["local_port"])
                    w.write(payload)
                    await w.drain()
                    assert await asyncio.wait_for(r.readexactly(len(payload)), 2) == payload.upper()
                    return m, r, w

                mapping, read, write = await mapped_roundtrip(b"isolated-one")
                try:
                    revoked = await cb.delete(main + "/grants/" + lasting["id"], headers=bh)
                    assert revoked.status_code == 200 and revoked.json()["grants"] == []
                    assert await asyncio.wait_for(read.read(), 2) == b""
                    assert (await ca.get(main, headers=ah)).json()["mappings"] == []
                    with contextlib.suppress(ConnectionError):
                        _, extra = await asyncio.open_connection("127.0.0.1", mapping["local_port"])
                        extra.close()
                        raise AssertionError("revoked port still listening")
                finally:
                    write.close()

                assert (await cb.post(main + "/grants", headers=bh, json=grant)).status_code == 201
                _, expire, write = await mapped_roundtrip(b"isolated-two")
                try:
                    assert await asyncio.wait_for(expire.read(), 6) == b""
                    assert (await ca.get(main, headers=ah)).json()["mappings"] == []
                    await asyncio.sleep(1.1)
                    assert (await cb.get(main, headers=bh)).json()["grants"] == []
                finally:
                    write.close()

                assert (await cb.post(main + "/grants", headers=bh, json=grant)).status_code == 201
                _, locked, write = await mapped_roundtrip(b"isolated-three")
                try:
                    assert (await cb.post("/api/lock", headers=bh, json={"action": "lock"})).status_code == 200
                    assert await asyncio.wait_for(locked.read(), 2) == b""
                    assert (await cb.get(main, headers=bh)).status_code == 423
                finally:
                    write.close()
                assert seen == [b"isolated-one", b"isolated-two", b"isolated-three"]
        finally:
            echo.close()
            await echo.wait_closed()
            await a.stop()
            await b.stop()
            a.agents.host.close()
            b.agents.host.close()

    asyncio.run(scenario())
