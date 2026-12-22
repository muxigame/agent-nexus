"use strict";
// The 项目 page's wiring (docs/projects.md §12, §14 S5): navigation, routes, the sandboxed document frame, the
// stylesheet, and the 对话 page's project traces in chat.js. Static checks (no DOM); the page itself is driven in a
// browser on docs/mockups/projects.html.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const read = (rel) => fs.readFileSync(path.join(STATIC, rel), "utf8");
const load = (rel) => import(pathToFileURL(path.join(STATIC, rel)).href);

/** The NAV array's entries as source lines, in order. */
const navLines = (text) => text.slice(text.indexOf("const NAV = ["), text.indexOf("];", text.indexOf("const NAV = ["))).split("\n").filter((l) => l.includes("{ path:"));

test("项目 is primary navigation right after 对话 in both consoles", () => {
  for (const [app, demoted] of [["console/app.js", "/connectors"], ["local/app.js", "/connectors"]]) {
    const text = read(app);
    const lines = navLines(text);
    const chat = lines.findIndex((l) => l.includes('path: "/chat"'));
    assert.ok(chat >= 0, app);
    assert.equal(lines[chat].trim(), '{ path: "/chat", label: "对话", icon: "message-square", primary: true },', app);
    assert.equal(lines[chat + 1].trim(), '{ path: "/projects", label: "项目", icon: "folders", primary: true },', app);
    // the owner's decision: 连接器 (both consoles) move under 更多 so the tab bar keeps five
    const moved = lines.find((l) => l.includes(`path: "${demoted}"`));
    assert.ok(moved && !moved.includes("primary: true"), `${app}: ${demoted}`);
    assert.ok((text.match(/primary: true/g) || []).length <= 5, app);
    assert.match(text, /"\/projects\/:id\?": /, app);
    if (app.startsWith("local/")) {
      assert.match(text, /cloudOnly\(ctx.page, "项目"\)/, app);
      assert.match(text, /projectsPage\(ctx, route, \{ api: agentApi, projects: projectsApi, local: true \}\)/, app);
    } else {
      assert.match(text, /projectsPage\(context\("项目", \{ wide: true \}\), route, \{ api: agentApi, projects: projectsApi, local: false \}\)/, app);
    }
    assert.ok(text.includes('import { projectsPage, watchProjectMentions } from "/ui/project-page.js"'), app);
    assert.ok(text.includes('import { projectApi } from "/ui/project-wire.js"'), app);
    assert.ok(text.includes("watchProjectMentions({ shell, projects: projectsApi })"), app);
  }
  assert.match(read("local/app.js"), /local: true \}\)/);
  assert.match(read("console/app.js"), /local: false \}\)/);
});

test("both pages load project.css after ui.css and before the appearance styles", () => {
  for (const page of ["console.html", "index.html"]) {
    const text = read(page);
    const at = (href) => text.indexOf(`href="${href}"`);
    assert.ok(at("/ui/project.css") > at("/ui/ui.css"), page);
    assert.ok(at("/ui/project.css") < at("/ui/style-pure.css"), page);
  }
});

test("documents show only in a sandboxed frame: no scripts, no same origin, no srcdoc or blob: pages", () => {
  const page = read("ui/project-page.js");
  const sandboxes = [...page.matchAll(/IFRAME_SANDBOX = "([^"]*)"/g)].map((m) => m[1]);
  assert.equal(sandboxes.length, 1);
  for (const value of sandboxes) {
    assert.ok(!value.includes("allow-scripts"), value);
    assert.ok(!value.includes("allow-same-origin"), value);
  }
  // every iframe of the page is sandboxed and never referrer-leaking
  const frames = page.match(/el\("iframe", \{[^}]*\}/g) || [];
  assert.ok(frames.length >= 2, "document view, source preview, history");
  for (const frame of frames) {
    assert.ok(frame.includes("sandbox: IFRAME_SANDBOX"), frame);
    assert.ok(frame.includes('referrerpolicy: "no-referrer"'), frame);
  }
  for (const file of ["ui/project-page.js", "ui/project-wire.js", "ui/project-model.js"]) {
    const text = read(file);
    // (the comments say "never srcdoc / blob:"; the code never sets either)
    const code = text.replace(/^\s*\/\/.*$/gm, "");
    assert.ok(!/srcdoc/i.test(code), `${file}: srcdoc`);
    assert.ok(!code.includes("blob:"), `${file}: blob:`);
    assert.ok(!code.includes("createObjectURL"), `${file}: createObjectURL`);
  }
});

test("project.css uses design tokens only and covers the page's layout", () => {
  const css = read("ui/project.css");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(css), "no hex colours");
  assert.ok(!/\b(rgb|rgba|hsl|hsla)\(/.test(css), "no literal colours");
  for (const rule of [".page.page-proj", "container: proj / inline-size", "@container proj (max-width: 719px)", ".proj.side-open .proj-side",
    ".proj-docs.doc-open", ".modal.proj-xl", "prefers-reduced-motion", ".chat-user.from-project", ".chat-sess-proj", ".chat-approval.done.by-project"]) {
    assert.ok(css.includes(rule), rule);
  }
});

