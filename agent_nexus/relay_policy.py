"""Which devices relay for the others, and for whom (docs/relay-mesh.md, 中转由网关决定). Gateway side.

The owner sets each device to 自动 / 开启 / 关闭 in the console, optionally with the devices allowed
to use it and two limits; the setting lives in the gateway database (``settings.relay_policy``).

A device's role, in this order:

1. its own ``relay.mode: off`` (agent-nexus.json) keeps it out, whatever the gateway says;
2. 关闭 / 开启 here;
3. 自动: its own ``relay.mode: on``, else the gateway's pick: a few eligible devices (a desktop or a
   server, a cone NAT or a public address, at least ``AUTO_MIN_MEMORY_MB``), enough for
   ``max(AUTO_MIN, ceil(online / AUTO_PER))`` relays in all. A device picked stays picked while it is
   online, eligible and needed, so relays do not change every time a device comes and goes.

Devices that manage the role this way announce ``relay/2`` and tell the gateway their own mode,
NAT type and memory in ``links_report``; the reply (and a ``relay_role`` call when the owner changes
something) carries the role and the limits. An older client (``relay/1`` only) relays exactly when
its own mode is on, unless the owner turned it off here.

Relay tickets are only issued through the gateway (``remote_ticket``), so :meth:`RelayPolicy.check`
there is what keeps a device from using a relay that is off or does not serve it.
"""
from __future__ import annotations

import math
from typing import Any

from .features import RELAY, RELAY2, RELAY_UDP

SETTING = "relay_policy"
MODES = ("auto", "on", "off")
#: forms that come and go (or sleep): never picked automatically
MOBILE_FORMS = frozenset({"laptop", "phone", "mobile", "tablet", "headset", "watch"})
MOBILE_PLATFORMS = frozenset({"android", "ios", "ipados"})
AUTO_MIN_MEMORY_MB = 3000
AUTO_MIN, AUTO_PER = 3, 8
#: the relay's own defaults (remote_hub.RELAY_MAX_STREAMS); the owner may set others
DEFAULT_MAX_STREAMS = 32
MAX_ALLOW = 500


#: NAT labels of a device that is reachable as it is (a public address, no NAT in the way): class 0
PUBLIC_LABELS = ("公网", "开放", "Public", "Open", "NAT0", "无 NAT")
#: the relay tiers (relay-tier/1): a cloud relay is one the owner or the device configured to relay, a
#: server, or a device on a public address; every other relay is a home relay (a PC behind a cone NAT
#: the automatic pick chose). Members keep their standing tunnels to cloud relays first (mesh.py).
CLOUD, HOME = "cloud", "home"


def nat_class(label: Any, public: Any = None) -> int | None:
    """0 for a public address (a ``公网`` / ``Public`` ... label, or ``public`` -- the device found
    its reflector mapping on one of its own interfaces); 1-4 from the tunnel agent's NAT label
    (``NAT3 端口限制锥形``); 3 for a cone whose filtering was not measured; None when unknown."""
    if public is True:
        return 0
    if not isinstance(label, str):
        return None
    if label.startswith(PUBLIC_LABELS):
        return 0
    for n in (1, 2, 3, 4):
        if label.startswith(f"NAT{n}"):
            return n
    return 3 if label.startswith("锥形") else None


def clean_setting(value: Any) -> dict:
    """A stored or submitted setting, with anything malformed dropped."""
    value = value if isinstance(value, dict) else {}
    mode = value.get("mode") if value.get("mode") in MODES else "auto"
    allow = value.get("allow")
    if isinstance(allow, list):
        allow = sorted({str(item)[:200] for item in allow if isinstance(item, str) and item.strip()})[:MAX_ALLOW]
    else:
        allow = None

    def limit(key: str, top: int) -> int | None:
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return None
        return max(1, min(top, int(number)))
    return {"mode": mode, "allow": allow, "max_streams": limit("max_streams", 256),
            "max_members": limit("max_members", 1000)}


def _facts(peer: Any) -> dict:
    facts = getattr(peer, "relay_facts", None)
    return facts if isinstance(facts, dict) else {}


def _form(peer: Any) -> tuple[str, str]:
    catalog = getattr(peer, "catalog", None)
    block = catalog.get("device") if isinstance(catalog, dict) else None
    block = block if isinstance(block, dict) else {}
    nested = block.get("device") if isinstance(block.get("device"), dict) else {}
    return (str(block.get("form") or nested.get("form") or "").lower(),
            str(block.get("platform") or nested.get("platform") or "").lower())


