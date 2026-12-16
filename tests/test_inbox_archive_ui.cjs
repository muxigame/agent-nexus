"use strict";
// The design-system inbox (agent_nexus/static/ui/inbox.js; design §8.12) in a minimal DOM: a thread with a
// question card, answering and replying; and 归档与删除: the folder bar (收件箱 | 已归档, the auto-archive switch, 清空已归档 at the top right of the archive view),
// per-thread 归档 / 删除 with 撤销 and a confirmation, and nothing of it for another mailbox or an older gateway.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const flush = async () => { for (let i = 0; i < 10; i++) await new Promise((resolve) => setImmediate(resolve)); };

class Element {
  constructor(tag = "div") {
    this.tag = tag; this.childNodes = []; this.parentNode = null; this.dataset = {}; this.style = {}; this.handlers = new Map();
    this.attributes = {}; this.className = ""; this.hidden = false; this.disabled = false; this.checked = false; this.value = ""; this._text = "";
    this.content = { firstElementChild: null };
    const self = this;
    this.classList = {
      add: (...names) => { self.className = [...new Set([...self.className.split(" ").filter(Boolean), ...names])].join(" "); },
      remove: (...names) => { self.className = self.className.split(" ").filter((n) => n && !names.includes(n)).join(" "); },
      contains: (name) => self.className.split(" ").includes(name),
      toggle: (name, on) => { if (on ?? !self.classList.contains(name)) self.classList.add(name); else self.classList.remove(name); },
    };
  }
  set innerHTML(html) { this._html = String(html); if (this.tag === "template") this.content.firstElementChild = new Element("svg"); }
  get innerHTML() { return this._html || ""; }
  get textContent() { return this._text + this.childNodes.map((node) => node.textContent).join(""); }
  get isConnected() { let node = this; while (node.parentNode) node = node.parentNode; return node === globalThis.document.body; }
  append(...nodes) {
    for (let node of nodes) {
      if (!(node instanceof Element)) { const text = new Element("#text"); text._text = String(node); node = text; }
      if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
      this.childNodes.push(node); node.parentNode = this;
    }
  }
  remove() { if (this.parentNode) { this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1); this.parentNode = null; } }
  replaceChildren(...nodes) { for (const node of this.childNodes) node.parentNode = null; this.childNodes = []; this._text = ""; this.append(...nodes); }
  setAttribute(name, value) {
    if (name === "disabled" || name === "checked" || name === "hidden") this[name] = true;
    else if (name === "value") this.value = String(value);
    else this.attributes[name] = value;
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(name, callback) { if (!this.handlers.has(name)) this.handlers.set(name, []); this.handlers.get(name).push(callback); }
  removeEventListener() {}
  focus() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  fire(name, extra = {}) {
    const event = { currentTarget: this, target: this, preventDefault() {}, stopPropagation() {}, ...extra };
    for (const callback of this.handlers.get(name) || []) callback(event);
  }
  all(predicate, found = []) { if (predicate(this)) found.push(this); for (const child of this.childNodes) child.all(predicate, found); return found; }
  find(predicate) { return this.all(predicate)[0]; }
}

const realTimeout = setTimeout;
globalThis.setTimeout = (fn, ms) => { const timer = realTimeout(fn, ms); timer.unref?.(); return timer; };
globalThis.Node = Element;
globalThis.requestAnimationFrame = (fn) => fn();
globalThis.document = {
  body: new Element("body"), activeElement: null,
  createElement: (tag) => new Element(tag), createTextNode: (text) => { const node = new Element("#text"); node._text = String(text); return node; },
  addEventListener() {}, removeEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
};

