"use strict";
// The slash-command menu's pure parts (ui/slash-menu.js, docs/agent-chat.md §20): parsing the composer, merging the
// device's catalog with the CLI's own list, matching, and what sending does per handling mode.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/ui/slash-menu.js")).href);

const rec = (name, action, extra = {}) => ({ name, label: `/${name}`, description: "", hint: "", source: "builtin", scope: null, action, target: null, reason: null, id: null, insert: null, ...extra });
const CODEX = [
  rec("model", "local", { target: "model", hint: "[模型]" }),
  rec("new", "local", { target: "new" }),
  rec("init", "expand", { id: "codex:builtin:init" }),
  rec("compact", "unsupported", { reason: "codex exec 没有压缩指令" }),
  rec("prompts:fix", "expand", { source: "file", scope: "project", id: "codex:project:prompts:fix", hint: "<issue>" }),
  rec("deploy", "pass", { source: "skill", scope: "user", label: "$deploy", insert: "$deploy " }),
];

test("a path or text is never a command; // sends a literal /", async () => {
  const { parseCommandLine, routeCommand } = await load();
  assert.equal(parseCommandLine("hello /new", CODEX), null);
  assert.equal(parseCommandLine("/home/user/x 帮我看看", CODEX), null);
  assert.deepEqual(routeCommand("/home/user/x 帮我看看", CODEX), { type: "message", text: "/home/user/x 帮我看看" });
  // "//x" is text: a zero-width space keeps the CLI from running /x itself (even a command greyed or mapped here)
  assert.deepEqual(routeCommand("//new", CODEX), { type: "message", text: "\u200b/new" });
  const claude = [rec("config", "unsupported", { reason: "设置" }), rec("model", "local", { target: "model" })];
  for (const typed of ["//config", "//model opus", "//compact now"]) {
    const route = routeCommand(typed, claude);
    assert.equal(route.type, "message");
    assert.ok(!route.text.startsWith("/") && route.text.trimStart() === route.text && route.text.slice(1) === typed.slice(1), route.text);
  }
  assert.deepEqual(routeCommand("//home/user/x 看看", CODEX), { type: "message", text: "/home/user/x 看看" });   // a path stays as typed
  assert.deepEqual(routeCommand("/unknown thing", CODEX), { type: "message", text: "/unknown thing" });
  const parsed = parseCommandLine("/model  gpt-5 high", CODEX);
  assert.equal(parsed.name, "model");
  assert.equal(parsed.args, "gpt-5 high");
  assert.equal(parseCommandLine("/MODEL", CODEX).entry.name, "model");
});

test("each handling mode routes the way the menu says", async () => {
  const { routeCommand } = await load();
  assert.deepEqual((({ type, target, args }) => ({ type, target, args }))(routeCommand("/model gpt-5", CODEX)), { type: "local", target: "model", args: "gpt-5" });
  const init = routeCommand("/init", CODEX);
  assert.equal(init.type, "expand");
  assert.deepEqual(init.command, { id: "codex:builtin:init", args: "" });
  assert.equal(init.shown, "/init");
  const fix = routeCommand("/prompts:fix  login bug", CODEX);
  assert.deepEqual(fix.command, { id: "codex:project:prompts:fix", args: "login bug" });
  assert.equal(fix.scope, "project");
  assert.equal(fix.shown, "/prompts:fix login bug");
  const off = routeCommand("/compact now", CODEX);
  assert.equal(off.type, "unsupported");
  assert.match(off.reason, /压缩/);
  assert.deepEqual((({ type, text }) => ({ type, text }))(routeCommand("/deploy to prod", CODEX)), { type: "pass", text: "$deploy to prod" });
  const claude = [rec("compact", "pass", { hint: "[说明]" })];
  assert.deepEqual((({ type, text }) => ({ type, text }))(routeCommand("/compact keep the API notes", claude)), { type: "pass", text: "/compact keep the API notes" });
  assert.equal(routeCommand("/x", [rec("x", "expand")]).type, "unsupported");   // no handle: nothing to expand
  assert.equal(routeCommand("/x", [rec("x", "api")]).type, "unsupported");
});

