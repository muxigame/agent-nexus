"use strict";
// The chat's send queue (ui/send-queue.js, docs/agent-chat.md §21) and how chat.js wires it: messages written while a
// turn runs wait in a queue above the box and go out one per turn; the box's one button is 发送 / 停止 / 加入队列.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const load = () => import(pathToFileURL(path.join(UI, "send-queue.js")).href);
const texts = (q) => q.items.map((item) => item.text);

test("queued messages go out in order, one per idle run, never while a turn runs or the owner is asked", async () => {
  const SQ = await load();
  const q = SQ.makeQueue();
  SQ.enqueue(q, { text: "a" });
  SQ.enqueue(q, { text: "b", atts: [{ name: "x.png" }] });
  assert.deepEqual(texts(q), ["a", "b"]);
  assert.equal(q.items[1].atts.length, 1);
  assert.equal(SQ.next(q, { busy: true }), null, "a turn runs");
  assert.equal(SQ.next(q, { waiting: 1 }), null, "an approval / ask is open");
  SQ.turnEnded(q, "idle");
  assert.equal(q.paused, false);
  assert.equal(SQ.next(q).text, "a");
  assert.equal(SQ.next(q, { busy: true }), null, "the next one waits for that turn");
  SQ.turnEnded(q, "done");
  assert.equal(SQ.next(q).text, "b");
  assert.equal(SQ.next(q), null);
  assert.equal(SQ.next(null), null);
});

test("a failed or stopped turn pauses the queue until 继续", async () => {
  const SQ = await load();
  for (const state of ["failed", "stopped"]) {
    const q = SQ.makeQueue();
    SQ.enqueue(q, { text: "a" });
    SQ.turnEnded(q, state);
    assert.equal(q.paused, true);
    assert.equal(q.why, state);
    assert.equal(SQ.next(q), null, "nothing fires blindly");
    SQ.resume(q);
    assert.equal(SQ.next(q).text, "a");
  }
  // an empty queue is never paused
  const empty = SQ.makeQueue();
  SQ.turnEnded(empty, "failed");
  assert.equal(empty.paused, false);
  SQ.pause(empty, "away");
  assert.equal(empty.paused, false);
});

test("立即发送 moves the message first and survives the stop it asked for", async () => {
  const SQ = await load();
  const q = SQ.makeQueue();
  SQ.enqueue(q, { text: "a" });
  const b = SQ.enqueue(q, { text: "b" });
  SQ.enqueue(q, { text: "c" });
  assert.equal(SQ.sendNow(q, b.key), true);
  assert.deepEqual(texts(q), ["b", "a", "c"]);
  assert.equal(q.nowKey, b.key);
  SQ.turnEnded(q, "stopped");   // the stop 立即发送 caused
  assert.equal(q.paused, false);
  // it goes even past an approval the stopped turn left open
  assert.equal(SQ.next(q, { waiting: 1 }).text, "b");
  assert.equal(q.nowKey, null);
  assert.equal(SQ.next(q, { waiting: 1 }), null, "the rest still waits for the owner");
  assert.equal(SQ.next(q).text, "a");
  // 立即发送 on a paused queue resumes it
  const p = SQ.makeQueue();
  const x = SQ.enqueue(p, { text: "x" });
  SQ.turnEnded(p, "failed");
  SQ.sendNow(p, x.key);
  assert.equal(p.paused, false);
  assert.equal(SQ.next(p).text, "x");
  assert.equal(SQ.sendNow(p, 999999), false);
});

