"use strict";
// The 对话 page, state keeping, context ring and notices (docs/agent-chat.md §16.1–§16.3, §16.6): pure helpers of
// ui/chat.js and ui/chat-page.js (no DOM), plus static checks of the wiring. The page itself is driven in a browser
// on docs/mockups/agent-chat.html.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const read = (rel) => fs.readFileSync(path.join(STATIC, rel), "utf8");
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

test("token counts read like the spec (872.1K / 1M)", async () => {
  const { tokenCount } = await load("ui/chat.js");
  assert.equal(tokenCount(872100), "872.1K");
  assert.equal(tokenCount(1000000), "1M");
  assert.equal(tokenCount(1500000), "1.5M");
  assert.equal(tokenCount(200000), "200K");
  assert.equal(tokenCount(999), "999");
  assert.equal(tokenCount(null), "0");
});

test("the usage ring: yellow above 80 %, red above 95 %, a count when the limit is unknown", async () => {
  const { usageView } = await load("ui/chat.js");
  const view = usageView({ used: 872100, limit: 1000000, model: "claude-opus-4-5" });
  assert.equal(view.pct, 87);
  assert.equal(view.tone, "warn");
  assert.equal(view.title, "已用 872.1K / 1M（87%）· 模型 claude-opus-4-5");
  assert.equal(usageView({ used: 500, limit: 1000 }).tone, "");
  assert.equal(usageView({ used: 800, limit: 1000 }).tone, "");          // exactly 80 % is not over it
  assert.equal(usageView({ used: 801, limit: 1000 }).tone, "warn");
  assert.equal(usageView({ used: 951, limit: 1000 }).tone, "bad");
  assert.equal(usageView({ used: 1200, limit: 1000 }).ratio > 1, true);  // over the window: the ring caps itself
  const open = usageView({ used: 48200, limit: null, model: "gpt-5.1-codex" });
  assert.equal(open.pct, null);
  assert.equal(open.title, "已用 48.2K（上限未知）· 模型 gpt-5.1-codex");
  assert.equal(usageView(null), null);
  assert.equal(usageView({}), null);
  assert.equal(usageView({ used: null, limit: 10 }), null);
});

test("API models are their own kind family", async () => {
  const { isApiKind } = await load("ui/chat.js");
  assert.equal(isApiKind("api:deepseek/deepseek-chat"), true);
  assert.equal(isApiKind("claude"), false);
  assert.equal(isApiKind(null), false);
  const chat = read("ui/chat.js");
  assert.ok(chat.includes('"API 模型"'), "the Agent picker has an API group");
});

test("#/chat URLs round-trip and 本机 is spelled `local` only in the local console", async () => {
  const { chatWant, chatHref } = await load("ui/chat-page.js");
  const q = (text) => new URLSearchParams(text);
  assert.deepEqual(chatWant(q("device=local&kind=claude&session=c-1"), { local: true }), { device: null, session: { kind: "claude", id: "c-1" } });
  assert.deepEqual(chatWant(q("device=local"), { local: false }), { device: "local" });
  assert.deepEqual(chatWant(q("kind=codex")), { kind: "codex" });
  assert.deepEqual(chatWant(q("new=1&device=pc-a")), { device: "pc-a", fresh: true });
  assert.deepEqual(chatWant(q("")), {});
  assert.equal(chatHref({ device: null, kind: "claude", session: "c 1" }, { local: true }), "#/chat?device=local&kind=claude&session=c+1");
  assert.equal(chatHref({ device: null, fresh: true }, { local: false }), "#/chat?new=1");
  assert.equal(chatHref({}), "#/chat");
  for (const [want, local] of [[{ device: "pc-a", kind: "codex", session: "x-9" }, false], [{ device: null, kind: "api:o/m", session: "a-1" }, true]]) {
    const back = chatWant(new URLSearchParams(chatHref(want, { local }).split("?")[1]), { local });
    assert.deepEqual(back, { device: want.device, session: { kind: want.kind, id: want.session } });
  }
});

test("state is kept per console under anx-chat:<console> (§16.2)", async () => {
  const { chatStore } = await load("ui/chat.js");
  const memory = new Map();
  global.localStorage = { getItem: (k) => (memory.has(k) ? memory.get(k) : null), setItem: (k, v) => memory.set(k, String(v)) };
  try {
    const store = chatStore("anx-chat:local");
    assert.deepEqual(store.read(), {});
    store.write({ device: null, draft: "草稿" });
    store.write({ sideClosed: true });
    assert.deepEqual(JSON.parse(memory.get("anx-chat:local")), { device: null, draft: "草稿", sideClosed: true });
    store.write({ sideClosed: undefined });   // undefined drops a key (how the old sideCollapsed is cleared)
    assert.deepEqual(JSON.parse(memory.get("anx-chat:local")), { device: null, draft: "草稿" });
    memory.set("anx-chat:local", "{broken");
    assert.deepEqual(store.read(), {});
  } finally {
    delete global.localStorage;
  }
  const page = read("ui/chat-page.js");
  assert.match(page, /`anx-chat:\$\{local \? "local" : `cloud:\$\{location\.origin\}`\}`/);
});

test("one chat instance per console that keeps polling while detached; hidden > 10 min pauses", async () => {
  const { PAUSE_HIDDEN_MS } = await load("ui/chat.js");
  assert.equal(PAUSE_HIDDEN_MS, 10 * 60 * 1000);
  const chat = read("ui/chat.js");
  assert.match(chat, /if \(!opts\.persistent && !root\.isConnected\) \{ destroy\(\); return false; \}/);
  assert.match(chat, /const nap = asleep\(\);/);
  const page = read("ui/chat-page.js");
  assert.match(page, /persistent: true/);
  assert.match(page, /entry\.host\.remove\(\)/);
});

test("notices are grey, once per session; warn is yellow (§16.6)", () => {
  const chat = read("ui/chat.js");
  assert.match(chat, /ev\.level === "notice"/);
  assert.match(chat, /notices\.has\(text\)/);
  assert.match(chat, /chat-error \$\{warn \? "warn" : ""\}/);
  const css = read("ui/ui.css");
  for (const rule of [".chat-notice", ".chat-error.warn", ".chat-usage.warn .chat-usage-bar", ".chat-usage.bad .chat-usage-bar", ".page.page-chat"]) assert.ok(css.includes(rule), rule);
});

