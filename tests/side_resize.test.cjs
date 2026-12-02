"use strict";
// The session list's splitter (ui/side-resize.js, docs/agent-chat.md §3).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const load = () => import(pathToFileURL(path.join(UI, "side-resize.js")).href);

test("the width stays between 200 and 480 and leaves the chat 420px", async () => {
  const { clampWidth, sideMax, SIDE_MIN, SIDE_MAX } = await load();
  assert.equal(clampWidth(100, 1400), SIDE_MIN);
  assert.equal(clampWidth(900, 1400), SIDE_MAX);
  assert.equal(clampWidth(333.4, 1400), 333);
  assert.equal(sideMax(800), 380, "800 - 420");
  assert.equal(clampWidth(450, 800), 380);
  assert.equal(sideMax(500), SIDE_MIN, "never under the minimum");
  assert.equal(clampWidth("x", 800), null);
});

test("a stored width is used only when it is a number in range", async () => {
  const { storedWidth } = await load();
  assert.equal(storedWidth(320), 320);
  for (const bad of [undefined, null, "320", 50, 9999, NaN]) assert.equal(storedWidth(bad), null, String(bad));
});

test("keyboard steps: arrows move 16px, Home / End go to the ends", async () => {
  const { keyWidth } = await load();
  assert.equal(keyWidth("ArrowRight", 272, 1400), 288);
  assert.equal(keyWidth("ArrowLeft", 272, 1400), 256);
  assert.equal(keyWidth("ArrowLeft", 204, 1400), 200);
  assert.equal(keyWidth("Home", 300, 1400), 200);
  assert.equal(keyWidth("End", 300, 1400), 480);
  assert.equal(keyWidth("End", 300, 800), 380);
  assert.equal(keyWidth("Enter", 300, 1400), null);
});

test("mountSideResize restores the stored width, resets on double-click and steps with the keyboard", async () => {
  const { mountSideResize } = await load();
  const listeners = {};
  const attrs = {};
  const handle = { setAttribute: (k, v) => { attrs[k] = v; }, addEventListener: (n, fn) => { (listeners[n] ||= []).push(fn); }, removeEventListener() {} };
  const props = {};
  const root = { getBoundingClientRect: () => ({ width: 1400 }), style: { setProperty: (k, v) => { props[k] = v; }, removeProperty: (k) => { delete props[k]; } }, classList: { add() {}, remove() {} } };
  const side = { getBoundingClientRect: () => ({ width: parseInt(props["--chat-side-user"] || "272", 10) }), append() {} };
  let state = { sideWidth: 340 };
  const store = { read: () => state, write: (patch) => { state = JSON.parse(JSON.stringify({ ...state, ...patch })); return state; } };
  mountSideResize({ root, side, store, make: () => handle });
  assert.equal(props["--chat-side-user"], "340px");
  assert.equal(attrs["aria-valuenow"], "340");
  listeners.keydown[0]({ key: "ArrowRight", preventDefault() {} });
  assert.equal(props["--chat-side-user"], "356px");
  assert.equal(state.sideWidth, 356);
  listeners.dblclick[0]();
  assert.equal(props["--chat-side-user"], undefined);
  assert.equal("sideWidth" in state, false);
});

test("chat.js mounts the splitter; the CSS hides it in the phone drawer", () => {
  const chat = fs.readFileSync(path.join(UI, "chat.js"), "utf8");
  assert.match(chat, /import \{ mountSideResize \} from "\.\/side-resize\.js"/);
  assert.match(chat, /mountSideResize\(\{ root, side, store, make: el \}\)/);
  const css = fs.readFileSync(path.join(UI, "ui.css"), "utf8");
  assert.match(css, /\.chat-side \{ position: relative; width: var\(--chat-side-user, var\(--chat-side-w\)\)/);
  assert.match(css, /\.chat-side \{ width: var\(--chat-side-user, 248px\); \}/);
  assert.match(css, /\.chat-side-resize \{ display: none; \}/);
  assert.match(css, /\.chat-kinds \{ display: flex; flex-wrap: wrap;/);
  assert.match(css, /@container chat-side \(max-width: 239px\)/);
});
