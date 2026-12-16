"""UDP forwarder on a cloud relay (``relay-udp/1``): the UDP media lane's relay candidate.

A lane (lane.py) between two cores that cannot reach each other over UDP -- a symmetric NAT, a
phone hotspot -- goes through a cloud relay instead. The relay runs one UDP socket (``relay.udp_port``,
45760 by default) and forwards lane packets by their cleartext ``sid`` without decrypting them (it
holds no lane key; lane_wire's header is the AEAD's associated data, so it cannot change them either).

Allocation (no new tunnel): the viewer core asks the gateway (``hub_call relay_udp_alloc``); the gateway
checks the relay policy and calls the relay over its live ingress WebSocket (``relay_udp_alloc``) with
the *scope*: the addresses the gateway knows for the two devices. The relay answers ``{ip, port, key,
ttl}``; ``key`` (the allocation key, 32 random bytes) travels to the host inside the end-to-end
``lane-hello``.

Binding: each end sends ``BIND`` datagrams (lane_wire.pack_bind: HMAC-SHA256(key, sid|role|expiry)
truncated to 16 bytes, unsealed) from its lane socket. A valid BIND from an address in the role's
scope binds (or re-binds: NAT rebinding) that role's address for the sid. The ends re-BIND every
REBIND seconds. Then a lane packet ``(sid, dir)`` that comes from the bound address of ``dir`` goes to
the bound address of the other role; anything else -- an unknown sid, an unbound or other source, a
forged or expired BIND -- is dropped without an answer, so the relay is no open proxy and no reflector.

Limits: RATE_BPS and RATE_PPS per allocation (token buckets, both directions together), IDLE_TTL
without a forwarded packet or a valid BIND (UNBOUND_TTL for one nobody bound yet), at most ``max_allocs``
allocations and at most PER_OWNER for one caller (the gateway names it: ``owner``). A role already bound
moves to another address only for a BIND with a later expiry than the last one taken (a BIND replayed
from another port of a scoped address cannot redirect the lane). BINDs for an unknown sid cost HMACs, so
they are counted per source address -- and only from an address some allocation is scoped to.

:class:`RelayCore` is pure (time passed in); :class:`UdpRelay` runs it on an asyncio socket and also
asks the gateway's reflector for the socket's public mapping (``public``).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import logging
import secrets
import socket
import time
from dataclasses import dataclass, field

from . import lane_wire as lw

log = logging.getLogger(__name__)

FEATURE = "relay-udp/1"
PORT = 45760
IDLE_TTL = 30.0
#: an allocation no end has bound yet goes after this (the gateway's callers cannot hold slots by asking)
UNBOUND_TTL = 10.0
#: allocations one caller (the gateway's ``owner``) may hold on this relay at once
PER_OWNER = 8
REBIND = 10.0
MAX_ALLOCS = 64
RATE_BPS = 40_000_000
RATE_PPS = 5000
BURST = 0.25  # seconds of rate a bucket holds
#: a BIND may not claim an expiry further ahead than this (unix seconds): tokens stay short-lived
EXPIRY_AHEAD_MAX = 600
#: BINDs for a sid no allocation holds yet, per second and source address (each costs an HMAC per
#: allocation scoped to that address; addresses no allocation is scoped to cost nothing and are refused)
UNKNOWN_BINDS_PER_S = 20
_UNKNOWN_SOURCES_MAX = 1024
ROLES = {"host": lw.H2V, "viewer": lw.V2H}


class RelayFull(Exception):
    """No allocation left (``max_allocs``)."""


def clean_scope(value) -> dict[int, frozenset[str]] | None:
    """``{"host": [ip...], "viewer": [ip...]}`` from the gateway -> dir -> addresses; None when a role has no
    valid address (an allocation nobody could bind)."""
    if not isinstance(value, dict):
        return None
    out: dict[int, frozenset[str]] = {}
    for name, direction in ROLES.items():
        ips = set()
        for item in (value.get(name) or [])[:16] if isinstance(value.get(name), list) else []:
            if not isinstance(item, str):
                continue
            try:
                address = ipaddress.ip_address(item)
            except ValueError:
                continue
            if address.version == 6 and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if not (address.is_unspecified or address.is_multicast):
                ips.add(str(address))
        if not ips:
            return None
        out[direction] = frozenset(ips)
    return out


@dataclass
class Allocation:
    id: str
    key: bytes
    scope: dict[int, frozenset[str]]
    created: float
    last: float
    sid: int | None = None
    bound: dict[int, tuple[str, int]] = field(default_factory=dict)
    #: dir -> the expiry of the last BIND taken for it (a move to another address needs a later one)
    bind_expiry: dict[int, int] = field(default_factory=dict)
    owner: str | None = None
    bytes_tokens: float = RATE_BPS / 8 * BURST
    pkt_tokens: float = RATE_PPS * BURST
    tokens_at: float = 0.0
    forwarded: int = 0
    dropped: int = 0

    def allow(self, size: int, now: float, rate_bps: float, rate_pps: float) -> bool:
        """Take one packet of ``size`` bytes from the buckets (False: over the cap, dropped)."""
        elapsed = max(0.0, now - self.tokens_at)
        self.tokens_at = now
        self.bytes_tokens = min(rate_bps / 8 * BURST, self.bytes_tokens + elapsed * rate_bps / 8)
        self.pkt_tokens = min(rate_pps * BURST, self.pkt_tokens + elapsed * rate_pps)
        if self.bytes_tokens < size or self.pkt_tokens < 1:
            return False
        self.bytes_tokens -= size
        self.pkt_tokens -= 1
        return True


class RelayCore:
    """The forwarder's state (sans-IO): ``allocate``, ``on_datagram`` -> what to send, ``expire``."""

    def __init__(self, *, max_allocs: int = MAX_ALLOCS, idle_ttl: float = IDLE_TTL, rate_bps: float = RATE_BPS,
                 rate_pps: float = RATE_PPS):
        self.max_allocs = max_allocs
        self.idle_ttl = idle_ttl
        self.unbound_ttl = min(UNBOUND_TTL, idle_ttl)
        self.rate_bps = rate_bps
        self.rate_pps = rate_pps
        self.allocs: dict[str, Allocation] = {}
        self.by_sid: dict[int, Allocation] = {}
        #: source ip -> (tokens, when) for BINDs of an unknown sid
        self.unknown: dict[str, tuple[float, float]] = {}
        self.stats = {"forwarded": 0, "dropped": 0, "binds": 0, "refused_binds": 0}

    def allocate(self, scope: dict[int, frozenset[str]], now: float, owner: str | None = None) -> Allocation:
        self.expire(now)
        if len(self.allocs) >= self.max_allocs:
            raise RelayFull(f"this relay already forwards {self.max_allocs} lanes")
        if owner is not None and sum(1 for a in self.allocs.values() if a.owner == owner) >= PER_OWNER:
            raise RelayFull(f"this caller already holds {PER_OWNER} allocations here")
        alloc = Allocation(secrets.token_hex(8), secrets.token_bytes(32), scope, now, now,
                           bytes_tokens=self.rate_bps / 8 * BURST, pkt_tokens=self.rate_pps * BURST, tokens_at=now,
                           owner=owner)
        self.allocs[alloc.id] = alloc
        return alloc

    def release(self, alloc: Allocation) -> None:
        self.allocs.pop(alloc.id, None)
        if alloc.sid is not None and self.by_sid.get(alloc.sid) is alloc:
            self.by_sid.pop(alloc.sid, None)

    def expire(self, now: float) -> int:
        """Drop allocations idle for ``idle_ttl``; how many went."""
        gone = [a for a in self.allocs.values()
                if now - a.last >= (self.idle_ttl if a.bound else self.unbound_ttl)]
        for alloc in gone:
            log.info("relay udp: allocation %s expired (%d forwarded, %d dropped)", alloc.id, alloc.forwarded,
                     alloc.dropped)
            self.release(alloc)
        return len(gone)

    def _bind(self, data: bytes, addr: tuple[str, int], header: lw.Header, now: float, unix: int) -> None:
        if header.pseq > unix + EXPIRY_AHEAD_MAX:
            self.stats["refused_binds"] += 1
            return
        role = header.dir
        known = self.by_sid.get(header.sid)
        # only from the addresses the gateway gave for this role (no reflection to others): a cheap filter
        # before any HMAC, so a source no allocation is scoped to costs nothing and spends nobody's budget
        candidates = [a for a in ([known] if known is not None else self.allocs.values())
                      if addr[0] in a.scope.get(role, ())]
        if not candidates:
            self.stats["refused_binds"] += 1
            return
        if known is None and not self._unknown_budget(addr[0], now):
            self.stats["refused_binds"] += 1
            return
        for alloc in candidates:
            if lw.verify_bind(alloc.key, data, unix) is None:
                continue
            if alloc.sid != header.sid:  # the first lane on this allocation, or a new negotiation on it
                if alloc.sid is not None and self.by_sid.get(alloc.sid) is alloc:
                    self.by_sid.pop(alloc.sid, None)
                alloc.sid, alloc.bound, alloc.bind_expiry = header.sid, {}, {}
                self.by_sid[header.sid] = alloc
            expiry = header.pseq
            if alloc.bound.get(role) != addr:
                if role in alloc.bound and expiry <= alloc.bind_expiry.get(role, -1):
                    break  # a move needs a BIND newer than the last one taken: not a replay of an old one
                log.info("relay udp: allocation %s %s bound at %s:%d", alloc.id,
                         "host" if role == lw.H2V else "viewer", *addr)
            alloc.bind_expiry[role] = max(expiry, alloc.bind_expiry.get(role, -1))
            alloc.bound[role] = addr
            alloc.last = now
            self.stats["binds"] += 1
            return
        self.stats["refused_binds"] += 1

    def _unknown_budget(self, ip: str, now: float) -> bool:
        """Take one from ``ip``'s budget of BINDs for an unknown sid (False: spent)."""
        tokens, at = self.unknown.get(ip, (float(UNKNOWN_BINDS_PER_S), now))
        tokens = min(float(UNKNOWN_BINDS_PER_S), tokens + max(0.0, now - at) * UNKNOWN_BINDS_PER_S)
        if ip not in self.unknown and len(self.unknown) >= _UNKNOWN_SOURCES_MAX:
            # forget the sources whose budget is whole again (they cost nothing), else the oldest
            full = [k for k, (t, a) in self.unknown.items() if t + (now - a) * UNKNOWN_BINDS_PER_S >= UNKNOWN_BINDS_PER_S]
            for k in full or [next(iter(self.unknown))]:
                self.unknown.pop(k, None)
        if tokens < 1:
            self.unknown[ip] = (tokens, now)
            return False
        self.unknown[ip] = (tokens - 1, now)
        return True

    def on_datagram(self, data: bytes, addr, now: float, unix: int | None = None) -> list[tuple[bytes, tuple]]:
        """What to send for a datagram that came from ``addr``: [(packet, destination)] or nothing."""
        header = lw.parse_header(data)
        if header is None:
            return []
        addr = (str(addr[0]), int(addr[1]))
        if header.ptype == lw.BIND:
            self._bind(bytes(data), addr, header, now, int(time.time()) if unix is None else unix)
            return []
        alloc = self.by_sid.get(header.sid)
        if alloc is None or alloc.bound.get(header.dir) != addr:
            self.stats["dropped"] += 1
            return []
        dest = alloc.bound.get(1 - header.dir)
        if dest is None or not alloc.allow(len(data), now, self.rate_bps, self.rate_pps):
            alloc.dropped += 1
            self.stats["dropped"] += 1
            return []
        alloc.last = now
        alloc.forwarded += 1
        self.stats["forwarded"] += 1
        return [(bytes(data), dest)]

    def summary(self) -> dict:
        return {"allocations": len(self.allocs), "lanes": sum(1 for a in self.allocs.values() if len(a.bound) == 2),
                **self.stats}


