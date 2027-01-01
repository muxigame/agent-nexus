"use strict";
// The 远程桌面 viewer's H.264 decoder (agent_nexus/static/local/desktop-h264.js): a picture the browser's
// decoder fails on or never returns must not stop noVNC's render queue, and the viewer must ask for a key
// frame, move to software decoding, and give up in the end.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
globalThis.window = globalThis.window || { console };  // noVNC's logging reads window.console
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

const KEY = Uint8Array.from([0, 0, 0, 1, 0x67, 0x42, 0x00, 0x1f, 0, 0, 0, 1, 0x68, 0xce, 0, 0, 0, 1, 0x65, 0x88, 0x84]);
const DELTA = Uint8Array.from([0, 0, 0, 1, 0x41, 0x9a, 0x02]);

class FakeDecoder {
  static made = [];
  constructor({ output, error }) { this.output = output; this.error = error; this.state = "unconfigured"; this.chunks = []; FakeDecoder.made.push(this); }
  configure(config) { this.config = config; this.state = "configured"; }
  decode(chunk) { this.chunks.push(chunk); }
  close() { this.state = "closed"; }
  emit(timestamp) { this.output({ timestamp, close() { this.closed = true; } }); }
  crash() { this.state = "closed"; this.error(new Error("decode failed")); }
}
class Chunk { constructor(init) { Object.assign(this, init); } }

/** a socket that holds one H.264 rect (as noVNC's Websock would) */
function sock(payload, flags = 0) {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(payload.length, 0);
  head.writeUInt32BE(flags, 4);
  const data = Uint8Array.from([...head, ...payload]);
  let at = 0;
  return {
    rQwait: (_what, n) => data.length - at < n,
    rQshift32: () => { const v = Buffer.from(data.subarray(at, at + 4)).readUInt32BE(0); at += 4; return v; },
    rQshiftBytes: (n) => { const v = data.subarray(at, at + n); at += n; return v; },
  };
}

