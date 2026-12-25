// Test entry only: a real browser/Display/RFB parser, with bytes from an in-memory source.
import RFB from "/vendor/novnc/core/rfb.js";
import Display from "/vendor/novnc/core/display.js";
import Websock from "/vendor/novnc/core/websock.js";
import { H264Parser } from "/vendor/novnc/core/decoders/h264.js";
import { withH264 } from "/local/desktop-rfb.js";

const KEY = [0, 0, 0, 1, 0x67, 0x42, 0, 0x1f, 0, 0, 0, 1, 0x68, 0xce, 0, 0, 0, 1, 0x65, 0x88];
const DELTA = [0, 0, 0, 1, 0x41, 0x9a, 2];
const task = () => new Promise(resolve => setTimeout(resolve, 0));

function update(au, width, height, flags, encoding = 50) {
  const bytes = new Uint8Array((encoding === 50 ? 24 : 16) + au.length);
  const header = new DataView(bytes.buffer);
  header.setUint16(2, 1); // one full-surface or resize rectangle
  header.setUint16(8, width);
  header.setUint16(10, height);
  header.setInt32(12, encoding);
  if (encoding === 50) {
    header.setUint32(16, au.length);
    header.setUint32(20, flags);
    bytes.set(au, 24);
  }
  return bytes;
}

