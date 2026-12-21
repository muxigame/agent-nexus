// Numeric timings only. These hooks observe the existing ordered parser; they do not parse,
// retain or scan packets. All times are on the viewer's monotonic clock. The receive edge
// is JS queue admission (after WebSocket dispatch), not NIC arrival; submit is an enqueue.
const N = 64;
export const FENCE_ROWS_CAP = 64;
const ms = d => Math.min(600000, Math.max(0, Math.round(d)));

export class ViewerFenceProbe {
  constructor(alreadyQueued = 0, clock = () => performance.now()) {
    this.clock = clock;
    this.tail = alreadyQueued;
    this.ends = new Float64Array(N);
    this.times = new Float64Array(N);
    this.floor = alreadyQueued;  // bytes at attachment/evicted bytes have unknown time
    this.next = this.used = 0;
    this.start = this.end = -1;
    this.kind = 0; // most recent completed gate only: 1 = display flush, 2 = decoder slot, 3 = multi-rectangle full flush
    this.open = -1;
    this.count = this.missing = 0;
    this.best = null;
    this.rows = [];
    this.clockRows = null; this.clockEpoch = 0; this.clockOrigin = 0;
  }
  clockBoundary(visible = true) {
    this.clockEpoch = (this.clockEpoch + 1) % 1000000;
    this.clockRows = visible ? [] : null; this.clockOrigin = this.clock();
  }
  takeClockRows() {
    if (!this.clockRows?.length) return null;
    const rows = this.clockRows; this.clockRows = []; return [this.clockEpoch, rows];
  }
  receive(bytes) {
    if (!bytes) return;
    if (this.used === N) this.floor = this.ends[this.next];
    else this.used++;
    this.tail += bytes;
    this.ends[this.next] = this.tail;
    this.times[this.next] = this.clock();
    this.next = (this.next + 1) % N;
  }
  gateBegin() { this.open = this.clock(); }
  gateEnd(kind) {
    if (this.open < 0) return;
    this.start = this.open; this.end = this.clock(); this.kind = kind; this.open = -1;
  }
  parsed() { return this.clock(); }
  echoed(payload, unread, parsedAt) {
    const sentAt = this.clock();
    // Ignore arbitrary vendor payloads. Keep only Nexus' eight hex sequence digits as a number.
    if (payload.length !== 8 || !/^[0-9a-f]{8}$/.test(payload)) return;
    const seq = Number.parseInt(payload, 16);
    this.count = Math.min(1000000, this.count + 1);
    const pos = this.tail - unread; // absolute, 1-based position of Fence's LAST byte
    let at = -1;
    if (pos > this.floor && pos <= this.tail) {
      for (let i = 1; i <= this.used; i++) {
        const j = (this.next + N - i) % N;
        if (this.ends[j] < pos) break;
        at = this.times[j];
      }
    }
    if (at < 0) { this.missing = Math.min(1000000, this.missing + 1); return; }
    const parse = ms(parsedAt - at), submit = ms(sentAt - parsedAt);
    const overlap = this.end >= at ? ms(Math.min(parsedAt, this.end) - Math.max(at, this.start)) : 0;
    const row = [seq, parse, submit, overlap ? this.kind : 0, overlap];
    // Preserve the old local maximum, and also keep a bounded set for the host's
    // independent RTT maximum. If a throttled tab overruns the bound, an evicted
    // sequence has no local breakdown, not a zero-time breakdown.
    if (this.rows.length >= FENCE_ROWS_CAP) this.rows.shift();
    this.rows.push(row);
    if (this.clockRows && at >= this.clockOrigin && sentAt - this.clockOrigin <= 0x7fffffff) {
      if (this.clockRows.length >= FENCE_ROWS_CAP) this.clockRows.shift();
      this.clockRows.push([seq, Math.round(at - this.clockOrigin), Math.round(sentAt - this.clockOrigin)]);
    }
    if (!this.best || parse + submit > this.best[1] + this.best[2]) this.best = row;
  }
  takeRows() {
    const rows = this.rows;
    this.rows = [];
    return rows;
  }
  take() {
    if (!this.count) return null;
    const result = [this.count, this.missing, this.best];
    this.count = this.missing = 0; this.best = null;
    return result;
  }
}
