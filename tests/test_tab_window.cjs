"use strict";
// The windows of remote tabs without a browser (agent_nexus/static/ui/tab-layout.js, tab-host.js): where a dragged
// tab goes, when it leaves its bar, what it is called, what travels with it, and how browser windows find each other.
// The real windows are in tests/test_tab_windows_native.py.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.join(__dirname, "..");
const STATIC = path.join(ROOT, "agent_nexus/static");
const read = (rel) => fs.readFileSync(path.join(STATIC, rel), "utf8");
const layout = () => import(pathToFileURL(path.join(STATIC, "ui/tab-layout.js")).href);
/** tab-host.js, whose only import is an absolute browser path */
async function host() {
  const source = read("ui/tab-host.js").replace('import { cleanSpec } from "/ui/tab-layout.js";\n', "").replace(/export (function|const)/g, "$1");
  const { cleanSpec } = await layout();
  return new Function("cleanSpec", `${source}\nreturn { nativeHost, browserHost, viewerBridge, dropFeatures };`)(cleanSpec);
}

const row = (n, width = 200) => Array.from({ length: n }, (_, i) => ({ left: 9 + i * width, width }));

test("a dragged tab stays in the strip and changes places at its neighbours' middles", async () => {
  const { dragLayout, moved } = await layout();
  assert.deepEqual(dragLayout(row(3), 0, 0), { offset: 0, to: 0, shift: [0, 0, 0] });
  assert.equal(dragLayout(row(3), 0, 99).to, 0);
  const past = dragLayout(row(3), 0, 101);
  assert.deepEqual([past.to, past.shift], [1, [101, -200, 0]], "the neighbour takes its old place");
  assert.deepEqual([dragLayout(row(3), 0, 5000).to, dragLayout(row(3), 0, 5000).offset], [2, 400], "not beyond the last tab");
  assert.deepEqual([dragLayout(row(3), 2, -5000).to, dragLayout(row(3), 2, -5000).shift], [0, [200, 200, -400]]);
  assert.equal(dragLayout(row(2), 1, -200).to, 0, "all the way to the edge counts, though the middles only meet");
  assert.deepEqual(dragLayout(row(1), 0, 80), { offset: 0, to: 0, shift: [0] });
  assert.deepEqual(moved(["a", "b", "c"], 0, 2), ["b", "c", "a"]);
  assert.deepEqual(moved(["a", "b", "c"], 2, 0), ["c", "a", "b"]);
});

test("a tab leaves the bar a little above, below or beside it, and lands between the tabs under the pointer", async () => {
  const { leftBar, insertAt } = await layout();
  const bar = { left: 0, right: 800, top: 0, bottom: 42 };
  for (const [x, y, out] of [[400, 20, false], [400, 55, false], [400, 60, true], [400, -20, true], [-20, 20, false], [-30, 20, true], [830, 20, true]]) {
    assert.equal(leftBar(bar, x, y), out, `${x},${y}`);
  }
  assert.deepEqual([0, 100, 120, 320, 900].map((x) => insertAt(row(3), x)), [0, 0, 1, 2, 3]);
  assert.equal(insertAt([], 50), 0);
});