test("the project page uses only icons the icon set has", async () => {
  const { ICONS } = await load("ui/icons.js");
  const page = read("ui/project-page.js");
  const used = new Set([...page.matchAll(/\bicon\("([a-z0-9-]+)"/g)].map((m) => m[1]));
  assert.ok(used.size > 10);
  for (const name of used) assert.ok(ICONS[name], name);
  for (const name of ["folders", "at-sign", "users", "book-open"]) assert.ok(ICONS[name], name);
});

test("the timeline is a log with polite announcements; icon buttons have names", () => {
  const page = read("ui/project-page.js");
  assert.match(page, /role: "log"/);
  assert.match(page, /"aria-live": "polite"/);
  assert.match(page, /role: "tablist"/);
  assert.match(page, /role: "combobox"/);
  // every btn-icon carries an aria-label
  const iconButtons = page.match(/el\("button", \{ class: "[^"]*btn-icon[^"]*"[^}]*\}/g) || [];
  assert.ok(iconButtons.length > 3);
  for (const b of iconButtons) assert.ok(b.includes("aria-label"), b);
});

test("the long poll marks read only while the page is shown, and pauses when hidden for 10 minutes", async () => {
  const page = read("ui/project-page.js");
  assert.match(page, /markRead: S\.attached && !document\.hidden/);
  const { PAUSE_HIDDEN_MS } = await load("ui/project-page.js").catch(() => ({ PAUSE_HIDDEN_MS: null }));
  if (PAUSE_HIDDEN_MS !== null) assert.equal(PAUSE_HIDDEN_MS, 10 * 60 * 1000);
  else assert.match(page, /PAUSE_HIDDEN_MS = 10 \* 60 \* 1000/);
  const wire = read("ui/project-wire.js");
  assert.match(wire, /mark_read: markRead \? undefined : 0/);
});

test("chat.js shows project turns, auto-approvals and locks the permission of project sessions", () => {
  const chat = read("ui/chat.js");
  // §6.2: 「来自项目 X · @成员」 above a project turn, the name links to the project
  assert.match(chat, /origin === "project" \? projectOrigin\(meta\)/);
  assert.match(chat, /"from-project"/);
  assert.match(chat, /userNode\(ev\.text, ev\.attachments, ev\.expanded, ev\.origin, ev\.origin_meta\)/);
  assert.match(chat, /"来自项目 "/);
  assert.match(chat, /#\/projects\/\$\{encodeURIComponent\(pid\)\}/);
  // §8.2: allowed by the project, no buttons
  assert.match(chat, /ev\.auto && ev\.by === "project"/);
  assert.match(chat, /"已由项目自动允许"/);
  // §8.3: no permission switch for a project session, and a closed one reopens with ask
  assert.match(chat, /if \(!S\.project && S\.runPermission && S\.permission !== S\.runPermission\) sendParams\.permission/);
  assert.match(chat, /permission: S\.project \? "ask" :/);
  assert.match(chat, /projectPermissionChip\(S\.runPermission, \{ gateOff: S\.policy\?\.full === false/);
  assert.match(chat, /label: "由项目设置"/);
  assert.match(chat, /\?tab=settings/);
  // §12.6: the session row's tag and the context line
  assert.match(chat, /projectTag\(s\.project\)/);
  assert.match(chat, /chat-sess-proj/);
  assert.match(chat, /chat-ctx-proj/);
  // the project pointer is forgotten with the conversation
  assert.match(chat, /relocateTo: null, project: null, convKey: `n:/);
});

test("review fixes: recent dirs, labels, the pause name, resume, memory requests, members on narrow layouts", () => {
  const page = read("ui/project-page.js");
  const css = read("ui/project.css");
  // agent_dirs answers recent dirs as objects: their path, never "[object Object]"
  assert.match(page, /const pathOf = \(x\) => \(typeof x === "string" \? x : x\?\.path\) \|\| ""/);
  assert.match(page, /\(answer\.recent \|\| \[\]\), \.\.\.\(answer\.workspaces \|\| \[\]\)\]\.map\(pathOf\)/);
  // the pause button keeps a name when its text is hidden
  assert.match(page, /proj-pause", type: "button", "aria-label": "暂停"/);
  // resume reads the held count first
  assert.match(page, /async function resumeDialog\(\) \{[\s\S]{0,300}await projects\.get\(pid\)/);
  // a memory request is a short line, its tool text folded away
  assert.match(page, /`请 \$\{toText\(m\.to\)\} 整理项目记忆`/);
  assert.match(page, /"给 Agent 的完整说明"/);
  // labels are tied to their fields in dialogs, drawers and 设置
  assert.match(page, /const modal = \(options\) => uiModal\(\{ \.\.\.options, body: linkFieldLabels\(options\.body\) \}\)/);
  assert.match(page, /mount\(P\.panel, linkFieldLabels\(/);
  // the session picker: groups inside the listbox, one tab stop and arrow keys
  assert.match(page, /role: "group", "aria-label": kindLabel\(kind\)/);
  assert.match(page, /ArrowDown: at \+ 1, ArrowUp: at - 1/);
  assert.doesNotMatch(page, /简报/);
  // members on narrow layouts; full trust stays in the head on phones; one focus ring in the composer
  assert.match(page, /proj-members-btn/);
  assert.match(css, /\.proj-members-btn \{ display: none; \}/);
  assert.match(css, /\.proj-pills \.pill:not\(\.warn\):not\(\.accent\) \{ display: none; \}/);
  assert.match(css, /\.proj-input:focus, \.proj-input:focus-visible \{ outline: none; \}/);
  // the default recipient follows the member list until the owner types
  assert.match(page, /function refreshPrefill\(\) \{[\s\S]{0,400}const untouched = P\.input\.value === \(P\.prefill \|\| ""\) && !P\.typed;/);
  assert.match(page, /function renderComposerState\(\) \{\n    if \(!P\.input\) return;\n    refreshPrefill\(\);/);
});
