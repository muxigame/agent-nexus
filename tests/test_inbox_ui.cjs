"use strict";
// The PWA service worker (static/sw.js) and the design-system inbox's pure helpers (static/ui/inbox.js):
// decision D11, design §8.12. The inbox's DOM flows are in test_inbox_archive_ui.cjs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const workerSource = fs.readFileSync(path.join(STATIC, "sw.js"), "utf8");
const flush = async () => { for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve)); };
const plain = (value) => JSON.parse(JSON.stringify(value));

test("the PWA page is laid out for phones", () => {
  assert.match(fs.readFileSync(path.join(STATIC, "pwa.html"), "utf8"), /name="viewport" content="width=device-width/);
});

test("the service worker never caches /api/inbox responses", async () => {
  const listeners = {};
  const puts = [];
  const fetched = [];
  const cache = { put: async (request) => { puts.push(request.url); }, addAll: async () => {}, match: async () => undefined };
  const self = {
    location: { origin: "https://hub.example.test" },
    addEventListener: (name, callback) => { listeners[name] = callback; },
    skipWaiting() {}, clients: { claim() {} },
  };
  const sandbox = {
    self, URL, Promise, console,
    caches: { open: async () => cache, keys: async () => [], delete: async () => true, match: async () => undefined },
    fetch: async (request) => { fetched.push(request.url); return { ok: true, type: "basic", redirected: false, clone() { return this; } }; },
    Response: { error: () => ({ error: true }) },
  };
  vm.createContext(sandbox);
  vm.runInContext(workerSource, sandbox);
  async function dispatch(url, method = "GET") {
    let responded = null;
    listeners.fetch({ request: { url, method }, respondWith(promise) { responded = promise; } });
    if (responded) await responded;
    await flush();
    return responded !== null;
  }
  assert.equal(await dispatch("https://hub.example.test/api/inbox/threads"), false);
  assert.equal(await dispatch("https://hub.example.test/api/inbox/threads/t_1"), false);
  assert.equal(await dispatch("https://hub.example.test/api/inbox/send", "POST"), false);
  // the old page script (static/inbox.js, unused since ui/inbox.js) is gone: the shell is the page, the manifest and the icon
  assert.equal(await dispatch("https://hub.example.test/inbox/inbox.js"), false);
  assert.equal(await dispatch("https://hub.example.test/inbox/manifest.webmanifest"), true);
  assert.deepEqual(puts, ["https://hub.example.test/inbox/manifest.webmanifest"]);
  assert.ok(puts.every((url) => !url.includes("/api/")));
});

// The viewer dropdown (design §8.2): grouped by device, most recent first, titles, legacy anon rows only with mail.
const VIEWER_ADDRESSES = [
  { address: "me", address_display: "me", name: "me", kind: "human" },
  { address: "alpha@pc-main", address_display: "alpha@host-alpha", name: "alpha", name_source: "explicit", agent_id: "pc-main",
    device_display: "host-alpha", workdir: "C:\\work\\unity", last_seen_s_ago: 4000, unread: 0 },
  { address: "claude-api@pc-main", address_display: "claude-api@host-alpha", name: "claude-api", name_source: "auto",
    agent_id: "pc-main", device_display: "host-alpha", workdir: "/srv/api", title: "修复登录 bug", last_seen_s_ago: 30, unread: 2 },
  { address: "codex-web@laptop", address_display: "codex-web@laptop", name: "codex-web", name_source: "auto",
    agent_id: "laptop", device_display: "laptop", workdir: "/home/u/web", last_seen_s_ago: 300, unread: 0 },
  { address: "anon-0fa510@pc-main", address_display: "anon-0fa510@host-alpha", name: "anon-0fa510", name_source: "anon",
    agent_id: "pc-main", device_display: "host-alpha", last_seen_s_ago: 10, unread: 0 },
  { address: "anon-1b2c3d@pc-main", address_display: "anon-1b2c3d@host-alpha", name: "anon-1b2c3d",
    agent_id: "pc-main", device_display: "host-alpha", last_seen_s_ago: 90000, unread: 1 },
  // Read mail only: still listed, or the owner could not open that mailbox any more.
  { address: "anon-2c3d4e@pc-main", address_display: "anon-2c3d4e@host-alpha", name: "anon-2c3d4e", name_source: "anon",
    agent_id: "pc-main", device_display: "host-alpha", last_seen_s_ago: 200000, unread: 0, mail: 1 },
];
const EXPECTED_GROUPS = [
  { label: "host-alpha", items: [
    { value: "claude-api@pc-main", text: "修复登录 bug — claude-api · 刚刚 · 2 未读（只读）", title: "claude-api@host-alpha" },
    { value: "alpha@pc-main", text: "unity — alpha · 1 小时前（只读）", title: "alpha@host-alpha" },
    { value: "anon-1b2c3d@pc-main", text: "anon-1b2c3d · 1 天前 · 1 未读（只读）", title: "anon-1b2c3d@host-alpha" },
    { value: "anon-2c3d4e@pc-main", text: "anon-2c3d4e · 2 天前（只读）", title: "anon-2c3d4e@host-alpha" }] },
  { label: "laptop", items: [{ value: "codex-web@laptop", text: "web — codex-web · 5 分钟前（只读）", title: "codex-web@laptop" }] },
];

test("the viewer dropdown groups addresses by device with titles", async () => {
  globalThis.document = globalThis.document || { createElement: () => ({}) };
  const url = require("node:url").pathToFileURL(path.join(STATIC, "ui", "inbox.js")).href;
  const module = await import(url);
  assert.deepEqual(plain(module.viewerGroups(VIEWER_ADDRESSES, "me")), EXPECTED_GROUPS);
  assert.equal(module.viewerLabel({ address: "x@d", name: "x" }), "x（只读）");
});

test("a reply in a thread with an open question is presented as its answer (design §8.12, inbox.py reply_ask)", () => {
  const src = fs.readFileSync(path.join(STATIC, "ui/inbox.js"), "utf8");
  // the hint follows the server's rule (view.reply_ask: the asker's one open question), not "any open ask"
  assert.ok(src.includes("replyHint(view,") && src.includes("view?.reply_ask") && !src.includes("唤醒它继续"));
  assert.ok(src.includes("sent?.answered_ask ? answeredText(sent) : \"已回复\""), "the toast says it was answered");
  // and promises a wake only where one happens (mailbox.ask_answer `reaches`)
  const fn = src.slice(src.indexOf("function answeredText("), src.indexOf("function replyHint("));
  assert.ok(fn.includes('"next_call"') && fn.includes('"offline"'));
  assert.ok(!src.includes("已回答，提问的会话会被唤醒"));
  assert.ok(!src.includes('"已回答，Agent 会继续" : "已回复"'));
});