test("what travels with a tab is only what a tab has", async () => {
  const { cleanSpec, tabKey, specFromRoute } = await layout();
  const session = "a".repeat(32);
  assert.deepEqual(cleanSpec({ kind: "terminal", device: "pc", gateway: "g", shell: "pwsh", session, name: "PC", detail: "PowerShell", os: "windows", evil: 1, screen: 2 }),
    { kind: "terminal", device: "pc", gateway: "g", shell: "pwsh", session, name: "PC", detail: "PowerShell", os: "windows" });
  assert.deepEqual(cleanSpec({ kind: "desktop", device: "peer.x", gateway: "g", screen: 1, only: true, session, poster: "data:image/jpeg;base64,AAAA" }),
    { kind: "desktop", device: "peer.x", gateway: "", screen: 1, only: true, poster: "data:image/jpeg;base64,AAAA" }, "an independent device has no gateway");
  assert.equal(cleanSpec({ kind: "terminal", device: "pc", session: "../x" }).session, undefined);
  assert.equal(cleanSpec({ kind: "desktop", device: "pc", poster: "javascript:alert(1)" }).poster, undefined);
  for (const bad of [null, "x", {}, { kind: "files", device: "pc" }, { kind: "terminal", device: "" }, { kind: "terminal", device: 5 }]) assert.equal(cleanSpec(bad), null);

  const route = (service, device, query) => ({ service, params: { device }, query: new URLSearchParams(query) });
  assert.equal(specFromRoute(route(null, "", "viewer=1")), null, "a window that is given its tab");
  assert.deepEqual(specFromRoute(route("terminal", "pc", "viewer=1&gateway=g&run=codex")), { kind: "terminal", device: "pc", gateway: "g", shell: "", run: "codex" });
  assert.deepEqual(specFromRoute(route("desktop", "pc", "screen=1&solo=1")), { kind: "desktop", device: "pc", gateway: "", screen: 1, only: true });
  // tab_windows.rs tab_key makes the same words from the address
  const rust = fs.readFileSync(path.join(ROOT, "desktop/src-tauri/src/tab_windows.rs"), "utf8");
  for (const spec of [{ kind: "desktop", device: "pc", gateway: "g" }, { kind: "desktop", device: "pc", gateway: "g", screen: 1, only: true }]) assert.ok(rust.includes(`r#"${tabKey(spec)}"#`), tabKey(spec));
});

test("a tab says the device and what runs on it; twins are numbered for good", async () => {
  const { tabLabels, shellTitle, routeLabel } = await layout();
  const tab = (seq, device, detail, kind = "terminal") => ({ seq, device, name: device.toUpperCase(), detail, kind });
  assert.deepEqual(tabLabels([tab(3, "a", "PowerShell"), tab(1, "a", "PowerShell"), tab(2, "a", "CMD")]).map((l) => l.detail),
    ["PowerShell 2", "PowerShell", "CMD"], "by the order they were opened, not where they stand");
  assert.deepEqual(tabLabels([tab(1, "a", "x"), tab(2, "a", "y")]).map((l) => l.same), [true, true]);
  assert.deepEqual(tabLabels([tab(1, "a", "x"), tab(2, "b", "x")]).map((l) => [l.same, l.detail]), [[false, "x"], [false, "x"]]);
  assert.equal(shellTitle("C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"), "");
  assert.equal(shellTitle("Administrator: C:\\Windows\\System32\\cmd.exe"), "");
  assert.equal(shellTitle("管理员: npm run dev"), "npm run dev");
  assert.equal(shellTitle("/bin/bash"), "");
  assert.equal(shellTitle(`x\u001b${"y".repeat(200)}`).length, 80);
  assert.deepEqual([routeLabel({ p2p: true, route: "192.168.1.2" }), routeLabel({ p2p: true, route: "经 主机 中转（端到端加密）" }), routeLabel({ p2p: false, route: "网关中转" }), routeLabel({ peer: true })]
    .map((r) => [r.short, r.direct]), [["直连", true], ["中转", false], ["网关中转", false], ["直连", true]]);
});

/** Two browser windows side by side: screen place, storage and channel shared as a browser shares them. */
function browser() {
  const channels = new Set(), storage = new Map(), opened = [];
  class BroadcastChannel {
    constructor() { channels.add(this); }
    postMessage(data) { for (const other of channels) if (other !== this) other.onmessage?.({ data: structuredClone(data) }); }
    close() { channels.delete(this); }
  }
  let id = 0;
  const win = (screenX, screenY, hash = "#/viewer?viewer=1") => ({
    BroadcastChannel, screenX, screenY, outerWidth: 800, innerWidth: 800, outerHeight: 640, innerHeight: 600, document: { visibilityState: "visible" },
    crypto: { randomUUID: () => `id-${++id}` }, location: { href: `http://127.0.0.1:1/${hash}`, hash }, addEventListener() {}, removeEventListener() {},
    localStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: (k) => storage.delete(k) },
    open(...args) { opened.push(args); return {}; },
  });
  return { win, opened, storage };
}

