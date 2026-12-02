// Slash commands in the chat composer (docs/agent-chat.md §20).
//
// Typing "/" first in the composer opens a menu of the current CLI's commands, each with what will happen to it:
// 直通 (pass: "/name args" goes to the CLI as typed), 本地 (local: our own feature, no model turn), 调用 (api), 展开
// (expand: a prompt template filled in on the run device and sent as an ordinary message) or 不可用 (greyed, with
// the reason). The catalog comes from the device (agent_commands: the built-in table and the command files there)
// and the CLI's own list once it announces one ({type: "commands"} events). Text whose first word is no known
// command (a path like /home/user/x) is an ordinary message; "//x" sends "/x" as text, never as a command of the CLI.
//
// The pure helpers (parseCommandLine, mergeCatalog, matchCommands, routeCommand) are tested from node
// (tests/slash_menu.test.cjs); mountSlashMenu is the menu itself, attached to the composer by chat.js.
import { el, modal, toast } from "./ui.js";

export const NAME_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
export const ACTION_BADGE = { pass: "直通", local: "本地", api: "调用", expand: "展开", unsupported: "不可用" };
export const ACTION_TITLE = {
  pass: "原样发给 CLI，由它自己执行",
  local: "由 Agent Nexus 处理，不调用模型",
  api: "调用 CLI 的子命令",
  expand: "在运行设备上展开成提示词，作为普通消息发送",
  unsupported: "不可用",
};
export const GROUPS = [["cli", "本 CLI 指令"], ["nexus", "Agent Nexus"], ["custom", "自定义"], ["live", "技能 / MCP"], ["off", "不可用"]];

/** What every CLI has when the device cannot list its commands (an older Agent Nexus): our own features only. */
export const LOCAL_FALLBACK = [
  ["model", "model", "切换模型（对话设置里的模型）", "[模型]"],
  ["new", "new", "开始新对话", ""],
  ["status", "status", "当前对话的状态：模型、目录、权限、会话 ID、上下文", ""],
  ["rename", "rename", "给这个会话起名", "<名称>"],
  ["resume", "sessions", "打开会话列表，续接其他会话", ""],
  ["stop", "stop", "停止这一轮", ""],
  ["copy", "copy", "复制上一条回复", ""],
  ["help", "help", "列出可用的指令", ""],
].map(([name, target, description, hint]) => ({ name, label: `/${name}`, description, hint, source: "builtin", scope: null, action: "local", target, reason: null, id: null, insert: null }));

/** The menu group of a command record. */
export function commandGroup(c) {
  if (!c || c.action === "unsupported") return "off";
  if (c.action === "local") return "nexus";
  if (c.source === "file" || (c.source === "skill" && c.scope)) return "custom";
  if (c.source === "skill" || c.source === "mcp") return "live";
  return "cli";
}

/**
 * The catalog the menu shows: the device's list (`base`, agent_commands), with the CLI's own list (`live`, its
 * latest {type: "commands"} event) in place of the passed-through entries the CLI did not announce.
 * - Claude ({source: "cli", names, skills?}): every announced name is passed through; a name the device knows keeps
 *   its record (description, or our local mapping); built-in pass entries it did not announce are dropped.
 * - ACP ({source: "acp", items}): the agent's commands replace the static ACP / pass entries; our local and greyed
 *   mappings of the same name stay.
 */
