"use strict";
// The 远程桌面 viewer's side of the Agent Nexus RFB extension (agent_nexus/static/local/desktop-ext.js and
// the noVNC subclass in desktop-rfb.js): the type-251 framing over noVNC's own Websock, what each host
// message does, the paste classification and the short status.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const PY = path.join(__dirname, "../agent_nexus");
globalThis.window = globalThis.window || { console };
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

/** noVNC's Websock with ``bytes`` in its receive queue, and what it sends kept */
async function websock(bytes = new Uint8Array(0)) {
  const { default: Websock } = await load("vendor/novnc/core/websock.js");
  const sock = new Websock();
  sock.init();
  sock._rQ.set(bytes);
  sock._rQlen = bytes.length;
  sock.sent = [];
  sock._websocket = { readyState: "open", protocol: "binary", send: (data) => sock.sent.push(Uint8Array.from(data)) };
  Object.defineProperty(sock, "readyState", { get: () => "open" });
  return sock;
}

test("ANX_EXT and the framing are the host's (vnc.ANX_EXT, EXT_TYPE, EXT_MAX)", async () => {
  const { ANX_EXT, EXT_TYPE, EXT_MAX } = await load("local/desktop-ext.js");
  const vnc = fs.readFileSync(path.join(PY, "vnc.py"), "utf8");
  const alt = Number.parseInt(vnc.match(/^ANX_EXT_ALT = -0x([0-9A-Fa-f]+)$/m)[1], 16);
  const ext = Number(vnc.match(/^ANX_EXT = (-\d+)$/m)[1]);
  assert.ok(ANX_EXT === ext || ANX_EXT === -alt, "the host takes what the viewer offers");
  assert.equal(EXT_TYPE, Number(vnc.match(/^EXT_TYPE = (\d+)$/m)[1]));
  assert.equal(EXT_MAX, 24 * 1024 * 1024);
  assert.match(vnc, /^EXT_MAX = 24 \* 1024 \* 1024$/m);
});

test("a message round-trips: u8 251, 3 bytes padding, u32 big-endian length, UTF-8 JSON", async () => {
  const { encodeExt, readExt } = await load("local/desktop-ext.js");
  const bytes = encodeExt({ t: "clip", id: 3, kind: "text", text: "你好" });
  assert.equal(bytes[0], 251);
  assert.deepEqual([...bytes.subarray(1, 4)], [0, 0, 0]);
  const length = Buffer.from(bytes.subarray(4, 8)).readUInt32BE(0);
  assert.equal(length, bytes.length - 8);
  assert.deepEqual(JSON.parse(Buffer.from(bytes.subarray(8)).toString("utf8")), { t: "clip", id: 3, kind: "text", text: "你好" });

  const sock = await websock(bytes);
  assert.deepEqual(readExt(sock), { message: { t: "clip", id: 3, kind: "text", text: "你好" } });
  assert.equal(sock.rQlen(), 0);
});

test("an incomplete message waits without taking anything; too large is a protocol error", async () => {
  const { encodeExt, readExt, EXT_MAX } = await load("local/desktop-ext.js");
  const bytes = encodeExt({ t: "hello", v: 1, features: ["screens"] });
  for (const cut of [1, 7, 8, bytes.length - 1]) {
    const sock = await websock(bytes.subarray(0, cut));
    assert.deepEqual(readExt(sock), { wait: true }, `cut at ${cut}`);
    assert.equal(sock._rQi, 0, "nothing taken: the next read starts at the type byte");
  }
  const big = Uint8Array.from([251, 0, 0, 0, 0, 0, 0, 0]);
  new DataView(big.buffer).setUint32(4, EXT_MAX + 1);
  assert.match((readExt(await websock(big))).error, /too large/);
  assert.throws(() => encodeExt({ data: "x".repeat(EXT_MAX) }), /too large/);
  const junk = Uint8Array.from([251, 0, 0, 0, 0, 0, 0, 3, 0x7b, 0x7b, 0x7b]);
  assert.deepEqual(readExt(await websock(junk)), { message: null }, "not JSON: skipped, the stream goes on");
});

// the page's noVNC subclass over a stub RFB that has the parts _normalMsg and anxSendExt touch
class StubRFB {
  static messages = { clientEncodings() {} };
  constructor() { this._decoders = {}; this._rfbConnectionState = "connected"; this._FBU = { rects: 0 }; this.normal = 0; this.failed = null; }
  _normalMsg() { this.normal++; this._sock.rQskipBytes(1); return true; }
  _fail(message) { this.failed = message; }
  disconnect() {}
}