async function setup() {
  FakeDecoder.made = [];
  const { SteadyH264Decoder, SOFTWARE_AFTER, GIVE_UP_AFTER, STALL_MS } = await load("local/desktop-h264.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  let clock = 0;
  const events = { keyFrames: 0, software: 0, giveUp: 0 };
  const decoder = new SteadyH264Decoder({ Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk }, {
    keyFrame: () => events.keyFrames++, software: () => events.software++, giveUp: () => events.giveUp++,
  }, () => clock);
  const drawn = [];
  const display = { videoFrame: (x, y, w, h, picture) => drawn.push(picture) };
  const rect = (payload, flags = 0) => decoder.decodeRect(0, 0, 64, 48, sock(payload, flags), display);
  return { decoder, drawn, rect, events, tick: (ms) => { clock += ms; }, SOFTWARE_AFTER, GIVE_UP_AFTER, STALL_MS };
}

test("bounded optional cadence separates a decoder watchdog from an unqualified output gap", async () => {
  const { decoder, rect, events, tick, STALL_MS } = await setup();
  rect(KEY, 1);
  const first = FakeDecoder.made.at(-1);
  first.emit(first.chunks.at(-1).timestamp);
  assert.deepEqual(decoder.takeCadence(), {
    outGapMs: 0, residenceMs: 0, decodeTimeouts: 0, firstBlocked: 0, keyRequests: 0,
  });
  tick(200);
  assert.equal(decoder.takeCadence(), null);
  rect(DELTA);
  tick(STALL_MS + 1);
  decoder.watch();
  const stalled = decoder.takeCadence();
  assert.equal(stalled.decodeTimeouts, 1);
  assert.equal(stalled.keyRequests, events.keyFrames);
  assert.equal(stalled.outGapMs, 0, "there is no output mark before recovery");
  rect(KEY, 1);
  const fresh = FakeDecoder.made.at(-1);
  tick(10);
  fresh.emit(fresh.chunks.at(-1).timestamp);
  tick(1000);
  const recovered = decoder.takeCadence();
  assert.equal(recovered.outGapMs, 200 + STALL_MS + 1 + 10);
  assert.equal(recovered.residenceMs, 10);
  assert.equal(recovered.decodeTimeouts, 0, "already reported once");
  rect(KEY, 2);  // new full decoder generation
  tick(2000);
  const reset = FakeDecoder.made.at(-1);
  reset.emit(reset.chunks.at(-1).timestamp);
  assert.equal(decoder.takeCadence().outGapMs, 0, "no interval across a full generation reset");
});

test("pictures come out in order and the last one of an update is kept", async () => {
  const { drawn, rect } = await setup();
  assert.equal(rect(KEY, 1), true);
  assert.equal(rect(DELTA), true);
  const live = FakeDecoder.made.at(-1);
  assert.equal(live.chunks.length, 2);
  assert.equal(live.chunks[0].type, "key");
  live.emit(live.chunks[1].timestamp);  // the first one was dropped by the decoder
  assert.ok(drawn[0].ready && drawn[1].ready, "a dropped picture is settled, not left pending");
  assert.equal(drawn[1].frame.timestamp, live.chunks[1].timestamp);
  assert.equal(typeof drawn[0].frame.close, "function");
});

test("a decoder error settles what it owes, asks for a key frame and waits for one", async () => {
  const { drawn, rect, events, tick } = await setup();
  rect(KEY, 1);
  FakeDecoder.made.at(-1).crash();
  assert.ok(drawn[0].ready, "the render queue is not stuck on the failed picture");
  assert.equal(events.keyFrames, 1);
  tick(1500);
  rect(DELTA);  // no decoder: a delta cannot start one
  assert.equal(drawn.length, 1);
  assert.equal(events.keyFrames, 2);
  rect(KEY, 1);  // the key frame the server sent
  assert.equal(FakeDecoder.made.at(-1).state, "configured");
  assert.equal(drawn.length, 2);
});

test("repeated failures move to software, then give up", async () => {
  const { decoder, rect, events, tick, SOFTWARE_AFTER, GIVE_UP_AFTER } = await setup();
  for (let i = 0; i < SOFTWARE_AFTER; i++) { rect(KEY, 1); FakeDecoder.made.at(-1).crash(); tick(100); }
  assert.equal(events.software, 1);
  assert.equal(decoder.software, true);
  rect(KEY, 1);
  assert.equal(FakeDecoder.made.at(-1).config.hardwareAcceleration, "prefer-software");
  FakeDecoder.made.at(-1).crash();
  for (let i = 1; i < GIVE_UP_AFTER; i++) { rect(KEY, 1); FakeDecoder.made.at(-1).crash(); tick(100); }
  assert.equal(events.giveUp, 1);
});

test("a decoder that holds pictures too long counts as failed", async () => {
  const { decoder, drawn, rect, events, tick, STALL_MS } = await setup();
  rect(KEY, 1);
  tick(STALL_MS - 100);
  decoder.watch();
  assert.equal(drawn[0].ready, false);
  tick(200);
  decoder.watch();
  assert.equal(drawn[0].ready, true);
  assert.equal(events.keyFrames, 1);
  assert.equal(FakeDecoder.made.at(-1).state, "closed");
});

test("a corrupt payload does not throw into noVNC", async () => {
  const { decoder, rect, events } = await setup();
  assert.equal(rect(Uint8Array.from([1, 2, 3, 4, 5])), true);
  assert.equal(events.keyFrames, 1);
  assert.equal(decoder.failures.length, 1, "one bad payload is one failure");
  assert.equal(events.software, 0);
});

test("bit rates read as Mbps or kbps", async () => {
  const { bitrateLabel } = await load("local/desktop-protocol.js");
  assert.deepEqual([0, 860_000, 2_400_000, 12_000_000].map(bitrateLabel), ["0 kbps", "860 kbps", "2.4 Mbps", "12 Mbps"]);
});

// -- desktop/3: the 帧率 setting, heartbeats, the pointer rate, 静止, and a host's refusal codes
// (agent_nexus/static/local/desktop-protocol.js; the host side is vnc.py, docs/design.md §22)

const fs = require("node:fs");
const PY = path.join(__dirname, "../agent_nexus");

test("the pseudo-encodings are the host's (vnc.ANX_FPS_BASE, ANX_FPS_MAX, ANX_KEEPALIVE)", async () => {
  const p = await load("local/desktop-protocol.js");
  const vnc = fs.readFileSync(path.join(PY, "vnc.py"), "utf8");
  const base = Number.parseInt(vnc.match(/^ANX_FPS_BASE = -0x([0-9A-Fa-f]+)$/m)[1], 16);
  assert.equal(p.ANX_FPS_BASE, -base);
  assert.equal(p.ANX_FPS_MAX, Number(vnc.match(/^ANX_FPS_MAX = (\d+)$/m)[1]));
  assert.match(vnc, /^ANX_KEEPALIVE = ANX_FPS_BASE \+ 1$/m);
  assert.equal(p.ANX_KEEPALIVE, p.ANX_FPS_BASE + 1);
  // the host parses ANX_FPS_BASE - n for n in 0..ANX_FPS_MAX: the keep-alive is outside that range
  assert.ok(p.ANX_KEEPALIVE > p.ANX_FPS_BASE);
  assert.deepEqual(Object.entries(p.ANX_CODECS).map(([codec, number]) => [number - p.ANX_FPS_BASE, codec]),
    [...vnc.match(/^ANX_CODECS = \{(.+)\}$/m)[1].matchAll(/ANX_FPS_BASE \+ (\d): "(\w+)"/g)].map(([, n, codec]) => [Number(n), codec]));
  // what of noVNC the viewer's subclass replaces
  const rfb = fs.readFileSync(path.join(STATIC, "vendor/novnc/core/rfb.js"), "utf8");
  assert.match(rfb, /\n {4}_handleMouse\(ev\) \{/, "noVNC renamed _handleMouse: update desktop-rfb.js's override");
  assert.match(rfb, /\n {4}_handleMouseMove\(x, y\) \{/, "noVNC renamed _handleMouseMove: update desktop-rfb.js's override");
  assert.match(fs.readFileSync(path.join(STATIC, "vendor/novnc/core/util/events.js"), "utf8"), /document\.captureElement = target;/);
  assert.match(rfb, /\n {4}_handleDelayedMouseMove\(\) \{/);
  assert.match(rfb, /\n {4}_socketClose\(e\) \{/);
});

test("帧率: 90 and above only from a desktop/3 host; an older host is sent nothing", async () => {
  const { fpsChoices, effectiveFps, fpsEncodings, ANX_FPS_BASE, ANX_KEEPALIVE } = await load("local/desktop-protocol.js");
  const fresh = { desktop_fps: true };
  const old = { desktop_auto: true };
  assert.deepEqual(fpsChoices(fresh), [0, 15, 30, 60, 90, 120, 144]);
  assert.deepEqual(fpsChoices(old), [0, 15, 30, 60]);
  assert.deepEqual(fpsChoices(null), [0, 15, 30, 60]);
  assert.equal(effectiveFps(144, old), 60);
  assert.equal(effectiveFps(144, fresh), 144);
  assert.equal(effectiveFps("x", fresh), 0);
  assert.equal(effectiveFps(999, fresh), 240);
  assert.deepEqual(fpsEncodings(120, old), []);
  assert.deepEqual(fpsEncodings(30, null), [], "not known yet: sent once the device list says");
  assert.deepEqual(fpsEncodings(0, fresh), [ANX_KEEPALIVE], "自动 sends no rate, only the heartbeat opt-in");
  assert.deepEqual(fpsEncodings(144, fresh), [ANX_FPS_BASE - 144, ANX_KEEPALIVE]);
  assert.deepEqual(fpsEncodings(30, fresh), [ANX_FPS_BASE - 30, ANX_KEEPALIVE]);
});

test("帧率 says 主机上限 N fps when the host's monitor is slower than asked", async () => {
  const { fpsTitle, hostLimit } = await load("local/desktop-protocol.js");
  const at60 = { desktop_fps: true, desktop_hz: 60 };
  const at144 = { desktop_fps: true, desktop_hz: 144 };
  assert.equal(hostLimit(at60), 60);
  assert.equal(hostLimit({ desktop_fps: true }), 0, "an older host does not say");
  assert.equal(hostLimit({ desktop_hz: "60" }), 60);
  assert.equal(hostLimit({ desktop_hz: 1 }), 0);
  assert.match(fpsTitle(120, at60), /主机上限 60 fps/);
  assert.doesNotMatch(fpsTitle(120, at144), /主机上限/);
  assert.doesNotMatch(fpsTitle(60, at60), /主机上限/);
  assert.match(fpsTitle(0, at60), /主机上限 60 fps/);
  assert.match(fpsTitle(0, { desktop_fps: true }), /^自动：按网速在 15–60 fps/);
  assert.match(fpsTitle(120, { desktop_auto: true }), /较旧/);
  assert.equal(fpsTitle(30, at60), "最高 30 fps");
});

test("a refusal's close reason becomes Chinese guidance; every host code has words", async () => {
  const { parseCloseReason, refusalInfo, REFUSALS } = await load("local/desktop-protocol.js");
  assert.deepEqual(parseCloseReason("code:mac_screen_permission macOS 未授予"), { code: "mac_screen_permission", text: "macOS 未授予" });
  assert.deepEqual(parseCloseReason("code:no_display"), { code: "no_display", text: "" });
  assert.deepEqual(parseCloseReason("这台设备不能共享桌面：没有人登录"), { code: "", text: "这台设备不能共享桌面：没有人登录" });
  assert.deepEqual(parseCloseReason(""), { code: "", text: "" });

  const mac = refusalInfo("code:mac_screen_permission macOS 未授予屏幕录制权限");
  assert.equal(mac.grantable, true);
  assert.match(mac.title, /屏幕/);
  assert.ok(mac.steps.some((s) => s.includes("隐私与安全性") && s.includes("屏幕录制")));
  assert.ok(mac.notes.some((s) => s.includes("「−」") && s.includes("「+」")), "unsigned builds: remove and add back");
  const ax = refusalInfo("code:mac_accessibility_permission");
  assert.equal(ax.grantable, true);
  assert.ok(ax.steps.some((s) => s.includes("辅助功能")));
  const old = refusalInfo("这台设备不能共享桌面：会话助手没有响应");
  assert.equal(old.code, "");
  assert.equal(old.hint, "这台设备不能共享桌面：会话助手没有响应");
  assert.equal(refusalInfo("code:something_new 原文").hint, "原文");

  // every code the host sends (vnc.available, DesktopService, session_helper) is worded here, and the
  // grantable ones are vnc.GRANTABLE
  const sources = ["vnc.py", "session_helper.py", "desktop_process.py"].map((f) => fs.readFileSync(path.join(PY, f), "utf8")).join("\n");
  for (const code of Object.keys(REFUSALS)) {
    if (code.startsWith("mac_")) continue;  // sent by vnc_mac (Track A)
    assert.ok(sources.includes(`"${code}"`), `${code} is not a host code any more`);
  }
  for (const code of ["missing_dependency", "no_display", "no_desktop", "no_desktop_user", "no_session_helper", "session_helper_timeout",
    "session_disconnected"]) {
    assert.ok(REFUSALS[code], code);
  }
  const grantable = [...sources.match(/^GRANTABLE = frozenset\(\{([^}]*)\}\)/m)[1].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]).sort();
  assert.deepEqual(Object.keys(REFUSALS).filter((c) => REFUSALS[c].grantable).sort(), grantable);
});

// The page's noVNC subclass (local/desktop-rfb.js) over a stub of noVNC's RFB: what it actually sends.
class StubRFB {
  static messages = { sent: [], clientEncodings(sock, encodings) { this.sent.push([...encodings]); } };
  constructor() { this._decoders = {}; this._rfbConnectionState = "connecting"; this._mouseLastMoveTime = 0;
    this._mouseMoveTimer = null; this._mouseButtonMask = 0; this.moves = []; this.closed = null; }
  _sendEncodings() { StubRFB.messages.clientEncodings(this._sock, [1, 7, -223]); }  // CopyRect, Tight, DesktopSize
  _sendMouse(x, y) { this.moves.push([x, y, Date.now()]); }
  _handleDelayedMouseMove() { this._mouseMoveTimer = null; this._sendMouse(this._mousePos.x, this._mousePos.y);
    this._mouseLastMoveTime = Date.now(); }
  _handleMouse(event) { event.stopPropagation(); this._handleMouseMove(event.clientX, event.clientY); }
  _socketClose(event) { this.closed = event; }
  disconnect() {}
}

async function stubSession() {
  const { withH264, ENCODING_H264 } = await load("local/desktop-rfb.js");
  StubRFB.messages.sent = [];
  const RFB = withH264(StubRFB, class {});
  return { rfb: new RFB(), sent: StubRFB.messages.sent, ENCODING_H264 };
}

test("the viewer offers H.264 and the 帧率 encodings once, and resends them live only when connected", async () => {
  const { ANX_FPS_BASE, ANX_KEEPALIVE } = await load("local/desktop-protocol.js");
  const { ANX_EXT } = await load("local/desktop-ext.js");
  const { rfb, sent, ENCODING_H264 } = await stubSession();
  const fresh = { desktop_fps: true };
  rfb.anxH264 = true;
  rfb.anxSetFps(120, fresh);
  assert.equal(sent.length, 0, "connecting: noVNC sends SetEncodings itself on connect");
  rfb._sendEncodings();
  assert.deepEqual(sent.pop(), [1, ENCODING_H264, 7, -223, ANX_FPS_BASE - 120, ANX_KEEPALIVE, ANX_EXT]);
  rfb._rfbConnectionState = "connected";
  rfb.anxSetFps(120, fresh);
  assert.equal(sent.length, 0, "the same 帧率: nothing to resend");
  rfb.anxSetFps(30, fresh);
  assert.deepEqual(sent.pop(), [1, ENCODING_H264, 7, -223, ANX_FPS_BASE - 30, ANX_KEEPALIVE, ANX_EXT], "live, no reconnect");
  rfb.anxSetFps(144, { desktop_auto: true });  // an older host: no pseudo-encodings at all
  assert.deepEqual(sent.pop(), [1, ENCODING_H264, 7, -223, ANX_EXT]);
  rfb.anxH264 = false;
  rfb._sendEncodings();
  assert.deepEqual(sent.pop(), [1, 7, -223, ANX_EXT], "H.264 off (JPEG after a decoder that gave up)");
  rfb.anxExt = false;
  rfb._sendEncodings();
  assert.deepEqual(sent.pop(), [1, 7, -223], "the extension not offered: no ANX_EXT");
  assert.equal(StubRFB.messages.clientEncodings.name, "clientEncodings", "noVNC's function is put back");
});

test("the better codecs are asked for with the first message, in order, and again when that changes", async () => {
  const { ANX_CODECS, ANX_VIDEO } = await load("local/desktop-protocol.js");
  const { ANX_EXT } = await load("local/desktop-ext.js");
  const { rfb, sent, ENCODING_H264 } = await stubSession();
  rfb.anxH264 = true;
  rfb.anxDecoder = {};
  rfb.anxSetCodecs(["av1", "hevc"]);
  assert.equal(sent.length, 0);
  rfb._sendEncodings();
  assert.deepEqual(sent.pop(), [1, ENCODING_H264, 7, -223, ANX_EXT, ANX_VIDEO, ANX_CODECS.av1, ANX_CODECS.hevc]);
  rfb._rfbConnectionState = "connected";
  rfb.anxSetCodecs(["av1", "hevc"]);
  assert.equal(sent.length, 0);
  rfb.anxSetCodecs(["hevc", "av1"]);
  assert.deepEqual(sent.pop().slice(-2), [ANX_CODECS.hevc, ANX_CODECS.av1]);
  rfb.anxSetCodecs([]);
  assert.deepEqual(sent.pop().slice(-1), [ANX_VIDEO]);
});

test("a mouse's moves go out as it reports them, a quick one's last after the wait", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1000 });
  const { rfb } = await stubSession();
  for (let n = 1; n <= 4; n++) {  // 125 a second: each at once
    rfb._handleMouseMove(n, n);
    t.mock.timers.tick(8);
  }
  assert.deepEqual(rfb.moves.splice(0), [[1, 1, 1000], [2, 2, 1008], [3, 3, 1016], [4, 4, 1024]]);
  for (let n = 10; n < 20; n++) {  // 1000 a second: every fifth
    rfb._handleMouseMove(n, n);
    t.mock.timers.tick(1);
  }
  t.mock.timers.tick(5);
  assert.deepEqual(rfb.moves, [[10, 10, 1032], [14, 14, 1037], [19, 19, 1042]]);
});

