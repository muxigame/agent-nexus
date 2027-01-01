// The video decoder of the 远程桌面 viewer (H.264, and HEVC / AV1 from hosts asked for them), in place of noVNC's own decoder (vendor/novnc/core/decoders/h264.js).
//
// noVNC hands every decoded picture to its render queue as a promise, and the queue waits for each
// one in order. When the browser's decoder failed (a hardware decoder that gives up, a GPU reset,
// a stream it does not like), that promise never settled: the queue -- and the picture -- stood
// still until the page reconnected, while the connection itself looked fine. Here:
//   * a picture the decoder drops or fails on is still settled (as a blank, so the last picture stays);
//   * after a failure the decoder is rebuilt and the server is asked for a key frame (a full update);
//   * a decoder that keeps failing in hardware moves to software; one that keeps failing there gives up
//     (the page then reconnects with JPEG);
//   * a picture the decoder holds for too long counts as a failure (some decoders keep frames);
//   * an update goes to the decoder whole, not cut at every slice (see Context.decode);
//   * only the newest decoded picture is drawn: pictures that came out together (a decoder that
//     caught up, a burst off the network) are not all painted in turn -- pruneRenderQueue drops the
//     older ready ones from noVNC's render queue (desktop-rfb.js installs it), so the screen shows the
//     present instead of replaying the backlog;
//   * the host is told how the viewer keeps up (feedbackWindow: decode queue, decode time, dropped and
//     skipped pictures; desktop.js sends it as {"t":"fb"} to a host whose hello offers "feedback");
//   * with skipBacklog (a host whose hello offers "kf"): a decoder more than BACKLOG_MAX pictures behind
//     (for BACKLOG_HOLD_MS) is not fed further deltas -- they are skipped until the next key frame, which is asked for at once
//     ({"t":"kf"}, events.backlog) -- so a stalled decoder catches up to the present instead of working
//     through seconds of old pictures;
//   * the decoder is told that no picture is reordered when the host's encoder left that out
//     (desktop-sps.js): otherwise a hardware decoder keeps several pictures back and the screen stands still;
//   * HEVC or AV1 that keeps failing is reported as unfit (the page goes back to H.264), before anything else.

import { CODEC_NAMES, codecString, pictureKind } from "./desktop-codecs.js";
import { withoutReordering } from "./desktop-sps.js";

/** pictures a decoder may hold before the deltas behind them are skipped (skipBacklog) */
export const BACKLOG_MAX = 2;
/** backlog key frames are asked for at most this often (the host throttles {"t":"kf"} to 300 ms too) */
export const KF_GAP_MS = 300;
/** a backlog over BACKLOG_MAX that lasts at least this long is one: a burst off the network that the
 *  decoder works through at once (WebCodecs' decodeQueueSize for a moment) does not cost a key frame, a
 *  decoder reset and a blurred picture each time */
export const BACKLOG_HOLD_MS = 150;
/** waiting for the key frame a backlog asked for longer than this: a full update is asked for too (the host
 *  dropped or never got the {"t":"kf"}: without it the picture would stay as it was until the next key frame) */
export const AWAIT_KEY_MS = 1000;
const RESET_CONTEXT = 1;
const RESET_ALL = 2;
/** a decoded picture that has not come out after this long: the decoder is stuck */
export const STALL_MS = 2000;
/** Only for an inline first picture that blocks the next RFB update, not a slow individual decode.
 *  noVNC waits for Display.flush() before reading another picture. A decoder that accepted the
 *  first one but waits for more (e.g. a legacy VideoToolbox SPS without VUI on D3D11) never gets
 *  those frames. Keep the ordinary stall and failure thresholds everywhere else. */
export const BLOCKED_FIRST_MS = 1500;
/** failures within this window that move to software, and that give up */
export const FAILURE_WINDOW_MS = 30000;
export const SOFTWARE_AFTER = 2;
export const GIVE_UP_AFTER = 6;
/** a gap between two decoded pictures longer than this is a still screen, not a hitch (vnc.MOTION_GAP) */
export const MOTION_GAP_MS = 1000;

/** What the render queue draws for a picture that never came: one transparent pixel, which leaves
 *  the last picture as it was. */
