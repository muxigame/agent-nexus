// The 项目 page's pure functions (docs/projects.md §7.1, §12): no DOM, no network, so node --test can load them.
//
//   import { projectWant, projectHref, mentionState, parseMentions, deliverySummary, ... } from "./project-model.js";
//
// parseMentions follows the same rules as agent_nexus/projects/service.py parse_mentions; both pass
// tests/project_mentions_cases.json.

export const TABS = ["chat", "docs", "settings"];
export const TAB_LABEL = { chat: "群聊", docs: "文档", settings: "设置" };
export const ALL_NAMES = ["all", "所有人"];
export const OWNER_NAMES = ["owner", "主人"];
export const RESERVED_NAMES = [...ALL_NAMES, ...OWNER_NAMES];
export const MEMORY_SLUG = "memory";
/** A message longer than this folds behind 「展开全文」 (§12.3). */
export const FOLD_CHARS = 600;
/** Markdown documents show this much before 「显示全部」 (§10.1). */
export const MD_PREVIEW_CHARS = 200 * 1024;
export const MAX_BODY_BYTES = 16 * 1024;
const NAME_RE = /^[\p{L}\p{N}\p{M}_.-]{1,32}$/u;

// ---------------------------------------------------------------- URLs (#/projects/<id>?tab=&doc=&msg=)

/** The page's wanted state from the route's id and query: {id, tab, doc, msg}; missing parts are null / "chat". */
export function projectWant(id, query) {
  const get = (name) => {
    const value = query?.get?.(name);
    return value === null || value === undefined || value === "" ? null : String(value);
  };
  const tab = get("tab");
  return {
    id: id ? String(id) : null,
    tab: TABS.includes(tab) ? tab : get("doc") ? "docs" : "chat",
    doc: get("doc"),
    msg: get("msg"),
  };
}

/** The #/projects link of a state (the inverse of projectWant; the default tab is left out). */
export function projectHref({ id = null, tab = "chat", doc = null, msg = null } = {}) {
  if (!id) return "#/projects";
  const params = new URLSearchParams();
  if (tab && tab !== "chat" && TABS.includes(tab) && !(tab === "docs" && doc)) params.set("tab", tab);
  if (doc) params.set("doc", doc);
  if (msg) params.set("msg", msg);
  const text = params.toString();
  return `#/projects/${encodeURIComponent(id)}${text ? `?${text}` : ""}`;
}

// ---------------------------------------------------------------- @ mentions (§7.1)

const isWordChar = (ch) => /[\p{L}\p{N}]/u.test(ch);
const isAsciiWord = (ch) => /^[A-Za-z0-9_]$/.test(ch);

