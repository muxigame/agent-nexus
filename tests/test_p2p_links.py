"""The client's P2P tunnels (p2p.Connector): an idle one is closed, one in use is not."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from agent_nexus import p2p


def _connector_with(target: str, used_ago: float, monkeypatch) -> tuple[p2p.Connector, p2p._Link, list]:
    daemon = p2p.Daemon("muxi-p2p-agent")
    sent: list = []
    daemon.send = lambda command: sent.append(command) or True
    connector = p2p.Connector(daemon)
    link = p2p._Link(50000, "P2P")
    connector.links[target] = link
    now = 10_000.0
    monkeypatch.setattr(p2p.time, "monotonic", lambda: now)
    link.used = now - used_ago
    return connector, link, sent


def test_an_idle_tunnel_is_closed(monkeypatch):
    connector, link, sent = _connector_with("pc", p2p.IDLE_S + 1, monkeypatch)
    connector.reap()
    assert "pc" not in connector.links and sent == [{"cmd": "close", "target": "pc"}]


def test_a_tunnel_carrying_a_terminal_is_kept_however_long_it_runs(monkeypatch):
    """A terminal open longer than IDLE_S was cut when any other tunnel was asked for (reap)."""
    connector, link, sent = _connector_with("pc", p2p.IDLE_S + 1, monkeypatch)
    with connector.hold("pc"):
        connector.reap()
        assert connector.links["pc"] is link and not sent
    connector.reap()  # used just now: the idle time starts again when the stream ends
    assert connector.links["pc"] is link


def test_holding_a_target_without_a_tunnel_is_harmless(monkeypatch):
    connector = p2p.Connector(p2p.Daemon("muxi-p2p-agent"))
    with connector.hold("relayed-only"):
        pass
    assert connector.links == {}


def test_a_ready_event_says_where_the_tunnel_runs():
    link = p2p._link({"event": "ready", "port": 41000, "route": "P2P 直连", "local": "192.0.2.4:50000", "peer": "198.51.100.7:52000"})
    assert (link.port, link.ends) == (41000, ("192.0.2.4:50000", "198.51.100.7:52000"))
    assert p2p._link({"event": "ready", "port": 41000}).ends is None  # an older component


def test_a_tunnel_opened_while_its_target_is_in_use_is_held_too(monkeypatch):
    """A desktop that started through a relay and moved onto the tunnel uses it as much as one that began there."""
    connector, link, sent = _connector_with("pc", p2p.IDLE_S + 1, monkeypatch)
    del connector.links["pc"]
    with connector.hold("pc"):
        connector.links["pc"] = link
        connector.reap()
        assert connector.links["pc"] is link and not sent


def test_a_tcp_hole_gives_way_to_udp(monkeypatch):
    """UDP got through too late once: the desktop stayed on TCP, seconds behind, for as long as the tunnel stood."""
    daemon = p2p.Daemon("muxi-p2p-agent")
    sent: list = []
    daemon.send = lambda command: sent.append(command) or True
    daemon.ensure = lambda: asyncio.sleep(0, SimpleNamespace(stdin=SimpleNamespace(drain=lambda: asyncio.sleep(0))))
    monkeypatch.setattr(p2p, "UDP_RETRY_S", 0.02)
    config = {"control_plane": "http://127.0.0.1:1", "reflectors": ["r1"]}

    async def scenario():
        connector, changed = p2p.Connector(daemon), []
        connector.on_change = changed.append
        opening = asyncio.create_task(connector.port_for(config, "pc", {"h": "1"}))
        while not sent:
            await asyncio.sleep(0.001)
        connector._on_event({"event": "ready", "id": sent[0]["id"], "target": "pc", "port": 41000, "tcp": True})
        assert (await opening)[0] == 41000 and "udp_only" not in sent[0]
        await asyncio.sleep(0.05)
        assert len(sent) == 1, "nobody uses it: no more punching"
        with connector.hold("pc"):
            await asyncio.sleep(0.05)
            assert sent[1] == {"cmd": "open", "target": "pc", "control_plane": config["control_plane"], "reflector": "r1",
                               "headers": {"h": "1"}, "udp_only": True}
            connector._on_event({"event": "error", "target": "pc", "error": "no"})
            assert connector.links["pc"].port == 41000, "a failed try leaves the hole as it is"
            connector._on_event({"event": "ready", "target": "pc", "port": 41002, "udp_port": 41003, "udp_raw": True})
            tries = len(sent)
            await asyncio.sleep(0.1)
        assert connector.udp_bridge_for("pc") == (41003, True) and changed == ["pc", "pc"] and len(sent) == tries
        connector.close()

    asyncio.run(scenario())