function blankPicture() {
  let picture;
  if (typeof OffscreenCanvas !== "undefined") picture = new OffscreenCanvas(1, 1);
  else if (typeof document !== "undefined") { picture = document.createElement("canvas"); picture.width = picture.height = 1; }
  else picture = { width: 1, height: 1 };
  picture.close = () => {};
  return picture;
}

class Context {
  constructor(owner, width, height) {
    this.owner = owner;
    this.width = width;
    this.height = height;
    this.decoder = null;
    this.pending = new Map();  // timestamp -> pending picture
    this.clock = 0;
    /** what the last key picture was in, and H.264's [profile, constraints, level] */
    this.codec = "h264";
    this.profile = null;
    /** the profile the decoder was configured for (a key unit of another -- 4:2:0 <-> 4:4:4 -- reconfigures) */
    this.configuredProfile = null;
    this.lastUsed = 0;
    /** skipBacklog: deltas are skipped until a key frame (since awaitSince); the backlog over BACKLOG_MAX
     *  since behindSince (null: not over it) */
    this.awaitKey = false;
    this.awaitSince = 0;
    this.behindSince = null;
  }

  configured() { return this.decoder !== null && this.decoder.state === "configured"; }

  configure() {
    const { VideoDecoder } = this.owner.api;
    const codec = this.codec === "h264" ? "avc1." + this.profile.map((n) => n.toString(16).padStart(2, "0")).join("")
      : codecString(this.codec, this.width, this.height);
    const decoder = new VideoDecoder({
      output: (frame) => this.output(decoder, frame),
      error: (error) => this.fail(decoder, error),
    });
    decoder.configure({ codec, codedWidth: this.width, codedHeight: this.height, optimizeForLatency: true,
      hardwareAcceleration: this.owner.software ? "prefer-software" : "no-preference" });
    this.decoder = decoder;
    this.produced = false;
    this.configuredProfile = this.profile;
  }

  output(decoder, frame) {
    const pending = decoder === this.decoder ? this.pending.get(frame.timestamp) : undefined;
    if (!pending) { frame.close(); return; }
    // pictures before this one that never came out (dropped by the decoder): settle them blank
    for (const [timestamp, older] of this.pending) {
      if (timestamp >= frame.timestamp) break;
      this.settle(older, null);
    }
    this.pending.delete(frame.timestamp);
    this.produced = true;
    this.owner.decoded++;
    this.owner.picture();
    // the decode time: from when the decoder got to this picture (its submission, or the previous picture's
    // output when it queued behind that one), not the time it waited in line
    const now = this.owner.now();
    this.owner.residence(now - pending.queued);
    this.owner.decodeTime(now - Math.max(pending.queued, this.owner.lastOutput ?? -Infinity));
    this.owner.lastOutput = now;
    this.settle(pending, frame);
    this.owner.sampleQueue();
  }

  settle(pending, frame) {
    this.pending.delete(pending.timestamp);
    if (!frame) this.owner.dropped++;
    if (frame && !pending.keep) { frame.close(); frame = null; }
    pending.blank = !frame;  // drawn as nothing: never chosen over a real picture (pruneRenderQueue)
    pending.frame = frame || blankPicture();
    pending.ready = true;
    pending.anxMediaWire?.probe.output(pending.anxMediaWire.row, !pending.blank);
    pending.resolve();
  }

  /** The decoder failed (or stalled): settle what it owes, drop it, and ask for a key frame. */
  fail(decoder, error, kind = "decode") {
    if (decoder !== this.decoder) return;
    this.release();
    this.owner.failed(error, kind);
  }

  release() {
    const decoder = this.decoder;
    this.decoder = null;
    for (const pending of [...this.pending.values()]) this.settle(pending, null);
    if (decoder && decoder.state !== "closed") { try { decoder.close(); } catch { /* closed */ } }
  }

  /** Pictures this context's decoder holds: WebCodecs' decodeQueueSize where it has one, else ours. */
  backlog() {
    const size = this.decoder?.decodeQueueSize;
    return Number.isFinite(size) ? size : this.pending.size;
  }

  stalled(now) {
    for (const pending of this.pending.values()) return now - pending.queued > STALL_MS;
    return false;
  }