/** Code (fenced and inline) blanked out with spaces, so positions stay where they were. */
function blankCode(text) {
  const blank = (m) => " ".repeat(m.length);
  return text.replace(/```[\s\S]*?(?:```|$)/g, blank).replace(/`[^`\n]*`/g, blank);
}

const memberNames = (members) => (members || []).map((m) => (typeof m === "string" ? m : m?.name)).filter((n) => typeof n === "string" && n);

/**
 * {names, all, owner} for the @ mentions in text: the character before @ is no letter or digit, after it the
 * longest known name matches case-insensitively with no space needed (「@后端把…」), but an ASCII name does not run
 * on into another ASCII letter (@allen is not @all). Code is ignored. Names come back in their own spelling, once.
 */
export function parseMentions(text, members) {
  if (typeof text !== "string") return { names: [], all: false, owner: false };
  const source = blankCode(text);
  const candidates = Array.from(new Set([...memberNames(members), ...ALL_NAMES, ...OWNER_NAMES]))
    .sort((a, b) => b.length - a.length);
  const names = [];
  let all = false, owner = false;
  for (let index = source.indexOf("@"); index >= 0; index = source.indexOf("@", index + 1)) {
    if (index > 0 && isWordChar(source[index - 1])) continue;
    const rest = source.slice(index + 1);
    const lowered = rest.toLowerCase();
    for (const candidate of candidates) {
      if (!lowered.startsWith(candidate.toLowerCase())) continue;
      const after = rest.slice(candidate.length, candidate.length + 1);
      if (isAsciiWord(candidate.at(-1)) && after && isAsciiWord(after)) continue;
      if (ALL_NAMES.includes(candidate)) all = true;
      else if (OWNER_NAMES.includes(candidate)) owner = true;
      else if (!names.includes(candidate)) names.push(candidate);
      break;
    }
  }
  return { names, all, owner };
}

/**
 * The @ being typed at the caret: {start, end, query} (start = the @'s index, query = what follows it up to the
 * caret), or null when the caret is not in an @ word. Mirrors slash-menu.js slashState.
 */
export function mentionState(text, caret) {
  const value = String(text ?? "");
  const at = Number.isFinite(caret) ? Math.max(0, Math.min(value.length, caret)) : value.length;
  const before = value.slice(0, at);
  const index = before.lastIndexOf("@");
  if (index < 0) return null;
  if (index > 0 && isWordChar(before[index - 1])) return null;
  const query = before.slice(index + 1);
  if (query.length > 32 || /[\s@]/.test(query)) return null;
  // inside code there is no mention to complete
  if (blankCode(value)[index] !== "@") return null;
  return { start: index, end: at, query };
}

/** Replace the @ word of `state` with `@name ` → {text, caret}. */
export function insertMention(text, state, name) {
  const value = String(text ?? "");
  if (!state) {
    const sep = value && !/\s$/.test(value) ? " " : "";
    const next = `${value}${sep}@${name} `;
    return { text: next, caret: next.length };
  }
  const tail = value.slice(state.end);
  const insert = `@${name}${/^\s/.test(tail) ? "" : " "}`;
  const next = value.slice(0, state.start) + insert + tail;
  return { text: next, caret: state.start + insert.length + (/^\s/.test(tail) ? 1 : 0) };
}

/** Remove every @name (and @所有人 / @all when name is "all") from text: deleting a chip deletes its @ (§7.1). */
export function removeMention(text, name) {
  const value = String(text ?? "");
  const targets = name === "all" ? ALL_NAMES : [name];
  const code = blankCode(value);
  let out = "", last = 0;
  for (let index = code.indexOf("@"); index >= 0; index = code.indexOf("@", index + 1)) {
    if (index > 0 && isWordChar(code[index - 1])) continue;
    const rest = code.slice(index + 1).toLowerCase();
    const hit = targets.find((t) => rest.startsWith(t.toLowerCase())
      && !(isAsciiWord(t.at(-1)) && isAsciiWord(rest.charAt(t.length))));
    if (!hit) continue;
    let end = index + 1 + hit.length;
    if (value[end] === " ") end += 1;
    out += value.slice(last, index);
    last = end;
    index = end - 1;
  }
  return (out + value.slice(last)).replace(/^\s+/, "");
}

/** Members a list of names / {name} names (case-insensitive) refers to. */
function byName(members) {
  const map = new Map();
  for (const m of members || []) if (m && typeof m.name === "string") map.set(m.name.toLowerCase(), m);
  return map;
}

/**
 * What the page sends as `to` for a parsed body (§6.1): ["all"] for @所有人, else ["m:<id>", …] in mention order.
 * `members`: the project's active members ({id, name}).
 */
export function recipientsFor(parsed, members) {
  if (!parsed) return [];
  if (parsed.all) return ["all"];
  const map = byName(members);
  return parsed.names.map((name) => map.get(name.toLowerCase())).filter(Boolean).map((m) => `m:${m.id}`);
}

/** The name to put into an empty composer: the only active member (§6.1, §12.5), else null. The memory secretary
 * (``secretary``: its member id) does not count: a new project has it before any working member. */
export function defaultRecipients(members, secretary = null) {
  const active = (members || []).filter((m) => m && m.state === "active" && (!secretary || m.id !== secretary));
  return active.length === 1 ? active[0].name : null;
}

/** A name for a member made from a session's alias / title: what the server accepts (^[\w.-]{1,32}$), never reserved. */
export function memberNameFrom(text, taken = []) {
  let base = String(text || "").normalize("NFKC").replace(/[^\p{L}\p{N}\p{M}_.-]+/gu, "-").replace(/-{2,}/g, "-").replace(/^[-.]+|[-.]+$/g, "");
  base = Array.from(base).slice(0, 24).join("").replace(/[-.]+$/g, "");
  if (!base || RESERVED_NAMES.includes(base.toLowerCase())) base = "成员";
  const used = new Set((taken || []).map((n) => String(n).toLowerCase()));
  let name = base, n = 2;
  while (used.has(name.toLowerCase())) name = `${base}${n++}`;
  return name;
}

/** "" when a member name is acceptable, else why not (the server says the same with bad_name / name_taken). */
export function memberNameProblem(name, taken = []) {
  const value = String(name || "").trim().replace(/^@/, "");
  if (!value) return "填写成员名称";
  if (!NAME_RE.test(value)) return "只能包含文字、数字、点、下划线和连字符，最多 32 个字符";
  if (RESERVED_NAMES.includes(value.toLowerCase())) return `「${value}」是保留的名称`;
  if ((taken || []).some((n) => String(n).toLowerCase() === value.toLowerCase())) return `项目里已经有成员叫「${value}」`;
  return "";
}

// ---------------------------------------------------------------- receipts (§12.3)

const REASON_TEXT = {
  paused: "项目已暂停", hop_limit: "连续转发已达上限", rate_limit: "限流", device_offline: "设备离线", too_many_runs: "对话已满",
  missing: "会话已删除", expired: "已过期", left: "已移出项目", backlog: "积压过多", archived: "项目已归档", gone: "会话已不在项目里",
  self: "不发给自己", open_failed: "设备上打不开这个会话", send_failed: "没能开始这一轮，稍后重试", busy: "对话正忙",
  agents_remote_off: "设备关闭了远程使用 Agent", no_session: "设备上没有这个会话",
  prompt_library_unsupported: "设备需要更新后才能使用网关预设", prompt_library_unavailable: "当前无法验证网关预设",
  prompt_preset_missing: "所选的网关预设已不存在",
};
const STATE_TEXT = { queued: "排队", notified: "已通知", leased: "正在开始", taken: "已送达", held: "暂停中", skipped: "未送达" };

/** One recipient's line in a receipt: 「已送达」「排队」「未送达 · 限流」… */
export function deliveryStateText(row) {
  if (!row) return "";
  const state = STATE_TEXT[row.state] || row.state || "";
  if (row.state === "held") return "暂停中 · 恢复后送达";
  const reason = row.reason ? REASON_TEXT[row.reason] || row.reason : "";
  return reason ? `${state} · ${reason}` : state;
}

/**
 * A message's receipt line: {text, tone, pending, undelivered} from its deliveries {taken, queued, held, skipped,
 * total}: 「已送达 1/2 · 排队 1」; null when the message went to nobody.
 */
export function deliverySummary(deliveries) {
  const d = deliveries || {};
  const total = Number(d.total) || 0;
  if (!total) return null;
  const taken = Number(d.taken) || 0, queued = Number(d.queued) || 0, held = Number(d.held) || 0, skipped = Number(d.skipped) || 0;
  const parts = [`已送达 ${taken}/${total}`];
  if (queued) parts.push(`排队 ${queued}`);
  if (held) parts.push(`暂停中 ${held}`);
  if (skipped) parts.push(`未送达 ${skipped}`);
  const tone = skipped ? "warn" : held ? "warn" : queued ? "" : "ok";
  return { text: parts.join(" · "), tone, pending: queued + held, undelivered: skipped + held };
}

// ---------------------------------------------------------------- members (§8.4, §12.3)

const ACCESS_REASON = {
  permission_disabled: "设备不允许远程完全信任",
  no_full_mode: "这个 CLI 没有完全信任模式",
  restart_needed: "下次重开会话时生效",
  device_offline: "设备离线，上线后加入",
  too_many_runs: "设备上的对话已满",
  agents_remote_off: "设备关闭了远程使用 Agent",
  in_other_project: "会话已在别的项目里",
  no_session: "设备上没有这个会话",
  device_error: "设备没有回答",
  prompt_library_unsupported: "设备需要更新后才能使用网关预设", prompt_library_unavailable: "当前无法验证网关预设",
  prompt_preset_missing: "所选的网关预设已不存在",
};

/**
 * The locked permission chip of a project member's session on the 对话 page (§8.3): {full, label}. Only a live run
 * knows the mode it runs in (`mode`, null without a run): without one the chip claims no mode -- the next project
 * turn runs with what the project grants and the device allows then (§8.1), which the member card shows. `gateOff`:
 * the device does not allow remote full trust (shown, never changed).
 */
export function projectPermissionChip(mode, { gateOff = false, modeLabel = (m) => m } = {}) {
  const gate = gateOff ? " · 设备不允许远程完全信任" : "";
  if (!mode) return { full: false, label: `权限由项目设置${gate}` };
  if (mode === "full") return { full: true, label: "完全信任（项目）" };
  return { full: false, label: `${modeLabel(mode)}（项目）${gate}` };
}

/** The access reason in words. */
export function accessReasonText(reason) { return reason ? ACCESS_REASON[reason] || reason : ""; }

/**
 * The permission tag of a member card (§8.4, §12.7): {label, tone, detail}. Codex's fallback `ask` is a sandbox
 * that never asks (「沙箱内自动执行」); dsh's full is `ask` with every approval allowed by the project.
 */
export function memberAccessLabel(member) {
  const access = member?.access || "pending";
  const reason = member?.access_reason || "";
  const codex = member?.kind === "codex";
  if (member?.state === "missing") return { label: "会话已删除", tone: "bad", detail: "" };
  if (access === "full") return { label: "完全信任", tone: "accent", detail: reason === "no_full_mode" ? "审批由项目自动允许" : "" };
  if (access === "ask") return { label: codex ? "沙箱内自动执行" : "需要审批", tone: "warn", detail: accessReasonText(reason) };
  if (access === "edits") return { label: "自动改文件", tone: "warn", detail: accessReasonText(reason) };
  if (access === "refused") return { label: "无法加入", tone: "bad", detail: accessReasonText(reason) };
  return { label: "待确认", tone: "", detail: accessReasonText(reason) };
}

/**
 * The status words of a member card (§12.3): ["运行中", "排队 2", "等审批", …] from {state, online, status}.
 * status: {turn, queued, waiting?: "approval"|"question", device_busy?, notified?}.
 */
export function memberStatus(member) {
  if (!member) return [];
  if (member.state === "missing") return ["会话已删除"];
  if (member.state === "left") return ["已移出"];
  const s = member.status || {};
  const out = [];
  if (member.online === false) out.push("离线");
  if (s.waiting === "approval") out.push("等审批");
  else if (s.waiting === "question") out.push("等你回答");
  else if (s.turn) out.push("运行中");
  if (s.queued) out.push(`排队 ${s.queued}`);
  if (s.device_busy) out.push("设备上的项目轮次已满");
  if (!out.length) out.push("空闲");
  return out;
}

// ---------------------------------------------------------------- documents (§10)

/** A document's sections as [{id, title}] (the doc_get `sections` table), ids unique and non-empty. */
export function docSections(sections) {
  const seen = new Set();
  const out = [];
  for (const s of Array.isArray(sections) ? sections : []) {
    const id = s && typeof s.id === "string" ? s.id : "";
    if (!id || seen.has(id.toLowerCase())) continue;
    seen.add(id.toLowerCase());
    out.push({ id, title: String(s.title || id) });
  }
  return out;
}

/** The Markdown text of section number `index` (## headings outside fenced code; like sanitize._md_split), or null. */
export function mdSectionSource(content, index) {
  const lines = String(content || "").split(/(?<=\n)/);
  const chunks = [];
  let fence = null, current = null;
  for (const line of lines) {
    const marker = /^\s*(```|~~~)/.exec(line);
    if (marker) fence = fence === marker[1] ? null : fence || marker[1];
    if (fence === null && !marker && /^##\s+\S/.test(line) && !line.startsWith("###")) {
      if (current !== null) chunks.push(current);
      current = line;
      continue;
    }
    if (current !== null) current += line;
  }
  if (current !== null) chunks.push(current);
  return index >= 0 && index < chunks.length ? chunks[index] : null;
}