const NOW = 1_700_000_000;
function fakeApi({ archive = true } = {}) {
  const calls = [];
  const data = {
    inbox: [{ thread_id: "t_1", last_id: "m_9", subject: "夜间构建完成", participants: ["claude@build", "me"], unread: 1, open_asks: 0, last_at: NOW,
      last_from: "claude@build", last_snippet: "全部通过", archived: false }],
    archive: [{ thread_id: "t_2", subject: "周报草稿", participants: ["claude@laptop", "me"], unread: 0, open_asks: 0, last_at: NOW - 60,
      last_from: "me", last_snippet: "已选择：上周的格式", archived: true, archived_at: NOW - 60 }],
  };
  let auto = true;
  async function api(method, route, body) {
    calls.push([method, route, body]);
    if (method === "GET" && route.startsWith("/threads") && !route.startsWith("/threads/")) {
      const folder = route.includes("folder=archive") ? "archive" : "inbox";
      const result = { viewer: "me", folder, threads: data[folder], open_asks: [], unread: 1 };
      if (archive && !route.includes("viewer=")) result.archive = { count: data.archive.length, auto_archive: auto, as_of: NOW };
      return result;
    }
    if (route === "/addresses") return { addresses: [] };
    if (route.endsWith("/archive")) return { thread_id: "t_1", archived: body.archived, filed: true };
    if (route.endsWith("/delete")) return { thread_id: "t_1", deleted: true, cancelled_asks: 0 };
    if (route === "/archive/clear") { const n = data.archive.length; data.archive = []; return { deleted: n, cancelled_asks: 0 }; }
    if (route === "/settings") { auto = body.auto_archive; return { auto_archive: auto }; }
    throw new Error(`unexpected ${method} ${route}`);
  }
  return { api, calls };
}

async function load() {
  return import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/ui/inbox.js")).href);
}

const byText = (root, text, tag = "button") => root.find((n) => n.tag === tag && n.textContent.includes(text));
const toastAction = () => document.body.find((n) => n.className === "toast-action");

test("the folder bar, per-thread archive with 撤销, the switch and 清空已归档", async () => {
  const { mountInbox } = await load();
  const { api, calls } = fakeApi();
  const holder = new Element("div");
  const inbox = mountInbox(holder, { api });
  await inbox.refresh();
  const bar = holder.find((n) => n.className === "inbox-bar");
  assert.equal(bar.hidden, false);
  assert.match(byText(bar, "已归档").textContent, /已归档1/);
  assert.equal(byText(bar, "收件箱").getAttribute("aria-pressed"), "true");
  const autoSwitch = bar.find((n) => n.tag === "input" && n.getAttribute("role") === "switch");
  assert.equal(autoSwitch.checked, true);
  assert.equal(byText(bar, "清空已归档"), undefined, "清空 only in the archive view");

  // 归档 on a thread row: a toast offers 撤销.
  const row = holder.find((n) => n.dataset.thread === "t_1");
  row.find((n) => n.dataset.action === "archive").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/threads/t_1/archive"), ["POST", "/threads/t_1/archive", { archived: true, upto: "m_9" }]);
  toastAction().fire("click");
  await flush();
  assert.deepEqual(calls.filter((c) => c[1] === "/threads/t_1/archive").at(-1)[2], { archived: false });

  // The auto-archive switch writes the synced setting.
  autoSwitch.checked = false;
  autoSwitch.fire("change", { target: autoSwitch });
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/settings"), ["PUT", "/settings", { auto_archive: false }]);

  // 已归档: its own list, 移回收件箱 on rows, 清空已归档 asks first.
  inbox.setFolder("archive");
  await flush();
  assert.ok(calls.some((c) => c[0] === "GET" && c[1] === "/threads?folder=archive"));
  const archivedRow = holder.find((n) => n.dataset.thread === "t_2");
  assert.ok(archivedRow.find((n) => n.dataset.action === "archive-restore"));
  const clear = byText(holder.find((n) => n.className === "inbox-bar"), "清空已归档");
  clear.fire("click");
  await flush();
  const dialog = document.body.find((n) => n.getAttribute("role") === "dialog");
  assert.match(dialog.textContent, /清空已归档？/);
  assert.match(dialog.textContent, /将删除 1 个已归档的线程/);
  assert.ok(!calls.some((c) => c[1] === "/archive/clear"), "nothing deleted before the confirmation");
  byText(dialog, "全部删除").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/archive/clear"), ["POST", "/archive/clear", { as_of: NOW }]);
  assert.match(holder.textContent, /没有已归档的邮件/);
});

test("删除 asks for confirmation and cancelling deletes nothing", async () => {
  const { mountInbox } = await load();
  const { api, calls } = fakeApi();
  const holder = new Element("div");
  const inbox = mountInbox(holder, { api });
  await inbox.refresh();
  const trash = () => holder.find((n) => n.dataset.thread === "t_1").find((n) => n.dataset.action === "trash");
  trash().fire("click");
  await flush();
  let dialog = document.body.find((n) => n.getAttribute("role") === "dialog" && n.isConnected);
  assert.match(dialog.textContent, /删除这个线程？/);
  byText(dialog, "取消").fire("click");
  await flush();
  assert.ok(!calls.some((c) => c[1].endsWith("/delete")));
  trash().fire("click");
  await flush();
  dialog = document.body.find((n) => n.getAttribute("role") === "dialog" && n.isConnected);
  byText(dialog, "删除").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1].endsWith("/delete")), ["POST", "/threads/t_1/delete", { upto: "m_9" }]);
});

