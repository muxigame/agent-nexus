"""UDP media lane: candidates and connectivity checks (ICE-lite, the viewer controlling).

Each side of a lane owns one UDP socket (the process's ``lane.LaneEndpoint``); a candidate is an
address at which the *other* side may reach that socket:

* ``host``  -- a local IPv4 interface address (``host6``: a global IPv6 one);
* ``srflx`` -- the address the gateway's reflector (``MUXI-REFLECT/1``, UDP 45701/45702) saw the
  socket's packets come from. Two reflector ports that saw two different mappings mean a symmetric
  NAT: the candidate is ``srflx-sym`` (rarely punchable; a relay (WP7) is preferred);
* ``relay`` -- a cloud relay's forwarder (udp_relay.py, ``relay-udp/1``): the same address for both
  sides; the viewer core gets an allocation through the gateway and passes it (:class:`Relay`: the
  address and the allocation key) to the host in the E2E ``lane-hello``; both ends BIND their lane
  socket there and the relay forwards by sid.

Candidates travel in the E2E ``lane-hello`` / ``lane-offer`` messages as ``[kind, ip, port,
priority]``; at most MAX_CANDIDATES. ``Checker`` sends sealed PROBEs to every candidate of the peer
every CHECK_INTERVAL for CHECK_WINDOW (best first: host, v6, srflx, relay) and validates a pair only
when an authenticated PONG names its token; after the window, the candidates better than the best
validated one are probed again every RECHECK_INTERVAL, so a better path that appears later (a
direct pair after a relay, a LAN after a restart) is found and taken mid-stream (``lane-use``).

Everything here except :func:`gather` is pure (no sockets, time passed in).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
import secrets
import socket
from dataclasses import dataclass

from . import lane_wire as lw

log = logging.getLogger(__name__)

MAX_CANDIDATES = 16
#: host candidates kept per side: a PC with Hyper-V / WSL / VPN / container adapters lists a dozen or more
#: addresses, and without a cap they fill MAX_CANDIDATES and push the server-reflexive one (the one that
#: crosses NATs) off the end of the list
MAX_HOST_CANDIDATES = 8
CHECK_INTERVAL = 0.05
CHECK_WINDOW = 3.0
RECHECK_INTERVAL = 1.0
REFLECTOR_PORTS = (45701, 45702)
REFLECT_TIMEOUT = 1.0
#: kind -> priority band (higher is tried first and preferred)
KIND_RANK = {"host": 4000, "host6": 3000, "srflx": 2000, "srflx-sym": 1500, "relay": 1000}
KINDS = frozenset(KIND_RANK)
#: the datagram bridge of the peer tunnel (a loopback address) when the video goes next to QUIC in one punched
#: hole, under one sliding-window code: it works already, and one pacer serves the video and everything else --
#: only the same network is better. With an older peer every packet there is a reliable, congestion controlled
#: QUIC stream, so loss turns into delay -- below every direct pair, above a cloud relay
RAW_TUNNEL_RANK = KIND_RANK["srflx"] + 500
TUNNEL_RANK = KIND_RANK["srflx-sym"] - 100
#: the pair id a keepalive / latency probe on the pair in use carries (not a candidate index)
KEEPALIVE_PAIR = 0xFFFF


@dataclass(frozen=True)
class Candidate:
    kind: str
    ip: str
    port: int
    priority: int

    @property
    def addr(self) -> tuple[str, int]:
        return self.ip, self.port

    def wire(self) -> list:
        return [self.kind, self.ip, self.port, self.priority]


@dataclass(frozen=True)
class Relay:
    """A cloud relay's UDP forwarder allocated for one lane: where it is and the allocation key the BINDs
    are signed with (lane_wire.pack_bind)."""
    ip: str
    port: int
    key: bytes

    @property
    def addr(self) -> tuple[str, int]:
        return self.ip, self.port

    def candidate(self) -> Candidate:
        return Candidate("relay", self.ip, self.port, KIND_RANK["relay"])

    def wire(self) -> dict:
        return {"ip": self.ip, "port": self.port, "key": base64.b64encode(self.key).decode("ascii")}


def parse_relay(value) -> Relay | None:
    """A :class:`Relay` from ``{ip, port, key (base64 of 32 bytes)}`` (the allocation, or a lane-hello's
    ``relay``); None for anything malformed."""
    if not isinstance(value, dict):
        return None
    ip, port, key = value.get("ip"), value.get("port"), value.get("key")
    if not (isinstance(ip, str) and len(ip) <= 64 and isinstance(port, int) and not isinstance(port, bool)
            and 0 < port < 65536 and isinstance(key, str) and len(key) <= 64):
        return None
    try:
        address = ipaddress.ip_address(ip)
        raw = base64.b64decode(key, validate=True)
    except (ValueError, binascii.Error):
        return None
    if address.version != 4 or address.is_unspecified or address.is_multicast or len(raw) != 32:
        return None
    return Relay(str(address), port, raw)


def _private(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def parse_candidates(items, mode: str = "on") -> list[Candidate]:
    """The peer's candidates from a lane message, checked; ``mode`` "lan": only host candidates on
    private, loopback or link-local addresses. Malformed entries are dropped, never raised on."""
    out: list[Candidate] = []
    if not isinstance(items, list):
        return out
    for item in items[:MAX_CANDIDATES]:
        if not (isinstance(item, list) and len(item) == 4):
            continue
        kind, ip, port, priority = item
        if kind not in KINDS or not isinstance(ip, str) or len(ip) > 64:
            continue
        if not (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536):
            continue
        if not (isinstance(priority, int) and not isinstance(priority, bool) and 0 <= priority < 1 << 31):
            continue
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if address.is_multicast or address.is_unspecified:
            continue
        if (kind == "host" and address.version != 4) or (kind == "host6" and address.version != 6):
            continue
        if mode == "lan" and not (kind in ("host", "host6") and _private(ip)):
            continue
        out.append(Candidate(kind, str(address), port, priority))
    return sorted(out, key=lambda c: -c.priority)


def local_addresses(include_loopback: bool = False) -> list[tuple[int, str]]:
    """(family, address) of this machine's interfaces: IPv4, and global IPv6 (a link-local one needs
    a scope id that means nothing to the peer)."""
    found: list[tuple[int, str]] = []
    primary = _primary_address()
    if primary:  # the default route's source address first: it ranks highest among the host candidates
        found.append((socket.AF_INET, primary))
    try:
        import psutil
        try:
            stats = psutil.net_if_stats()
        except Exception:  # noqa: BLE001 -- no stats: every interface counts as up
            stats = {}
        for name, addrs in psutil.net_if_addrs().items():
            if name in stats and not stats[name].isup:
                continue  # a disconnected adapter keeps its address on some systems
            for item in addrs:
                if item.family in (socket.AF_INET, socket.AF_INET6):
                    found.append((item.family, item.address.split("%", 1)[0]))
    except Exception:  # noqa: BLE001 -- no psutil (or no permission): the primary address at least
        pass
    out, seen = [], set()
    for family, ip in found:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if address.is_unspecified or address.is_multicast or (address.is_loopback and not include_loopback):
            continue
        if address.version == 6 and (address.is_link_local or address.ipv4_mapped is not None):
            continue
        if ip not in seen:
            seen.add(ip)
            out.append((family, str(address)))
    return out


def _primary_address() -> str | None:
    """The IPv4 source address of the default route (nothing is sent), None without one."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return None


