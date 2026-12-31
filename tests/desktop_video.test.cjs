"use strict";
// The 远程桌面 viewer's video socket (agent_nexus/static/local/desktop-video.js): the UDP lane's frames from the
// local core (agent_nexus/desktop_video.py), decoded with a mocked VideoDecoder and drawn newest first.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
globalThis.window = globalThis.window || { console };
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

const KEY = [0, 0, 0, 1, 0x67, 0x42, 0x00, 0x1f, 0, 0, 0, 1, 0x68, 0xce, 0, 0, 0, 1, 0x65, 0x88, 0x84];
const DELTA = [0, 0, 0, 1, 0x41, 0x9a, 0x02];

class FakeDecoder {
  static made = [];
  constructor({ output, error }) { this.output = output; this.error = error; this.state = "unconfigured"; this.chunks = []; FakeDecoder.made.push(this); }
  get decodeQueueSize() { return this.chunks.length; }
  configure(config) { this.config = config; this.state = "configured"; }
  decode(chunk) { this.chunks.push(chunk); }
  close() { this.state = "closed"; }
  emit(timestamp) { const frame = { timestamp, closed: false, close() { this.closed = true; } }; this.output(frame); return frame; }
  emitAll() { return this.chunks.splice(0).map((c) => this.emit(c.timestamp)); }
}
class Chunk { constructor(init) { Object.assign(this, init); } }

