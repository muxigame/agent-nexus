const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

test("owner projection copies the displayed text and discards a response racing logout", async () => {
  function node(tag, value = "") {
    return { tag, textContent: value, childNodes: [], dataset: {},
      append(...children) { this.childNodes.push(...children); },
      replaceChildren(...children) { this.childNodes = children; } };
  }
  function search(n, tag) {
    if (n.tag === tag) return n;
    for (const child of n.childNodes ?? []) {
      const found = search(child, tag);
      if (found) return found;
    }
  }
  const target = node("target");
  target.dataset = {device: "target-id", route: "/api/owner/active-exec/target-id"};
  const rows = {sessions: [
    {device_id: "target-id", state: "active", task_label: "<img>", commands: [
      {summary: "git --version", state: "device_exit", exit_code: 0, output: "not-rendered"},
    ]},
    {device_id: "different", state: "active", task_label: "foreign"},
  ]};
  let logout, tick, resolve, copied;
  const response = {ok: true, status: 200, json: async () => rows};
  let count = 0;
  const context = {
    AbortController, document: { hidden: false, querySelector: () => target, addEventListener() {},
      createElement: node, createTextNode: text => node("#text", text),
      createDocumentFragment: () => node("#fragment") },
    window: { addEventListener() {} },
    BroadcastChannel: class { addEventListener(_, callback) { logout = callback; } },
    setInterval(fn) { tick = fn; },
    navigator: {clipboard: {async writeText(s) { copied = s; }}},
    fetch: async (route, options) => {
      assert.equal(route, target.dataset.route);
      assert.equal(options.cache, "no-store");
      return count++ ? new Promise(r => { resolve = r; }) : response;
    },
  };
  vm.runInNewContext(fs.readFileSync("agent_nexus/static/console/owner-exec.js", "utf8"), context);
  await new Promise(setImmediate);
  assert.equal(search(target, "pre").textContent, "git --version");
  assert.equal(search(target, "h2").textContent, "<img>");
  assert.equal(search(target, "img"), undefined);
  search(target, "button").onclick();
  assert.equal(copied, search(target, "pre").textContent);
  assert.equal(target.childNodes[0].childNodes.length, 1);
  const delayed = tick();
  logout({data: "logout"});
  resolve(response);
  await delayed;
  assert.equal(search(target, "pre"), undefined);
  await tick();
  assert.equal(count, 2);
});
