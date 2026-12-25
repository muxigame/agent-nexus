# Host input-stage timing (isolated diagnostic candidate)

Field evidence on official 0.8.66: Work → TOP direct 1440p, 100 matched
mouse-moves, 8 known >=100 ms, client P95 interval 116.1–155.9 ms.
Last target mouse event interval 1446 ms, Work DOM interval 500.2 ms,
target marker paint 1 ms. Different clocks; do not subtract clock origins.
This trace is a localization tool, not a measured field root cause or repair.

Set ANX_DESKTOP_INPUT_TIMING=1 only for a privately run candidate process
with a synthetic input backend (or for a separately authorized bounded
real test after approval). Off by default; ignored in passive sessions.
The installed version does not include this switch. Existing
ANX_DESKTOP_MEDIA_GAPS samples encode/writer handoffs, not host input
stages: _queue_input deliberately excludes the ProductMediaTrace.
Existing SessionStats.inputs covers executor submission through response
on the event loop, so cannot isolate worker execution vs callback delay.

The final session log "remote desktop input timing:" contains a bounded
256-row ring with relative monotonic ns and 64 loop-late ticks (>=50 ms).
Rows contain an anonymous sequence and only these phase timestamps:

* header: RFB type byte returned to _messages (not arrival on wire);
* rx: complete body parsed and mapped and handed to _queue_input;
* queued, dequeued: admitted entry / pickup by _inject;
* submit, worker_enter, worker_exit, loop_resume: executor scheduling,
  actual backend call and callback scheduling;
* merged, evicted, dropped: terminal disposition of an unexecuted entry.
  Do not infer a missing phase from a cancelled session or evicted ring.

No coordinates, key codes, button masks, raw RFB bytes, timestamps from a
different device or user identity are retained. Header-to-rx includes
waiting on the body and message parsing, not a proven network delay.
Excess receipt gaps (compared to the viewer's relative send intervals)
with short post-rx stages shift suspicion before _messages, but cannot
separate network delivery from host reader scheduling without more data.
Loop-late ticks can support that distinction but a threshold-limited
absence is not a proof of wire-only delay. Parallel local phase timing
uses one clock, no cross-device clock subtraction. Match an independently
verified sequence only; RFB merges and unrelated input break inference.

Windows source-venv differential (actual asyncio StreamReader, actual
Session._messages queue and single dedicated executor; synthetic target,
no global input/capture): deliberately inject body availability, worker
blocking, gated queue pickup, and delayed event loop callback separately.
Measured offending phases 174.87, 160.63, 160.50, 160.20 ms, respectively;
other phases each below 1 ms on those runs. These are positive controls
on attribution, not proof about the live 1440p path. Existing slow input
loopback/regression and product gap checks also passed.

Run from isolated source: python -B -m pytest -q -s -p no:cacheprovider
tests/test_desktop_input_timing.py tests/test_desktop_stall.py
tests/test_desktop_product_gaps.py.

No production config, install, input device or screen was changed. No
publication. A future bounded real run requires a separately authorized
candidate host and matched viewer measurement; do not enable the trace
by altering the live manager merely to obtain more data.
