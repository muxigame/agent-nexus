"use strict";
// The 远程桌面 viewer's side of the rate control and the render queue (agent_nexus/static/local/
// desktop-h264.js, desktop-ext.js, desktop-rfb.js): only the newest decoded picture is drawn, the decoder's
// window and the {"t":"fb"} report the host adapts its bit rate to, and the hello's video features (feedback,
// yuv444) that gate both.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
globalThis.window = globalThis.window || { console };
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

const frame = (x, ready = true, w = 64) => {
  const picture = { closed: false, close() { this.closed = true; } };
  return { type: "frame", x, y: 0, width: w, height: 48, frame: { ready, frame: picture } };
};

test("only the newest ready picture of a rectangle is drawn; order and pictures still decoding are kept", async () => {
  const { pruneRenderQueue } = await load("local/desktop-h264.js");
  const a = frame(0), b = frame(0), c = frame(0);
  const queue = [a, b, c];
  assert.equal(pruneRenderQueue(queue), 2);
  assert.deepEqual(queue, [c]);
  assert.ok(a.frame.frame.closed && b.frame.frame.closed && !c.frame.frame.closed, "dropped pictures are closed");

  const waiting = frame(0, false);
  const later = [frame(0), waiting, frame(0)];
  assert.equal(pruneRenderQueue(later), 0, "a picture still decoding ends the run: one ready before it stays");
  assert.equal(later.length, 3);

  const other = [frame(0), frame(64), frame(0)];
  assert.equal(pruneRenderQueue(other), 1);
  assert.deepEqual(other.map((f) => f.x), [64, 0], "another rectangle keeps its newest");

  const mixed = [frame(0), { type: "fill", x: 0, y: 0, width: 1, height: 1 }, frame(0)];
  assert.equal(pruneRenderQueue(mixed), 0, "other drawing in between: nothing reordered");
  assert.equal(pruneRenderQueue([frame(0)]), 0);
  assert.equal(pruneRenderQueue([]), 0);
});

test("withH264 prunes noVNC's render queue before each scan and counts the skipped pictures", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  const scanned = [];
  class Display {
    constructor() { this._renderQ = []; }
    _scanRenderQ() { scanned.push(this._renderQ.length); this._renderQ.length = 0; }
  }
  class StubRFB { constructor() { this._decoders = {}; this._display = new Display(); } }
  StubRFB.messages = {};
  const saved = globalThis.window;
  class Decoder { configure() {} }
  globalThis.window = { console, VideoDecoder: Decoder, EncodedVideoChunk: class {} };
  try {
    const RFB = withH264(StubRFB, class {});
    const rfb = new RFB();
    rfb._display._renderQ.push(frame(0), frame(0), frame(0));
    assert.equal(rfb.anxRenderQueue(), 3);
    rfb._display._scanRenderQ();
    assert.deepEqual(scanned, [1]);
    assert.equal(rfb.anxDecoder.skipped, 2);
    assert.equal(rfb.anxRenderQueue(), 0);
  } finally {
    globalThis.window = saved;
  }
});

test("the decoder's feedback window: queue, mean decode time, dropped / skipped and decoded a second", async () => {
  const { SteadyH264Decoder } = await load("local/desktop-h264.js");
  let clock = 1000;
  const decoder = new SteadyH264Decoder({}, {}, () => clock);
  assert.deepEqual(decoder.feedbackWindow(), { q: 0, dec: 0, drop: 0, skip: 0, fps: 0 });
  decoder.decodeTime(4);
  decoder.decodeTime(8);
  decoder.decoded += 15;
  decoder.dropped += 1;
  decoder.skipped += 3;
  clock += 250;
  assert.deepEqual(decoder.feedbackWindow(), { q: 0, dec: 6, drop: 1, skip: 3, fps: 60 });
  clock += 250;
  assert.deepEqual(decoder.feedbackWindow(), { q: 0, dec: 0, drop: 0, skip: 0, fps: 0 }, "deltas, not totals");
});

