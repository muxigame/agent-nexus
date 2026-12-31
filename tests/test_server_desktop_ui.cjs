"use strict";
// The server desktop's pages without a browser (agent_nexus/static/ui/sd-*.js): where windows go, what the counters
// mean, what is coloured and how a schedule reads. What the operations answer is in tests/test_sysdesk.py.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const read = (name) => fs.readFileSync(path.join(UI, name), "utf8");
/** ``names`` of a page module whose imports are not needed for them. */
function take(file, ...names) {
  const source = read(file).replace(/^import [^;]*;$/gm, "").replace(/^export (?=(async )?(function|const|let|class))/gm, "").replace(/^export \{[^}]*\}[^;]*;$/gm, "");
  return new Function("el", "icon", `${source}\nreturn { ${names.join(", ")} };`)(() => ({}), () => ({}));
}

test("a window snaps to halves, quarters and the whole, and stays reachable", () => {
  const { snapAt, snapRect, clampRect } = take("sd-windows.js", "snapAt", "snapRect", "clampRect");
  const area = { x: 0, y: 28, w: 1200, h: 800 };
  assert.equal(snapAt(area, 600, 400), "", "nowhere near an edge");
  assert.equal(snapAt(area, 600, 28), "max");
  const left = snapRect(area, snapAt(area, 0, 400)), corner = snapRect(area, snapAt(area, 1200, 820));
  assert.deepEqual(left, { x: 0, y: 28, w: 600, h: 800 });
  assert.deepEqual(corner, { x: 600, y: 428, w: 600, h: 400 });
  const lost = clampRect(area, { x: 5000, y: -300, w: 3000, h: 100 });
  assert.ok(lost.x < area.w && lost.y === area.y && lost.w === area.w && lost.h >= 220);
});

test("the counters become shares and rates", () => {
  const { rates } = take("sd-desk.js", "rates");
  const memory = { total: 1000, available: 250, swap_total: 0, swap_free: 0 };
  const a = { at: 10, time: 1, cpu: [[100, 1000], [50, 500]], memory, net: { eth0: [1000, 0] }, disk: { vda: [0, 0] } };
  const b = { at: 12, time: 3, cpu: [[150, 1200], [50, 600]], memory, net: { eth0: [5000, 200], eth1: [9e9, 9e9] }, disk: { vda: [0, 4096] } };
  const first = rates(null, a), now = rates(a, b);
  assert.equal(first.cpu, 0);
  assert.equal(now.cpu, 25);
  assert.deepEqual(now.cores, [0]);
  assert.equal(now.memory, 75);
  assert.deepEqual(now.net, [2000, 100], "an interface that just came up is no burst");
  assert.deepEqual(now.disk, [0, 2048]);
});

test("colouring keeps every character and lets nothing through as markup", () => {
  const { paint, language } = take("sd-paint.js", "paint", "language");
  const text = (html) => html.replace(/<\/?span[^>]*>/g, "").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&");
  const samples = { "a.py": 'def f(x):  # <b>\n    return "<img src=x>" + \'&amp;\'\n', "a.js": "const a = `<${b}>`; // </span><script>\n", "nginx.conf": "server { listen 80; } # <x>\n", "a.json": '{"a": "<i>", "b": 1}\n', "a.sh": "echo \"$HOME\" && cat <<EOF\n<a>\nEOF\n", "a.html": "<div class=\"x\">&nbsp;</div>\n", "Dockerfile": "FROM a:1 # <b>\n" };
  for (const [name, source] of Object.entries(samples)) {
    const html = paint(source, language(name, source));
    assert.equal(text(html), source, name);
    assert.ok(!/<(?!\/?span\b)/.test(html), `${name}: only spans`);
  }
});

test("a schedule reads as a sentence, and as itself when it has none", () => {
  const { spoken } = take("sd-tasks.js", "spoken");
  const cases = { "0 3 * * *": "每天 03:00", "*/10 * * * *": "每 10 分钟", "* * * * *": "每分钟", "30 8 * * 1-5": "工作日 08:30", "5 0 1 * *": "每月 1 日 00:05", "@reboot": "开机时", "0 0 1 1 *": "0 0 1 1 *", "1,31 * * * *": "1,31 * * * *" };
  for (const [when, words] of Object.entries(cases)) assert.equal(spoken(when), words);
});