def host_candidates(port: int, port6: int | None, addresses=None) -> list[Candidate]:
    """Host candidates for the endpoint's ports; private IPv4 ranks above public, link-local last."""
    addresses = local_addresses() if addresses is None else addresses
    out: list[Candidate] = []
    for index, (family, ip) in enumerate(addresses):
        if family == socket.AF_INET:
            address = ipaddress.ip_address(ip)
            bonus = 0 if address.is_link_local else 200 if address.is_private else 100
            out.append(Candidate("host", ip, port, KIND_RANK["host"] + bonus - min(index, 99)))
        elif port6:
            out.append(Candidate("host6", ip, port6, KIND_RANK["host6"] - min(index, 99)))
    if len(out) <= MAX_HOST_CANDIDATES:
        return out
    # the first address (local_addresses puts the default route's there) is always kept
    rest = sorted(out[1:], key=lambda c: -c.priority)[:MAX_HOST_CANDIDATES - 1]
    return [out[0], *rest]


def reflector_addresses(reflectors) -> list[str]:
    """Hosts from the p2p configuration's ``reflectors`` (``host`` or ``host:port``; the port is ignored:
    the lane asks REFLECTOR_PORTS)."""
    hosts = []
    for item in reflectors or []:
        if not isinstance(item, str) or not item.strip():
            continue
        text = item.strip()
        if text.startswith("["):  # [v6]:port
            text = text[1:].split("]", 1)[0]
        elif text.count(":") == 1:
            text = text.split(":", 1)[0]
        if text and text not in hosts:
            hosts.append(text)
    return hosts


