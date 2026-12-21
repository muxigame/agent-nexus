# Inline Cursor + video gate: bounded browser-only candidate

Baseline: release `v0.8.58`, commit `99a99da8da3470fb8494fa8de5d88f811d3fd478`.

## What this fixes

The host writes a standard Cursor rectangle after an H.264 picture in the same framebuffer update when both changed. The existing noVNC gate allows a second inline AU when the render queue contains only the same-surface H.264 pictures and flips. A pure AU already takes that path. An H.264 + Cursor update instead triggered a full display flush even though Cursor does not write to the framebuffer. If the decoder needs the next AU to emit the previous picture, FBU parsing waits for the output it prevents, delaying the later Fence in the same ordered stream until existing recovery fires.

The candidate recognizes just the exact order `same framebuffer H.264 data (no context reset), standard Cursor`: 4 MiB maximum candidate AU; 256×256 maximum cursor with its hotspot in bounds. Incomplete bytes do not consume the header, and wait for exactly the existing stream to provide the rest. Other mixtures, changed layouts, reset/key contexts, unsupported/large cursors and genuinely stalled decoders keep the established conservative path. Both the cursor and the video pass through their ordinary handlers. The protocol bytes/order, Fence grants, eight-update credit, byte budget, reference units, bitrates, host, tunnel and old viewers are unchanged.

## Evidence and limit

Pure Node/in-memory 50-fps fixture, actual vendored FBU, Cursor and Fence methods, fake display/decode clock, and a sender capped at eight updates. With a held decoded picture once or once per 5 s (as long as its decoder keeps the hardware mode), the pre-change mixed gate showed **2140 ms** maximum drawn-picture gap and **2080 ms** maximum synthetic Fence delay; eight outstanding, one/two watchdog recoveries respectively. With this change both fixtures report **40 ms** maximum paint gap, same-tick fake Fence echo, 806 pictures drawn, all cursor updates, no watchdog and at most two pending decoder pictures. Separate fixtures cover partial cursor bytes, malformed/oversized alternatives, layout/key reset, and a truly hung decoder that still requests a keyframe.

This proves one mechanism and its fix, not causality for a measured Work host freeze. Observed Work-as-host sessions showed second-scale aggregate Fence/credit tails but zero viewer watchdog events and no matching per-Fence local trace for the highest RTT then. It is equally possible for capture scheduling, forward delivery/browser dispatch, return delivery, or helper/core loop scheduling to dominate other cases. Adding credits or discarding delta AUs would hide or worsen the problem and is not required to unblock this parser self-wait; raw capture and decoder reference semantics remain unchanged.

Verify with `node --test tests/test_desktop_inline_read_ahead.cjs tests/test_desktop_viewer.cjs` and same-route Win64 proof before claiming the user's periodic freeze resolved. Roll back the independent browser patch (one commit) if needed; no state migration or host change.
