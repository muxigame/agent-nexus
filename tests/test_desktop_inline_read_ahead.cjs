"use strict";
// In-memory stream/parser/display replay: no WebSocket, screen, DOM, or real hardware decoder.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
globalThis.window = { console };
const load = (file) => import(pathToFileURL(path.join(STATIC, file)).href);
const KEY = [0, 0, 0, 1, 0x67, 0x42, 0, 0x1f, 0, 0, 0, 1, 0x68, 0xce, 0, 0, 0, 1, 0x65, 0x88];
const DELTA = [0, 0, 0, 1, 0x41, 0x9a, 2];
const settle = async () => { await new Promise(setImmediate); };

function update(id, { key = false, flags = key ? 1 : 0, width = 64, height = 48,
  coding = 50, count = 1, nonempty = true } = {}) {
  const au = nonempty ? Buffer.from([...(key ? KEY : DELTA), 1 + id % 251]) : Buffer.alloc(0);
  const head = Buffer.alloc(24);
  head.writeUInt16BE(count, 2);
  head.writeUInt16BE(width, 8);
  head.writeUInt16BE(height, 10);
  head.writeInt32BE(coding, 12);
  head.writeUInt32BE(au.length, 16);
  head.writeUInt32BE(flags, 20);
  return Buffer.concat([head, au]);
}

// Load the *actual vendored* FBU routine, without running the browser-only
// RFB constructor (DOM, keyboard, clipboard and a real WebSocket).
function actualFbu() {
  const source = fs.readFileSync(path.join(STATIC, "vendor/novnc/core/rfb.js"), "utf8");
  const start = source.indexOf("    _framebufferUpdate() {");
  const end = source.indexOf("\n    _handleRect() {", start);
  assert.ok(start >= 0 && end > start);
  return new Function("return ({" + source.slice(start, end) + "})._framebufferUpdate;")();
}