async def gather(endpoint, mode: str, reflectors=(), addresses=None) -> list[Candidate]:
    """This side's candidates for ``endpoint`` (a lane.LaneEndpoint): host ones always, server-reflexive
    ones with ``mode`` "on" from the first reflector that answers (both ports at once)."""
    cands = host_candidates(endpoint.port, endpoint.port6, addresses)
    if mode == "lan":
        return [c for c in cands if _private(c.ip)][:MAX_CANDIDATES]
    for host in reflector_addresses(reflectors)[:2]:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET,
                                                                 type=socket.SOCK_DGRAM)
        except OSError:
            continue
        if not infos:
            continue
        ip = infos[0][4][0]
        answers = await asyncio.gather(*(endpoint.reflect((ip, port), REFLECT_TIMEOUT) for port in REFLECTOR_PORTS))
        mapped = [a for a in answers if a is not None]
        if not mapped:
            continue
        kind = "srflx-sym" if len(set(mapped)) > 1 else "srflx"
        known = {c.addr for c in cands}
        for m_ip, m_port in dict.fromkeys(mapped):
            if (m_ip, m_port) not in known:
                cands.append(Candidate(kind, m_ip, m_port, KIND_RANK[kind]))
        break
    return sorted(cands, key=lambda c: -c.priority)[:MAX_CANDIDATES]


# --------------------------------------------------------------------------- checks

@dataclass
class Valid:
    addr: tuple[str, int]
    rtt: float
    at: float


class Checker:
    """Connectivity checks to the peer's candidates (pure: ``poll(now)`` gives the PROBEs to send).

    ``seal(msg) -> bytes`` seals one lane message (the side's LaneCipher; PROBE and PONG take the checks'
    own pseq sequence, so a probe that never arrives is no gap in the media's). Each candidate's PROBE carries its index as the pair id and this checker's token; a PONG
    with both validates that pair (``on_pong``), its round trip the PROBE's own."""

    def __init__(self, seal, gen: int, remote: list[Candidate], now: float, *, window: float = CHECK_WINDOW,
                 interval: float = CHECK_INTERVAL, recheck: float = RECHECK_INTERVAL):
        self.seal = seal
        self.gen = gen & 0xFF
        self.remote = list(remote)[:MAX_CANDIDATES]
        self.started = now
        self.window = window
        self.interval = interval
        self.recheck = recheck
        self.token = secrets.randbits(32)
        self.valid: dict[int, Valid] = {}
        self.next_at = now
        self.sent = 0

    def kick(self, now: float) -> None:
        """Check the unvalidated candidates densely again from ``now`` (another window): something changed
        that may have opened a better path (the direct tunnel to the peer just got through)."""
        self.started = now
        self.next_at = now

    def in_window(self, now: float) -> bool:
        return now - self.started < self.window

    def best(self, skip=()) -> int | None:
        """The validated pair of the highest priority not in ``skip`` (None: none yet)."""
        return max((i for i in self.valid if i not in skip), key=lambda i: (self.remote[i].priority, -i), default=None)

    def _due(self, now: float) -> list[int]:
        if self.in_window(now):
            return [i for i in range(len(self.remote)) if i not in self.valid]
        best = self.best()
        floor = self.remote[best].priority if best is not None else -1
        return [i for i in range(len(self.remote)) if i not in self.valid and self.remote[i].priority > floor]

    def poll(self, now: float) -> list[tuple[bytes, tuple[str, int]]]:
        if now < self.next_at:
            return []
        due = self._due(now)
        self.next_at = now + (self.interval if self.in_window(now) else self.recheck)
        out = []
        for i in sorted(due, key=lambda i: -self.remote[i].priority):
            probe = lw.Probe(self.gen, i, self.token, int(now * 1e6) & 0xFFFFFFFFFFFFFFFF)
            out.append((self.seal(probe), self.remote[i].addr))
        self.sent += len(out)
        return out

    def next_wake(self, now: float) -> float | None:
        return self.next_at if self._due(now) else None

    def on_pong(self, pong: lw.Pong, now: float) -> bool:
        """True when this PONG validated a pair that was not valid before."""
        if pong.token != self.token or pong.gen != self.gen or not 0 <= pong.pair < len(self.remote):
            return False
        rtt = max(0.0, now - pong.echo_ts_us / 1e6 - pong.hold_us / 1e6)
        fresh = pong.pair not in self.valid
        self.valid[pong.pair] = Valid(self.remote[pong.pair].addr, rtt, now)
        return fresh
