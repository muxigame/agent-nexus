"""Signatures and target-local authorization for a gateway-independent peer network.

Network membership allows discovery, not tool execution. Only a target device can
grant a peer a capability on that target. The rendezvous and relay need no keys
that can issue a membership or grant. Legacy gateway tokens never enter this store.
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

VERSION = 1
PREFIX = b"AgentNexus peer/1\0"
ALPHABET = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_CHAIN = 8
MAX_PEERS = 256
MAX_NETWORKS = 16
MAX_INVITES = 128
MAX_CONTACTS = 8
MAX_INVITE_LIFETIME = 86400
MAX_CLOCK_SKEW = 120
MAX_INVITE_SIZE = 16384
MAX_PUBLIC_DEVICES = 6
MAX_SHARED_MODELS = 48
DEFAULT_NAME = "设备网络"
_INVITE_FIELDS = {"issuer", "root", "chain", "contacts", "nonce", "can_invite", "issued", "expires"}
MAX_STATE = 4 * 1024 * 1024
# Members can request only explicitly supported and personally granted operations.
# Do not add proxying, arbitrary execution, nested tool dispatch or filesystem access here.
MCP_SERVICES = frozenset({"mcp.device_info", "mcp.device_time"})
SERVICES = MCP_SERVICES | {"desktop", "terminal", "files.read", "files.write", "agents.run",
                           "agents.workspace.read", "agents.workspace.write"}


class PeerError(ValueError):
    """Invalid state, message or permission. Do not include tokens in this exception."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(data: object, *, size: int | None = None, maximum: int = MAX_INVITE_SIZE) -> bytes:
    if not isinstance(data, str) or len(data) > maximum or not ALPHABET.fullmatch(data):
        raise PeerError("invalid peer encoding")
    try:
        raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise PeerError("invalid peer encoding") from None
    if _b64(raw) != data or (size is not None and len(raw) != size):
        raise PeerError("invalid peer encoding")
    return raw


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _no_duplicates(items: list[tuple]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise PeerError("duplicate peer field")
        result[key] = value
    return result


def load_json(data: bytes) -> dict:
    try:
        value = json.loads(data, object_pairs_hook=_no_duplicates)
    except (ValueError, UnicodeError, RecursionError):
        raise PeerError("invalid peer document") from None
    if not isinstance(value, dict):
        raise PeerError("invalid peer document")
    return value


def public(key: Ed25519PrivateKey) -> str:
    return _b64(key.public_key().public_bytes_raw())


def peer_id(key: str) -> str:
    """Unambiguous public identity; hostnames and gateway aliases are display only."""
    return hashlib.sha256(_unb64(key, size=32, maximum=43)).hexdigest()


def sign(key: Ed25519PrivateKey, kind: str, claims: dict) -> dict:
    payload = {"v": VERSION, "kind": kind, **claims}
    if payload["v"] != VERSION or payload["kind"] != kind or "signature" in payload:
        raise PeerError("invalid peer claim")
    return {**payload, "signature": _b64(key.sign(PREFIX + _json(payload)))}


def verify(record: object, key: str, kind: str, fields: set[str]) -> dict:
    if (type(record) is not dict or set(record) != fields | {"signature", "kind", "v"}
            or type(record["v"]) is not int or record["v"] != VERSION or record["kind"] != kind):
        raise PeerError("unexpected peer record")
    payload = {k: v for k, v in record.items() if k != "signature"}
    try:
        signer = Ed25519PublicKey.from_public_bytes(_unb64(key, size=32, maximum=43))
        signer.verify(_unb64(record["signature"], size=64, maximum=86), PREFIX + _json(payload))
    except (InvalidSignature, TypeError, ValueError, RecursionError):
        raise PeerError("invalid peer signature") from None
    return payload


def _flag(value) -> bool:
    if type(value) is not bool:
        raise PeerError("invalid peer flag")
    return value


def _interval(record: dict, now: int, lifetime: int) -> None:
    issued, expires = record["issued"], record["expires"]
    if (type(issued) is not int or type(expires) is not int
            or not 0 < expires - issued <= lifetime or issued > now + MAX_CLOCK_SKEW or now >= expires):
        raise PeerError("expired or invalid peer record")


def _contacts(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_CONTACTS:
        raise PeerError("invalid peer contacts")
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw or len(raw) > 320 or any(ord(c) <= 32 or ord(c) >= 127 for c in raw):
            raise PeerError("invalid peer contact")
        try:
            url = urlsplit(raw)
            if (url.scheme not in ("anx+tls", "wss") or not url.hostname or url.username is not None
                    or url.password is not None or url.query or url.fragment or "\\" in raw
                    or (url.scheme == "anx+tls" and (url.port is None or url.path not in ("", "/")))
                    or (url.port is not None and not 1 <= url.port <= 65535)):
                raise PeerError("invalid peer contact")
        except ValueError:
            raise PeerError("invalid peer contact") from None
        if raw in result:
            raise PeerError("duplicate peer contact")
        result.append(raw)
    return result


def membership(root: str, chain: list, expected: str | None = None) -> tuple[str, bool]:
    """Verify a bounded delegation chain anchored to an already-pinned network root."""
    network = peer_id(root)
    if not isinstance(chain, list) or len(chain) > MAX_CHAIN:
        raise PeerError("invalid membership chain")
    signer, can_invite, seen = root, True, {root}
    for item in chain:
        if not can_invite:
            raise PeerError("issuer has no invitation permission")
        proof = verify(item, signer, "membership", {"network", "issuer", "member", "can_invite"})
        member = proof["member"]
        peer_id(member)
        if proof["network"] != network or proof["issuer"] != signer or member in seen:
            raise PeerError("invalid membership chain")
        seen.add(member)
        signer, can_invite = member, _flag(proof["can_invite"])
    if expected is not None and signer != expected:
        raise PeerError("wrong member")
    return signer, can_invite


def _name(value, *, optional=False):
    if optional and value in (None, ""):
        return ""
    if not isinstance(value, str) or value != value.strip() or not 1 <= len(value) <= 64:
        raise PeerError("名称须为 1 至 64 个字符")
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value):
        raise PeerError("名称含有不可用字符")
    return value


def _network_label(root, descriptor):
    if descriptor is None:
        return DEFAULT_NAME
    doc = verify(descriptor, root, "network_name", {"network", "name"})
    if doc["network"] != peer_id(root):
        raise PeerError("wrong network name signature")
    return _name(doc["name"])


def _parse_invite(code: str, now: int) -> dict:
    if not isinstance(code, str) or len(code) > MAX_INVITE_SIZE + 6:
        raise PeerError("invalid invitation")
    if code.startswith("anxp1."):
        record = load_json(_unb64(code[6:], maximum=MAX_INVITE_SIZE))
        fields, kind = _INVITE_FIELDS, "invite"
    elif code.startswith("anxp2."):
        try:
            raw = code[6:].encode("utf-8")
        except UnicodeEncodeError:
            raise PeerError("invalid invitation") from None
        if len(raw) > MAX_INVITE_SIZE:
            raise PeerError("invitation is too large")
        record = load_json(raw)
        fields, kind = _INVITE_FIELDS | {"descriptor", "device_name", "devices"}, "invite_preview"
    else:
        raise PeerError("invalid invitation")
    issuer = record.get("issuer")
    offer = verify(record, issuer, kind, fields)
    _, can_invite = membership(offer["root"], offer["chain"], issuer)
    if not can_invite or len(offer["chain"]) >= MAX_CHAIN:
        raise PeerError("issuer has no invitation permission")
    _interval(offer, now, MAX_INVITE_LIFETIME)
    _unb64(offer["nonce"], size=24, maximum=32)
    _flag(offer["can_invite"])
    if not _contacts(offer["contacts"]):
        raise PeerError("invitation has no contacts")
    if kind == "invite_preview":
        _network_label(offer["root"], offer["descriptor"])
        _name(offer["device_name"], optional=True)
        roster = offer["devices"]
        if not isinstance(roster, list) or len(roster) > MAX_PUBLIC_DEVICES:
            raise PeerError("invalid device preview")
        seen = {issuer}
        for chain in roster:
            key, _ = membership(offer["root"], chain)
            if key in seen:
                raise PeerError("duplicate preview device")
            seen.add(key)
    return offer


def inspect_invite(code: str, *, now: int | None = None) -> dict:
    """Public preview. A valid signature is not a recommendation to trust this issuer."""
    offer = _parse_invite(code, int(time.time()) if now is None else now)
    root, issuer = offer["root"], offer["issuer"]
    # These are membership proofs at issuance, not live presence or tool grants.
    devices = [{"fingerprint": peer_id(issuer), "name": offer.get("device_name") or None, "inviter": True}]
    devices.extend({"fingerprint": peer_id(membership(root, chain)[0]), "name": None, "inviter": False}
                   for chain in offer.get("devices", []))
    return {"network": peer_id(root), "issuer": peer_id(issuer), "contacts": list(offer["contacts"]),
            "expires": offer["expires"], "network_name": _network_label(root, offer.get("descriptor")),
            "name_verified": offer.get("descriptor") is not None, "devices": devices}


def _replace(path: Path, value: bytes) -> None:
    # The state directory belongs to this manager's OS account, just as gateway credentials do.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".new")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class PeerStore:
    """Single-writer store owned by the manager. All authorization is fail-closed."""

    def __init__(self, root: Path, clock=time.time):
        self.path = Path(root) / ".anx" / "peer-network.json"
        self.clock = clock
        self._lock = threading.RLock()

    def _load(self, *, create: bool = False) -> dict:
        try:
            with self.path.open("rb") as f:
                raw = f.read(MAX_STATE + 1)
        except FileNotFoundError:
            if not create:
                raise PeerError("no peer identity") from None
            key = Ed25519PrivateKey.generate()
            state = {"v": VERSION, "private": _b64(key.private_bytes_raw()), "networks": {}}
            self._write(state)
            return state
        if len(raw) > MAX_STATE:
            raise PeerError("peer state is too large")
        state = load_json(raw)
        if state.get("v") != VERSION or not isinstance(state.get("networks"), dict):
            raise PeerError("invalid peer state")
        self._key(state)  # An unreadable key must not be silently replaced.
        return state

    def _write(self, state: dict) -> None:
        raw = _json(state)
        if len(raw) > MAX_STATE:
            raise PeerError("peer state is too large")
        _replace(self.path, raw)

    @staticmethod
    def _key(state: dict) -> Ed25519PrivateKey:
        return Ed25519PrivateKey.from_private_bytes(_unb64(state.get("private"), size=32, maximum=43))

    @staticmethod
    def _net(state: dict, network: str) -> dict:
        if not isinstance(network, str) or network not in state["networks"]:
            raise PeerError("unknown peer network")
        result = state["networks"][network]
        if peer_id(result.get("root")) != network:
            raise PeerError("invalid peer network")
        return result

    def identity(self) -> str:
        with self._lock:
            return public(self._key(self._load(create=True)))

    def create(self, name: str | None = None) -> str:
        label = _name(name) if name is not None else None
        with self._lock:
            state = self._load(create=True)
            key = self._key(state)
            root = public(key)
            network = peer_id(root)
            exists = network in state["networks"]
            if not exists:
                if len(state["networks"]) >= MAX_NETWORKS:
                    raise PeerError("too many peer networks")
                state["networks"][network] = {"root": root, "chain": [], "peers": {}, "invites": {}}
            net = self._net(state, network)
            if label is not None and (not net.get("descriptor") or _network_label(root, net["descriptor"]) != label):
                net["descriptor"] = sign(key, "network_name", {"network": network, "name": label})
                self._write(state)
            elif not exists:
                self._write(state)
            return network

    def invite(self, network: str, contacts: list[str], *, ttl: int = 900, can_invite: bool = False,
               preview: bool = False, device_name: str = "", share_devices: bool = False) -> str:
        if type(ttl) is not int or not 0 < ttl <= MAX_INVITE_LIFETIME or not _contacts(contacts):
            raise PeerError("invalid invitation lifetime or contacts")
        _flag(can_invite)
        _flag(preview)
        _flag(share_devices)
        label = _name(device_name, optional=True)
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            key = self._key(state)
            issuer, permitted = membership(net["root"], net["chain"], public(key))
            if not permitted or len(net["chain"]) >= MAX_CHAIN:
                raise PeerError("issuer has no invitation permission")
            now = int(self.clock())
            invitations = {nonce: value for nonce, value in net["invites"].items() if now < value["expires"]}
            if len(invitations) >= MAX_INVITES:
                raise PeerError("too many active invitations")
            nonce = _b64(secrets.token_bytes(24))
            claims = {"root": net["root"], "issuer": issuer, "chain": net["chain"], "nonce": nonce,
                      "contacts": contacts, "can_invite": can_invite, "issued": now, "expires": now + ttl}
            if preview or net.get("descriptor") or label or share_devices:
                # Optional fingerprints only, no addresses, aliases, grants or state from other devices.
                devices = []
                if share_devices:
                    for row in net["peers"].values():
                        if not row["revoked"] and len(devices) < MAX_PUBLIC_DEVICES:
                            membership(net["root"], row["chain"], row["key"])
                            devices.append(row["chain"])
                claims.update(descriptor=net.get("descriptor"), device_name=label, devices=devices)
                code = "anxp2." + json.dumps(sign(key, "invite_preview", claims), ensure_ascii=False,
                                             separators=(",", ":"), allow_nan=False)
            else:
                code = "anxp1." + _b64(_json(sign(key, "invite", claims)))
            _parse_invite(code, now)  # An overly large delegation/contact set cannot be issued.
            invitations[nonce] = {"digest": hashlib.sha256(code.encode()).hexdigest(), "expires": now + ttl}
            net["invites"] = invitations
            self._write(state)
            return code

    def join_proof(self, code: str) -> dict:
        offer = _parse_invite(code, int(self.clock()))
        with self._lock:
            key = self._key(self._load(create=True))
            return sign(key, "join", {"invite": hashlib.sha256(code.encode()).hexdigest(),
                                      "issuer": offer["issuer"], "member": public(key)})

    def redeem(self, code: str, proof: dict) -> list:
        """Called only over an end-to-end authenticated encrypted transport."""
        now = int(self.clock())
        offer = _parse_invite(code, now)
        member = proof.get("member") if isinstance(proof, dict) else None
        mid = peer_id(member)
        body = verify(proof, member, "join", {"member", "issuer", "invite"})
        digest = hashlib.sha256(code.encode()).hexdigest()
        if body["invite"] != digest or body["issuer"] != offer["issuer"]:
            raise PeerError("wrong invitation proof")
        network = peer_id(offer["root"])
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            key = self._key(state)
            if offer["issuer"] != public(key) or member == public(key):
                raise PeerError("wrong invitation issuer")
            entry = net["invites"].get(offer["nonce"])
            if not entry or entry["digest"] != digest or now >= entry["expires"]:
                raise PeerError("unknown invitation")
            other = net["peers"].get(mid)
            if other and other.get("revoked"):
                raise PeerError("peer is revoked")
            if entry.get("used"):
                if entry["used"] != mid or not other:
                    raise PeerError("invitation already used")
                return copy.deepcopy(other["chain"])   # retry after a lost response
            if other or len(net["peers"]) >= MAX_PEERS:
                raise PeerError("peer already exists or directory is full")
            chain = offer["chain"] + [sign(key, "membership", {
                "network": network, "issuer": public(key), "member": member, "can_invite": offer["can_invite"]})]
            membership(net["root"], chain, member)  # reject cycles and inconsistent chains
            net["peers"][mid] = {"key": member, "chain": chain, "grants": [], "revoked": False}
            entry["used"] = mid
            self._write(state)
            return copy.deepcopy(chain)

    def accept(self, code: str, chain: list) -> str:
        now = int(self.clock())
        offer = _parse_invite(code, now)
        root, issuer = offer["root"], offer["issuer"]
        network = peer_id(root)
        with self._lock:
            state = self._load(create=True)
            if not isinstance(chain, list) or chain[:-1] != offer["chain"] or len(chain) != len(offer["chain"]) + 1:
                raise PeerError("wrong enrollment chain")
            own, can_invite = membership(root, chain, public(self._key(state)))
            if own == issuer or can_invite != offer["can_invite"]:
                raise PeerError("wrong enrollment context")
            existing = state["networks"].get(network)
            if existing is not None:
                if existing["chain"] != chain:
                    raise PeerError("network already exists")
                return network
            if len(state["networks"]) >= MAX_NETWORKS:
                raise PeerError("too many peer networks")
            state["networks"][network] = {
                "root": root, "chain": chain, "invites": {}, "descriptor": offer.get("descriptor"),
                "peers": {peer_id(issuer): {"key": issuer, "chain": offer["chain"], "grants": [],
                                           "revoked": False, "contacts": offer["contacts"]}},
            }
            self._write(state)
            return network

    def grant(self, network: str, peer: str, services: list[str]) -> None:
        if (not isinstance(services, list) or len(services) > len(SERVICES)
                or any(not isinstance(x, str) or x not in SERVICES for x in services)):
            raise PeerError("unsupported peer capability")
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            row = net["peers"].get(peer)
            if row is None or row["revoked"]:
                raise PeerError("unknown or revoked peer")
            row["grants"] = sorted(set(services))
            self._write(state)

    def revoke(self, network: str, peer: str) -> None:
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            row = net["peers"].get(peer)
            if row is None:
                raise PeerError("unknown peer")
            row.update(revoked=True, grants=[], models=[])
            self._write(state)

    def configure_models(self, network: str, models: list[str], peer: str | None = None) -> None:
        from .agents.api.config import MANAGED_ID, parse_kind

        if not isinstance(models, list) or len(models) > MAX_SHARED_MODELS:
            raise PeerError("允许共享的模型数量不对")
        for kind in models:
            parsed = parse_kind(kind)
            if not parsed or MANAGED_ID.fullmatch(parsed[0]):
                raise PeerError("不能通过独立组网共享网关模型")
        chosen = sorted(set(models))
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            if peer is None:
                old_added = net.get("models_added", {})
                net["models_added"] = {kind: old_added.get(kind, int(self.clock())) for kind in chosen}
                net["models"] = chosen
                # Re-sharing a withdrawn model must never resurrect old execution grants.
                for row in net["peers"].values():
                    row["models"] = sorted(set(row.get("models", [])) & set(chosen))
            else:
                row = net["peers"].get(peer) if isinstance(peer, str) else None
                if not row or row["revoked"] or not set(chosen).issubset(net.get("models", [])):
                    raise PeerError("设备已撤销或模型未共享")
                row["models"] = chosen
            self._write(state)

    def model_permissions(self, network: str, sender: str) -> tuple[set[str], set[str], dict]:
        with self._lock:
            net = self._net(self._load(), network)
            row = net["peers"].get(peer_id(sender))
            if not row or row["revoked"]:
                raise PeerError("设备未配对或已撤销")
            membership(net["root"], row["chain"], sender)
            shared = set(net.get("models", []))
            return shared, shared & set(row.get("models", [])), dict(net.get("models_added", {}))

    def grants_for(self, network: str, signer: str) -> set[str]:
        with self._lock:
            net = self._net(self._load(), network)
            row = net["peers"].get(peer_id(signer))
            if not row or row["revoked"]:
                raise PeerError("unknown or revoked peer")
            membership(net["root"], row["chain"], signer)
            return set(row["grants"]) & SERVICES

    def authorize(self, network: str, signer: str, service: str) -> None:
        with self._lock:
            net = self._net(self._load(), network)
            row = net["peers"].get(peer_id(signer))
            if service not in SERVICES or not row or row["revoked"] or service not in row["grants"]:
                raise PeerError("peer capability not granted")
            membership(net["root"], row["chain"], signer)

    def prompt_authority(self, network: str) -> tuple[str, str | None, bool]:
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            own = public(self._key(state))
            membership(net["root"], net["chain"], own)
            return net["root"], peer_id(net["chain"][-1]["issuer"]) if net["chain"] else None, own == net["root"]

    def sign_prompt_book(self, network: str, data: dict) -> dict:
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            key = self._key(state)
            if net["root"] != public(key) or net["chain"] or data.get("scope") != network:
                raise PeerError("only the network root may sign prompt libraries")
            return sign(key, "prompt_book", data)

    def signed_request(self, kind: str, data: dict) -> dict:
        with self._lock:
            state = self._load(create=True)
            key = self._key(state)
            return sign(key, kind, {**data, "sender": public(key)})

    def credentials(self) -> Ed25519PrivateKey:
        """Private credentials for the local TLS implementation only."""
        with self._lock:
            return self._key(self._load(create=True))

    def known_peer(self, network: str, target: str) -> tuple[str, list[str]]:
        with self._lock:
            net = self._net(self._load(), network)
            row = net["peers"].get(target) if isinstance(target, str) else None
            if not row or row["revoked"]:
                raise PeerError("unknown or revoked peer")
            membership(net["root"], row["chain"], row["key"])
            return row["key"], _contacts(row.get("contacts", []))

    def record_contact(self, network: str, signer: str, contacts: list[str]) -> None:
        # Caller has verified a fresh proof of possession from this exact key.
        checked = _contacts(contacts)
        with self._lock:
            state = self._load()
            net = self._net(state, network)
            row = net["peers"].get(peer_id(signer))
            if not row or row["revoked"]:
                raise PeerError("unknown or revoked peer")
            membership(net["root"], row["chain"], signer)
            if row.get("contacts") != checked:
                row["contacts"] = checked
                self._write(state)

    def status(self) -> dict:
        """Safe to expose locally: no keys in private form, codes or invitation nonce ledger."""
        with self._lock:
            try:
                state = self._load()
            except PeerError:
                if not self.path.exists():
                    return {"networks": []}
                raise
            own = public(self._key(state))
            networks = []
            for net_id, net in state["networks"].items():
                _, can_invite = membership(net["root"], net["chain"], own)
                networks.append({"id": net_id, "can_invite": can_invite, "owner": own == net["root"],
                                 "name": _network_label(net["root"], net.get("descriptor")),
                                 "models": list(net.get("models", [])),
                                 "peers": [{"id": mid, "revoked": row["revoked"],
                                            "grants": list(row["grants"]), "models": list(row.get("models", []))}
                                           for mid, row in net["peers"].items()]})
            return {"id": peer_id(own), "networks": networks}