test("pointerrawupdate moves the pointer at once; the frame's mousemove only repeats it; a pen keeps mousemove", async () => {
  const before = { window: global.window, document: global.document };
  const listeners = new Map();
  global.window = { addEventListener: (type, run) => listeners.set(type, run),
    removeEventListener: (type, run) => { if (listeners.get(type) === run) listeners.delete(type); } };
  global.document = { captureElement: null };
  try {
    const { rfb } = await stubSession();
    rfb._canvas = {};
    let stopped = 0;
    const move = (x) => rfb._handleMouse({ type: "mousemove", clientX: x, clientY: 0, stopPropagation() { stopped++; }, preventDefault() {} });
    const raw = (x, target = rfb._canvas, pointerType = "mouse") => listeners.get("pointerrawupdate")({ pointerType, target, clientX: x, clientY: 0.9, buttons: 0 });
    const sent = () => { rfb._mouseLastMoveTime = 0; return rfb.moves.splice(0).map(([x, y]) => [x, y]); };
    move(1);
    assert.deepEqual(sent(), [[1, 0]], "a browser without pointerrawupdate");
    raw(5.7);
    assert.deepEqual(sent(), [[5, 0]], "whole pixels, as mousedown has them");
    move(5);
    assert.deepEqual(sent(), []);
    assert.equal(stopped, 2, "noVNC keeps its events to itself, this one too");
    raw(6, {});
    assert.deepEqual(sent(), [], "over the page's own controls");
    document.captureElement = rfb._canvas;
    raw(7, {});
    assert.deepEqual(sent(), [[7, 0]], "a button pressed on the picture is held: anywhere");
    raw(8, rfb._canvas, "pen");
    move(8);
    assert.deepEqual(sent(), [[8, 0]], "a pen: once, by mousemove");
    rfb._socketClose({});
    assert.equal(listeners.size, 0);
  } finally { Object.assign(global, before); }
});

