"""Relay tiers (relay-tier/1): public addresses are NAT class 0, configured relays / servers / public
addresses are cloud relays, members pin cloud relays first, streams take a cloud relay first and reuse
its live tunnel (relay_policy.py, mesh.py, web.relay_candidates / p2p_link)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from agent_nexus import mesh as mesh_mod
from agent_nexus.features import GATEWAY_FEATURES, RELAY_TIER
from agent_nexus.federation import Peer
from agent_nexus.relay_policy import CLOUD, HOME, clean_report, nat_class, relay_tier

from test_mesh_manager import run_mesh
from test_relay_policy import SYM, device, network


# --------------------------------------------------------------------------- the gateway: classes and tiers

def test_public_labels_are_class_zero():
    assert [nat_class(x) for x in ("公网 IPv4", "开放网络", "Public address", "Open Internet", "NAT0", "无 NAT")] == [0] * 6
    assert nat_class("NAT3 端口限制锥形") == 3
    assert [nat_class(x) for x in ("类型未知", "public", "", None, 5)] == [None] * 5
    assert nat_class("NAT4 对称型", True) == 0  # its reflector mapping is one of its own addresses
    assert clean_report({"nat": "NAT4", "public": True})["public"] is True
    assert "public" not in clean_report({"nat": "NAT4", "public": "yes"})


def test_tiers():
    assert relay_tier(device("pc", nat="NAT3 端口限制锥形")) == HOME
    assert relay_tier(device("pc", nat="NAT3 端口限制锥形"), {"mode": "on"}) == CLOUD   # the owner's 开启
    assert relay_tier(device("pc", nat="NAT3 端口限制锥形", mode="on")) == CLOUD        # its own relay.mode
    assert relay_tier(device("srv", form="server", nat=SYM)) == CLOUD
    assert relay_tier(device("vps", nat="公网 IPv4")) == CLOUD
    old = Peer(agent_id="old", socket=None, catalog={}, features=frozenset({"relay/1"}))
    assert relay_tier(old) == CLOUD  # relay/1 relays only when configured to
    assert RELAY_TIER in GATEWAY_FEATURES


def test_a_public_server_is_picked_automatically_and_ranks_first():
    devices, _ = network(device("home-pc", nat="NAT1 全锥形", memory=64000),
                         device("vps", form="server", platform="linux", nat="公网 IPv4", memory=4000),
                         device("member", nat=SYM))
    roles = devices.relays.roles()
    assert roles["vps"] is True and roles["home-pc"] is True and roles["member"] is False
    assert sorted(devices.relays.chosen, key=devices.relays._rank) == ["vps", "home-pc"]
    rows = {row["device_id"]: row for row in devices.console_list()}
    assert rows["vps"]["relay_tier"] == CLOUD and rows["home-pc"]["relay_tier"] == HOME
    assert rows["member"]["relay_tier"] is None


def test_a_home_pc_set_to_on_is_cloud():
    devices, _ = network(device("home-pc", nat="NAT3 端口限制锥形"), device("member", nat=SYM))
    devices.relays.set("home-pc", {"mode": "on"})
    assert {row["device_id"]: row["relay_tier"] for row in devices.console_list()}["home-pc"] == CLOUD


# --------------------------------------------------------------------------- the member: home relays

def tiered(rtts: dict[str, float | None], tiers: dict[str, str], manager=None):
    devices = [{"device_id": d, "relay": True, "online": True, "relay_tier": tiers[d]} for d in rtts]
    return run_mesh(rtts, devices=devices, manager=manager)


def test_a_far_server_is_pinned_ahead_of_a_near_home_pc():
    manager, connector, warmed = tiered({"srv1": 80.0, "srv22": 90.0, "homepc": 60.0},
                                        {"srv1": CLOUD, "srv22": CLOUD, "homepc": HOME})
    assert manager.home == ["srv1", "srv22"] and connector.pinned == {"srv1", "srv22"}
    # one cloud relay online: the home PC fills the other slot, the server stays first
    manager, connector, _ = tiered({"srv1": 80.0, "homepc": 20.0}, {"srv1": CLOUD, "homepc": HOME})
    assert manager.home == ["srv1", "homepc"] and connector.pinned == {"srv1", "homepc"}
    assert manager.preferred()[0] == "srv1" and manager.preferred_cloud() == "srv1"
    assert manager.status()["home"][0]["tier"] == CLOUD


def test_a_much_nearer_home_pc_displaces_the_worse_cloud_relay():
    tiers = {"srv1": CLOUD, "srv22": CLOUD, "homepc": HOME}
    manager, connector, _ = tiered({"srv1": 50.0, "srv22": 100.0, "homepc": 40.0}, tiers)
    assert set(manager.home) == {"srv1", "homepc"} and manager.home[0] == "srv1"
    # it keeps the slot near the threshold (60 < 0.7 x 100), no flapping
    manager.measured_at = float("-inf")
    manager, _, _ = tiered({"srv1": 50.0, "srv22": 100.0, "homepc": 60.0}, tiers, manager=manager)
    assert set(manager.home) == {"srv1", "homepc"}
    # far enough again: the cloud relay is back
    manager.measured_at = float("-inf")
    manager, connector, _ = tiered({"srv1": 50.0, "srv22": 100.0, "homepc": 80.0}, tiers, manager=manager)
    assert manager.home == ["srv1", "srv22"] and connector.pinned == {"srv1", "srv22"}


def test_an_older_gateway_without_tiers_keeps_the_nearest():
    manager, _, _ = run_mesh({"srv1": 80.0, "homepc": 20.0, "pc4444": 30.0})
    assert manager.home == ["homepc", "pc4444"] and manager.preferred_cloud() == "homepc"


# --------------------------------------------------------------------------- streams: candidates and grace

def test_relay_candidates_order():
    rows = [{"device_id": "home-b", "relay_tier": HOME}, {"device_id": "home-a", "relay_tier": HOME},
            {"device_id": "cloud-b", "relay_tier": CLOUD}, {"device_id": "cloud-a", "relay_tier": CLOUD}]
    rows.sort(key=mesh_mod.relay_order_key([], {"home-b", "cloud-b"}))
    assert [r["device_id"] for r in rows] == ["cloud-b", "cloud-a", "home-b", "home-a"]
    # without tiers (an older gateway): the mesh's order, then live tunnels, as before
    rows = [{"device_id": "x"}, {"device_id": "y"}, {"device_id": "z"}]
    rows.sort(key=mesh_mod.relay_order_key(["z"], {"y"}))
    assert [r["device_id"] for r in rows] == ["z", "y", "x"]


def test_fast_grace_only_for_a_linked_cloud_relay():
    assert mesh_mod.fast_grace([{"device_id": "c", "relay_tier": CLOUD}], {"c"}, 2.0) == mesh_mod.FAST_GRACE_S
    assert mesh_mod.fast_grace([{"device_id": "c", "relay_tier": CLOUD}], set(), 2.0) == 2.0
    assert mesh_mod.fast_grace([{"device_id": "h", "relay_tier": HOME}], {"h"}, 2.0) == 2.0
    assert mesh_mod.fast_grace([{"device_id": "c"}], {"c"}, 2.0) == 2.0  # no tiers: no fast path
    assert mesh_mod.fast_grace([], set(), 2.0) == 2.0


class FakeConnector:
    """Live tunnels to the relays; the punch to the target takes ``punch_s`` and fails."""

    def __init__(self, live: dict[str, int], punch_s: float):
        self.links = {target: SimpleNamespace(alive=True, port=port, route="P2P 直连", used=0.0, ends=None)
                      for target, port in live.items()}
        self.punch_s = punch_s
        self.builds: list[str] = []
        self.pinned: set[str] = set()

    async def port_for(self, config, target, headers):
        link = self.links.get(target)
        if link is not None and link.alive:
            return link.port, link.route
        self.builds.append(target)
        await asyncio.sleep(self.punch_s)
        raise RuntimeError("打洞未成功")

    def forget(self, target):
        self.links.pop(target, None)

    def pin(self, target):
        self.pinned.add(target)

    def unpin(self, target):
        self.pinned.discard(target)

    def close(self):
        pass

    def hold(self, target):
        import contextlib
        return contextlib.nullcontext()


@pytest.fixture
def relay_app(tmp_path, monkeypatch):
    from agent_nexus import remote
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    from test_remote_m19 import _free_port

    def make(fast_relay: bool):
        root = tmp_path / ("fast" if fast_relay else "slow")
        root.mkdir()
        (root / "agent-nexus.json").write_text(json.dumps({
            "manager": {"port": _free_port()}, "builtins": False, "scan": [], "cloud": {"enabled": False},
            "remote": {"fast_relay": fast_relay}}), encoding="utf-8")
        return build_app(Supervisor(root))

    monkeypatch.setattr(remote, "credentials", lambda root: ("https://gw.example", "me", "t" * 40))
    return make


def run_prepare(local_only, *, punch_s: float) -> tuple[dict, FakeConnector, float, list]:
    calls: list = []
    app = local_only.app
    with TestClient(local_only, base_url=app.state.sup.cfg.base_url) as client:
        connector = FakeConnector({"cloud-1": 41001, "home-1": 41002}, punch_s)
        app.state.p2p["connector"] = connector
        app.state.p2p["mesh"] = None
        hub = app.state.hub

        async def call(method, params, timeout=None):
            calls.append((method, params.get("device_id"), params.get("service")))
            if method == "p2p_config":
                return {"control_plane": "https://gw.example/p2p", "reflectors": []}
            if method == "remote_ticket":
                return {"ticket": f"t-{params['device_id']}-{len(calls)}", "server_id": params["device_id"]}
            if method == "device_admin":
                return {"devices": [
                    {"device_id": "home-1", "relay": True, "online": True, "relay_tier": HOME},
                    {"device_id": "cloud-2", "relay": True, "online": True, "relay_tier": CLOUD},
                    {"device_id": "cloud-1", "relay": True, "online": True, "relay_tier": CLOUD},
                    {"device_id": "pc-b", "relay": False, "online": True, "relay_tier": None}]}
            raise AssertionError(method)

        hub.attach(lambda message: None, {"features": ["hub_call/1", "p2p/1"]})
        hub.call = call
        started = time.monotonic()
        answer = client.post("/api/remote/devices/pc-b/desktop/prepare", headers={"X-ANX": "1"})
        took = time.monotonic() - started
        assert answer.status_code == 200, answer.text
        time.sleep(punch_s + 0.2)  # let the background punch settle before the loop goes
        return answer.json(), connector, took, calls


def test_a_relayed_open_reuses_the_live_cloud_tunnel(relay_app):
    body, connector, took, calls = run_prepare(relay_app(False), punch_s=2.4)
    assert body["relayed"] is True and "cloud-1" in body["route"]
    assert connector.builds == ["pc-b"]  # only the punch to the target: no tunnel built to a relay
    assert ("remote_ticket", "cloud-1", "relay") in calls
    assert took >= 1.9  # remote.fast_relay off: the 2 s grace as before


def test_fast_relay_waits_briefly_when_a_cloud_relay_is_linked(relay_app):
    body, connector, took, _calls = run_prepare(relay_app(True), punch_s=1.2)
    assert body["relayed"] is True and "cloud-1" in body["route"]
    assert connector.builds == ["pc-b"]
    assert took < 1.0


def test_the_mesh_home_relays_go_first_even_when_home_tier():
    """Two LAN PCs the mesh chose over the cloud relays (much nearer, pinned, warm) are tried first."""
    rows = [{"device_id": "cloud-a", "relay_tier": CLOUD}, {"device_id": "cloud-b", "relay_tier": CLOUD},
            {"device_id": "pc-b", "relay_tier": HOME}, {"device_id": "pc-a", "relay_tier": HOME}]
    rows.sort(key=mesh_mod.relay_order_key(["pc-a", "pc-b", "cloud-a"], {"pc-a", "pc-b"}, home=["pc-a", "pc-b"],
                                           tiered=True))
    assert [r["device_id"] for r in rows] == ["pc-a", "pc-b", "cloud-a", "cloud-b"]
    assert mesh_mod.fast_grace(rows[:1], {"pc-a"}, 2.0, home=["pc-a", "pc-b"]) == mesh_mod.FAST_GRACE_S


def test_a_row_without_a_tier_ranks_as_the_mesh_ranks_it():
    rows = [{"device_id": "untiered"}, {"device_id": "home", "relay_tier": HOME},
            {"device_id": "cloud", "relay_tier": CLOUD}]
    rows.sort(key=mesh_mod.relay_order_key([], set(), tiered=True))  # a tiered gateway: no tier is not cloud
    assert rows[0]["device_id"] == "cloud" and rows[-1]["device_id"] != "cloud"
    manager = mesh_mod.MeshManager(me=lambda: "me", is_relay=False, list_devices=None, tunnel_port=None,
                                   warm=None, connector=None)
    manager.tiers = {"untiered": None, "cloud": CLOUD}
    assert not manager._cloud("untiered")