test("the {t:fb} report: the receive rate from the socket's bytes, numbers only", async () => {
  const { feedbackMessage, FEEDBACK_MS } = await load("local/desktop-ext.js");
  assert.equal(FEEDBACK_MS, 250);
  const window = { q: 2, dec: 5.5, drop: 0, skip: 1, fps: 58 };
  assert.deepEqual(feedbackMessage(window, 1, 5000, 1000, null), { t: "fb", rx: 0, q: 2, rq: 1, dec: 5.5, drop: 0, skip: 1, fps: 58 });
  assert.equal(feedbackMessage(window, 0, 255000, 1250, { bytes: 5000, at: 1000 }).rx, 1000000);
  const odd = feedbackMessage({ q: NaN, dec: -1 }, undefined, 0, 2000, { bytes: 10, at: 1000 });
  assert.deepEqual(odd, { t: "fb", rx: 0, q: 0, rq: 0, dec: 0, drop: 0, skip: 0, fps: 0 });
});

test("the hello's video list gates feedback and 4:4:4; an older host offers neither; chroma answers", async () => {
  const { ExtState, VIDEO_FEATURES } = await load("local/desktop-ext.js");
  assert.deepEqual(VIDEO_FEATURES, ["feedback", "yuv444", "kf", "stats", "fence-join/1", "commit-gaps/1", "ping"]);
  const fresh = new ExtState();
  fresh.receive({ t: "hello", v: 1, features: ["screens"], video: ["feedback", "yuv444", "nonsense"], host_os: "win32" });
  assert.ok(fresh.has("feedback") && fresh.has("yuv444") && !fresh.has("nonsense") && fresh.has("screens"));
  const old = new ExtState();
  old.receive({ t: "hello", v: 1, features: ["screens", "feedback"] });
  assert.ok(!old.has("feedback") && !old.has("yuv444"), "only the video list says so");
  assert.ok(!old.has("fence-join/1") && !old.has("commit-gaps/1") && !fresh.has("fence-join/1"), "observation features require explicit video negotiation");
  const diagnostics = new ExtState();
  diagnostics.receive({ t: "hello", v: 1, video: VIDEO_FEATURES });
  assert.ok(diagnostics.has("fence-join/1") && diagnostics.has("commit-gaps/1"));
  assert.deepEqual(fresh.receive({ t: "chroma", mode: "444" }), [{ do: "chroma", mode: "444" }]);
  assert.deepEqual(fresh.receive({ t: "chroma", mode: "x" }), [{ do: "chroma", mode: "420" }]);
});

const blank = (x, w = 64) => {
  const picture = { width: 1, height: 1, closed: false, close() { this.closed = true; } };
  return { type: "frame", x, y: 0, width: w, height: 48, frame: { ready: true, blank: true, frame: picture } };
};

test("a blank (a picture the decoder dropped) never wins over a real picture of its rectangle", async () => {
  const { pruneRenderQueue } = await load("local/desktop-h264.js");
  const real = frame(0), b1 = blank(0), b2 = blank(0);
  const queue = [real, b1, b2];
  assert.equal(pruneRenderQueue(queue), 0, "blanks removed are not skipped pictures");
  assert.deepEqual(queue, [real], "the real picture stays and is drawn");
  assert.ok(!real.frame.frame.closed);

  const older = frame(0), newer = frame(0), after = blank(0);
  const mixed = [older, newer, after];
  assert.equal(pruneRenderQueue(mixed), 1);
  assert.deepEqual(mixed, [newer], "the newest real one, not the blank after it");
  assert.ok(older.frame.frame.closed && !newer.frame.frame.closed);

  const onlyBlanks = [blank(0), blank(0)];
  assert.equal(pruneRenderQueue(onlyBlanks), 0);
  assert.equal(onlyBlanks.length, 1, "blanks only: the last stays");
});

