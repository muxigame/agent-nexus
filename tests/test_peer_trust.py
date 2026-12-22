"""Trust contract with detached, temporary identities only."""
from __future__ import annotations

import json

import pytest

from agent_nexus.peer_trust import PeerError, PeerStore, inspect_invite, peer_id, sign

CONTACTS = ["anx+tls://peer.example.test:443", "wss://relay.example.test/tunnel"]


def join(host, guest, network, *, delegate=False):
    code = host.invite(network, CONTACTS, can_invite=delegate)
    proof = guest.join_proof(code)
    chain = host.redeem(code, proof)
    assert guest.accept(code, chain) == network
    return code, proof, chain


def test_peer_identity_invitation_and_restart(tmp_path):
    owner, guest = PeerStore(tmp_path / "owner"), PeerStore(tmp_path / "guest")
    assert owner.status() == {"networks": []}
    network = owner.create()
    assert network == peer_id(owner.identity())
    code, proof, chain = join(owner, guest, network)
    assert inspect_invite(code)["contacts"] == CONTACTS
    restarted = PeerStore(tmp_path / "owner")
    assert restarted.create() == network
    assert restarted.redeem(code, proof) == chain  # exactly the original guest can retry
    with pytest.raises(PeerError, match="already used"):
        restarted.redeem(code, PeerStore(tmp_path / "stranger").join_proof(code))
    assert "private" not in repr(restarted.status())
    assert code not in repr(restarted.status())


def test_membership_does_not_grant_access(tmp_path):
    owner, guest = PeerStore(tmp_path / "owner"), PeerStore(tmp_path / "guest")
    network = owner.create()
    code, proof, _ = join(owner, guest, network)
    guest_key = guest.identity()
    with pytest.raises(PeerError, match="not granted"):
        owner.authorize(network, guest_key, "mcp.device_info")
    with pytest.raises(PeerError, match="unsupported"):
        owner.grant(network, peer_id(guest_key), ["mcp.exec_command"])
    owner.grant(network, peer_id(guest_key), ["mcp.device_info"])
    owner.authorize(network, guest_key, "mcp.device_info")
    with pytest.raises(PeerError, match="not granted"):
        owner.authorize(network, guest_key, "mcp.device_time")
    with pytest.raises(PeerError, match="not granted"):
        guest.authorize(network, owner.identity(), "mcp.device_info")
    owner.revoke(network, peer_id(guest_key))
    restarted = PeerStore(tmp_path / "owner")
    with pytest.raises(PeerError, match="not granted"):
        restarted.authorize(network, guest_key, "mcp.device_info")
    with pytest.raises(PeerError, match="revoked"):
        restarted.redeem(code, proof)


def test_expiry_proof_binding_and_contact_validation(tmp_path):
    time = [10000]
    clock = lambda: time[0]
    owner, guest = PeerStore(tmp_path / "owner", clock), PeerStore(tmp_path / "guest", clock)
    network = owner.create()
    for url in ("http://peer.example.test", "https://user:pw@host.example.test", "https://host/path#fragment"):
        with pytest.raises(PeerError, match="invalid peer contact"):
            owner.invite(network, [url])
    code = owner.invite(network, CONTACTS, ttl=10)
    other = owner.invite(network, CONTACTS, ttl=10)
    proof = guest.join_proof(code)
    with pytest.raises(PeerError, match="wrong invitation proof"):
        owner.redeem(other, proof)
    with pytest.raises(PeerError, match="invalid peer signature"):
        owner.redeem(code, {**proof, "signature": "A" * 86})
    time[0] += 10
    with pytest.raises(PeerError, match="expired"):
        owner.redeem(code, proof)


def test_explicit_delegation_with_no_implied_transitive_tool_grant(tmp_path):
    owner = PeerStore(tmp_path / "owner")
    inviter = PeerStore(tmp_path / "inviter")
    guest = PeerStore(tmp_path / "guest")
    observer = PeerStore(tmp_path / "observer")
    network = owner.create()
    join(owner, inviter, network, delegate=True)
    code, proof, chain = join(inviter, guest, network)
    assert len(chain) == 2
    with pytest.raises(PeerError, match="no invitation permission"):
        guest.invite(network, CONTACTS)
    with pytest.raises(PeerError, match="not granted"):
        owner.authorize(network, guest.identity(), "mcp.device_info")
    with pytest.raises(PeerError, match="wrong invitation issuer"):
        owner.redeem(code, proof)
    with pytest.raises(PeerError, match="wrong member"):
        observer.accept(code, chain)


def test_plaintext_named_invite_is_verified_before_preview(tmp_path):
    now = [50000]
    root = PeerStore(tmp_path / "root", lambda: now[0])
    inviter = PeerStore(tmp_path / "delegate", lambda: now[0])
    guest = PeerStore(tmp_path / "guest", lambda: now[0])
    old = root.create()
    old_code = root.invite(old, CONTACTS)
    assert old_code.startswith("anxp1.")
    assert not inspect_invite(old_code, now=now[0])["name_verified"]
    net = root.create("洛可的设备")
    assert net == old  # rename preserves the root, membership and grants
    join(root, inviter, net, delegate=True)
    code = inviter.invite(net, CONTACTS, ttl=10, device_name="测试工作站", share_devices=True)
    assert code.startswith("anxp2.{") and "洛可的设备" in code and "测试工作站" in code
    invite = inspect_invite(code, now=now[0])
    assert invite["network_name"] == "洛可的设备" and invite["name_verified"]
    assert invite["devices"] == [
        {"fingerprint": peer_id(inviter.identity()), "name": "测试工作站", "inviter": True},
        {"fingerprint": net, "name": None, "inviter": False},
    ]
    assert set(json.loads(code[6:])) <= {
        "v", "kind", "root", "issuer", "chain", "nonce", "contacts", "can_invite", "issued", "expires",
        "descriptor", "device_name", "devices", "signature",
    }
    with pytest.raises(PeerError, match="invalid peer signature"):
        inspect_invite(code.replace("洛可的设备", "冒名网络"), now=now[0])
    record = json.loads(code[6:])
    claim = {k: v for k, v in record.items() if k not in ("signature", "kind", "v")}
    claim["descriptor"] = sign(inviter.credentials(), "network_name", {"name": "冒名网络", "network": net})
    forged = "anxp2." + json.dumps(sign(inviter.credentials(), "invite_preview", claim))
    with pytest.raises(PeerError, match="invalid peer signature"):
        inspect_invite(forged, now=now[0])
    proof = guest.join_proof(code)
    assert guest.accept(code, inviter.redeem(code, proof)) == net
    assert guest.status()["networks"][0]["name"] == "洛可的设备"
    assert inviter.invite(net, CONTACTS).count("测试工作站") == 0
    now[0] += 10
    with pytest.raises(PeerError, match="expired"):
        inspect_invite(code, now=now[0])
    with pytest.raises(PeerError, match="不可用字符"):
        root.create("ab\u202Ecd")
