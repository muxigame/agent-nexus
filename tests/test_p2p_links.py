"""The client's P2P tunnels (p2p.Connector): an idle one is closed, one in use is not."""
from __future__ import annotations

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
    assert link.streams == 0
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