test("the subclass takes type 251 off the queue for anxEvents.ext and leaves the rest to noVNC", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  const { encodeExt } = await load("local/desktop-ext.js");
  const RFB = withH264(StubRFB, class {});
  const one = encodeExt({ t: "screens", screens: [], current: 0 });
  const rfb = new RFB();
  rfb._sock = await websock(Uint8Array.from([2, ...one]));  // a Bell, then an extension message
  const got = [];
  rfb.anxEvents.ext = (message) => got.push(message);
  assert.equal(rfb._normalMsg(), true);
  assert.equal(rfb.normal, 1, "the Bell is noVNC's");
  assert.equal(rfb._normalMsg(), true);
  assert.deepEqual(got, [{ t: "screens", screens: [], current: 0 }]);
  assert.equal(rfb._sock.rQlen(), 0);

  // half a message: wait for the rest (noVNC calls again with more bytes)
  rfb._sock = await websock(one.subarray(0, 10));
  assert.equal(rfb._normalMsg(), false);
  // in the middle of a FramebufferUpdate a 251 byte is picture data
  rfb._FBU.rects = 1;
  rfb._sock = await websock(one);
  rfb._normalMsg();
  assert.equal(rfb.normal, 2);
  assert.equal(got.length, 1);
});

test("anxSendExt frames a message onto the socket, only when connected and offered", async () => {
  const { withH264 } = await load("local/desktop-rfb.js");
  const { readExt } = await load("local/desktop-ext.js");
  const RFB = withH264(StubRFB, class {});
  const rfb = new RFB();
  rfb._sock = await websock();
  assert.equal(rfb.anxSendExt({ t: "screen", index: 1 }), true);
  const sent = rfb._sock.sent.at(-1);
  assert.deepEqual(readExt(await websock(sent)), { message: { t: "screen", index: 1 } });
  rfb._rfbConnectionState = "connecting";
  assert.equal(rfb.anxSendExt({ t: "screen", index: 0 }), false);
  rfb._rfbConnectionState = "connected";
  rfb.anxExt = false;
  assert.equal(rfb.anxSendExt({ t: "screen", index: 0 }), false);
});

test("hello, screens, clip answers and host copies become the page's actions", async () => {
  const { ExtState } = await load("local/desktop-ext.js");
  const ext = new ExtState(1);
  assert.deepEqual(ext.receive({ t: "hello", v: 1, features: ["screens", "clip-text", "clip-files", "nonsense"], clip_dir: "/tmp/anx-clip", host_os: "linux" }),
    [{ do: "hello" }]);
  assert.equal(ext.has("clip-text"), true);
  assert.equal(ext.has("clip-image"), false);
  assert.equal(ext.has("nonsense"), false);
  assert.equal(ext.hello.clipDir, "/tmp/anx-clip");

  const screens = [{ index: 1, name: "显示器 2", width: 1920, height: 1080, left: 2560, top: 0, primary: false, scale: 1 },
    { index: 0, name: "显示器 1", width: 2560, height: 1440, left: 0, top: 0, primary: true, scale: 1.5 }];
  // the host started on the primary although ?screen=1 was asked for (a core that dropped the query): ask once
  assert.deepEqual(ext.receive({ t: "screens", screens, current: 0 }), [{ do: "screens" }, { send: { t: "screen", index: 1 } }]);
  assert.deepEqual(ext.screens.map((s) => s.index), [0, 1], "OS order");
  assert.deepEqual(ext.receive({ t: "screens", screens, current: 0 }), [{ do: "screens" }], "asked once only");
  assert.equal(new ExtState(null).receive({ t: "screens", screens, current: 0 }).length, 1);
  assert.equal(new ExtState(5).receive({ t: "screens", screens, current: 0 }).length, 1, "no such monitor: nothing asked");

  assert.deepEqual(ext.receive({ t: "clip-ok", id: 4 }), [{ do: "clip-done", id: 4, ok: true, error: "" }]);
  assert.deepEqual(ext.receive({ t: "clip-error", id: 5, error: "路径不在粘贴目录里" }), [{ do: "clip-done", id: 5, ok: false, error: "路径不在粘贴目录里" }]);
  assert.deepEqual(ext.receive({ t: "nested", devices: [{ id: "c", kind: "desktop" }, { id: "s", kind: "server" }, { id: "x", kind: "new" }, { kind: "desktop" }] }), [{ do: "nested", devices: [{ id: "c", kind: "desktop" }, { id: "s", kind: "server" }] }]);
  assert.deepEqual(ext.receive({ t: "nested" }), [{ do: "nested", devices: [] }]);
  // the person at the host: uses it, stopped, ended the session; and its volume, when it has one to set
  assert.deepEqual(ext.receive({ t: "yield", on: true }), [{ do: "yield", on: true }]);
  assert.deepEqual(ext.receive({ t: "yield" }), [{ do: "yield", on: false }]);
  assert.deepEqual(ext.receive({ t: "ended" }), [{ do: "ended" }]);
  assert.deepEqual(ext.receive({ t: "volume", level: 40, muted: true }), [{ do: "volume", level: 40, muted: true }]);
  assert.deepEqual(ext.receive({ t: "volume", level: null }), [{ do: "volume", level: null, muted: false }]);
  assert.deepEqual(ext.receive({ t: "clip", kind: "text", text: "hi" }), [{ do: "host-clip", clip: { kind: "text", text: "hi" } }]);
  assert.deepEqual(ext.receive({ t: "clip", kind: "image", omitted: true, bytes: 20000000 }), [{ do: "host-clip", clip: { kind: "image-omitted", bytes: 20000000 } }]);
  assert.deepEqual(ext.receive({ t: "clip", kind: "text", omitted: true, bytes: 10000000 }), [{ do: "host-clip", clip: { kind: "text-omitted", bytes: 10000000 } }]);
  assert.deepEqual(ext.receive({ t: "clip", kind: "image", mime: "image/png", data: "iVBO" })[0].clip, { kind: "image", mime: "image/png", data: "iVBO" });
  assert.deepEqual(ext.receive({ t: "clip", kind: "files", files: [{ path: "C:\\x\\a.txt", size: 3 }, { path: "/d", name: "d", dir: true }, { nope: 1 }] })[0].clip,
    { kind: "files", files: [{ path: "C:\\x\\a.txt", name: "a.txt", size: 3, dir: false }, { path: "/d", name: "d", size: 0, dir: true }] });
  assert.deepEqual(ext.receive({ t: "clip", kind: "files", files: [] }), []);
  assert.deepEqual(ext.receive({ t: "who-knows" }), []);
  assert.deepEqual(ext.receive(null), []);

  const noDir = new ExtState();
  noDir.receive({ t: "hello", features: ["clip-files", "clip-text"] });
  assert.equal(noDir.has("clip-files"), false, "nowhere to upload to: no file paste");
});

