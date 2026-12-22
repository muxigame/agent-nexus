from types import SimpleNamespace

from agent_nexus.live_exec_audit_scope import AUDIT_FEATURE, negotiated_device, resolve_live_workspace
from agent_nexus.store import GatewayStore


def test_audit_workspace_lookup_is_read_only_and_refuses_unowned_or_expired():
    now = [10.0]
    store = GatewayStore(None, clock=lambda: now[0])
    try:
        store.put_handle("owned", "device", "default", client_id="client", ttl=15)
        store.put_handle("unknown-owner", "device", "default", ttl=15)
        assert resolve_live_workspace(store, "owned") == {"client_id": "client", "agent_id": "device"}
        assert resolve_live_workspace(store, "unknown-owner") is None
        assert resolve_live_workspace(store, "missing") is None
        expires = store.handle_record("owned")["expires_at"]
        now[0] = expires
        assert resolve_live_workspace(store, "owned") is None
        assert store.handle_record("owned")["expires_at"] == expires
    finally:
        store.close()


def test_audit_is_capability_off_and_only_current_individually_enrolled_link_qualifies():
    peer = SimpleNamespace(agent_id="device", enrolled_via="invite", features={AUDIT_FEATURE}, _closed=False)
    hub = SimpleNamespace(peers={"device": peer})
    assert not negotiated_device(hub, peer)
    assert negotiated_device(hub, peer, enabled=True)
    peer._closed = True
    assert not negotiated_device(hub, peer, enabled=True)
    peer._closed = False
    peer.features.clear()
    assert not negotiated_device(hub, peer, enabled=True)
    peer.features.add(AUDIT_FEATURE)
    peer.enrolled_via = "agent_groups"
    assert not negotiated_device(hub, peer, enabled=True)
    peer.enrolled_via = "invite"
    hub.peers["device"] = SimpleNamespace(agent_id="device", enrolled_via="invite", features={AUDIT_FEATURE}, _closed=False)
    assert not negotiated_device(hub, peer, enabled=True)
