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