def relay_tier(peer: Any, setting: dict | None = None) -> str:
    """``"cloud"`` or ``"home"`` for a device (when it relays): cloud when the owner set it to 开启
    (``setting`` is its stored relay setting) or the device's own ``relay.mode`` is on (被配置了中转的
    设备都算云中转; an older relay/1 client relays only that way), when it is a server, or when it is
    on a public address (NAT class 0)."""
    facts = _facts(peer)
    if (setting or {}).get("mode") == "on" or facts.get("mode") == "on":
        return CLOUD
    features = getattr(peer, "features", ())
    if RELAY in features and RELAY2 not in features:
        return CLOUD  # an older client relays only when its own relay.mode is on: configured, too
    if _form(peer)[0] == "server":
        return CLOUD
    return CLOUD if nat_class(facts.get("nat"), facts.get("public")) == 0 else HOME


def udp_address(peer: Any) -> tuple[str, int] | None:
    """(ip, port) of the device's UDP forwarder for the lane (``relay-udp/1``: it announced the feature and
    reported a public UDP address in ``links_report``), else None."""
    if RELAY_UDP not in getattr(peer, "features", ()):
        return None
    udp = _facts(peer).get("udp")
    if not isinstance(udp, dict):
        return None
    return udp["ip"], udp["port"]