test("in a browser a tab let go over another window's bar joins it, anywhere else it opens there", async () => {
  const { browserHost } = await host();
  const { win, opened, storage } = browser();
  const [left, right] = [browserHost({ win: win(0, 0) }), browserHost({ win: win(1000, 100) })];
  const bar = { left: 0, top: 0, right: 800, bottom: 42 };
  left.sync({ rect: () => bar });
  right.sync({ rect: () => bar });
  const heard = [];
  right.on("over", (spec, x) => heard.push(["over", spec.device, x]));
  right.on("leave", () => heard.push(["leave"]));
  right.on("adopt", (spec, { x, from }) => { heard.push(["adopt", spec.session, x]); right.adopted(from); });
  const spec = { kind: "terminal", device: "pc", session: "s".repeat(32) };

  assert.equal(left.tear(), "page", "the strip keeps the pointer");
  left.float({ screenX: 1300, screenY: 160 }, spec);  // 40 px of browser frame above the page
  left.float({ screenX: 1300, screenY: 400 }, spec);
  left.float({ screenX: 1340, screenY: 150 }, spec);
  assert.equal(await left.drop({ screenX: 1340, screenY: 150 }, spec, { x: 40, y: 15 }), true);
  assert.deepEqual(heard, [["over", "pc", 300], ["leave"], ["over", "pc", 340], ["adopt", "s".repeat(32), 340]]);
  assert.equal(opened.length, 0);

  left.tear();
  assert.equal(await left.drop({ screenX: 500, screenY: 900 }, spec, { x: 40, y: 15 }), true);
  const [url, , features] = opened[0];
  assert.match(features, /left=448,top=877,width=800,height=600/);
  const fresh = browserHost({ win: win(0, 0, url.slice(url.indexOf("#"))) });
  assert.equal((await fresh.ready()).session, "s".repeat(32));
  assert.equal(storage.size, 0, "taken once");
  assert.equal(await fresh.ready(), null);

  left.tear();
  assert.equal(await left.drop({ screenX: 500, screenY: 900 }, spec, { x: 40, y: 15 }, { alone: true }), false, "an only tab has its window already");
  assert.equal(opened.length, 1);
});

test("in the desktop app the page only says what happened and does as it is told", async () => {
  const { nativeHost } = await host();
  const asked = [], target = new EventTarget();
  const bridge = { tabs: async (action, payload) => { asked.push([action, payload]); if (action === "tear" && payload.tab.device === "no") throw new Error("busy"); return action === "ready" ? { tab: { kind: "terminal", device: "pc" } } : null; } };
  const app = nativeHost(bridge, target);
  assert.equal(await app.tear({ kind: "terminal", device: "pc" }, { x: 1, y: 2 }), true);
  const warn = console.warn;
  console.warn = () => {};
  assert.equal(await app.tear({ kind: "terminal", device: "no" }, { x: 1, y: 2 }), false, "refused: the tab goes back");
  console.warn = warn;
  assert.equal((await app.ready()).device, "pc");
  const heard = [];
  for (const type of ["adopt", "over", "leave", "select"]) app.on(type, (...args) => heard.push([type, ...args]));
  const tell = (detail) => target.dispatchEvent(Object.assign(new Event("anx:tabs"), { detail }));
  tell({ type: "over", tab: { kind: "desktop", device: "pc" }, x: 12 });
  tell({ type: "adopt", tab: { kind: "desktop", device: "pc" }, x: 12, from: "view-3" });
  tell({ type: "adopt", tab: { kind: "nonsense" } });
  tell({ type: "select", key: "k" });
  assert.deepEqual(heard.map((h) => h[0]), ["over", "adopt", "select"]);
  assert.deepEqual(heard[1][2], { x: 12, from: "view-3" });
});

test("one window for terminals and desktops: every page goes through it, no page moves windows itself", () => {
  const strip = read("ui/tab-strip.js"), terminal = read("ui/terminal.js"), desktop = read("local/desktop.js");
  assert.doesNotMatch(strip, /window\.open|screenX/);
  for (const page of [terminal, desktop]) {
    assert.match(page, /tabWindow\(page, \{ embedded: true/);
    assert.doesNotMatch(page, /window\.open\(|setPointerCapture|pointermove/);
  }
  assert.match(read("local/entry.js"), /mountLocalViewer/);
  assert.match(read("console/entry.js"), /mountViewer\(route, \{ terminal:/);
  // a moved terminal keeps its session (term_sessions.py) and says so before its page goes
  assert.match(terminal, /tell\(\{ type: "hold" \}\)/);
  const web = fs.readFileSync(path.join(ROOT, "agent_nexus/web.py"), "utf8");
  assert.match(web, /terminal_sessions\.get\(taken, device_id\)/);
});
