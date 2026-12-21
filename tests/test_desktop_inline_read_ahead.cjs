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
const RFB_SOURCE = fs.readFileSync(path.join(STATIC, "vendor/novnc/core/rfb.js"), "utf8");
function actual(name, bindings = {}) {
  const start = RFB_SOURCE.indexOf("    " + name + "(");
  const end = RFB_SOURCE.indexOf("\n    }", start) + "\n    }".length;
  assert.ok(start >= 0 && end > start);
  return new Function(...Object.keys(bindings), "return ({" + RFB_SOURCE.slice(start, end) + "})." + name)(
    ...Object.values(bindings));
}
function cursor({coding=-239, w=2, h=2, hotX=0, hotY=1} = {}) {
  const header=Buffer.alloc(12);
  header.writeUInt16BE(hotX,0); header.writeUInt16BE(hotY,2);
  header.writeUInt16BE(w,4); header.writeUInt16BE(h,6); header.writeInt32BE(coding,8);
  return Buffer.concat([header, Buffer.alloc((w*4+Math.ceil(w/8))*h,0xff)]);
}
function fence(seq) {
  return Buffer.from([248,0,0,0,128,0,0,0,8,...Buffer.from(seq.toString(16).padStart(8,"0"))]);
}

function update(id, { key = false, flags = key ? 1 : 0, width = 64, height = 48,
  coding = 50, count = 1, nonempty = true, trailing = null, declaredLength = null } = {}) {
  const au = nonempty ? Buffer.from([...(key ? KEY : DELTA), 1 + id % 251]) : Buffer.alloc(0);
  const head = Buffer.alloc(24);
  head.writeUInt16BE(trailing && count === 1 ? 2 : count, 2);
  head.writeUInt16BE(width, 8);
  head.writeUInt16BE(height, 10);
  head.writeInt32BE(coding, 12);
  head.writeUInt32BE(declaredLength ?? au.length, 16);
  head.writeUInt32BE(flags, 20);
  return Buffer.concat(trailing ? [head, au, trailing] : [head, au]);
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

async function setup({ ahead = true, allowMixed = true, mode = "periodic", actualReceive = false } = {}) {
  const { default: Display } = await load("vendor/novnc/core/display.js");
  const { default: Websock } = await load("vendor/novnc/core/websock.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  const { withH264 } = await load("local/desktop-rfb.js");
  let now = 0, wantKey = false, maxDecoderPending = 0, accepted = 0, realPaints = 0;
  let software = 0, keyRequests = 0;
  const paints = [], faults = [], injectedHolds = [], cursors = [], replies = [], acceptedChunks = [], heldPeriods = new Set();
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
  Object.assign(sock, { _rQ: new Uint8Array(0), _rQlen: 0, _rQi: 0,
    _sQ: new Uint8Array(64), _sQbufferSize: 64, _sQlen: 0, _websocket: {
      readyState: "open", send(bytes) {replies.push({at:now, seq:Number.parseInt(Buffer.from(bytes.subarray(9)).toString(),16),
        bytes:Buffer.from(bytes).toString("hex")});}
    },
  });
  const actualFence = actual("_handleServerFenceMsg", {RFB:{messages:{clientFence:actual("clientFence")}}});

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
      if (encoding === -239) return actual("_handleCursor").call(this);
      assert.equal(encoding, 50, "other non-video fixtures may not pass a busy display");
      return this._decoders[encoding].decodeRect(x, y, width, height, sock, display);
    }
    _handleMessage() {
      while (!this._flushing && (this._FBU.rects || !sock.rQwait("message", 1))) {
        if (!this._FBU.rects) {
          const type=sock.rQshift8();
          if (type === 248) {if (!actualFence.call(this)) return; continue;}
          assert.equal(type,0);
        }
        if (!this._framebufferUpdate()) return;
      }
    }
    _updateCursor(_rgba,hotX,hotY,w,h) {cursors.push([now,hotX,hotY,w,h]);}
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
      acceptedChunks.push({timestamp:chunk.timestamp, type:chunk.type});
      maxDecoderPending = Math.max(maxDecoderPending, viewer.anxDecoder.queueLength());
      const period = Math.floor(now / 5000);
      const injected = (mode === "periodic" || mode === "one-tail" && period === 1)
        && period > 0 && !heldPeriods.has(period) &&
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
  if (ahead && !allowMixed) {
    // v0.8.58 exact one-rectangle gate for side-by-side replay.
    const gate=viewer._framebufferReadAhead.bind(viewer);
    viewer._framebufferReadAhead = () => sock.rQpeekBytes(3,false)[2]===2 ? false : gate();
  }
  viewer.anxDecoder.now = () => now;
  if (actualReceive) {
    sock._rQbufferSize = 1024;
    sock._rQ = new Uint8Array(sock._rQbufferSize);
    sock._eventHandlers = { message: () => viewer._handleMessage() };
    sock._anxFenceProbe.clock = () => now;
  }
  viewer.anxEvents.software = () => software++;
  const failed = viewer.anxDecoder.failed.bind(viewer.anxDecoder);
  viewer.anxDecoder.failed = (error, kind) => { faults.push({ now, kind }); failed(error, kind); };
  const feed = (...parts) => {
    if (actualReceive) return sock._recvMessage({data:Buffer.concat(parts)});
    const data = Buffer.concat([Buffer.from(sock._rQ), ...parts]);
    sock._rQ = data;
    sock._rQlen = data.length;
    viewer._handleMessage();
  };
  function stats() {
    return { accepted, maxDecoderPending, realPaints, faults, injectedHolds, software, keyRequests,
      pending: viewer.anxDecoder.queueLength(), renderQueue: display._renderQ.length };
  }
  return { viewer, sock, feed, paints, cursors, replies, acceptedChunks, stats, at: (t) => { now = t; },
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
    { trailing: cursor({coding:-223}) }, { trailing:cursor({w:257}) }, { trailing:cursor({hotX:2}) },
    { count:3 }, { nonempty: false }, { trailing:cursor(), declaredLength:0xffffffff }]) {
    await t.test(JSON.stringify({...options,trailing:options.trailing?.subarray(0,12).toString("hex")}), async () => {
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

test("same-dimension H264+Cursor: periodic 5s or isolated raw-stream tail; exact Fence ordering and 8 in-flight credits", async t => {
  async function simulate(allowMixed, periodic) {
    const h=await setup({allowMixed,mode:periodic?"periodic":"one-tail",actualReceive:true});
    let seq=1, cursorFramesSent=0, peakCredit=0;
    const sendAt=new Map(), outstanding=new Set(), browserRows=new Map();
    const probe=h.sock._anxFenceProbe;
    const takeFeedback=()=>{
      const legacy=probe.take(), rows=probe.takeRows();
      if(legacy) {
        assert.equal(legacy[1],0,"virtual WebSocket admission retains each tail");
        assert.equal(legacy[0],rows.length);
        for(const row of rows) {
          assert.equal(browserRows.has(row[0]),false,"one numeric timing sample per actual reply");
          browserRows.set(row[0],row);
        }
      } else assert.equal(rows.length,0);
    };
    let replied=0;
    for(let i=0;i<=805;i++) {
      h.at(i*20);
      for(;replied<h.replies.length;replied++) outstanding.delete(h.replies[replied].seq);
      if(outstanding.size<8) {
        // The AU after each deliberately held picture carries a real standard Cursor, plus an ordered Fence.
        const isMixed=periodic ? i>1&&i%250===1 : i===251;
        const trailing=isMixed?cursor():null;
        if(isMixed) cursorFramesSent++;
        sendAt.set(seq,i*20); outstanding.add(seq); peakCredit=Math.max(peakCredit,outstanding.size);
        h.feed(update(i,{key:i===0||h.consumeKey(),trailing}),fence(seq++));
      }
      if(i%5===0) h.watch();
      await settle();
      if(i%12===0) takeFeedback();  // existing feedback window, driven by virtual clock
    }
    takeFeedback();
    const gaps=h.paints.slice(1).map((at,i)=>at-h.paints[i]);
    let expected=1;
    for(const ack of h.replies) {
      assert.equal(ack.seq,expected++);
      assert.equal(ack.bytes,"f80000000000000008"+Buffer.from(ack.seq.toString(16).padStart(8,"0")).toString("hex"));
    }
    assert.equal(browserRows.size,h.replies.length);
    const slowest=h.replies.reduce((slow,ack)=>
      !slow || ack.at-sendAt.get(ack.seq)>slow.at-sendAt.get(slow.seq) ? ack : slow, null);
    const peakRow=browserRows.get(slowest.seq);
    assert.equal(peakRow[0],slowest.seq);
    return {...h.stats(),maxPaintGap:Math.max(...gaps),maxFence:slowest.at-sendAt.get(slowest.seq),
            peakRow,peakCredit,cursorFramesSent,seenCursor:h.cursors.length, firstCursor:h.cursors[0]?.[0], acceptedChunks:h.acceptedChunks};
  }
  for (const periodic of [false,true]) {
    const original=await simulate(false,periodic), fixed=await simulate(true,periodic);
    assert.ok(original.maxPaintGap>=2000);
    assert.ok(original.maxFence>=2000);
    assert.ok(original.peakRow[1]>=2000,"client-side gate accounts for the matched synthetic high RTT");
    assert.equal(original.peakRow[3],3,"full-render flush waits on a mixed update");
    assert.equal(original.peakCredit,8);
    assert.equal(original.faults.filter(x=>x.kind==="stall").length,periodic?2:1);
    assert.ok(fixed.maxPaintGap<=40);
    assert.ok(fixed.maxFence<=20);
    assert.ok(fixed.peakRow[1]<=20,"the same observable fence is no longer parser-gated");
    assert.ok(fixed.maxDecoderPending<=2);
    assert.deepEqual(fixed.faults,[]);
    assert.equal(fixed.realPaints,806);
    assert.equal(fixed.acceptedChunks.filter(x=>x.type==="key").length,1);
    assert.equal(fixed.seenCursor,fixed.cursorFramesSent);
    assert.equal(fixed.firstCursor,5020);
    assert.ok(original.firstCursor>=7000);
    t.diagnostic(JSON.stringify({pattern:periodic?"every5s":"isolated",
      v0858:{paint:original.maxPaintGap,fence:original.maxFence,peakRow:original.peakRow,peakCredit:original.peakCredit,watchdogs:original.faults.length},
      fixed:{paint:fixed.maxPaintGap,fence:fixed.maxFence,peakRow:fixed.peakRow,peakCredit:fixed.peakCredit,watchdogs:fixed.faults.length}}));
  }
});

test("mixed update with fragmented AU/header/cursor rechecks from exactly the same starting byte", async () => {
  const h=await setup({mode:"one-frame"});
  h.feed(update(0,{key:true}),fence(1));
  const consumed=h.sock._rQi;
  const mix=update(1,{trailing:cursor()});
  for(const [a,b] of [[0,14],[14,29],[29,mix.length-1]]) {
    h.feed(mix.subarray(a,b));
    assert.equal(h.sock._rQi,consumed);
    assert.equal(h.viewer._flushing,false);
    assert.equal(h.stats().accepted,1);
    assert.equal(h.cursors.length,0);
    assert.equal(h.replies.length,1);
  }
  h.feed(mix.subarray(mix.length-1),fence(2));
  await settle();
  assert.equal(h.stats().accepted,2);
  assert.equal(h.stats().realPaints,1);
  assert.equal(h.cursors.length,1);
  assert.deepEqual(h.replies.map(x=>x.seq),[1,2]);
});

test("batched mixed stream submits max two AUs; a broken decoder still uses existing key-frame recovery", async () => {
  const h = await setup({mode:"broken"});
  h.feed(update(0,{key:true}),fence(1),update(1,{trailing:cursor()}),fence(2),
    update(2,{trailing:cursor()}),fence(3),update(3),fence(4));
  assert.equal(h.stats().pending,2);
  assert.equal(h.stats().accepted,2);
  assert.deepEqual(h.replies.map(x=>x.seq),[1,2]);
  assert.equal(h.cursors.length,1);
  assert.equal(h.viewer._flushing,true);
  h.at(1999);h.watch();
  assert.equal(h.stats().keyRequests,0);
  h.at(2001);h.watch();
  assert.equal(h.stats().keyRequests,1);
  assert.deepEqual(h.stats().faults,[{now:2001,kind:"stall"}]);
  await settle();
  assert.ok(h.stats().maxDecoderPending<=2);
  assert.equal(h.stats().realPaints,0);
});