function createViewer(ahead, mode, options = {}) {
  const realCodec = window.VideoDecoder, realChunk = window.EncodedVideoChunk;
  const canvas = document.createElement("canvas");
  document.body.replaceChildren(canvas);
  const display = new Display(canvas), sock = new Websock();
  display.resize(64, 48);
  const actualDraw = display.drawImage.bind(display);
  const paints = [], faults = [], holds = [], heldPeriods = new Set();
  const time = () => mode === "real" ? performance.now() : state.time;
  const state = { time: 0, peak: 0, keyRequests: 0, software: 0, accepted: 0 };
  display.drawImage = (frame, ...args) => {
    actualDraw(frame, ...args);
    if (typeof frame.timestamp === "number") {
      paints.push({ ms: time(), width: display.width, height: display.height,
        color: Array.from(display._drawCtx.getImageData(4, 4, 1, 1).data.slice(0, 3)) });
    }
  };
  sock._rQ = new Uint8Array(0);
  sock.sQpush8 = sock.sQpush16 = sock.flush = () => {}; // discard synthetic outbound update requests
  class LocalRFB {
    constructor() {
      Object.assign(this, { _display: display, _sock: sock, _flushing: false, _rfbConnectionState: "connected",
        _FBU: { rects: 0, encoding: null }, _fbWidth: 64, _fbHeight: 48, _decoders: {},
        _enabledContinuousUpdates: true, _fbDepth: 24 });
    }
    _updateClip() {}
    _updateScale() {}
    _saveExpectedClientSize() {}
    _fail(error) { throw new Error(error); }
  }
  // The actual WebSocket-creating constructor is deliberately excluded. The real FBU
  // methods, message parsing, H.264 decoder controller and Display queue are inherited.
  Object.setPrototypeOf(LocalRFB, RFB);
  Object.setPrototypeOf(LocalRFB.prototype, RFB.prototype);
  class DelayCodec {
    constructor({ output }) { this.output = output; this.state = "unconfigured"; this.held = null; }
    configure(config) { this.config = config; this.state = "configured"; }
    close() { this.state = "closed"; }
    get decodeQueueSize() { return 0; }
    emit(chunk) {
      queueMicrotask(() => {
        if (this.state === "closed") return;
        const picture = new OffscreenCanvas(64, 48);
        const ctx = picture.getContext("2d");
        ctx.fillStyle = "rgb(" + ((chunk.timestamp * 7) % 255) + ",120,160)";
        ctx.fillRect(0, 0, 64, 48);
        this.output(new VideoFrame(picture, { timestamp: chunk.timestamp }));
      });
    }
    decode(chunk) {
      state.accepted++;
      state.peak = Math.max(state.peak, viewer.anxDecoder.queueLength());
      const period = Math.floor(time() / 5000);
      const inject = mode === "periodic" && period > 0 && !heldPeriods.has(period) &&
        this.config.hardwareAcceleration !== "prefer-software";
      if (this.held && mode !== "broken") this.emit(this.held);
      this.held = null;
      if (inject) { heldPeriods.add(period); holds.push(time()); }
      if (mode === "broken" || inject) this.held = chunk;
      else this.emit(chunk);
    }
  }

  if (options.delayOutput) {
    window.VideoDecoder = class {
      constructor({output,error}) {
        let count=0;
        this.inner=new realCodec({output:frame=>{
          if(++count===3)setTimeout(()=>this.inner.state==="closed"?frame.close():output(frame),120);
          else output(frame);
        },error});
      }
      configure(config){this.inner.configure(config);}
      decode(chunk){this.inner.decode(chunk);}
      close(){this.inner.close();}
      get state(){return this.inner.state;}
      get decodeQueueSize(){return this.inner.decodeQueueSize;}
    };
  } else if (mode !== "real") {
    window.VideoDecoder = DelayCodec;
    window.EncodedVideoChunk = class { constructor(options) { Object.assign(this, options); } };
  }
  let viewer;
  if(options.wire)sessionStorage.setItem("anx.qa.mediaWire","1");
  try {
    viewer = new (withH264(LocalRFB, H264Parser))();
  } finally {
    window.VideoDecoder = realCodec;
    window.EncodedVideoChunk = realChunk;
    if(options.wire)sessionStorage.removeItem("anx.qa.mediaWire");
  }
  if (!ahead) viewer._framebufferReadAhead = undefined;
  viewer.anxDecoder.now = time;
  viewer.anxEvents.software = () => state.software++;
  viewer.anxRequestKeyFrame = () => { state.keyRequests++; };
  const failed = viewer.anxDecoder.failed.bind(viewer.anxDecoder);
  viewer.anxDecoder.failed = (error, kind) => { faults.push({ ms: time(), kind }); failed(error, kind); };
  return {
    viewer, state, paints, faults, holds, display, canvas, sock,
    feed(...updates) {
      const tail = sock._rQ.subarray(sock._rQi, sock._rQlen);
      const bytes = new Uint8Array(tail.length + updates.reduce((size, part) => size + part.length, 0));
      bytes.set(tail); let offset = tail.length;
      for (const part of updates) { bytes.set(part, offset); offset += part.length; }
      sock._rQ = bytes; sock._rQi = 0; sock._rQlen = bytes.length;
      viewer._handleMessage();
    },
  };
}

function summary(h) {
  const gaps = h.paints.slice(1).map((paint, i) => paint.ms - h.paints[i].ms).sort((a, b) => a - b);
  return { painted: h.paints.length, faults: h.faults, software: h.state.software,
    keyRequests: h.state.keyRequests, holds: h.holds, peak: h.state.peak,
    decoded: h.viewer.anxDecoder.decoded, first: h.paints[0], last: h.paints.at(-1),
    maxGap: gaps.at(-1) ?? 0, p95Gap: gaps[Math.ceil(.95 * gaps.length) - 1] ?? 0 };
}

export async function periodic(ahead) {
  const h = createViewer(ahead, "periodic");
  let requested = 0;
  for (let i = 0; i <= 805; i++) {
    h.state.time = i * 20;
    const key = i === 0 || requested !== h.state.keyRequests;
    requested = h.state.keyRequests;
    h.feed(update(key ? KEY : DELTA, 64, 48, Number(key)));
    if (i % 5 === 0) h.viewer.anxDecoder.watch(h.viewer._flushing);
    // Native microtasks are enough to drain this bounded queue without browser timer clamping.
    for (let j = 0; j < 20; j++) await Promise.resolve();
  }
  return summary(h);
}