class RelayPolicy:
    def __init__(self, hub: Any, store: Any):
        self.hub, self.store = hub, store
        #: devices the automatic pick chose (kept while they stay online, eligible and needed)
        self.chosen: set[str] = set()
        #: the role payload each device was last told (pushes go only to the ones that changed)
        self.told: dict[str, dict] = {}

    # -- the owner's settings
    def settings(self) -> dict[str, dict]:
        if self.store is None:
            return {}
        try:
            stored = self.store.setting(SETTING)[0]
        except Exception:  # noqa: BLE001 -- a broken row must not take the device list down
            return {}
        return {str(k): clean_setting(v) for k, v in stored.items()} if isinstance(stored, dict) else {}

    def setting(self, agent_id: str, settings: dict | None = None) -> dict:
        return (settings if settings is not None else self.settings()).get(agent_id) or clean_setting(None)

    def set(self, agent_id: str, changes: Any) -> dict:
        """Merge ``changes`` (mode / allow / max_streams / max_members) into the device's setting."""
        if not isinstance(changes, dict):
            raise ValueError("relay must be an object with mode, allow, max_streams or max_members")
        if "mode" in changes and changes["mode"] not in MODES:
            raise ValueError("relay.mode must be auto, on or off")
        if "allow" in changes and changes["allow"] is not None and not isinstance(changes["allow"], list):
            raise ValueError("relay.allow must be a list of device ids or null (every device)")
        settings = self.settings()
        merged = clean_setting({**self.setting(agent_id, settings), **changes})
        if merged == clean_setting(None):
            settings.pop(agent_id, None)
        else:
            settings[agent_id] = merged
        self.store.set_setting(SETTING, settings)
        return merged

    def forget(self, agent_id: str) -> None:
        settings = self.settings()
        if settings.pop(agent_id, None) is not None:
            self.store.set_setting(SETTING, settings)
        self.chosen.discard(agent_id)
        self.told.pop(agent_id, None)

    # -- what devices say about themselves
    @staticmethod
    def managed(peer: Any) -> bool:
        return RELAY2 in getattr(peer, "features", ())

    facts = staticmethod(_facts)
    form = staticmethod(_form)

    def eligible(self, peer: Any) -> bool:
        """自动 may pick it: always on, easy to reach, memory to spare."""
        facts = self.facts(peer)
        form, platform = self.form(peer)
        memory = facts.get("memory_mb")
        nat = nat_class(facts.get("nat"), facts.get("public"))
        # a server whose NAT label is not one we know is still a server (relay_tier calls it cloud)
        reachable = nat in (0, 1, 2, 3) or (nat is None and form == "server")
        return (form not in MOBILE_FORMS and platform not in MOBILE_PLATFORMS and reachable
                and isinstance(memory, (int, float)) and memory >= AUTO_MIN_MEMORY_MB)

    def _rank(self, agent_id: str) -> tuple:
        """Cloud tier first (a server or a public address: automatic picks never have mode on), then
        servers, the better NAT, more memory."""
        peer = self.hub.peers.get(agent_id)
        facts = self.facts(peer)
        form, _ = self.form(peer)
        nat = nat_class(facts.get("nat"), facts.get("public"))
        return (relay_tier(peer) != CLOUD, form != "server", 9 if nat is None else nat,
                -(facts.get("memory_mb") or 0), agent_id)

    # -- roles
    def roles(self, settings: dict | None = None) -> dict[str, bool]:
        """Every online device -> whether it relays now (updates the automatic pick)."""
        settings = self.settings() if settings is None else settings
        roles: dict[str, bool] = {}
        candidates: list[str] = []
        for agent_id, peer in list(self.hub.peers.items()):
            mode = self.setting(agent_id, settings)["mode"]
            if not self.managed(peer):
                roles[agent_id] = RELAY in getattr(peer, "features", ()) and mode != "off"
                continue
            local = self.facts(peer).get("mode")
            if local == "off" or mode == "off":
                roles[agent_id] = False
            elif mode == "on" or local == "on":
                roles[agent_id] = True
            else:
                roles[agent_id] = False
                if self.eligible(peer):
                    candidates.append(agent_id)
        slots = max(AUTO_MIN, math.ceil(len(self.hub.peers) / AUTO_PER)) - sum(roles.values())
        # a pick stays picked over a fresh candidate of its own tier or a worse one; a fresh cloud-tier one
        # (a server that came online after the home PCs, a VPS found public later) displaces home-tier picks
        def order(agent_id: str) -> tuple:
            rank = self._rank(agent_id)
            return (rank[0], agent_id not in self.chosen, rank)
        picked = sorted(candidates, key=order)[:max(0, slots)]
        self.chosen = set(picked)
        for agent_id in picked:
            roles[agent_id] = True
        return roles

    def allowed(self, relay_id: str, caller: str, settings: dict | None = None) -> bool:
        allow = self.setting(relay_id, settings)["allow"]
        return allow is None or caller in allow

    def check(self, relay_id: str, caller: str) -> str | None:
        """Why ``caller`` may not have a relay ticket from ``relay_id`` (None: it may)."""
        settings = self.settings()
        if not self.roles(settings).get(relay_id):
            return "not_relay: 对方现在不是中转设备"
        if not self.allowed(relay_id, caller, settings):
            return "relay_denied: 这台中转设备没有为你开放"
        return None

    def payload(self, agent_id: str, role: bool, settings: dict | None = None) -> dict:
        """What the device is told: its role and the limits it enforces."""
        setting = self.setting(agent_id, settings)
        return {"relay": bool(role), "max_streams": setting["max_streams"] or DEFAULT_MAX_STREAMS,
                "max_members": setting["max_members"]}

    def changed(self) -> list[tuple[Any, dict]]:
        """(peer, payload) for every relay/2 device whose role or limits changed since it was told."""
        settings = self.settings()
        out = []
        for agent_id, role in self.roles(settings).items():
            peer = self.hub.peers.get(agent_id)
            if peer is None or not self.managed(peer) or getattr(peer, "relay_facts", None) is None:
                continue  # one that has not reported yet learns its role from its first report's reply
            payload = self.payload(agent_id, role, settings)
            if self.told.get(agent_id) != payload:
                out.append((peer, payload))
        for gone in [a for a in self.told if a not in self.hub.peers]:
            self.told.pop(gone, None)
        return out

    def describe(self, agent_id: str, peer: Any, roles: dict, settings: dict) -> dict:
        """The console's fields for one device."""
        setting = self.setting(agent_id, settings)
        facts = self.facts(peer) if peer is not None else {}
        managed = peer is not None and self.managed(peer)
        role = bool(roles.get(agent_id))
        load = None
        if role and managed and isinstance(facts.get("members"), list):
            load = {"streams": facts.get("streams") if isinstance(facts.get("streams"), int) else 0,
                    "members": [str(m)[:200] for m in facts["members"][:200]]}
        return {"relay_on": role, "relay_mode": setting["mode"], "relay_allow": setting["allow"],
                "relay_max_streams": setting["max_streams"], "relay_max_members": setting["max_members"],
                "relay_managed": managed, "relay_local": facts.get("mode") if managed else None,
                "relay_capable": peer is not None and (managed or RELAY in getattr(peer, "features", ())),
                "relay_load": load,
                # relay-tier/1: members keep standing tunnels to cloud relays first (mesh.py); None when it
                # does not relay now
                "relay_tier": relay_tier(peer, setting) if role and peer is not None else None,
                # relay-udp/1: a cloud relay that runs the lane's UDP forwarder (udp_relay.py)
                "relay_udp": bool(role and peer is not None and relay_tier(peer, setting) == CLOUD
                                  and udp_address(peer) is not None)}


def clean_report(value: Any) -> dict | None:
    """``links_report``'s ``relay`` object from a relay/2 device."""
    if not isinstance(value, dict):
        return None
    out: dict = {}
    if value.get("mode") in MODES:
        out["mode"] = value["mode"]
    if isinstance(value.get("nat"), str):
        out["nat"] = value["nat"][:80]
    if value.get("public") is True:  # its reflector mapping is one of its own interface addresses
        out["public"] = True
    for key in ("memory_mb", "streams"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and 0 <= number < 10**9:
            out[key] = number
    if isinstance(value.get("members"), list):
        out["members"] = [m[:200] for m in value["members"][:500] if isinstance(m, str)]
    udp = value.get("udp")  # relay-udp/1: its UDP forwarder's public address
    if isinstance(udp, dict) and isinstance(udp.get("ip"), str) and isinstance(udp.get("port"), int) \
            and not isinstance(udp.get("port"), bool) and 0 < udp["port"] < 65536:
        import ipaddress
        try:
            address = ipaddress.ip_address(udp["ip"])
        except ValueError:
            address = None
        if address is not None and address.version == 4 and not (address.is_unspecified or address.is_multicast):
            out["udp"] = {"ip": str(address), "port": udp["port"]}
    return out