test("both consoles route #/chat and the Overviews show the 对话 card instead of the chat", () => {
  for (const app of ["console/app.js", "local/app.js"]) {
    const text = read(app);
    assert.match(text, /\{ path: "\/chat", label: "对话", icon: "message-square", primary: true \}/, app);
    assert.match(text, /"\/chat": \(route\) => chatPage\(context\("对话"/, app);
    assert.ok(text.includes('import { chatPage } from "/ui/chat-page.js"'), app);
    // at most five primary entries: with 更多 the phone tab bar keeps six slots
    assert.ok((text.match(/primary: true/g) || []).length <= 5, app);
  }
  for (const overview of ["console/pages.js", "local/overview.js"]) {
    const text = read(overview);
    assert.ok(!text.includes("mountChat("), overview);
    assert.match(text, /chatCard\(\{ api: (cloud|local)AgentApi\(\), local: (true|false) \}\)/, overview);
    assert.ok(text.includes("chat.node"), overview);
  }
  assert.ok(read("ui/agent-wire.js").includes('href: "#/chat"'));
});

test("switching the run device does not carry the previous device's workdir over (e2e regression)", async () => {
  const { devicePrefs } = await load("ui/chat.js");
  const stored = { device: null, kind: "claude", workdir: "/srv/work/proj", byDevice: { local: { kind: "claude", workdir: "/srv/work/proj" } } };
  assert.deepEqual(devicePrefs(stored, "host-b"), {});                       // never used: the device's own defaults
  assert.equal(devicePrefs(stored, null).workdir, "/srv/work/proj");
  assert.equal(devicePrefs({ device: "host-b", workdir: "/b" }, "host-b").workdir, "/b");   // older state, no byDevice
  assert.deepEqual(devicePrefs({ device: "host-b", workdir: "/b" }, null), {});
  // the device was switched (top-level `device` already says host-b) but nothing was chosen there yet
  assert.deepEqual(devicePrefs({ ...stored, device: "host-b" }, "host-b"), {});
  // selectDevice reads the prefs before it re-attributes the store's top-level fields to the new device
  const src = read("ui/chat.js");
  const body = src.slice(src.indexOf("async function selectDevice("));
  assert.ok(body.indexOf("prefsFor(id)") > 0 && body.indexOf("prefsFor(id)") < body.indexOf("store.write({ device: id })"));
});


test("the settings are one chip row under the composer; a light head line replaces the toolbar band", () => {
  const chat = read("ui/chat.js");
  assert.ok(!chat.includes('"chat-bar"') && !chat.includes("chat-bar-picks") && !chat.includes("function pick("), "the old toolbar is gone");
  assert.match(chat, /const chips = el\("div", \{ class: "chat-chips", role: "toolbar", "aria-label": "对话设置" \}\)/);
  // §21: the box holds only the text and its one button; transient state above it, the settings below it
  assert.match(chat, /const composer = el\("div", \{ class: "chat-composer" \},\s*input,\s*fileInput,\s*el\("div", \{ class: "chat-composer-actions" \}, sendBtn\)\)/);
  assert.match(chat, /const composerTop = el\("div", \{ class: "chat-composer-top" \}, working, composerNote, queueRow, attRow\)/);
  assert.match(chat, /const composerFoot = el\("div", \{ class: "chat-composer-foot" \}, attachBtn, chips, chipsEnd, usageNode\)/);
  assert.match(chat, /el\("div", \{ class: "chat-composer-wrap" \}, composerTop, composer, composerFoot\)/);
  assert.ok(!chat.includes("stopBtn") && !chat.includes("chat-stop"), "no separate stop button");
  // each chip: a button with the full text as its name, reusing the existing menus
  assert.match(chat, /class: `chat-chip \$\{cls\}`, type: "button", "aria-haspopup": cls === "chat-chip-model" \? "menu" : "true", "aria-expanded": "false", title: name, "aria-label": name/);
  const panel = chat.slice(chat.indexOf("function configurationPanel("), chat.indexOf("function agentChipMark("));
  for (const action of ["deviceMenu(", "agentMenu(", "dirMenu(", "cliByModel()", "模型运行设备", "提示词预设", "临时目录"]) {
    assert.ok(panel.includes(action), action);
  }
  assert.ok(chat.includes("mount(chips, tools, perm)") && chat.includes("mount(chipsEnd, model)"));
  assert.match(chat, /agentChipMark\(status\)/, "the Agent chip shows the CLI's mark");
  assert.match(chat, /mark\.dataset\.tone = status\.tone/, "with a status dot when the CLI is not ready");
  // head line: session toggle · current title · ⋯ (the ⋯ menu keeps presets / temp dirs / 新对话; the work context
  // moved into the 目录 chip)
  assert.match(chat, /const head = el\("div", \{ class: "chat-head" \}, sideBtn, headTitle, moreBtn\)/);
  assert.match(chat, /const main = el\("section", \{ class: "chat-main", "aria-label": "对话" \}, head, ctxLine,/);
  assert.ok(panel.includes("打开提示词库") && panel.includes("工作目录"), "presets and work context are separate rows");
  assert.ok(!chat.includes("工作上下文…") && !chat.includes("contextDialog"), "no separate work-context dialog");
  const css = read("ui/ui.css");
  for (const rule of [".chat-head {", ".chat-chips {", ".chat-chip {", ".chat-chips.fade-end", ".chat-chip.danger", ".chat-setup-pop"]) assert.ok(css.includes(rule), rule);
  assert.ok(!/\.chat-bar|\.chat-pick\b/.test(css), "no leftover toolbar rules");
});

test("the composer note keeps only state that matters; key hints are in the placeholder", () => {
  const chat = read("ui/chat.js");
  const body = chat.slice(chat.indexOf("function renderComposer("), chat.indexOf("// ============================================================ the event stream"));
  assert.ok(!body.includes("kbd") && !body.includes("chat-note-keys"), "no always-visible key hints");
  assert.ok(body.includes("Enter 发送") && body.includes("Shift+Enter 换行") && body.includes("input.title"));
  assert.ok(body.includes('"将续接这个会话"'));
  assert.ok(!body.includes("不会逐项询问") && !body.includes("chat-note-danger"), "the permission shows in its chip");
  assert.match(body, /composerNote\.hidden = !composerNote\.childElementCount/);
});

test("the chat is not a card: messages on the page background, the composer is the raised surface", () => {
  const chat = read("ui/chat.js");
  assert.match(chat, /const root = el\("div", \{ class: "chat" \}, side, scrim, main\)/);
  assert.ok(!chat.includes('class: "chat card"'));
  const css = read("ui/ui.css");
  assert.match(css, /\.chat \{ --chat-side-w: 232px; --chat-col: 820px;/);
  const composer = css.slice(css.indexOf(".chat-composer {"), css.indexOf("}", css.indexOf(".chat-composer {")));
  assert.ok(composer.includes("border:") && composer.includes("box-shadow:"));
  // the skins do not give the chat back a card surface
  for (const skin of ["ui/style-pure.css", "ui/style-mica.css", "ui/style-adwaita.css"]) assert.ok(!/\.chat[\s.{,]/.test(read(skin)), skin);
});

test("the session list is open by default; only this version's collapse keeps it closed", () => {
  const chat = read("ui/chat.js");
  assert.ok(chat.includes('if ("sideCollapsed" in stored) store.write({ sideCollapsed: undefined });'), "the old preference is dropped once");
  assert.ok(chat.includes("if (stored.sideClosed === true) root.classList.add(\"side-collapsed\")"));
  assert.ok(chat.includes("store.write({ sideClosed: on })"));
  assert.ok(!/read\(\)\.sideCollapsed/.test(chat), "sideCollapsed is never read");
  // the drawer breakpoint is the same in the script and the stylesheet
  const css = read("ui/ui.css");
  assert.ok(css.includes("@container chat (max-width: 719px)") && css.includes("@container chat (min-width: 720px)"));
  assert.ok(chat.includes("root.clientWidth < 720"));
});

test("chip text ellipsizes; on wide layouts the chips shrink instead of scrolling 权限 out of view", () => {
  const chat = read("ui/chat.js");
  // a plain string value is wrapped in .truncate (text-overflow needs a block, not a bare text node in a flex box)
  assert.match(chat, /typeof value === "string" \? el\("span", \{ class: "truncate" \}, value\) : value/);
  const css = read("ui/ui.css");
  assert.ok(css.includes(".chat-chip-device, .chat-chip-agent, .chat-chip-dir { flex: 0 1 auto; min-width: 48px; }"));
  assert.ok(css.includes(".chat-chip-setup { flex: 0 1 auto; }") && css.includes(".chat-config-value { min-width: 0;"));
  // phones keep the chips at size and scroll the row sideways
  const phone = css.slice(css.indexOf("@container chat (max-width: 640px)"));
  assert.ok(phone.slice(0, phone.indexOf("\n}")).includes(".chat-chip, .chat-chip-device, .chat-chip-agent, .chat-chip-dir { flex: none;"));
});

test("a Codex session row shows its sub-agent count; the key hint is only for keyboards", () => {
  const chat = read("ui/chat.js");
  assert.match(chat, /s\.subagents > 0 \? el\("span", \{ class: "chat-sess-subagents", title: `\$\{s\.subagents\} 个子代理会话` \}, `子代理 \$\{s\.subagents\}`\) : null/);
  assert.ok(read("ui/ui.css").includes(".chat-sess-subagents {"));
  assert.ok(chat.includes('matchMedia?.("(pointer: fine)")'));
});

// ---------------------------------------------------------------- folders on any device of the network (§1 gateway)

const DEVICES = [
  { id: null, gid: "pc-self", name: "我的笔记本", online: true, self: true, workdirs: [{ name: "site", path: "/Users/me/site" }] },
  { id: "pc-win", name: "工作电脑", online: true, reachable: true, files: true, workdirs: [{ name: "billing", path: "D:\\repos\\billing" }] },
  { id: "pc-old", name: "构建机", online: false, hint: "客户端过旧或未开放 Agent", reachable: true, files: true, workdirs: [] },
  { id: "pc-nas", name: "NAS", online: false, hint: "离线", reachable: false },
];

test("the 目录 menu's other devices: everyone but the runner, with its gateway id; 本机 by its gid", async () => {
  const { contextTargets } = await load("ui/chat.js");
  // runner = 本机 (the local console's null): the others, 本机 left out
  const fromSelf = contextTargets(DEVICES, null);
  assert.deepEqual(fromSelf.map((t) => [t.id, t.call, t.online, t.agents, t.files]),
    [["pc-win", "pc-win", true, true, true], ["pc-old", "pc-old", true, false, true], ["pc-nas", "pc-nas", false, false, false]]);
  // runner = 工作电脑: 本机 is a target under its gateway id; its own ops still go to the console (call null)
  const fromWin = contextTargets(DEVICES, "pc-win");
  assert.deepEqual(fromWin[0], { id: "pc-self", call: null, self: true, name: "本机（我的笔记本）", online: true, agents: true, files: false,
    workdirs: [{ name: "site", path: "/Users/me/site" }], hint: "" });
  assert.ok(!fromWin.some((t) => t.id === "pc-win"));
  // 本机 without a gateway id (not joined): never a target; old device lists without `reachable` fall back to online
  assert.deepEqual(contextTargets([{ id: null, name: "本机", online: true, self: true }, { id: "a", name: "A", online: true }], "a"), []);
  assert.equal(contextTargets([{ id: "b", name: "B", online: true }], "a")[0].online, true);
  assert.deepEqual(contextTargets(null, null), []);
});

test("a device's folders: used here first, then its own recent folders, workspaces and registered workdirs, each once", async () => {
  const { targetFolders } = await load("ui/chat.js");
  const target = { id: "pc-win", workdirs: [{ name: "billing", path: "D:\\repos\\billing" }, { name: "ops", path: "D:\\ops" }] };
  const used = [{ device: "pc-other", workdir: "/x" }, { device: "pc-win", workdir: "D:\\repos\\infra" }];
  const dirs = { recent: ["D:\\repos\\billing", { path: "D:\\tmp" }], workspaces: [{ name: "Billing", path: "D:\\repos\\billing" }] };
  const folders = targetFolders(target, { used, dirs });
  assert.deepEqual(folders.map((f) => [f.path, f.name, f.from]), [
    ["D:\\repos\\infra", "infra", "used"], ["D:\\repos\\billing", "billing", "recent"], ["D:\\tmp", "tmp", "recent"], ["D:\\ops", "ops", "workspace"]]);
  assert.equal(targetFolders(target, { used, dirs, limit: 2 }).length, 2);
  assert.deepEqual(targetFolders({ id: "z" }).map((f) => f.path), []);
});

test("the 目录 chip reads <folder> · <device> in gateway mode, with the whole story in its title", async () => {
  const { folderChip, rememberTarget } = await load("ui/chat.js");
  const gw = folderChip({ workdir: "/Users/me/site", context: { mode: "gateway", device: "pc-win", workdir: "D:\\repos\\billing\\" }, runnerName: "本机", targetName: "工作电脑" });
  assert.deepEqual(gw, { value: "billing", device: "工作电脑", gateway: true, title: "目录：工作电脑 上的 D:\\repos\\billing\\（经网关；CLI 在 本机 上运行）" });
  assert.deepEqual(folderChip({ workdir: "/srv/app", context: { mode: "direct" }, runnerName: "X" }), { value: "app", device: "", gateway: false, title: "目录：/srv/app" });
  assert.equal(folderChip({ workdir: "", context: null, runnerName: "X" }).value, "选择目录");
  // the folders used through the gateway: newest first, each device+folder once
  let list = rememberTarget([], "a", "/1");
  list = rememberTarget(list, "b", "/2");
  list = rememberTarget(list, "a", "/1");
  assert.deepEqual(list, [{ device: "a", workdir: "/1" }, { device: "b", workdir: "/2" }]);
  assert.equal(rememberTarget(Array.from({ length: 30 }, (_, i) => ({ device: "d", workdir: `/${i}` })), "e", "/e").length, 24);
  // with the device's name, so it reads as that name while the device is not in the list
  assert.deepEqual(rememberTarget(list, "a", "/1", { name: "工作电脑" })[0], { device: "a", workdir: "/1", name: "工作电脑" });
  assert.equal(rememberTarget([], "a", "/1", { max: 0 }).length, 0);
});

test("picking a folder on another device is gateway mode; the run, the session and the stored state carry it", () => {
  const chat = read("ui/chat.js");
  const pick = chat.slice(chat.indexOf("function useTarget("), chat.indexOf("function loadTargetDirs("));
  assert.ok(pick.includes('S.context = { mode: "gateway", device: t.id, workdir: path, name: t.name }') && pick.includes("rememberTarget(usedTargets(), t.id, path, { name: t.name })"));
  assert.ok(chat.includes("function useDirect(path) {") && chat.slice(chat.indexOf("function useDirect(path) {"), chat.indexOf("function useTarget(")).includes("S.context = directContext()"));
  // send: the context goes to agent_run_open; the runner's cwd is the session's when resuming, else the hub's default
  assert.ok(chat.includes('context: gatewayCtx() ? { mode: "gateway", device: S.context.device, workdir: S.context.workdir } : { mode: "direct" }'));
  assert.ok(chat.includes('workdir: peerModel() ? "" : relocate || (gatewayCtx() ? S.session?.cwd || "" : S.workdir)'));
  // a session / run brings its context back; per-device prefs (§16.2) keep it
  const open = chat.slice(chat.indexOf("async function openSession("), chat.indexOf("function attachRun("));
  assert.ok(open.includes("adoptContext(s.context)"));
  assert.ok(chat.includes("if (run.context) adoptContext({ ...run.context, name: run.context.name || run.context_device });"));
  // the run device's folder is the session's in either mode: back in direct mode it resumes where Claude keeps it
  assert.ok(open.includes('if (s.cwd && !s.cwd_missing) S.workdir = s.scratch || isHome(s.cwd) ? "" : s.cwd;') && !open.includes("!gatewayCtx()) S.workdir"));
  const attach = chat.slice(chat.indexOf("function attachRun("), chat.indexOf("async function poll("));
  assert.ok(attach.includes('if (run.workdir) S.workdir = run.scratch || isHome(run.workdir) ? "" : run.workdir;') && attach.includes('run.mode === "gateway"'));
  assert.ok(chat.includes("adoptContext(prefs.context);") && /const prefs = \{ kind: S\.kind, workdir: S\.workdir, [^}]*context: S\.context/.test(chat));
  // offline target / gateway out of reach: blocked with a way back to the run device's folders
  const blocked = chat.slice(chat.indexOf("function blockedReason("), chat.indexOf("function renderComposer("));
  assert.ok(blocked.includes("contextProblem()") && blocked.includes("directContext()"));
  // browsing another device: its AgentHub, or files/1 for a device without agents/1
  assert.ok(chat.includes('callOp(api, "agent_dirs", params, t.call)') && chat.includes("api.files(t.id"));
  // The folder remains searchable and in the tooltip but never consumes a second line.
  assert.ok(chat.includes("title: rowTitle(sessionTitle(s), s.context, s.cwd, s.where || s.sidebarName)") && chat.includes("title: rowTitle(title, run.context, run.workdir, run.where)"));
  assert.ok(chat.includes("s.cwd, s.context?.workdir") && !chat.includes("whereText("));
});

test("without a folder the chat works in the session's own folder: no gate, no HOME default, never a project", async () => {
  const chat = read("ui/chat.js");
  const { folderChip } = await load("ui/chat.js");
  assert.match(folderChip({ workdir: "", context: null, runnerName: "X" }).title, /本会话自己的文件夹/);
  const blocked = chat.slice(chat.indexOf("function blockedReason("), chat.indexOf("function renderComposer("));
  assert.ok(!blocked.includes("先选择工作目录"), "sending without a folder is allowed");
  const def = chat.slice(chat.indexOf("function defaultDir("), chat.indexOf("function persist("));
  assert.ok(!def.includes("home") && !def.includes("roots"), "HOME is never the default folder");
  assert.ok(chat.includes("S.workdir = s.scratch || isHome(s.cwd) ? \"\" : s.cwd;") && chat.includes("!session.scratch) push(session.cwd)"));
  // an upgraded profile: the saved prefs.workdir, the Recent list and older sessions' cwd all say HOME -- none of
  // them becomes the new chat's folder
  const recent = chat.slice(chat.indexOf("function recentDirs("), chat.indexOf("function defaultDir("));
  assert.ok(recent.includes("!isHome(path)"), "HOME is dropped from the recent folders");
  assert.ok(chat.includes("if (!S.workdir || isHome(S.workdir)) S.workdir = defaultDir();"), "a remembered HOME is no folder");
  assert.ok(chat.includes('if (run.workdir) S.workdir = run.scratch || isHome(run.workdir) ? "" : run.workdir;'));
  const home = chat.slice(chat.indexOf("function isHome("), chat.indexOf("function recentDirs("));
  const isHome = new Function("S", home + "; return isHome;");
  assert.equal(isHome({ dirs: { home: "/home/u" } })("/home/u/"), true);
  assert.equal(isHome({ dirs: { home: "/home/u" } })("/home/u/proj"), false);
  assert.equal(isHome({ dirs: { home: "C:\\Users\\U" } })("c:\\users\\u\\"), true);
  assert.equal(isHome({ dirs: null })("/home/u"), false);
  // The tooltip shows the target and keeps a scratch folder's private path out of the list.
  const where = chat.slice(chat.indexOf("function rowTitle("), chat.indexOf("  // §3 待回答: the Agent"));
  const title = new Function("targetName", where + "; return rowTitle;")(() => "Mac");
  assert.equal(title("A", null, "/scratch", "会话文件夹"), "A\n会话文件夹");
  assert.equal(title("A", { mode: "gateway", device: "m", workdir: "/docs" }, "/scratch"), "A\n经网关操作 Mac 上的 /docs");
});

test("the 目录 menu redraws only a device's folder list, so typing and focus survive its folders arriving", () => {
  const chat = read("ui/chat.js");
  const menu = chat.slice(chat.indexOf("function dirMenu("), chat.indexOf("function browseDirs("));
  const section = menu.slice(menu.indexOf("const section = (t) => {"), menu.indexOf("const info = agentInfo();"));
  const paint = section.slice(section.indexOf("const paint = () => {"));
  assert.ok(paint.includes("mount(list,") && !paint.includes("mount(box"), "only the list is remounted");
  assert.ok(!paint.includes("pathField") && !paint.includes('"chat-dir-dev-head"'), "head and field are built once");
  assert.ok(paint.includes("document.activeElement") && paint.includes("dataset.path"), "a focused folder row keeps its place");
  assert.ok(section.includes('"aria-controls": fieldId') && section.includes("id: fieldId"), "the 输入路径 toggle names its field");
  // offline devices with their reasons as text; a jump to the other devices; agent_dirs errors are shown
  assert.ok(menu.includes("不可用：") && menu.includes("（${t.hint || \"离线\"}）") && !menu.includes('title: offline.map'));
  assert.ok(menu.includes("chat-dir-jump") && menu.includes("读不到这台设备的目录"));
  // the device list refresh keeps the folder lists (60 s throttle), dropping devices that went offline
  assert.ok(!chat.includes("targetDirs.clear()"));
  // the gateway out of reach is said directly, not through the devices note's pitch
  const problem = chat.slice(chat.indexOf("function contextProblem("), chat.indexOf("function adoptContext("));
  assert.ok(problem.includes("连不上网关") && !problem.includes("S.devicesNote}"));
  const css = read("ui/ui.css");
  assert.ok(/\.chat-ctx-run \{ display: none; \}/.test(css) && css.includes(".chat-ctx-target {"), "phones: the folder always shows");
});

test("both consoles give the chat what the gateway folders need", () => {
  const wire = read("ui/agent-wire.js");
  assert.ok(wire.includes('self.gid = me.device_id'), "本机's gateway id (local console)");
  assert.equal((wire.match(/\.\.\.targetFacts\(d, /g) || []).length, 2, "reachable / workdirs / files in both device lists");
  assert.ok(wire.includes('files: listFiles("/api/devices")') && wire.includes('files: listFiles("/api/remote/devices")'));
  const css = read("ui/ui.css");
  for (const rule of [".chat-chip-dir.via {", ".chat-dir-dev-head {", ".chat-ctx.warn {"]) assert.ok(css.includes(rule), rule);
  assert.ok(!css.includes(".chat-ctx-choices") && !css.includes(".chat-ctx-browse"), "the old dialog's rules are gone");
});

// §18: attachments
test("attachments: pasted screenshots get a dated name, chunks encode like Buffer", async () => {
  const { pastedName, toB64 } = await load("ui/chat.js");
  const at = new Date(2026, 10, 28, 9, 5, 7);
  assert.equal(pastedName({ name: "image.png", type: "image/png" }, at), "截图-20261128-090507.png");
  assert.equal(pastedName({ name: "", type: "image/jpeg" }, at), "截图-20261128-090507.jpg");
  assert.equal(pastedName({ name: "设计稿.png", type: "image/png" }, at), "设计稿.png");
  assert.equal(pastedName({ name: "", type: "application/pdf" }, at), "file");
  const bytes = new Uint8Array(300000).map((_, i) => (i * 7) & 255);
  assert.equal(toB64(bytes), Buffer.from(bytes).toString("base64"));
  assert.equal(toB64(new Uint8Array(0)), "");
});

test("attachments are uploaded through agent_attach_* and sent with the message", () => {
  const chat = read("ui/chat.js");
  for (const op of ["agent_attach_begin", "agent_attach_put", "agent_attach_drop"]) assert.ok(chat.includes(`"${op}"`), op);
  assert.ok(/sendParams\.attachments = files\.map/.test(chat) && /params\.attachments = files\.map/.test(chat), "both send paths pass the paths");
  assert.ok(chat.includes("S.caps?.attachments"), "the paperclip only where the device's AgentHub takes attachments");
  assert.ok(chat.includes('addEventListener("paste"') && chat.includes('addEventListener("drop"'), "paste and drag & drop");
  assert.ok(/case "user": return \(\) => userNode\(ev\.text, ev\.attachments, ev\.expanded, ev\.origin, ev\.origin_meta\)/.test(chat), "a rebuilt user block keeps its attachments");
  // the owner's answer the run's device sent as a turn (docs/agent-chat.md §10): marked as such, live and rebuilt
  assert.ok(chat.includes('origin === "mail"') && chat.includes("已作为新的一轮发给 Agent"));
  // a queued message that met that turn (busy) goes back to the front quietly, no "没有发出去"
  // the card's toast promises a turn only where one comes (mailbox.ask_answer `reaches`)
  assert.ok(chat.includes('result?.reaches === "next_call"') && chat.includes('result?.reaches === "offline"'));
  const busy = chat.match(/\} catch \(error\) \{\s*if \(queued && error\.code === "busy"\) \{([\s\S]*?)\n      \}\n      setRunState\("idle"\);/);
  assert.ok(busy, "the busy case is handled before the catch marks the run idle");
  assert.ok(/requeue\(queued, ""\);/.test(busy[1]) && /return;\s*$/.test(busy[1]));
  // review: setting "idle" there pumped the queue at once, which met "busy" again -- a resend loop for the whole
  // mail turn. The run is busy; the queue goes on at that turn's end (or once, later, if the poll saw it end)
  assert.ok(!busy[1].includes('setRunState("idle")') && busy[1].includes('setRunState("running")'));
  assert.ok(/if \(!isBusy\(\)\) setTimeout\(pumpQueue, 1000\)/.test(busy[1]) && !/setTimeout\(pumpQueue, 0\)/.test(busy[1]));
  // thumbnails are data: URLs (the cloud console's CSP has no blob: images); never a blob opened as a page
  assert.ok(!/createObjectURL\(item\.file\)/.test(chat));
  // the stage is the conversation's (a saved session's stage is that session's own folder): another session or a
  // new chat asks for its own (review: session A's folder reused by session B, then deleted)
  const clear = chat.slice(chat.indexOf("function clearAtts("), chat.indexOf("function renderAtts("));
  assert.ok(clear.includes("stage: null, stageKey: null, staging: null, stagingKey: null"), clear);
});

test("a session whose folder is gone: 选择新目录续接 only where the CLI can move (§19)", () => {
  const chat = read("ui/chat.js");
  assert.ok(chat.includes('supports?.relocate === true'));
  assert.ok(chat.includes("选择新目录续接") && chat.includes("在其他目录新开对话"));
  assert.ok(chat.includes('workdir: peerModel() ? "" : relocate ||'), "the picked folder is the run's workdir, the resume id unchanged");
  assert.ok(chat.includes("relocateTo: null"), "a new chat / another session forgets the picked folder");
});

test("the 目录 chip of a session whose folder is gone picks the folder to continue in (review: chip did nothing)", () => {
  const chat = read("ui/chat.js");
  const use = chat.slice(chat.indexOf("function useDirect("), chat.indexOf("function useTarget("));
  assert.ok(/if \(S\.session\?\.cwd_missing && !S\.rid\) \{\s*if \(canRelocate\(S\.session\.kind\)\) S\.relocateTo = path;\s*else newChat\(\);/.test(use), use);
  assert.ok(chat.includes("（已不存在）") && chat.includes("const goneDir"), "the chip names the missing folder, not a leftover one");
});

test("the document stays bounded while the user reads above or after 显示更早 (review: DOM grew without limit)", () => {
  const chat = read("ui/chat.js");
  assert.ok(chat.includes("DOM_HARD = DOM_KEEP + PAGE * 2"));
  const trim = chat.slice(chat.indexOf("function trimStream()"), chat.indexOf("function remake("));
  assert.ok(!/if \(!stick\) return;/.test(trim), "trimStream also runs when not stuck to the bottom");
  assert.ok(trim.includes("getBoundingClientRect().bottom < line") && trim.includes("scroller.scrollTop +="), "only blocks above the view, the view kept in place");
  assert.ok(/function holdBack\(ev\)[\s\S]*needsUser\(ev\)[\s\S]*DOM_HARD/.test(chat), "new blocks wait in `newer` past the cap; approvals never do");
  assert.ok(chat.includes("有 ${newer.length} 条新内容") && /function flushNewer\(\)/.test(chat));
  const earlier = chat.slice(chat.indexOf("function showEarlier()"), chat.indexOf("function keepOpen("));
  assert.ok(earlier.includes("stream.childElementCount > DOM_HARD") && earlier.includes("newer.unshift"), "显示更早 keeps the total capped");
  assert.ok(/function pushOlder\(moved\)[\s\S]*older\.splice\(lo, 0, entry\)/.test(chat), "a block kept in place sorts back by entry.n");
});

test("every sent attachment has a download button; source files preview as text", () => {
  const chat = read("ui/chat.js");
  const chip = chat.slice(chat.indexOf("function attChip("), chat.indexOf("function assistantNode("));
  assert.ok(!/text \? el\("button", \{ class: "chat-msg-att-dl"/.test(chip) && chip.includes('class: "chat-msg-att-dl"'));
  const line = chat.split("\n").find((l) => l.startsWith("const TEXT_NAME = "));
  for (const ext of ["tsx", "vue", "html?", "css", "rb", "kt", "cs"]) assert.ok(line.includes(`|${ext}|`), ext);
});

test("external images: a failed load says so with retry / open, and the cursor is not zoom-in", () => {
  const chat = read("ui/chat.js");
  const css = read("ui/ui.css");
  assert.ok(chat.includes("外部图片加载失败") && chat.includes('addEventListener("error"'));
  assert.ok(/\.chat-img\.ext \{ cursor: alias; \}/.test(css));
});

test("network paths are never stat'ed or loaded on their own (UNC / //host: NTLM leak on Windows)", () => {
  const chat = read("ui/chat.js");
  assert.ok(chat.includes("import { isNetworkPath, parseBlocks, stableCut }"));
  for (const fn of ["function fileSpan(", "function imageSpan(", "function legacyStat("]) {
    const body = chat.slice(chat.indexOf(fn), chat.indexOf(fn) + 400);
    assert.ok(body.includes("isNetworkPath("), fn);
  }
  assert.ok(/if \(!ref \|\| isNetworkPath\(ref\.raw\)\) \{ node\.dataset\.s = "0"; continue; \}/.test(chat), "scanPaths skips them");
});

test("phones: the folder chip comes right after an icon-only device chip", () => {
  const css = read("ui/ui.css");
  assert.ok(/@container chat \(max-width: 440px\) \{[\s\S]*\.chat-chip-dir \{ order: -1; \}[\s\S]*\.chat-chip-device \.chat-chip-value \{ display: none; \}/.test(css));
});

test("an open run's permission mode: the chip shows the session's choice, a change goes with the next message (§5)", () => {
  const chat = read("ui/chat.js");
  // attaching to a run (listing / another window / a session reopened): its mode, and the device's record of the
  // owner's choice for the session (permission_chosen; an older device: the run's mode) -- then the chip from them
  const attach = chat.slice(chat.indexOf("function attachRun("), chat.indexOf("async function poll("));
  assert.match(attach, /runPermission: PERMISSION_LABEL\[run\.permission\] \? run\.permission : null/);
  assert.match(attach, /if \(PERMISSION_LABEL\[run\.permission_chosen\]\) S\.sessionPermission = run\.permission_chosen;/);
  assert.match(attach, /if \(S\.runPermission\) fitPermission\(\{ quiet: true \}\);/);
  // sending into a run: the permission only when the chip differs from the run's mode; the run's answer is kept
  const send = chat.slice(chat.indexOf('const sendParams = { rid: S.rid, prompt: text };'), chat.indexOf('call("agent_run_open", params)'));
  // (a project member's session never sends one: its permission is the project's, docs/projects.md §8.3)
  assert.match(send, /if \(!S\.project && S\.runPermission && S\.permission !== S\.runPermission\) sendParams\.permission = askedPermission = S\.permission;/);
  assert.match(send, /if \(sendParams\.permission !== undefined && S\.permissionCapped\) sendParams\.permission_wanted = S\.permissionCapped;/);
  assert.match(send, /if \(sent\?\.permission\) S\.runPermission = sent\.permission;/);
  assert.match(send, /if \(S\.permission !== S\.runPermission\) \{ S\.permission = S\.runPermission; renderBar\(\); \}/);
  assert.ok(send.includes("rememberSessionPermission(sent.permission_chosen || S.permissionCapped || sent.permission)"));
  // full trust is the session's own choice now: no guard drops a remembered full back to the window's default
  assert.ok(!chat.includes('S.ownPermission !== "full"'), "the old 'full only when confirmed in this window' guards are gone");
  // a new run: the chip as it is, what the gate lowers as permission_wanted, `permission_explicit` only for a change
  // made here (a window that merely opened the session never lowers a live run, hub._attach)
  assert.ok(send.includes('permission: S.project ? "ask" : S.permission, ...promptSetup,'));
  assert.ok(send.includes("permission_wanted: !S.project && S.permissionCapped ? S.permissionCapped : undefined,"));
  assert.ok(send.includes("permission_explicit: S.project ? undefined : !!S.chosenPermission,"));
  assert.match(chat, /S\.runPermission = PERMISSION_LABEL\[result\.permission\] \? result\.permission : S\.permission;/);
  // refused (agents.allow_full_remote) or unsupported: back to the run's mode
  assert.match(chat, /askedPermission && S\.runPermission && \["permission_disabled", "bad_permission", "permission_switch_unsupported"\]\.includes\(error\.code\)\) \{ S\.permission = S\.runPermission;/);
  // every reset forgets the run's mode with its model and effort
  assert.equal((chat.match(/runModel: null, runEffort: null, runPermission: null/g) || []).length, 4);
  // remembered: the window's default for a new chat (never full) and each session's own choice (full included)
  assert.match(chat, /permission: S\.ownPermission === "full" \? "ask" : S\.ownPermission/);
  assert.ok(chat.includes("S.permMemory = rememberPermission(S.permMemory, `${session.kind}:${session.id}`, S.sessionPermission)"));
  assert.ok(chat.includes('[S.device ?? "local"]: { ...prefs, perms: S.permMemory }'));
  assert.ok(chat.includes('S.permMemory = prefs.perms && typeof prefs.perms === "object" ? prefs.perms : {};'));
  // a session opens with its remembered choice, then the device's (agent_session_read `permission`)
  const open = chat.slice(chat.indexOf("async function openSession("), chat.indexOf("function attachRun("));
  assert.ok(open.includes("sessionPermission: S.permMemory[`${s.kind}:${s.id}`] || null, chosenPermission: null"));
  assert.ok(open.includes("if (PERMISSION_LABEL[result.permission] && gen === S.gen && !S.project) { S.sessionPermission = result.permission; persist(); }"));
  // the owner's choice: the menu and the confirmation (which no longer says "不会被记住")
  assert.match(chat, /else \{ choosePermission\(key\); persist\(\);/);
  assert.match(chat, /choosePermission\("full"\); persist\(\); renderBar\(\);/);
  assert.ok(!chat.includes("不会被记住") && chat.includes("这个选择会记在这个会话上"));
  for (const fn of ["function newChat(", "async function openSession("]) {
    const body = chat.slice(chat.indexOf(fn), chat.indexOf("\n  }\n", chat.indexOf(fn)));
    assert.ok(body.includes("leaveRunPermission();"), fn);
  }
  assert.ok((chat.match(/leaveRunPermission\(\);/g) || []).length >= 5);
  // another window's switch: the chip follows unless it holds a change not sent yet; the owner's switch (`chosen`)
  // is the session's choice
  assert.match(chat, /const follow = S\.permission === S\.runPermission;\s*S\.runPermission = ev\.permission;/);
  assert.match(chat, /if \(ev\.chosen\) rememberSessionPermission\(wanted\);/);
  // the device's gate lowering the session's full is said on the chip and in the menu, never silently
  assert.ok(chat.includes('"受设备限制"') && chat.includes('S.permissionCapped ? ["sep", { heading: gateNote() }]'));
  // the menu says when a switch applies while a run is open; the switch's notice line is never deduplicated
  assert.ok(chat.includes('S.rid ? ["sep", { heading: permSwitchHint(info) }] : []'));
  assert.ok(chat.includes("切换后从下一条消息起生效") && chat.includes("会重新启动并续接这个会话") && chat.includes("不支持续接会话的代理不能切换"));
  assert.match(chat, /if \(ev\.level === "notice" && ev\.permission\) \{/);
  // what full trust allowed by itself is shown as such (by: "full"), like a project's automatic approval
  assert.ok(chat.includes('const byFull = allowed && ev.auto && ev.by === "full";') && chat.includes("完全信任，已自动允许"));
});

test("permission helpers: the wanted mode, what the chip shows for it, the per-session memory (§5)", async () => {
  const { wantedPermission, permissionView, rememberPermission } = await load("ui/chat.js");
  assert.equal(wantedPermission({ chosen: null, session: "full", own: "ask" }), "full");
  assert.equal(wantedPermission({ chosen: "edits", session: "full", own: "ask" }), "edits");
  assert.equal(wantedPermission({ chosen: null, session: null, own: "readonly" }), "readonly");
  assert.equal(wantedPermission({ chosen: "bogus", session: null, own: null }), "ask");
  const all = ["ask", "edits", "readonly", "full"];
  assert.deepEqual(permissionView("full", { modes: all, fullAllowed: true }), { mode: "full", capped: null });
  assert.deepEqual(permissionView("full", { modes: all, fullAllowed: false }), { mode: "ask", capped: "gate" });
  assert.deepEqual(permissionView("full", { modes: ["ask"], fullAllowed: true }), { mode: "ask", capped: "cli" });
  assert.deepEqual(permissionView("edits", { modes: ["ask", "full"], fullAllowed: true }), { mode: "ask", capped: "cli" });
  let perms = rememberPermission({}, "codex:a", "full");
  perms = rememberPermission(perms, "codex:b", "ask");
  perms = rememberPermission(perms, "codex:a", "full");
  assert.deepEqual(Object.keys(perms), ["codex:b", "codex:a"], "the most recent last");
  assert.deepEqual(rememberPermission(perms, "codex:c", "nope"), perms, "only real modes");
  const many = [0, 1, 2, 3, 4].reduce((acc, i) => rememberPermission(acc, `k:${i}`, "ask", { max: 3 }), {});
  assert.deepEqual(Object.keys(many), ["k:2", "k:3", "k:4"]);
});

test("full trust sticks: a reload, a closed run, another session, the device's gate (§5)", async () => {
  const { wantedPermission, permissionView } = await load("ui/chat.js");
  const chat = read("ui/chat.js");
  const grab = (name) => { const at = chat.indexOf(`function ${name}(`); return chat.slice(at, chat.indexOf("\n  }\n", at) + 4); };
  const leaveAt = chat.indexOf("function leaveRunPermission(");
  const source = [grab("fitPermission"), chat.slice(leaveAt, chat.indexOf("\n", leaveAt))].join("\n");
  const make = (S, { full = true } = {}) => {
    const toasts = [];
    const env = new Function("S", "wantedPermission", "permissionView", "agentInfo", "permModes", "fullAllowed", "toast", "gateNote", "kindShort", "permLabel",
      `${source}; return { fitPermission, leaveRunPermission };`);
    const fns = env(S, wantedPermission, permissionView, () => ({ kind: "codex" }), () => ["ask", "edits", "readonly", "full"], () => full,
      (text) => toasts.push(text), () => "gate", () => "Codex", (key) => key);
    return { ...fns, toasts };
  };
  // a reload: the session's choice (device metadata / this window's memory) is full, no run -> the chip is full
  const S = { permission: "ask", ownPermission: "ask", sessionPermission: "full", chosenPermission: null, rid: null, runPermission: null, permissionCapped: null };
  const a = make(S);
  a.leaveRunPermission();
  assert.equal(S.permission, "full");
  // its run (adopted after the reload) closes: the chip stays full -- the next message reopens it in full
  Object.assign(S, { rid: "r1", runPermission: "full" });
  a.fitPermission({ quiet: true });
  assert.equal(S.permission, "full");
  S.rid = null;
  a.leaveRunPermission();
  assert.equal(S.permission, "full");
  assert.equal(S.runPermission, null);
  // a run that came back lower (an older reopen): the chip shows the session's choice, sent with the next message
  Object.assign(S, { rid: "r2", runPermission: "ask" });
  a.fitPermission({ quiet: true });
  assert.equal(S.permission, "full");
  // another session without a remembered choice: the window's default, never the previous session's full
  Object.assign(S, { rid: null, runPermission: null, sessionPermission: null, chosenPermission: null });
  a.leaveRunPermission();
  assert.equal(S.permission, "ask");
  // the device does not allow remote full trust: the chip runs ask, says why, and keeps the session's choice
  const T = { permission: "full", ownPermission: "ask", sessionPermission: "full", chosenPermission: null, rid: null, runPermission: null, permissionCapped: null };
  const b = make(T, { full: false });
  b.fitPermission({ quiet: false });
  assert.equal(T.permission, "ask");
  assert.equal(T.permissionCapped, "full");
  assert.equal(T.sessionPermission, "full");
  assert.deepEqual(b.toasts, ["gate"], "said once, never silently");
  // a live run in full (started on the device itself): shown as it is, never lowered by this window
  Object.assign(T, { rid: "r3", runPermission: "full" });
  b.fitPermission({ quiet: true });
  assert.equal(T.permission, "full");
  assert.equal(T.permissionCapped, null);
});

test("a gate-lowered switch is remembered as the owner's choice; an untouched chip never overrides the stored one (§5)", () => {
  const chat = read("ui/chat.js");
  // the switch notice: the owner's wanted mode (`wanted`) is what other windows remember, not the lowered mode
  assert.match(chat, /const wanted = ev\.chosen && PERMISSION_LABEL\[ev\.wanted\] \? ev\.wanted : ev\.permission;\s*\n\s*if \(ev\.chosen\) rememberSessionPermission\(wanted\);/);
  assert.doesNotMatch(chat, /if \(ev\.chosen\) rememberSessionPermission\(ev\.permission\)/);
  // open says false (not undefined) when the chip was not changed in this window, so the device keeps its stored choice
  assert.match(chat, /permission_explicit: S\.project \? undefined : !!S\.chosenPermission,/);
});

test("composer model choices are compact and exact-provider settings remain gated", () => {
  const chat = read("ui/chat.js");
  assert.ok(chat.includes('el("option", { value: "all" }, "全部")'));
  assert.match(chat, /mount\(chipsEnd, model\)/);
  assert.doesNotMatch(chat, /chat-chip-effort/);
  const picker = chat.slice(chat.indexOf("async function modelMenu"), chat.indexOf("function otherModel"));
  assert.ok(picker.includes('label: "思考强度"') && picker.includes("disabled: unavailable"));
  assert.ok(picker.includes("e.device.id === device && apiRealm(e) === apiRealm(active) && e.enabled"));
  const apply = chat.slice(chat.indexOf("async function applyApiModel"), chat.indexOf("function configurationPanel"));
  assert.ok(apply.includes("e.key === key && e.enabled") && apply.includes("confirmDialog") && apply.includes("所选模型已不可用"));
});
