"""Single-peer measurement for an already established authenticated direct link."""
import asyncio
import ipaddress
import math
import re

_VALID=re.compile(r"[a-zA-Z0-9_.-]{1,80}")


def local_only(host):
    try:
        address=ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return (getattr(address,"ipv4_mapped",None) or address).is_loopback


def unavailable(reason):
    return {"status":"unavailable","reason":reason,"rtt_ms":None,"kind":None}


async def measure(peer, binding, *, current, get_connector, permitted, ping):
    if not _VALID.fullmatch(peer):
        return unavailable("invalid_peer")
    generation=current()
    if not generation or binding!=generation[0] or peer==generation[1]:
        return unavailable("generation_or_identity")
    connector=get_connector()
    link=getattr(connector,"links",{}).get(peer)
    if not link or not link.alive or getattr(link,"diagnostic_generation",None)!=generation:
        return unavailable("no_authenticated_direct_link")
    port=link.port
    if type(port) is not int or not 1<=port<=65535:
        return unavailable("no_authenticated_direct_link")

    def valid():
        return (current()==generation and get_connector() is connector
                and connector.links.get(peer) is link and link.alive
                and link.port==port and link.diagnostic_generation==generation)

    try:
        if not await asyncio.wait_for(permitted(peer),2):
            return unavailable("unauthorized_peer")
        if not valid():
            return unavailable("link_changed")
        result=await asyncio.wait_for(ping(port,count=1,timeout=2.0,still_current=valid),2.0)
    except TimeoutError:
        return unavailable("timeout")
    except Exception:
        return unavailable("probe_failed" if valid() else "link_changed")
    if not valid():
        return unavailable("link_changed")
    if not isinstance(result,(int,float)) or not math.isfinite(result) or result<0:
        return unavailable("probe_failed")
    return {"status":"ok","kind":"direct_tunnel","rtt_ms":round(result,2)}