/** Documents in list order: the project memory first, then the most recently updated. */
export function sortDocs(docs) {
  return [...(docs || [])].sort((a, b) => (b.slug === MEMORY_SLUG) - (a.slug === MEMORY_SLUG) || (Number(b.updated_at) || 0) - (Number(a.updated_at) || 0));
}

/** Search snippets mark hits with [ ]: [{text, hit}] parts for the page to draw. */
export function snippetParts(snippet) {
  const parts = [];
  const re = /\[([^\[\]]{1,200})\]/g;
  let last = 0, m;
  const text = String(snippet || "");
  while ((m = re.exec(text))) {
    if (m.index > last) parts.push({ text: text.slice(last, m.index), hit: false });
    parts.push({ text: m[1], hit: true });
    last = m.index + m[0].length;
  }
  if (last < text.length) parts.push({ text: text.slice(last), hit: false });
  return parts;
}

/** UTF-8 length of a string (the server's limits are in bytes). */
export function utf8Bytes(text) {
  let n = 0;
  for (const ch of String(text || "")) {
    const c = ch.codePointAt(0);
    n += c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4;
  }
  return n;
}

/** A who-label for a party of the timeline ({type, id?, name?}): 我 / @名字 / 系统 / 所有人. */
export function partyLabel(party) {
  if (!party) return "";
  if (party.type === "owner") return "我";
  if (party.type === "system") return "系统";
  if (party.type === "all") return "所有人";
  if (party.type === "member") return `@${party.name || "?"}`;
  return "?";
}

/** The newest message id of a list (ULIDs sort by time). */
export function newestId(messages) {
  let best = null;
  for (const m of messages || []) if (m && m.id && (!best || m.id > best)) best = m.id;
  return best;
}

/** Merge a page of messages into a list kept sorted by id (no duplicates; a newer copy replaces an older one). */
export function mergeMessages(list, page) {
  const map = new Map((list || []).map((m) => [m.id, m]));
  for (const m of page || []) if (m && m.id) map.set(m.id, m);
  return Array.from(map.values()).sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}