test("a paste means the computer's files, what was copied on the server, or nothing", () => {
  const { meaning, brought } = take("sd-clip.js", "meaning", "brought");
  const clip = { id: "x", device: "a", paths: ["/srv/a.txt", "/srv/dir"], text: "/srv/a.txt\n/srv/dir", wrote: true };
  const got = (files = [], text = "") => ({ files: files.map((name) => ({ name })), trees: null, text });
  assert.equal(meaning(null, got(["x"])), "files");
  assert.equal(meaning(clip, got(["x"])), "files", "copied on the computer since");
  assert.equal(meaning(clip, got([], "/srv/a.txt\r\n/srv/dir")), clip, "Windows ends lines its own way");
  assert.equal(meaning(clip, got([], "words")), null, "a text was copied since");
  assert.equal(meaning({ ...clip, wrote: false }, got([], "words")).device, "a", "the browser kept the page off the clipboard: no telling");
  assert.equal(meaning(clip, null), clip, "the browser would not say");
  assert.equal(meaning(null, null), null);
  assert.equal(meaning(null, got([], "words")), null);
  // the client knows what the computer's clipboard holds
  const shared = { id: "t1", shared: true, device: "a", paths: ["/srv/a.txt"], move: true };
  assert.equal(meaning(shared, null, { kind: "files", id: "t1", device: "a", paths: ["/srv/a.txt"] }), shared, "cut there, and still what is on the clipboard");
  assert.deepEqual(meaning(shared, got(["b"]), { kind: "files", id: "", device: "", paths: ["C:\\b"] }), { device: "", paths: ["C:\\b"], move: false, root: false, from: "" }, "copied on the computer since: its own files, folders too");
  assert.equal(meaning(null, null, { kind: "files", id: "t2", device: "z", paths: ["/z"] }).device, "z", "copied on a third computer");
  assert.equal(meaning(shared, got([], "words"), { kind: "text" }), null);
  assert.equal(meaning(shared, got(["image.png"]), { kind: "image" }), "files", "a picture");
  assert.equal(meaning(clip, got([], clip.text), { kind: "text" }), clip, "what only the administrator reads is not on the clipboard but as text");
  const picture = { name: "image.png", type: "image/png" }, now = new Date(2026, 11, 31, 9, 5, 7);
  globalThis.File ??= class { constructor(parts, name) { this.name = name; } };
  assert.equal(brought({ files: [picture], items: [], getData: () => "" }, now).files[0].name, "图片 2026-12-31 09.05.07.png");
  assert.equal(brought({ files: [{ name: "a.png" }], items: [], getData: () => "t" }, now).files[0].name, "a.png");
  const entry = (isDirectory) => ({ kind: "file", webkitGetAsEntry: () => ({ isDirectory }) });
  assert.equal(brought({ files: [], items: [entry(false)] }).trees, null, "plain files need no folders made");
  assert.equal(brought({ files: [], items: [entry(false), { kind: "string" }, entry(true)] }).trees.length, 2);
});

test("a folder that is brought is read to its end, empty folders too", async () => {
  const { unfold } = take("sd-clip.js", "unfold");
  const file = (name) => ({ name, isDirectory: false, file: (done) => done({ name }) });
  const folder = (name, ...rounds) => ({ name, isDirectory: true, createReader: () => ({ readEntries: (done) => done(rounds.shift() || []) }) });
  const found = await unfold([folder("d", [file("1"), folder("empty")], [file("2")]), file("top")]);
  assert.deepEqual(found.dirs, [["d"], ["d", "empty"]]);
  assert.deepEqual(found.files.map((one) => [...one.rel, one.file.name].join("/")), ["d/1", "d/2", "top"]);
});

test("a folder on the page is read again when it changed there, and only then", async () => {
  const { connectDesk } = take("sd-desk.js", "connectDesk");
  const asked = [], answers = [{ "/d": 5 }, { "/d": 5 }, { "/d": 6 }];
  globalThis.document ??= { hidden: false, addEventListener() {}, removeEventListener() {} };
  globalThis.fetch = async (_url, options) => {
    const body = JSON.parse(options.body);
    if (body.op === "sys.stats") asked.push(body.args.watch);
    return { ok: true, status: 200, json: async () => ({ ok: { at: asked.length, time: asked.length, cpu: [[1, 2]], memory: { total: 1, available: 1, swap_total: 0, swap_free: 0 }, net: {}, disk: {}, folders: answers[asked.length - 1] || { "/d": 6 } } }) };
  };
  const desk = connectDesk("a", "/api/remote/devices");
  let looked = 0;
  const stop = desk.watch("/d", () => { looked += 1; });
  desk.listed("/d", 5);
  const end = desk.stats(() => {}, 5);
  for (let i = 0; i < 200 && asked.length < 5; i += 1) await new Promise((done) => setTimeout(done, 5));
  assert.equal(looked, 1);
  assert.deepEqual(asked[0], ["/d"]);
  assert.equal(desk.touched(["/d", "/other"]).size, 1);
  assert.equal(looked, 2);
  stop();
  assert.equal(desk.touched(["/d"]).size, 0);
  end();
  desk.close();
});

test("the window of a device without a screen is a tab like the others", async () => {
  const { cleanSpec, tabKey } = await import(require("node:url").pathToFileURL(path.join(UI, "tab-layout.js")).href);
  assert.deepEqual(cleanSpec({ kind: "server", device: "box", gateway: "g", name: "Box", screen: 1, session: "a".repeat(32) }), { kind: "server", device: "box", gateway: "g", name: "Box" });
  assert.notEqual(tabKey({ kind: "server", device: "box" }), tabKey({ kind: "desktop", device: "box" }));
  assert.match(read("viewer-window.js"), /desktop\|terminal\|server/);
});

test("every application is there, and every icon it draws", () => {
  const shell = read("sd-shell.js"), icons = read("icons.js"), pictures = read("sd-icons.js");
  const apps = [...shell.matchAll(/\{ id: "([a-z]+)", name: "[^"]+", file: "(sd-[a-z]+\.js)"/g)];
  assert.ok(apps.length >= 18, String(apps.length));
  for (const [, id, file] of apps) {
    assert.match(read(file), /export function open\(win, args, shell\)|export const open\b|export (async )?function open/, file);
    assert.ok(new RegExp(`^  ${id}: \\[`, "m").test(pictures), `${id} has a picture`);
  }
  for (const file of fs.readdirSync(UI).filter((name) => /^sd-.*\.js$/.test(name))) {
    for (const [, name] of read(file).matchAll(/(?:\bicon\(|\bicon: |\bblank\(|(?:button|tool)\("[^"]*", )"([a-z0-9-]+)"/g)) assert.ok(icons.includes(`"${name}":`), `${file}: ${name}`);
  }
});