test("a key unit of another profile (4:2:0 -> 4:4:4 at one size) configures the decoder afresh", async () => {
  const { SteadyH264Decoder } = await load("local/desktop-h264.js");
  const configured = [];
  class VideoDecoder {
    constructor() { this.state = "unconfigured"; }
    configure(config) { this.state = "configured"; configured.push(config.codec); }
    decode() {}
    close() { this.state = "closed"; }
  }
  let profile = 100;
  class Parser {
    constructor() { this.done = false; this.profileIdc = null; }
    parse() {
      if (this.done) return null;
      this.done = true;
      Object.assign(this, { profileIdc: profile, constraintSet: 0, levelIdc: 0x33 });
      return { key: true };
    }
  }
  const decoder = new SteadyH264Decoder({ Parser, VideoDecoder, EncodedVideoChunk: class { constructor(c) { Object.assign(this, c); } } }, {}, () => 0);
  const context = decoder.context(0, 0, 64, 48, false);
  context.decode(new Uint8Array(4));
  context.decode(new Uint8Array(4));
  assert.deepEqual(configured, ["avc1.640033"], "the same profile: configured once");
  profile = 244;
  const pending = context.decode(new Uint8Array(4));
  assert.deepEqual(configured, ["avc1.640033", "avc1.f40033"]);
  assert.ok(pending && !pending.ready, "the key frame goes to the new decoder");
});

test("the feedback's q is the backlog that stayed, and dec counts from when the decoder got to a picture", async () => {
  const { SteadyH264Decoder } = await load("local/desktop-h264.js");
  let clock = 0;
  const outputs = [];
  class VideoDecoder {
    constructor(init) { this.init = init; this.state = "unconfigured"; outputs.push(this); }
    configure() { this.state = "configured"; }
    decode() {}
    close() { this.state = "closed"; }
  }
  class Parser {
    constructor() { this.done = false; this.profileIdc = null; }
    parse() { if (this.done) return null; this.done = true; Object.assign(this, { profileIdc: 100, constraintSet: 0, levelIdc: 0x33 }); return { key: true }; }
  }
  const decoder = new SteadyH264Decoder({ Parser, VideoDecoder, EncodedVideoChunk: class { constructor(c) { Object.assign(this, c); } } }, {}, () => clock);
  decoder.feedbackWindow();
  const context = decoder.context(0, 0, 64, 48, false);
  const out = (timestamp) => outputs[0].init.output({ timestamp, close() {} });
  // a decoder that holds one frame, and a burst of three arriving at once
  context.decode(new Uint8Array(4)); clock += 16;
  context.decode(new Uint8Array(4)); out(1); clock += 1;
  context.decode(new Uint8Array(4)); context.decode(new Uint8Array(4)); context.decode(new Uint8Array(4));
  clock += 5; out(2); clock += 5; out(3); clock += 5; out(4);
  clock += 200;
  const window = decoder.feedbackWindow();
  assert.equal(decoder.queueLength(), 1, "one frame held");
  assert.equal(window.q, 1, "a burst is not a backlog");
  assert.ok(window.dec <= 17, `decode time without the wait in line: ${window.dec}`);
});

test("the chroma request follows the switch as it is after the probe; 4:2:0 whenever 4:4:4 was asked", async () => {
  const { chromaRequest, h264444Codec } = await load("local/desktop-ext.js");
  const base = { offered: true, decodes: true, asked: false };
  assert.equal(chromaRequest({ ...base, want: true }), "444");
  assert.equal(chromaRequest({ ...base, want: true, asked: true }), null, "asked once");
  // on, then off before the probe returned: the probe's continuation sees the switch off -- nothing to send
  assert.equal(chromaRequest({ ...base, want: false }), null);
  // off while the host has not answered 444 yet: 4:2:0 is sent anyway
  assert.equal(chromaRequest({ ...base, want: false, asked: true }), "420");
  assert.equal(chromaRequest({ ...base, want: true, decodes: false }), null);
  assert.equal(chromaRequest({ ...base, want: true, decodes: false, asked: true }), "420", "4:4:4 that failed: back to 4:2:0");
  assert.equal(chromaRequest({ ...base, want: true, offered: false }), null, "an older host");
  assert.equal(h264444Codec(2560, 1600), "avc1.f40033");
  assert.equal(h264444Codec(5120, 2880), "avc1.f4003c", "level 6 above 4096x2304");
});

