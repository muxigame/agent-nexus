# Work-side desktop input bridge timing
Opt in to a disposable caller process via ANX_DESKTOP_BRIDGE_TIMING=1 (unset/default off). Passive desktop remains excluded. This is not a UI setting and does not enable itself or start a remote connection. The host-side ANX_DESKTOP_INPUT_TIMING=1 is separate.

One log at session end, remote desktop input bridge timing, local perf_counter_ns relative to diagnostic constructor. No payload, click/key values, positions, route identity, addresses, tickets or pictures. 256 most recent pointer candidates, 64 most recent slower (>=50ms) other messages, overflow counters. Sequence is WS message ordinal, and pointer_candidate is a separate sequence for exact 6-byte normal type-5 WS messages (high marker bit clear). It is a framing candidate, not a full semantic parse; downstream splice equality, count and strict ordered joins are necessary. A split/coalesced/unexpected message or unexplained count means mapping unknown, not zero delay.

- await_receive: bridge starts awaiting local.receive. receive: await returns; this is not kernel arrival nor browser send.
- splice_done: potential RFB splice complete; unchanged is whether forward bytes equal the incoming complete WS message.
- before/written/after_state, unacked, swaps: numeric/enum snapshots of optional resume stream; no identity. before/written/after_buffer is local asyncio socket transport write-buffer size (when available), not KCP/QUIC/native connector queue or delivery.
- write_begin/write_end: including secure wrapping + actual writer call; drain_end only after success; finish includes all known processing. Missing phase means unknown/cancellation/failure, not speed credit.
- transport_drain_ns/count, ack_wait_ns/count, attach_wait_ns/count: cumulative intervals in actual resumable drain for each message. The first is wait on underlying secure/plain stream writer (asyncio socket buffer); second is replay-window ACK throttle; third is attach/freeze/detach wait. Neither a quick write nor quick drain proves peer receipt.
- slow_other catches a preceding nonpointer upstream message that could delay the next receive; account for overflow. Downstream video task runs independently but event-loop starvation may still affect upstream stages.

Join the fresh, single-owner browser receipt from QA 09b3814 using exact native send IDs/count and strictly ordered, unchanged, no-overflow candidates. For host trace, require the same single session/stream, matching pointer-only sequence and counts. Host input timing serial includes keys, so an unexpected key/extra move, migration, reordering, cancellation, unresolved ordinal or overflow invalidates cross-boundary association. Compare adjacent input intervals on each machine's own monotonic clock and local stage durations; never subtract absolute clock values. Last real .66 field receipt efe72e1 established native send fast/buffer empty (108 matched) while marker inter-arrival sometimes +250ms: this motivates bridge/connector measurement, not attribution.

## Actual source isolation tests
Existing Work repo Python 3.12 environment, no new install:
```
PYTHONPATH="$PWD" ../../agent-nexus/.venv/Scripts/python.exe -B -m pytest -q -s -p no:cacheprovider tests/test_vnc_bridge_timing.py
```
Actual RemoteHub, Path, encrypted resume, local loopback TCP, synthetic desktop and Local queue as bridge WebSocket input. No real target, identity, mapping, physical input or user content. The caller logs are valid on local stage boundaries. Observed positive/negative controls:
- baseline TCP transport drain 0.01ms, ACK/attach 0.
- injected underlying drain pause: transport 122.24ms, ACK/attach 0.
- deliberately tiny 7-byte replay window: actual ACK timer wait 199.27ms, transport 0.02ms, attach 0.
- deliberately frozen stream with thaw after 150ms: attach 140.03ms, transport 0.01ms, ACK 0.
- default-off/passive, bounds/ambiguity tests passed; 6 total. Existing resume/passive/host timing tests plus this suite 42 passed, 1 existing warning.

These faults are controlled receipt validation, not proof any happened on real .66. The underlying native connector builds pinned in both .66 and current source use gitlink 2c785862a32a58b43c8e8e1626d892c3fc00189d; adjacent native umbrella checkout lacks the exact object, so no native-source attribution is made from its older HEAD. Native queue/tunnel ingress timing remains a separate boundary: if caller bridge is fast and receiver host's header arrival is late, investigate actual native transport, with approved exact-owned ephemeral endpoints and matching pin rather than assuming a protocol from direct route text. No product config, installation, production traffic or release changed.