  /** One update is one access unit (agent_nexus/vnc.py sends a whole picture per rect): it goes to the
   *  decoder as one chunk. noVNC split it at every slice, and encoders that cut a picture into slices
   *  (x264's zero-latency threads, some hardware encoders) then decoded as torn, green pictures. */
  decode(payload, mediaWire = null) {
    let { codec, key = false } = pictureKind(payload);
    let profile = codec;
    if (codec === "h264") {
      const parser = new this.owner.api.Parser(payload);
      let slices = 0;
      profile = this.codec === "h264" ? this.profile : null;
      try {
        for (let unit = parser.parse(); unit !== null; unit = parser.parse()) {
          slices++;
          key = key || unit.key;
          if (parser.profileIdc !== null) profile = [parser.profileIdc, parser.constraintSet, parser.levelIdc];
        }
      } catch (error) {
        this.release();  // one failure, reported once
        this.owner.failed(error, "parse");
        return null;
      }
      if (!slices) return null;
      if (parser.profileIdc !== null) payload = withoutReordering(payload);  // this update carries an SPS
    }
    // the host switched the codec at this size, or the profile (4:2:0 <-> High 4:4:4): a decoder configured for
    // the old one would be fed a stream it may not take (hardware rejects profile 244) -- configure afresh
    if (this.configured() && (codec !== this.codec || (key && !sameProfile(profile, this.configuredProfile)))) this.release();
    this.codec = this.owner.codec = codec;
    this.profile = profile;
    if (!this.configured()) {
      if (!key || !this.profile) { this.owner.needKeyFrame(); return null; }
      try { this.configure(); } catch (error) { this.release(); this.owner.failed(error); return null; }
    }
    if (this.owner.skipBacklog) {
      const now = this.owner.now();
      const behind = this.backlog() > BACKLOG_MAX;
      if (!behind) this.behindSince = null;
      else if (this.behindSince == null) this.behindSince = now;
      if (key) { this.awaitKey = false; this.behindSince = null; }
      else if (this.awaitKey) {
        // still waiting: asked again (backlog() keeps it to one per KF_GAP_MS -- the host drops a {"t":"kf"}
        // within its own KF_GAP of the last, so one request alone can be lost), and after AWAIT_KEY_MS a full
        // update request as well
        this.owner.backlogSkipped++;
        this.owner.backlog();
        if (now - this.awaitSince >= AWAIT_KEY_MS) this.owner.needKeyFrame();
        return null;
      } else if (behind && now - this.behindSince >= BACKLOG_HOLD_MS) {
        // behind: this delta and the ones after it until a key frame are not decoded (they reference each
        // other, so the chain restarts only at a key frame), and the host is asked for one now
        this.awaitKey = true;
        this.awaitSince = now;
        this.owner.backlogSkipped++;
        this.owner.backlog();
        return null;
      }
    }
    const timestamp = ++this.clock;
    const pending = { timestamp, promise: null, resolve: null, frame: null, ready: false, keep: true,
      queued: this.owner.now() };
    pending.promise = new Promise((resolve) => { pending.resolve = resolve; });
    this.pending.set(timestamp, pending);
    if (mediaWire) pending.anxMediaWire = mediaWire;
    this.owner.queued();
    try {
      mediaWire?.probe.submit(mediaWire.row);
      this.decoder.decode(new this.owner.api.EncodedVideoChunk({ timestamp, type: key ? "key" : "delta", data: payload }));
    } catch (error) {
      this.fail(this.decoder, error);
    }
    return pending;
  }
}

function sameProfile(a, b) {
  return Boolean(a && b) && String(a) === String(b);
}

/** noVNC's render queue (Display._renderQ) without the decoded pictures that a newer ready picture of the
 *  same rectangle covers: of a run of ready 'frame' actions at the head of the queue (nothing else between
 *  them, so the order of other drawing is kept), only the last of each rectangle stays. Dropped pictures
 *  are closed (a VideoFrame holds decoder memory). -> how many were dropped. A picture still decoding
 *  ends the run: what comes after it waits for it, as before. */