test("a host's refusal stops the reconnects; the local core's 4404s and plain text keep them going", async () => {
  const { closeOutcome, CLOSE_REFUSED } = await load("local/desktop-protocol.js");
  const { rfb } = await stubSession();
  rfb._socketClose({ code: CLOSE_REFUSED, reason: "code:mac_screen_permission macOS 未授予屏幕录制权限" });
  assert.deepEqual(rfb.anxClose, { code: CLOSE_REFUSED, reason: "code:mac_screen_permission macOS 未授予屏幕录制权限" });
  assert.equal(rfb.closed.code, CLOSE_REFUSED, "noVNC still sees the close");

  const refused = closeOutcome(rfb.anxClose, 2);
  assert.equal(refused.kind, "refused");
  assert.equal(refused.info.grantable, true);
  // the local core's tunnel / gateway failures (web.py remote_desktop_socket), with a code or an older
  // core's plain text: a reconnect keeps going, the first try says so neutrally -- never 拒绝
  for (const reason of ["code:p2p_failed 无法直连：没有可用的中转设备", "code:timeout 设备没有及时回应，请稍后再试",
    "code:gateway_unreachable 无法连接网关", "code:routing the gateway is not connected", "无法直连：没有可用的中转设备"]) {
    const text = reason.replace(/^code:\S+ /, "");
    assert.deepEqual(closeOutcome({ code: CLOSE_REFUSED, reason }, 1), { kind: "retry", hint: text }, reason);
    const first = closeOutcome({ code: CLOSE_REFUSED, reason }, 0);
    assert.equal(first.kind, "failed");
    assert.doesNotMatch(first.title, /拒绝/);
    assert.equal(first.hint, text);
  }
  // a host code that passes (the session helper was slow): guidance on the first try, backoff on a reconnect
  assert.equal(closeOutcome({ code: CLOSE_REFUSED, reason: "code:session_helper_timeout" }, 0).kind, "refused");
  assert.equal(closeOutcome({ code: CLOSE_REFUSED, reason: "code:session_helper_timeout" }, 1).kind, "retry");
  // the link to the gateway is away: the page waits for it, however often it asked
  for (const attempts of [0, 9]) {
    assert.deepEqual(closeOutcome({ code: CLOSE_REFUSED, reason: "code:hub_reconnecting 网关正在更新" }, attempts),
      { kind: "gateway", hint: "网关正在更新" });
  }
  // not a 4404 with words: the page's usual clean-close / reconnect
  assert.equal(closeOutcome({ code: CLOSE_REFUSED, reason: "" }, 0), null);
  assert.equal(closeOutcome({ code: 1006, reason: "" }, 3), null);
  assert.equal(closeOutcome(null, 0), null);
  const page = fs.readFileSync(path.join(STATIC, "local/desktop.js"), "utf8");
  assert.match(page, /const outcome = closeOutcome\(session\.anxClose, attempts\);/);
  assert.match(page, /prefs = \{ quality: DEFAULT_QUALITY, fps: 0, fit: true, \.\.\.loadPrefs\(deviceId\) \}/);
});