test("编辑 / 删除 take a message out; one that could not be sent goes back first and pauses", async () => {
  const SQ = await load();
  const q = SQ.makeQueue();
  const a = SQ.enqueue(q, { text: "a" });
  SQ.enqueue(q, { text: "b" });
  SQ.sendNow(q, a.key);
  assert.equal(SQ.take(q, a.key).text, "a");
  assert.equal(q.nowKey, null, "taking the 立即发送 message clears it");
  assert.equal(SQ.take(q, a.key), null);
  const b = SQ.next(q);
  SQ.putBack(q, b);
  assert.deepEqual(texts(q), ["b"]);
  assert.equal(q.paused, true);
  SQ.take(q, b.key);
  assert.equal(q.paused, false, "an emptied queue is not left paused");
  assert.equal(SQ.preview({ text: "  one\n two  " }), "one two");
  assert.equal(SQ.preview({ text: "x".repeat(100) }, 10), `${"x".repeat(9)}…`);
});

test("chat.js: one button is 发送 / 停止 / 加入队列; a turn's end advances or pauses the queue", () => {
  const chat = fs.readFileSync(path.join(UI, "chat.js"), "utf8");
  assert.match(chat, /import \* as SQ from "\.\/send-queue\.js";/);
  assert.match(chat, /onclick: \(\) => \(sendBtn\.dataset\.mode === "stop" \? stop\(\) : send\(\)\)/);
  const render = chat.slice(chat.indexOf("function renderComposer("), chat.indexOf("function syncTop("));
  assert.match(render, /const mode = running \? \(written \? "queue" : "stop"\) : "send";/);
  assert.match(render, /\{ send: "发送", stop: "停止", queue: "加入队列" \}\[mode\]/);
  assert.match(render, /sendBtn\.setAttribute\("aria-label", label\)/);
  assert.ok(render.includes("Enter 加入队列"), "the input's title says what Enter does now");
  // send(): a running turn queues, else the same path as before (submit)
  const send = chat.slice(chat.indexOf("async function send("), chat.indexOf("async function submit("));
  assert.match(send, /if \(\["starting", "running"\]\.includes\(S\.runState\)\) \{/);
  // a local command (/stop, /model…) typed during a turn runs now; anything else waits in the queue
  assert.match(send, /routeCommand\(text, slash\.catalog\(\)\)/);
  assert.match(send, /if \(!route \|\| !\["local", "unsupported"\]\.includes\(route\.type\)\) \{ enqueueInput\(text, items\); return; \}/);
  assert.match(send, /pumpAfterSlash/);
  assert.match(send, /return await submit\(text, items, \{ typed: true \}\);/);
  // queued slash commands are routed when they go out, without clearing what the box holds then
  assert.match(chat, /routed = await slashRoute\(text, \{ typed \}\)/);
  assert.match(chat, /if \(typed\) \{ input\.value = ""; autoGrow\(\); saveDraft\(\); \}/);
  // the turn's end: turnEnded, then the next message
  const runState = chat.slice(chat.indexOf("function setRunState("), chat.indexOf("function setWorking("));
  assert.match(runState, /SQ\.turnEnded\(q, state\); setTimeout\(pumpQueue, 0\);/);
  assert.match(chat, /const item = SQ\.next\(q, \{ busy: isBusy\(\), waiting: waitingCount \}\);/);
  // 立即发送 uses the stop path while a turn runs
  assert.match(chat, /if \(isBusy\(\)\) stop\(\); else pumpQueue\(\);/);
  for (const label of ["立即发送", "队列已暂停", "继续", "编辑（放回输入框）", "删除"]) assert.ok(chat.includes(label), label);
  // a run that closed or ended out of sight holds its queue
  assert.match(chat, /SQ\.pause\(q, "closed"\)/);
  assert.match(chat, /SQ\.pause\(q, "away"\)/);
  const css = fs.readFileSync(path.join(UI, "ui.css"), "utf8");
  for (const rule of [".chat-composer-top {", ".chat-queue-item {", '.chat-send[data-mode="queue"] .chat-send-badge', '.chat-send[data-mode="stop"] .chat-send-stop', ".chat-chips-end {"]) {
    assert.ok(css.includes(rule), rule);
  }
  assert.ok(!css.includes(".chat-stop"), "no separate stop button rules");
});