export function mergeCatalog(base, live) {
  const list = (Array.isArray(base) && base.length ? base : LOCAL_FALLBACK).map((c) => ({ ...c }));
  if (!live || typeof live !== "object") return list;
  const byName = new Map(list.map((c) => [c.name, c]));
  const ours = (c) => c && (c.action === "local" || c.action === "unsupported" || c.action === "expand" || c.source === "file" || c.source === "skill");
  if (live.source === "acp" && Array.isArray(live.items)) {
    const kept = list.filter((c) => !(c.source === "acp" || (c.action === "pass" && c.source === "builtin")));
    const keptNames = new Set(kept.map((c) => c.name));
    for (const item of live.items) {
      const name = String(item?.name || "").replace(/^\//, "");
      if (!NAME_RE.test(name) || keptNames.has(name)) continue;
      keptNames.add(name);
      kept.push({ name, label: `/${name}`, description: String(item.description || ""), hint: String(item.hint || ""), source: "acp", scope: null, action: "pass", target: null, reason: null, id: null, insert: null });
    }
    return kept;
  }
  if (live.source === "cli" && Array.isArray(live.names)) {
    const names = live.names.map((n) => String(n || "").replace(/^\//, "")).filter((n) => NAME_RE.test(n));
    const announced = new Set(names);
    const skills = new Set(Array.isArray(live.skills) ? live.skills.map(String) : []);
    const kept = list.filter((c) => ours(c) || announced.has(c.name));
    const keptNames = new Set(kept.map((c) => c.name));
    for (const name of names) {
      if (keptNames.has(name)) continue;
      keptNames.add(name);
      const known = byName.get(name);
      kept.push({ name, label: `/${name}`, description: known?.description || "", hint: known?.hint || "", source: skills.has(name) ? "skill" : name.includes(":") && !known ? "mcp" : "cli", scope: null, action: "pass", target: null, reason: null, id: null, insert: null });
    }
    return kept;
  }
  return list;
}

/** The commands matching what was typed after "/": those whose name (or a part of it after ":" "-" "_" ".") starts
 *  with it, else those whose name or description contains it; in the menu's group order, greyed ones last. */
export function matchCommands(list, query) {
  const q = String(query || "").toLowerCase();
  const order = (c) => GROUPS.findIndex(([key]) => key === commandGroup(c));
  const scored = [];
  for (const c of list || []) {
    const name = String(c.name || "").toLowerCase();
    let score = -1;
    if (!q) score = 0;
    else if (name.startsWith(q)) score = 0;
    else if (name.split(/[:_.-]/).some((part) => part.startsWith(q))) score = 1;
    else if (name.includes(q)) score = 2;
    else if (String(c.description || "").toLowerCase().includes(q)) score = 3;
    if (score >= 0) scored.push([score, order(c), c]);
  }
  // names that start with it win outright: "/st" offers /status and /stop, not /cost
  const best = scored.some((s) => s[0] <= 1) ? scored.filter((s) => s[0] <= 1) : scored;
  best.sort((a, b) => (a[1] - b[1]) || (a[0] - b[0]) || String(a[2].name).localeCompare(String(b[2].name)));
  return best.map((s) => s[2]);
}

/** "//x" sent as the text "/x": when "x…" could be a command name, a zero-width space goes first, so the CLI (Claude
 *  Code, an ACP agent) reads plain text and runs none of its commands (not even ones greyed or handled here). */
export const LITERAL_GUARD = "\u200b";
export function literalText(rest) {
  const value = String(rest ?? "");
  const word = /^\/(\S+)/.exec(value)?.[1];
  return word && NAME_RE.test(word) ? `${LITERAL_GUARD}${value}` : value;
}

/**
 * The composer text as a command: null when it is no command line at all (it does not start with "/", or its first
 * word is no command name, e.g. a path), {literal} for "//text", else {name, args, entry} (entry null: unknown).
 */
export function parseCommandLine(text, catalog) {
  const value = String(text ?? "").replace(/^\s+/, "");
  if (!value.startsWith("/")) return null;
  if (value.startsWith("//")) return { literal: literalText(value.slice(1)) };
  const match = /^\/(\S+)(?:\s+([\s\S]*))?$/.exec(value);
  if (!match || !NAME_RE.test(match[1])) return null;
  const name = match[1];
  const entry = (catalog || []).find((c) => c.name === name) || (catalog || []).find((c) => String(c.name).toLowerCase() === name.toLowerCase()) || null;
  return { name: entry ? entry.name : name, args: (match[2] || "").trim(), entry };
}

/**
 * What sending `text` does: {type: "message", text} (an ordinary message: no command, unknown, "//x" → "/x" as text),
 * {type: "pass", text} (to the CLI as typed; a Codex skill becomes its $mention), {type: "local", target, args},
 * {type: "expand", command: {id, args}, shown, scope}, or {type: "unsupported", reason}: nothing is sent.
 */
export function routeCommand(text, catalog) {
  const parsed = parseCommandLine(text, catalog);
  if (!parsed) return { type: "message", text };
  if (parsed.literal !== undefined) return { type: "message", text: parsed.literal };
  const c = parsed.entry;
  if (!c) return { type: "message", text };
  const shown = `/${c.name}${parsed.args ? ` ${parsed.args}` : ""}`;
  switch (c.action) {
    case "local": return { type: "local", target: c.target || c.name, args: parsed.args, entry: c };
    case "expand": return c.id ? { type: "expand", command: { id: c.id, args: parsed.args }, shown, scope: c.scope || null, entry: c } : { type: "unsupported", reason: "这个指令没有可展开的模板", entry: c };
    case "pass": return { type: "pass", text: c.insert ? `${c.insert}${parsed.args}`.trim() : shown, entry: c };
    case "api": return { type: "unsupported", reason: c.reason || "这个指令还没有接入", entry: c };
    default: return { type: "unsupported", reason: c.reason || "这个 CLI 在 Agent Nexus 里不能用这个指令", entry: c };
  }
}

/** The first-word state of the composer: {query} while the caret is in a "/word" at the start, else null. */
export function slashState(text, caret) {
  const value = String(text ?? "");
  const at = Number.isFinite(caret) ? caret : value.length;
  if (!value.startsWith("/") || value.startsWith("//")) return null;
  const head = value.slice(0, at);
  if (/\s/.test(head)) return null;
  const word = /^\/(\S*)/.exec(value)[1];
  return { query: word, word };
}

/** The first use of a project command (repository content, §20): its expanded text before it is sent. */
export function previewCommand({ name, text, workdir = "" }) {
  return new Promise((resolve) => {
    let answer = false;
    modal({
      title: `使用项目指令 /${name}？`, size: "md",
      description: `这是${workdir ? ` ${workdir} 里` : "项目文件夹里"}的指令文件（仓库内容）。确认后，下面的内容会作为消息发给 Agent；以后在这个目录使用它不再询问，除非文件内容变了。`,
      body: el("pre", { class: "chat-slash-preview" }, text),
      onClose: () => resolve(answer),
      actions: [{ label: "取消", onClick: () => { answer = false; } }, { label: "发送", variant: "primary", onClick: () => { answer = true; } }],
    });
  });
}

let menuSeq = 0;

/**
 * The menu on `input` (a textarea), shown inside `host` (the composer). `load()` → Promise<catalog>; `submit()`
 * sends the composer; `onLocal(route)` runs a local command picked with Enter.
 */
export function mountSlashMenu({ input, host, load, submit }) {
  const id = `chat-slash-${++menuSeq}`;
  const list = el("div", { class: "chat-slash-list", role: "listbox", id: `${id}-list`, "aria-label": "指令" });
  const foot = el("div", { class: "chat-slash-foot" });
  const panel = el("div", { class: "menu chat-slash", hidden: true }, list, foot);   // .menu: each style's flyout surface
  const hintBar = el("div", { class: "chat-slash-hint", hidden: true, "aria-live": "polite" });
  host.prepend(panel);
  input.before(hintBar);
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", list.id);
  input.setAttribute("aria-expanded", "false");
  let catalog = [];
  let shown = [];
  let active = 0;
  let open = false;
  let dismissed = null;   // the first word Esc closed the menu on: it stays closed until the word changes
  let loading = null;

  function refresh() {
    if (loading) return loading;
    loading = Promise.resolve().then(load).then((value) => { catalog = Array.isArray(value) ? value : []; }, () => { catalog = mergeCatalog([], null); })
      .finally(() => { loading = null; update(); });
    return loading;
  }

  function close() {
    open = false;
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function badge(c) {
    return el("span", { class: `chat-slash-badge ${c.action}`, title: ACTION_TITLE[c.action] || "" }, ACTION_BADGE[c.action] || c.action);
  }

  function row(c, index) {
    const off = c.action === "unsupported";
    const node = el("div", { class: `chat-slash-row${index === active ? " active" : ""}${off ? " off" : ""}`, role: "option", id: `${id}-o${index}`,
      "aria-selected": index === active ? "true" : "false", "aria-disabled": off ? "true" : null,
      title: c.path || (off ? c.reason || "" : c.description || "") },
    el("span", { class: "chat-slash-name" }, c.label || `/${c.name}`),
    c.hint ? el("span", { class: "chat-slash-arg" }, c.hint) : null,
    c.where ? el("span", { class: `chat-slash-where ${c.scope === "project" ? "project" : ""}`, title: c.scope === "project" ? "项目里的指令文件（仓库内容，首次使用前会先预览）" : "用户目录里的指令文件" }, c.where) : null,
    el("span", { class: "chat-slash-desc" }, off ? c.reason || "" : c.description || ""),
    badge(c));
    node.addEventListener("mousedown", (event) => event.preventDefault());   // the textarea keeps the focus
    node.addEventListener("click", () => { active = index; pick("click"); });
    node.addEventListener("mousemove", () => { if (active !== index) { active = index; paint(); } });
    return node;
  }

  function paint() {
    const kids = [];
    let group = "";
    shown.forEach((c, index) => {
      const g = commandGroup(c);
      if (g !== group) { group = g; kids.push(el("div", { class: "chat-slash-group", role: "presentation" }, GROUPS.find(([key]) => key === g)?.[1] || "")); }
      kids.push(row(c, index));
    });
    if (!shown.length) kids.push(el("div", { class: "chat-slash-empty" }, loading ? "读取指令…" : "未知指令，按 Enter 作为普通消息发送"));
    list.replaceChildren(...kids);
    const current = shown[active];
    if (current) {
      input.setAttribute("aria-activedescendant", `${id}-o${active}`);
      list.querySelector(".chat-slash-row.active")?.scrollIntoView?.({ block: "nearest" });
    } else input.removeAttribute("aria-activedescendant");
    foot.textContent = current?.action === "unsupported" ? `不可用：${current.reason || ""}` : "↑↓ 选择 · Enter 执行 · Tab 补全 · Esc 关闭 · 以 // 开头：把 /… 当作普通文字发送";
  }

  function update() {
    const state = slashState(input.value, input.selectionStart);
    renderHint();
    if (!state || input.disabled || dismissed === state.word) { close(); if (!state) dismissed = null; return; }
    if (!open && !loading) refresh();   // the device's list may have changed (cached by the chat for 30 s)
    const before = shown[active]?.name;
    shown = matchCommands(catalog, state.query);
    const keep = shown.findIndex((c) => c.name === before);
    active = keep >= 0 ? keep : Math.max(0, shown.findIndex((c) => c.action !== "unsupported"));
    open = true;
    panel.hidden = false;
    input.setAttribute("aria-expanded", "true");
    paint();
  }

  /** The argument hint (ghost line) while "/name " is followed by nothing yet. */
  function renderHint() {
    const parsed = /^\/(\S+)\s+$/.exec(input.value) ? parseCommandLine(input.value, catalog) : null;
    const c = parsed?.entry;
    if (!c || !c.hint || c.action === "unsupported") { hintBar.hidden = true; return; }
    hintBar.replaceChildren(el("span", { class: "chat-slash-name" }, `/${c.name}`), el("span", { class: "chat-slash-arg" }, c.hint), badge(c));
    hintBar.hidden = false;
  }

  function complete(c, text) {
    input.value = text;
    input.setSelectionRange(text.length, text.length);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    dismissed = c.name;
    close();
  }

  function pick(how) {
    const c = shown[active];
    if (!c) { close(); if (how === "enter") submit(); return; }
    if (c.action === "unsupported") { toast(`/${c.name} 不可用：${c.reason || ""}`, { type: "info", timeout: 3600 }); return; }
    const rest = input.value.replace(/^\/\S*/, "").replace(/^\s+/, "");
    if (c.insert) { complete(c, `${c.insert}${rest}`); return; }
    const text = `/${c.name}${c.hint || rest ? " " : ""}${rest}`;
    complete(c, text);
    if (how !== "tab" && !c.hint) submit();   // a command without arguments runs at once
  }

  input.addEventListener("keydown", (event) => {
    if (!open || event.isComposing || event.keyCode === 229) return;
    const key = event.key;
    if (key === "ArrowDown" || key === "ArrowUp") {
      if (!shown.length) return;
      event.preventDefault();
      active = (active + (key === "ArrowDown" ? 1 : -1) + shown.length) % shown.length;
      paint();
    } else if ((key === "Enter" && !event.shiftKey) || key === "Tab") {
      if (!shown.length) { close(); return; }   // unknown: Enter sends it as an ordinary message
      const typed = parseCommandLine(input.value, catalog);
      if (key === "Enter" && typed?.entry && typed.entry.name === shown[active]?.name && !typed.entry.hint) return close();   // typed in full: sent as it is
      event.preventDefault();
      event.stopImmediatePropagation();
      pick(key === "Tab" ? "tab" : "enter");
    } else if (key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      dismissed = slashState(input.value, input.selectionStart)?.word ?? null;
      close();
    }
  }, true);
  input.addEventListener("input", update);
  input.addEventListener("click", update);
  input.addEventListener("keyup", (event) => { if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) update(); });
  input.addEventListener("blur", () => setTimeout(() => { if (document.activeElement !== input) close(); }, 120));

  return {
    /** The catalog as it is now (empty until the menu first opened or refresh() ran). */
    catalog: () => catalog,
    refresh,
    /** Forget the catalog (another CLI, folder or run): read again when the menu next opens. */
    reset() { catalog = []; close(); renderHint(); },
    /** Show the menu for "/" (the /help command). */
    show() { input.value = "/"; input.focus(); input.setSelectionRange(1, 1); dismissed = null; input.dispatchEvent(new Event("input", { bubbles: true })); },
    close,
  };
}