test("ANX_VIDEO is the host's and goes out with H.264 from a viewer that has the steady decoder", async () => {
  const fs = require("node:fs");
  const { ANX_VIDEO, ANX_FPS_BASE } = await load("local/desktop-protocol.js");
  const vnc = fs.readFileSync(path.join(__dirname, "../agent_nexus/vnc.py"), "utf8");
  assert.match(vnc, /^ANX_VIDEO = ANX_FPS_BASE \+ 2$/m);
  assert.equal(ANX_VIDEO, ANX_FPS_BASE + 2);
  const { withH264, ENCODING_H264 } = await load("local/desktop-rfb.js");
  const sent = [];
  class StubRFB {
    constructor() { this._decoders = {}; this._display = null; }
    _sendEncodings() { StubRFB.messages.clientEncodings(null, [1, 7]); }
  }
  StubRFB.messages = { clientEncodings(sock, encodings) { sent.push(encodings); } };
  const saved = globalThis.window;
  globalThis.window = { console, VideoDecoder: class {}, EncodedVideoChunk: class {} };
  try {
    const RFB = withH264(StubRFB, class {});
    const rfb = new RFB();
    rfb.anxH264 = true;
    rfb._sendEncodings();
    assert.ok(sent.pop().includes(ANX_VIDEO));
    rfb.anxH264 = false;
    rfb._sendEncodings();
    const jpeg = sent.pop();
    assert.ok(!jpeg.includes(ANX_VIDEO) && !jpeg.includes(ENCODING_H264), "JPEG only: the old profile");
  } finally {
    globalThis.window = saved;
  }
});