async function setup({ ahead = true, mode = "periodic" } = {}) {
  const { default: Display } = await load("vendor/novnc/core/display.js");
  const { default: Websock } = await load("vendor/novnc/core/websock.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  const { withH264 } = await load("local/desktop-rfb.js");
  let now = 0, wantKey = false, maxDecoderPending = 0, accepted = 0, realPaints = 0;
  let software = 0, keyRequests = 0;
  const paints = [], faults = [], injectedHolds = [], heldPeriods = new Set();
  const display = Object.create(Display.prototype);
  Object.assign(display, {
    _renderQ: [], _flushPromise: null, _flushResolve: null,
    flip(fromQueue = false) {
      if (!fromQueue && this._renderQ.length) this._renderQPush({ type: "flip" });
    },
    drawImage(frame) {
      if (typeof frame.timestamp === "number") { paints.push(now); realPaints++; }
    },
  });
  const sock = Object.create(Websock.prototype);
  Object.assign(sock, { _rQ: new Uint8Array(0), _rQlen: 0, _rQi: 0 });

  class FakeRFB {
    static messages = { fbUpdateRequest: () => { keyRequests++; wantKey = true; } };
    constructor() {
      this._display = display;
      this._sock = sock;
      this._flushing = false;
      this._rfbConnectionState = "connected";
      this._FBU = { rects: 0, encoding: null };
      this._fbWidth = 64;
      this._fbHeight = 48;
      this._decoders = {};
      if (!ahead) this._framebufferReadAhead = undefined;
    }
    _handleRect() {
      const { x, y, width, height, encoding } = this._FBU;
      assert.equal(encoding, 50, "non-video fixtures may not pass a busy display");
      return this._decoders[encoding].decodeRect(x, y, width, height, sock, display);
    }
    _handleMessage() {
      while (!this._flushing && (this._FBU.rects || !sock.rQwait("message", 1))) {
        if (!this._FBU.rects) assert.equal(sock.rQshift8(), 0);
        if (!this._framebufferUpdate()) return;
      }
    }
  }
  FakeRFB.prototype._framebufferUpdate = actualFbu();
  class FakeWebCodecs {
    constructor({ output }) { this.output = output; this.state = "unconfigured"; this.held = null; }
    configure(config) { this.config = config; this.state = "configured"; }
    close() { this.state = "closed"; }
    get decodeQueueSize() { return 0; } // driver accepted the chunk, output may still be held
    emit(chunk) {
      queueMicrotask(() => {
        if (this.state === "closed") return;
        this.output({ timestamp: chunk.timestamp, codedWidth: 64, codedHeight: 48, close() {} });
      });
    }
    decode(chunk) {
      accepted++;
      maxDecoderPending = Math.max(maxDecoderPending, viewer.anxDecoder.queueLength());
      const period = Math.floor(now / 5000);
      const injected = mode === "periodic" && period > 0 && !heldPeriods.has(period) &&
        this.config.hardwareAcceleration !== "prefer-software";
      if (mode !== "broken" && this.held) this.emit(this.held);
      this.held = null;
      if (injected) { heldPeriods.add(period); injectedHolds.push(now); }
      if (mode === "one-frame" || mode === "broken" || injected) this.held = chunk;
      else this.emit(chunk);
    }
  }
  window.VideoDecoder = FakeWebCodecs;
  window.EncodedVideoChunk = class Chunk { constructor(x) { Object.assign(this, x); } };
  const viewer = new (withH264(FakeRFB, H264Parser))();
  viewer.anxDecoder.now = () => now;
  viewer.anxEvents.software = () => software++;
  const failed = viewer.anxDecoder.failed.bind(viewer.anxDecoder);
  viewer.anxDecoder.failed = (error, kind) => { faults.push({ now, kind }); failed(error, kind); };
  const feed = (...parts) => {
    const data = Buffer.concat([Buffer.from(sock._rQ), ...parts]);
    sock._rQ = data;
    sock._rQlen = data.length;
    viewer._handleMessage();
  };
  function stats() {
    return { accepted, maxDecoderPending, realPaints, faults, injectedHolds, software, keyRequests,
      pending: viewer.anxDecoder.queueLength(), renderQueue: display._renderQ.length };
  }
  return { viewer, sock, feed, paints, stats, at: (t) => { now = t; },
    watch: () => viewer.anxDecoder.watch(viewer._flushing),
    consumeKey: () => { const value = wantKey; wantKey = false; return value; } };
}

test("steady 50 fps source: a hold every five seconds creates ~2 s stalls only with the original full flush", async (t) => {
  async function simulate(ahead) {
    const replay = await setup({ ahead });
    for (let i = 0; i <= 805; i++) {
      replay.at(i * 20);
      replay.feed(update(i, { key: i === 0 || replay.consumeKey() }));
      if (i % 5 === 0) replay.watch();
      await settle();
    }
    return { ...replay.stats(), maxPaintGap: Math.max(...replay.paints.slice(1).map((t, i) => t - replay.paints[i])) };
  }
  const original = await simulate(false);
  assert.deepEqual(original.injectedHolds, [5000, 10000]);
  assert.equal(original.faults.filter(x => x.kind === "stall").length, 2);
  assert.equal(original.software, 1);
  assert.ok(original.maxPaintGap >= 2000);
  const updated = await simulate(true);
  assert.deepEqual(updated.injectedHolds, [5000, 10000, 15000]);
  assert.deepEqual(updated.faults, []);
  assert.ok(updated.maxPaintGap <= 40);
  assert.ok(updated.maxDecoderPending <= 2);
  assert.equal(updated.realPaints, 806);
  t.diagnostic("Virtual replay: " + JSON.stringify({
    original: { maximumPaintGapMs: original.maxPaintGap, watchdogs: original.faults,
      hardwareHolds: original.injectedHolds, painted: original.realPaints,
      peakPending: original.maxDecoderPending },
    bounded: { maximumPaintGapMs: updated.maxPaintGap, watchdogs: updated.faults,
      hardwareHolds: updated.injectedHolds, painted: updated.realPaints,
      peakPending: updated.maxDecoderPending },
  }));
});

test("batched frames resume as a single decoder slot frees, not after the entire display drains", async () => {
  const h = await setup({ mode: "one-frame" });
  h.feed(update(0, { key: true }), update(1), update(2), update(3), update(4));
  assert.equal(h.stats().accepted, 2, "only one additional AU may be pending synchronously");
  assert.equal(h.viewer._flushing, true, "third AU waits for a slot");
  await settle();
  assert.equal(h.stats().accepted, 5, "a single-slot resume drains the batched input stream");
  assert.equal(h.stats().realPaints, 4);
  assert.equal(h.stats().pending, 1);
  assert.equal(h.stats().maxDecoderPending, 2);
  assert.equal(h.viewer._flushing, false);
});

test("partial same-surface header is retried when data arrives; already-popped type is rewound", async () => {
  const h = await setup({ mode: "one-frame" });
  h.feed(update(0, { key: true }));
  const consumed = h.sock._rQi;
  const next = update(1);
  h.feed(next.subarray(0, 14));
  assert.equal(h.sock._rQi, consumed);
  assert.equal(h.viewer._FBU.rects, 0);
  assert.equal(h.viewer._flushing, false);
  h.feed(next.subarray(14));
  await settle();
  assert.equal(h.stats().accepted, 2);
  assert.equal(h.stats().realPaints, 1);
});

test("resets, size/mode changes, multiple rects and non-video preserve stock full flush", async (t) => {
  for (const options of [{ flags: 1 }, { flags: 2 }, { width: 320 }, { coding: -223 },
    { count: 2 }, { nonempty: false }]) {
    await t.test(JSON.stringify(options), async () => {
      const h = await setup({ mode: "one-frame" });
      h.feed(update(0, { key: true }));
      h.feed(update(1, options));
      assert.equal(h.stats().accepted, 1);
      assert.equal(h.viewer._flushing, true);
    });
  }
});

test("genuinely stuck decoder stays bounded and the existing watchdog still asks for a key frame", async () => {
  const h = await setup({ mode: "broken" });
  h.feed(update(0, { key: true }), update(1), update(2), update(3));
  assert.equal(h.stats().pending, 2);
  h.at(1999);
  h.watch();
  assert.equal(h.stats().faults.length, 0);
  h.at(2001);
  h.watch();
  assert.deepEqual(h.stats().faults, [{ now: 2001, kind: "stall" }]);
  assert.equal(h.stats().keyRequests, 1);
  assert.equal(h.stats().maxDecoderPending, 2);
});