test("the bar's status is a few words", async () => {
  const { shortStatus } = await load("local/desktop-ext.js");
  assert.equal(shortStatus({ state: "online", relayed: false, fps: 60 }), "直连 · 60fps");
  assert.equal(shortStatus({ state: "online", relayed: true, fps: 0 }), "中转 · 静止");
  assert.equal(shortStatus({ state: "online", relayed: false, fps: 60, rtt: 32.4 }), "直连 · 60fps · 32ms");
  assert.equal(shortStatus({ state: "online", relayed: false, fps: 60, rtt: 0.3 }), "直连 · 60fps · 1ms");
  assert.equal(shortStatus({ state: "online", relayed: null, fps: null }), "已连接");
  // the numbers chosen in 控制中心, in their own order; none of them known, or wanted: that it is connected
  const live = { relayed: true, fps: 60, rtt: 32, bits: 2.4e6, window: { dropped: 3, outputP95: 7.6 } };
  const { LIVE_FACTS } = await load("local/desktop-protocol.js");
  assert.equal(shortStatus({ state: "online", shown: LIVE_FACTS, ...live }), "中转 · 60fps · 32ms · 2.4 Mbps · 丢 3 · 解码 8ms");
  assert.equal(shortStatus({ state: "online", shown: ["延迟"], ...live, rtt: null }), "已连接");
  assert.equal(shortStatus({ state: "online", shown: [], ...live }), "已连接");
  assert.equal(shortStatus({ state: "reconnecting" }), "重连中…");
  assert.equal(shortStatus({ state: "connecting" }), "连接中…");
  assert.equal(shortStatus({ state: "error", label: "无法直连" }), "无法直连");
  for (const s of [shortStatus({ state: "online", relayed: true, fps: 144 }), "需要授权", "连接中断"]) assert.ok(s.length <= 12, s);
  // the page's own labels stay short too
  const page = fs.readFileSync(path.join(STATIC, "local/desktop.js"), "utf8");
  for (const [, label] of page.matchAll(/setStatus\("[a-z_]+", "([^"]+)"\)/g)) assert.ok(label.length <= 6, label);
});

test("a paste: text, one png / jpeg image, or files (uploaded into clip_dir)", async () => {
  const { classifyPaste, clipPath, IMAGE_MAX } = await load("local/desktop-ext.js");
  const png = { name: "image.png", type: "image/png", size: 1000 };
  const doc = { name: "a.docx", type: "application/vnd.openxmlformats", size: 10 };
  assert.deepEqual(classifyPaste({ text: "hi" }), { kind: "text", text: "hi" });
  assert.deepEqual(classifyPaste({ files: [png] }), { kind: "image", file: png });
  assert.deepEqual(classifyPaste({ text: "caption", files: [png] }), { kind: "text", text: "caption" }, "a copy from a document: the text");
  assert.deepEqual(classifyPaste({ files: [png, png] }), { kind: "files", files: [png, png] });
  assert.deepEqual(classifyPaste({ text: "a.docx", files: [doc] }), { kind: "files", files: [doc] });
  const huge = { ...png, size: IMAGE_MAX + 1 };
  assert.deepEqual(classifyPaste({ files: [huge] }), { kind: "files", files: [huge] }, "too large for image data: a file");
  assert.equal(classifyPaste({}), null);
  const only = (...features) => (f) => features.includes(f);
  assert.equal(classifyPaste({ files: [doc] }, only("clip-text")), null, "no file paste on that host: keys only");
  assert.deepEqual(classifyPaste({ files: [png] }, only("clip-files")), { kind: "files", files: [png] });
  assert.equal(classifyPaste({ text: "x" }, only()), null);

  assert.equal(clipPath("/tmp/clip/", "a.txt", null, "linux"), "/tmp/clip/a.txt");
  assert.equal(clipPath("C:\\Temp\\clip", "a.txt", {}, "windows"), "C:\\Temp\\clip\\a.txt");
  assert.equal(clipPath("/tmp/clip", "a.txt", { path: "/tmp/clip/a (1).txt" }), "/tmp/clip/a (1).txt", "the upload's own answer wins");
});

test("the paste chord follows the host; Ctrl/Cmd+V is the paste key", async () => {
  const { pasteChord, isPasteKey } = await load("local/desktop-ext.js");
  assert.deepEqual(pasteChord("windows"), [[0xFFE3, "ControlLeft"], [0x76, "KeyV"]]);
  assert.deepEqual(pasteChord("darwin"), [[0xFFEB, "MetaLeft"], [0x76, "KeyV"]]);
  assert.deepEqual(pasteChord(undefined), pasteChord("linux"));
  assert.equal(isPasteKey({ ctrlKey: true, code: "KeyV" }), true);
  assert.equal(isPasteKey({ metaKey: true, key: "v" }), true);
  assert.equal(isPasteKey({ ctrlKey: true, shiftKey: true, code: "KeyV" }), true);
  assert.equal(isPasteKey({ ctrlKey: true, altKey: true, code: "KeyV" }), false);
  assert.equal(isPasteKey({ code: "KeyV" }), false);
  assert.equal(isPasteKey({ ctrlKey: true, code: "KeyC" }), false);
});

test("pastes wait for clip-ok / clip-error, time out, and fail with the connection", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { PendingClips, CLIP_TIMEOUT_MS } = await load("local/desktop-ext.js");
  assert.equal(CLIP_TIMEOUT_MS, 20000);
  const pending = new PendingClips();
  const a = pending.id();
  const b = pending.id();
  const c = pending.id();
  assert.notEqual(a, b);
  const waits = [pending.wait(a), pending.wait(b), pending.wait(c)];
  assert.equal(pending.settle(a, true), true);
  assert.equal(pending.settle(a, true), false, "answered once");
  t.mock.timers.tick(CLIP_TIMEOUT_MS);
  assert.deepEqual(await waits[0], { ok: true, error: "" });
  assert.deepEqual(await waits[1], { ok: false, error: "主机没有及时回应" });
  const d = pending.id();
  const late = pending.wait(d);
  pending.fail("连接已断开");
  assert.deepEqual(await late, { ok: false, error: "连接已断开" });
});