export async function broken() {
  const h = createViewer(true, "broken");
  h.feed(update(KEY, 64, 48, 1), ...Array.from({ length: 3 }, () => update(DELTA, 64, 48, 0)));
  h.state.time = 1999; h.viewer.anxDecoder.watch(h.viewer._flushing);
  const before = h.faults.slice();
  h.state.time = 2001; h.viewer.anxDecoder.watch(h.viewer._flushing);
  await task();
  return { before, ...summary(h) };
}

export async function native(segments) {
  if (typeof VideoDecoder !== "function") return { supported: false, reason: "VideoDecoder unavailable" };
  const support = await VideoDecoder.isConfigSupported({ codec: segments[0].codec,
    codedWidth: segments[0].width, codedHeight: segments[0].height, optimizeForLatency: true });
  if (!support.supported) return { supported: false, reason: "local H.264 configuration unsupported" };
  const h = createViewer(true, "real");
  const actualDecodeRect = h.viewer.anxDecoder.decodeRect;
  h.viewer.anxDecoder.decodeRect = (...args) => {
    const result = actualDecodeRect(...args);
    h.state.peak = Math.max(h.state.peak, h.viewer.anxDecoder.queueLength());
    return result;
  };
  const started = performance.now(); let count = 0;
  for (const [index, { width, height, packets }] of segments.entries()) {
    if (index) h.feed(update([], width, height, 0, -223)); // actual RFB DesktopSize before new IDR
    for (const [i, au] of packets.entries()) {
      const delay = started + count++ * 20 - performance.now();
      if (delay > 0) await new Promise(resolve => setTimeout(resolve, delay));
      h.feed(update(au, width, height, i === 0 ? (index ? 2 : 1) : 0));
      h.viewer.anxDecoder.watch(h.viewer._flushing);
    }
  }
  const deadline = performance.now() + 900;
  while (h.display.pending() && performance.now() < deadline) {
    h.viewer.anxDecoder.watch(h.viewer._flushing);
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  // Use visible canvas, not just the decoder callbacks, for the final product pixel.
  const finalPixel = Array.from(h.canvas.getContext("2d").getImageData(4, 4, 1, 1).data.slice(0, 3));
  const segmentPaints = segments.map(({ width, height }) =>
    h.paints.filter(p => p.width === width && p.height === height).length);
  return { supported: true, sent: count, segmentPaints, finalPixel,
    distinctColors: new Set(h.paints.map(p => p.color.join(","))).size, ...summary(h) };
}

// Actual local WebSocket transport into the same product parser/decoder/Canvas.
// Synthetic test data only; controls can deliberately defer a real decoder output.
export async function wireSocket(url,codec,width,height,count,delayOutput=false) {
  if (typeof VideoDecoder !== "function") return {supported:false};
  const support=await VideoDecoder.isConfigSupported({codec,codedWidth:width,codedHeight:height,optimizeForLatency:true});
  if(!support.supported)return {supported:false};
  const h=createViewer(true,"real",{wire:true,delayOutput});
  h.viewer._fbWidth=width;h.viewer._fbHeight=height;h.display.resize(width,height);
  h.sock.on("message",()=>h.viewer._handleMessage());
  let closed=false;
  h.sock.on("close",()=>closed=true);
  h.sock.open(url,["binary"]);
  const deadline=performance.now()+5000;
  while(performance.now()<deadline){
    const snap=window.__anxMediaWireTrace.snapshot();
    if(snap.count>=count&&!h.display.pending())break;
    await new Promise(r=>setTimeout(r,10));
  }
  const trace=window.__anxMediaWireTrace.snapshot();
  const last=window.__anxMediaWireTrace.latestCommit();
  h.sock.close();
  return {supported:true,trace,last,decoded:h.viewer.anxDecoder.decoded,faults:h.faults.length,
          finalCanvas:[h.canvas.width,h.canvas.height],closed};
}
