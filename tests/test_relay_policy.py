"""中转由网关决定 (relay_policy.py, docs/relay-mesh.md): roles, the automatic pick, who may use a relay,
relay tickets, the links_report reply, pushes, and the client's NAT reading and role switch."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_nexus import p2p as p2p_mod
from agent_nexus.devices import Devices
from agent_nexus.federation import Peer, RoutingError
from agent_nexus.gateway import Gateway
from agent_nexus.p2p_gateway import P2PGateway
from agent_nexus.relay_policy import AUTO_MIN, nat_class
from agent_nexus.store import GatewayStore

ROOT = Path(__file__).resolve().parents[1]
NEW = frozenset({"remote-hub/1", "relay/2"})


def device(agent_id, *, features=NEW, form="desktop", platform="windows", mode="auto", nat="NAT3 端口限制锥形",
           memory=16000, calls=None):
    peer = Peer(agent_id=agent_id, socket=None, catalog={"device": {"form": form, "platform": platform}},
                features=frozenset(features))
    if "relay/2" in features:
        peer.relay_facts = {"mode": mode, "nat": nat, "memory_mb": memory}
    if calls is not None:
        async def call(method, params):
            calls.append((agent_id, method, params))
            return {"relay": params.get("relay")}
        peer.call = call
    return peer


SYM = "NAT4 对称型"  # members in these tests: never picked automatically


def network(*peers):
    hub = SimpleNamespace(peers={p.agent_id: p for p in peers})
    return Devices(hub, GatewayStore(None)), hub


def test_nat_labels():
    assert [nat_class(x) for x in ("NAT1 全锥形", "NAT2 限制锥形", "NAT3 端口限制锥形", "NAT4 对称型，端口无规律",
                                   "锥形（过滤方式未测出）", "类型未知", None)] == [1, 2, 3, 4, 3, None, None]


def test_own_off_wins_then_the_owner_then_own_on():
    devices, _ = network(device("veto", mode="off"), device("forced", mode="on"), device("plain", nat="NAT4 对称型"))
    relays = devices.relays
    relays.set("veto", {"mode": "on"})
    relays.set("forced", {"mode": "off"})
    assert relays.roles() == {"veto": False, "forced": False, "plain": False}
    relays.set("forced", {"mode": "auto"})
    assert relays.roles()["forced"] is True          # its own relay.mode: on, under 自动
    relays.set("plain", {"mode": "on"})
    assert relays.roles()["plain"] is True           # 开启 needs no eligibility


def test_auto_picks_a_few_eligible_devices_servers_first_and_keeps_them():
    peers = [device(f"pc{i}") for i in range(6)] + [
        device("srv", form="server", nat="NAT1 全锥形", memory=8000),
        device("laptop", form="laptop", nat="NAT1 全锥形"),
        device("small", form="server", memory=1963),        # the 2 GB box: never picked by itself
        device("sym", form="server", nat="NAT4 对称型"),
        device("phone", form="phone", platform="android"),
        device("unknown", nat=None)]
    devices, hub = network(*peers)
    roles = devices.relays.roles()
    picked = sorted(a for a, on in roles.items() if on)
    assert len(picked) == AUTO_MIN and "srv" in picked
    assert not {"laptop", "small", "sym", "phone", "unknown"} & set(picked)
    # a better device of the same tier coming online does not displace the ones already picked
    hub.peers["pc9"] = device("pc9", memory=64000)
    assert sorted(a for a, on in devices.relays.roles().items() if on) == picked
    # a fresh cloud-tier one (a server that came online after the home PCs) takes a home PC's slot
    hub.peers["srv2"] = device("srv2", form="server", nat="NAT1 全锥形", memory=64000)
    now = sorted(a for a, on in devices.relays.roles().items() if on)
    assert {"srv", "srv2"} <= set(now) and len(now) == AUTO_MIN
    # another, better server takes the last home PC's slot, never a server's (picks of its own tier stay)
    hub.peers["srv3"] = device("srv3", form="server", nat="NAT1 全锥形", memory=128000)
    assert sorted(a for a, on in devices.relays.roles().items() if on) == ["srv", "srv2", "srv3"]
    # one of them going away frees a slot for the best of the rest
    del hub.peers["srv3"]
    now = sorted(a for a, on in devices.relays.roles().items() if on)
    assert now == ["pc9", "srv", "srv2"]
    # devices forced on take the slots first
    for name in ("pc0", "pc1", "pc2", "pc3"):
        if name in hub.peers:
            devices.relays.set(name, {"mode": "on"})
    roles = devices.relays.roles()
    assert not any(roles[a] for a in roles if devices.relays.setting(a)["mode"] == "auto")


def test_a_server_with_an_unknown_nat_label_can_still_be_picked():
    devices, _ = network(device("vps", form="server", nat="某种未知标签"), device("pc", nat=None),
                         *(device(f"m{i}", nat=SYM) for i in range(3)))
    roles = devices.relays.roles()
    assert roles["vps"] is True and roles["pc"] is False


def test_an_older_client_relays_only_on_its_own_and_can_be_turned_off():
    devices, _ = network(device("old", features={"remote-hub/1", "relay/1"}), device("older", features={"remote-hub/1"}))
    assert devices.relays.roles() == {"old": True, "older": False}
    devices.relays.set("old", {"mode": "off"})
    devices.relays.set("older", {"mode": "on"})       # it cannot: no relay service in that client
    assert devices.relays.roles() == {"old": False, "older": False}


def test_allow_list_filters_the_device_list_and_refuses_tickets():
    devices, _ = network(device("r", mode="on"), device("a", nat=SYM), device("b", nat=SYM))
    devices.set_relay("r", {"allow": ["a"], "max_streams": 8})
    for_a = {d["device_id"]: d for d in devices.console_list(viewer="a")}
    for_b = {d["device_id"]: d for d in devices.console_list(viewer="b")}
    owner = {d["device_id"]: d for d in devices.console_list()}
    assert for_a["r"]["relay"] is True and for_b["r"]["relay"] is False and owner["r"]["relay"] is True
    assert for_b["r"]["relay_on"] is True and owner["r"]["relay_allow"] == ["a"] and owner["r"]["relay_max_streams"] == 8
    assert devices.relays.check("r", "a") is None
    assert devices.relays.check("r", "b").startswith("relay_denied")
    assert devices.relays.check("a", "b").startswith("not_relay")


def test_relay_ticket_goes_through_the_check():
    devices, hub = network(device("r", mode="on"), device("a", nat=SYM), device("b", nat=SYM))
    devices.set_relay("r", {"allow": ["a"]})
    issued = []

    async def call(method, params):
        issued.append(params)
        return {"ticket": "t", "expires_in": 60}
    hub.peers["r"].call = call
    hub.peer = lambda agent_id: hub.peers[agent_id]
    gateway = P2PGateway.__new__(P2PGateway)
    gateway.hub, gateway.relay_check, gateway.device_name = hub, devices.relays.check, devices.display_name
    assert asyncio.run(gateway.ticket(hub.peers["a"], {"device_id": "r", "service": "relay"}))["ticket"] == "t"
    with pytest.raises(RoutingError, match="relay_denied"):
        asyncio.run(gateway.ticket(hub.peers["b"], {"device_id": "r", "service": "relay"}))
    # other services are not the relay's business
    assert asyncio.run(gateway.ticket(hub.peers["b"], {"device_id": "r", "service": "terminal"}))["ticket"] == "t"
    assert len(issued) == 2


def test_settings_are_cleaned_and_survive_in_the_gateway_database():
    devices, _ = network(device("r"))
    with pytest.raises(RoutingError):
        devices.set_relay("r", {"mode": "sometimes"})
    with pytest.raises(RoutingError):
        devices.set_relay("r", {"allow": "everyone"})
    devices.set_relay("r", {"mode": "off", "allow": ["b", "a", "a", ""], "max_members": 0, "max_streams": True})
    assert devices.relays.setting("r") == {"mode": "off", "allow": ["a", "b"], "max_streams": None, "max_members": 1}
    devices.set_relay("r", {"mode": "auto", "allow": None, "max_members": None})
    assert devices.relays.settings() == {}  # back to the defaults: nothing stored
    with pytest.raises(RoutingError, match="unknown device"):
        devices.set_relay("ghost", {"mode": "on"})


def test_links_report_carries_the_facts_and_answers_the_role():
    devices, hub = network(device("r"), device("old", features={"relay/1"}))
    hub.peers["r"].relay_facts = None
    reply = devices.links_report(hub.peers["r"], {"links": [], "relay": {
        "mode": "on", "nat": "NAT1 全锥形", "memory_mb": 32000, "streams": 2, "members": ["a", 5], "junk": 1}})
    assert reply["relay_role"] == {"relay": True, "max_streams": 32, "max_members": None}
    assert hub.peers["r"].relay_facts == {"mode": "on", "nat": "NAT1 全锥形", "memory_mb": 32000, "streams": 2, "members": ["a"]}
    assert devices.relays.told["r"] == reply["relay_role"]
    assert "relay_role" not in devices.links_report(hub.peers["old"], {"links": []})
    entry = {d["device_id"]: d for d in devices.console_list()}["r"]
    assert entry["relay_load"] == {"streams": 2, "members": ["a"]} and entry["relay_local"] == "on"


def test_owner_change_is_pushed_to_the_device():
    calls: list = []
    devices, hub = network(device("r", nat=SYM, calls=calls), device("a", nat=SYM, calls=calls))
    gateway = Gateway.__new__(Gateway)
    gateway.devices, gateway.hub, gateway._background = devices, hub, set()
    for agent_id in hub.peers:  # what they were told at their last report
        devices.relays.told[agent_id] = devices.relays.payload(agent_id, False)

    async def scenario():
        answer = await gateway.hub_call(hub.peers["a"], {"op": "device_admin", "args": {
            "op": "set_relay", "device_id": "r", "relay": {"mode": "on", "max_members": 4}}})
        await asyncio.gather(*gateway._background)
        return answer
    answer = asyncio.run(scenario())
    assert answer["device"]["relay_on"] is True and answer["device"]["relay_mode"] == "on"
    assert calls == [("r", "relay_role", {"relay": True, "max_streams": 32, "max_members": 4})]
    assert devices.relays.changed() == []   # told: nothing more to push
    # a device that just connected (no report yet) is not pushed a role it would lose a moment later
    hub.peers["new"] = device("new", mode="on", calls=calls)
    hub.peers["new"].relay_facts = None
    assert [peer.agent_id for peer, _ in devices.relays.changed()] == []

    hub.peers["a"].locked = True
    with pytest.raises(RoutingError, match="locked"):
        asyncio.run(gateway.hub_call(hub.peers["a"], {"op": "device_admin", "args": {
            "op": "set_relay", "device_id": "r", "relay": {"mode": "off"}}}))


# -- the client side

def test_nat_label_is_the_last_one_the_tunnel_agent_logged(tmp_path):
    log = tmp_path / "p2p-agent.log"
    assert p2p_mod.nat_label(log) is None and p2p_mod.nat_label(None) is None
    log.write_text("[16:57:40.589] 本机 NAT 类型：锥形（过滤方式未测出）\n[16:58:25.448] 打洞就绪\n"
                   "[16:58:34.570] 本机 NAT 类型：NAT3 端口限制锥形\n[16:58:34.570] 打洞就绪，本机出口候选 1 个\n", encoding="utf-8")
    assert p2p_mod.nat_label(log) == "NAT3 端口限制锥形"


def test_the_tunnel_agent_still_logs_what_nat_label_reads():
    source = ROOT / "third_party" / "muxi-p2p" / "agent" / "src" / "MuxiP2P.Agent" / "PunchService.cs"
    if not source.exists():
        pytest.skip("muxi-p2p sources not in this checkout")
    assert f'Program.Log("{p2p_mod.NAT_LOG_PREFIX}" + ready.Profile.Describe());' in source.read_text(encoding="utf-8")


def test_mesh_switches_role():
    from agent_nexus.mesh import MeshManager
    pinned: set = set()
    connector = SimpleNamespace(pin=pinned.add, unpin=pinned.discard)
    mesh = MeshManager(me=lambda: "me", is_relay=False, list_devices=None, tunnel_port=None, warm=None, connector=connector)
    mesh.home, mesh.warmed = ["r1"], {"r1": 1.0}
    mesh._pin({"r1"})
    mesh.set_role(True)
    assert mesh.is_relay and mesh.home == [] and not pinned and mesh.status()["role"] == "relay"
    mesh.set_role(True)  # no change, nothing reset
    assert mesh.is_relay
