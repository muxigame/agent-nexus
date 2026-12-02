"use strict";
// Forks nested under the session they came from (ui/session-tree.js, docs/agent-chat.md §3).
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/ui/session-tree.js")).href);
const s = (id, extra = {}) => ({ kind: "codex", id, title: id, updated_at: 100, ...extra });
const keys = (rows) => rows.map((r) => `${"  ".repeat(r.depth)}${r.s.id}`);

test("forks nest under their parent; groups sort by the newest activity in them", async () => {
  const { sessionSections } = await load();
  const list = [s("a", { updated_at: 50 }), s("b", { updated_at: 90 }), s("a1", { forked_from: "a", updated_at: 200 }),
    s("a2", { forked_from: "a", updated_at: 60 }), s("x", { kind: "claude", forked_from: "a", updated_at: 10 })];
  const { recent } = sessionSections(list);
  // a's fork a1 is the newest: a and its forks come first; a1 before a2 (newest first); another kind never nests
  assert.deepEqual(keys(recent), ["a", "  a1", "  a2", "b", "x"]);
  assert.equal(recent[0].forks, 2);
  assert.equal(recent[1].level, 2);
  assert.equal(recent[4].hint.missing, true, "claude:a does not exist: the fork says so");
});

test("a detached fork stays at the top level and names its parent", async () => {
  const { sessionSections, forkMenuItems } = await load();
  const list = [s("a"), s("a1", { forked_from: "a", detached: true })];
  const { recent } = sessionSections(list);
  assert.deepEqual(keys(recent).sort(), ["a", "a1"], "both top level");
  assert.ok(recent.every((r) => r.depth === 0));
  const fork = recent.find((r) => r.s.id === "a1");
  assert.equal(fork.hint.text, "分叉自 a");
  const all = new Map(list.map((x) => [`${x.kind}:${x.id}`, x]));
  assert.deepEqual(forkMenuItems(fork.s, { nested: false, all }).map((i) => [i.action, !!i.disabled]), [["attach", false], ["parent", false]]);
  assert.deepEqual(forkMenuItems(list[1], { nested: false, all: new Map() }).map((i) => [i.action, !!i.disabled]), [["attach", true]]);
  assert.deepEqual(forkMenuItems({ ...list[1], detached: false }, { nested: true, all }).map((i) => i.action), ["detach", "parent"]);
  assert.deepEqual(forkMenuItems(s("plain"), { nested: false, all }), []);
});

test("an orphan fork, a filtered-out parent and an archived parent leave the fork at the top level with a hint", async () => {
  const { sessionSections } = await load();
  const parent = s("p", { title: "原会话" });
  const fork = s("f", { forked_from: "p" });
  const all = new Map([["codex:p", parent], ["codex:f", fork]]);
  let { recent } = sessionSections([fork], { all });
  assert.equal(recent[0].hint.text, "分叉自 原会话（原会话不在筛选里）");
  ({ recent } = sessionSections([fork], { all: new Map([["codex:f", fork]]) }));
  assert.match(recent[0].hint.text, /原会话已删除/);
  const archivedParent = { ...parent, archived: true };
  const sections = sessionSections([archivedParent, fork], { all: new Map([["codex:p", archivedParent], ["codex:f", fork]]) });
  assert.deepEqual(keys(sections.recent), ["f"]);
  assert.deepEqual(keys(sections.archived), ["p"]);
  assert.match(sections.recent[0].hint.text, /原会话已归档/);
});

test("a pinned fork stays among the pins; a pinned parent keeps its forks under it", async () => {
  const { sessionSections } = await load();
  const list = [s("a"), s("a1", { forked_from: "a", pinned: true }), s("b", { pinned: true }), s("b1", { forked_from: "b" })];
  const { pinned, recent } = sessionSections(list);
  assert.deepEqual(keys(pinned).sort(), ["  b1", "a1", "b"].sort());
  assert.equal(pinned.find((r) => r.s.id === "a1").hint.text, "分叉自 a");
  assert.deepEqual(keys(recent), ["a"]);
});

test("forks of forks nest recursively; the indent stops at 3 levels; cycles are broken", async () => {
  const { sessionSections, MAX_INDENT } = await load();
  const chain = [s("r"), s("f1", { forked_from: "r" }), s("f2", { forked_from: "f1" }), s("f3", { forked_from: "f2" }), s("f4", { forked_from: "f3" })];
  const { recent } = sessionSections(chain);
  assert.deepEqual(recent.map((r) => r.depth), [0, 1, 2, 3, MAX_INDENT]);
  assert.deepEqual(recent.map((r) => r.level), [1, 2, 3, 4, 5]);
  const loop = sessionSections([s("x", { forked_from: "y" }), s("y", { forked_from: "x" })]).recent;
  assert.equal(loop.length, 2, "both still listed");
  assert.equal(loop.filter((r) => r.depth === 0).length, 1);
});

test("collapsed parents hide their forks, except during a search or when the open session is one of them", async () => {
  const { sessionSections } = await load();
  const list = [s("a"), s("a1", { forked_from: "a" }), s("a2", { forked_from: "a1" })];
  const collapsed = { "codex:a": true };
  let { recent } = sessionSections(list, { collapsed });
  assert.deepEqual(keys(recent), ["a"]);
  assert.equal(recent[0].collapsed, true);
  assert.equal(recent[0].forks, 2, "the 「N 个分叉」 line counts every level a fold hides");
  assert.equal(recent[0].forced, null);
  ({ recent } = sessionSections(list, { collapsed, expandAll: true }));
  assert.equal(recent.length, 3);
  assert.equal(recent[0].forced, "search", "a search holds every parent open: its toggle can't fold it");
  ({ recent } = sessionSections(list, { collapsed, openKey: "codex:a2" }));
  assert.equal(recent.length, 3, "the open session's ancestors open");
  assert.deepEqual(recent.map((r) => r.forced), ["open", "open", null]);
  ({ recent } = sessionSections(list, { openKey: "codex:a" }));
  assert.equal(recent[0].forced, null, "the open parent itself can still fold its forks");
});

test("放回原会话 says why it is off", async () => {
  const { forkMenuItems } = await load();
  const fork = s("a1", { forked_from: "a", detached: true });
  const why = (parent, extra = {}) => forkMenuItems({ ...fork, ...extra },
    { nested: false, all: new Map(parent ? [["codex:a", parent]] : []) }).find((i) => i.action === "attach").title || null;
  assert.equal(why(null), "原会话不在列表里");
  assert.equal(why(s("a", { hidden: true })), "原会话不在列表里");
  assert.equal(why(s("a", { archived: true })), "原会话已归档");
  assert.equal(why(s("a"), { archived: true }), "这个分叉已归档");
  assert.equal(why(s("a"), { pinned: true }), "置顶的会话显示在置顶里");
  assert.equal(why(s("a", { archived: true }), { archived: true }), null);
});
