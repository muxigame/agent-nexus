# Exact-peer direct-link diagnostic candidate

Candidate only, isolated from v0.8.61. The unchanged overview
`GET /api/remote/connections` is still the original overview. An
explicit local `GET /api/remote/connections/{device_id}/diagnostic`
has a deliberately smaller scope; it requires a loopback client, an
unlocked Manager and a matching current `X-ANX-Gateway` binding.
Only one request is in flight per Manager.

The explicit route does not make a new tunnel, choose a relay, take a
host/port argument or read a historical route. It uses an already live
Connector object for the exact device whose link was created in the
same gateway generation, checks the existing gateway roster for this
online peer and non-revocation, then issues one existing ANX-PING on
that local connector port. Recheck context after roster, before writing
the ping and after its return. Each asynchronous operation is bounded
at two seconds. Results are no-store and contain only anonymous route
kind/direct RTT, or a fixed numeric-free unavailable reason. A peer
that does not speak the regular pong, an unavailable/replaced link, or
a changed binding is not a latency measurement.

This is a ping over the existing general direct tunnel, not the active
media path's RTT, input latency, or a claim of LAN vs routed transport.
The tests use synthetic multi-peer state and two owned loopback
servers; no real registered endpoint or product installation was used.