test("the CLI's live list replaces the passed-through entries; our mappings stay", async () => {
  const { mergeCatalog } = await load();
  const base = [
    rec("model", "local", { target: "model" }), rec("effort", "local", { target: "effort" }), rec("config", "unsupported", { reason: "settings" }),
    rec("compact", "pass", { description: "压缩" }), rec("usage", "pass"),
    rec("fix", "pass", { source: "file", scope: "user", description: "Fix it" }),
  ];
  const merged = mergeCatalog(base, { source: "cli", names: ["compact", "model", "effort", "config", "fix", "pr-comments", "pdf", "mcp__gh__pr"], skills: ["pdf"] });
  const by = Object.fromEntries(merged.map((c) => [c.name, c]));
  assert.equal(by.model.action, "local");
  assert.equal(by.effort.action, "local");   // never forwarded: it would change the user's saved settings
  assert.equal(by.config.action, "unsupported");
  assert.equal(by.compact.description, "压缩");
  assert.equal(by.usage, undefined);          // a built-in pass the CLI did not announce
  assert.equal(by.fix.description, "Fix it");
  assert.equal(by["pr-comments"].action, "pass");
  assert.equal(by.pdf.source, "skill");
  assert.equal(merged.filter((c) => c.name === "model").length, 1);

  const gemini = [rec("model", "local", { target: "model" }), rec("about", "pass", { source: "acp" }), rec("help", "pass", { source: "acp" }), rec("compress", "unsupported", { reason: "x" }), rec("t", "expand", { source: "file", scope: "user", id: "gemini:user:t" })];
  const live = mergeCatalog(gemini, { source: "acp", items: [{ name: "memory", description: "Mem", hint: "show" }, { name: "model", description: "theirs" }, { name: "bad name" }] });
  const g = Object.fromEntries(live.map((c) => [c.name, c]));
  assert.equal(g.about, undefined);
  assert.equal(g.memory.hint, "show");
  assert.equal(g.model.action, "local");
  assert.equal(g.t.action, "expand");
  assert.equal(g["bad name"], undefined);
});

test("an older device without agent_commands still gets our own commands", async () => {
  const { mergeCatalog, LOCAL_FALLBACK, routeCommand } = await load();
  const list = mergeCatalog([], null);
  assert.deepEqual(list.map((c) => c.name), LOCAL_FALLBACK.map((c) => c.name));
  assert.equal(routeCommand("/new", list).type, "local");
  assert.equal(routeCommand("/compact", list).type, "message");
});

test("matching: name prefix first, groups in menu order, greyed last", async () => {
  const { matchCommands, commandGroup } = await load();
  const names = matchCommands(CODEX, "").map((c) => c.name);
  assert.equal(names.at(-1), "compact");
  assert.ok(names.indexOf("init") < names.indexOf("model"));   // 本 CLI 指令 before Agent Nexus
  assert.deepEqual(matchCommands(CODEX, "fi").map((c) => c.name), ["prompts:fix"]);
  assert.deepEqual(matchCommands(CODEX, "mo").map((c) => c.name), ["model"]);
  assert.deepEqual(matchCommands([rec("cost", "pass"), rec("status", "local"), rec("stop", "local")], "st").map((c) => c.name), ["status", "stop"]);
  assert.deepEqual(matchCommands([rec("cost", "pass"), rec("new", "local")], "os").map((c) => c.name), ["cost"]);
  assert.equal(commandGroup(CODEX[4]), "custom");
  assert.equal(commandGroup(rec("pdf", "pass", { source: "skill" })), "live");
});

test("the menu opens only while the caret is in a leading /word", async () => {
  const { slashState } = await load();
  assert.deepEqual(slashState("/mo", 3), { query: "mo", word: "mo" });
  assert.equal(slashState("/model gpt", 10), null);
  assert.deepEqual(slashState("/model gpt", 3), { query: "model", word: "model" });
  assert.equal(slashState("//x", 3), null);
  assert.equal(slashState("hi /x", 5), null);
});