test("noVNC's real Display still scans its render queue through this._scanRenderQ (the prune hook)", async () => {
  const fs = require("node:fs");
  const source = fs.readFileSync(path.join(STATIC, "vendor/novnc/core/display.js"), "utf8");
  assert.match(source, /\n {4}_scanRenderQ\(\) \{/, "noVNC renamed _scanRenderQ: update desktop-rfb.js anxNewestOnly");
  assert.match(source, /this\._scanRenderQ\(\);/, "the queue's own calls go through this.");
  assert.match(source, /display\._scanRenderQ\(\);/);
  const { default: Display } = await load("vendor/novnc/core/display.js");
  assert.equal(typeof Display.prototype._scanRenderQ, "function");
  const { withH264 } = await load("local/desktop-rfb.js");
  const display = Object.create(Display.prototype);
  display._renderQ = [];
  display._flushPromise = null;
  const drawn = [];
  display.drawImage = (picture) => drawn.push(picture);
  class StubRFB { constructor() { this._decoders = {}; this._display = display; } }
  StubRFB.messages = {};
  const saved = globalThis.window;
  globalThis.window = { console, VideoDecoder: class {}, EncodedVideoChunk: class {} };
  try {
    const RFB = withH264(StubRFB, class {});
    const rfb = new RFB();
    const a = frame(0), b = frame(0), c = blank(0);
    display._renderQ.push(a, b, c);
    display._scanRenderQ();
    assert.deepEqual(drawn, [b.frame.frame], "the real scan draws only the newest real picture");
    assert.equal(display._renderQ.length, 0);
    assert.equal(rfb.anxDecoder.skipped, 1);
  } finally {
    globalThis.window = saved;
  }
});

test("skipBacklog: a decoder behind skips deltas until a key frame and asks for one ({t:kf}), throttled", async () => {
  const { SteadyH264Decoder, BACKLOG_MAX, KF_GAP_MS, BACKLOG_HOLD_MS } = await load("local/desktop-h264.js");
  const decoded = [];
  let queue = 0;
  class VideoDecoder {
    constructor() { this.state = "unconfigured"; }
    configure() { this.state = "configured"; }
    get decodeQueueSize() { return queue; }
    decode(chunk) { decoded.push(chunk.type); }
    close() { this.state = "closed"; }
  }
  let key = true;
  class Parser {
    constructor() { this.done = false; this.profileIdc = null; }
    parse() {
      if (this.done) return null;
      this.done = true;
      Object.assign(this, { profileIdc: 100, constraintSet: 0, levelIdc: 0x33 });
      return { key };
    }
  }
  let clock = 0;
  const asked = [];
  const decoder = new SteadyH264Decoder({ Parser, VideoDecoder, EncodedVideoChunk: class { constructor(c) { Object.assign(this, c); } } },
    { backlog: () => asked.push(clock), keyFrame: () => asked.push("fbur") }, () => clock);
  const context = decoder.context(0, 0, 64, 48, false);
  const feed = () => context.decode(new Uint8Array(4));
  feed();  // the key frame
  key = false;
  queue = BACKLOG_MAX + 1;
  assert.ok(feed(), "off (the host does not take kf): decoded as before");
  assert.deepEqual(decoded, ["key", "delta"]);
  decoded.length = 0;
  decoder.skipBacklog = true;
  queue = BACKLOG_MAX;
  assert.ok(feed(), "at the limit: decoded");
  queue = BACKLOG_MAX + 1;
  assert.ok(feed(), "a backlog just seen (a burst off the network): still decoded");
  clock += BACKLOG_HOLD_MS;
  assert.equal(feed(), null, "behind for BACKLOG_HOLD_MS: skipped");
  const first = clock;
  assert.deepEqual(asked, [first], "a key frame asked for once");
  queue = 0;
  clock += 10;
  assert.equal(feed(), null, "the deltas after it are skipped too (they reference the skipped one)");
  assert.equal(decoder.backlogSkipped, 2);
  assert.deepEqual(asked, [first], "asked again only after KF_GAP_MS");
  key = true;
  assert.ok(feed(), "the key frame restarts decoding");
  key = false;
  assert.ok(feed());
  assert.deepEqual(decoded, ["delta", "delta", "key", "delta"]);
  queue = BACKLOG_MAX + 5;
  feed();
  clock += BACKLOG_HOLD_MS;
  feed();
  assert.deepEqual(asked, [first], "a second backlog within KF_GAP_MS: no second request");
  clock += KF_GAP_MS;
  key = true; queue = 0; feed(); key = false; queue = BACKLOG_MAX + 5;
  feed();
  clock += BACKLOG_HOLD_MS;
  feed();
  assert.deepEqual(asked, [first, clock]);
});

test("skipBacklog: a key frame request the host dropped is asked again, then a full update (no frozen picture)", async () => {
  const { SteadyH264Decoder, BACKLOG_MAX, KF_GAP_MS, BACKLOG_HOLD_MS, AWAIT_KEY_MS } = await load("local/desktop-h264.js");
  let queue = 0;
  class VideoDecoder {
    constructor() { this.state = "unconfigured"; }
    configure() { this.state = "configured"; }
    get decodeQueueSize() { return queue; }
    decode() {}
    close() { this.state = "closed"; }
  }
  let key = true;
  class Parser {
    constructor() { this.done = false; this.profileIdc = null; }
    parse() {
      if (this.done) return null;
      this.done = true;
      Object.assign(this, { profileIdc: 100, constraintSet: 0, levelIdc: 0x33 });
      return { key };
    }
  }
  let clock = 1000;
  const asked = [];
  const decoder = new SteadyH264Decoder({ Parser, VideoDecoder, EncodedVideoChunk: class { constructor(c) { Object.assign(this, c); } } },
    { backlog: () => asked.push(["kf", clock]), keyFrame: () => asked.push(["full", clock]) }, () => clock);
  decoder.skipBacklog = true;
  const context = decoder.context(0, 0, 64, 48, false);
  const feed = () => context.decode(new Uint8Array(4));
  feed();  // the key frame
  key = false;
  queue = BACKLOG_MAX + 3;
  feed();
  clock += BACKLOG_HOLD_MS;
  assert.equal(feed(), null);
  const start = clock;
  queue = 0;
  // deltas keep coming (60 fps) but no key frame: the host dropped the request (its own KF_GAP)
  for (let t = 16; t <= AWAIT_KEY_MS + 16; t += 16) { clock = start + t; assert.equal(feed(), null); }
  const kfs = asked.filter(([kind]) => kind === "kf").map(([, at]) => at);
  assert.ok(kfs.length >= Math.floor(AWAIT_KEY_MS / KF_GAP_MS), `asked again every KF_GAP_MS: ${kfs}`);
  for (let i = 1; i < kfs.length; i++) assert.ok(kfs[i] - kfs[i - 1] >= KF_GAP_MS);
  assert.ok(asked.some(([kind, at]) => kind === "full" && at - start >= AWAIT_KEY_MS), "then a full update request");
  key = true;
  assert.ok(feed(), "the key frame ends the wait");
});

test("the rfb's backlog event sends {t:kf} on the extension, a full update request without it", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  class StubRFB { constructor() { this._decoders = {}; this._display = null; } }
  const requests = [];
  StubRFB.messages = { fbUpdateRequest: (sock, incremental) => requests.push(incremental) };
  const saved = globalThis.window;
  globalThis.window = { console, VideoDecoder: class {}, EncodedVideoChunk: class {} };
  try {
    const RFB = withH264(StubRFB, class {});
    const rfb = new RFB();
    const sent = [];
    rfb._rfbConnectionState = "connected";
    rfb._sock = { sQpushBytes: (b) => sent.push(b), flush() {} };
    rfb.anxDecoder.events.backlog();
    assert.equal(sent.length, 1);
    assert.match(new TextDecoder().decode(sent[0].slice(8)), /"t":"kf"/);
    rfb.anxExt = false;
    rfb.anxDecoder.events.backlog();
    assert.deepEqual(requests, [false]);
  } finally {
    globalThis.window = saved;
  }
});