# --------------------------------------------------------------------------- on a socket

class _Proto(asyncio.DatagramProtocol):
    def __init__(self, relay: UdpRelay):
        self.relay = relay

    def datagram_received(self, data, addr):
        self.relay.received(data, addr)

    def error_received(self, exc):
        pass


class UdpRelay:
    """The forwarder on one UDP socket. ``public``: (ip, port) others reach it at, once known
    (:meth:`discover`), else None -- the relay then offers no allocations."""

    def __init__(self, core: RelayCore | None = None):
        self.core = core or RelayCore()
        self.transport = None
        self.port = 0
        self.public: tuple[str, int] | None = None
        #: the reflector saw one of this machine's own interface addresses: a public address (NAT class 0)
        self.on_public_interface = False
        self.reflects: dict[str, asyncio.Future] = {}
        self.sweeper: asyncio.Task | None = None
        self.closed = False

    @classmethod
    async def start(cls, host: str = "0.0.0.0", port: int = PORT, *, core: RelayCore | None = None) -> UdpRelay:
        relay = cls(core)
        loop = asyncio.get_running_loop()
        relay.transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(relay), local_addr=(host, port))
        relay.port = relay.transport.get_extra_info("sockname")[1]
        sock = relay.transport.get_extra_info("socket")
        if sock is not None:
            for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, option, 4 << 20)
        relay.sweeper = loop.create_task(relay._sweep())
        log.info("relay udp: forwarder listening on UDP %d", relay.port)
        return relay

    async def _sweep(self) -> None:
        while not self.closed:
            await asyncio.sleep(5)
            self.core.expire(time.monotonic())

    def received(self, data: bytes, addr) -> None:
        if data[:1] == b"{":
            self._reflected(data)
            return
        for packet, dest in self.core.on_datagram(data, addr, time.monotonic()):
            with contextlib.suppress(OSError, ValueError, TypeError):
                self.transport.sendto(packet, dest)

    def allocate(self, scope_value, ttl: float | None = None, owner: str | None = None) -> dict:
        """The gateway's ``relay_udp_alloc``: {ip, port, key (base64), ttl, alloc}. Raises ValueError for a
        bad scope, RelayFull, or LookupError while the public address is unknown."""
        if self.public is None or self.closed:
            raise LookupError("this relay has no public UDP address")
        scope = clean_scope(scope_value)
        if scope is None:
            raise ValueError("the allocation needs an address for the host and for the viewer")
        alloc = self.core.allocate(scope, time.monotonic(), owner=owner[:128] if isinstance(owner, str) else None)
        return {"ip": self.public[0], "port": self.public[1], "key": base64.b64encode(alloc.key).decode("ascii"),
                "ttl": int(self.core.idle_ttl), "alloc": alloc.id}

    # -- the public address, from the gateway's reflector (MUXI-REFLECT/1)
    def _reflected(self, data: bytes) -> None:
        try:
            body = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(body, dict):
            return
        future = self.reflects.get(str(body.get("nonce")))
        ip, port = body.get("ip"), body.get("port")
        if future is not None and not future.done() and isinstance(ip, str) and isinstance(port, int) \
                and not isinstance(port, bool) and 0 < port < 65536:
            future.set_result((ip, port))

    async def reflect(self, addr, timeout: float = 1.0):
        nonce = "relay." + secrets.token_hex(8)
        future = asyncio.get_running_loop().create_future()
        self.reflects[nonce] = future
        try:
            for _ in range(2):
                with contextlib.suppress(OSError, ValueError, TypeError):
                    self.transport.sendto(b"MUXI-REFLECT/1 " + nonce.encode("ascii"), addr)
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout / 2)
                except TimeoutError:
                    continue
            return None
        finally:
            self.reflects.pop(nonce, None)

    async def discover(self, reflectors, local_ips=None) -> tuple[str, int] | None:
        """Ask the gateway's reflectors (UDP 45701, 45702) what this socket maps to. The forwarder is public
        when both see the same address with this socket's own port (a public interface, or a 1:1 NAT as
        on most cloud servers); behind a NAT that changes the port it offers nothing."""
        from . import lane_punch as lp
        local = set(local_ips if local_ips is not None else (ip for _, ip in lp.local_addresses()))
        for host in lp.reflector_addresses(reflectors)[:2]:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET,
                                                                     type=socket.SOCK_DGRAM)
            except OSError:
                continue
            if not infos:
                continue
            ip = infos[0][4][0]
            answers = [a for a in await asyncio.gather(*(self.reflect((ip, p)) for p in lp.REFLECTOR_PORTS)) if a]
            if not answers:
                continue
            mapped = set(answers)
            if len(mapped) == 1 and answers[0][1] == self.port:
                self.public = answers[0]
                self.on_public_interface = answers[0][0] in local
                log.info("relay udp: public at %s:%d", *self.public)
            else:
                self.public = None
                log.info("relay udp: not offered (the NAT maps UDP %d to %s)", self.port,
                         ", ".join(f"{a}:{b}" for a, b in sorted(mapped)))
            return self.public
        return None

    def close(self) -> None:
        self.closed = True
        if self.sweeper is not None:
            self.sweeper.cancel()
        if self.transport is not None:
            self.transport.close()