/** one video message as desktop_video.pack builds it */
function message(frame, { key = false, width = 64, height = 48, capTs = 1000 + frame, ver = 1 } = {}) {
  const au = key ? KEY : DELTA;
  const out = Buffer.alloc(14 + au.length);
  out.writeUInt8(ver, 0);
  out.writeUInt8(key ? 3 : 0, 1);
  out.writeUInt32BE(frame, 2);
  out.writeUInt32BE(capTs, 6);
  out.writeUInt16BE(width, 10);
  out.writeUInt16BE(height, 12);
  Buffer.from(au).copy(out, 14);
  return out.buffer.slice(out.byteOffset, out.byteOffset + out.length);
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

async function setup({ size = [64, 48], drawOk = () => true } = {}) {
  FakeDecoder.made = [];
  const video = await load("local/desktop-video.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  let clock = 0;
  const frames = [];
  const drawn = [];
  const keys = [];
  const lane = new video.LaneVideo({
    api: { Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk },
    draw: (frame, width, height) => { if (!drawOk()) return false; drawn.push({ frame, width, height }); return true; },
    size: () => size,
    keyFrame: () => keys.push(clock),
    raf: (run) => frames.push(run),
    now: () => clock,
  });
  const animate = () => { const run = frames.splice(0); run.forEach((f) => f()); return run.length; };
  return { video, lane, drawn, keys, animate, tick: (ms) => { clock += ms; }, decoder: () => FakeDecoder.made.at(-1) };
}

test("a message parses into its header and the access unit", async () => {
  const { parseVideoMessage, HEADER_BYTES } = await load("local/desktop-video.js");
  const parsed = parseVideoMessage(message(7, { key: true, width: 1920, height: 1080, capTs: 0xfffffff0 }));
  assert.equal(HEADER_BYTES, 14);
  assert.deepEqual({ ...parsed, au: [...parsed.au] }, { key: true, reset: true, frame: 7, capTs: 0xfffffff0, width: 1920, height: 1080, au: KEY });
  assert.equal(parseVideoMessage(message(1, { ver: 2 })), null);
  assert.equal(parseVideoMessage(new Uint8Array(13)), null);
});

test("the socket opens only for a core that offers it and a browser that decodes H.264", async () => {
  const { laneVideoSid, videoSocketURL } = await load("local/desktop-video.js");
  assert.equal(laneVideoSid({ laneWs: "abcdefgh12" }, true, true), "abcdefgh12");
  assert.equal(laneVideoSid({ laneWs: "abcdefgh12" }, false, true), "", "JPEG only: inline");
  assert.equal(laneVideoSid({ laneWs: "abcdefgh12" }, true, false), "", "no WebCodecs: inline");
  assert.equal(laneVideoSid({ laneWs: "" }, true, true), "", "an older core: inline");
  assert.equal(laneVideoSid(null, true, true), "");
  assert.equal(videoSocketURL(50123, "s_1", { protocol: "http:", host: "127.0.0.1:8770", hostname: "127.0.0.1" }),
    "ws://127.0.0.1:50123/desktop/video?sid=s_1", "the remote desktop process's port, not the console's");
});

test("the hello's lane_ws reaches ExtState (only a well-formed sid)", async () => {
  const { ExtState } = await load("local/desktop-ext.js");
  const ext = new ExtState();
  ext.receive({ t: "hello", features: [], video: ["lane"], lane_ws: "Abc-_123456789" });
  assert.equal(ext.hello.laneWs, "Abc-_123456789");
  assert.equal(ext.has("lane"), false, "lane is the cores' business, not a browser feature");
  ext.receive({ t: "hello", features: [], lane_ws: "bad sid/../" });
  assert.equal(ext.hello.laneWs, "");
});

test("frames before the first key frame are not decoded; a key frame is asked for", async () => {
  const { lane, keys, decoder } = await setup();
  lane.receive(message(1));
  assert.equal(FakeDecoder.made.length, 0);
  assert.equal(keys.length, 1);
  lane.receive(message(2, { key: true }));
  lane.receive(message(3));
  assert.deepEqual(decoder().chunks.map((c) => c.type), ["key", "delta"]);
});

test("only the newest decoded picture is drawn; the older ones are closed", async () => {
  const { lane, drawn, animate, decoder } = await setup();
  lane.receive(message(1, { key: true }));
  lane.receive(message(2));
  lane.receive(message(3));
  const out = decoder().emitAll();
  await flush();
  assert.equal(animate(), 1, "one animation frame for the burst");
  assert.equal(drawn.length, 1);
  assert.equal(drawn[0].frame, out[2], "the newest picture");
  assert.ok(out[0].closed && out[1].closed && out[2].closed, "replaced pictures closed, the drawn one too");
  assert.equal(lane.skipped, 2);
  assert.equal(lane.drawn, 1);
  assert.equal(lane.lastCapTs, 1003);
  assert.equal(lane.active(), true);
});

test("a busy screen keeps the picture in the slot for the next animation frame", async () => {
  let ok = false;
  const { lane, drawn, animate, decoder } = await setup({ drawOk: () => ok });
  lane.receive(message(1, { key: true }));
  decoder().emitAll();
  await flush();
  assert.equal(animate(), 1);
  assert.equal(drawn.length, 0);
  ok = true;
  assert.equal(animate(), 1, "rescheduled");
  assert.equal(drawn.length, 1);
});

test("a decoder backlog skips deltas until a key frame and asks for one ({\"t\":\"kf\"})", async () => {
  const { lane, keys, decoder, tick } = await setup();
  lane.receive(message(1, { key: true }));
  tick(1000);
  for (let n = 2; n <= 4; n++) lane.receive(message(n));  // nothing comes out: the decoder falls behind
  const { BACKLOG_HOLD_MS } = await load("local/desktop-h264.js");
  tick(BACKLOG_HOLD_MS);  // ... and stays behind (a burst that clears at once costs no key frame)
  lane.receive(message(5));
  const live = decoder();
  assert.equal(live.chunks.length, 4, "the key and three deltas; the fourth delta is behind a lasting backlog");
  assert.equal(keys.length, 1);
  lane.receive(message(6));
  assert.equal(live.chunks.length, 4, "skipped until a key frame");
  lane.receive(message(7, { key: true }));  // a key frame resets the decoder (flag 2): a fresh one takes it
  assert.equal(decoder().chunks.at(-1).type, "key");
});

test("a picture of another size than the framebuffer waits for a key frame at the right size", async () => {
  const size = [64, 48];
  const { lane, keys, decoder, tick } = await setup({ size });
  lane.receive(message(1, { key: true, width: 128, height: 96 }));
  assert.equal(FakeDecoder.made.length, 0);
  assert.equal(lane.mismatched, 1);
  assert.equal(keys.length, 1);
  tick(400);
  size[0] = 128; size[1] = 96;  // the RFB stream's resize arrived
  lane.receive(message(2, { width: 128, height: 96 }));
  assert.equal(FakeDecoder.made.length, 0, "a delta cannot start");
  lane.receive(message(3, { key: true, width: 128, height: 96 }));
  assert.equal(decoder().config.codedWidth, 128);
});

test("inline video again (reset) drops the undrawn picture and waits for a key frame; close stops it all", async () => {
  const { lane, drawn, animate, decoder } = await setup();
  lane.receive(message(1, { key: true }));
  const [picture] = decoder().emitAll();
  await flush();
  lane.reset();
  assert.ok(picture.closed);
  animate();
  assert.equal(drawn.length, 0);
  lane.receive(message(2));
  assert.equal(decoder().chunks.length, 0, "a delta after reset is not decoded");
  lane.close();
  assert.equal(lane.receive(message(3, { key: true })), false);
});

test("a late decoder callback and an already resolved promise cannot repaint after switching inline", async () => {
  const { lane, drawn, animate, decoder } = await setup();
  lane.receive(message(1, { key: true }));
  lane.receive(message(2));
  const previous = decoder();
  const first = previous.emit(previous.chunks[0].timestamp); // promise settled; microtask pending
  lane.reset();
  const late = previous.emit(previous.chunks[1].timestamp);
  await flush();
  animate();
  assert.equal(drawn.length, 0);
  assert.ok(first.closed && late.closed);
  lane.receive(message(3, { key: true }));
  decoder().emitAll();
  await flush();
  animate();
  assert.equal(lane.lastCapTs, 1003);
});

test("a resize between decode and animation discards the wrong-size slot", async () => {
  const size = [64, 48];
  const { lane, drawn, animate, decoder, keys } = await setup({ size });
  lane.receive(message(1, { key: true }));
  const [frame] = decoder().emitAll();
  await flush();
  size[0] = 128;
  animate();
  assert.equal(drawn.length, 0);
  assert.ok(frame.closed && lane.awaitKey);
  assert.equal(keys.length, 1);
});

test("openLaneVideo: binary messages feed the decoder, kf goes as text, a close from the far end reports", async () => {
  const { openLaneVideo } = await load("local/desktop-video.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  FakeDecoder.made = [];
  class FakeSocket {
    static last = null;
    constructor(url) { this.url = url; this.sent = []; this.readyState = 1; FakeSocket.last = this; }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; }
  }
  let closed = 0;
  let bytes = 0;
  const handle = openLaneVideo("ws://x/video?sid=s", {
    api: { Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk },
    draw: () => true, size: () => [64, 48], raf: () => {}, now: () => 0,
  }, { WebSocket: FakeSocket, onClose: () => closed++, onBytes: (n) => { bytes += n; } });
  const socket = FakeSocket.last;
  assert.equal(socket.binaryType, "arraybuffer");
  socket.onmessage({ data: message(1) });  // a delta first: kf asked for
  assert.deepEqual(socket.sent, [JSON.stringify({ t: "kf" })]);
  socket.onmessage({ data: message(2, { key: true }) });
  assert.equal(FakeDecoder.made.length, 1);
  assert.ok(bytes > 28);
  socket.onmessage({ data: "text is ignored" });
  socket.onclose({});
  assert.equal(closed, 1);
  assert.equal(handle.video.closed, true);
  // closed by the page: no report
  const again = openLaneVideo("ws://x", { api: { Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk }, draw: () => true },
    { WebSocket: FakeSocket, onClose: () => closed++ });
  again.close();
  FakeSocket.last.onclose({});
  assert.equal(closed, 1);
});

test("the viewer draws a lane picture straight onto the screen, never while noVNC's queue still draws", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  const drawnImages = [];
  let flips = 0;
  class StubRFB {
    constructor() {
      this._decoders = {};
      this._display = { _renderQ: [], drawImage: (...args) => drawnImages.push(args), flip: () => { flips++; } };
      this._rfbConnectionState = "connected";
      this._fbWidth = 64;
      this._fbHeight = 48;
    }
  }
  const saved = globalThis.window.VideoDecoder;
  delete globalThis.window.VideoDecoder;
  try {
    const RFB = withH264(StubRFB, null);
    const rfb = new RFB();
    const frame = { close() {} };
    rfb._display._renderQ.push({ type: "frame" });
    assert.equal(rfb.anxDrawVideo(frame, 64, 48), false, "the render queue first");
    rfb._display._renderQ.length = 0;
    assert.equal(rfb.anxDrawVideo(frame, 64, 48), true);
    assert.deepEqual(drawnImages[0], [frame, 0, 0, 64, 48, 0, 0, 64, 48]);
    assert.equal(flips, 1);
    assert.equal(rfb.anxStats.lanePictures, 1);
    assert.equal(rfb.anxDrawVideo(frame, 128, 96), true, "another size: dropped, not drawn");
    assert.equal(drawnImages.length, 1);
  } finally {
    if (saved) globalThis.window.VideoDecoder = saved;
  }
});

test("drawn pictures go back as {\"t\":\"drawn\"} with how long after arrival they reached the screen", async () => {
  FakeDecoder.made = [];
  const video = await load("local/desktop-video.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  let clock = 0;
  const frames = [];
  const reports = [];
  const lane = new video.LaneVideo({
    api: { Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk },
    draw: () => true, size: () => [64, 48], raf: (run) => frames.push(run), now: () => clock,
    report: (m) => reports.push(m),
  });
  const animate = () => frames.splice(0).forEach((f) => f());
  lane.receive(message(5, { key: true }));
  clock += 7;
  FakeDecoder.made.at(-1).emitAll();
  await flush();
  clock += 5;
  animate();  // drawn 12 ms after it arrived: the first report waits for DRAWN_MS
  assert.deepEqual(reports, []);
  clock += video.DRAWN_MS;
  lane.receive(message(6));
  FakeDecoder.made.at(-1).emitAll();
  await flush();
  clock += 3;
  animate();
  assert.deepEqual(reports, [{ t: "drawn", f: [[5, 12], [6, 3]] }]);
  // skipped pictures (replaced in the slot before drawing) are not reported
  clock += 1;
  lane.receive(message(7));
  lane.receive(message(8));
  FakeDecoder.made.at(-1).emitAll();
  await flush();
  clock += video.DRAWN_MS;
  animate();
  assert.deepEqual(reports.at(-1), { t: "drawn", f: [[8, video.DRAWN_MS]] });
  // at most DRAWN_MAX in one report
  assert.ok(video.DRAWN_MAX >= 60 && video.DRAWN_MAX <= 200);
});

test("openLaneVideo sends the drawn report as text on the socket", async () => {
  const { openLaneVideo } = await load("local/desktop-video.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  class FakeSocket {
    static last = null;
    constructor() { this.sent = []; this.readyState = 1; FakeSocket.last = this; }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; }
  }
  const handle = openLaneVideo("ws://x", {
    api: { Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk }, draw: () => true,
  }, { WebSocket: FakeSocket });
  handle.video.report({ t: "drawn", f: [[1, 2]] });
  assert.deepEqual(FakeSocket.last.sent, [JSON.stringify({ t: "drawn", f: [[1, 2]] })]);
  handle.close();
});
