"use strict";
// The 项目 page's pure logic (ui/project-model.js, docs/projects.md §7.1, §12): @ mentions (the cases the gateway's
// parse_mentions passes too), the route, receipts and member tags.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const load = () => import(pathToFileURL(path.join(UI, "project-model.js")).href);
const CASES = JSON.parse(fs.readFileSync(path.join(__dirname, "project_mentions_cases.json"), "utf8")).cases;

test("parseMentions passes every shared mention case", async () => {
  const { parseMentions } = await load();
  assert.ok(CASES.length >= 10);
  for (const c of CASES) assert.deepEqual(parseMentions(c.text, c.members), c.expect, c.name);
  // members may be given as {name}
  assert.deepEqual(parseMentions("@后端 看下", [{ name: "后端" }]), { names: ["后端"], all: false, owner: false });
  assert.deepEqual(parseMentions(null, ["后端"]), { names: [], all: false, owner: false });
});

test("projectWant and projectHref round-trip (the default tab is left out)", async () => {
  const { projectWant, projectHref } = await load();
  const want = (hash) => {
    const [p, search = ""] = hash.replace(/^#/, "").split("?");
    const id = p.split("/")[2];
    return projectWant(id ? decodeURIComponent(id) : null, new URLSearchParams(search));
  };
  assert.equal(projectHref({}), "#/projects");
  assert.equal(projectHref({ id: "p-1" }), "#/projects/p-1");
  assert.equal(projectHref({ id: "p-1", tab: "settings" }), "#/projects/p-1?tab=settings");
  assert.equal(projectHref({ id: "p-1", tab: "docs", doc: "plan" }), "#/projects/p-1?doc=plan", "a document implies 文档");
  assert.equal(projectHref({ id: "p-1", msg: "m9" }), "#/projects/p-1?msg=m9");
  assert.equal(projectHref({ id: "p 1/x" }), "#/projects/p%201%2Fx");
  for (const state of [{ id: "p-1", tab: "chat", doc: null, msg: null }, { id: "p-1", tab: "settings", doc: null, msg: null },
    { id: "p-1", tab: "docs", doc: "plan", msg: null }, { id: "p-1", tab: "docs", doc: null, msg: null }, { id: "p-1", tab: "chat", doc: null, msg: "m9" }]) {
    assert.deepEqual(want(projectHref(state)), state, JSON.stringify(state));
  }
  assert.deepEqual(projectWant(null, new URLSearchParams("")), { id: null, tab: "chat", doc: null, msg: null });
  assert.equal(projectWant("p", new URLSearchParams("tab=bogus")).tab, "chat");
  assert.equal(projectWant("p", new URLSearchParams("doc=memory")).tab, "docs");
});

test("mentionState finds the @ word at the caret, never inside a word or code", async () => {
  const { mentionState } = await load();
  assert.deepEqual(mentionState("@", 1), { start: 0, end: 1, query: "" });
  assert.deepEqual(mentionState("你好 @后", 5), { start: 3, end: 5, query: "后" });
  assert.deepEqual(mentionState("hi @fr there", 6), { start: 3, end: 6, query: "fr" });
  assert.equal(mentionState("mail a@b", 8), null, "an e-mail address");
  assert.equal(mentionState("@后端 好", 5), null, "past the space");
  assert.equal(mentionState("`@后`", 3), null, "inline code");
  assert.equal(mentionState("没有", 2), null);
  assert.deepEqual(mentionState("@前", undefined), { start: 0, end: 2, query: "前" }, "no caret: the end");
});

test("insertMention and removeMention keep the text and the chips in step", async () => {
  const { insertMention, removeMention, mentionState } = await load();
  const typed = "请 @后";
  assert.deepEqual(insertMention(typed, mentionState(typed, typed.length), "后端"), { text: "请 @后端 ", caret: 6 });
  assert.deepEqual(insertMention("说明 @ 一下", mentionState("说明 @ 一下", 4), "前端"), { text: "说明 @前端 一下", caret: 7 });
  assert.deepEqual(insertMention("你好", null, "前端"), { text: "你好 @前端 ", caret: 7 });
  assert.equal(removeMention("@后端 @前端 看看", "后端"), "@前端 看看");
  assert.equal(removeMention("@所有人 开会 @all", "all"), "开会 ");
  assert.equal(removeMention("`@后端` 和 @后端 呢", "后端"), "`@后端` 和 呢", "code stays");
  assert.equal(removeMention("a@后端", "后端"), "a@后端", "not a mention");
});

test("recipients: @所有人 wins, names map to member ids, one active member is the default", async () => {
  const { parseMentions, recipientsFor, defaultRecipients } = await load();
  const members = [{ id: "a", name: "后端", state: "active" }, { id: "b", name: "Front", state: "active" }, { id: "c", name: "旧", state: "left" }];
  assert.deepEqual(recipientsFor(parseMentions("@后端 @front 看下", members), members), ["m:a", "m:b"]);
  assert.deepEqual(recipientsFor(parseMentions("@所有人 @后端", members), members), ["all"]);
  assert.deepEqual(recipientsFor(parseMentions("没有人", members), members), []);
  assert.equal(defaultRecipients(members), null);
  assert.equal(defaultRecipients(members.slice(0, 1)), "后端");
  assert.equal(defaultRecipients([]), null);
  // the memory secretary is not the one member a new project's composer is addressed to
  assert.equal(defaultRecipients(members.slice(0, 1), "a"), null);
  assert.equal(defaultRecipients([...members.slice(0, 2)], "b"), "后端");
});

test("member names from session titles are valid and unique", async () => {
  const { memberNameFrom, memberNameProblem } = await load();
  assert.equal(memberNameFrom("修复 登录页!"), "修复-登录页");
  assert.equal(memberNameFrom("后端", ["后端"]), "后端2");
  assert.equal(memberNameFrom("all"), "成员");
  assert.equal(memberNameFrom(""), "成员");
  assert.equal(memberNameProblem("前端", []), "");
  assert.equal(memberNameProblem("@前端", []), "");
  assert.match(memberNameProblem("", []), /填写/);
  assert.match(memberNameProblem("a b", []), /只能包含/);
  assert.match(memberNameProblem("所有人", []), /保留/);
  assert.match(memberNameProblem("后端", ["后端"]), /已经有/);
  for (const name of ["修复-登录页", "后端2"]) assert.equal(memberNameProblem(name, []), "", name);
});

test("receipts read 已送达 n/m with what is pending or undelivered", async () => {
  const { deliverySummary, deliveryStateText } = await load();
  assert.equal(deliverySummary(null), null);
  assert.equal(deliverySummary({ total: 0 }), null);
  assert.deepEqual(deliverySummary({ taken: 2, total: 2 }), { text: "已送达 2/2", tone: "ok", pending: 0, undelivered: 0 });
  assert.deepEqual(deliverySummary({ taken: 1, queued: 1, total: 2 }), { text: "已送达 1/2 · 排队 1", tone: "", pending: 1, undelivered: 0 });
  assert.deepEqual(deliverySummary({ held: 1, skipped: 1, total: 2 }), { text: "已送达 0/2 · 暂停中 1 · 未送达 1", tone: "warn", pending: 1, undelivered: 2 });
  assert.equal(deliveryStateText({ state: "skipped", reason: "hop_limit" }), "未送达 · 连续转发已达上限");
  assert.equal(deliveryStateText({ state: "held" }), "暂停中 · 恢复后送达");
  assert.equal(deliveryStateText({ state: "taken" }), "已送达");
});

test("member tags use the 对话 page's permission words", async () => {
  const { memberAccessLabel, memberStatus } = await load();
  assert.equal(memberAccessLabel({ access: "full" }).label, "完全信任");
  assert.deepEqual(memberAccessLabel({ access: "ask", kind: "claude", access_reason: "permission_disabled" }),
    { label: "需要审批", tone: "warn", detail: "设备不允许远程完全信任" });
  assert.equal(memberAccessLabel({ access: "ask", kind: "codex" }).label, "沙箱内自动执行");
  assert.equal(memberAccessLabel({ access: "edits" }).label, "自动改文件");
  assert.equal(memberAccessLabel({ access: "refused", access_reason: "agents_remote_off" }).detail, "设备关闭了远程使用 Agent");
  assert.equal(memberAccessLabel({ state: "missing", access: "full" }).label, "会话已删除");
  assert.equal(memberAccessLabel({}).label, "待确认");
  assert.deepEqual(memberStatus({ state: "active", online: true, status: { turn: true, queued: 2 } }), ["运行中", "排队 2"]);
  assert.deepEqual(memberStatus({ state: "active", online: false, status: { waiting: "approval" } }), ["离线", "等审批"]);
  assert.deepEqual(memberStatus({ state: "active", status: { waiting: "question" } }), ["等你回答"]);
  assert.deepEqual(memberStatus({ state: "active", status: {} }), ["空闲"]);
});

test("documents: memory first, Markdown sections by ## outside fences, snippets and sizes", async () => {
  const { sortDocs, mdSectionSource, snippetParts, utf8Bytes, docSections, mergeMessages, newestId } = await load();
  assert.deepEqual(sortDocs([{ slug: "a", updated_at: 1 }, { slug: "memory", updated_at: 0 }, { slug: "b", updated_at: 5 }]).map((d) => d.slug), ["memory", "b", "a"]);
  const md = "# T\n\n## 目标\n一\n```\n## 不是标题\n```\n## 约定\n二\n### 小节\n";
  assert.equal(mdSectionSource(md, 0), "## 目标\n一\n```\n## 不是标题\n```\n");
  assert.equal(mdSectionSource(md, 1), "## 约定\n二\n### 小节\n");
  assert.equal(mdSectionSource(md, 2), null);
  assert.deepEqual(snippetParts("…分页用 [cursor] 还是"), [{ text: "…分页用 ", hit: false }, { text: "cursor", hit: true }, { text: " 还是", hit: false }]);
  assert.equal(utf8Bytes("a中😀"), 1 + 3 + 4);
  assert.deepEqual(docSections([{ id: "a", title: "A" }, { id: "A", title: "dup" }, { id: "", title: "x" }]).map((s) => s.id), ["a"]);
  const merged = mergeMessages([{ id: "02", v: 1 }, { id: "01" }], [{ id: "02", v: 2 }, { id: "03" }]);
  assert.deepEqual(merged.map((m) => m.id), ["01", "02", "03"]);
  assert.equal(merged[1].v, 2);
  assert.equal(newestId(merged), "03");
  assert.equal(newestId([]), null);
});

test("the 对话 page's project chip claims a mode only for a live run", async () => {
  const { projectPermissionChip } = await load();
  const label = (m) => ({ ask: "需要审批", edits: "自动改文件" })[m] || m;
  // a closed member session: no mode claimed, whatever the project or the device
  assert.deepEqual(projectPermissionChip(null), { full: false, label: "权限由项目设置" });
  assert.deepEqual(projectPermissionChip(null, { gateOff: true }), { full: false, label: "权限由项目设置 · 设备不允许远程完全信任" });
  // a live run: its real mode
  assert.deepEqual(projectPermissionChip("full"), { full: true, label: "完全信任（项目）" });
  assert.deepEqual(projectPermissionChip("edits", { gateOff: true, modeLabel: label }),
    { full: false, label: "自动改文件（项目） · 设备不允许远程完全信任" });
  assert.deepEqual(projectPermissionChip("ask", { modeLabel: label }), { full: false, label: "需要审批（项目）" });
});
