// Numeric observations only. No canvas reads and no wall-clock synchronisation.
const MAX = 600000, LIMIT = 8;
const duration = n => Math.min(MAX, Math.max(0, Math.round(n)));

// A gap closes only on a successful inline-video canvas commit, not on a decode,
// parser update, pointer move, empty flip, or a redraw of an old backbuffer.
export class InlineCommitGaps {
  constructor(now = () => performance.now()) {
    this.now = now; this.window = -1; this.reset(true);
  }
  reset(visible = this.visible) {
    this.visible = visible;
    this.window = (this.window + 1) % 1000000;
    this.epoch = {};  // identity remains distinct across resets, wraps and observer replacement
    this.last = this.inputAt = this.previousStart = null;
    this.inputs = this.commits = 0; this.pipelineDense = true; this.rows = [];
    this.reportBoundary = true;
  }
  visibility(visible) {
    if (this.visible !== visible) this.reset(visible);
  }
  token() { return this.visible ? this.epoch : null; }
  input() {
    if (!this.visible || this.last === null) return;
    const now = this.now();
    if (now - (this.inputAt ?? this.last) > 250) this.pipelineDense = false;
    this.inputAt = now; this.inputs = Math.min(1000000, this.inputs + 1);
  }
  commit(epoch) {
    if (!this.visible || epoch !== this.epoch) return;
    const now = this.now();
    this.commits = Math.min(1000000, this.commits + 1);
    if (this.last !== null && now - this.last >= 1000) {
      // 0: no AU admitted (idle/transport/unobserved); 1: sparse AU evidence;
      // 2: AUs throughout. A successfully received AU alone never proves source motion.
      const cls = !this.inputs ? 0 : (this.pipelineDense && this.inputs >= 3 && now - this.inputAt <= 250 ? 2 : 1);
      if (this.rows.length === LIMIT) this.rows.shift();
      this.rows.push([duration(now - this.last), this.previousStart === null ? -1 : duration(this.last - this.previousStart), cls]);
      this.previousStart = this.last;
    }
    this.last = now; this.inputAt = null; this.pipelineDense = true; this.inputs = 0;
  }
  take() {
    if (!this.reportBoundary && !this.commits && !this.rows.length) return null;
    this.reportBoundary = false;
    const out = [this.window, this.commits, this.rows];
    this.commits = 0; this.rows = []; return out;
  }
}

// Offline classifier. Each row has [hostSend, viewerAdmit, viewerEcho, hostAck]
// in local monotonic milliseconds, matched to ONE Fence in one uninterrupted route.
// Offsets may differ arbitrarily. Bounds require a known relative *rate* error
// <= 1000 ppm across the pair. Unknown clock quality/suspend/route -> no answer.
export function outerLegBounds(anchor, sample, sameEpoch, rateKnown = false) {
  if (!sameEpoch || !rateKnown) return null;
  if (![anchor, sample].every(r => Array.isArray(r) && r.length === 4 &&
      r.every(Number.isFinite) && r[3] >= r[0] && r[2] >= r[1])) return null;
  const [ha, va, ea, aa] = anchor, [hs, vs, es, as] = sample;
  const ahead = hs > ha || (hs === ha && as >= aa);
  if (ahead ? (as < aa || vs < va || es < ea) : (as > aa || vs > va || es > ea)) return null;
  const span = Math.max(Math.abs(vs-va), Math.abs(es-ea), Math.abs(hs-ha), Math.abs(as-aa), es-vs, ea-va);
  if (span > 10000) return null;
  // 4 independently rounded endpoints in each difference -> <=2ms rounding.
  const eps = Math.ceil(span * 0.001002 + 2);
  const base = aa-ha-(ea-va), outer = as-hs-(es-vs);
  if (base < 0 || base > 100 || outer < -eps) return null;
  const f = (vs-va)-(hs-ha), b = (as-aa)-(es-ea);
  const bound = d => [Math.max(0, Math.floor(d-eps)), Math.max(0, Math.ceil(Math.min(outer+eps, d+base+2*eps)))];
  const forward = bound(f), reverse = bound(b);
  if ([f,b].some(d => Math.min(outer+eps, d+base+2*eps) < Math.max(0, d-eps))) return null;
  return {forward, reverse, errorMs:eps};
}