test("the close reason the host builds parses back (remote.desktop_close_reason)", async () => {
  const { parseCloseReason } = await load("local/desktop-protocol.js");
  const remote = fs.readFileSync(path.join(PY, "remote.py"), "utf8");
  assert.match(remote, /text = \(f"code:\{code\} " if code else ""\) \+ str\(error or ""\)/);
  // a reason cut at 123 bytes in the middle of the text still has its code
  assert.equal(parseCloseReason("code:mac_screen_permission 这台设备不能共享桌面：macOS 未授予屏幕录").code, "mac_screen_permission");
});

test("a Mac's missing permissions (desktop_mac_permissions) read as tags and the 本机 grant button", async () => {
  const { macPermissionGaps, macPermissionText, REFUSALS } = await load("local/desktop-protocol.js");
  assert.deepEqual(macPermissionGaps({}), []);
  assert.deepEqual(macPermissionGaps({ desktop_mac_permissions: { screen: true, accessibility: null } }), [], "unknown is not missing");
  const both = macPermissionGaps({ desktop_mac_permissions: { screen: false, accessibility: false } });
  assert.deepEqual(both.map((g) => g.kind), ["screen", "accessibility"]);
  for (const gap of both) assert.ok(REFUSALS[gap.code]?.grantable, gap.code);
  // the actions are the ones POST /api/desktop/permissions takes (web.py)
  const web = fs.readFileSync(path.join(PY, "web.py"), "utf8");
  for (const action of ["request", ...both.map((g) => g.action)]) assert.ok(web.includes(`"${action}"`), action);
  assert.match(macPermissionText(both), /屏幕录制、辅助功能.*看不到画面/);
  assert.match(macPermissionText(both.slice(1)), /只能查看/);
  const devices = fs.readFileSync(path.join(STATIC, "local/devices.js"), "utf8");
  assert.match(devices, /fetchJSON\("\/api\/desktop\/permissions", \{ method: "POST", body: \{ action \} \}\)/);
  assert.match(devices, /macGrant\(me\)/, "the grant button is on the 本机 card only");
  assert.match(devices, /fetchJSON\("\/api\/desktop\/permissions", \{ quiet: true, signal \}\)/, "the independently loaded permission can follow newer local state");
  assert.match(devices, /gaps\.map\(\(gap\) => el\("button"/, "one 打开设置 per missing pane");
});

test("the decoder's window: queue length, longest gap while moving, dropped pictures", async () => {
  const { decoder, rect, tick } = await setup();
  rect(KEY, 1);
  rect(DELTA);
  rect(DELTA);
  const live = FakeDecoder.made.at(-1);
  assert.equal(decoder.queueLength(), 3);
  tick(16);
  live.emit(live.chunks[0].timestamp);
  tick(120);
  live.emit(live.chunks[2].timestamp);  // the second never came out: dropped
  let window = decoder.takeWindow();
  assert.deepEqual(window, { queue: 0, queueMax: 3, gapMax: 120, dropped: 1, outputP95: 136 });
  tick(5000);  // a still screen: no gap counted
  rect(DELTA);
  live.emit(live.chunks[3].timestamp);
  window = decoder.takeWindow();
  assert.deepEqual(window, { queue: 0, queueMax: 1, gapMax: 0, dropped: 1, outputP95: 0 });
});

test("linkStuck: only a desktop/3 host silent for STUCK_MS in a visible tab", async () => {
  const { linkStuck, STUCK_MS } = await load("local/desktop-protocol.js");
  assert.equal(linkStuck({ silentMs: STUCK_MS, heartbeats: true }), true);
  assert.equal(linkStuck({ silentMs: STUCK_MS - 1, heartbeats: true }), false);
  assert.equal(linkStuck({ silentMs: 60_000, heartbeats: false }), false, "an older host is silent while still");
  assert.equal(linkStuck({ silentMs: 60_000, heartbeats: true, visible: false }), false, "not in a hidden tab");
});

test("a wedged session is dropped through the back-off; the host beats on while its capture fails", () => {
  const page = fs.readFileSync(path.join(STATIC, "local/desktop.js"), "utf8");
  const stuck = page.slice(page.indexOf("function drop()"), page.indexOf("function stop()"));
  assert.match(stuck, /rfb = null;[\s\S]*old\?\.disconnect\(\)[\s\S]*scheduleRetry\(/, "detached first, then RECONNECT_DELAYS");
  assert.doesNotMatch(page.slice(page.indexOf("linkStuck({"), page.indexOf("function dropStuck()")), /\bconnect\(\)/,
    "no immediate connect() every STUCK_MS (it never gave up)");
  const vnc = fs.readFileSync(path.join(__dirname, "../agent_nexus/vnc.py"), "utf8");
  const recapture = vnc.slice(vnc.indexOf("async def _recapture"), vnc.indexOf("def _cursor_query"));
  assert.match(recapture, /await self\._heartbeat\(\)/, "lock screen / UAC: still heard, not taken for wedged");
});

test("a disconnected Windows session (RDP closed): guidance first, then reconnects by itself until it is back", async () => {
  const { closeOutcome, CLOSE_REFUSED, REFUSALS } = await load("local/desktop-protocol.js");
  assert.ok(REFUSALS.session_disconnected.transient);
  const reason = "code:session_disconnected 这台设备不能共享桌面：the Windows desktop session is disconnected";
  const first = closeOutcome({ code: CLOSE_REFUSED, reason }, 0);
  assert.equal(first.kind, "refused");
  assert.match(first.info.title, /远程桌面/);
  assert.deepEqual(closeOutcome({ code: CLOSE_REFUSED, reason }, 3), { kind: "retry", hint: REFUSALS.session_disconnected.title });
});

test("RFB flush blocked by a decoder waiting for more data: unblock once and restart from a new IDR", async () => {
  const { BLOCKED_FIRST_MS } = await load("local/desktop-h264.js");
  const { decoder, rect, events, drawn, tick, STALL_MS } = await setup();
  rect(KEY, 1);
  const first = FakeDecoder.made.at(-1);
  first.decodeQueueSize = 0;
  tick(BLOCKED_FIRST_MS - 1);
  decoder.watch(true);
  tick(1);
  decoder.watch(false);
  assert.equal(events.software, 0, "a static screen or lane is not a blocked RFB update");
  first.decodeQueueSize = 1;
  decoder.watch(true);
  assert.equal(events.software, 0, "the decoder has not accepted the chunk yet");
  first.decodeQueueSize = 0;
  decoder.watch(true);
  assert.ok(drawn[0].ready && drawn[0].blank && first.state === "closed");
  assert.equal(events.keyFrames, 1);
  assert.equal(events.software, 1);
  assert.equal(decoder.fallbackReason, "首帧阻塞");
  first.emit(first.chunks[0].timestamp);
  assert.equal(decoder.decoded, 0, "late output from the abandoned decoder cannot become the first picture");
  rect(DELTA);
  assert.equal(FakeDecoder.made.length, 1, "never restart on an old delta");
  rect(KEY, 1);
  const next = FakeDecoder.made.at(-1);
  assert.equal(next.config.hardwareAcceleration, "prefer-software");
  next.decodeQueueSize = 0;
  tick(BLOCKED_FIRST_MS);
  decoder.watch(true);
  assert.equal(next.state, "configured", "do not loop trying to switch modes");
  tick(STALL_MS);
  decoder.watch(true);
  assert.equal(next.state, "closed", "the normal watchdog remains in force");
  assert.equal(events.software, 1);
});

test("ordinary in-flight decoding and the independent lane retain the normal stall limit", async () => {
  const { BLOCKED_FIRST_MS } = await load("local/desktop-h264.js");
  for (const inline of [true, false]) {
    const { decoder, rect, events, tick, STALL_MS } = await setup();
    rect(KEY, 1);
    const current = FakeDecoder.made.at(-1);
    current.decodeQueueSize = 0;
    if (inline) { current.emit(current.chunks[0].timestamp); rect(DELTA); }
    tick(BLOCKED_FIRST_MS + 1);
    decoder.watch(inline);
    assert.equal(current.state, "configured");
    tick(STALL_MS - BLOCKED_FIRST_MS);
    decoder.watch(inline);
    assert.equal(current.state, "closed");
    assert.equal(events.software, 0);
    assert.equal(events.keyFrames, 1);
  }
});

test("bad Annex B is not a GPU failure; repeated corrupt streams still have a JPEG exit", async () => {
  const { decoder, rect, events, GIVE_UP_AFTER } = await setup();
  for (let i = 0; i < GIVE_UP_AFTER; ++i) rect(Uint8Array.from([1, 2, 3, 4, 5]));
  assert.equal(decoder.software, false);
  assert.equal(events.keyFrames, 1);
  assert.equal(events.software, 0);
  assert.equal(events.giveUp, 1);
});

test("控制中心's details: names and values only, the decoder of the source that draws", async () => {
  const { displayDecoder, connectionFacts, SILENT_MS, STUCK_MS } = await load("local/desktop-protocol.js");
  const { decoder } = await setup();
  const lane = { lastDrawn: null, decoder: { software: true } };
  const base = { relayed: false, tunnel: null, rtt: null, screen: { width: 1920, height: 1080 }, h264: true, hardware: true, fps: null, bits: null };
  const facts = (over) => Object.fromEntries(connectionFacts({ ...base, decoder: displayDecoder(decoder, lane), window: null, lane: false, ...over }));
  assert.deepEqual(facts(), { 状态: "已连接", 线路: "直连", 延迟: "—", 屏幕: "1920×1080", 编码: "H.264", 帧率: "—", 码率: "—",
    解码方式: "硬件解码", 视频通道: "RFB", 解码延迟: "—", 解码队列: "—", 最长间隔: "—", 丢帧: "—" }, "nothing measured yet");
  for (let n = 1; n <= 20; n++) decoder.residence(n);
  assert.deepEqual(facts({ relayed: true, tunnel: ["192.0.2.4:41000", "198.51.100.7:52000"], rtt: 57.6, fps: 58, bits: 8_200_000, lane: true,
    screen: { name: "显示器 1", width: 2560, height: 1440 }, window: { ...decoder.takeWindow(), queue: 1, queueMax: 4, gapMax: 120, dropped: 2 } }),
  { 状态: "已连接", 线路: "中转", 隧道: "192.0.2.4:41000 → 198.51.100.7:52000", 延迟: "58 ms", 屏幕: "显示器 1 2560×1440", 编码: "H.264",
    帧率: "58 fps", 码率: "8.2 Mbps", 解码方式: "硬件解码", 视频通道: "独立", 解码延迟: "19 ms", 解码队列: "1，最长 4", 最长间隔: "120 ms", 丢帧: "2" });
  assert.equal(decoder.takeWindow().outputP95, null, "do not recycle an old measurement on an idle screen");
  assert.deepEqual(decoder.feedbackWindow().dec, 0, "do not count held time as decoder service time");
  assert.equal(facts({ fps: 0 }).帧率, "静止");
  assert.equal(facts({ relayed: null }).线路, "去中心化网络");
  assert.equal(facts({ silentMs: SILENT_MS }).状态, "无响应");
  assert.ok(STUCK_MS > SILENT_MS, "无响应 shows before the session is dropped");
  lane.lastDrawn = 0;
  assert.equal(facts().解码方式, "软件解码", "the lane draws, and its decoder fell back");
  lane.lastDrawn = null;
  assert.equal(displayDecoder(decoder, lane), decoder);
  assert.equal(facts({ hardware: false }).解码方式, "软件解码", "no hardware decoder here");
  const jpeg = facts({ h264: false });
  assert.deepEqual([jpeg.编码, jpeg.解码方式, "解码队列" in jpeg], ["JPEG", "软件解码", false]);
});

test("only a real draw for the current session uncovers the viewer; JPEG keeps the polling fallback", async () => {
  const { withH264, armFirstPicture } = await load("local/desktop-rfb.js");
  class RFB {
    constructor() {
      this._decoders = {};
      this._display = { _renderQ: [], _scanRenderQ() { if (this._renderQ[0]?.frame.ready) this._renderQ.shift(); },
        drawImage() {}, flip() {} };
      this._fbWidth = 64;
      this._fbHeight = 48;
      this._rfbConnectionState = "connected";
    }
  }
  const w = globalThis.window;
  globalThis.window = { VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk };
  try {
    const Viewer = withH264(RFB, class {});
    const old = new Viewer(), next = new Viewer(), lane = new Viewer();
    const shown = [];
    let current = old;
    for (const session of [old, next, lane]) armFirstPicture(session, () => session === current, () => shown.push(session));
    const scan = (session, ready, blank) => {
      session._display._renderQ = [{ type: "frame", frame: { ready, blank } }];
      session._display._scanRenderQ();
    };
    current = next;
    scan(old, true, false);
    scan(next, false, false);
    scan(next, true, true);
    assert.equal(shown.length, 0);
    scan(next, true, false);
    scan(next, true, false);
    assert.deepEqual(shown, [next]);
    current = lane;
    assert.equal(lane.anxDrawVideo({}, 32, 48), true);
    assert.equal(shown.length, 1);
    assert.equal(lane.anxDrawVideo({}, 64, 48), true);
    assert.deepEqual(shown, [next, lane]);
    const jpeg = new Viewer();
    armFirstPicture(jpeg, () => true, () => shown.push(jpeg));
    jpeg.anxEvents.firstPicture?.();
    jpeg.anxEvents.firstPicture?.();
    assert.deepEqual(shown, [next, lane, jpeg]);
  } finally { globalThis.window = w; }
});

test("passive viewer gates keyboard, pointer and both clipboard paths, not media control", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  global.window = {};
  const events = [];
  class Base {
    constructor() {
      this._rfbConnectionState = "connected";
      this._sock = { sQpushBytes: () => events.push("extension"), flush() {} };
    }
    sendKey() { events.push("key"); }
    sendCtrlAltDel() { events.push("cad"); }
    clipboardPasteFrom() { events.push("cuttext"); }
    _sendMouse() { events.push("pointer"); }
  }
  const Viewer = withH264(Base, null);
  const passive = new Viewer(null, "", { anxPassive:true });
  assert.equal(passive.viewOnly,true);
  passive.sendKey(); passive.sendCtrlAltDel(); passive.clipboardPasteFrom(); passive._sendMouse();
  passive._handleMouseMove(1, 1);
  assert.equal(passive.anxSendExt({t:"clip"}),false);
  assert.deepEqual(events, []);
  assert.equal(passive.anxSendExt({t:"kf"}),true);
  assert.deepEqual(events, ["extension"]);
  const ordinary = new Viewer(null, "");
  ordinary.sendKey(); ordinary.sendCtrlAltDel(); ordinary.clipboardPasteFrom(); ordinary._sendMouse();
  assert.equal(ordinary.anxSendExt({t:"clip"}),true);
  assert.deepEqual(events, ["extension","key","cad","cuttext","pointer","extension"]);
});

// -- HEVC and AV1 (desktop-codecs.js)

const AV1_KEY = Uint8Array.from([0x12, 0, 0x0a, 0x0b, 0, 0, 0, 1]);
const AV1_DELTA = Uint8Array.from([0x12, 0, 0x32, 0x1a, 0x30, 0x08]);
const HEVC_KEY = Uint8Array.from([0, 0, 0, 1, 0x40, 1, 0x0c, 1, 0, 0, 0, 1, 0x42, 1, 1, 1, 0, 0, 0, 1, 0x28, 1, 0xaf]);
const HEVC_DELTA = Uint8Array.from([0, 0, 0, 1, 0x02, 1, 0xd0, 1]);

test("a picture's codec is told from its first bytes", async () => {
  const { pictureKind } = await load("local/desktop-codecs.js");
  assert.deepEqual([AV1_KEY, AV1_DELTA, HEVC_KEY, HEVC_DELTA].map((data) => pictureKind(data)),
    [{ codec: "av1", key: true }, { codec: "av1", key: false }, { codec: "hevc", key: true }, { codec: "hevc", key: false }]);
  assert.equal(pictureKind(Uint8Array.from([0, 0, 0, 1, 0x4e, 1, 3])).codec, "hevc", "NVENC's ordinary ones begin with an SEI");
  // H.264's own first units: SPS, slices, an AUD, an SEI, a PPS
  for (const start of [[0x67, 0x64], [0x27, 0x64], [0x41, 0xe0], [0x21, 0xe0], [0x61, 0xe0], [0x01, 0x9a], [0x65, 0x88], [0x09, 0xf0], [0x06, 1], [0x06, 5], [0x68, 0xce]]) {
    assert.equal(pictureKind(Uint8Array.from([0, 0, 0, 1, ...start])).codec, "h264");
    assert.equal(pictureKind(Uint8Array.from([0, 0, 1, ...start])).codec, "h264");
  }
  assert.equal(pictureKind(new Uint8Array(0)).codec, "h264");
});

test("the decoder follows the host from one codec to another, each from its key picture", async () => {
  const { decoder, rect, events } = await setup();
  rect(KEY); rect(DELTA);
  assert.equal(FakeDecoder.made.length, 1);
  rect(AV1_DELTA);
  assert.equal(events.keyFrames, 1, "no AV1 decoder can start there");
  assert.equal(FakeDecoder.made[0].state, "closed");
  rect(AV1_KEY); rect(AV1_DELTA);
  const av1 = FakeDecoder.made.at(-1);
  assert.match(av1.config.codec, /^av01\.0\.13M\.08$/);
  assert.deepEqual(av1.chunks.map((c) => c.type), ["key", "delta"]);
  assert.equal(av1.chunks[0].data.length, AV1_KEY.length, "as it came");
  assert.equal(decoder.codec, "av1");
  rect(AV1_KEY);
  assert.equal(FakeDecoder.made.at(-1), av1, "another key picture is not another decoder");
  rect(HEVC_KEY); rect(HEVC_DELTA);
  assert.match(FakeDecoder.made.at(-1).config.codec, /^hev1\./);
  rect(DELTA);
  assert.equal(FakeDecoder.made.at(-1).state, "closed", "H.264 is not fed to the HEVC decoder");
  rect(KEY); rect(DELTA);
  assert.equal(FakeDecoder.made.at(-1).config.codec, "avc1.42001f");
  assert.equal(FakeDecoder.made.at(-1).chunks.length, 2);
});

test("a better codec that keeps failing is unfit: H.264 is asked for, nothing moves to software or JPEG", async () => {
  const { SteadyH264Decoder } = await load("local/desktop-h264.js");
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  FakeDecoder.made = [];
  const unfit = [], events = { software: 0, giveUp: 0 };
  const decoder = new SteadyH264Decoder({ Parser: H264Parser, VideoDecoder: FakeDecoder, EncodedVideoChunk: Chunk },
    { unfit: (codec) => unfit.push(codec), software: () => events.software++, giveUp: () => events.giveUp++ }, () => 0);
  const rect = (payload) => decoder.decodeRect(0, 0, 64, 48, sock(payload), { videoFrame() {} });
  rect(AV1_KEY); FakeDecoder.made.at(-1).crash();
  assert.deepEqual(unfit, [], "once can be the graphics driver starting again");
  rect(AV1_KEY); FakeDecoder.made.at(-1).crash();
  assert.deepEqual(unfit, ["av1"]);
  rect(KEY);
  assert.equal(FakeDecoder.made.at(-1).config.hardwareAcceleration, "no-preference", "H.264 begins in hardware");
  assert.deepEqual(events, { software: 0, giveUp: 0 });
});

test("the codecs asked for: those decoded in hardware, best first; one chosen by hand before them", async () => {
  const { wantedCodecs } = await load("local/desktop-codecs.js");
  const ask = (decodes, want = "", unfit = []) => wantedCodecs({ want, decodes, unfit: new Set(unfit) });
  const all = { av1: "hardware", hevc: "hardware" };
  assert.deepEqual(ask(all), ["av1", "hevc"]);
  assert.deepEqual(ask(all, "hevc"), ["hevc", "av1"]);
  assert.deepEqual(ask(all, "h264"), []);
  assert.deepEqual(ask({ av1: "software", hevc: "hardware" }), ["hevc"]);
  assert.deepEqual(ask({ av1: "software", hevc: "hardware" }, "av1"), ["av1", "hevc"]);
  assert.deepEqual(ask({ av1: "hardware", hevc: "" }, "hevc"), ["av1"], "not decoded here: automatic");
  assert.deepEqual(ask(all, "av1", ["av1"]), ["hevc"]);
  assert.deepEqual(ask({}), [], "not known yet");
});

test("what this browser decodes: in hardware, in software, not at all", async () => {
  const { decoding } = await load("local/desktop-codecs.js");
  const scope = (yes, { media, chromium = true, late = 0 } = {}) => {
    let asked = 0;
    return {
      VideoDecoder: { isConfigSupported: async ({ codec, hardwareAcceleration }) => {
        assert.match(codec, /^(av01|hev1)\./);
        return { supported: asked++ >= late && yes.includes(hardwareAcceleration) };
      } },
      navigator: { ...(chromium ? { userAgentData: {} } : {}), mediaCapabilities: { decodingInfo: async () => media } },
    };
  };
  const now = async () => {};
  assert.equal(await decoding("av1", scope(["prefer-hardware", "no-preference"]), now), "hardware");
  assert.equal(await decoding("av1", scope(["no-preference"]), now), "software");
  assert.equal(await decoding("hevc", scope([]), now), "");
  assert.equal(await decoding("av1", { navigator: {} }, now), "", "no WebCodecs");
  // the Mac app's web view: no at first; "prefer-hardware" says yes to a software one too
  const webkit = (powerEfficient, late) => scope(["prefer-hardware", "no-preference"], { chromium: false, late, media: { supported: true, powerEfficient } });
  assert.equal(await decoding("av1", webkit(true, 6), now), "hardware");
  assert.equal(await decoding("av1", webkit(false, 0), now), "software");
  assert.equal(await decoding("av1", scope([], { chromium: false, media: { supported: false } }), now), "");
});

test("控制中心 names the codec of the pictures that are drawn", async () => {
  const { connectionFacts } = await load("local/desktop-protocol.js");
  const named = (codec, h264 = true) => Object.fromEntries(connectionFacts({ relayed: false, screen: { width: 1, height: 1 }, h264, decoder: { codec } })).编码;
  assert.deepEqual([named("av1"), named("hevc"), named("h264"), named(undefined), named("h264", false)], ["AV1", "HEVC", "H.264", "H.264", "JPEG"]);
});
