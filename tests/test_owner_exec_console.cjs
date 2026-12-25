const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

test("owner projection copies the displayed text and discards a response racing logout", async (t) => {
  function node(tag) {
    const result = {
      tag, value: "", parent: null, childNodes: [], dataset: {},
      get isConnected() { return this === target || !!this.parent?.isConnected; },
      get textContent() { return this.value + this.childNodes.map(n => n.textContent).join(""); },
      set textContent(value) { this.replaceChildren(); this.value = String(value); },
      append(...children) {
        for (const child of children) {
          child.remove();
          child.parent = this;
          this.childNodes.push(child);
        }
      },
      replaceChildren(...children) {
        for (const child of this.childNodes) child.parent = null;
        this.childNodes = [];
        this.value = "";
        this.append(...children);
      },
      remove() {
        if (!this.parent) return;
        const siblings = this.parent.childNodes;
        siblings.splice(siblings.indexOf(this), 1);
        this.parent = null;
      },
      setAttribute() {},
      addEventListener() {},
    };
    return result;
  }
  function search(n, match) {
    if (match(n)) return n;
    for (const child of n.childNodes) {
      const found = search(child, match);
      if (found) return found;
    }
  }
  const target = node("target");
  target.dataset = {device: "target-id", route: "/api/owner/active-exec/target-id"};
  const rows = {sessions: [
    {id: "own", device_id: "target-id", state: "active", task_label: "<img>", commands: [
      {seq: 2, completed_age_ms: 50, summary: "git --version", state: "device_exit", exit_code: 0, output: "not-rendered"},
    ]},
    {id: "other", device_id: "different", state: "active", task_label: "foreign", commands: [
      {seq: 1, summary: "git diff --check", state: "device_running"},
    ]},
  ]};
  let logout, tick, resolve, copied, inFlightSignal, channelClosed = false;
  const response = {ok: true, status: 200, json: async () => rows};
  let count = 0;
  const globals = {
    document: {
      hidden: false, querySelector: () => null, addEventListener() {}, removeEventListener() {},
      createElement: node, createDocumentFragment: () => node("#fragment"),
    },
    window: { addEventListener() {}, removeEventListener() {} },
    BroadcastChannel: class {
      addEventListener(_, callback) { logout = callback; }
      close() { channelClosed = true; }
    },
    setInterval(fn) { tick = fn; return 100; },
    clearInterval() {},
    navigator: {clipboard: {async writeText(value) { copied = value; }}},
    fetch: async (route, options) => {
      assert.equal(route, target.dataset.route);
      assert.equal(options.cache, "no-store");
      assert.equal(options.credentials, "same-origin");
      if (count++ === 0) return response;
      inFlightSignal = options.signal;
      return new Promise(r => { resolve = r; });
    },
  };
  for (const [name, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, {value, configurable: true, writable: true});
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
  }
  // Load production ESM and its real relative dependencies without package-type defaults.
  const toModuleURL = (filename, cache = new Map()) => {
    if (!cache.has(filename)) {
      const source = fs.readFileSync(filename, "utf8").replace(/from "(\.\/[^"]+)"/g, (_, dep) =>
        'from "' + toModuleURL(path.resolve(path.dirname(filename), dep), cache) + '"');
      cache.set(filename, "data:text/javascript;base64," + Buffer.from(source).toString("base64"));
    }
    return cache.get(filename);
  };
  const {mountOwnerExecution} = await import(toModuleURL(path.join(__dirname, "../agent_nexus/static/ui/owner-exec.js")));
  const dispose = mountOwnerExecution(target);
  try {
    await new Promise(setImmediate);
    assert.equal(search(target, n => n.tag === "pre").textContent, "git --version");
    assert.equal(search(target, n => n.tag === "h2").textContent, "<img>");
    assert.equal(search(target, n => n.tag === "img"), undefined);
    assert.doesNotMatch(target.textContent, /foreign|not-rendered|git diff/);
    search(target, n => n.tag === "button" && n.textContent === "复制").onclick();
    assert.equal(copied, "git --version");
    assert.equal(target.childNodes.length, 1);

    const delayed = tick();
    assert.equal(count, 2);
    logout({data: "logout"});
    assert.equal(inFlightSignal.aborted, true);
    resolve(response); // Simulate a transport that returns stale data despite abort.
    await delayed;
    assert.equal(search(target, n => n.tag === "pre"), undefined);
    assert.equal(target.textContent, "已退出登录");
    await tick();
    assert.equal(count, 2);
  } finally {
    dispose();
  }
  assert.equal(channelClosed, true);
});