test("the page wires it: ?screen= on the socket, the paste key held back, 控制中心 with every control", async () => {
  const page = fs.readFileSync(path.join(STATIC, "local/desktop.js"), "utf8");
  const { desktopSocketURL } = await load("local/desktop.js").catch(() => ({}));
  if (desktopSocketURL) {
    const loc = { protocol: "http:", host: "localhost:1", hostname: "localhost" };
    const socket = { port: 50123, token: "t/1" };
    assert.equal(desktopSocketURL("a", loc, 1, socket), "ws://localhost:50123/desktop/ws?token=t%2F1&screen=1");
    assert.equal(desktopSocketURL("a", loc), "ws://localhost:1/api/remote/devices/a/desktop/ws");
    assert.equal(desktopSocketURL("a", loc, 1), "ws://localhost:1/api/remote/devices/a/desktop/ws?screen=1");
  }
  assert.match(page, /screen\.addEventListener\("keydown", keyDown, true\)/, "capture: before noVNC's keyboard");
  assert.match(page, /screen\.addEventListener\("paste", onPaste\)/);
  assert.match(page, /\$\{filesBase\}\/upload\?/);
  assert.match(page, /\$\{filesBase\}\/download\?path=/);
  for (const control of ["画质", "帧率", "视图", "重新连接", "全屏", "控制中心"]) assert.ok(page.includes(`"${control}"`), control);
  // the remote desktop process forwards the monitor to the host
  const part = fs.readFileSync(path.join(PY, "desktop_part.py"), "utf8");
  assert.match(part, /websocket\.query_params\.get\("screen"/);
});