test("another mailbox and an older gateway show no archive controls", async () => {
  const { mountInbox } = await load();
  for (const options of [{ archive: false }, { archive: true, viewer: "codex@pc" }]) {
    const { api } = fakeApi(options);
    const holder = new Element("div");
    const inbox = mountInbox(holder, { api });
    if (options.viewer) { inbox.viewerSelect.value = options.viewer; inbox.viewerSelect.fire("change", { target: { value: options.viewer } }); }
    await inbox.refresh();
    await flush();
    assert.equal(holder.find((n) => n.className === "inbox-bar").hidden, true);
    assert.equal(holder.find((n) => n.className === "thread-actions"), undefined);
  }
});

test("归档 when newer mail arrived meanwhile: the thread stays and the toast says so", async () => {
  const { mountInbox } = await load();
  const { api: base, calls } = fakeApi();
  const api = async (method, route, body) => route.endsWith("/archive")
    ? (calls.push([method, route, body]), { thread_id: "t_1", archived: true, filed: false }) : base(method, route, body);
  const holder = new Element("div");
  const inbox = mountInbox(holder, { api });
  await inbox.refresh();
  holder.find((n) => n.dataset.thread === "t_1").find((n) => n.dataset.action === "archive").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/threads/t_1/archive")[2], { archived: true, upto: "m_9" });
  assert.ok(document.body.find((n) => n.textContent.includes("有新邮件，线程留在收件箱")));
});

test("a thread: the question card (recommended first), answering, a free answer, replying, bodies as text", async () => {
  const { mountInbox } = await load();
  const { api: base, calls } = fakeApi();
  const ask = { ask_id: "q_1", message_id: "m_2", question: "用哪个分支发版？", options: ["main", "release/0.2"],
    recommended: "release/0.2", kind: "single", allow_other: true, state: "open" };
  const thread = { thread_id: "t_1", participants: ["claude@build", "me"], asks: [ask], messages: [
    { id: "m_1", from: "claude@build", kind: "message", subject: "发版", body: "<img src=x onerror=alert(1)>", created_at: NOW },
    { id: "m_2", from: "claude@build", kind: "question", subject: "用哪个分支发版？", body: "用哪个分支发版？", created_at: NOW + 1 }] };
  const api = async (method, route, body) => {
    if (method === "GET" && route.startsWith("/threads/t_1")) { calls.push([method, route, body]); return JSON.parse(JSON.stringify(thread)); }
    if (route === "/asks/q_1/answer") { calls.push([method, route, body]); return { ok: true, reaches: "wake" }; }
    if (route === "/send") { calls.push([method, route, body]); return { thread_id: "t_1" }; }
    return base(method, route, body);
  };
  const holder = new Element("div");
  const inbox = mountInbox(holder, { api, threadId: "t_1" });
  await inbox.refresh();
  await flush();
  const card = () => holder.find((n) => n.dataset.ask === "q_1");
  assert.deepEqual(card().all((n) => n.className === "choice").map((n) => n.textContent), ["release/0.2推荐", "main"]);
  // Message bodies are text, never markup.
  assert.equal(holder.all((n) => n.tag === "img").length, 0);
  assert.ok(holder.textContent.includes("<img src=x onerror=alert(1)>"));

  card().find((n) => n.dataset.submit === "q_1").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/asks/q_1/answer"), ["POST", "/asks/q_1/answer", { choice: "release/0.2" }]);

  card().find((n) => n.tag === "input" && n.getAttribute("aria-label") === "其他").value = "都不要";
  card().find((n) => n.dataset.submit === "q_1").fire("click");
  await flush();
  assert.deepEqual(calls.filter((c) => c[1] === "/asks/q_1/answer").at(-1)[2], { text: "都不要" });

  holder.find((n) => n.tag === "textarea" && n.getAttribute("aria-label") === "回复").value = "LGTM";
  holder.find((n) => n.tag === "button" && n.getAttribute("aria-label") === "发送").fire("click");
  await flush();
  assert.deepEqual(calls.find((c) => c[1] === "/send"), ["POST", "/send", { reply_to: "m_2", body: "LGTM" }]);
});