test("the feedback's rq counts pictures, not noVNC's queue entries (each update queues a frame and a flip)", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  class Display { constructor() { this._renderQ = []; } _scanRenderQ() {} }
  class StubRFB { constructor() { this._decoders = {}; this._display = new Display(); } }
  StubRFB.messages = {};
  const saved = globalThis.window;
  globalThis.window = { console, VideoDecoder: class { configure() {} }, EncodedVideoChunk: class {} };
  try {
    const RFB = withH264(StubRFB, class {});
    const rfb = new RFB();
    const decoding = (x) => ({ ...frame(x), frame: { ready: false } });
    // two pictures in flight at 60 fps (a hardware decoder's usual latency): noVNC queued frame, flip, frame,
    // flip -- not a backlog (the host's BACKLOG_FRAMES is 3: four entries read as one and cut the bit rate)
    rfb._display._renderQ.push(decoding(0), { type: "flip" }, decoding(0), { type: "flip" });
    assert.equal(rfb.anxRenderQueue(), 2);
    rfb._display._renderQ.push(decoding(0), { type: "flip" }, { type: "fill", x: 0, y: 0, width: 1, height: 1 });
    assert.equal(rfb.anxRenderQueue(), 3, "a real backlog of three pictures still says so");
  } finally {
    globalThis.window = saved;
  }
});
