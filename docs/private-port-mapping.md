# Private gateway automatic port grants

This is off by default. Enable gateway.private_port_mapping only after the
owner verifies this is a private gateway containing their trusted devices.
Both endpoints must be currently authenticated, individually enrolled or
individually configured, unrevoked and unlocked. A shared identity prefix
is not individual enrollment. Both need ports/1 and ports-auto-grant/1.

The existing target-specific port mapping action can opt in using
auto_grant: true. The private gateway device catalogue advertises
port_mapping_auto only for eligible pairs. A gateway/device without this
capability uses the unchanged manual target authorization path. A failed
automatic request is not silently retried using a wider/manual grant.

The source is derived from the actual authenticated Gateway peer, not a
submitted caller field. The gateway sends only the exact source, target
(reverse link), port and opaque mapping intent to the target. The target
still enforces its current connection, lock and protected-port rules.
Both service and listener remain IPv4 loopback; the existing secure
end-to-end ticket and frame transport are required.

A new grant starts with a 45-second redemption window, exact source,
exact destination port and one intent. Upon one lease redemption it uses
the existing at-most-15-minute mapping lifetime; it cannot be redeemed
again, shared with the manual path, or transferred to another port/peer.
The source can only create its loopback listener after confirming the
exact intent in the authenticated peer receipt. Closing the mapping closes
the control stream and tears down its grant. Failed opens and source/
target lock, revocation, or link changes request exact scope cleanup.
An interrupted pre-lease request cannot remain usable after the short
startup expiry. No public firewall rules, device credentials or operating
system approvals are changed.
