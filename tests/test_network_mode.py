"""Persistent network selection across console and offline mutations."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from threading import Event

import httpx
import pytest

from agent_nexus import join, network_mode, paths
from agent_nexus.invites import encode_invite
from agent_nexus.peer_trust import PeerStore
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app


API = "/api/peer-network"
HEADERS = {"X-ANX": "1"}
INVITE = encode_invite("https://example.test", "inv_" + "d" * 16, "x" * 48)


def gateway_config(root):
    paths.write_path(root).write_text(json.dumps({"cloud": {"enabled": True, "url": "wss://example.test",
                                                          "agent_id": "fixture"}}), encoding="utf8")


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 49000)),
                             base_url="http://127.0.0.1:8399")


def test_legacy_conflict_can_detach_either_mode_without_losing_mesh_data(tmp_path):
    async def run():
        for remove in ("gateway", "peer"):
            root = tmp_path / remove
            root.mkdir()
            gateway_config(root)
            store = PeerStore(root)
            nid = store.create("Existing members")
            app = build_app(Supervisor(root))
            runtime = app.app.state.peer_runtime
            async with client(app) as cli:
                before = (await cli.get(API)).json()
                assert before["network_mode"] == "conflict" and before["listener"] is None
                assert store.status()["networks"][0]["id"] == nid
                blocked = await cli.post(f"{API}/create", headers=HEADERS,
                                         json={"name": "Blocked", "start_transport": True})
                assert blocked.status_code == 409
                if remove == "gateway":
                    assert (await cli.post("/api/cloud/leave", headers=HEADERS)).status_code == 200
                    assert (await cli.get(API)).json()["network_mode"] == "peer"
                else:
                    for _ in range(2):
                        assert (await cli.post(f"{API}/leave", headers=HEADERS, json={})).status_code == 200
                    await runtime.boot()
                    assert runtime.listener is None
                    assert (await cli.get(API)).json()["network_mode"] == "gateway"
                    assert (await cli.post("/api/cloud/leave", headers=HEADERS)).status_code == 200
                    assert (await cli.get(API)).json()["network_mode"] == "none"
                    reply = await cli.post(f"{API}/create", headers=HEADERS,
                                           json={"name": "Existing members", "start_transport": True})
                    assert reply.json()["network"] == nid
                    assert (await cli.get(API)).json()["network_mode"] == "peer"
                    await runtime.stop()
                assert store.status()["networks"][0]["id"] == nid
    asyncio.run(run())


def test_join_writes_are_under_the_same_lease_and_rejections_do_not_redeem(tmp_path, monkeypatch):
    started, finish = Event(), Event()
    redeemed = []

    def redeem(root, _decoded, **_opts):
        redeemed.append(root)
        started.set()
        assert finish.wait(5)
        gateway_config(root)
        return {"agent_id": "fixture"}

    monkeypatch.setattr(join, "_join_locked", redeem)

    async def run():
        app = build_app(Supervisor(tmp_path))
        runtime = app.app.state.peer_runtime
        async with client(app) as cli:
            assert (await cli.get(API)).json()["network_mode"] == "none"
            job = asyncio.create_task(asyncio.to_thread(join.join, tmp_path, INVITE))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                busy = await cli.post(f"{API}/create", headers=HEADERS,
                                      json={"name": "Racing mesh", "start_transport": True})
                assert busy.status_code == 409
                assert runtime.service is None
            finally:
                finish.set()
                await job

            # No live gateway is available here; persisted registration still owns the mode.
            assert (await cli.get("/api/cloud")).json()["joined"] is True
            assert (await cli.get(API)).json()["network_mode"] == "gateway"
            settings = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}
            for operation, body in (("create", {}), ("join", {"invite": "anxp2.test"}), ("settings", settings)):
                assert (await cli.post(f"{API}/{operation}", headers=HEADERS, json=body)).status_code == 409
            assert runtime.listener is None
            assert (await cli.post("/api/cloud/leave", headers=HEADERS)).status_code == 200

            # Legacy creation without a listener still binds this device to mesh.
            assert (await cli.post(f"{API}/create", headers=HEADERS, json={})).status_code == 200
            blocked = await cli.post("/api/cloud/join", headers=HEADERS, json={"invite": INVITE})
            assert blocked.status_code == 409 and blocked.json()["code"] == "peer_mode_active"
            with pytest.raises(join.JoinError, match="请先断开设备网络"):
                join.join(tmp_path, INVITE, replace=True)
            assert redeemed == [tmp_path]
            assert (await cli.post(f"{API}/leave", headers=HEADERS, json={})).status_code == 200
            assert (await cli.get(API)).json()["network_mode"] == "none"
            assert join.join(tmp_path, INVITE)["agent_id"] == "fixture"
            assert redeemed == [tmp_path, tmp_path]
    asyncio.run(run())


def test_mutation_lease_excludes_other_processes(tmp_path):
    script = """
from pathlib import Path
import sys
from agent_nexus.network_mode import change, NetworkModeBusy
try:
    with change(Path(sys.argv[1])):
        pass
except NetworkModeBusy:
    sys.exit(73)
"""
    command = [sys.executable, "-B", "-c", script, str(tmp_path)]
    with network_mode.change(tmp_path):
        assert subprocess.run(command, check=False, timeout=15).returncode == 73
    assert subprocess.run(command, check=False, timeout=15).returncode == 0
