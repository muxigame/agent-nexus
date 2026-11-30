"""Outbound connection options shared by every long-lived client socket (gateway link, remote hub, terminal).

``HAPPY_EYEBALLS`` goes into ``websockets.asyncio.client.connect(...)``, which hands it on to
``loop.create_connection``: the addresses of the host are tried in parallel, IPv6 and IPv4 interleaved, a new
attempt starting 250 ms after the previous one (RFC 8305), instead of one after the other until each times out.

Why: a proxy in TUN / fake-IP mode (Clash, mihomo) answers DNS with a fake IPv6 address first (``2001:2::5``)
that it never routes, then a working fake IPv4 address (from the 198.18/15 benchmarking range). Tried in order, every attempt spent its whole
``open_timeout`` on the IPv6 black hole and the device never reached the gateway, while curl and browsers (which
race the families) worked. Seen live: python default family 12 s TimeoutError, IPv4 1.5 s, IPv6 TimeoutError.
"""

HAPPY_EYEBALLS: dict = {"happy_eyeballs_delay": 0.25, "interleave": 1}