export function pruneRenderQueue(queue) {
  let end = 0;
  while (end < queue.length && queue[end].type === "frame" && queue[end].frame?.ready) end++;
  if (end < 2) return 0;
  // the newest real picture of each rectangle (a blank -- a picture the decoder dropped -- draws nothing:
  // it never wins over a real one, older or not, or the screen would stay a step behind); a rectangle with
  // blanks only keeps its last
  const key = (a) => `${a.x},${a.y},${a.width},${a.height}`;
  const newest = new Map();
  for (let i = 0; i < end; i++) {
    const a = queue[i];
    const known = newest.get(key(a));
    if (known === undefined || !a.frame.blank || queue[known].frame.blank) newest.set(key(a), i);
  }
  const kept = [];
  let dropped = 0;
  let removed = 0;
  for (let i = 0; i < end; i++) {
    const a = queue[i];
    if (newest.get(key(a)) === i) { kept.push(a); continue; }
    removed++;
    if (a.frame.blank) continue;  // nothing to draw, nothing skipped
    a.frame.anxMediaWire?.probe.skip(a.frame.anxMediaWire.row);
    try { a.frame.frame?.close?.(); } catch { /* closed */ }
    dropped++;
  }
  if (removed) queue.splice(0, end, ...kept);
  return dropped;
}

export class SteadyH264Decoder {
  /**
   * api: {Parser, VideoDecoder, EncodedVideoChunk} -- noVNC's H264Parser and WebCodecs (passed in for tests).
   * events: {keyFrame(), software(), giveUp(), unfit(codec)} -- ask the server for a key frame; moved to
   * software; no use; HEVC or AV1 does not work here (without a taker it is treated as H.264 is).
   */
  constructor(api, events = {}, now = () => performance.now()) {
    this.api = api;
    this.events = events;
    this.now = now;
    this.contexts = new Map();
    this.tick = 0;
    this.software = false;
    /** the codec of the last picture (desktop-codecs.js) */
    this.codec = "h264";
    this.fallbackReason = "";
    this.failures = [];
    this.residenceMs = [];
    this.decoded = 0;
    this.received = 0;
    this.bytes = 0;
    this.keyAsked = -1e9;
    this.gaveUp = false;
    this.cadenceAt = -Infinity;
    this.cadencePicture = null;
    this.cadenceWidth = this.cadenceHeight = null;
    this.cadence = { outGapMs: 0, residenceMs: 0, decodeTimeouts: 0, firstBlocked: 0, keyRequests: 0 };
    /** pictures that never came out (dropped or failed: drawn as nothing); the stats window's longest
     *  decode queue and longest gap between two pictures while the screen moved (takeWindow) */
    this.dropped = 0;
    this.queueMax = 0;
    this.gapMax = 0;
    this.lastPicture = null;
    /** decoded pictures not drawn because a newer one was ready (pruneRenderQueue); decode time in the
     *  feedback window (sum, count) and the counters at its start */
    this.skipped = 0;
    this.decodeSum = 0;
    this.decodeCount = 0;
    this.feedbackMark = { dropped: 0, skipped: 0, decoded: 0, at: null };
    /** the shortest decode queue seen in the feedback window (null: none seen yet), and when the decoder
     *  last put out a picture */
    this.queueLow = null;
    this.lastOutput = null;
    /** skip deltas behind a backlog until a key frame (set by the page for a host that takes {"t":"kf"});
     *  deltas skipped so; when a backlog key frame was last asked for */
    this.skipBacklog = false;
    this.backlogSkipped = 0;
    this.backlogAsked = -1e9;
  }

  /** A context fell behind (skipBacklog): ask for a key frame, at most once per KF_GAP_MS. */
  backlog() {
    const now = this.now();
    if (now - this.backlogAsked < KF_GAP_MS) return;
    this.backlogAsked = now;
    this.cadence.keyRequests = Math.min(1000000, this.cadence.keyRequests + 1);
    (this.events.backlog || this.events.keyFrame)?.();
  }

  /** The decode queue's length now, for the window's low mark: a decoder that holds a frame or two, or a
   *  burst off the network, raises it for a moment; the low mark is the backlog that stays. */
  sampleQueue() {
    const length = this.queueLength();
    this.queueLow = this.queueLow === null ? length : Math.min(this.queueLow, length);
  }

  decodeTime(ms) {
    if (!(ms >= 0)) return;
    this.decodeSum += ms;
    this.decodeCount++;
  }

