"use strict";
// The remote desktop's picture in the desktop app (agent_nexus/static/local/desktop-native.js): the page says where it
// goes and whose pictures it has, and hears the counters. The app's side is desktop/src-tauri/src/picture.rs.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
globalThis.window = globalThis.window || { console };
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

const box = (x, y, width, height) => ({ getBoundingClientRect: () => ({ x, y, width, height }) });

async function setup(from) {
  const { NativePicture, NativeDecoder } = await load("local/desktop-native.js");
  const told = [], watched = new Set();
  const win = Object.assign(new EventTarget(), {
    crypto: globalThis.crypto,
    ResizeObserver: class { observe(el) { watched.add(el); } unobserve(el) { watched.delete(el); } disconnect() { watched.clear(); } },
  });
  const app = { decodes: { h264: "hardware", full: true }, tell: (message) => told.push(message) };
  const screen = Object.assign(new EventTarget(), box(0, 42, 800, 500), { clientWidth: 800, clientHeight: 500 });
  const canvas = Object.assign(box(0, 67, 800, 450), { width: 1920, height: 1080, isConnected: true });
  const hole = { style: {} };
  const picture = new NativePicture(app, screen, hole, from, win);
  const say = (detail) => win.dispatchEvent(Object.assign(new Event("anx:picture"), { detail: { id: picture.id, session: picture.session, ...detail } }));
  return { NativeDecoder, app, picture, told, watched, screen, canvas, hole, win, say };
}

const report = { received: 0, bytes: 0, decoded: 0, drawn: 0, skipped: 0, dropped: 0, times: [], queue: 0, gap: 0, keys: 0, codec: "hevc", hardware: true };

test("only the desktop app draws pictures itself", async () => {
  const { pictureApp } = await load("local/desktop-native.js");
  assert.equal(pictureApp({}), null);
  assert.equal(pictureApp({ __ANX_PICTURE__: {} }), null);
  const app = { decodes: {}, tell() {} };
  assert.equal(pictureApp({ __ANX_PICTURE__: app }), app);
});

test("the picture is where the host's screen is laid out, said once per place", async () => {
  const { picture, told, canvas, watched, screen, hole } = await setup();
  assert.match(picture.id, /^[0-9a-f]{32}$/);
  picture.place();
  assert.equal(told.length, 0, "no size known yet");
  picture.follow(canvas);
  assert.deepEqual(told.pop(), { do: "show", id: picture.id, n: 1, whole: { x: 0, y: 67, width: 800, height: 450 }, shown: { x: 0, y: 42, width: 800, height: 500 } });
  assert.deepEqual(hole.style, { left: "0px", top: "25px", width: "800px", height: "450px" }, "the page is open there");
  picture.place();
  assert.equal(told.length, 0);
  Object.assign(canvas, box(-100, -20, 1920, 1080));
  screen.dispatchEvent(new Event("scroll"));
  assert.equal(told.pop().whole.x, -100, "原始大小: scrolled");
  picture.hide();
  assert.deepEqual(told.pop(), { do: "hide", id: picture.id, n: 3 });
  picture.place();
  assert.equal(told.length, 0, "a hidden tab says nothing");
  picture.show();
  assert.equal(told.pop().n, 4);
  picture.close();
  assert.deepEqual(told.pop(), { do: "close", id: picture.id });
  assert.equal(watched.size, 0);
});

test("a picture that came with its tab has a place before there is a session", async () => {
  const id = "a".repeat(32);
  const { picture, told, canvas } = await setup({ picture: id, size: [1000, 1000] });
  picture.place();
  assert.deepEqual(told.pop(), { do: "show", id, n: 1, whole: { x: 150, y: 42, width: 500, height: 500 }, shown: { x: 0, y: 42, width: 800, height: 500 } });
  picture.follow(Object.assign(canvas, { width: 0 }));
  assert.equal(told.length, 0, "a canvas without a size moves nothing");
  canvas.width = 1920;
  picture.place();
  assert.equal(told.pop().whole.height, 450);
  assert.deepEqual(picture.describe(false), { picture: id, size: [1920, 1080] });
  const copy = picture.describe(true);
  assert.ok(copy.copy === id && copy.picture !== id && /^[0-9a-f]{32}$/.test(copy.picture));
  const { cleanSpec } = await load("ui/tab-layout.js");
  assert.deepEqual(cleanSpec({ kind: "desktop", device: "pc", ...copy }), { kind: "desktop", device: "pc", gateway: "", ...copy });
  const bad = cleanSpec({ kind: "desktop", device: "pc", picture: "../x", copy: 5, size: [1, 2] });
  assert.ok(!("picture" in bad) && !("copy" in bad) && !("size" in bad));
});

test("the counters are the session's own, and say what the page asks of a decoder", async () => {
  const { NativeDecoder, app, picture, told, say } = await setup();
  let now = 0;
  const heard = [];
  const events = Object.fromEntries(["first", "bytes", "software", "unfit", "ended"].map((name) => [name, (value) => heard.push([name, value])]));
  const decoder = new NativeDecoder(app, events, () => now);
  picture.take(decoder, { port: 41000, sid: "b".repeat(32), peer: false });
  const taken = told.pop();
  assert.deepEqual({ ...taken, session: 0 }, { do: "take", session: 0, port: 41000, sid: "b".repeat(32), peer: false, id: picture.id });
  assert.ok(taken.session > 0);
  say({ ...report, session: taken.session - 1, drawn: 9 });
  say({ ...report, id: "c".repeat(32), drawn: 9 });
  assert.deepEqual(heard, [], "an older session and another tab's picture are not heard");
  decoder.feedbackWindow();
  now = 1000;
  say({ ...report, received: 60, bytes: 5000, decoded: 58, drawn: 57, skipped: 1, dropped: 1, times: [2, 4, 3, 9], queue: 2, gap: 40 });
  assert.deepEqual(heard.splice(0), [["bytes", 5000], ["first", undefined]]);
  assert.equal(decoder.codec, "hevc");
  assert.deepEqual(decoder.feedbackWindow(), { q: 0, dec: 4.5, drop: 1, skip: 1, fps: 58 });
  assert.deepEqual(decoder.takeWindow(), { queue: 0, queueMax: 2, gapMax: 40, dropped: 1, outputP95: 9 });
  assert.equal(decoder.takeWindow().outputP95, null);
  say({ ...report, received: 61, bytes: 5000, decoded: 58, drawn: 57, hardware: false });
  assert.deepEqual(heard.splice(0), [["software", "hevc"]], "the card did not manage");
  assert.equal(decoder.software, true);
  say({ ...report, received: 61, bytes: 5000, decoded: 58, drawn: 57, hardware: false, unfit: "hevc" });
  assert.deepEqual(heard.splice(0), [["unfit", "hevc"]]);
  say({ ended: true });
  assert.deepEqual(heard.splice(0), [["ended", undefined]]);
  picture.leave();
  assert.deepEqual(told.pop(), { do: "leave", id: picture.id });
  say({ ...report, drawn: 99 });
  assert.deepEqual(heard, []);
});

test("software decoding from the start is not a change to tell of", async () => {
  const { NativeDecoder, app } = await setup();
  const heard = [];
  const decoder = new NativeDecoder(app, { software: (codec) => heard.push(codec) });
  decoder.report({ ...report, session: 0, codec: "h264", hardware: false, decoded: 1, drawn: 1 });
  assert.ok(decoder.software && !heard.length);
});
