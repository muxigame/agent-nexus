"""Two independent relays, TLS on both hops, no public network or gateway."""
from __future__ import annotations

import asyncio
import ssl
from contextlib import suppress
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from agent_nexus import peer_relay as relay
from agent_nexus import peer_transport as wire
from agent_nexus import peer_trust as trust


def contexts(path):
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, None))
    credential, certfile = path / "relay.pem", path / "cert.pem"
    certfile.write_bytes(cert.public_bytes(Encoding.PEM))
    credential.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(str(certfile), str(credential))
    return server, ssl.create_default_context(cafile=str(certfile))


def test_authenticated_relay_without_gateway_and_failover(tmp_path, monkeypatch):
    # No relay code needs application bytes. Inspect the wire, not the devices.
    forwarded = bytearray()
    real = relay.Relay._copy

    async def observe(source, dest):
        class Capture:
            async def send(self, data):
                forwarded.extend(data)
                await dest.send(data)
        await real(source, Capture())

    monkeypatch.setattr(relay.Relay, "_copy", staticmethod(observe))
    credential = "relay_testing_only_not_an_account_credential"
    now = [410000]
    a, b = (trust.PeerStore(tmp_path / n, lambda: now[0]) for n in ("a", "b"))
    ra, rb = relay.Relay(credential), relay.Relay(credential)
    stls, ctls = contexts(tmp_path)

    async def wait_for(*pairs):
        async with asyncio.timeout(10):
            while not all(r.waiting.get(key) for r, key in pairs):
                await asyncio.sleep(0.03)

    async def scenario():
        async with ra.serve("127.0.0.1", 0, stls) as first, rb.serve("127.0.0.1", 0, stls) as second:
            urls = [f"wss://localhost:{s.sockets[0].getsockname()[1]}/peer/relay" for s in (first, second)]
            ra_a, ra_b = (relay.RelayClient(store, dict.fromkeys(urls, credential), tls=ctls) for store in (a,b))
            calls = []

            async def tool(service):
                calls.append(service)
                return {"secret": "test private MCP payload"}

            p = wire.PeerService(a, tool, contacts=lambda: urls, relay=ra_a)
            q = wire.PeerService(b, tool, contacts=lambda: urls, relay=ra_b)
            network = a.create()
            aid, bid = trust.peer_id(a.identity()), trust.peer_id(b.identity())
            try:
                ra_a.start(await p.start())
                ra_b.start(await q.start())
                await wait_for((ra, aid), (rb, aid), (ra, bid), (rb, bid))
                invite = a.invite(network, urls, ttl=2)
                assert await q.join(invite) == network
                assert invite.encode() not in forwarded
                assert b"peer request refused" not in forwarded
                with pytest.raises(trust.PeerError, match="not completed"):
                    await q.call(network, aid, "mcp.device_info")
                a.grant(network, bid, ["mcp.device_info"])
                first.close()
                await first.wait_closed()
                assert await q.call(network, aid, "mcp.device_info") == {"secret": "test private MCP payload"}
                assert b"test private MCP payload" not in forwarded
                assert b"device_info" not in forwarded
                assert credential.encode() not in forwarded  # outer HTTP authentication not part of inner byte stream

                # Restart the host on a different local port; relay rendezvous follows the device identity.
                await ra_a.stop()
                await p.stop()
                ra_a.start(await p.start())
                await wait_for((rb, aid))
                now[0] += 2
                with pytest.raises(trust.PeerError, match="expired"):
                    await q.join(invite)
                assert await q.call(network, aid, "mcp.device_info") == {"secret": "test private MCP payload"}
                assert calls == ["mcp.device_info", "mcp.device_info"]
                a.revoke(network, bid)
                with pytest.raises(trust.PeerError, match="not completed"):
                    await q.call(network, aid, "mcp.device_info")
                with pytest.raises(trust.PeerError, match="not granted"):
                    b.authorize(network, a.identity(), "mcp.device_info")
            finally:
                await ra_b.stop()
                await ra_a.stop()
                await q.stop()
                await p.stop()
    asyncio.run(scenario())