  /** The host's feedback since the last call ({"t":"fb"} without rx and rq, which desktop.js adds): pictures
   *  waiting in the decoder (q: the fewest seen since then, and now -- the backlog that stayed, not a
   *  moment's burst or the frame a decoder holds), the mean decode time in ms (dec: from when the decoder got
   *  to each picture), pictures dropped / skipped (drop, skip) and decoded a second (fps) since then. */
  feedbackWindow() {
    const now = this.now();
    const mark = this.feedbackMark;
    const seconds = mark.at === null ? 0 : (now - mark.at) / 1000;
    const window = {
      q: Math.min(this.queueLength(), this.queueLow ?? Infinity),
      dec: this.decodeCount ? Math.round((this.decodeSum / this.decodeCount) * 10) / 10 : 0,
      drop: this.dropped - mark.dropped,
      skip: this.skipped - mark.skipped,
      fps: seconds > 0 ? Math.round((this.decoded - mark.decoded) / seconds) : 0,
    };
    this.feedbackMark = { dropped: this.dropped, skipped: this.skipped, decoded: this.decoded, at: now };
    this.decodeSum = 0;
    this.decodeCount = 0;
    this.queueLow = null;
    return window;
  }

  /** Pictures sent to the decoder that have not come out yet, over every context. */
  queueLength() {
    let length = 0;
    for (const context of this.contexts.values()) length += context.pending.size;
    return length;
  }

  queued() { this.queueMax = Math.max(this.queueMax, this.queueLength()); this.sampleQueue(); }

  picture() {
    const now = this.now();
    if (this.lastPicture !== null && now - this.lastPicture < MOTION_GAP_MS) this.gapMax = Math.max(this.gapMax, now - this.lastPicture);
    if (this.cadencePicture !== null && now - this.cadencePicture >= 1000) {
      this.cadence.outGapMs = Math.max(this.cadence.outGapMs, Math.min(600000, Math.round(now - this.cadencePicture)));
    }
    this.cadencePicture = this.lastPicture = now;
  }

  /** Wall time from submission to output, including any time held for reordering. Keep it separate
   *  from the host's service-time feedback. Bound the window even when a tab's timers are suspended. */
  residence(ms) {
    if (this.residenceMs.length >= 256) this.residenceMs.shift();
    this.residenceMs.push(ms);
    if (Number.isFinite(ms) && ms >= 0) {
      this.cadence.residenceMs = Math.max(this.cadence.residenceMs, Math.min(600000, Math.round(ms)));
    }
  }

  resetCadenceBoundary() {
    this.cadencePicture = null;
    this.cadenceAt = -Infinity;
    this.cadence = { outGapMs: 0, residenceMs: 0, decodeTimeouts: 0, firstBlocked: 0, keyRequests: 0 };
  }

  /** Receiver-clock aggregates only: a long output gap may also mean no incoming pictures. */
  takeCadence(now = this.now()) {
    if (now - this.cadenceAt < 1000) return null;
    this.cadenceAt = now;
    const snapshot = this.cadence;
    this.cadence = { outGapMs: 0, residenceMs: 0, decodeTimeouts: 0, firstBlocked: 0, keyRequests: 0 };
    return snapshot;
  }

  takeWindow() {
    const samples = this.residenceMs.sort((a, b) => a - b);
    const outputP95 = samples.length ? Math.round(samples[Math.ceil(samples.length * 0.95) - 1] * 10) / 10 : null;
    this.residenceMs = [];
    const window = { queue: this.queueLength(), queueMax: this.queueMax, gapMax: Math.round(this.gapMax), dropped: this.dropped, outputP95 };
    this.queueMax = window.queue;
    this.gapMax = 0;
    return window;
  }

  needKeyFrame() {
    const now = this.now();
    if (now - this.keyAsked < 1000) return;
    this.keyAsked = now;
    this.cadence.keyRequests = Math.min(1000000, this.cadence.keyRequests + 1);
    this.events.keyFrame?.();
  }

  failed(error, kind = "decode") {
    const now = this.now();
    this.failures = this.failures.filter((failure) => now - failure.at < FAILURE_WINDOW_MS);
    this.failures.push({ at: now, kind });
    if (kind === "stall") this.cadence.decodeTimeouts = Math.min(1000000, this.cadence.decodeTimeouts + 1);
    if (kind === "blocked") this.cadence.firstBlocked = Math.min(1000000, this.cadence.firstBlocked + 1);
    console.warn(`${CODEC_NAMES[this.codec]} decoder failed:`, error?.message || error);
    // An invalid access unit never reached VideoDecoder. Request another IDR, but do not blame
    // hardware for a parse error. Repeated bad bitstreams must still have an escape to JPEG.
    const decoderErrors = this.failures.filter((f) => f.kind !== "parse").length;
    const failing = kind === "blocked" || decoderErrors >= SOFTWARE_AFTER;
    if (failing && this.codec !== "h264" && this.events.unfit) {
      this.failures = [];
      this.events.unfit(this.codec);
    } else if (!this.software && failing) {
      this.software = true;
      this.fallbackReason = kind === "blocked" ? "首帧阻塞" : kind === "stall" ? "出帧超时" : "解码错误";
      this.failures = [];
      this.events.software?.();
    } else if (this.failures.length >= GIVE_UP_AFTER && !this.gaveUp) {
      this.gaveUp = true;
      this.events.giveUp?.();
    }
    this.needKeyFrame();
  }

  /** The host was asked for a stream this browser takes (4:4:4 that failed -> 4:2:0): start over -- every
   *  context dropped, hardware first, failures and the give-up forgotten -- and ask for a key frame. */
  recover() {
    for (const context of this.contexts.values()) context.release();
    this.contexts.clear();
    this.gaveUp = false;
    this.software = false;
    this.fallbackReason = "";
    this.failures = [];
    this.keyAsked = -1e9;
    this.needKeyFrame();
  }

  /** Called now and then: a decoder that holds pictures too long is treated as failed. */
  watch(waitingForDisplay = false) {
    const now = this.now();
    for (const context of this.contexts.values()) {
      if (waitingForDisplay && !this.software && !context.produced && context.pending.size === 1
          && context.decoder?.decodeQueueSize === 0
          && now - context.pending.values().next().value.queued >= BLOCKED_FIRST_MS) {
        context.fail(context.decoder, new Error("the first picture is blocking the next RFB update"), "blocked");
      } else if (context.stalled(now)) {
        context.fail(context.decoder, new Error("the decoder stopped returning pictures"), "stall");
      }
    }
  }

  context(x, y, width, height, reset) {
    const key = `${x},${y},${width},${height}`;
    let context = this.contexts.get(key);
    if (reset && context) { context.release(); context = undefined; }
    if (!context) {
      if (this.contexts.size >= 16) {
        const oldest = [...this.contexts.entries()].sort((a, b) => a[1].lastUsed - b[1].lastUsed)[0];
        oldest[1].release();
        this.contexts.delete(oldest[0]);
      }
      context = new Context(this, width, height);
      this.contexts.set(key, context);
    }
    context.lastUsed = this.tick++;
    return context;
  }

  /** noVNC's decoder interface. */
  decodeRect(x, y, width, height, sock, display) {
    const probe = sock._anxMediaWire;
    const wireStart = probe?.position(sock);
    if (sock.rQwait("h264 header", 8)) return false;
    const length = sock.rQshift32();
    const flags = sock.rQshift32();
    if (sock.rQwait("h264 payload", length, 8)) return false;
    if (width !== this.cadenceWidth || height !== this.cadenceHeight || (flags & RESET_ALL)) {
      this.cadencePicture = null;  // do not span a resize or a full decoder reset
      this.cadenceWidth = width;
      this.cadenceHeight = height;
    }
    if (display._anxCommitObserver && (display._anxLaneBoundary || (flags & (RESET_CONTEXT | RESET_ALL)) || width !== this._anxProbeW || height !== this._anxProbeH)) {
      display._anxLaneBoundary = false;
      display._anxCommitObserver.reset(); display._anxInlineEpoch = null;
      this._anxProbeW = width; this._anxProbeH = height;
    }
    if (flags & RESET_ALL) { for (const context of this.contexts.values()) context.release(); this.contexts.clear(); }
    const context = this.context(x, y, width, height, (flags & RESET_CONTEXT) !== 0);
    if (length !== 0) {
      const payload = sock.rQshiftBytes(length, false);
      this.received++;
      display._anxCommitObserver?.input();
      this.bytes += length;
      const row = probe?.admit(wireStart, probe.position(sock));
      const mediaWire = row ? {probe, row} : null;
      const picture = context.decode(payload, mediaWire);
      if (!picture && row) probe.notSubmitted(row);
      if (picture !== null) {
        picture.inlineH264 = true;
        picture.anxCommitEpoch = display._anxCommitObserver?.token();
        display.videoFrame(x, y, width, height, picture);
      }
    }
    return true;
  }

  close() {
    this.cadencePicture = null;
    for (const context of this.contexts.values()) context.release();
    this.contexts.clear();
  }
}
