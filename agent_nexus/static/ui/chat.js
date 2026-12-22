// Agent chat (docs/agent-chat.md §3, §4, §10, §11, §16): session sidebar grouped by CLI, a light head line
// (会话列表 · title · ⋯), unified event stream and the composer (§21): above the box the working line, notes, the send
// queue and attachments; in the box only the text and one button (发送 / 停止 / 加入队列); below it the chips
// (+ · 运行设备 / Agent / 目录 / 权限 · 模型 / 思考强度) and the context-usage ring.
//
//   import { mountChat } from "/ui/chat.js";
//   const chat = mountChat(container, api, {onLogin(kind, device, command, info) {…}, onEditPrompts(device) {…},
//                                           localDevice: true /* false: no synthetic 本机 entry (the cloud console) */,
//                                           storageKey: "anx-chat:local" /* §16.2: the state kept per console */,
//                                           persistent: true /* keep running while detached (ui/chat-page.js) */,
//                                           want: {device, kind, session: {kind, id}, fresh} /* URL params, win over storage */});
//   chat.apply(want);  // later URL params (#/chat?device=&kind=&session=)
//   chat.destroy();    // stops polling (without `persistent` also by itself once the container leaves the document)
//
// `api` adapts the console's transport so the same component runs in the cloud console and the local one:
//   call(op, params, device) -> Promise<result>   POST JSON → JSON; `device` = runner device id from devices()
//                                                 (cloud: /api/devices/{device}/agents/{op};
//                                                  local: /api/agents/local/{op} for 本机, /api/agents/remote/{device}/{op})
//   devices()               -> Promise<[{id, name, online, self, hint?}]>   (hint: why a device can't be picked)
//   devicesNote()           -> string (optional): a line under the 运行设备 menu, e.g. why remote devices are missing
//   conversation(address)   -> Promise<{messages, asks}>   (me ↔ the run's mailbox address, §10)
//   answerAsk(id, answer)   -> Promise<result>             answer = {choice} | {choices} | {text}
//   openAsks()              -> Promise<{counts} | {asks}> (optional)  the owner's open asks (§3 待回答); without it
//                                                 the chat reads GET /api/inbox/asks?state=open&group=from itself
//                                                 when `conversation` exists

import { el, icon, mount, toast, modal, drawer, confirmDialog, relTime, copy, bytes, fetchJSON } from "./ui.js";
import {
  xicon, KINDS, KIND_ORDER, kindLabel as baseLabel, kindShort as baseShort, kindMark as baseMark, callOp, normalizeAgents, agentStatus, notReadyReason,
  watchInstall, progressBar, jobActive, loginCommand, shortPath, toSeconds, mountTmpManager,
} from "./agent-admin.js";
import { mountPromptEditor } from "./prompts.js";
import { isNetworkPath, parseBlocks, stableCut } from "./markdown.js";
import { mergeCatalog, mountSlashMenu, previewCommand, routeCommand } from "./slash-menu.js";
import { sessionSections, sessionKey, forkMenuItems } from "./session-tree.js";
import { mountSideResize } from "./side-resize.js";
import { toolDisplay, formatToolInput, formatToolOutput, baseName, toolImages, viewPrefs } from "./tool-format.js";
import { fileMessageNode, imagePlaceholder, showImageModal } from "./file-message.js";
import * as SQ from "./send-queue.js";
import { projectPermissionChip } from "./project-model.js";

const PERMISSIONS = [
  ["ask", "需要审批", "改文件、运行命令前先问你"],
  ["edits", "自动改文件", "直接修改工作目录里的文件，其他操作仍需审批"],
  ["readonly", "只读", "只读取和分析，不做任何修改"],
  ["full", "完全信任", "不再询问，可以执行任何命令"],
];
const PERMISSION_LABEL = Object.fromEntries(PERMISSIONS.map(([key, label]) => [key, label]));
// A CLI that cannot ask before each action (Codex exec) runs "ask" as a sandbox: say exactly that.
const NO_APPROVAL_ASK = ["沙箱内自动执行", "不支持逐项审批：只能在工作目录里改文件、运行命令，越界的操作会被沙箱拒绝"];
const EXAMPLES = [
  ["梳理项目结构", "梳理这个项目的结构，告诉我先读哪几个文件"],
  ["修复失败的测试", "运行测试，找出失败的原因并修复"],
  ["写提交说明", "看看工作区里未提交的改动，帮我写一条提交说明"],
  ["检查依赖", "检查依赖里有没有需要升级的安全问题，列出来但先别改"],
];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// §16.2: a hidden page keeps its long-poll for this long, then pauses until it is shown again.
export const PAUSE_HIDDEN_MS = 10 * 60 * 1000;

/** §16.2: the chat state of one console, one JSON object under `anx-chat:<console>`. */
export function chatStore(key) {
  const read = () => {
    try { const raw = localStorage.getItem(key); const value = raw ? JSON.parse(raw) : {}; return value && typeof value === "object" ? value : {}; } catch { return {}; }
  };
  return {
    key, read,
    write(patch) {
      const next = { ...read(), ...patch };
      try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* private mode / quota */ }
      return next;
    },
  };
}

/**
 * One device's remembered choices ({kind, workdir, permission, preset, context, session, rid}) in a stored chat
 * state: its `byDevice` entry. The top-level fields are the last device's, so they count only in a state without
 * `byDevice`, and only for that device -- else the previous device's workdir leaks onto a newly chosen one.
 */
export function devicePrefs(stored, id) {
  const st = stored && typeof stored === "object" ? stored : {};
  const byDevice = st.byDevice && typeof st.byDevice === "object" ? st.byDevice : {};
  if (Object.keys(byDevice).length) return byDevice[id ?? "local"] || {};
  return st.device === id ? st : {};   // a state written before byDevice existed
}

// ---------------------------------------------------------------- permission modes (docs/agent-chat.md §5)

const PERMISSION_KEYS = PERMISSIONS.map(([key]) => key);

/**
 * The mode a conversation's permission chip stands for (§5): what the owner changed on the chip in this window for
 * it (`chosen`), else the session's own remembered choice (`session`: the device's metadata, full trust included),
 * else this window's default for a new chat (`own`, never full).
 */
export function wantedPermission({ chosen = null, session = null, own = "ask" } = {}) {
  for (const mode of [chosen, session, own]) if (PERMISSION_LABEL[mode]) return mode;
  return "ask";
}

/**
 * What the chip shows for the wanted mode `want`: the mode itself when the CLI has it (`modes`) and the device allows
 * it (`fullAllowed`: agent_info.policy.full, agents.allow_full_remote), else the first allowed mode below it (never
 * full). `capped`: why it is lower -- "gate" (the device does not allow remote full trust: the session keeps its
 * choice, which applies again once the device allows it), "cli" (the CLI lacks the mode), or null.
 */
export function permissionView(want, { modes = PERMISSION_KEYS, fullAllowed = true } = {}) {
  const usable = (key) => modes.includes(key) && (key !== "full" || fullAllowed);
  if (usable(want)) return { mode: want, capped: null };
  const mode = modes.find((key) => key !== "full" && usable(key)) || "ask";
  return { mode, capped: want === "full" && modes.includes("full") && !fullAllowed ? "gate" : "cli" };
}

/**
 * A device's remembered permission choice per session (`perms`: "kind:id" -> mode) with `mode` for `key`, the most
 * recent last and at most `max` of them. The device's metadata is the source (agent_session_read `permission`); this
 * is what a window shows before that answer arrives, and for devices too old to give one.
 */
export function rememberPermission(perms, key, mode, { max = 200 } = {}) {
  const next = { ...(perms && typeof perms === "object" ? perms : {}) };
  if (!key || !PERMISSION_LABEL[mode]) return next;
  delete next[key];
  next[key] = mode;
  const keys = Object.keys(next);
  for (const old of keys.slice(0, Math.max(0, keys.length - max))) delete next[old];
  return next;
}

// ---------------------------------------------------------------- folders on other devices (§1 mode gateway)

// file names a sent attachment previews as text (the rest download)
const TEXT_NAME = /\.(?:md|markdown|txt|log|json|jsonl|ya?ml|toml|ini|cfg|conf|env|csv|tsv|xml|html?|css|scss|less|js|mjs|cjs|jsx|ts|tsx|vue|svelte|py|pyi|rb|go|rs|java|kt|kts|swift|c|cc|cpp|cxx|h|hh|hpp|cs|php|sh|bash|zsh|ps1|psm1|bat|cmd|sql|lua|pl|r|dart|scala|gradle|proto|diff|patch)$/i;
const folderBase = (path) => String(path || "").replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean).pop() || String(path || "");

/**
 * The devices a run on `runner` can work on through the gateway, from the chat's device list: every device but the
 * runner itself with an id on the gateway (本机 of the local console carries it as `gid`). `id` is that gateway id
 * (the context's device), `call` the id the console's api takes for the device's own ops (null = 本机), `online`
 * whether the gateway reaches it (`reachable`; a device without agents/1 still serves use_device), `agents` whether
 * its own AgentHub answers (agent_dirs: its recent folders, workspaces, browsing), `files` whether files/1 lists it.
 */
export function contextTargets(devices, runner) {
  if (typeof runner === "string" && runner.startsWith("peer.")) {
    const peer = devices?.find?.(d => d.id === runner);
    const self = devices?.find?.(d => d.self);
    if (!peer?.self_id || !self) return [];
    return [{ id: peer.self_id, call: null, self: true, name: "本机（独立组网）",
      online: true, agents: true, files: false, workdirs: self.workdirs || [] }];
  }
  const out = [];
  for (const d of Array.isArray(devices) ? devices : []) {
    if (!d || d.peerNetwork || (d.self && runner === null) || (d.id != null && d.id === runner)) continue;
    const id = d.id || d.gid;
    if (!id || (d.gid && d.gid === runner)) continue;
    const agents = d.online !== false;
    out.push({ id, call: d.id ?? null, self: !!d.self, name: d.self ? `本机${d.name && d.name !== "本机" ? `（${d.name}）` : ""}` : d.name || id,
      online: d.reachable !== undefined ? !!d.reachable : agents, agents, files: !!d.files,
      workdirs: Array.isArray(d.workdirs) ? d.workdirs.filter((w) => w && w.path) : [], hint: d.hint || "" });
  }
  return out;
}

/**
 * The folders the 目录 menu offers for one other device, newest first and each once: the folders this console used
 * there (`used`: [{device, workdir}], newest first), its own recent folders and workspaces (agent_dirs, when its
 * AgentHub answers), its registered workdirs (the device list). `limit` cuts the list.
 */
export function targetFolders(target, { used = [], dirs = null, limit = 4 } = {}) {
  const seen = new Set(), out = [];
  const push = (path, name, from) => {
    if (typeof path !== "string" || !path || seen.has(path)) return;
    seen.add(path);
    out.push({ path, name: name || folderBase(path), from });
  };
  for (const u of used) if (u && u.device === target.id) push(u.workdir, "", "used");
  for (const r of dirs?.recent || []) push(typeof r === "string" ? r : r?.path, "", "recent");
  for (const w of dirs?.workspaces || []) push(typeof w === "string" ? w : w?.path, typeof w === "string" ? "" : w?.name, "workspace");
  for (const w of target.workdirs || []) push(w.path, w.name, "workspace");
  return out.slice(0, limit);
}

/** The 目录 chip: {value, title}; in gateway mode "<folder> · <device>" with the whole story in the title. */
export function folderChip({ workdir, context, runnerName, targetName, independent = false }) {
  if (context?.mode === "gateway" && context.workdir) {
    const device = targetName || context.device;
    return { value: folderBase(context.workdir), device, gateway: true,
      title: independent ? `目录：${device} 上的 ${context.workdir}（独立组网；运行设备 ${runnerName}）`
        : `目录：${device} 上的 ${context.workdir}（经网关；CLI 在 ${runnerName} 上运行）` };
  }
  // no folder: the CLI works in the session's own folder on the run device (~/.agent-nexus/chats/<key>, §8)
  if (!workdir) return { value: "选择目录", device: "", gateway: false, title: "目录：未选择（在本会话自己的文件夹里工作）" };
  return { value: folderBase(shortPath(workdir)) || workdir, device: "", gateway: false, title: `目录：${workdir}` };
}

/**
 * Remember a gateway folder (newest first, each device+folder once, at most `max`), with the device's display name
 * so it still reads as that name while the device is not in the list (gateway out of reach, device removed).
 */
export function rememberTarget(list, device, workdir, { max = 24, name = "" } = {}) {
  const rest = (Array.isArray(list) ? list : []).filter((u) => u && !(u.device === device && u.workdir === workdir));
  return [{ device, workdir, ...(name ? { name } : {}) }, ...rest].slice(0, max);
}

// ---------------------------------------------------------------- API models (§16.4): kind = "api:<provider>/<model>"

export const isApiKind = (kind) => String(kind || "").startsWith("api:");
const apiName = (kind) => String(kind).slice(4).split("/").filter(Boolean).pop() || "API";
function kindLabel(kind, info) { return isApiKind(kind) && !info?.label ? apiName(kind) : baseLabel(kind, info); }
function kindShort(kind, info) { return isApiKind(kind) ? info?.label || apiName(kind) : baseShort(kind, info); }
// the CLI's mark; API kinds get their provider's mark or a bolt (kind-icons.js)
function kindMark(kind, opts = {}) { return baseMark(kind, opts); }

// ---------------------------------------------------------------- the model (§16.7)

/** What the console may send as `model` (registry.MODEL_RE on the device). */
export const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+=\[\]-]{0,99}$/;
export function verifiedCliModels(catalog) {
  if (!catalog || catalog.stale || !["cli", "saved"].includes(catalog.source)) return null;
  return (catalog.models || []).filter(m => !m.hidden && MODEL_RE.test(m.id || ""));
}
/** Whether the Agent's model can be chosen here: an older device tells nothing (no chip), API kinds are their model. */
export function modelChoosable(info, kind) {
  if (!kind || isApiKind(kind)) return false;
  const m = info?.models;
  return !!(m && (m.flag || m.protocol));
}
/** The chip's text: "默认模型" (with the CLI's own setting when known), else the model's label or its id. */
export function modelLabel(id, list = {}) {
  if (!id) return list.default ? `默认模型（${list.default}）` : "默认模型";
  const hit = (list.models || []).find((m) => m.id === id);
  return hit?.label && hit.label !== id ? `${hit.label}` : id;
}
/** The model menu's entries: default, the known models, the session's last one, then "其他模型…". */
export function modelMenuItems(list = {}, current = "", { cli = "CLI", last = "" } = {}) {
  const models = (list.models || []).filter((m) => !m.hidden || m.id === current);
  const items = [{ id: "", label: "默认模型", desc: `使用 ${cli} 自己的设置${list.default ? `（${list.default}）` : ""}`, checked: !current }];
  const lastNote = "这个会话上次用的";
  for (const m of models) {
    // the id only when it says more than the label (not "Sonnet" / "sonnet")
    const id = m.label && m.label.toLowerCase() !== String(m.id).toLowerCase() ? m.id : "";
    items.push({ id: m.id, label: m.label || m.id, desc: [id, m.desc || "", last && last === m.id ? lastNote : ""].filter(Boolean).join(" · "), checked: current === m.id });
  }
  if (current && !models.some((m) => m.id === current)) items.push({ id: current, label: current, desc: ["手动填写的模型", last === current ? lastNote : ""].filter(Boolean).join(" · "), checked: true });
  if (last && last !== current && !models.some((m) => m.id === last)) items.push({ id: last, label: last, desc: lastNote, checked: false });
  return items;
}

/** Whether a model list (agent_models) names `id` (hidden models count: Codex accepts them; case does not matter). */
export function modelListed(list = {}, id = "") {
  const wanted = String(id || "").toLowerCase();
  return !!wanted && (list.models || []).some((m) => String(m.id).toLowerCase() === wanted);
}
/** Keep the last good list: an answer without models (a CLI that failed once) never replaces one with models. */
export function mergeModelList(prev, next) {
  if (prev?.models?.length && !next?.models?.length) return { ...prev, ...next, models: prev.models, source: prev.source, stale: true };
  return { ...(prev || {}), ...(next || {}) };
}

// ---------------------------------------------------------------- 思考强度 (reasoning effort, §16.7)

/** Chinese names of the levels the CLIs use; anything else shows as it is (the raw value is always in the title). */
export const EFFORT_LABELS = { none: "关闭", minimal: "最低", low: "低", medium: "中", high: "高", xhigh: "超高", max: "极高", ultra: "极限" };
export function effortLabel(id) { return EFFORT_LABELS[id] || String(id || ""); }
/**
 * The levels the chosen model takes: its own (Codex lists them per model), else the CLI's (Claude's --effort);
 * `def` is what the CLI uses when none is chosen (its config, else the model's default). Empty: no 思考强度 chip.
 */
const BASIC_EFFORTS = ["low", "medium", "high"];
export function effortChoices(list = {}, model = "") {
  if (!list || !list.effort) return { efforts: [], def: "" };
  const models = list.models || [];
  const id = model || list.default || "";
  const hit = (id && models.find((m) => String(m.id).toLowerCase() === String(id).toLowerCase())) || (!model ? models.find((m) => m.default) : null);
  const raw = hit?.efforts?.length ? hit.efforts : list.efforts || [];   // Codex: per model; Claude: the CLI's
  let efforts = raw.map((e) => (typeof e === "string" ? { id: e } : e)).filter((e) => e && typeof e.id === "string" && e.id);
  // a list saved for a newer CLI version (this one's could not be read): only the levels every version takes, an
  // older CLI may refuse a newer one (max / ultra) when it loads its config
  if (list.catalog_newer) efforts = efforts.filter((e) => BASIC_EFFORTS.includes(e.id));
  return { efforts, def: list.default_effort || hit?.default_effort || "" };
}
/** The 思考强度 menu: 默认 (with what that is when known), then each level (Chinese name, its raw value and description). */
export function effortMenuItems(choices = {}, current = "") {
  const efforts = choices.efforts || [];
  const valid = efforts.some((e) => e.id === current) ? current : "";
  const items = [{ id: "", label: choices.def ? `默认（${effortLabel(choices.def)}）` : "默认", desc: "使用 CLI 自己的设置", title: choices.def || "", checked: !valid }];
  for (const e of efforts) {
    items.push({ id: e.id, label: effortLabel(e.id), desc: [e.id !== effortLabel(e.id) ? e.id : "", e.desc || ""].filter(Boolean).join(" · "), title: e.id, checked: valid === e.id });
  }
  return items;
}

// ---------------------------------------------------------------- 本机 MCP note

// 本机 MCP (docs/design.md "本机 MCP"): a run gets the Agent Nexus connector by itself (the agent-nexus entry, the
// user's own gateway connector, or per-run flags). Only when nothing can attach is there a note: which reason.
const NEXUS_MCP_DOWN = {
  off: "本机 MCP 已关闭", exposed: "本机 MCP 未开放", not_joined: "未加入网关", offline: "网关未连接",
  revoked: "已被吊销", locked: "已锁定", gateway_old: "网关版本过旧",
  device_access_off: "网关关闭了设备接入", rejected: "凭据不被网关接受",
};
export function nexusMcpNote(info) {
  if (!info) return null;
  const nx = info.nexus_mcp;
  if (!nx) { // an older device: only its config-file check
    return info.gateway_mcp === false ? { text: "未检测到网关连接器", down: "未检测到网关连接器", title: "在运行设备上添加网关 MCP（网关控制台 → 设置 → 在 AI 客户端中添加 Agent Nexus）" } : null;
  }
  if (nx.state === "gateway_account" && nx.run_only) return null; // Codex: the 本机 MCP is attached per run instead
  if (nx.state === "gateway_account" && nx.kind === "codex" && NEXUS_MCP_DOWN[nx.local_state]) {
    const down = NEXUS_MCP_DOWN[nx.local_state];
    return { text: `Agent Nexus MCP：${down}`, down, title: `Codex 的 ChatGPT 账户连接器的工具需要审批，codex exec 无法审批；本机 MCP 不可用（${nx.local_reason || down}），对话里调用不了 Agent Nexus 工具（本机控制台 → 设置 → 本机 MCP）` };
  }
  if (nx.state === "gateway_account" && nx.stale) {
    return { text: "Agent Nexus 连接器过时", down: "连接器过时", title: nx.label || "账户里的 Agent Nexus 连接器工具列表过时：到它的连接器设置里刷新" };
  }
  if (["gateway_config", "gateway_account", "both", "unknown", "name_taken"].includes(nx.state)) return null;
  const down = NEXUS_MCP_DOWN[nx.local_state] || (nx.state === "unsupported" && !nx.attach ? "这个 CLI 接不了" : "");
  if (!down) return null;
  const reason = NEXUS_MCP_DOWN[nx.local_state] ? nx.local_reason || down : nx.label || down;
  return { text: `Agent Nexus MCP：${down}`, down, title: `${reason}（本机控制台 → 设置 → 本机 MCP）` };
}

// ---------------------------------------------------------------- context usage (§16.3)

/** 872100 -> "872.1K", 1000000 -> "1M" (the ring's title and its no-limit count). */
export function tokenCount(n) {
  const v = Math.max(0, Number(n) || 0);
  const trim = (x) => x.toFixed(1).replace(/\.0$/, "");
  return v >= 1e6 ? `${trim(v / 1e6)}M` : v >= 1e3 ? `${trim(v / 1e3)}K` : String(Math.round(v));
}

/** {used, limit, model} -> {pct|null, tone: ""|warn|bad, title}; null when nothing is known yet. */
export function usageView(context) {
  if (!context || !(Number(context.used) >= 0) || context.used === null) return null;
  const used = Number(context.used) || 0;
  const limit = Number(context.limit) > 0 ? Number(context.limit) : null;
  const model = context.model ? `· 模型 ${context.model}` : "";
  if (!limit) return { pct: null, tone: "", title: `已用 ${tokenCount(used)}（上限未知）${model}` };
  const ratio = used / limit;
  const pct = Math.round(ratio * 100);
  return { pct, ratio, tone: ratio > 0.95 ? "bad" : ratio > 0.8 ? "warn" : "", title: `已用 ${tokenCount(used)} / ${tokenCount(limit)}（${pct}%）${model}` };
}

function usageRing(view) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 18 18"); svg.setAttribute("width", "18"); svg.setAttribute("height", "18"); svg.setAttribute("aria-hidden", "true");
  const r = 7, c = 2 * Math.PI * r;
  const track = document.createElementNS(ns, "circle");
  const bar = document.createElementNS(ns, "circle");
  for (const node of [track, bar]) { node.setAttribute("cx", "9"); node.setAttribute("cy", "9"); node.setAttribute("r", String(r)); }
  track.setAttribute("class", "chat-usage-track");
  bar.setAttribute("class", "chat-usage-bar");
  bar.setAttribute("stroke-dasharray", `${(Math.min(1, view.ratio) * c).toFixed(2)} ${c.toFixed(2)}`);
  // starts at 12 o'clock and fills counter-clockwise (mirrored), like the ring of the CLIs' own apps
  bar.setAttribute("transform", "translate(18 0) scale(-1 1) rotate(-90 9 9)");
  svg.append(track, bar);
  return svg;
}

// ---------------------------------------------------------------- popovers and menus (appended to <body>)

let openPop = null;
function closePop() { openPop?.close(); }
// Popovers opened from the keyboard focus their first item; opened by pointer they focus the panel
// (arrow keys still work) so no focus ring flashes on a mouse click.
let keyboardUse = false;
if (typeof document !== "undefined") {   // (the module also loads without a DOM: tests/test_chat_page_ui.cjs)
  document.addEventListener("keydown", () => { keyboardUse = true; }, true);
  document.addEventListener("pointerdown", () => { keyboardUse = false; }, true);
}

function placePop(panel, anchor, align, above = false) {
  const rect = anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : { left: anchor.x, right: anchor.x, top: anchor.y, bottom: anchor.y };
  const vw = window.innerWidth, vh = window.innerHeight;
  panel.style.maxWidth = `${vw - 16}px`;
  const w = panel.offsetWidth, h = panel.offsetHeight;
  let left = align === "end" ? rect.right - w : rect.left;
  left = Math.max(8, Math.min(left, vw - w - 8));
  let top = rect.bottom + 6;
  if ((above || top + h > vh - 8) && rect.top - h - 6 > 8) top = rect.top - h - 6;
  top = Math.max(8, Math.min(top, vh - h - 8));
  Object.assign(panel.style, { position: "fixed", left: `${Math.round(left)}px`, top: `${Math.round(top)}px` });
}

function popover(anchor, content, { align = "start", role = "dialog", label = "", cls = "", onClose = null, above = false } = {}) {
  closePop();
  const panel = el("div", { class: `menu chat-pop ${cls}`, role, "aria-label": label || null, tabindex: "-1" }, content);
  document.body.append(panel);
  placePop(panel, anchor, align, above);
  const isEl = anchor instanceof Element;
  const outside = (event) => { if (!panel.contains(event.target) && !(isEl && anchor.contains(event.target))) close(); };
  const onKey = (event) => {
    if (event.key === "Escape") { event.stopPropagation(); close(); if (isEl) anchor.focus(); return; }
    if ((event.key === "ArrowDown" || event.key === "ArrowUp") && !event.target.closest?.("select")) {
      const items = Array.from(panel.querySelectorAll("button:not(:disabled), input:not(:disabled), [tabindex='0']"));
      if (!items.length) return;
      const index = items.indexOf(document.activeElement);
      const next = event.key === "ArrowDown" ? (index + 1) % items.length : (index <= 0 ? items.length - 1 : index - 1);
      items[next].focus();
      event.preventDefault();
    }
  };
  const onResize = () => close();
  document.addEventListener("pointerdown", outside, true);
  document.addEventListener("keydown", onKey, true);
  window.addEventListener("resize", onResize);
  if (isEl) anchor.setAttribute("aria-expanded", "true");
  function close() {
    if (!panel.isConnected) return;
    panel.remove();
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", onResize);
    if (isEl) anchor.setAttribute("aria-expanded", "false");
    if (openPop?.panel === panel) openPop = null;
    onClose?.();
  }
  openPop = { close, panel, reposition: () => placePop(panel, anchor, align, above) };
  const viaKeyboard = keyboardUse;
  requestAnimationFrame(() => {
    const first = viaKeyboard && (panel.querySelector("[aria-checked='true'], [aria-selected='true']") || panel.querySelector("button:not(:disabled), input"));
    (first || panel).focus({ preventScroll: true });
  });
  return openPop;
}

/** items: [{label, desc, icon, checked, toggle, disabled, danger, hint, onClick} | "sep" | {heading}] (toggle: a checkbox item) */
function menu(anchor, items, opts = {}) {
  let pop;
  const nodes = items.map((item) => {
    if (item === "sep") return el("div", { class: "menu-sep", role: "separator" });
    if (item.heading) return el("div", { class: "chat-menu-heading" }, item.heading);
    const radio = item.checked !== undefined;
    return el("button", {
      class: `menu-item chat-menu-item ${item.danger ? "danger" : ""} ${item.desc ? "two-line" : ""}`, type: "button",
      role: radio ? (item.toggle ? "menuitemcheckbox" : "menuitemradio") : "menuitem", "aria-checked": radio ? String(!!item.checked) : null, disabled: !!item.disabled, title: item.title || null,
      onclick: () => { pop.close(); item.onClick?.(); },
    },
    item.icon ? xicon(item.icon, { size: 15 }) : radio ? el("span", { class: "chat-menu-tick" }, item.checked ? xicon("check", { size: 14 }) : null) : null,
    el("span", { class: "chat-menu-text" }, el("span", { class: "truncate" }, item.label), item.desc ? el("span", { class: "chat-menu-desc" }, item.desc) : null),
    item.hint ? el("span", { class: "chat-menu-hint" }, item.hint) : null);
  });
  pop = popover(anchor, nodes, { role: "menu", ...opts });
  return pop;
}

// ---------------------------------------------------------------- markdown (text only; never innerHTML, §17)
// markdown.js parses into a tree of plain objects; this builds it with el() and text nodes only. Attributes come
// from a fixed list: href only http(s)/mailto, img src only a data:image URL (of the text itself, or built here
// from the device's bytes), list start only a parsed integer, task checkboxes always disabled.

const SAFE_HREF = /^(?:https?:\/\/|mailto:)/i;
export const DATA_IMAGE = /^data:image\/(?:png|jpe?g|gif|webp|bmp|avif|svg\+xml);base64,[A-Za-z0-9+/=\s]+$/i;
const DATA_IMAGE_MAX = 7 * 1024 * 1024;   // a 5 MB image as base64

function codeBlock(code, lang = "") {
  return el("div", { class: "chat-code" },
    el("div", { class: "chat-code-head" }, el("span", {}, lang || "代码"),
      el("button", { class: "chat-code-copy", type: "button", "aria-label": "复制代码", onclick: () => copy(code) }, icon("copy", { size: 13 }), "复制")),
    el("pre", {}, el("code", {}, code)));
}

/** An external image is never fetched on its own (privacy): a click loads it (or opens it, where the CSP forbids). */
function externalImage(n, ctx) {
  let host = "";
  try { host = new URL(n.src).host; } catch { host = ""; }
  const box = el("span", { class: "chat-img-ext" });
  const button = el("button", { class: "btn btn-sm btn-ghost", type: "button", title: n.src,
    onclick: () => {
      if (!ctx.externalImages) { window.open(n.src, "_blank", "noopener,noreferrer"); return; }
      // a click opens it in a new tab (it is not the device's: no lightbox), so the cursor says "open", not zoom
      const img = el("img", { class: "chat-img ext", alt: n.alt || "", referrerpolicy: "no-referrer", src: n.src, title: `${n.src}（点击在新标签页打开）` });
      img.addEventListener("click", () => window.open(n.src, "_blank", "noopener,noreferrer"));
      img.addEventListener("error", () => {
        // unreachable host / not an image: a clear state with a retry and the link, never the broken-image glyph
        const failed = el("span", { class: "chat-img-ext failed", title: n.src },
          icon("image", { size: 14 }), el("span", {}, `外部图片加载失败${host ? `（${host}）` : ""}`),
          el("button", { class: "btn btn-sm btn-ghost", type: "button", onclick: () => { const again = externalImage(n, ctx); failed.replaceWith(again); again.querySelector("button")?.click(); } }, "重试"),
          el("button", { class: "btn btn-sm btn-ghost", type: "button", onclick: () => window.open(n.src, "_blank", "noopener,noreferrer") }, icon("external-link", { size: 13 }), "在新标签页打开"));
        img.replaceWith(failed);
      }, { once: true });
      box.replaceWith(img);
    } }, icon("image", { size: 14 }), ctx.externalImages ? `加载外部图片${host ? `（${host}）` : ""}` : `打开外部图片${host ? `（${host}）` : ""}`);
  box.append(button, n.alt ? el("span", { class: "faint xs" }, n.alt) : null);
  return box;
}

function mdNode(n, ctx) {
  const kids = () => renderTree(n.children || [], ctx);
  switch (n.t) {
    case "text": return document.createTextNode(n.text);
    case "code": return el("code", { class: "chat-ic" }, n.text);
    case "strong": return el("strong", {}, kids());
    case "em": return el("em", {}, kids());
    case "del": return el("del", {}, kids());
    case "span": return el("span", {}, kids());
    case "link": return SAFE_HREF.test(n.href) ? el("a", { href: n.href, target: "_blank", rel: "noopener noreferrer" }, kids()) : el("span", {}, kids());
    case "file": return ctx.file ? ctx.file(n, n.children ? kids() : null) : el("span", { class: `chat-path${n.code ? " mono" : ""}` }, n.children ? kids() : n.text);
    case "img": {
      // 显示图片 off (§11): one line per image; a click shows that one (external images already wait for a click)
      if (ctx.hideImages && !n.external) return imagePlaceholder(() => mdNode(n, { ...ctx, hideImages: false }), n.alt || n.path || "");
      if (n.data) return typeof n.src === "string" && n.src.length <= DATA_IMAGE_MAX && DATA_IMAGE.test(n.src) ? el("img", { class: "chat-img", alt: n.alt || "", src: n.src }) : document.createTextNode(n.alt || "[图片]");
      if (n.external) return externalImage(n, ctx);
      return ctx.image ? ctx.image(n) : el("span", { class: "chat-path mono" }, n.alt ? `[图片：${n.alt}] ` : "[图片] ", n.path);
    }
    case "p": return el("p", {}, kids());
    case "h": return el("div", { class: `chat-h h${Math.min(4, Math.max(1, Number(n.level) || 1))}` }, kids());
    case "hr": return el("hr", {});
    case "pre": return codeBlock(n.text, n.lang);
    case "quote": return el("blockquote", {}, kids());
    case "ul": case "ol": {
      const start = n.t === "ol" && Number.isInteger(n.start) && n.start !== 1 ? String(n.start) : null;
      return el(n.t, { start }, kids());
    }
    case "li": return el("li", { class: n.task === null || n.task === undefined ? null : "task" },
      n.task === null || n.task === undefined ? null : el("input", { type: "checkbox", disabled: true, checked: !!n.task, "aria-label": n.task ? "已完成" : "未完成" }),
      kids());
    case "table": {
      const align = (i) => (["left", "right", "center"].includes(n.align?.[i]) ? { textAlign: n.align[i] } : null);
      return el("div", { class: "chat-table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, (n.head || []).map((cell, i) => el("th", { style: align(i) }, renderTree(cell, ctx))))),
        el("tbody", {}, (n.rows || []).map((row) => el("tr", {}, row.map((cell, i) => el("td", { style: align(i) }, renderTree(cell, ctx))))))));
    }
    default: return null;
  }
}

/** DOM nodes for a parsed tree (block or inline nodes). `ctx`: {file(n, kids), image(n), externalImages, hideImages}. */
export function renderTree(nodes, ctx = {}) {
  const out = [];
  for (const n of nodes || []) { const node = mdNode(n, ctx); if (node) out.push(node); }
  return out;
}

export function renderMarkdown(text, ctx = {}) {
  return el("div", { class: "chat-md" }, renderTree(parseBlocks(text), ctx));
}

/** 富文本显示 off (§11): a message's text exactly as written, preformatted (no markdown at all). */
export function plainText(text) {
  return el("div", { class: "chat-plain" }, String(text || ""));
}

function diffView(diff) {
  return el("pre", { class: "chat-diff" }, String(diff || "").split("\n").map((line) => {
    const cls = line.startsWith("@@") ? "hunk" : line.startsWith("+++") || line.startsWith("---") ? "file" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    return el("span", { class: cls }, line || " ");
  }));
}

function diffStats(diff) {
  let add = 0, del = 0;
  for (const line of String(diff || "").split("\n")) {
    if (line.startsWith("+") && !line.startsWith("+++")) add += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) del += 1;
  }
  return { add, del };
}

function compact(n) {
  const v = Number(n) || 0;
  return v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(1)}k` : String(v);
}

/**
 * Open asks counted per mailbox address: the session list's 待回答 badges (§3). Takes the asks themselves
 * ({from_address | asker, from}) or the gateway's per-asker counts ({from_address, from, open}). Each is counted
 * under both its raw address (name@<agent_id>) and its display form (name@<alias or hostname>, what session and
 * run rows carry), once per distinct form.
 */
export function askCounts(asks) {
  const counts = new Map();
  for (const a of Array.isArray(asks) ? asks : []) {
    if (!a || (a.state && a.state !== "open")) continue;
    const n = a.open === undefined ? 1 : Number(a.open) || 0;
    if (n <= 0) continue;
    const forms = new Set([a.from_address || a.asker, a.from].filter((x) => typeof x === "string" && x));
    for (const address of forms) counts.set(address, (counts.get(address) || 0) + n);
  }
  return counts;
}
const sameCounts = (a, b) => a.size === b.size && [...a].every(([k, v]) => b.get(k) === v);

// ---------------------------------------------------------------- attachments (§18)

/** The name an attachment is uploaded under: a pasted screenshot ("image.png", or no name) gets a dated one. */
export function pastedName(file, now = new Date()) {
  const type = String(file?.type || "");
  if (file?.name && !/^image\.(png|jpe?g|gif|webp)$/i.test(file.name)) return file.name;
  if (!type.startsWith("image/")) return file?.name || "file";
  const ext = (type.split("/")[1] || "png").replace("jpeg", "jpg").replace(/[^a-z0-9]/g, "") || "png";
  const pad = (n) => String(n).padStart(2, "0");
  return `截图-${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.${ext}`;
}
/** Bytes as base64, in slices (String.fromCharCode on a whole 512 KiB chunk overflows the call stack). */
export function toB64(buf) {
  let bin = "";
  for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  return btoa(bin);
}

// ---------------------------------------------------------------- the component

export function mountChat(container, api, opts = {}) {
  const store = chatStore(opts.storageKey || "anx-chat:local");
  let openAsks = new Map();   // mailbox address → open asks (§3 待回答, refreshAsks)
  const S = {
    devices: [], device: null, agents: [], dirs: null, presets: [], runs: [],
    kind: null, workdir: "", permission: "ask", preset: "default", context: { mode: "direct", device: "", workdir: "" },
    sessions: [], sessionsState: "loading", sessionsError: "", filterKind: "all", query: "",
    sidebarSource: "agent-nexus", sidebarDevice: "",
    session: null, rid: null, cursor: 0, runState: "idle", sessionId: null, address: null,
    deviceError: "", loading: true, gen: 0, alive: true, usage: null,
    // the model per CLI kind (aliases are the same everywhere, so not per device); modelLists: per "device:kind"; runModel: what the open run uses
    modelByRunner: {}, modelLists: {}, runModel: null,
    // runPermission: the open run's own permission mode (the chip may show another one: sent with the next message);
    // sessionPermission: the open session's own remembered choice (§5: the device's metadata, full trust included --
    // a reload, another window, a closed and reopened run all continue with it); chosenPermission: a change the owner
    // made on the chip in this window for this conversation, until it is sent; ownPermission: this window's default
    // for a new chat (never full: a new chat's full trust needs confirmFull); permissionCapped: the wanted mode the
    // device's gate (agents.allow_full_remote) runs lower right now, shown on the chip, or null; permMemory: the
    // device's remembered choices per session (persist(), `perms`)
    runPermission: null, ownPermission: "ask", sessionPermission: null, chosenPermission: null, permissionCapped: null, permMemory: {},
    // 思考强度 per "device:kind" ("" = the CLI's default), changed only when the owner picks one; sessionEffort: the
    // open session's / run's own level (shown while it is open, never written to effortBy); runEffort: what the run uses
    effortBy: {}, sessionEffort: null, runEffort: null,
    // caps: what the device's AgentHub can do beyond the first agents/1 ops (agent_info.caps: attachments, relocate);
    // relocateTo: the folder a session whose own folder is gone will be continued in (§19)
    caps: null, relocateTo: null,
    // project: the open session's project ({id, name, member_id, member_name}, docs/projects.md §12.6): its permission
    // is the project's (the chip is locked, a send carries none) and the context line names the project
    project: null,
  };
  {
    const saved = store.read();
    if (saved.modelByRunner && typeof saved.modelByRunner === "object") S.modelByRunner = { ...saved.modelByRunner };
    else if (saved.modelByKind && typeof saved.modelByKind === "object") {
      // Keep an older saved CLI preference only on the device it was last used on.
      S.modelByRunner = Object.fromEntries(Object.entries(saved.modelByKind).map(([kind, model]) => [`${saved.device ?? ""}:${kind}`, model]));
    }
  }
  { const stored = store.read().effortBy; if (stored && typeof stored === "object") S.effortBy = { ...stored }; }
  // 显示图片 / 富文本显示 (⋯ menu, §11): this viewer's own, both on by default
  let view = viewPrefs(store.read());
  const installs = new Map();   // kind -> {watch, job}
  let convTimer = null;
  let fellBack = false;         // the "device offline, using another" toast is said once

  // --- skeleton
  const sideList = el("div", { class: "chat-sessions", role: "list", "aria-label": "会话" });
  const sidebarFilters = el("button", { class: "btn btn-ghost btn-sm chat-side-filter", type: "button",
    "aria-label": "筛选会话", title: "筛选会话", "aria-haspopup": "dialog", "aria-expanded": "false",
    onclick: e => openSidebarFilters(e.currentTarget) }, icon("sliders-horizontal", { size: 15 }), "筛选");
  const search = el("input", { class: "input chat-search", type: "search", placeholder: "搜索会话或目录", "aria-label": "搜索会话",
    oninput: () => { S.query = search.value.trim().toLowerCase(); renderSessions(); } });
  const side = el("aside", { class: "chat-side", "aria-label": "会话列表" },
    el("div", { class: "chat-side-head" },
      el("h2", {}, "会话"),
      el("button", { class: "btn btn-sm chat-new", type: "button", onclick: () => newChat() }, xicon("square-pen", { size: 14 }), "新对话"), sidebarFilters,
      el("button", { class: "btn btn-ghost btn-icon btn-sm chat-side-collapse", type: "button", "aria-label": "收起会话列表", title: "收起会话列表", onclick: () => setCollapsed(true) }, icon("panel-left", { size: 16 })),
      el("button", { class: "btn btn-ghost btn-icon btn-sm chat-side-close", type: "button", "aria-label": "收起会话列表", onclick: () => toggleSide(false) }, icon("x", { size: 16 }))),
    el("div", { class: "input-icon chat-search-wrap" }, icon("search", { size: 15 }), search),
    sideList);
  const scrim = el("div", { class: "chat-scrim", onclick: () => toggleSide(false) });

  // A light head line (session toggle · title · ⋯) and the composer's chip row (运行设备 / Agent / 目录 / 权限).
  const sideBtn = el("button", { class: "btn btn-ghost btn-sm chat-side-toggle", type: "button",
    "aria-label": "会话列表", title: "打开或收起会话列表", onclick: () => sideButton() },
    icon("panel-left", { size: 17 }), "会话");
  const headTitle = el("span", { class: "chat-head-title truncate" });
  const moreBtn = el("button", { class: "btn btn-ghost btn-icon btn-sm chat-more", type: "button", "aria-label": "更多设置", title: "提示词预设、临时目录", "aria-haspopup": "menu",
    onclick: (event) => moreMenu(event.currentTarget) }, icon("ellipsis", { size: 18 }));
  const head = el("div", { class: "chat-head" }, sideBtn, headTitle, moreBtn);
  const chips = el("div", { class: "chat-chips", role: "toolbar", "aria-label": "对话设置" });
  chips.addEventListener("scroll", () => chipsEdge(), { passive: true });
  const ctxLine = el("div", { class: "chat-ctxline", hidden: true });
  const stream = el("div", { class: "chat-stream", role: "log", "aria-label": "对话内容", "aria-live": "off" });
  const working = el("div", { class: "chat-working", hidden: true }, el("span", { class: "chat-dots", "aria-hidden": "true" }, el("i"), el("i"), el("i")), el("span", {}));
  const welcome = el("div", { class: "chat-welcome-wrap" });
  const scroller = el("div", { class: "chat-scroll" }, welcome, stream);
  const jumpLabel = el("span", {}, "最新消息");
  const jump = el("button", { class: "btn btn-sm chat-jump", type: "button", hidden: true, onclick: () => scrollToEnd(true) }, xicon("arrow-down", { size: 14 }), jumpLabel);
  const live = el("div", { class: "sr-only", "aria-live": "polite" });

  const input = el("textarea", { class: "chat-input", rows: 1, "aria-label": "消息", placeholder: "" });
  // the box's one button (§21): 发送 / 停止 (a turn runs, nothing written) / 加入队列 (a turn runs, something written)
  const sendIcon = xicon("arrow-up", { size: 18, cls: "chat-send-up" });
  const stopIcon = icon("square", { size: 13, cls: "chat-send-stop" });
  const sendBtn = el("button", { class: "btn btn-primary btn-icon chat-send", type: "button", "aria-label": "发送", title: "发送（Enter）", "data-mode": "send",
    onclick: () => (sendBtn.dataset.mode === "stop" ? stop() : send()) }, sendIcon, stopIcon, el("span", { class: "chat-send-badge", "aria-hidden": "true" }));
  const composerNote = el("div", { class: "chat-note", hidden: true });
  // a button: phones show no title tooltip, so a tap shows the figures
  let usageClosedAt = 0;
  // a small floating layer next to the ring (no backdrop): the composer and its send button stay usable
  const usageNode = el("button", { class: "chat-usage", type: "button", hidden: true, "aria-haspopup": "dialog", onclick: (event) => {
    if (openPop?.panel?.classList.contains("chat-usage-pop")) { closePop(); return; }
    if (Date.now() - usageClosedAt < 400) return; // this click's pointerdown just closed it: a toggle
    const view = usageView(S.usage);
    if (!view) return;
    const pct = view.pct === null ? null : Math.min(100, view.pct);
    // placed above the whole composer, right-aligned with the ring: it never covers the input or the send button
    const ring = event.currentTarget.getBoundingClientRect();
    popover({ x: ring.right, y: composer.getBoundingClientRect().top }, [
      el("div", { class: "chat-usage-pop-head" }, el("span", {}, "上下文"), pct === null ? null : el("strong", {}, `${pct}%`)),
      pct === null ? null : el("div", { class: `chat-usage-pop-bar ${view.tone}` }, el("i", { style: `width:${pct}%` })),
      el("p", { class: "chat-usage-pop-text" }, view.title),
    ], { align: "end", label: "上下文占用", cls: "chat-usage-pop", above: true, onClose: () => { usageClosedAt = Date.now(); } });
  } });
  // attachments (§18): a "+", paste and drag & drop; the chips above the box show the uploads
  const fileInput = el("input", { type: "file", multiple: true, hidden: true, tabindex: "-1", "aria-hidden": "true" });
  const attachBtn = el("button", { class: "btn btn-ghost btn-icon chat-attach", type: "button", hidden: true, "aria-label": "添加附件",
    title: "添加附件（也可以粘贴截图或把文件拖进来）", onclick: () => fileInput.click() }, icon("plus", { size: 17 }));
  const attRow = el("div", { class: "chat-atts", role: "list", "aria-label": "附件", hidden: true });
  // the queue (§21): what was written while a turn ran, one compact row each
  const queueRow = el("div", { class: "chat-queue", role: "list", "aria-label": "待发送", hidden: true });
  // Like Claude / Codex: the box holds only the text and its one button. Transient state sits above it (the
  // working line, notes, the queue, attachments), the settings below it (left: + · 设备 · Agent · 目录 · 权限;
  // right: 模型 · 思考强度 · 上下文).
  const composer = el("div", { class: "chat-composer" },
    input,
    fileInput,
    el("div", { class: "chat-composer-actions" }, sendBtn));
  const chipsEnd = el("div", { class: "chat-chips-end", role: "toolbar", "aria-label": "模型设置" });
  const composerTop = el("div", { class: "chat-composer-top" }, working, composerNote, queueRow, attRow);
  const composerFoot = el("div", { class: "chat-composer-foot" }, attachBtn, chips, chipsEnd, usageNode);
  const main = el("section", { class: "chat-main", "aria-label": "对话" }, head, ctxLine, el("div", { class: "chat-body" }, scroller, jump),
    el("div", { class: "chat-composer-wrap" }, composerTop, composer, composerFoot), live);
  const root = el("div", { class: "chat" }, side, scrim, main);
  if (opts.height) root.style.setProperty("--chat-h", typeof opts.height === "number" ? `${opts.height}px` : opts.height);
  // Wide layouts open the session list by default. Only a collapse made with this version (`sideClosed`) keeps
  // it closed: the older `sideCollapsed` preference is dropped once.
  { const stored = store.read(); if ("sideCollapsed" in stored) store.write({ sideCollapsed: undefined }); if (stored.sideClosed === true) root.classList.add("side-collapsed"); }
  mount(container, root);
  // the list's right edge is a splitter (§3): its width (`sideWidth`) is this viewer's own preference
  mountSideResize({ root, side, store, make: el });

  const call = (op, params = {}) => callOp(api, op, params, S.device);
  const ownRuns = new Set();
  const deviceApi = () => { const device = S.device; return { ...api, call: (op, params) => api.call(op, params, device) }; };
  const agentInfo = (kind = S.kind) => S.agents.find((item) => item.kind === kind) || null;
  // The permission modes the CLI has (agent_info.permissions) and the device allows (policy.full).
  const permModes = (info = agentInfo()) => (Array.isArray(info?.permissions) && info.permissions.length ? info.permissions : PERMISSIONS.map(([key]) => key));
  const fullAllowed = () => S.policy?.full !== false;
  const permUsable = (key, info = agentInfo()) => permModes(info).includes(key) && (key !== "full" || fullAllowed());
  const noApprovals = (info = agentInfo()) => info?.supports?.approvals === false;
  const permLabel = (key = S.permission, info = agentInfo()) => (key === "ask" && noApprovals(info) ? NO_APPROVAL_ASK[0] : PERMISSION_LABEL[key] || key);
  const canResume = (kind) => agentInfo(kind)?.supports?.resume !== false;
  // a session continued in another folder than its own (§19): Codex and Claude Code; the device must know it too
  const canRelocate = (kind) => agentInfo(kind)?.supports?.relocate === true;
  // The chip from the conversation's wanted mode (§5): the owner's change here, else the session's remembered choice,
  // else the window's default -- landed on what the CLI has and the device allows. An open run's mode is kept when
  // nothing else is wanted, and a live run already in a mode this window could not choose (full started on the
  // device itself while remote full is off) is shown as it is, never lowered by the next message. A mode the device's
  // gate lowers stays the session's choice (permissionCapped: said on the chip, applies again once allowed).
  function fitPermission({ quiet = false } = {}) {
    const info = agentInfo();
    const want = S.rid && S.runPermission ? S.chosenPermission || S.sessionPermission || S.runPermission
      : wantedPermission({ chosen: S.chosenPermission, session: S.sessionPermission, own: S.ownPermission });
    let view = info ? permissionView(want, { modes: permModes(info), fullAllowed: fullAllowed() }) : { mode: want, capped: null };
    if (S.rid && view.capped && want === S.runPermission) view = { mode: want, capped: null };
    const before = S.permission;
    S.permission = view.mode;
    const capped = view.capped === "gate" ? want : null;
    const newly = capped && capped !== S.permissionCapped;
    S.permissionCapped = capped;
    if (newly && !quiet) toast(gateNote(), { type: "info", timeout: 4200 });
    else if (view.capped === "cli" && !quiet && before !== view.mode) toast(`${kindShort(S.kind, info)} 没有“${permLabel(want, info)}”模式，已改为“${permLabel(view.mode, info)}”`, { type: "info", timeout: 3200 });
  }
  // the session's full trust while the device does not allow it remotely (agents.allow_full_remote): what it runs as
  function gateNote() {
    return `这个会话选的是“完全信任”，但${deviceName()}不允许远程使用完全信任（${S.policy?.full_reason || "agents.allow_full_remote"}），按“${permLabel()}”运行；设备允许后会恢复`;
  }
  // the session's choice changed (sent, adopted from its run or the device's answer): remembered for this device
  function rememberSessionPermission(mode) {
    if (!PERMISSION_LABEL[mode] || S.project) return;
    S.sessionPermission = mode;
    persist();
  }
  const deviceName = (id = S.device) => {
    const d = S.devices.find((item) => item.id === id);
    if (d) return d.self ? "本机" : d.name || d.id;
    // the cloud console has no 本机: before its device list arrives (null) nothing is chosen yet
    if (id === undefined || (id === null && opts.localDevice === false)) return "未选择";
    return opts.localDevice === false ? id : "本机";
  };

  // --- the work context (§1): direct = the run device's folder; gateway = a folder on another device of the network
  const directContext = () => ({ mode: "direct", device: "", workdir: "" });
  let dirFieldSeq = 0;              // ids for the 目录 menu's per-device path fields (aria-controls)
  const targetDirs = new Map();   // gateway device id -> {state, value, at, promise}: its agent_dirs, for the 目录 menu
  const targets = () => contextTargets(S.devices, S.device);
  const targetOf = (id) => targets().find((t) => t.id === id) || null;
  // the device's name: from the device list, else the name stored with the context or the remembered folders
  // (never the raw gateway id while the list lacks it), else the id
  const knownName = (id) => (S.context.device === id && S.context.name) || usedTargets().find((u) => u?.device === id && u.name)?.name
    || (typeof seenNames()[id] === "string" ? seenNames()[id] : "");
  const seenNames = () => { const value = store.read().deviceNames; return value && typeof value === "object" ? value : {}; };
  /** The names of the devices this console has listed (gateway id -> name, the newest 64), for knownName. */
  function rememberNames(devices) {
    const before = seenNames(), fresh = {};
    for (const d of devices) { const id = d?.id || d?.gid; if (id && d.name && !(d.self && d.name === "本机")) fresh[id] = d.self ? `本机（${d.name}）` : d.name; }
    const merged = Object.fromEntries(Object.entries({ ...before, ...fresh }).slice(-64));
    if (JSON.stringify(merged) !== JSON.stringify(before)) store.write({ deviceNames: merged });
  }
  const targetName = (id) => targetOf(id)?.name || S.devices.find((d) => d.id === id || (d.gid && d.gid === id))?.name || knownName(id) || id || "未选择设备";
  const gatewayCtx = () => S.context.mode === "gateway" && !!S.context.device && !!S.context.workdir;
  const independent = () => String(S.device || "").startsWith("peer.");
  const peerModel = () => independent() && isApiKind(S.kind);
  const usedTargets = () => { const value = store.read().targets; return Array.isArray(value) ? value : []; };
  /** Why the gateway context cannot run now ("" = it can): the gateway out of reach, the device offline. */
  function contextProblem() {
    if (!gatewayCtx()) return "";
    if (S.devicesNote && !targets().length) return independent() ? "发起端目录未在当前独立网络授权" : "连不上网关，暂时用不了其他设备上的目录";
    const t = targetOf(S.context.device);
    if (!t) return `${targetName(S.context.device)} 已不在设备列表里`;
    if (!t.online) return `${t.name} ${t.hint || "离线"}`;
    return "";
  }
  /** A session's or a run's context ({mode, device, workdir[, name]}) becomes the chat's: gateway, or back to direct. */
  function adoptContext(ctx) {
    S.context = ctx && ctx.mode === "gateway" && ctx.device && ctx.workdir ? { mode: "gateway", device: ctx.device, workdir: ctx.workdir } : directContext();
    if (gatewayCtx()) {
      const name = targetOf(S.context.device)?.name || (typeof ctx.name === "string" && ctx.name) || knownName(S.context.device);
      if (name) S.context.name = name;
    }
    // a context on the run device itself is its own folder: direct
    const self = S.devices.find((d) => d.self);
    if (gatewayCtx() && (S.context.device === S.device || (S.device === null && self?.gid === S.context.device))) {
      S.workdir = S.context.workdir;
      S.context = directContext();
    }
  }

  // --- input behaviour
  input.addEventListener("input", autoGrow);
  let draftTimer = null;
  input.addEventListener("input", () => { clearTimeout(draftTimer); draftTimer = setTimeout(saveDraft, 300); });
  function saveDraft() { clearTimeout(draftTimer); store.write({ draft: input.value }); }
  { const draft = store.read().draft; if (typeof draft === "string" && draft) { input.value = draft; requestAnimationFrame(autoGrow); } }
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      send();
    }
  });
  function autoGrow() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 240)}px`;
    renderComposer();
  }

  // --- slash commands (§20, slash-menu.js): the device's catalog per CLI, folder and run (asked at most every 30 s)
  // merged with the CLI's own list (its {type: "commands"} events, per run)
  const slashCache = new Map();
  const slashLive = new Map();
  async function slashCatalog() {
    if (!S.kind) return [];
    const workdir = gatewayCtx() ? "" : S.workdir || "";
    const key = `${S.device ?? ""}|${S.kind}|${workdir}|${S.rid || ""}`;
    let hit = slashCache.get(key);
    if (!hit || Date.now() - hit.at > 30000) {
      let value = null;
      try { value = await call("agent_commands", { kind: S.kind, workdir, context: gatewayCtx() ? { mode: "gateway" } : { mode: "direct" }, rid: S.rid || undefined }); }
      catch { value = null; }   // an older device: our own commands only
      hit = { at: Date.now(), list: Array.isArray(value?.commands) ? value.commands : [], live: value?.live || null };
      slashCache.set(key, hit);
    }
    return mergeCatalog(hit.list, (S.rid && slashLive.get(S.rid)) || hit.live);
  }
  const slash = mountSlashMenu({ input, host: composer, load: slashCatalog, submit: () => send() });
  let slashFor = "";   // the CLI / folder / device / run the menu's catalog is for (renderComposer resets it on a change)
  function slashScope() {
    const key = `${S.device ?? ""}|${S.kind || ""}|${gatewayCtx() ? "" : S.workdir || ""}|${S.rid || ""}`;
    if (key !== slashFor) { if (slashFor) slash.reset(); slashFor = key; }
  }
  /** The composer's text as it is sent ({text, command?}), or null when a command was handled (or refused) here. */
  async function slashRoute(text, { typed = true } = {}) {
    if (!text.startsWith("/")) return { text };
    await slash.refresh();   // this CLI's, folder's and run's list (cached above): never another chat's
    slash.close();           // (the refresh repaints the menu for the text being sent)
    const route = routeCommand(text, slash.catalog());
    if (route.type === "message" || route.type === "pass") return { text: route.text };
    if (route.type === "unsupported") { toast(`/${route.entry?.name || ""} 不可用：${route.reason}`, { type: "info", timeout: 3600 }); return null; }
    if (route.type === "local") {
      if (typed) { input.value = ""; autoGrow(); saveDraft(); }   // a queued one: the box keeps what is written now
      await slashLocal(route);
      return null;
    }
    // the content hash of the file the catalog listed: the device refuses to expand a file changed since then
    const command = route.entry?.sha ? { ...route.command, sha: route.entry.sha } : route.command;
    if (route.scope === "project") {
      // repository content: its expansion is shown before it is sent, again whenever the file changed (its hash)
      const seenKey = `${S.device ?? ""}|${S.kind}|${S.workdir}|${route.entry.name}|${route.entry.sha || ""}`;
      const seen = store.read().slashSeen && typeof store.read().slashSeen === "object" ? store.read().slashSeen : {};
      if (!seen[seenKey] || !route.entry.sha) {
        let preview;
        try { preview = await call("agent_commands", { kind: S.kind, workdir: S.workdir, rid: S.rid || undefined, expand: command }); }
        catch (error) {
          if (error.code === "command_changed") slashCache.clear();
          toast(`没能展开 /${route.entry.name}：${error.message}`, { type: "warn" });
          return null;
        }
        if (!(await previewCommand({ name: route.entry.name, text: preview.text || "", workdir: S.workdir }))) return null;
        if (preview.sha) command.sha = preview.sha;   // what is sent is what was shown, or it is refused
        if (route.entry.sha) store.write({ slashSeen: Object.fromEntries(Object.entries({ ...seen, [seenKey]: 1 }).slice(-200)) });
      }
    }
    return { text: route.shown, command };
  }
  /** The console's own commands (本地): no model turn. */
  async function slashLocal({ target, args, entry }) {
    const chipOf = (cls) => composerFoot.querySelector(cls);
    switch (target) {
      case "model":
        if (args && MODEL_RE.test(args) && modelChoosable(agentInfo(), S.kind)) { setModel(S.kind, args); toast(`模型：${args}`, { timeout: 1800 }); }
        else if (chipOf(".chat-chip-model")) chipOf(".chat-chip-model").click();
        else toast(`${kindShort(S.kind, agentInfo())} 不能在这里选择模型`, { type: "info" });
        return;
      case "effort": {
        const choices = effortChoices(S.modelLists[modelKey(S.kind)], currentModel());
        if (args && choices.efforts.some((e) => e.id === args)) { setEffort(S.kind, args); return; }
        if (choices.efforts.length && chipOf(".chat-chip-model")) effortMenu(chipOf(".chat-chip-model"));
        else toast("当前模型没有可选的思考强度", { type: "info" });
        return;
      }
      case "new": newChat(); return;
      case "status": put(null, statusNode(entry?.name || "status"), { type: "local_status" }); scrollToEnd(true); return;
      case "rename": {
        const s = S.session || S.sessions.find((x) => x.id === S.sessionId && x.kind === S.kind);
        if (!args) toast("用法：/rename <名称>", { type: "info" });
        else if (!s) toast("这个对话还没有会话 ID：等第一轮开始后再命名", { type: "info" });
        else setMeta(s, { alias: args.slice(0, 120) }, "已重命名");
        return;
      }
      case "sessions": if (root.clientWidth < 720) toggleSide(true); else if (root.classList.contains("side-collapsed")) setCollapsed(false); return;
      case "stop": if (S.rid && ["starting", "running"].includes(S.runState)) stop(); else toast("现在没有在运行的一轮", { type: "info", timeout: 2000 }); return;
      case "copy": {
        const last = [...blocks.values()].reverse().find((b) => b.ev?.type === "message" && b.ev.role === "assistant" && b.ev.text);
        if (last) copy(last.ev.text, { label: "已复制上一条回复" }); else toast("还没有回复可以复制", { type: "info" });
        return;
      }
      case "fork": {
        if (!S.rid) { toast("先发一条消息（续接这个会话）后再分叉", { type: "info", timeout: 3000 }); return; }
        if (["starting", "running"].includes(S.runState)) { toast("等这一轮结束再分叉", { type: "info" }); return; }
        setRunState("starting");
        try { await call("agent_run_send", { rid: S.rid, fork: true, ...(args ? { prompt: args } : {}) }); }
        catch (error) { setRunState("idle"); toast(`没能分叉：${error.message}`, { type: "warn" }); }
        return;
      }
      case "help": slash.show(); return;
      default: toast(`/${entry?.name || target} 还不能在这里使用`, { type: "info" });
    }
  }

  // --- attachments (§18): uploaded at once to the run device's managed temp folder (the run's, or a stage folder
  // for a chat with no run yet), in chunks over the same agents/1 call as everything else; sent with the message.
  const ATT_DEFAULT = { chunk: 512 * 1024, file_max: 50 * 1024 * 1024, files: 10, message_max: 100 * 1024 * 1024 };
  const att = { items: [], stage: null, stageKey: null, staging: null };
  let attSeq = 0;
  const attLimits = () => ({ ...ATT_DEFAULT, ...(S.caps?.attachments && typeof S.caps.attachments === "object" ? S.caps.attachments : {}) });
  const canAttach = () => !!S.caps?.attachments;
  const liveAtts = () => att.items.filter((item) => item.state !== "gone");
  fileInput.addEventListener("change", () => { addFiles(Array.from(fileInput.files || [])); fileInput.value = ""; });
  input.addEventListener("paste", (event) => {
    const data = event.clipboardData;
    const files = Array.from(data?.files || []);
    // a copy from an office program carries a picture of the text too: then the text is what was meant
    if (!files.length || (data.getData("text/plain") && files.every((f) => f.type.startsWith("image/")))) return;
    event.preventDefault();
    addFiles(files);
  });
  const hasFiles = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");
  composer.addEventListener("dragover", (event) => {
    if (!hasFiles(event) || !canAttach() || input.disabled) return;
    event.preventDefault();
    composer.classList.add("drop");
  });
  composer.addEventListener("dragleave", (event) => { if (!composer.contains(event.relatedTarget)) composer.classList.remove("drop"); });
  composer.addEventListener("drop", (event) => {
    composer.classList.remove("drop");
    if (!hasFiles(event) || !canAttach() || input.disabled) return;
    event.preventDefault();
    addFiles(Array.from(event.dataTransfer.files || []));
  });
  function addFiles(files) {
    if (!files.length) return;
    if (!canAttach()) { toast(`${deviceName()} 上的 Agent Nexus 版本较旧，不支持发附件；升级后再试`, { type: "warn" }); return; }
    const lim = attLimits();
    for (const file of files) {
      if (liveAtts().length >= lim.files) { toast(`一条消息最多 ${lim.files} 个附件`, { type: "warn" }); break; }
      if (file.size > lim.file_max) { toast(`${file.name || "文件"} 有 ${bytes(file.size)}，单个附件不能超过 ${bytes(lim.file_max)}`, { type: "warn" }); continue; }
      if (liveAtts().reduce((n, item) => n + item.size, 0) + file.size > lim.message_max) { toast(`一条消息的附件合计不能超过 ${bytes(lim.message_max)}`, { type: "warn" }); break; }
      const item = { key: ++attSeq, file, name: pastedName(file), size: file.size, type: file.type || "", state: "up", have: 0, device: S.device };
      att.items.push(item);
      if (/^image\/(png|jpeg|gif|webp|bmp)$/.test(item.type) && file.size <= 8 * 1024 * 1024) {
        const reader = new FileReader();   // a data: URL: the cloud console's CSP allows no blob: images
        reader.onload = () => { item.thumb = String(reader.result); renderAtts(); };
        reader.readAsDataURL(file);
      }
      uploadAtt(item);
    }
    renderAtts(); renderComposer();
  }
  /** Where uploads go now: the open run's folder, else a stage folder of this device (asked for once). */
  async function attachTarget() {
    if (S.rid) return { rid: S.rid };
    const key = devKey(S.device);
    if (att.stage && att.stageKey === key) return { stage: att.stage };
    if (!att.staging || att.stagingKey !== key) {
      att.stagingKey = key;
      att.staging = call("agent_attach_begin", { kind: S.kind || undefined, resume_id: S.session?.id || undefined })
        .then((r) => { if (att.stagingKey === key) { att.stage = r.stage; att.stageKey = key; } return r.stage; })
        .finally(() => { if (att.stagingKey === key) att.staging = null; });
    }
    return { stage: await att.staging };
  }
  async function uploadAtt(item) {
    try {
      const where = await attachTarget();
      item.where = where;
      const chunk = Math.max(64 * 1024, Math.min(Number(attLimits().chunk) || ATT_DEFAULT.chunk, 512 * 1024));
      let offset = 0;
      for (;;) {
        if (item.state === "gone") break;
        const buf = new Uint8Array(await item.file.slice(offset, offset + chunk).arrayBuffer());
        const r = await call("agent_attach_put", { ...where, name: item.name, size: item.size, offset, data: toB64(buf), ...(item.id ? { id: item.id } : {}) });
        item.id = r.id;
        offset = item.have = Number(r.have) || offset + buf.length;
        if (r.done) {
          Object.assign(item, { path: r.path, stored: r.name, mime: r.mime, state: item.state === "gone" ? "gone" : "ok" });
          if (item.state === "gone") dropAtt(item);
          break;
        }
        renderAtts();
      }
    } catch (error) {
      if (item.state === "gone") return;
      item.state = "err";
      item.error = unsupported(error) ? `${deviceName()} 或网关的版本较旧，不支持附件` : error.message;
    }
    renderAtts(); renderComposer();
  }
  function dropAtt(item) {
    if (!item.where || !(item.path || item.id)) return;
    callOp(api, "agent_attach_drop", { ...item.where, ...(item.path ? { path: item.path } : { id: item.id }) }, item.device).catch(() => {});
  }
  function removeAtt(item) {
    item.state = "gone";
    att.items = att.items.filter((x) => x !== item);
    dropAtt(item);
    renderAtts(); renderComposer();
    input.focus();
  }
  /** Forgets the pending attachments (another device or chat): ``drop`` also removes the uploaded files. */
  function clearAtts({ drop = true } = {}) {
    for (const item of att.items) { if (drop && item.state !== "gone") dropAtt(item); item.state = "gone"; }
    att.items = [];
    // the stage belongs to the conversation it was asked for (a saved session's stage is that session's own
    // folder): another chat asks for its own, never reuses it
    Object.assign(att, { stage: null, stageKey: null, staging: null, stagingKey: null });
    renderAtts();
  }
  function renderAtts() {
    const items = liveAtts();
    attRow.hidden = !items.length;
    syncTop();
    mount(attRow, items.map((item) => {
      const pct = item.size ? Math.round((item.have / item.size) * 100) : 100;
      const status = item.state === "up" ? `${pct}%` : item.state === "err" ? item.error || "上传失败" : bytes(item.size);
      return el("div", { class: `chat-att ${item.state}`, role: "listitem", title: item.state === "err" ? `${item.name}：${item.error || "上传失败"}` : `${item.name} · ${bytes(item.size)}` },
        item.thumb ? el("img", { class: "chat-att-thumb", src: item.thumb, alt: "" }) : el("span", { class: "chat-att-icon" }, item.type.startsWith("image/") ? icon("image", { size: 15 }) : xicon("file", { size: 15 })),
        el("span", { class: "chat-att-text" }, el("span", { class: "chat-att-name truncate" }, item.name), el("span", { class: "chat-att-meta" }, status)),
        item.state === "up" ? el("span", { class: "chat-att-bar", "aria-hidden": "true" }, el("i", { style: `width:${pct}%` })) : null,
        el("button", { class: "chat-att-x", type: "button", "aria-label": `移除 ${item.name}`, title: "移除", onclick: () => removeAtt(item) }, icon("x", { size: 13 })));
    }));
  }

  // --- scrolling: stick to the bottom unless the user scrolled up
  // Content keeps growing below while we follow it, so only a move *up* from where we last put the
  // view counts as the user leaving the bottom; reaching the bottom again re-attaches.
  let stick = true, autoTop = 0;
  scroller.addEventListener("scroll", () => {
    const atBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
    if (atBottom) {
      stick = true; jump.hidden = true;
      if (newer.length) { flushNewer(); scrollToEnd(true); }   // back at the bottom: the blocks held back come in
    } else if (scroller.scrollTop < autoTop - 8) stick = false;
  }, { passive: true });
  function scrollToEnd(force = false) {
    if (force && newer.length) flushNewer();
    if (force || stick) {
      scroller.scrollTop = scroller.scrollHeight;
      autoTop = scroller.scrollTop;
      stick = true;
      jump.hidden = true;
    } else jump.hidden = false;
  }
  let scrollQueued = false;
  function queueScroll() {
    if (scrollQueued) return;
    scrollQueued = true;
    requestAnimationFrame(() => { scrollQueued = false; scrollToEnd(); });
  }

  // --- side drawer (narrow layouts): a modal panel -- Escape closes it, focus goes back to its toggle and
  // the covered chat is inert (no Tab into it, no clicks through the scrim).
  const narrow = () => getComputedStyle(scrim).display !== "none";
  function toggleSide(open) {
    const was = root.classList.contains("side-open");
    root.classList.toggle("side-open", open);
    const modalSide = open && narrow();
    main.inert = modalSide;
    if (modalSide) side.setAttribute("aria-modal", "true"); else side.removeAttribute("aria-modal");
    if (open) (sideList.querySelector(".chat-sess.active .chat-sess-main") || search).focus();
    else if (was && side.contains(document.activeElement)) sideBtn.focus();
  }
  // wide layouts: the list is open by default and can be collapsed (remembered, §16.2); the head's toggle brings it back
  function setCollapsed(on) {
    root.classList.toggle("side-collapsed", on);
    store.write({ sideClosed: on });
    if (on) sideBtn.focus(); else (sideList.querySelector(".chat-sess.active .chat-sess-main") || search).focus();
  }
  function sideButton() {
    // the same breakpoint as the `@container chat (max-width: 719px)` drawer layout
    if (root.clientWidth < 720) toggleSide(!root.classList.contains("side-open")); else setCollapsed(!root.classList.contains("side-collapsed"));
  }
  root.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !root.classList.contains("side-open") || event.defaultPrevented) return;
    if (openPop || event.target.closest?.(".chat-rename")) return;  // a menu or the rename field takes it first
    event.preventDefault();
    toggleSide(false);
    sideBtn.focus();
  });
  // Growing past the narrow layout with the drawer open: the chat is usable again.
  window.addEventListener("resize", () => { if (root.isConnected && main.inert && !narrow()) main.inert = false; });

  // ============================================================ data loading

  const usableDevice = (id) => S.devices.some((d) => d.id === id && d.online !== false);
  /** The default runner: 本机 when it can run, else the first usable device. */
  const defaultDevice = () => (S.devices.find((d) => d.self && d.online !== false) || S.devices.find((d) => d.online !== false) || {}).id;
  /** `fromLink`: the device came from a URL param (Overview card, inbox), else from the stored state. */
  function fallBackToast(wanted, used, { fromLink = false } = {}) {
    if (fellBack) return;
    fellBack = true;
    const d = S.devices.find((item) => item.id === wanted);
    const source = fromLink ? "链接里的运行设备" : "上次的运行设备";
    const name = d ? `“${d.self ? "本机" : d.name || d.id}”` : "";
    const why = d ? `不可用（原因：${d.hint || (d.online === false ? "离线" : "不支持 Agent 对话")}）` : "已不在设备列表里";
    toast(`${source}${name}${why}，已改用${deviceName(used)}`, { type: "info", timeout: 4200 });
  }

  /** Store a fresh device list (sorted, with 本机) and its note. */
  function applyDevices(devices) {
    devices = devices.slice().sort((a, b) => (b.self ? 1 : 0) - (a.self ? 1 : 0) || (b.online ? 1 : 0) - (a.online ? 1 : 0) || String(a.name).localeCompare(String(b.name), "zh-CN"));
    if (opts.localDevice !== false && !devices.some((d) => d.self)) devices.unshift({ id: null, name: "本机", online: true, self: true });
    S.devices = devices;
    if (S.sidebarDevice && !devices.some(d => deviceChoice(d) === S.sidebarDevice)) {
      S.sidebarDevice = "";
      if (api.sidebar) refreshSidebar({ force: true });
    }
    updateFilterDevices?.();
    // a fresh device list: keep the other devices' folder lists (read at most once a minute), drop the ones gone offline
    rememberNames(devices);
    for (const id of [...targetDirs.keys()]) if (!targets().some((t) => t.id === id && t.online && t.agents)) targetDirs.delete(id);
    if (gatewayCtx() && targetOf(S.context.device)) S.context.name = targetOf(S.context.device).name;
    S.devicesNote = (typeof api.devicesNote === "function" && api.devicesNote()) || "";
    devicesAt = Date.now();
    if (api.sidebar) refreshSidebar();
    pollDevices();
    return devices;
  }

  // The gateway link is often still coming up when the page opens (app start, just joined): the list then
  // holds only 本机. Read it again every few seconds while there is a note, and when the menu opens.
  let devicesAt = 0, devicesTimer = null, devicesBusy = false;
  function pollDevices() {
    clearTimeout(devicesTimer);
    devicesTimer = S.devicesNote || independent() ? setTimeout(() => { if (alive()) refreshDevices(); }, independent() ? 10000 : 5000) : null;
  }
  async function refreshDevices() {
    if (devicesBusy || !alive()) return;
    devicesBusy = true;
    let devices = null;
    try { devices = (await api.devices()) || []; } catch { devices = null; } finally { devicesBusy = false; }
    if (!alive()) return;
    if (!devices) { pollDevices(); return; }
    const before = S.devices.map((d) => `${d.id}:${d.online}:${d.hint || ""}:${JSON.stringify(d.models || [])}`).join() + S.devicesNote;
    applyDevices(devices);
    if (before !== S.devices.map((d) => `${d.id}:${d.online}:${d.hint || ""}:${JSON.stringify(d.models || [])}`).join() + S.devicesNote) {
      if (independent() && S.deviceError && usableDevice(S.device)) { await selectDevice(S.device, { restore: true }); return; }
      if (S.device === undefined && S.devices.some((d) => d.online !== false)) { init(); return; }
      renderBar(); renderComposer(); renderWelcome();
    }
  }

  async function init(want = {}) {
    let devices = [];
    try { devices = (await api.devices()) || []; } catch { devices = []; }
    if (!alive()) return;
    devices = applyDevices(devices);
    if (!devices.some((d) => d.online !== false)) {
      S.device = undefined;
      S.loading = false;
      S.deviceError = devices.length ? "现在没有能运行 Agent 对话的设备：设备需要在线，且客户端版本支持 Agent 对话"
        : "还没有设备：在电脑上安装客户端并加入网关后，就能在这里和它上面的 CLI 对话";
      S.sessionsState = "error";
      S.sessionsError = "没有可用的设备";
      renderAll();
      return;
    }
    // An explicit link is pinned to its device even offline. Only an old unpinned preference may fall back.
    const wanted = want.device !== undefined ? want.device : store.read().device;
    const pinnedPeer = want.device !== undefined || (typeof wanted === "string" && wanted.startsWith("peer."));
    let pick = wanted !== undefined && (pinnedPeer || usableDevice(wanted)) ? wanted : defaultDevice();
    if (pick === undefined) pick = devices[0].id;
    if (wanted !== undefined && wanted !== pick) fallBackToast(wanted, pick, { fromLink: want.device !== undefined });
    const asked = !!(want.session || want.fresh);
    await selectDevice(pick, { initial: true, restore: !asked, strict: want.device !== undefined });
    if (alive()) await applyWant(want);
  }

  /** Act on URL params ({device, kind, session: {kind, id}, fresh}) once the chat has a device. */
  async function applyWant(want = {}) {
    if (!want || !alive()) return;
    const asked = !!(want.session || want.fresh);
    if (want.device !== undefined) {
      if (want.device !== S.device) await selectDevice(want.device, { restore: !asked, strict: true });
      if (!alive() || S.device !== want.device || !usableDevice(want.device) || S.deviceError) return;
    }
    if (want.fresh && (S.session || S.rid)) newChat();
    if (want.session?.id) {
      const { kind, id } = want.session;
      const same = S.session && S.session.id === id && (!kind || S.session.kind === kind);
      const found = S.sessions.find((x) => x.id === id && (!kind || x.kind === kind));
      if (!same) {
        const run = !found && S.runs.find((r) => r.session_id === id && r.state !== "closed");
        if (found) await openSession(found);
        else if (run) attachRun(run);
        else if (kind) await openSession({ kind, id });
      }
    } else if (want.kind && want.kind !== S.kind && agentInfo(want.kind)) {
      S.kind = want.kind; fitPermission(); persist(); renderBar(); renderWelcome(); renderComposer();
    }
    if (asked && want.fresh) input.focus({ preventScroll: true });
  }

  /** Per-device choices ({kind, workdir, permission, preset, context, session, rid}) from the console's store. */
  function prefsFor(id) { return devicePrefs(store.read(), id); }

  async function selectDevice(id, { initial = false, restore = true, strict = false } = {}) {
    S.gen += 1;
    const gen = S.gen;
    // read this device's choices before the store's top-level fields are re-attributed to it: those belong to
    // the device chosen before (prefsFor falls back to them only when they were that device's own)
    const prefs = prefsFor(id);
    S.device = id;
    store.write({ device: id });
    Object.assign(S, { agents: [], policy: null, caps: null, dirs: null, presets: [], runs: [], sessions: [], sessionsState: "loading", deviceError: "", loading: true,
      session: null, rid: null, cursor: 0, runState: "idle", sessionId: null, address: null, runModel: null, runEffort: null, runPermission: null, sessionEffort: null, relocateTo: null,
      sessionPermission: null, chosenPermission: null, permissionCapped: null });
    clearAtts();
    for (const entry of installs.values()) entry.watch?.stop();
    installs.clear();
    S.kind = prefs.kind || null;
    S.workdir = prefs.workdir || "";
    // the window's default for a new chat (never full); a session's own choice comes with the session (§5)
    S.permission = S.ownPermission = PERMISSION_LABEL[prefs.permission] && prefs.permission !== "full" ? prefs.permission : "ask";
    S.permMemory = prefs.perms && typeof prefs.perms === "object" ? prefs.perms : {};
    S.preset = prefs.preset || "default";
    S.peerPreset = prefs.peerPreset || "";
    adoptContext(prefs.context);
    clearStream();
    renderAll();
    if ((independent() || strict) && !usableDevice(id)) {
      S.deviceError = "所选设备离线、未加入此网络或权限已撤销；不会改用其他设备";
      S.loading = false;
      renderAll();
      return;
    }
    const results = await Promise.allSettled([
      call("agent_info", {}), api.sidebar ? api.sidebar(S.device, { source: "mine" }) : call("agent_sessions", {}),
      call("agent_dirs", {}), api.sidebar ? Promise.resolve({}) : call("agent_run_list", {}), call("agent_prompts", {}),
    ]);
    if (gen !== S.gen || !alive()) return;
    const [info, sessions, dirs, runs, prompts] = results;
    if (info.status === "rejected") {
      S.deviceError = info.reason?.message || "无法连接这台设备";
      S.loading = false;
      S.sessionsState = "error";
      S.sessionsError = S.deviceError;
      renderAll();
      return;
    }
    S.agents = normalizeAgents(info.value);
    S.policy = info.value?.policy || null;
    S.caps = info.value?.caps || null;
    if (sessions.status === "fulfilled") { S.sessions = listOf(sessions.value, "sessions"); S.sessionsState = "ready"; }
    else { S.sessionsState = "error"; S.sessionsError = sessions.reason?.message || "读取会话失败"; }
    S.dirs = dirs.status === "fulfilled" ? dirs.value : null;
    S.runs = api.sidebar ? S.sessions.filter(s => s.rid).map(s => ({ ...s, session_id: s.id, state: s.run_state }))
      : runs.status === "fulfilled" ? listOf(runs.value, "runs") : [];
    S.presets = prompts.status === "fulfilled" ? listOf(prompts.value, "presets") : [];
    if (!S.kind || (!agentInfo(S.kind) && !peerModel())) S.kind = (S.agents.find((a) => agentStatus(a).state === "ready") || S.agents[0] || {}).kind || null;
    if (!S.workdir || isHome(S.workdir)) S.workdir = defaultDir();
    fitPermission({ quiet: true });
    S.loading = false;
    for (const agent of S.agents) if (jobActive(agent.install) && agent.install.job_id) followInstall(agent.kind, agent.install.job_id);
    renderAll();
    // back on the chat (reload, another device, from another page): reopen the conversation that was open --
    // a run that is still alive is followed again (agent_run_read), else the session's history opens.
    const lastRun = prefs.rid && S.runs.find((r) => r.rid === prefs.rid && r.state !== "closed");
    const lastSession = prefs.session && S.sessions.find((x) => x.kind === prefs.session.kind && x.id === prefs.session.id);
    if (!restore) { /* the URL asked for a session or a new chat */ }
    else if (lastSession) {
      const g = S.gen;
      await openSession(lastSession);   // follows the session's live run itself (runFor)
      if (lastRun && S.gen === g + 1 && !S.rid) attachRun(lastRun, { keep: true });
    } else if (lastRun) attachRun(lastRun);
    else if (prefs.session?.id && prefs.session.kind) {
      // not in the list (past its limit, hidden, written late by the CLI) and no live run: its history opens
      await openSession({ kind: prefs.session.kind, id: prefs.session.id }, { restoring: true });
    }
    if (initial && !S.session && !S.rid && root.isConnected) input.focus({ preventScroll: true });
  }

  function listOf(value, key) { return Array.isArray(value) ? value : Array.isArray(value?.[key]) ? value[key] : []; }

  /** HOME is never a project folder (§8): what older versions remembered as the default means "no folder". */
  function isHome(path) {
    const home = S.dirs?.home;
    if (!path || !home) return false;
    const norm = (p) => { const t = String(p).replace(/[\\/]+$/, ""); return /^[a-z]:/i.test(t) || t.includes("\\") ? t.toLowerCase().replace(/\\/g, "/") : t; };
    return norm(path) === norm(home);
  }
  function recentDirs() {
    const seen = new Set(), out = [];
    const push = (path) => { if (path && !seen.has(path) && !isHome(path)) { seen.add(path); out.push(path); } };
    for (const path of S.dirs?.recent || []) push(typeof path === "string" ? path : path.path);
    // (a gateway session's cwd is only the run device's base, not a folder anyone picked)
    // (nor is a session's own folder: `scratch`)
    for (const session of S.sessions.slice().sort((a, b) => toSeconds(b.updated_at) - toSeconds(a.updated_at))) if (!session.cwd_missing && !session.context && !session.scratch) push(session.cwd);
    return out;
  }
  function defaultDir() {
    // never HOME by default: without a folder the chat works in the session's own folder (§8)
    return recentDirs()[0] || "";
  }

  function persist() {
    const session = S.session ? { kind: S.session.kind, id: S.session.id } : S.sessionId && S.kind ? { kind: S.kind, id: S.sessionId } : null;
    // the window's default for a new chat is never "full" (a new chat's full trust is confirmed each time); a
    // session's own choice, full trust included, is remembered with the session (§5: `perms`, and the device's metadata)
    if (session && S.sessionPermission && !S.project) S.permMemory = rememberPermission(S.permMemory, `${session.kind}:${session.id}`, S.sessionPermission);
    const prefs = { kind: S.kind, workdir: S.workdir, permission: S.ownPermission === "full" ? "ask" : S.ownPermission,
      preset: S.preset, peerPreset: S.peerPreset || "", context: S.context, session, rid: S.rid || null };
    const st = store.read();
    const byDevice = { ...(st.byDevice && typeof st.byDevice === "object" ? st.byDevice : {}), [S.device ?? "local"]: { ...prefs, perms: S.permMemory } };
    store.write({ device: S.device, ...prefs, byDevice });
  }

  async function refreshSessions() {
    const gen = S.gen;
    try {
      const value = api.sidebar ? await api.sidebar(S.device, { source: "mine" }) : await call("agent_sessions", {});
      if (gen !== S.gen) return;
      S.sessions = listOf(value, "sessions");
      S.sessionsState = "ready";
    } catch (error) {
      if (gen !== S.gen) return;
      S.sessionsState = "error";
      S.sessionsError = error.message;
    }
    renderSessions();
    if (api.sidebar) refreshSidebar();
  }

  async function refreshAgents({ fresh = true } = {}) {
    const gen = S.gen;
    try {
      const value = await call("agent_info", fresh ? { fresh: true } : {});
      if (gen !== S.gen) return;
      S.agents = normalizeAgents(value);
      S.policy = value?.policy || null;
      S.caps = value?.caps || null;
    } catch { /* keep the last answer */ }
    renderBar(); renderWelcome(); renderComposer();
  }

  // ============================================================ rendering: sidebar

  function renderAll() { renderKinds(); renderSessions(); renderBar(); renderWelcome(); renderComposer(); }


  const DEFAULT_SIDEBAR_SOURCE = "agent-nexus";
  const SOURCES = [[DEFAULT_SIDEBAR_SOURCE, "Agent-Nexus"], ["external", "外部"], ["all", "全部"]];
  const sidebarPages = new Map();
  let sidebarRequest = null;
  let sidebarScope = DEFAULT_SIDEBAR_SOURCE;
  let sidebarLoading = false;
  let sidebarFailures = 0;
  let sidebarTruncated = false;
  let updateFilterDevices = null;
  let sidebarBusy = false;
  let sidebarFetchedAt = 0;

  const deviceChoice = d => JSON.stringify(d.id ?? null);
  const sidebarKey = d => JSON.stringify([d.peerNetwork || d.gatewayScope || (d.self ? "local" : location.origin), d.id]);
  const sidebarDevices = () => S.devices.filter(d => S.sidebarDevice === "" || deviceChoice(d) === S.sidebarDevice);

  // Compatibility only: classify the old protocol's signed authors or known native
  // provenance. Legacy unknown is shown under All, not claimed as internal or external.
  const legacySources = {
    "agent-nexus": ["mine", "other"],
    external: ["cli", "desktop"],
    all: ["mine", "other", "cli", "desktop", "unknown"],
  };
  function rowSource(row) {
    if (Object.hasOwn(row, "source")) return ["agent-nexus", "external"].includes(row.source) ? row.source : null;
    return legacySources["agent-nexus"].includes(row.ownership) ? "agent-nexus"
      : legacySources.external.includes(row.ownership) ? "external" : null;
  }
  const allowedSources = (row, source) => source === "all" || rowSource(row) === source;
  const isRow = row => typeof row?.kind === "string" && typeof row?.id === "string";
  const isCursor = value => Number.isInteger(value) && value > 0 && value <= 2048;
  const canPage = page => isCursor(page?.next) || Object.values(page?.legacy || {}).some(isCursor);

  async function requestSidebar(device, source, prior, more, signal) {
    const cursor = more ? prior?.next || 0 : 0;
    const fromLegacyCursor = more && prior?.legacy;
    let result;
    if (!fromLegacyCursor) {
      result = await api.sidebar(device.id, { source, cursor }, signal);
      if (result?.code !== "bad_sidebar_filter") {
        return result && { ...result, next: isCursor(result.next) && result.next > cursor ? result.next : null };
      }
    }
    // Unsupported newer filters on older enrolled hosts; only consume their
    // explicitly labelled compact index, never fetch a conversation's history.
    const scopes = legacySources[source];
    const pages = await Promise.all(scopes.map(async scope => {
      const offset = more ? prior?.legacy?.[scope] : 0;
      if (offset == null || signal.aborted) return [scope, null, offset];
      const answer = await api.sidebar(device.id, { source: scope, cursor: offset }, signal);
      return [scope, answer, offset];
    }));
    if (signal.aborted) return { error: "cancelled", code: "cancelled" };
    const valid = pages.filter(([, response]) => response && !response.error && response.available !== false);
    if (!valid.length) return pages.find(([, response]) => response)?.[1] || result;
    const legacy = Object.fromEntries(valid.map(([scope, response, offset]) =>
      [scope, isCursor(response.next) && response.next > offset ? response.next : null]));
    return { sessions: valid.flatMap(([scope, response]) => listOf(response, "sessions").filter(s => s?.ownership === scope)),
      next: null, legacy,
      partial: valid.length < pages.filter(([, response]) => response).length
        || (!device.self && !device.peerNetwork) }; // old gateway-device scopes could silently omit other authors
  }

  function sidebarItems() {
    if (!api.sidebar) return S.sessions;
    return sidebarDevices().flatMap(d => (sidebarPages.get(sidebarKey(d))?.rows || []).map(s => ({ ...s,
      sidebarHost: sidebarKey(d), sidebarDevice: d.id, sidebarName: d.name, sidebarOnline: d.online !== false })));
  }

  async function refreshSidebar({ reset = false, more = false, force = false } = {}) {
    if (!api.sidebar || !alive()) return;
    if (reset || force) {
      sidebarRequest?.abort();
      if (reset) sidebarPages.clear();
      sidebarScope = S.sidebarSource;
      sidebarBusy = false;
      sidebarFetchedAt = 0;
    }
    if (sidebarBusy || (!more && !reset && !force && Date.now() - sidebarFetchedAt < 4500)) return;
    if (sidebarScope !== S.sidebarSource) return refreshSidebar({ reset: true });
    const devices = sidebarDevices();
    const safeKeys = new Set(S.devices.map(sidebarKey));
    for (const key of sidebarPages.keys()) if (!safeKeys.has(key)) sidebarPages.delete(key);
    const wanted = devices.filter(d => d.online !== false && (more ? canPage(sidebarPages.get(sidebarKey(d)))
      : force || !sidebarPages.get(sidebarKey(d))?.extended));
    if (!wanted.length) {
      sidebarLoading = false;
      sidebarFailures = devices.filter(d => d.online === false).length;
      sidebarTruncated = false;
      renderSessions();
      return;
    }
    const request = new AbortController();
    sidebarRequest = request;
    sidebarBusy = true;
    sidebarLoading = !devices.some(d => sidebarPages.has(sidebarKey(d)));
    sidebarFailures = devices.filter(d => d.online === false).length;
    sidebarTruncated = false;
    const source = S.sidebarSource;
    const selection = S.sidebarDevice;
    const current = () => !request.signal.aborted && request === sidebarRequest
      && source === S.sidebarSource && selection === S.sidebarDevice;
    renderSessions();
    try {
      if (api.conversations && !more) {
        const result = await api.conversations(source, selection ? devices[0]?.id : undefined, request.signal);
        if (!current()) return;
        // Old aggregates can announce truncation without resumable cursors.
        // Use their authorized per-device indexes instead of trapping users on a preview.
        const canContinue = result?.devices?.some(d => d && Object.hasOwn(d, "next"));
        if (result && (!result.truncated || canContinue || result.error)) {
          if (result.error) {
            for (const device of devices) sidebarPages.delete(sidebarKey(device));
            sidebarFailures = devices.length;
          } else {
            const report = new Map(result.devices.map(d => [d?.device_id, d]));
            for (const d of devices) {
              const state = report.get(d.id);
              if (d.online !== false && state?.available === false) sidebarFailures += 1;
              if (!state || (state.available === false && state.online !== false)) {
                sidebarPages.delete(sidebarKey(d)); // A removed or unauthorized target loses its old rows.
              } else if (state.available !== false) {
                const key = sidebarKey(d);
                if (!force && !reset && sidebarPages.get(key)?.extended) continue;
                const rows = result.sessions.filter(s => isRow(s) && s.device_id === d.id && allowedSources(s, source));
                const legacy = state.legacy_cursors && Object.fromEntries(legacySources[source]
                  .filter(scope => isCursor(state.legacy_cursors[scope])).map(scope => [scope, state.legacy_cursors[scope]]));
                sidebarPages.set(key, { rows, next: isCursor(state.next) ? state.next : null,
                  legacy, extended: false });
              }
            }
            sidebarTruncated = result.truncated === true && !devices.some(d => canPage(sidebarPages.get(sidebarKey(d))));
          }
          return;
        }
      }
      // Cancellable batches cap concurrency, not how many registered devices can be listed.
      for (let start = 0; start < wanted.length && current(); start += 4) {
        await Promise.all(wanted.slice(start, start + 4).map(async d => {
          const key = sidebarKey(d);
          const prior = sidebarPages.get(key);
          let result;
          try { result = await requestSidebar(d, source, prior, more, request.signal); }
          catch { result = { error: "读取设备会话失败" }; }
          if (!current() || !S.devices.some(item => sidebarKey(item) === key)) return;
          if (!result || result.error || result.available === false || !Array.isArray(result.sessions)) {
            sidebarFailures += 1;
            // Authorization failure never reuses prior sensitive summaries.
            if (!more || /locked|403|401|forbidden|scope|unknown_op/.test(result?.code || ""))
              sidebarPages.delete(key);
            return;
          }
          if (result.partial) sidebarFailures += 1;
          const scopedRows = result.sessions.filter(s => isRow(s) && allowedSources(s, source)).slice(0, 240);
          const rows = new Map((more ? prior?.rows || [] : []).map(s => [sessionKey(s), s]));
          for (const item of scopedRows) rows.set(sessionKey(item), item);
          sidebarPages.set(key, { rows: [...rows.values()].slice(0, 2048), legacy: result.legacy,
            next: isCursor(result.next) ? result.next : null, extended: more });
        }));
        if (current() && (!sidebarLoading || devices.some(d => sidebarPages.has(sidebarKey(d))))) {
          sidebarLoading = false;
          renderSessions();
        }
      }
    } finally {
      if (request === sidebarRequest) {
        sidebarLoading = false; sidebarBusy = false; sidebarFetchedAt = Date.now(); renderSessions();
      }
    }
  }

  function renderKinds() {
    const narrow = S.sidebarSource !== DEFAULT_SIDEBAR_SOURCE || S.sidebarDevice !== "" || S.filterKind !== "all";
    sidebarFilters.setAttribute("aria-pressed", String(narrow));
    sidebarFilters.title = narrow ? "会话筛选已开启" : "筛选会话";
  }

  function openSidebarFilters(anchor) {
    const field = (name, select) => el("label", { class: "field" }, el("span", { class: "field-label" }, name), select);
    const source = el("select", { class: "select", "aria-label": "会话来源" },
      ...SOURCES.map(([key, label]) => el("option", { value: key, selected: S.sidebarSource === key }, label)));
    const device = el("select", { class: "select", "aria-label": "会话设备" });
    const updateDevices = () => {
      mount(device, el("option", { value: "" }, "全部"), ...S.devices.map(d =>
        el("option", { value: deviceChoice(d) },
          [d.name || d.id || "本机", d.network_name, d.online === false ? (d.hint || "不可用") : ""].filter(Boolean).join(" · "))));
      device.value = S.sidebarDevice;
    };
    updateDevices();
    const kinds = new Set([...KIND_ORDER, "api", ...sidebarItems().map(s => tabKind(s.kind))]);
    const engine = el("select", { class: "select", "aria-label": "会话 CLI 或模型" },
      el("option", { value: "all" }, "全部"), ...[...kinds].map(kind =>
        el("option", { value: kind, selected: kind === S.filterKind }, kind === "api" ? "API 模型" : kindShort(kind))));
    const reset = el("button", { class: "btn btn-sm", type: "button", onclick: () => {
      source.value = DEFAULT_SIDEBAR_SOURCE; device.value = ""; engine.value = "all"; commit();
    } }, "恢复默认");
    function commit() {
      const changed = source.value !== S.sidebarSource;
      const moved = device.value !== S.sidebarDevice;
      S.sidebarSource = source.value;
      S.sidebarDevice = device.value;
      S.filterKind = engine.value;
      if ((changed || moved) && api.sidebar) refreshSidebar({ reset: changed, force: moved });
      else renderSessions();
    }
    source.onchange = device.onchange = engine.onchange = commit;
    const reload = el("button", { class: "btn btn-sm", type: "button", onclick: async () => {
      await refreshDevices();
      await refreshSidebar({ force: true });
    } }, "刷新设备与会话");
    popover(anchor, el("div", { class: "chat-config stack" }, field("来源", source), field("设备", device), field("CLI / API", engine),
      el("p", { class: "hint" }, "默认显示已登记设备上由 Agent-Nexus 发起的会话。"), el("div", { class: "row wrap" }, reset, reload)),
      { label: "筛选会话", cls: "chat-sidebar-filter-pop", onClose: () => { updateFilterDevices = null; } });
    updateFilterDevices = updateDevices;
    if (Date.now() - devicesAt > 4500) refreshDevices();
  }

  // One filter for CLI kinds; all API models share the API option.
  function tabKind(kind) { return isApiKind(kind) ? "api" : kind; }
  const kindFilter = (kind) => S.filterKind === "all" || tabKind(kind) === S.filterKind;

  function sessionTitle(s) { return s.alias || s.title || "（无标题）"; }
  function runFor(s) { return (s.sidebarDevice === undefined || s.sidebarDevice === S.device)
    ? S.runs.find(r => r.kind === s.kind && r.session_id && r.session_id === s.id && r.state !== "closed") : undefined; }

  function renderSessions() {
    renderKinds();
    if (api.sidebar ? sidebarLoading : S.sessionsState === "loading") {
      mount(sideList, Array.from({ length: 5 }, (_, i) => el("div", { class: "chat-sess skeleton-row" },
        el("span", { class: `skeleton ${i % 2 ? "w-60" : "w-80"}` }), el("span", { class: "skeleton w-40", style: { height: "10px" } }))));
      return;
    }
    if (!api.sidebar && S.sessionsState === "error") {
      mount(sideList, el("div", { class: "chat-side-empty" }, el("p", {}, S.sessionsError || "读取会话失败"),
        el("button", { class: "btn btn-sm", type: "button", onclick: () => (S.device === undefined ? init() : refreshSessions()) }, icon("refresh-cw", { size: 14 }), "重试")));
      return;
    }
    const q = S.query;
    const inventory = sidebarItems();
    const visible = inventory.filter(s => !s.hidden && kindFilter(s.kind)
      && (!q || [s.alias, s.title, s.cwd, s.context?.workdir, s.sidebarName,
        s.context ? targetName(s.context.device) : ""].some(v => String(v || "").toLowerCase().includes(q))));
    // a run whose session is not on disk yet (new, or a CLI that writes its file late) still gets a row
    const known = new Set(inventory.filter(s => s.sidebarDevice === undefined || s.sidebarDevice === S.device).map(x => `${x.kind}:${x.id}`));
    const pendingRuns = S.runs.filter((r) => r.state !== "closed" && (!r.session_id || !known.has(`${r.kind}:${r.session_id}`))
      && kindFilter(r.kind) && (!api.sidebar || ([DEFAULT_SIDEBAR_SOURCE, "all"].includes(S.sidebarSource) &&
        (S.sidebarDevice === "" || JSON.stringify(S.device) === S.sidebarDevice) && ownRuns.has(JSON.stringify([S.device, r.rid])))));
    // forks nest under the session they came from (session-tree.js, §3); a search opens every fork
    const { pinned, recent, archived } = sessionSections(visible, {
      all: new Map(inventory.map(x => [sessionKey(x), x])), collapsed: forkCollapsed(), expandAll: !!q,
      openKey: S.session ? sessionKey(inventory.find(x => x.kind === S.session.kind && x.id === S.session.id &&
        (x.sidebarDevice === undefined || x.sidebarDevice === S.device)) || S.session) : "", title: sessionTitle,
    });
    const info = api.sidebar && (sidebarFailures || sidebarTruncated) ? el("p", { class: "hint chat-side-status", role: "status" },
      sidebarFailures ? (visible.length ? "部分设备的会话暂不可用，已显示其余设备。" : "当前筛选下有设备暂不可用。")
        : "这里只显示当前范围内最近的会话。") : null;
    const more = api.sidebar && sidebarDevices().some(d => d.online !== false && canPage(sidebarPages.get(sidebarKey(d))))
      ? el("button", { class: "btn btn-ghost btn-sm chat-more-sessions", type: "button", disabled: sidebarBusy,
        onclick: () => refreshSidebar({ more: true }) }, "加载更多会话") : null;
    if (!visible.length && !pendingRuns.length) {
      mount(sideList, el("div", { class: "chat-side-empty" },
        el("p", {}, q ? "没有匹配的会话" : sidebarFailures
          ? "可用设备中没有符合筛选的会话" : S.sidebarSource === DEFAULT_SIDEBAR_SOURCE
            ? "暂无 Agent-Nexus 会话" : S.sidebarSource === "external" ? "暂无外部会话" : "暂无会话"),
        !q && sidebarFailures ? el("button", { class: "btn btn-sm", type: "button", onclick: () => refreshSidebar({ force: true }) }, "重试") : null),
      info, more);
      return;
    }
    const showKind = S.filterKind === "all";
    const groups = [];
    if (pendingRuns.length) groups.push(pendingRuns.map((r) => runItem(r, showKind)));
    if (pinned.length) groups.push(el("div", { class: "chat-group-label" }, xicon("pin", { size: 12 }), "置顶"), treeRows(pinned, showKind));
    if (recent.length) groups.push(pinned.length ? el("div", { class: "chat-group-label" }, "最近") : null, treeRows(recent, showKind));
    if (archived.length) {
      const details = el("details", { class: "chat-archived", open: !!S.archivedOpen || !!q, ontoggle: (e) => { S.archivedOpen = e.currentTarget.open; } },
        el("summary", { class: "chat-group-label" }, icon("chevron-right", { size: 12 }), `已归档 ${visible.filter((x) => x.archived).length}`),
        treeRows(archived, showKind));
      groups.push(details);
    }
    mount(sideList, groups, info, more);
  }

  async function openSidebarSession(s) {
    if (s.sidebarOnline === false) {
      toast("原设备离线，不能在其他设备打开这条会话", { type: "warn" });
      return;
    }
    if (s.sidebarDevice !== undefined && s.sidebarDevice !== S.device) {
      if (!usableDevice(s.sidebarDevice)) {
        toast("原设备离线，不能在其他设备打开这条会话", { type: "warn" });
        return;
      }
      await selectDevice(s.sidebarDevice, { restore: false, strict: true });
      if (S.device !== s.sidebarDevice || S.deviceError) return;
    }
    return openSession(s);
  }

  // The fork tree's rows (§3): a parent with forks is followed by its 「N 个分叉」 toggle line, then its forks.
  // Folded parents are this viewer's own choice (`forkCollapsed` in the stored chat state).
  function forkCollapsed() { const value = store.read().forkCollapsed; return value && typeof value === "object" ? value : {}; }
  function toggleForks(key, open) {
    const next = { ...forkCollapsed() };
    delete next[key];
    if (!open) next[key] = true;
    // newest choices last, capped like slashSeen: keys of deleted sessions fall off in time
    store.write({ forkCollapsed: Object.fromEntries(Object.entries(next).slice(-200)) });
    renderSessions();
    sideList.querySelector(`.chat-fork-toggle[data-key="${CSS.escape(key)}"]`)?.focus();
  }
  function treeRows(rows, showKind) {
    return rows.flatMap((row) => {
      const item = sessionItem(row.s, showKind, row);
      if (!row.forks) return [item];
      const open = !row.collapsed;
      // held open by a search or by the open session inside: the toggle can't fold it, so it says why instead
      const held = row.forced === "search" ? "搜索时全部展开" : row.forced === "open" ? "当前打开的会话在里面" : null;
      return [item, el("button", {
        class: "chat-fork-toggle", type: "button", "aria-expanded": String(open), dataset: { key: row.key }, style: `--depth:${row.depth + 1}`,
        "aria-disabled": held ? "true" : null, title: held,
        "aria-label": `${sessionTitle(row.s)} 的 ${row.forks} 个分叉：${held || (open ? "收起" : "展开")}`,
        onclick: () => { if (!held) toggleForks(row.key, !open); },
      }, icon("chevron-right", { size: 12 }), `${row.forks} 个分叉`)];
    });
  }

  // Keep the full title and folder on hover, not in every row. Folder search and resume still use the paths.
  function rowTitle(title, ctx, cwd, where) {
    const location = ctx?.mode === "gateway" && ctx.workdir
      ? `经网关操作 ${targetName(ctx.device)} 上的 ${ctx.workdir}` : where || cwd;
    return location ? `${title}\n${location}` : title;
  }

  // §3 待回答: the Agent of this row asked the owner something (ask_user) that is still open
  function asksOf(address) { return address ? openAsks.get(address) || 0 : 0; }
  function askBadge(address) {
    const n = asksOf(address);
    if (!n) return null;
    return el("span", { class: "chat-sess-ask", role: "img", title: `有 ${n} 个提问等你回答`, "aria-label": `有 ${n} 个提问等你回答` },
      icon("circle-question-mark", { size: 11 }), el("span", { "aria-hidden": "true" }, n > 1 ? `待回答 ${n}` : "待回答"));
  }

  // a session that is a project's member (docs/projects.md §12.6): a small tag with the project's name, which opens it
  // (inside the row's button, so not a focusable link of its own: the context line has the link)
  function projectTag(project) {
    if (!project?.id) return null;
    const name = project.name || "项目";
    return el("span", { class: "chat-sess-proj", title: `项目 ${name}${project.member_name ? ` · @${project.member_name}` : ""}（点击打开项目）`,
      onclick: (event) => { event.stopPropagation(); event.preventDefault(); location.hash = `#/projects/${encodeURIComponent(project.id)}`; } },
    xicon("folders", { size: 11 }), el("span", { class: "truncate" }, name));
  }

  function runItem(run, showKind) {
    const active = S.rid === run.rid;
    const busy = ["starting", "running"].includes(active ? S.runState : run.state);
    const title = run.title || "新对话";
    return el("div", { class: `chat-sess ${active ? "active" : ""}`, role: "listitem" },
      el("button", { class: "chat-sess-main", type: "button", "aria-current": active ? "true" : null,
        title: rowTitle(title, run.context, run.workdir, run.where), onclick: () => attachRun(run) },
        showKind ? kindMark(run.kind, { label: kindLabel(run.kind, agentInfo(run.kind)) }) : null,
        el("span", { class: "chat-sess-body" },
          el("span", { class: "chat-sess-title" }, busy ? el("span", { class: "chat-live", title: "进行中" }) : null,
            el("span", { class: "truncate" }, title), askBadge(run.address),
            el("span", { class: "chat-sess-time" }, busy ? "进行中" : "空闲")),
          projectTag(run.project))));
  }

  function sessionItem(s, showKind, row = null) {
    const ownedHere = s.sidebarDevice === undefined || s.sidebarDevice === S.device;
    const active = ownedHere && S.session && S.session.id === s.id && S.session.kind === s.kind;
    const depth = row?.depth || 0;
    const hint = row?.hint || null;
    const running = runFor(s);
    const canManage = ownedHere && (s.ownership === undefined || s.ownership === "mine");
    const more = canManage ? el("button", { class: "btn btn-ghost btn-icon btn-sm chat-sess-more", type: "button", "aria-label": `${sessionTitle(s)} 的操作`, "aria-haspopup": "menu",
      onclick: (event) => { event.stopPropagation(); sessionMenu(s, more, row); } }, icon("ellipsis", { size: 16 })) : null;
    const title = el("span", { class: "chat-sess-title" },
      running && ["starting", "running"].includes(running.rid === S.rid ? S.runState : running.state) ? el("span", { class: "chat-live", title: "进行中" }) : null,
      s.pinned ? xicon("pin", { size: 12, cls: "chat-pin" }) : null,
      el("span", { class: "truncate" }, sessionTitle(s)),
      askBadge(s.address || running?.address),
      el("span", { class: "chat-sess-time" }, relTime(s.updated_at)));
    const node = el("div", { class: `chat-sess ${active ? "active" : ""} ${s.archived ? "archived" : ""} ${depth ? "child" : ""}`, role: "listitem",
      "aria-level": row ? String(row.level) : null, style: depth ? `--depth:${depth}` : null, dataset: { id: s.id, kind: s.kind, host: s.sidebarHost || "" } },
      el("button", { class: "chat-sess-main", type: "button", "aria-current": active ? "true" : null, "aria-disabled": s.sidebarOnline === false ? "true" : null,
        title: rowTitle(sessionTitle(s), s.context, s.cwd, s.where || s.sidebarName), onclick: () => openSidebarSession(s) },
        showKind ? kindMark(s.kind, { label: kindLabel(s.kind, agentInfo(s.kind)) }) : null,
        el("span", { class: "chat-sess-body" }, title,
          s.sidebarName ? el("span", { class: "chat-sess-sub truncate" }, s.sidebarName, s.sidebarOnline === false ? " · 离线" : "") : null,
          s.subagents > 0 || s.project?.id ? el("span", { class: "chat-sess-sub" },
            s.subagents > 0 ? el("span", { class: "chat-sess-subagents", title: `${s.subagents} 个子代理会话` }, `子代理 ${s.subagents}`) : null,
            projectTag(s.project)) : null,
          hint ? el("span", { class: `chat-sess-fork ${hint.missing ? "missing" : ""}`, title: hint.text }, icon("git-branch", { size: 11 }), el("span", { class: "truncate" }, hint.text)) : null)),
      more);
    if (canManage) node.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      // the keyboard's menu key reports (0, 0): anchor to the row's ⋯ button instead
      sessionMenu(s, event.clientX || event.clientY ? { x: event.clientX, y: event.clientY } : more, row);
    });
    return node;
  }

  function sessionMenu(s, anchor, row = null) {
    // a fork (§3): 移出到顶层 / 放回原会话 are stored in the device's session metadata, so every device sees them
    const all = new Map(sidebarItems().map(x => [sessionKey(x), x]));
    const forkItems = forkMenuItems(s, { nested: !!row?.node?.parent, all }).map((item) => ({
      label: item.label, icon: item.action === "parent" ? "git-branch" : item.action === "detach" ? "corner-left-up" : "reply",
      disabled: item.disabled, title: item.title,
      onClick: () => (item.action === "parent" ? openParent(all.get(sessionKey({ ...s, id: s.forked_from })))
        : setMeta(s, { detached: item.action === "detach" }, item.action === "detach" ? "已移到顶层" : "已放回原会话")),
    }));
    menu(anchor, [
      { label: "重命名", icon: "pencil", onClick: () => renameInline(s) },
      ...forkItems,
      { label: s.pinned ? "取消置顶" : "置顶", icon: "pin", onClick: () => setMeta(s, { pinned: !s.pinned }, s.pinned ? "已取消置顶" : "已置顶") },
      { label: s.archived ? "取消归档" : "归档", icon: "archive", onClick: () => setMeta(s, { archived: !s.archived }, s.archived ? "已移回最近" : "已归档") },
      { label: "复制会话 ID", icon: "copy", onClick: () => copy(s.id) },
      "sep",
      { label: "从列表移除", icon: "eye-off", onClick: () => removeFromList(s) },
      { label: "删除会话文件…", icon: "trash", danger: true, onClick: () => deleteFile(s) },
    ], { align: "end", label: "会话操作" });
  }

  function openParent(parent) {
    if (!parent) return;
    if (parent.archived) S.archivedOpen = true;
    openSession(parent);
  }

  async function setMeta(s, patch, done) {
    const before = { ...s };
    Object.assign(s, patch);
    renderSessions();
    try {
      await call("agent_session_meta", { kind: s.kind, id: s.id, ...patch });
      if (done) toast(done, { timeout: 1800 });
    } catch (error) {
      Object.assign(s, before);
      renderSessions();
      toast(error.message, { type: "bad", title: "没有保存" });
    }
  }

  function renameInline(s) {
    const row = [...sideList.querySelectorAll(`.chat-sess[data-id="${CSS.escape(s.id)}"][data-kind="${CSS.escape(s.kind)}"]`)]
      .find(item => item.dataset.host === (s.sidebarHost || ""));
    if (!row) return;
    const field = el("input", { class: "input chat-rename", value: sessionTitle(s), "aria-label": "会话名称", maxlength: "120" });
    let finished = false;
    const finish = (commit) => {
      if (finished) return;
      finished = true;
      const value = field.value.trim();
      if (commit && value && value !== sessionTitle(s)) setMeta(s, { alias: value }, "已重命名");
      else renderSessions();
    };
    field.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); finish(true); }
      if (event.key === "Escape") { event.preventDefault(); finish(false); }
    });
    field.addEventListener("blur", () => finish(true));
    mount(row, field);
    field.focus();
    field.select();
  }

  async function removeFromList(s) {
    await setMeta(s, { hidden: true });
    if (S.session?.id === s.id) newChat();
    toast("已从列表移除（会话文件还在）", { action: { label: "撤销", onClick: () => setMeta(s, { hidden: false }) } });
  }

  async function deleteFile(s) {
    const ok = await confirmDialog({
      title: "删除会话文件？",
      message: `“${sessionTitle(s)}”的记录文件会从 ${deviceName()} 上删除，${kindLabel(s.kind)} 也无法再续接这个会话。此操作不能撤销。`,
      confirmLabel: "删除文件", danger: true,
    });
    if (!ok) return;
    try {
      await call("agent_session_meta", { kind: s.kind, id: s.id, delete_file: true });
      S.sessions = S.sessions.filter((x) => !(x.id === s.id && x.kind === s.kind));
      if (S.session?.id === s.id) newChat();
      renderSessions();
      toast("会话文件已删除");
    } catch (error) {
      toast(error.message, { type: "bad", title: "删除失败" });
    }
  }

  // ============================================================ rendering: head line + the composer's chips

  /** One chip of the composer's settings row: a small icon and a short value; the full text is its name. */
  function chip({ name, value, iconNode = null, onClick, cls = "" }) {
    return el("button", { class: `chat-chip ${cls}`, type: "button", "aria-haspopup": cls === "chat-chip-model" ? "menu" : "true", "aria-expanded": "false", title: name, "aria-label": name, onclick: onClick },
      iconNode, value == null ? null : el("span", { class: "chat-chip-value" }, typeof value === "string" ? el("span", { class: "truncate" }, value) : value));
  }

  function renderBar() {
    const info = agentInfo();
    const status = info ? installStatus(info) : agentStatus(null);
    const agentName = S.kind ? kindShort(S.kind, info) : S.loading ? "检测中…" : "选择 Agent";
    // a session whose folder is gone and no new one picked: the chip names the missing folder, not a leftover one
    const goneDir = S.session?.cwd_missing && !S.rid && !S.relocateTo ? S.session.cwd || "" : "";
    const folder = goneDir ? { value: `${folderBase(shortPath(goneDir)) || goneDir}（已不存在）`, device: "", gateway: false, title: `目录：${goneDir}（已不存在，点这里选新目录）` }
      : folderChip({ workdir: S.workdir, context: gatewayCtx() ? S.context : null, runnerName: deviceName(), targetName: targetName(S.context.device), independent: independent() });
    const locked = S.project?.id ? projectPermission(info) : null;
    const perm = locked ? chip({ name: `权限：${locked.label}，由项目设置`, value: locked.label, cls: `chat-chip-perm locked ${locked.full ? "danger" : ""}`,
      iconNode: icon(locked.full ? "triangle-alert" : "lock", { size: 14, cls: "chat-chip-icon" }), onClick: (event) => projectPermissionMenu(event.currentTarget) })
      : chip({ name: `权限：${S.permissionCapped ? gateNote() : permLabel()}`, value: permChipValue(), cls: `chat-chip-perm ${S.permission === "full" ? "danger" : ""} ${S.permissionCapped ? "warn" : ""}`,
        iconNode: icon(S.permission === "full" ? "triangle-alert" : "shield-check", { size: 14, cls: "chat-chip-icon" }), onClick: (event) => permissionMenu(event.currentTarget) });
    const apiSelected = isApiKind(S.kind);
    const canChooseCliModel = modelChoosable(info, S.kind);
    const list = canChooseCliModel ? S.modelLists[modelKey(S.kind)] : null;
    const selectedModel = currentModel();
    const defaultModel = list?.default;
    const selection = apiSelected ? agentName : selectedModel || defaultModel ? modelLabel(selectedModel || defaultModel, list || {}) : "默认模型";
    const model = canChooseCliModel || apiSelected ? chip({
      name: "模型：" + selection, value: selection, cls: "chat-chip-model",
      iconNode: xicon("chevron-down", { size: 12, cls: "chat-chip-icon" }),
      onClick: (event) => modelMenu(event.currentTarget, folder),
    }) : null;
    if (canChooseCliModel && !list) {
      const kind = S.kind, key = modelKey(S.kind);
      if (!modelsAsked.has(key)) {
        modelsAsked.add(key);
        loadModels(kind).then(result => {
          const id = currentModel() || result?.default;
          if (!id || key !== modelKey(S.kind) || !model.isConnected) return;
          const value = modelLabel(id, result);
          model.querySelector(".chat-chip-value .truncate").textContent = value;
          model.setAttribute("aria-label", "模型：" + value);
          model.title = "模型：" + value;
        }).catch(() => {});
      }
    }
    const tools = chip({ name: `对话配置：${agentName} · ${deviceName()} · ${folder.value}`,
      value: apiSelected ? "配置" : [S.kind ? agentChipMark(status) : null, el("span", { class: "truncate" }, agentName),
        S.kind && status.tone !== "ok" ? el("span", { class: "chat-chip-status" }, status.label) : null],
      cls: "chat-chip-setup", iconNode: xicon("sliders-horizontal", { size: 15, cls: "chat-chip-icon" }),
      onClick: (event) => configurationPanel(event.currentTarget, folder) });
    mount(chips, tools, perm);
    mount(chipsEnd, model);
    chipsEnd.hidden = !model;
    requestAnimationFrame(() => chipsEdge());
    renderTitle();
    renderCtxLine();
  }
  function apiModelOptions() {
    const options = new Map();
    for (const device of S.devices) {
      const rows = [...(device.models || []), ...(device.id === S.device && !device.peerNetwork ? S.agents : [])];
      for (const row of rows) {
        if (!isApiKind(row.kind) || typeof row.model !== "string" || !row.model) continue;
        const key = JSON.stringify([device.id ?? null, row.kind]);
        const online = device.online !== false;
        options.set(key, { key, device, row, online, enabled: online && row.allowed !== false &&
          (row.ready === true || row.login === "ok") });
      }
    }
    return [...options.values()];
  }

  const seenPromptVersions = new Map();
  function sharedPromptScope() {
    const routing = api.promptScope?.(S.device) || "local";
    if (S.device !== null || routing !== "local") return routing;
    const opt = store.read().localPromptScopes?.[promptChoiceKey("local")];
    return /^[a-f0-9]{64}$/.test(opt || "") ? opt : "local";
  }
  function promptChoiceKey(scope, authority = "") {
    return JSON.stringify([scope, authority, S.kind || "", isApiKind(S.kind) ? "" : currentModel()]);
  }
  async function promptForOpen() {
    const scope = sharedPromptScope();
    if (scope === "local" || !api.promptLibrary) return { preset: S.preset };
    const key = promptChoiceKey(scope);
    const view = await api.promptLibrary(scope, "read");
    if (!view?.revision || !view?.digest) {
      // Old peers/gateways can still run ordinary chats, but never silently
      // replace an explicitly selected shared preset with a private one.
      if (!seenPromptVersions.has(key) && (view?.code === "prompt_library_unsupported" || !view?.error))
        return { preset: "default" };
      throw new Error(view?.error || "提示词库暂不可用，没有换用其他预设");
    }
    const known = seenPromptVersions.get(key);
    if (known && (known.digest !== view.digest || known.authority !== view.authority || known.revision !== view.revision))
      throw new Error("提示词库版本已变更，请重新打开对话配置确认预设");
    const preset = store.read().promptChoices?.[promptChoiceKey(scope, view.authority)] || "default";
    if (!(view.presets || []).some(p => p.id === preset)) throw new Error("保存的提示词预设已不存在，请手动重选");
    return { prompt_ref: { scope, preset, revision: view.revision, digest: view.digest,
                          ...(view.authority ? { authority: view.authority } : {}) } };
  }

  const apiRealm = e => e.device.peerNetwork || (e.row.source === "gateway_model" ? "gateway" : "device");

  async function applyApiModel(key, close) {
    const next = apiModelOptions().find(e => e.key === key && e.enabled);
    if (!next) { toast("所选模型已不可用", { type: "warn" }); return; }
    const busy = () => Boolean(S.rid || S.session);
    const moved = S.device !== next.device.id;
    const changed = S.kind !== next.row.kind;
    if (busy() && (moved || changed) &&
        !await confirmDialog({ title: "新开对话？", message: "原会话与目录留在原设备。换模型或运行设备会新开对话，不搬历史记录。",
          confirmLabel: "新开对话" })) return;
    close?.();
    if (moved) await selectDevice(next.device.id, { restore: false });
    if (!alive() || S.device !== next.device.id) return;
    if (!agentInfo(next.row.kind)) {
      // Retain the explicit requested selection in blocked state, never
      // silently use an unrelated default agent after a race with revocation.
      S.kind = next.row.kind;
      S.deviceError = "所选模型已不可用";
      persist(); renderAll();
      return;
    }
    if (changed && busy()) newChat();
    S.kind = next.row.kind;
    const prefs = Object.entries(store.read().apiProviderChoice || {}).slice(-63);
    store.write({ apiProviderChoice: { ...Object.fromEntries(prefs), [JSON.stringify([apiRealm(next), next.row.model])]: next.key } });
    if ((moved || changed) && independent()) { S.workdir = ""; S.context = directContext(); S.peerPreset = ""; }
    fitPermission(); persist(); renderAll(); input.focus({ preventScroll: true });
  }

  function configurationPanel(anchor, folder) {
    const rows = apiModelOptions();
    const runner = S.devices.find(d => d.id === S.device);
    const field = (label, control) => el("label", { class: "field" }, el("span", { class: "field-label" }, label), control);
    const active = rows.find(e => e.device.id === S.device && e.row.kind === S.kind);
    const realm = apiRealm;
    const scopes = new Map(rows.map(e => [realm(e), e.device.network_name ||
      (realm(e) === "gateway" ? "中心化网关" : realm(e) === "device" ? "在设备上配置" : realm(e).slice(0, 10))]));
    const scope = el("select", { class: "select", "aria-label": "模型网络范围" });
    const by = el("select", { class: "select", "aria-label": "查找方式" },
      el("option", { value: "model" }, "按模型"), el("option", { value: "device" }, "按设备找"));
    by.value = store.read().lookupView === "device" ? "device" : "model";
    const firstDevice = el("select", { class: "select", "aria-label": "先选设备" });
    const deviceField = field("先选设备", firstDevice);
    const visibleModels = () => rows.filter(e => realm(e) === scope.value && (by.value !== "device" ||
      JSON.stringify(e.device.id ?? null) === firstDevice.value));
    for (const [key, label] of scopes) scope.append(el("option", { value: key,
      selected: key === (active ? realm(active) : runner?.peerNetwork || "device") }, label));
    const choose = el("select", { class: "select", "aria-label": "API 模型" });
    function renderDeviceFilter() {
      const list = new Map(rows.filter(e => realm(e) === scope.value).map(e => [JSON.stringify(e.device.id ?? null), e.device]));
      const wanted = active ? JSON.stringify(active.device.id ?? null) : "";
      const saved = firstDevice.value;
      const selected = list.has(saved) ? saved : list.has(wanted) ? wanted : "";
      mount(firstDevice, el("option", { value: "" }, "先选择一台提供设备"),
        ...[...list].map(([id, d]) => el("option", { value: id, selected: id === selected },
          [d.name, d.online === false ? "离线" : ""].filter(Boolean).join(" · "))));
    }
    function renderModelList() {
      const modelRows = [...new Map(visibleModels().map(e => [e.row.model, e.row])).values()];
      mount(choose, el("option", { value: "" }, "选择 API 模型"),
        ...modelRows.map(r => el("option", { value: r.model, selected: active?.row.model === r.model && realm(active) === scope.value }, r.label || r.model)));
    }
    renderDeviceFilter();
    renderModelList();
    const host = el("select", { class: "select", "aria-label": "模型运行设备" });
    const modelHint = el("p", { class: "hint", role: "status" });
    const apply = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "使用此模型");
    const preset = el("select", { class: "select", "aria-label": "提示词预设" });
    const body = el("div", { class: "chat-config stack" });
    const jump = (label, glyph, run, disabled = false) =>
      el("button", { class: "btn btn-sm", type: "button", disabled, onclick: () => { pop.close(); run(); } }, icon(glyph, { size: 15 }), label);
    const row = (label, value, action) => el("div", { class: "row between wrap" }, el("div", { class: "stack chat-config-value" },
      el("strong", {}, label), el("span", { class: "small muted", title: value }, value)), action);
    const isBusyChat = () => Boolean(S.rid || S.session);
    const modelState = r => !r.online ? "离线" : r.row.allowed === false ? "目标未授权" : !r.enabled ? "未就绪" : "";
    function renderHosts() {
      const options = visibleModels().filter(e => e.row.model === choose.value);
      const available = options.filter(e => e.enabled);
      // Keep the exact existing device when unavailable; on a new selection a
      // sole actually configured device is the default, never an arbitrary replica.
      const preferred = store.read().apiProviderChoice?.[JSON.stringify([scope.value, choose.value])];
      const first = available.slice().sort((a, b) => (a.row.published_at || Infinity) - (b.row.published_at || Infinity)
        || Number(!!b.device.self) - Number(!!a.device.self) || a.key.localeCompare(b.key))[0];
      const pick = options.some(e => e.key === active?.key) ? active.key :
        available.some(e => e.key === preferred) ? preferred : first?.key || "";
      mount(host, el("option", { value: "" }, "选择实际提供该模型的设备"),
        ...options.map(e => el("option", { value: e.key, selected: e.key === pick, disabled: !e.enabled },
          [e.row.source === "gateway_model" ? "中心化网关" : e.device.name, e.device.network_name,
            e.row.provider_label, modelState(e)].filter(Boolean).join(" · "))));
      host.disabled = !options.length;
      apply.disabled = !available.some(e => e.key === host.value);
      modelHint.textContent = options.length && !available.length ? "该模型没有已授权且在线的运行设备。不会自动换提供者。" :
        "模型请求由所选设备（或网关模型的网关）发起，密钥不跟随组网同步。";
    }
    scope.onchange = () => { renderDeviceFilter(); renderModelList(); renderHosts(); };
    firstDevice.onchange = () => { renderModelList(); renderHosts(); };
    choose.onchange = renderHosts;
    host.onchange = () => { apply.disabled = !rows.some(e => e.key === host.value && e.enabled); };
    apply.onclick = () => applyApiModel(host.value, () => pop.close());
    const promptScope = sharedPromptScope();
    const privatePrompts = promptScope === "local";
    const promptHint = el("p", { class: "hint", role: "status" }, privatePrompts ? "本机私有模板，不会同步。"
      : "正在读取这个范围的共享预设…");
    const promptKey = promptChoiceKey(promptScope);
    const localScopes = el("select", { class: "select", "aria-label": "本机提示词库范围" });
    const localScopeField = field("本机提示词库范围", localScopes);
    localScopeField.hidden = true;
    let preferenceKey = promptKey;
    function renderPresets(items, selected) {
      const missing = !items.some(p => p.id === selected);
      mount(preset, missing ? el("option", { value: selected, disabled: true, selected: true }, "已保存的预设不可用，请重新选择") : null,
        ...items.map(p => el("option", { value: p.id, selected: selected === p.id }, p.name || p.id)));
    }
    if (privatePrompts) renderPresets(S.presets.length ? S.presets : [{ id: "default", name: "默认" }], S.preset);
    else preset.disabled = true;
    preset.onchange = () => {
      if (privatePrompts) { S.preset = preset.value; persist(); return; }
      const entries = Object.entries(store.read().promptChoices || {}).slice(-127);
      store.write({ promptChoices: { ...Object.fromEntries(entries), [preferenceKey]: preset.value } });
    };
    function cliByModel() {
      const query = el("input", { class: "input", type: "search", maxlength: 100, placeholder: "输入模型名或 ID", "aria-label": "查找 CLI 模型" });
      const results = el("div", { class: "stack", role: "status" });
      const cliScope = el("select", { class: "select", "aria-label": "CLI 搜索范围" });
      const cliDevices = S.devices.filter(d => d.cli !== false);
      const realms = new Map(cliDevices.map(d => [d.peerNetwork || "device", d.network_name || "本机及网关设备"]));
      for (const [key, label] of realms) cliScope.append(el("option", { value: key,
        selected: key === (runner?.peerNetwork || "device") }, label));
      const go = el("button", { type: "submit", class: "btn btn-sm" }, "查找支持这个模型的设备");
      let searchToken = 0;
      let busy = false;
      cliScope.onchange = () => { searchToken += 1; busy = false; go.disabled = false; mount(results); };
      const form = el("form", { class: "stack", onsubmit: async event => {
        event.preventDefault();
        if (busy || !pop.panel.isConnected) return;
        const wanted = query.value.trim().toLowerCase();
        if (!wanted) { query.focus(); return; }
        const scopeId = cliScope.value;
        const eligible = cliDevices.filter(d => d.online !== false && (d.peerNetwork || "device") === scopeId);
        const batch = eligible.slice(0, 8);
        if (!batch.length) { mount(results, "该范围没有在线并可查询的 CLI 设备。"); return; }
        const token = ++searchToken;
        const matches = [];
        let uncertain = 0;
        busy = true;
        go.disabled = true;
        mount(results, "正在读取在线设备所用 CLI 账号的模型目录…");
        for (let start = 0; start < batch.length && token === searchToken && pop.panel.isConnected; start += 3) {
          await Promise.all(batch.slice(start, start + 3).map(async device => {
            try {
              const info = await callOp(api, "agent_info", { catalogue: true }, device.id);
              const eligibleCLIs = normalizeAgents(info).filter(a => !isApiKind(a.kind) && agentStatus(a).state === "ready" && modelChoosable(a, a.kind));
              if (!eligibleCLIs.length) uncertain += 1;
              for (const a of eligibleCLIs.slice(0, 3)) {
                if (token !== searchToken || !pop.panel.isConnected) return;
                const catalog = await callOp(api, "agent_models", { kind: a.kind }, device.id);
                const verified = verifiedCliModels(catalog);
                if (!verified) { uncertain += 1; continue; }
                for (const m of verified.filter(m => `${m.id} ${m.label || ""}`.toLowerCase().includes(wanted)).slice(0, 12)) {
                  matches.push({ device, agent: a, catalog, model: m });
                }
              }
              if (eligibleCLIs.length > 3) uncertain += eligibleCLIs.length - 3;
            } catch { uncertain += 1; }
          }));
        }
        if (token !== searchToken || !pop.panel.isConnected) return;
        busy = false;
        go.disabled = false;
        matches.sort((a, b) => Number(b.device.id === S.device) - Number(a.device.id === S.device) ||
          String(a.device.name).localeCompare(String(b.device.name), "zh-CN"));
        mount(results, ...(matches.length ? matches.slice(0, 24).map(match => el("button", {
          type: "button", class: "menu-item", onclick: async () => {
            const { device, agent, model, catalog } = match;
            if (isBusyChat() && (device.id !== S.device || agent.kind !== S.kind) &&
                !await confirmDialog({ title: "在所选设备新开对话？", message: "现有会话和工作目录不会迁移。", confirmLabel: "新开对话" })) return;
            pop.close();
            const moved = device.id !== S.device;
            if (moved) await selectDevice(device.id, { restore: false });
            if (!alive() || device.id !== S.device) return;
            if (!agentInfo(agent.kind) || S.deviceError) {
              toast("所选的 CLI 或设备不可用，没有改到其他设备", { type: "warn" });
              return;
            }
            if (isBusyChat() && S.kind !== agent.kind) newChat();
            S.kind = agent.kind;
            S.modelLists[modelKey(agent.kind)] = { ...catalog, at: Date.now() };
            setModel(agent.kind, model.id);
            fitPermission(); persist(); renderAll();
          } }, icon("cpu", { size: 15 }), `${modelIdLabel(match.model)} · ${kindShort(match.agent.kind, match.agent)} · ${match.device.name}`)) :
          [el("p", { class: "hint" }, "已核验的目录没有找到这个模型。")]),
          uncertain || eligible.length > batch.length ? el("p", { class: "hint" },
            "部分目录仅有静态提示、未核验或超出查询上限；未将它们列为可用。可以改用按设备找。") : null);
        pop.reposition();
      } }, field("CLI 搜索范围", cliScope), el("div", { class: "row wrap" }, query, go), results);
      return form;
    }
    const modelIdLabel = m => m.label || m.id;
    const cliSearch = cliByModel();
    const cliByDevice = el("div", { class: "stack" },
      row("CLI 运行设备", deviceName(), jump("切换设备", "monitor", () => deviceMenu(anchor))),
      row("CLI Agent", isApiKind(S.kind) ? "未选 CLI" : kindShort(S.kind, agentInfo()), jump("选择 CLI", "bot", () => agentMenu(anchor, { cliOnly: true }))),
      modelChoosable(agentInfo(), S.kind) ? row("CLI 账号模型", currentModel() || "默认模型", jump("更改模型", "cpu", () => modelMenu(anchor))) : null);
    const cliFields = el("div", { class: "stack" }, cliSearch, cliByDevice);
    const apiFields = el("div", { class: "chat-config-models stack" }, rows.length
      ? [field("模型网络范围", scope), deviceField, field("API 模型", choose), field("模型运行设备", host), modelHint, apply]
      : el("p", { class: "hint" }, "没有可选 API 模型。请在实际提供设备配置模型，并在去中心化网络中按需共享及授权。"),
      el("a", { href: "#/agent?tab=api&device=", class: "small" }, "本机模型与 API 设置"));
    const mode = el("select", { class: "select", "aria-label": "对话类型" },
      el("option", { value: "cli" }, "CLI Agent"), el("option", { value: "api", selected: isApiKind(S.kind) }, "API 模型"));
    const switchMode = () => {
      cliFields.hidden = mode.value !== "cli";
      apiFields.hidden = mode.value !== "api";
      cliSearch.hidden = by.value !== "model";
      cliByDevice.hidden = by.value !== "device";
      deviceField.hidden = by.value !== "device";
    };
    mode.onchange = switchMode;
    by.onchange = () => { store.write({ lookupView: by.value }); switchMode(); scope.onchange(); pop.reposition(); };
    switchMode();
    mount(body, el("div", { class: "chat-config-tabs" }, field("对话类型", mode), field("查找方式", by)), cliFields, apiFields,
      row("工作目录", folder.title, el("div", { class: "row wrap" },
        peerModel() ? jump("选发起端本机目录", "folder-open", () => {
          const target = targets().find(d => d.self);
          if (target) browseTarget(target);
        }, isBusyChat() || !runner?.online) : jump("选择目录", "folder-open", () => dirMenu(anchor)),
        peerModel() && gatewayCtx() ? jump("不使用目录", "x", () => useDirect(""), isBusyChat()) : null)),
      localScopeField, field("提示词预设（下次打开会话生效）", preset), promptHint,
      el("p", { class: "hint" }, "工作目录、提示词预设和临时目录各自独立。"),
      el("div", { class: "row wrap" }, jump("打开提示词库", "sliders-horizontal", () => {
        if (api.promptLibrary) location.hash = `#/agent?tab=prompts&scope=${encodeURIComponent(promptScope)}`;
        else editPrompts();
      }),
        !independent() ? jump("临时目录", "folder", tmpDrawer) : null));
    const pop = popover(anchor, body, { label: "对话配置", cls: "chat-setup-pop" });
    renderHosts();
    if (S.device === null && api.promptScope?.(S.device) === "local" && api.promptScopes) {
      api.promptScopes().then(scopes => {
        if (!pop.panel.isConnected || !scopes?.networks?.length) return;
        mount(localScopes, el("option", { value: "local", selected: promptScope === "local" }, "本机私有"),
          scopes.networks.map(n => el("option", { value: n.id, selected: n.id === promptScope },
            (n.name || n.id.slice(0, 10)) + " · 独立网络")));
        localScopeField.hidden = false;
        localScopes.onchange = () => {
          const entries = Object.entries(store.read().localPromptScopes || {}).slice(-127);
          store.write({ localPromptScopes: { ...Object.fromEntries(entries),
            [promptChoiceKey("local")]: localScopes.value } });
          pop.close();
          configurationPanel(anchor, folder);
        };
        pop.reposition();
      }).catch(() => {});
    }
    if (!privatePrompts && api.promptLibrary) api.promptLibrary(promptScope, "read").then(view => {
      if (!pop.panel.isConnected || promptKey !== promptChoiceKey(sharedPromptScope())) return;
      if (!view?.revision || !view?.digest) {
        promptHint.textContent = view?.error || "共享提示词库不可用；不会把私有模板复制到其他设备。";
        return;
      }
      if (!seenPromptVersions.has(promptKey) && seenPromptVersions.size >= 128)
        seenPromptVersions.delete(seenPromptVersions.keys().next().value);
      seenPromptVersions.set(promptKey, { revision: view.revision, digest: view.digest, authority: view.authority });
      preferenceKey = promptChoiceKey(promptScope, view.authority);
      preset.disabled = false;
      renderPresets(view.presets || [], store.read().promptChoices?.[preferenceKey] || "default");
      promptHint.textContent = (promptScope === "gateway" ? "中心化网关" : "当前独立网络") +
        " · 第 " + view.revision + " 版" + (view.stale ? " · 离线缓存" : "") +
        " · 运行端只取模板版本并自行渲染。";
      pop.reposition();
    }).catch(() => {});
    pop.reposition();
    if (Date.now() - devicesAt > 5000) refreshDevices();
  }

  // the Agent chip's icon: the CLI's mark, with a status dot when it is not ready
  function agentChipMark(status) {
    const mark = kindMark(S.kind, { size: "xs" });
    mark.classList.add("chat-chip-icon");
    if (status.tone && status.tone !== "ok") mark.dataset.tone = status.tone;
    return mark;
  }

  // --- the model (§16.7)
  const modelsAsked = new Set();   // "device:kind" lists asked for by the chip row (once)
  function currentModel() { return (S.kind && S.modelByRunner[modelKey(S.kind)]) || ""; }
  // 思考强度 per device and kind; a level the chosen model does not take counts as 默认 (nothing is sent)
  function currentEffort(choices) {
    const value = (S.sessionEffort !== null && S.sessionEffort !== undefined ? S.sessionEffort : S.kind && S.effortBy[modelKey(S.kind)]) || "";
    const list = choices || effortChoices(S.modelLists[modelKey(S.kind)], currentModel());
    return list.efforts.some((e) => e.id === value) ? value : "";
  }
  // the owner's pick: this device's level for the kind (and the open session's); `session`: only the open session's
  // level (opening a session / attaching to a run), so viewing one never changes what later new chats use
  function setEffort(kind, id, { quiet = false, session = false } = {}) {
    if (session) { S.sessionEffort = id || ""; renderBar(); return; }
    S.effortBy = { ...S.effortBy, [modelKey(kind)]: id || "" };
    store.write({ effortBy: S.effortBy });
    if (S.sessionEffort !== null && S.sessionEffort !== undefined) S.sessionEffort = id || "";
    renderBar();
    if (!quiet && S.rid && kind === S.kind && (id || "") !== (S.runEffort || "")) toast(`下一轮起思考强度：${id ? effortLabel(id) : "默认"}`, { type: "info", timeout: 2200 });
  }
  async function effortMenu(anchor) {
    const kind = S.kind;
    if (!kind) return;
    const list = await loadModels(kind);
    if (kind !== S.kind || !anchor.isConnected) return;
    const choices = effortChoices(list, currentModel());
    const items = effortMenuItems(choices, currentEffort(choices));
    menu(anchor, [
      { heading: "思考强度" },
      ...items.map((item) => ({ label: item.label, title: item.title ? `${item.label}：${item.title}` : item.label, checked: item.checked, onClick: () => setEffort(kind, item.id) })),
    ], { label: "思考强度" });
  }
  // model lists are per device and kind: Codex' model/list is account-specific, the CLI default is the device's config
  function modelKey(kind) { return `${S.device ?? ""}:${kind}`; }
  function setModel(kind, id) {
    S.modelByRunner = { ...S.modelByRunner, [modelKey(kind)]: id || "" };
    store.write({ modelByRunner: S.modelByRunner });
    renderBar();
    if (S.rid && kind === S.kind && (id || "") !== (S.runModel || "")) toast(`下一轮起使用 ${id || "默认模型"}`, { type: "info", timeout: 2200 });
  }
  async function loadModels(kind, { fresh = false } = {}) {
    const key = modelKey(kind);   // the device asked, even if the user switches devices meanwhile
    // a stale list (the device answered from its saved catalog while it asks the CLI again) is asked for once more
    const have = S.modelLists[key];
    if (have && !fresh && !(have.stale && Date.now() - (have.at || 0) > 8000)) return have;
    const hints = agentInfo(kind)?.models?.hints || [];
    let list;
    try {
      const value = await call("agent_models", { kind, fresh: fresh || undefined });
      const models = Array.isArray(value?.models) && value.models.length ? value.models : hints;
      list = { models, default: value?.default || "", source: models === hints ? "hints" : value?.source || "hints",
        stale: !!value?.stale, note: value?.note || "", cli_version: value?.cli_version || "", binary: value?.binary || null,
        catalog_version: value?.catalog_version || "", effort: !!value?.effort, efforts: Array.isArray(value?.efforts) ? value.efforts : [],
        default_effort: value?.default_effort || "", at: Date.now() };
    } catch {
      list = { models: hints, default: "", source: "hints", at: Date.now() };   // an older device: no agent_models
    }
    // never trade a list with models for an empty one (the menu's options "disappearing" when the CLI failed once)
    S.modelLists[key] = mergeModelList(S.modelLists[key], list);
    return S.modelLists[key];
  }
  async function modelMenu(anchor, folder) {
    const kind = S.kind, device = S.device;
    if (!kind) return;
    if (isApiKind(kind)) {
      const info = agentInfo(kind);
      const options = apiModelOptions();
      const active = options.find(e => e.device.id === device && e.row.kind === kind);
      const ok = active?.enabled && !S.deviceError;
      const available = active && !S.deviceError ? options.filter(e => e.device.id === device && apiRealm(e) === apiRealm(active) && e.enabled) : [];
      const name = e => e.row.label || e.row.model;
      menu(anchor, [
        { label: info?.label || apiName(kind), checked: true, disabled: !ok, hint: ok ? "" : "不可用" },
        ...available.filter(e => e !== active).map(e => ({ label: name(e), checked: false,
          hint: available.filter(row => name(row) === name(e)).length > 1 ? e.row.provider_label || e.row.kind.slice(4).split("/")[0] : "",
          onClick: () => applyApiModel(e.key) })),
        ...(folder ? ["sep", { label: "更多模型…", onClick: () => configurationPanel(anchor, folder) }] : []),
      ], { label: "模型", cls: "chat-model-pop", align: "end" });
      return;
    }
    const list = await loadModels(kind);
    if (kind !== S.kind || device !== S.device || !anchor.isConnected) return;
    const current = currentModel();
    const choices = effortChoices(list, current);
    const effort = currentEffort(choices);
    const info = agentInfo(kind);
    const status = info ? installStatus(info) : null;
    const unavailable = Boolean(S.deviceError || !status || status.state !== "ready");
    const items = modelMenuItems(list, current, { last: S.session?.kind === kind ? S.lastModel || "" : "" });
    const labels = new Map();
    for (const item of items) labels.set(item.label, (labels.get(item.label) || 0) + 1);
    menu(anchor, [
      ...(unavailable ? [{ heading: S.deviceError || status?.label || "模型未连接" }] :
        list.stale || list.source === "cache" || list.source === "hints" ? [{ heading: "模型列表未同步" }] : []),
      ...items.map((item) => ({ label: item.label, title: item.id || list.default || item.label,
        hint: !item.id ? list.default : labels.get(item.label) > 1 ? item.id : "",
        checked: item.checked, disabled: unavailable, onClick: () => setModel(kind, item.id) })),
      "sep",
      ...(!unavailable && choices.efforts.length ? [{ label: "思考强度", hint: effort ? effortLabel(effort) : "默认",
        onClick: () => effortMenu(anchor) }] : []),
      { label: "其他模型…", disabled: unavailable, onClick: () => otherModel(kind) },
    ], { label: "模型", cls: "chat-model-pop", align: "end" });
  }
  function otherModel(kind) {
    const field = el("input", { class: "input", type: "text", value: currentModel(), placeholder: "例如 opus、gpt-5.6-sol、gemini-2.5-pro", spellcheck: "false", autocomplete: "off" });
    const body = el("div", { class: "stack" },
      el("p", { class: "muted" }, `填写 ${kindLabel(kind)} 认识的模型名或别名；留空用它自己的默认模型。`), field);
    modal({
      title: "其他模型", size: "sm", body,
      actions: [
        { label: "取消" },
        { label: "使用", variant: "primary", onClick: () => {
          const value = field.value.trim();
          if (value && !MODEL_RE.test(value)) { toast("模型名只能包含字母、数字和 . _ - : / @ [ ] + =，最长 100 个字符", { type: "warn" }); return false; }
          setModel(kind, value);
          return true;
        } },
      ],
    });
    setTimeout(() => field.focus(), 0);
  }

  // the chip's short form of the permission ("沙箱内自动"); the menu and the chip's name keep the full one
  // the chip's text; a session choice the device's gate runs lower says so (§5)
  function permChipValue() {
    return S.permissionCapped ? [el("span", { class: "truncate" }, permShort()), el("span", { class: "chat-chip-status" }, "受设备限制")] : permShort();
  }
  function permShort() { return S.permission === "ask" && noApprovals() ? NO_APPROVAL_ASK[0].replace(/执行$/, "") : permLabel(); }

  function renderTitle() {
    const text = S.session ? sessionTitle(S.session) : S.rid ? "对话进行中" : "新对话";
    headTitle.textContent = text;
    headTitle.title = S.session?.cwd ? `${text} · ${S.session.cwd}` : text;
  }

  // Chips cut off at the right edge fade out, so the row reads as scrollable (phones scroll it sideways).
  function chipsEdge() {
    const max = chips.scrollWidth - chips.clientWidth;
    chips.classList.toggle("fade-end", max > 2 && chips.scrollLeft < max - 2);
  }
  window.addEventListener("resize", () => { if (root.isConnected) chipsEdge(); });

  function renderCtxLine() {
    const c = S.context;
    const deviceBanner = S.deviceError ? el("div", { class: "chat-ctx bad" }, icon("circle-alert", { size: 14 }),
      el("span", { class: "grow" }, S.device === undefined ? S.deviceError : `${deviceName()} 暂时用不了 Agent 对话：${S.deviceError}`),
      el("button", { class: "btn btn-sm", type: "button", onclick: () => (S.devices.length ? selectDevice(S.device) : init()) }, "重试")) : null;
    // gateway mode: one line saying where the CLI runs and whose folder it works on (and what is in the way)
    const problem = contextProblem();
    const mcpNote = nexusMcpNote(agentInfo());
    const cfgChip = () => chips.querySelector(".chat-chip-setup");
    const gateway = gatewayCtx() ? el("div", { class: `chat-ctx ${problem ? "warn" : ""}` }, icon(problem ? "triangle-alert" : "network", { size: 14 }),
      el("span", { class: "grow chat-ctx-text", title: `${deviceName()} · ${independent() ? "独立组网" : "经网关"} · ${targetName(c.device)} 上的 ${c.workdir}` },
        // phones: the run device part is dropped and the target's name is cut short, so the folder always shows
        el("span", { class: "chat-ctx-run" }, peerModel() ? "模型请求由 " : "CLI 在 ", el("strong", {}, deviceName()), " 发起，"),
        independent() ? "独立组网目录：" : "经网关操作 ",
        el("strong", { class: "chat-ctx-target" }, targetName(c.device)), " 的 ", el("code", {}, shortPath(c.workdir)),
        problem ? `（${problem}）` : ""),
      mcpNote ? el("span", { class: "chat-ctx-warn", title: mcpNote.title }, icon("triangle-alert", { size: 13 }), mcpNote.text) : null,
      el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => cfgChip()?.click() }, "更改"),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", disabled: peerModel() && Boolean(S.rid || S.session), "aria-label": independent() ? "清除所选工作目录" : `改回 ${deviceName()} 上的目录`,
        title: independent() ? "清除所选工作目录" : `改回 ${deviceName()} 上的目录`,
        onclick: () => { S.context = directContext(); persist(); renderBar(); renderComposer(); renderWelcome(); } }, icon("x", { size: 14 }))) : null;
    const p = S.project;
    const project = p?.id ? el("div", { class: "chat-ctx chat-ctx-proj" }, xicon("folders", { size: 14 }),
      el("span", { class: "grow chat-ctx-text" }, "项目 ", el("a", { class: "chat-proj-link", href: `#/projects/${encodeURIComponent(p.id)}` }, p.name || "项目"),
        p.member_name ? ` · @${p.member_name}` : ""),
      el("span", { class: "chat-ctx-note" }, "权限由项目设置")) : null;
    mount(ctxLine, deviceBanner, gateway, project);
    ctxLine.hidden = !deviceBanner && !gateway && !project;
  }

  function deviceMenu(anchor) {
    if (Date.now() - devicesAt > 10000) refreshDevices();
    menu(anchor, [
      { heading: "CLI 在哪台设备上运行" },
      ...S.devices.map((d) => ({
        label: d.self ? `本机${d.name && d.name !== "本机" ? `（${d.name}）` : ""}` : d.name || d.id,
        checked: d.id === S.device, disabled: d.online === false,
        hint: d.hint || (d.online === false ? "离线" : d.self ? "不经网关" : ""),
        onClick: () => { if (d.id !== S.device) selectDevice(d.id); },
      })),
      ...(S.devicesNote ? ["sep", { heading: S.devicesNote }] : []),
    ], { label: "运行设备" });
  }

  // A project member's session runs with the project's permission (docs/projects.md §8.3): the chip says which and is
  // locked; the device never gets full trust from the project unless it allows remote full trust (shown, not changed)
  function projectPermission(info = agentInfo()) {
    return projectPermissionChip(S.runPermission, { gateOff: S.policy?.full === false, modeLabel: (mode) => permLabel(mode, info) });
  }
  function projectPermissionMenu(anchor) {
    const p = S.project;
    menu(anchor, [
      { heading: `这个会话是项目「${p.name || "项目"}」的成员${p.member_name ? ` @${p.member_name}` : ""}` },
      { label: "由项目设置", desc: "在项目的 设置 里修改权限", onClick: () => { location.hash = `#/projects/${encodeURIComponent(p.id)}?tab=settings`; } },
    ], { label: "权限" });
  }

  function permissionMenu(anchor) {
    const info = agentInfo();
    const name = kindShort(S.kind, info);
    menu(anchor, PERMISSIONS.map(([key, label, desc]) => {
      const supported = permModes(info).includes(key);
      const blocked = key === "full" && supported && !fullAllowed();
      const relabel = key === "ask" && noApprovals(info);
      return {
        label: relabel ? NO_APPROVAL_ASK[0] : label,
        desc: relabel ? `${name} ${NO_APPROVAL_ASK[1]}` : desc,
        checked: S.permission === key, danger: key === "full",
        disabled: !supported || blocked,
        hint: !supported ? `${name} 不支持` : blocked ? (S.policy?.full_reason || "这台设备不允许") : "",
        onClick: () => { if (key === "full" && S.permission !== "full") confirmFull(); else { choosePermission(key); persist(); renderBar(); renderComposer(); } },
      };
    }).concat(S.permissionCapped ? ["sep", { heading: gateNote() }] : [], S.rid ? ["sep", { heading: permSwitchHint(info) }] : []), { label: "权限" });
  }
  // the owner's own pick on the chip (§5): this conversation's from now on, and the window's default for a new chat
  // (never full); it becomes the session's choice once sent
  function choosePermission(key) {
    S.permission = S.chosenPermission = key;
    S.permissionCapped = null;
    if (key !== "full") S.ownPermission = key;
  }
  // an open run switches its mode with the next message (§5); a CLI that keeps one process restarts, resuming the
  // session -- an ACP agent only when it can continue one (else the device refuses the switch: a new chat takes it)
  function permSwitchHint(info = agentInfo()) {
    if (info?.adapter === "acp") return `切换后从下一条消息起生效（${kindShort(S.kind, info)} 会重新启动并续接这个会话；不支持续接会话的代理不能切换，新开对话时生效）`;
    const restarts = info?.adapter === "claude-stream" || (!info?.adapter && S.kind === "claude");
    return restarts ? `切换后从下一条消息起生效（${kindShort(S.kind, info)} 会重新启动并续接这个会话）` : "切换后从下一条消息起生效";
  }

  function confirmFull() {
    const check = el("input", { type: "checkbox" });
    const body = el("div", { class: "stack" },
      el("p", { class: "muted" }, `${kindLabel(S.kind)} 将不再请求批准，可以在 ${deviceName()} 上以执行账户的权限运行任何命令、修改或删除任何文件。`),
      el("p", { class: "muted" }, "只在你信任这次任务、并且目录有备份时使用。这个选择会记在这个会话上：刷新页面、换窗口或设备、重新打开会话都保持完全信任；新对话不会沿用。"),
      el("label", { class: "check chat-full-check" }, check, "我了解风险，允许完全信任"));
    const dialog = modal({
      title: "使用完全信任模式？", size: "sm", body,
      actions: [
        { label: "取消" },
        { label: "完全信任", variant: "danger solid", onClick: () => {
          if (!check.checked) { toast("先勾选“我了解风险”", { type: "warn" }); return false; }
          choosePermission("full"); persist(); renderBar(); renderComposer();
          return true;
        } },
      ],
    });
    return dialog;
  }

  // --- Agent picker: each CLI with status and its action (安装 / 安装中 / 在终端登录)
  function agentMenu(anchor, { cliOnly = false } = {}) {
    const list = el("div", { class: "chat-agents", role: "listbox", "aria-label": "选择 Agent" });
    const fill = () => {
      const agents = S.agents.length ? S.agents : KIND_ORDER.map((kind) => ({ kind, installed: false }));
      const cli = agents.filter((a) => !isApiKind(a.kind));
      const models = cliOnly ? [] : agents.filter((a) => isApiKind(a.kind));
      mount(list, el("div", { class: "chat-menu-heading" }, `${deviceName()} 上的 CLI`),
        cli.map((info) => agentRow(info, () => pop.close())),
        models.length ? [el("div", { class: "menu-sep" }), el("div", { class: "chat-menu-heading" }, "API 模型"),
          models.map((info) => agentRow(info, () => pop.close()))] : null,
        el("div", { class: "menu-sep" }),
        el("button", { class: "menu-item", type: "button", onclick: () => { refreshAgents().then(() => openPop?.panel === pop.panel && fill()); } }, icon("refresh-cw", { size: 14 }), "重新检测"));
    };
    const pop = popover(anchor, list, { label: "选择 Agent", cls: "chat-agent-pop" });
    fill();
    pop.reposition();
    agentMenu.refill = () => { if (pop.panel.isConnected) fill(); };
  }

  function agentRow(info, close) {
    const status = installStatus(info);
    const selected = info.kind === S.kind;
    let action = null;
    if (status.state === "missing") {
      action = el("button", { class: "btn btn-sm", type: "button", onclick: (event) => { event.stopPropagation(); startInstall(info.kind); } }, icon("download", { size: 13 }), "安装");
    } else if (status.state === "installing") {
      const barNode = progressBar(status.progress);
      action = el("span", { class: "chat-agent-progress" }, barNode, el("span", { class: "xs faint" }, `${status.progress}%`));
    } else if (status.state === "login" && isApiKind(info.kind) && !info.peer_model) {
      action = el("button", { class: "btn btn-sm", type: "button", onclick: (event) => { event.stopPropagation(); close(); apiSettings(); } }, icon("key-round", { size: 13 }), "设置密钥");
    } else if (status.state === "login" && !info.peer_model) {
      action = el("button", { class: "btn btn-sm", type: "button", onclick: (event) => { event.stopPropagation(); close(); login(info.kind); } }, icon("terminal", { size: 13 }), "在终端登录");
    }
    return el("div", { class: `chat-agent-row ${selected ? "selected" : ""}` },
      el("button", { class: "chat-agent-choose", type: "button", role: "option", "aria-selected": String(selected), disabled: !!info.peer_model && (info.allowed !== true || info.ready !== true),
        onclick: () => { if (independent() && isApiKind(info.kind) && S.kind !== info.kind && (S.rid || S.session)) newChat(); S.kind = info.kind; fitPermission(); persist(); close(); renderBar(); renderWelcome(); renderComposer(); input.focus(); } },
        kindMark(info.kind, { size: "md" }),
        el("span", { class: "chat-agent-text" },
          el("span", { class: "strong" }, kindLabel(info.kind, info)),
          isApiKind(info.kind) && info.provider_label ? el("span", { class: "chat-menu-desc" }, info.provider_label) : null,
          el("span", { class: `chat-agent-state tone-${status.tone}` }, status.label, status.unsure ? el("span", { class: "faint" }, " · 登录状态未知") : null)),
        selected ? xicon("check", { size: 15, cls: "chat-agent-check" }) : null),
      action);
  }

  function installStatus(info) {
    const entry = installs.get(info.kind);
    if (entry && jobActive(entry.job)) return { state: "installing", label: `安装中 ${entry.job.progress}%`, tone: "info", progress: entry.job.progress };
    const status = agentStatus(info);
    if (info.peer_model) return info.allowed !== true ? { ...status, state: "login", tone: "warn", label: "目标未授权" } :
      info.ready !== true ? { ...status, state: "login", tone: "warn", label: "提供设备未就绪" } : status;
    if (isApiKind(info.kind)) {
      // an API model has nothing to install or sign in to: only its provider's key
      if (status.state === "login" || status.state === "missing") return { ...status, state: "login", label: "未设置密钥", tone: "warn" };
      if (status.state === "ready") return { ...status, label: "就绪", unsure: false };
    }
    return status;
  }

  /** Agent 设置 → API (§16.5), on this runner device. */
  function apiSettings() {
    if (opts.onApiSettings) { opts.onApiSettings(S.device); return; }
    // always name the device: without one the Agent page recalls its own last device (maybe another computer);
    // an empty value is 本机 there
    apiBack = true;
    location.hash = `#/agent?tab=api&device=${encodeURIComponent(S.device ?? "")}`;
  }

  async function startInstall(kind) {
    try {
      const result = await call("agent_install", { kind });
      if (!result.job_id) throw new Error("设备没有返回安装任务");
      followInstall(kind, result.job_id);
    } catch (error) {
      toast(error.message, { type: "bad", title: `无法安装 ${kindLabel(kind)}` });
    }
  }

  function followInstall(kind, jobId) {
    installs.get(kind)?.watch?.stop();
    const entry = { job: { state: "running", progress: 0, lines: [] }, watch: null };
    installs.set(kind, entry);
    const device = S.device;
    entry.watch = watchInstall(api, device, jobId, (job) => {
      if (!alive() || device !== S.device) return;
      entry.job = job;
      agentMenu.refill?.();
      renderBar(); renderWelcome(); renderComposer();
      if (!jobActive(job)) {
        installs.delete(kind);
        if (job.state === "done" || job.state === "ok") toast(`${kindLabel(kind)} 已安装好`, { title: "安装完成" });
        else toast(job.error || "安装命令没有成功", { type: "bad", title: `${kindLabel(kind)} 安装失败`, timeout: 0,
          action: { label: "查看日志", onClick: () => showLog(kind, job.lines) } });
        refreshAgents().then(() => agentMenu.refill?.());
      }
    });
    renderBar(); renderComposer();
  }

  function showLog(kind, lines) {
    drawer({ title: `${kindLabel(kind)} 安装日志`, size: "lg", body: el("pre", { class: "log" }, (lines || []).join("\n") || "（没有输出）") });
  }

  function login(kind) {
    const command = loginCommand(kind, agentInfo(kind));
    if (opts.onLogin) opts.onLogin(kind, S.device, command, agentInfo(kind));
    else copy(command, { label: `已复制登录命令，在 ${deviceName()} 的终端里运行：${command}` });
  }

  // --- directory picker: the run device's folders (recent + workspaces + browse), then every other online device of
  // the network: a folder there makes the run work on it through the gateway (§1 mode gateway), one on the run
  // device works directly.
  function useDirect(path) {
    // a session whose folder is gone: the 目录 chip is where the user picks the new folder (§19) -- the same as
    // 选择新目录续接 where the CLI can move; elsewhere the pick starts a new chat there (the session cannot continue)
    if (S.session?.cwd_missing && !S.rid) {
      if (canRelocate(S.session.kind)) S.relocateTo = path;
      else newChat();
    }
    S.workdir = path;
    S.context = directContext();
    persist(); renderBar(); renderComposer(); renderWelcome();
  }
  function useTarget(t, path) {
    S.context = { mode: "gateway", device: t.id, workdir: path, name: t.name };
    store.write({ targets: rememberTarget(usedTargets(), t.id, path, { name: t.name }) });
    persist(); renderBar(); renderComposer(); renderWelcome();
  }

  /** A device's own folder list (agent_dirs on its AgentHub), read once a minute at most while the menu opens. */
  function loadTargetDirs(t) {
    if (!t.agents || !t.online) return null;
    const have = targetDirs.get(t.id);
    if (have && (have.state === "loading" || Date.now() - have.at < 60000)) return have.state === "loading" ? have.promise : null;
    const entry = { state: "loading", at: Date.now(), value: have?.value || null };
    entry.promise = callOp(api, "agent_dirs", {}, t.call)
      .then((value) => { entry.state = "ready"; entry.value = value; }, (error) => { entry.state = "error"; entry.error = error.message; })
      .finally(() => { entry.at = Date.now(); });
    targetDirs.set(t.id, entry);
    return entry.promise;
  }
  // Listing another device's folders: its AgentHub (agent_dirs, the same roots as the run device's picker) or,
  // for a device without agents/1, the files/1 listing of the console (P2P or the gateway relay).
  const canBrowse = (t) => t.online && (t.agents || (t.files && typeof api.files === "function"));
  const filesLister = (t) => t.files && typeof api.files === "function";
  // agent_dirs failed there (an older AgentHub, agents turned off): browse with files/1 when the device has it
  const agentsListing = (t) => t.agents && !(targetDirs.get(t.id)?.state === "error" && filesLister(t));
  function targetLister(t) {
    if (agentsListing(t)) return (params) => callOp(api, "agent_dirs", params, t.call);
    return async (params) => {
      let listing = await api.files(t.id, params.path || "");
      if (!params.path && listing?.home && listing.home !== listing.path) listing = await api.files(t.id, listing.home);
      const sep = listing.sep || (String(listing.path).includes("\\") ? "\\" : "/");
      const join = (name) => (String(listing.path).endsWith(sep) ? listing.path + name : `${listing.path}${sep}${name}`);
      return { path: listing.path, parent: listing.parent || null,
        dirs: (listing.entries || []).filter((e) => e.dir && !String(e.name).startsWith(".")).map((e) => ({ name: e.name, path: join(e.name) })) };
    };
  }
  async function checkTargetPath(t, path) {
    if (agentsListing(t)) return (await callOp(api, "agent_dirs", { path }, t.call))?.path || path;
    if (t.files && typeof api.files === "function") {
      const listing = await api.files(t.id, path);
      if (listing?.error) throw new Error(listing.error);
      return listing?.path || path;
    }
    if (!/^(~|\/|[A-Za-z]:[\\/])/.test(path)) throw new Error("填写完整路径（例如 ~/projects/web 或 D:\\work）");
    return path;
  }
  function browseTarget(t) {
    browseDirs({ device: t.call, lister: targetLister(t), initial: S.context.device === t.id ? S.context.workdir : null,
      title: `选择 ${t.name} 上的目录`, where: `${t.name} 上的目录；CLI 在 ${deviceName()} 上运行，经网关操作这里。`,
      onPick: (path) => useTarget(t, path) });
  }

  function dirMenu(anchor) {
    const gateway = gatewayCtx();
    const pathInput = (placeholder, label, check, apply) => {
      const field = el("input", { class: "input chat-sm mono chat-dir-input", placeholder, "aria-label": label });
      field.addEventListener("keydown", async (event) => {
        if (event.key !== "Enter" || event.isComposing) return;
        event.preventDefault();
        const typed = field.value.trim();
        if (!typed) return;
        // check it on the device first: a typo or a folder outside the roots is said here, not after the first message
        field.disabled = true;
        try { const path = await check(typed); pop.close(); apply(path); } catch (error) {
          toast(error.message, { type: "warn", title: "不能用这个目录" });
          field.disabled = false;
          field.focus();
        }
      });
      return field;
    };
    const row = (path, name, on, pick) => el("button", { class: `menu-item chat-dir-item ${on ? "on" : ""}`, type: "button", title: path, dataset: { path }, onclick: () => { pop.close(); pick(path); } },
      xicon("folder", { size: 15 }), el("span", { class: "chat-menu-text" }, el("span", { class: "truncate" }, name || folderBase(shortPath(path)) || path),
        el("span", { class: "chat-menu-desc mono truncate" }, shortPath(path))), on ? xicon("check", { size: 14 }) : null);

    const field = pathInput("输入路径，回车使用", "工作目录路径", async (typed) => (await call("agent_dirs", { path: typed }))?.path || typed, useDirect);
    if (!gateway) field.value = S.workdir || "";
    const all = targets();
    // with other devices below, the run device's part stays short (3 recent, 3 workspaces not already among them; 浏览
    // reaches the rest), so the other devices start within the first screen
    const recent = recentDirs().slice(0, all.length ? 3 : 6);
    const workspaces = (S.dirs?.workspaces || []).map((w) => (typeof w === "string" ? { path: w } : w)).filter((w) => w?.path && !recent.includes(w.path))
      .slice(0, all.length ? 3 : Infinity);
    const online = all.filter((t) => t.online);
    const offline = all.filter((t) => !t.online);
    const remote = S.devices.find((d) => d.id === S.device)?.self === false;
    const here = (path) => !gateway && path === S.workdir;

    const sections = new Map();
    const section = (t) => {
      // head and path field are built once; only the folder list below them is redrawn when the device's folders
      // arrive, so typing in the field or a focused button is never replaced under the user
      const fieldId = `chat-dir-field-${++dirFieldSeq}`;
      const pathField = pathInput(`${t.name} 上的路径，回车使用`, `${t.name} 上的目录路径`, (typed) => checkTargetPath(t, typed), (path) => useTarget(t, path));
      const fieldBox = el("div", { class: "chat-dir-field", id: fieldId, hidden: true }, pathField);
      const toggle = el("button", { class: "btn btn-ghost btn-sm chat-dir-act", type: "button", "aria-expanded": "false", "aria-controls": fieldId, title: `输入 ${t.name} 上的路径`,
        onclick: () => {
          fieldBox.hidden = !fieldBox.hidden;
          toggle.setAttribute("aria-expanded", String(!fieldBox.hidden));
          if (!fieldBox.hidden) pathField.focus();
          pop.reposition();
        } }, "输入路径…");
      const list = el("div", { class: "chat-dir-list" });
      const box = el("div", { class: "chat-dir-dev", role: "group", "aria-label": t.name, dataset: { device: t.id } },
        el("div", { class: "chat-dir-dev-head" },
          icon(t.self ? "laptop" : "monitor", { size: 14 }),
          el("span", { class: "chat-dir-dev-name truncate", title: t.name }, t.name),
          toggle,
          canBrowse(t) ? el("button", { class: "btn btn-ghost btn-sm chat-dir-act", type: "button", title: `浏览 ${t.name} 上的目录`,
            onclick: () => { pop.close(); browseTarget(t); } }, "浏览…") : null),
        fieldBox, list);
      const paint = () => {
        const entry = targetDirs.get(t.id);
        const folders = targetFolders(t, { used: usedTargets(), dirs: entry?.value });
        const on = (path) => gateway && S.context.device === t.id && S.context.workdir === path;
        const focused = list.contains(document.activeElement) ? document.activeElement.dataset.path : undefined;
        const failed = entry?.state === "error" ? el("p", { class: "chat-dirs-empty chat-dir-error", role: "status" }, icon("triangle-alert", { size: 12 }),
          ` 读不到这台设备的目录：${entry.error || "未知错误"}`) : null;
        mount(list,
          folders.map((f) => row(f.path, f.name, on(f.path), () => useTarget(t, f.path))),
          failed,
          !folders.length ? el("p", { class: "chat-dirs-empty" }, entry?.state === "loading" ? "读取中…"
            : canBrowse(t) ? (failed ? "可以浏览或输入路径" : "还没有用过的目录：浏览或输入路径") : "这台设备不能浏览：输入它上面的完整路径") : null);
        // a keyboard user on a folder row keeps their place (the same folder, else the first one) across the redraw
        if (focused !== undefined) (Array.from(list.querySelectorAll(".chat-dir-item")).find((b) => b.dataset.path === focused) || list.querySelector(".chat-dir-item") || toggle).focus();
      };
      paint();
      sections.set(t.id, paint);
      return box;
    };

    const content = el("div", { class: "chat-dirs" },
      all.length || S.devicesNote ? el("div", { class: "chat-dir-dev-head runner" }, icon(remote ? "monitor" : "laptop", { size: 14 }),
        el("span", { class: "chat-dir-dev-name truncate", title: deviceName() }, deviceName()), el("span", { class: "chat-dir-tag" }, "运行设备"),
        // the other devices are further down: a jump there, with how many are online
        all.length ? el("button", { class: "btn btn-ghost btn-sm chat-dir-act chat-dir-jump", type: "button", title: "跳到其他设备的目录（经网关）",
          onclick: () => { const to = content.querySelector(".chat-dir-others"); to?.scrollIntoView({ block: "start" }); (content.querySelector(".chat-dir-dev .chat-dir-act") || to)?.focus?.(); } },
          icon("network", { size: 12 }), ` 其他设备 ${online.length}`, icon("chevron-down", { size: 12 })) : null) : null,
      el("div", { class: "chat-dir-field" }, field),
      recent.length ? [el("div", { class: "chat-menu-heading" }, "最近使用"), recent.map((p) => row(p, "", here(p), useDirect))] : null,
      workspaces.length ? [el("div", { class: "chat-menu-heading" }, "已登记的工作区"), workspaces.map((w) => row(w.path, w.name, here(w.path), useDirect))] : null,
      !recent.length && !workspaces.length ? el("p", { class: "chat-dirs-empty" }, "还没有最近使用的目录，点“浏览”挑一个。") : null,
      el("button", { class: "menu-item", type: "button", onclick: () => { pop.close(); browseDirs(); } }, icon("folder-open", { size: 15 }), "浏览其他目录…"),
      all.length ? [
        el("div", { class: "menu-sep" }),
        el("div", { class: "chat-menu-heading chat-dir-others" }, icon("network", { size: 12 }), "其他设备 · 经网关"),
        online.map(section),
        !online.length ? el("p", { class: "chat-dirs-empty" }, "网关上没有其他在线设备。") : null,
        offline.length ? el("p", { class: "chat-dirs-empty chat-dir-offline" },
          `不可用：${offline.map((t) => `${t.name}（${t.hint || "离线"}）`).join("、")}`) : null,
      ] : null,
      S.devicesNote ? [el("div", { class: "menu-sep" }), el("p", { class: "chat-dirs-empty" }, icon("network", { size: 12 }), ` ${S.devicesNote}：现在只能用${deviceName()}上的目录。`)] : null);
    const pop = popover(anchor, content, { label: "工作目录", cls: "chat-dir-pop" });
    for (const t of online) {
      const loading = loadTargetDirs(t);
      if (loading) { sections.get(t.id)?.(); loading.then(() => { if (pop.panel.isConnected) { sections.get(t.id)?.(); pop.reposition(); } }); }
    }
  }

  function browseDirs({ initial = S.workdir, onPick = null, title = "选择工作目录", device = S.device, lister = null, where = "" } = {}) {
    let current = null;
    const dirsCall = lister || ((params) => callOp(api, "agent_dirs", params, device));
    const crumbs = el("div", { class: "chat-browse-path mono" });
    const list = el("div", { class: "chat-browse-list", role: "list" });
    const usePick = onPick || useDirect;
    async function go(path) {
      mount(list, el("div", { class: "chat-browse-loading" }, el("span", { class: "spinner" }), "读取中…"));
      let result;
      try { result = await dirsCall(path ? { path } : {}); } catch (error) {
        mount(list, el("div", { class: "chat-browse-loading" }, icon("circle-alert", { size: 16 }), error.message));
        return;
      }
      current = result.path || path || null;
      const dirs = (result.dirs || []).map((d) => (typeof d === "string" ? { name: d.split(/[\\/]/).pop(), path: d } : d));
      const roots = (result.roots || []).map((d) => (typeof d === "string" ? { name: d, path: d } : d));
      if (!where && roots.some((r) => r.kind === "drive")) { const p = dialog.root.querySelector(".titles p"); if (p) p.textContent = describe(true); }
      mount(crumbs, current ? shortPath(current) : "选择一个起点");
      const items = [];
      if (current && result.parent) items.push(el("button", { class: "chat-browse-item up", type: "button", onclick: () => go(result.parent) }, xicon("corner-left-up", { size: 15 }), "上一级"));
      if (!current) items.push(...roots.map((r) => el("button", { class: "chat-browse-item", type: "button", onclick: () => go(r.path) }, icon(r.kind === "drive" ? "hard-drive" : r.kind === "home" ? "user" : "folder-open", { size: 15 }), el("span", { class: "truncate" }, r.name || r.path), el("span", { class: "faint xs mono truncate" }, shortPath(r.path)))));
      // at the start the device sends the roots twice (as roots and as dirs): list them once
      if (current) items.push(...dirs.map((d) => el("button", { class: "chat-browse-item", type: "button", ondblclick: () => { usePick(d.path); dialog.close(); }, onclick: () => go(d.path) },
        xicon("folder", { size: 15 }), el("span", { class: "truncate" }, d.name), icon("chevron-right", { size: 14, cls: "faint" }))));
      if (current && !dirs.length) items.push(el("p", { class: "chat-browse-loading" }, "这里没有子目录"));
      mount(list, items);
      useBtn.disabled = !current;
    }
    const useBtn = el("button", { class: "btn btn-primary", type: "button", disabled: true, onclick: () => { if (current) { usePick(current); dialog.close(); } } }, "使用此目录");
    // the sentence names the drives only when the device offers them (a Windows device sends roots of kind "drive")
    const describe = (drives) => `${deviceName(device)} 上的目录；可选执行账户的主目录、已登记的工作区${drives ? "和各磁盘里的目录" : ""}。`;
    const dialog = drawer({ title, description: where || describe(false), body: el("div", { class: "chat-browse" }, crumbs, list),
      footLeft: el("button", { class: "btn btn-ghost", type: "button", onclick: () => go(null) }, icon("hard-drive", { size: 15 }), "起点"),
      actions: [] });
    dialog.root.querySelector(".drawer-foot")?.append(el("button", { class: "btn", type: "button", onclick: () => dialog.close() }, "取消"), useBtn);
    if (!dialog.root.querySelector(".drawer-foot")) dialog.root.append(el("div", { class: "drawer-foot" }, el("button", { class: "btn", type: "button", onclick: () => dialog.close() }, "取消"), useBtn));
    go(initial || null);
  }

  // --- ⋯ menu: presets, temp dirs (the work context is the 目录 chip's: a folder on another device = gateway mode)
  function moreMenu(anchor) {
    menu(anchor, [
      { label: "新对话", icon: "square-pen", onClick: () => newChat() },
      "sep",
      { heading: "显示" },
      { label: "显示图片", toggle: true, checked: view.showImages, desc: "工具结果、文件和消息里的图片", onClick: () => setView({ showImages: !view.showImages }) },
      { label: "富文本显示", toggle: true, checked: view.richText, desc: "关闭后消息按原文显示", onClick: () => setView({ richText: !view.richText }) },
    ], { align: "end", label: "更多设置" });
  }
  /** Changes a view setting and re-renders the blocks on screen (others are built with it when they come back). */
  function setView(patch) {
    view = { ...view, ...patch };
    store.write(patch);
    rerenderStream();
  }

  function editPrompts() {
    if (opts.onEditPrompts) { opts.onEditPrompts(S.device); return; }
    const body = el("div", { class: "chat-prompts-host" });
    drawer({ title: "提示词片段", description: `${deviceName()} · 运行时按顺序拼接，$变量 会被替换`, size: "chat-drawer-xl", body,
      onClose: async () => { try { S.presets = listOf(await call("agent_prompts", {}), "presets"); } catch { /* keep */ } } });
    mountPromptEditor(body, deviceApi(), { kind: S.kind, mode: S.context.mode, preset: S.preset });
  }

  function tmpDrawer() {
    const body = el("div");
    let manager;
    drawer({ title: "临时目录", description: `${deviceName()} 上每次对话的 $tmpdir`, body, onClose: () => manager?.destroy() });
    manager = mountTmpManager(body, api, { device: S.device });
  }

  // ============================================================ rendering: welcome + composer

  function renderWelcome() {
    const empty = !S.session && !S.rid && !stream.childElementCount;
    welcome.hidden = !empty;
    stream.hidden = empty;
    if (!empty) { mount(welcome); return; }
    if (S.loading) {
      mount(welcome, el("div", { class: "chat-welcome" }, el("div", { class: "skeleton title" }), el("div", { class: "skeleton w-60" })));
      return;
    }
    root.classList.toggle("empty", S.device === undefined);
    if (S.device === undefined) {
      // No device can run the chat (cloud console: none joined, all offline or too old). A compact card with
      // the next step, so it does not push the onboarding below the fold.
      const unusable = S.devices.filter((d) => d.hint && d.hint !== "离线" && d.hint !== "已吊销");
      const offline = S.devices.filter((d) => d.online === false && d.hint === "离线");
      const detail = !S.devices.length
        ? "Agent 对话运行在你的电脑上：安装客户端、用邀请码加入网关后，就能在这里用它上面的 Claude Code、Codex 等 CLI。"
        : [offline.length ? `${offline.length} 台设备离线` : "", unusable.length ? `${unusable.length} 台设备的客户端需要更新（或没有开放远程 Agent）` : ""]
          .filter(Boolean).join("，") + "。设备在线并且客户端支持后，就能在这里和它上面的 CLI 对话。";
      mount(welcome, el("div", { class: "chat-welcome chat-empty" },
        el("div", { class: "chat-welcome-head" }, el("h2", {}, S.devices.length ? "现在没有能对话的设备" : "还没有设备"), el("p", {}, detail)),
        el("div", { class: "chat-empty-actions" },
          S.devices.length ? el("button", { class: "btn btn-sm", type: "button", onclick: () => init() }, icon("refresh-cw", { size: 14 }), "重新检查") : null,
          unusable.length ? el("a", { class: "btn btn-sm", href: opts.downloadHref || "#/downloads" }, icon("download", { size: 14 }), "更新客户端") : null,
          !S.devices.length ? el("a", { class: "btn btn-sm", href: opts.downloadHref || "#/downloads" }, icon("download", { size: 14 }), "下载客户端") : null,
          el("a", { class: "btn btn-sm btn-primary", href: opts.inviteHref || "#/devices?invite=1" }, icon("ticket", { size: 14 }), "邀请新设备"))));
      return;
    }
    const agents = S.agents.length ? S.agents : [];
    const info = agentInfo();
    mount(welcome, el("div", { class: "chat-welcome" },
      el("div", { class: "chat-welcome-head" },
        el("h2", {}, "开始一个新对话"),
        el("p", {}, S.kind
          ? ["在 ", el("strong", {}, deviceName()), " 上用 ", el("strong", {}, kindLabel(S.kind, info)),
            gatewayCtx() ? [String(S.device || "").startsWith("peer.") ? "，经独立组网在 " : "，经网关在 ", el("strong", {}, targetName(S.context.device)), " 的 ", el("code", {}, shortPath(S.context.workdir)), " 里工作。"]
              : S.workdir ? ["，在 ", el("code", {}, shortPath(S.workdir)), " 里工作。"] : "。没选目录时在本会话自己的文件夹里工作。"]
          : "先选一个 Agent。")),
      agents.length ? el("div", { class: "chat-welcome-agents", role: "radiogroup", "aria-label": "Agent" }, agents.map((a) => {
        const st = installStatus(a);
        const on = a.kind === S.kind;
        return el("button", { class: `chat-welcome-agent ${on ? "on" : ""}`, type: "button", role: "radio", "aria-checked": String(on),
          onclick: () => { S.kind = a.kind; fitPermission(); persist(); renderBar(); renderWelcome(); renderComposer(); } },
          kindMark(a.kind, { size: "md" }),
          el("span", { class: "chat-agent-text" }, el("span", { class: "strong" }, kindShort(a.kind, a)), el("span", { class: `chat-agent-state tone-${st.tone}` }, st.label)),
          st.state === "installing" ? progressBar(st.progress) : null);
      })) : null,
      el("div", { class: "chat-examples" }, EXAMPLES.map(([title, text]) => el("button", { class: "chat-example", type: "button",
        onclick: () => { input.value = text; autoGrow(); input.focus(); } }, el("span", { class: "chat-example-title" }, title), el("span", { class: "chat-example-text" }, text)))),
      el("p", { class: "chat-welcome-foot" }, "会话列表默认显示全部已登记设备的 Agent-Nexus 会话，也可按来源或设备筛选。")));
  }

  /** A session whose folder is gone, continued in another folder (§19): Codex and Claude Code keep the same session
   *  there (Claude's transcript is copied into the new folder's project directory, the original stays as it was). */
  function pickRelocation() {
    const s = S.session;
    if (!s) return;
    browseDirs({
      title: "选择续接用的目录", initial: S.relocateTo || null,
      where: `会话原来的目录 ${shortPath(s.cwd)} 在 ${deviceName()} 上已不存在。选一个目录，${kindShort(s.kind, agentInfo(s.kind))} 会在那里接着这个会话聊（同一个会话，原记录保持不变）。`,
      onPick: (path) => {
        if (S.session !== s) return;
        S.relocateTo = path;
        S.workdir = path;
        if (gatewayCtx()) { /* the CLI's own folder on the run device moves; the gateway target stays */ } else S.context = directContext();
        persist(); renderBar(); renderComposer(); renderWelcome();
        input.focus();
      },
    });
  }

  let readingSession = -1;
  function blockedReason() {
    if (readingSession === S.gen) return { text: "正在读取会话和原工作目录…", action: null };
    if (S.session?.resumeBindingUnavailable) return { text: "无法确认此会话的原工作目录，不会在其他目录续接",
      action: { label: "新开对话", icon: "square-pen", onClick: newChat } };
    if (peerModel()) {
      const d = S.devices.find(d => d.id === S.device);
      if (!d || d.online === false) return { text: "所选模型设备离线或权限已撤销；不会自动换设备", action: null };
      const model = (d.models || []).find(m => m.kind === S.kind);
      if (!S.loading && (!model || !model.allowed || !model.ready)) return { text: model?.allowed
        ? "所选设备的模型尚未就绪，请在该设备检查配置" : "所选设备尚未授予此模型的调用权限", action: null };
    }
    if (S.deviceError) return { text: S.device === undefined ? "没有可用的设备" : `${deviceName()} 暂时不可用`, action: null };
    if (S.loading) return { text: "正在连接设备…", action: null };
    if (!S.kind) return { text: "这台设备上还没有可用的 Agent", action: null };
    const info = agentInfo();
    const status = installStatus(info || { kind: S.kind });
    const reason = notReadyReason(info ? { ...info, install: installs.get(S.kind)?.job || info.install } : { kind: S.kind });
    if (status.state === "missing") return { text: reason, action: { label: "安装", icon: "download", onClick: () => startInstall(S.kind) } };
    if (status.state === "installing") return { text: reason, action: null };
    if (status.state === "login" && isApiKind(S.kind)) return { text: `${kindLabel(S.kind, info)} 的服务商还没有设置密钥`, action: { label: "设置密钥", icon: "key-round", onClick: () => apiSettings() } };
    if (status.state === "login") return { text: reason, action: { label: "在终端登录", icon: "terminal", onClick: () => login(S.kind) } };
    if (reason) return { text: reason, action: null };
    if (S.session?.cwd_missing && !S.rid && !S.relocateTo) {
      const fresh = { label: "在其他目录新开对话", icon: "folder-open", onClick: () => { newChat(); browseDirs(); } };
      if (canRelocate(S.session.kind)) {
        return { text: `这个会话原来的目录 ${shortPath(S.session.cwd)} 已不存在`, action: { label: "选择新目录续接", icon: "folder-open", onClick: () => pickRelocation() }, alt: { ...fresh, icon: "square-pen" } };
      }
      return { text: `这个会话的目录已不存在；${kindShort(S.session.kind, agentInfo(S.session.kind))} 的会话和原目录绑定，只能查看记录`, action: fresh };
    }
    const problem = contextProblem();
    if (problem) return { text: problem, action: { label: `改用${deviceName()}上的目录`, icon: "folder-open", onClick: () => { S.context = directContext(); persist(); renderBar(); renderComposer(); renderWelcome(); } } };
    return null;   // no folder is fine: the CLI then works in the session's own folder
  }

  function renderComposer() {
    slashScope();
    const blocked = blockedReason();
    const running = ["starting", "running"].includes(S.runState);
    const name = S.kind ? kindShort(S.kind, agentInfo()) : "Agent";
    input.disabled = !!blocked && !S.rid;
    // the key hint only where there is a keyboard (phones have no Shift); the title keeps it everywhere
    const keys = window.matchMedia?.("(pointer: fine)").matches ? "（Enter 发送，Shift+Enter 换行）" : "";
    input.placeholder = running ? `${name} 正在工作，写下的消息会加入队列…` : `给 ${name} 发消息${keys}`;
    input.title = running ? "Enter 加入队列 · Shift+Enter 换行" : "Enter 发送 · Shift+Enter 换行";
    const atts = liveAtts();
    attachBtn.hidden = !canAttach();
    attachBtn.disabled = !!blocked && !S.rid;
    // one button (§21): 停止 while a turn runs and nothing is written, 加入队列 once something is, else 发送
    const written = !!input.value.trim() || atts.length > 0;
    const mode = running ? (written ? "queue" : "stop") : "send";
    const label = { send: "发送", stop: "停止", queue: "加入队列" }[mode];
    sendBtn.dataset.mode = mode;
    sendBtn.classList.toggle("btn-primary", mode !== "stop");
    sendBtn.setAttribute("aria-label", label);
    sendBtn.disabled = mode === "stop" ? stopping : (!!blocked && !S.rid) || !written || atts.some((item) => item.state !== "ok");
    sendBtn.title = mode === "stop" ? "停止这一轮" : atts.some((item) => item.state === "up") ? "附件还在上传"
      : mode === "queue" ? "加入队列（Enter）：这一轮结束后发送" : "发送（Enter）";
    composer.classList.toggle("blocked", !!blocked && !S.rid);
    renderTitle();
    // One small line above the input, only for state that matters now (the permission shows in its chip).
    if (blocked && !S.rid) {
      mount(composerNote, el("span", { class: "chat-note-warn" }, icon("info", { size: 14 }), blocked.text),
        blocked.action ? el("button", { class: "btn btn-sm", type: "button", onclick: blocked.action.onClick }, xicon(blocked.action.icon, { size: 13 }), blocked.action.label) : null,
        blocked.alt ? el("button", { class: "btn btn-sm btn-ghost", type: "button", onclick: blocked.alt.onClick }, xicon(blocked.alt.icon, { size: 13 }), blocked.alt.label) : null);
    } else {
      mount(composerNote,
        S.session && !S.rid && S.relocateTo ? el("span", { class: "chat-note-resume" }, `将在 ${shortPath(S.relocateTo)} 续接这个会话（原目录已不存在，原记录保持不变）`,
          el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => pickRelocation() }, "换一个")) : null,
        S.session && !S.rid && !S.relocateTo ? el("span", { class: "chat-note-resume" }, canResume(S.session.kind)
          ? "将续接这个会话" : `${kindShort(S.session.kind, agentInfo(S.session.kind))} 不支持续接，发消息会开一个新对话`) : null,
        gatewayCtx() && nexusMcpNote(agentInfo())
          ? el("span", { class: "chat-note-warn", title: nexusMcpNote(agentInfo()).title },
            icon("triangle-alert", { size: 13 }), `${name} 无法使用 Agent Nexus MCP：${nexusMcpNote(agentInfo()).down}`) : null);
    }
    composerNote.hidden = !composerNote.childElementCount;
    syncTop();
  }
  /** The row above the box takes no room while it has nothing to show. */
  function syncTop() { composerTop.classList.toggle("empty", !Array.from(composerTop.children).some((node) => !node.hidden)); }

  // ============================================================ the event stream

  const blocks = new Map();     // key -> {node, ev}
  let lastBlock = null;         // {type, role, key, ev, node}
  const pendingUser = [];
  const notices = new Set();    // §16.6: one line per notice text per session
  let lastEffortLine = null;    // the 思考强度 an "effort" line last named
  let lastModelLine = null;     // the model a "模型：X" line last named (said once per change)
  let turnUsage = null;         // the last live usage event's `turn`, for the "完成 · 输入 … 输出 …" line
  let apiBack = false;          // left for Agent 设置 → API (设置密钥)
  // Windowing: at most DOM_KEEP blocks stay in the document; older ones are detached into `older` (newest last)
  // and come back 200 at a time through the "显示更早的内容" button. Past OLDER_KEEP they are dropped for good.
  // While the user reads above (not stuck to the bottom, or after "显示更早"), at most DOM_HARD blocks: past it the
  // blocks well above the view are detached, and when none are, new blocks wait in `newer` (entries, no DOM) behind
  // the "有 N 条新内容" button until the user is back at the bottom -- the document never grows without bound.
  const DOM_KEEP = 240, DOM_SLACK = 60, OLDER_KEEP = 4000, PAGE = 200, DOM_HARD = DOM_KEEP + PAGE * 2;
  const older = [];             // detached entries ({node, key?}), oldest first (by entry.n)
  const newer = [];             // live entries not built yet while the user reads above, oldest first
  let entrySeq = 0;             // entry.n: the order blocks belong in (a block kept in place sorts back by it)
  let droppedOlder = 0;
  const entryOf = new WeakMap(); // node -> entry (keyed updates of a detached block replace entry.node)
  let waitingCount = 0;         // pending approvals + open asks (setWorking no longer scans every block)
  const earlier = el("button", { class: "btn btn-ghost btn-sm chat-earlier", type: "button", hidden: true, onclick: () => showEarlier() });

  // ------------------------------------------------ §17: paths and images named in messages
  // A path becomes a link only once the device where it lives says it is a file (agent_file_stat). Lookups are
  // batched (one call per device and folder, at most 200 paths) for what is on or near the screen, and cached.
  const STAT_CACHE_MAX = 2000, STAT_BATCH = 200;
  const IMAGE_MAX = 10 * 1024 * 1024, IMAGE_CACHE_MAX = 64 * 1024 * 1024, DOWNLOAD_MAX = 256 * 1024 * 1024;
  const CHUNK = 768 * 1024;                 // a read's length (under the ops' 1 MiB, a multiple of 3)
  const statCache = new Map();              // device \0 folder \0 raw -> the stat (Map order = LRU)
  const legacyFiles = new Set();            // devices without agent_file_stat (an older AgentHub): files/1 fallback
  const imageCache = new Map();             // device \0 path \0 mtime -> {url, size}
  let imageBytes = 0, scanTimer = null;
  const pathRef = new WeakMap();            // span -> {raw, line, target, image?, alt?}
  const devKey = (d) => (d === null || d === undefined ? "" : String(d));
  const statKey = (target, raw) => `${devKey(target.device)}\u0000${target.base || ""}\u0000${raw}`;
  const fileCall = (device, op, params) => callOp(api, op, params, device ?? null);

  /** Which device and folder a path in a message is resolved against (the folder the message was shown with). */
  function fileTarget() {
    // gateway mode: the context device's folder first; the run device's own files (its tmp area) next
    if (gatewayCtx()) return { device: S.context.device, base: S.context.workdir, alt: { device: S.device, base: null } };
    return { device: S.device, base: (S.rid ? S.workdir : S.session?.cwd || S.workdir) || null };
  }
  function mdCtx() {
    const target = fileTarget();
    return { externalImages: !!api.externalImages, hideImages: !view.showImages, file: (n, kids) => fileSpan(n, kids, target), image: (n) => imageSpan(n, target) };
  }
  function cacheStat(key, res) {
    statCache.delete(key);
    statCache.set(key, res);
    if (statCache.size > STAT_CACHE_MAX) statCache.delete(statCache.keys().next().value);
  }
  function fileSpan(n, kids, target, cls = "") {
    // a UNC / //host path is never looked up (an automatic stat would make Windows connect to that host over SMB)
    if (isNetworkPath(n.path)) return el("span", { class: `${n.code ? "mono" : ""}${cls ? ` ${cls}` : ""}`.trim(), title: n.path }, kids || n.text || n.path);
    const span = el("span", { class: `chat-path${n.code ? " mono" : ""}${cls ? ` ${cls}` : ""}`, title: n.path }, kids || n.text || n.path);
    pathRef.set(span, { raw: n.path, line: n.line || null, target });
    const hit = statCache.get(statKey(target, n.path));
    if (hit) linkPath(span, hit); else wantScan();
    return span;
  }
  function imageSpan(n, target) {
    if (isNetworkPath(n.path)) return el("span", { class: "chat-img-wrap", title: n.path }, icon("image", { size: 14 }), el("span", { class: "truncate" }, n.alt || n.path));
    const box = el("span", { class: "chat-img-wrap", title: n.path }, icon("image", { size: 14 }), el("span", { class: "truncate" }, n.alt || n.path));
    pathRef.set(box, { raw: n.path, line: null, target, image: true, alt: n.alt || "" });
    const hit = statCache.get(statKey(target, n.path));
    if (hit) inlineImage(box, hit); else wantScan();
    return box;
  }
  function wantScan() {
    if (scanTimer) return;
    scanTimer = setTimeout(() => { scanTimer = null; scanPaths(); }, 400);
  }
  scroller.addEventListener("scroll", () => wantScan(), { passive: true });

  /** Looks up the not yet checked paths on or near the screen (never in a text that is still streaming). */
  function scanPaths() {
    if (!stream.isConnected || stream.hidden) return;
    const view = scroller.getBoundingClientRect();
    if (!view.height) return;
    const lo = view.top - view.height, hi = view.bottom + view.height;
    const groups = new Map();
    for (const node of stream.querySelectorAll(".chat-path:not([data-s]), .chat-img-wrap:not([data-s])")) {
      if (node.closest("[data-tail]")) continue;
      const ref = pathRef.get(node);
      if (!ref || isNetworkPath(ref.raw)) { node.dataset.s = "0"; continue; }
      const rect = node.getBoundingClientRect();
      if (rect.bottom < lo || rect.top > hi) continue;
      const hit = statCache.get(statKey(ref.target, ref.raw));
      if (hit) { applyStat(node, ref, hit); continue; }
      node.dataset.s = "wait";
      const gk = `${devKey(ref.target.device)}\u0000${ref.target.base || ""}`;
      if (!groups.has(gk)) groups.set(gk, { target: ref.target, raws: new Map() });
      const g = groups.get(gk);
      if (!g.raws.has(ref.raw)) g.raws.set(ref.raw, []);
      g.raws.get(ref.raw).push(node);
    }
    for (const g of groups.values()) {
      const raws = Array.from(g.raws.keys());
      for (let i = 0; i < raws.length; i += STAT_BATCH) statBatch(g.target, raws.slice(i, i + STAT_BATCH)).then((results) => {
        for (const [raw, res] of results) for (const node of g.raws.get(raw) || []) if (node.isConnected || pathRef.has(node)) applyStat(node, pathRef.get(node), res);
      });
    }
  }
  const unsupported = (error) => ["unknown_op", "gateway_too_old", "http_404", "method_not_found"].includes(error?.code) || /不支持的操作|unknown (?:op|method)/i.test(String(error?.message || ""));
  /** raw -> stat for one device and folder; a stat names the device it is read from (`device`). */
  async function statBatch(target, raws) {
    const out = new Map();
    let files = null;
    if (!legacyFiles.has(devKey(target.device))) {
      try {
        files = listOf(await fileCall(target.device, "agent_file_stat", { base: target.base, paths: raws }), "files");
      } catch (error) {
        if (unsupported(error)) legacyFiles.add(devKey(target.device));
        else { for (const raw of raws) out.set(raw, { raw, exists: false, transient: true }); return out; }
      }
    }
    if (!files) files = raws.map((raw) => legacyStat(raw, target));
    const missing = [];
    raws.forEach((raw, i) => {
      const res = { ...(files[i] || { exists: false }), raw, device: target.device };
      out.set(raw, res);
      if (!res.exists && target.alt && /^(?:\/|[A-Za-z]:[\\/]|~)/.test(raw)) missing.push(raw);
    });
    if (missing.length) {
      const alt = await statBatch({ ...target.alt, alt: null }, missing);
      for (const [raw, res] of alt) if (res.exists) out.set(raw, res);
    }
    for (const [raw, res] of out) if (!res.transient) cacheStat(statKey(target, raw), res);
    return out;
  }
  /** An older device: no existence check; absolute paths (and relative ones joined here) read through files/1. */
  function legacyStat(raw, target) {
    if (!api.fileBytes || target.device === null || target.device === undefined) return { exists: false };
    if (isNetworkPath(raw) || isNetworkPath(target.base)) return { exists: false, code: "network" };
    let path = raw;
    if (!/^(?:\/|[A-Za-z]:[\\/])/.test(raw)) {
      if (raw.startsWith("~") || !target.base) return { exists: false };
      const sep = target.base.includes("\\") && !target.base.includes("/") ? "\\" : "/";
      path = `${target.base.replace(/[\\/]+$/, "")}${sep}${raw.replace(/^\.[\\/]/, "")}`;
    }
    const ext = (path.match(/\.([A-Za-z0-9]+)$/) || [])[1]?.toLowerCase() || "";
    const kind = /^(?:png|jpe?g|gif|webp|bmp|svg|ico|avif)$/.test(ext) ? "image"
      : /^(?:md|markdown|txt|log|json|jsonl|ya?ml|toml|ini|cfg|conf|csv|tsv|xml|html?|css|scss|js|mjs|cjs|jsx|ts|tsx|vue|py|rb|go|rs|java|kt|swift|c|cc|cpp|h|hpp|cs|php|sh|bash|ps1|bat|cmd|sql|lua|diff|patch)$/.test(ext) ? "text" : "binary";
    const mime = kind === "image" ? (ext === "svg" ? "image/svg+xml" : ext === "jpg" ? "image/jpeg" : `image/${ext}`) : "application/octet-stream";
    return { exists: true, legacy: true, path, name: path.split(/[\\/]/).pop(), kind, mime, size: null };
  }
  function applyStat(node, ref, res) {
    if (!ref) return;
    if (ref.image) inlineImage(node, res); else linkPath(node, res);
  }
  function linkPath(span, res) {
    const ref = pathRef.get(span);
    span.dataset.s = res.exists && !res.dir ? "1" : "0";
    if (span.dataset.s !== "1") return;
    span.classList.add("ok");
    span.setAttribute("role", "link");
    span.tabIndex = 0;
    const verb = res.kind === "image" ? "查看图片" : res.kind === "text" ? "预览" : "下载";
    span.title = `${res.path}${res.size != null ? ` · ${bytes(res.size)}` : ""} · 点击${verb}${res.legacy ? "（未核实文件是否存在）" : ""}`;
    const open = (event) => {
      event.preventDefault();
      event.stopPropagation();   // a path in a tool's <summary> opens the file, not the details
      openFile(res, ref?.line);
    };
    span.addEventListener("click", open);
    span.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") open(event); });
  }
  function openFile(res, line) {
    if (res.kind === "image") showImage(res);
    else if (res.kind === "text") openPreview(res, line);
    else download(res);
  }

  // --- reading (agent_file_read, or files/1 on an older device)
  function b64bytes(text) {
    const bin = atob(String(text || ""));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
    return out;
  }
  async function readChunk(res, offset, length) {
    if (res.legacy) return api.fileBytes(res.device, res.path, { offset, length });
    const r = await fileCall(res.device, "agent_file_read", { path: res.path, mode: "bytes", offset, length });
    return { bytes: b64bytes(r.data), size: r.size, eof: !!r.eof };
  }
  async function readAll(res, max, onChunk = null) {
    const parts = [];
    let offset = 0, size = res.size;
    for (;;) {
      const chunk = await readChunk(res, offset, CHUNK);
      parts.push(chunk.bytes);
      offset += chunk.bytes.length;
      if (chunk.size != null) size = chunk.size;
      onChunk?.(offset, size);
      if (chunk.eof || !chunk.bytes.length) break;
      if (offset > max) throw new Error(`文件太大（超过 ${bytes(max)}）`);
    }
    return parts;
  }
  const dataUrl = (parts, mime) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error || new Error("读取失败"));
    reader.readAsDataURL(new Blob(parts, { type: mime }));
  });
  /** A device image as a data: URL (the cloud console's CSP allows data: images, not blob:), cached by bytes. */
  async function imageUrl(res) {
    const key = `${devKey(res.device)}\u0000${res.path}\u0000${res.mtime_ns || ""}`;
    const hit = imageCache.get(key);
    if (hit) return hit.url;
    if (res.size != null && res.size > IMAGE_MAX) throw new Error(`图片太大（${bytes(res.size)}）`);
    const parts = await readAll(res, IMAGE_MAX);
    const mime = /^image\/(?:png|jpeg|gif|webp|bmp|svg\+xml|x-icon|avif)$/.test(res.mime || "") ? res.mime : "image/png";
    const url = await dataUrl(parts, mime);
    imageCache.set(key, { url, size: url.length });
    imageBytes += url.length;
    for (const [k, v] of imageCache) {
      if (imageBytes <= IMAGE_CACHE_MAX || k === key) break;
      imageCache.delete(k);
      imageBytes -= v.size;
    }
    return url;
  }
  function inlineImage(box, res) {
    const ref = pathRef.get(box);
    if (!res.exists || res.dir || res.kind !== "image") {
      box.dataset.s = "0";
      box.classList.add("missing");
      box.title = `${ref?.raw || ""}：${res.exists ? "不是图片" : "找不到这个文件"}`;
      return;
    }
    box.dataset.s = "1";
    if (res.size != null && res.size > IMAGE_MAX) {
      box.replaceChildren(icon("image", { size: 14 }), el("span", { class: "truncate" }, `${ref?.alt || res.name}（${bytes(res.size)}，点击下载）`));
      box.classList.add("ok");
      box.addEventListener("click", () => download(res));
      return;
    }
    box.classList.add("loading");
    imageUrl(res).then((url) => {
      const img = el("img", { class: "chat-img", alt: ref?.alt || res.name || "", title: res.path, src: url, tabindex: "0" });
      img.addEventListener("click", () => showImage(res));
      img.addEventListener("keydown", (event) => { if (event.key === "Enter") showImage(res); });
      box.replaceChildren(img);
      box.classList.remove("loading");
      box.classList.add("shown");
    }, (error) => {
      box.classList.remove("loading");
      box.classList.add("missing");
      box.title = `${res.path}：${error.message}`;
    });
  }
  function showImage(res) {
    const body = el("div", { class: "chat-lightbox" }, el("span", { class: "spinner" }));
    modal({ title: res.name || res.path, description: res.path, size: "lg", body,
      actions: [{ label: "下载", icon: "download", onClick: () => { download(res); return false; } }, { label: "关闭" }] });
    imageUrl(res).then((url) => mount(body, el("img", { src: url, alt: res.name || "" })),
      (error) => mount(body, el("div", { class: "chat-error" }, icon("circle-alert", { size: 16 }), el("div", {}, error.message))));
  }
  async function openPreview(res, line) {
    const body = el("div", { class: "chat-preview" }, el("div", { class: "chat-history-loading" }, el("span", { class: "spinner" }), "读取中…"));
    drawer({ title: res.name || res.path, description: `${res.path}${res.size != null ? ` · ${bytes(res.size)}` : ""}`, size: "lg", body,
      actions: [
        { label: "复制路径", icon: "copy", onClick: () => { copy(res.path); return false; } },
        { label: "下载", icon: "download", onClick: () => { download(res); return false; } },
      ] });
    try {
      let text = "", first = 1, note = "";
      if (res.legacy) {
        const chunk = await readChunk(res, 0, CHUNK);
        text = new TextDecoder("utf-8").decode(chunk.bytes);
        if (!chunk.eof) note = `只显示开头 ${bytes(chunk.bytes.length)}`;
      } else {
        const r = await fileCall(res.device, "agent_file_read", { path: res.path, mode: "text", line: line || 1 });
        text = String(r.text || "");
        first = Number(r.first_line) || 1;
        const count = text ? text.split("\n").length : 0;
        if (r.truncated) note = `显示第 ${first}–${first + Math.max(0, count - 1)} 行，共 ${r.total_lines}${r.scanned_all ? "" : "+"} 行`;
        if (r.encoding && r.encoding !== "utf-8") note = `${note ? `${note} · ` : ""}编码 ${r.encoding}`;
      }
      let hl = null;
      const lines = text.split("\n").map((t, i) => {
        const row = el("div", { class: `ln${first + i === line ? " hl" : ""}` }, el("span", { class: "no", "aria-hidden": "true" }, String(first + i)), el("span", { class: "tx" }, t || " "));
        if (first + i === line) hl = row;
        return row;
      });
      mount(body, note ? el("div", { class: "faint xs chat-preview-note" }, note) : null, el("div", { class: "chat-preview-code mono", tabindex: "0" }, lines));
      if (hl) requestAnimationFrame(() => hl.scrollIntoView({ block: "center" }));
    } catch (error) {
      mount(body, el("div", { class: "chat-error" }, icon("circle-alert", { size: 16 }), el("div", {}, `读不到这个文件：${error.message}`)));
    }
  }
  /** Saves a file: an attachment URL where the console has one for an older device, else the bytes as an
   *  application/octet-stream Blob through <a download> (never opened: a blob: page would run as this origin). */
  async function download(res) {
    const name = res.name || String(res.path).split(/[\\/]/).pop() || "download";
    const direct = res.legacy ? api.fileDownloadUrl?.(res.device, res.path) : null;
    if (direct) { el("a", { href: direct, download: name }).click(); return; }
    if (res.size != null && res.size > DOWNLOAD_MAX) { toast(`文件太大（${bytes(res.size)}），请用文件页下载`, { type: "bad" }); return; }
    const big = res.size == null || res.size > 4 * 1024 * 1024;
    if (big) toast(`正在下载 ${name}…`, { type: "info" });
    try {
      const parts = await readAll(res, DOWNLOAD_MAX);
      const url = URL.createObjectURL(new Blob(parts, { type: "application/octet-stream" }));
      const a = el("a", { href: url, download: name, hidden: true });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (error) {
      toast(error.message, { type: "bad", title: `没有下载 ${name}` });
    }
  }
  function clearFileViews() {
    clearTimeout(scanTimer);
    scanTimer = null;
    imageCache.clear();
    imageBytes = 0;
  }

  function clearStream() {
    blocks.clear();
    older.length = 0; newer.length = 0; droppedOlder = 0; waitingCount = 0; bulk = null;
    renderNewer();
    textQueue.clear(); thinkQueue.clear(); streaming.clear();
    clearFileViews();
    lastBlock = null;
    pendingUser.length = 0;
    notices.clear();
    turnUsage = null;
    lastModelLine = null;
    lastEffortLine = null;
    S.usage = null;
    renderUsage();
    mount(stream);
    renderEarlier();
    setWorking(false);
    stick = true;
    jump.hidden = true;
  }

  // `make` is a node or a function that builds it. While a history opens (`bulk`), blocks are only recorded:
  // endBulk() builds the newest DOM_KEEP of them, the older ones are built when "显示更早的内容" brings them back.
  let bulk = null;
  function build(entry) {
    if (!entry.node) {
      entry.node = entry.build();
      entry.build = null;
      entryOf.set(entry.node, entry);
      if (entry.t) entry.node.dataset.t = entry.t;
    }
    return entry.node;
  }
  function put(key, make, ev, { at = null } = {}) {
    const existing = key ? blocks.get(key) : null;
    if (existing && !existing.node) {   // not built yet: only what it will be built from changes
      existing.build = typeof make === "function" ? make : () => make;
      existing.ev = ev;
      return existing;
    }
    if (!existing && (bulk || holdBack(ev))) {
      const entry = { node: null, build: typeof make === "function" ? make : () => make, ev, key, type: ev.type, role: ev.role, t: Number(ev.t) ? String(Number(ev.t)) : "", n: ++entrySeq };
      if (key) blocks.set(key, entry);
      if (bulk) bulk.push(entry);
      else { finishText(); newer.push(entry); renderNewer(); }
      lastBlock = entry;
      return entry;
    }
    const node = typeof make === "function" ? make() : make;
    if (existing) {
      keepOpen(existing.node, node);
      if (existing.node.isConnected) existing.node.replaceWith(node);   // a detached (older) block: swapped on restore
      if (existing.node.dataset.t) node.dataset.t = existing.node.dataset.t;
      entryOf.set(node, existing);
      existing.node = node;
      existing.ev = ev;
      return existing;
    }
    finishText();
    if (Number(ev.t)) node.dataset.t = String(Number(ev.t));
    const entry = { node, ev, key, type: ev.type, role: ev.role, t: node.dataset.t || "", n: ++entrySeq };
    entryOf.set(node, entry);
    if (key) blocks.set(key, entry);
    if (at !== null) {
      const later = Array.from(stream.children).find((child) => Number(child.dataset.t) > at);
      if (later) {
        // sorts between its neighbours (a later trim / restore keeps it there)
        const next = entryOf.get(later)?.n ?? entry.n, prev = entryOf.get(later.previousElementSibling)?.n ?? next - 1;
        entry.n = (prev + next) / 2;
        stream.insertBefore(node, later);
        return entry;
      }
    }
    stream.append(node);
    lastBlock = entry;
    if (stream.childElementCount > (stick ? DOM_KEEP + DOM_SLACK : DOM_HARD)) trimStream();
    return entry;
  }
  const needsUser = (ev) => (ev?.type === "approval" && ev.state === "pending") || (ev?.type === "ask" && ev.state === "open");
  /** A new live block waits in `newer` (not built) while the user reads above and the document is full. */
  function holdBack(ev) {
    if (stick || needsUser(ev)) return false;   // an approval / question is always shown at once
    if (newer.length) return true;               // keep the order: once one waits, the next ones wait too
    if (stream.childElementCount < DOM_HARD) return false;
    trimStream();
    return stream.childElementCount >= DOM_HARD;
  }
  function renderNewer() {
    jumpLabel.textContent = newer.length ? `有 ${newer.length} 条新内容` : "最新消息";
    if (newer.length) jump.hidden = false;
  }
  /** The held-back blocks come in (the user is back at the bottom); more than DOM_KEEP: the rest go to `older`. */
  function flushNewer() {
    const list = newer.splice(0);
    renderNewer();
    if (!list.length) return;
    if (list.length >= DOM_KEEP) {
      older.push(...detach(Array.from(stream.children)), ...list.slice(0, list.length - DOM_KEEP));
      dropOlder();
      stream.append(...list.slice(list.length - DOM_KEEP).map(build));
    } else {
      // a block kept in place at the end (an approval shown at once) that belongs after some of these sorts in
      const first = list[0].n ?? 0, kept = [];
      for (let child = stream.lastElementChild; child; child = child.previousElementSibling) {
        const n = entryOf.get(child)?.n;
        if (n === undefined || n <= first) break;
        kept.unshift(entryOf.get(child));
      }
      stream.append(...[...list, ...kept].sort((x, y) => (x.n ?? 0) - (y.n ?? 0)).map(build));
    }
    stick = true;
    if (stream.childElementCount > DOM_KEEP + DOM_SLACK) trimStream();
    renderEarlier();
  }

  /** Detaches `nodes` (a pending approval / open ask stays); returns their entries, oldest first. */
  function detach(nodes) {
    const moved = [];
    for (const node of nodes) {
      const entry = entryOf.get(node) || { node, n: 0 };
      if (needsUser(entry.ev)) continue;
      node.remove();
      // a block that can be rebuilt from its event leaves only the event in memory (a detached node keeps its
      // whole subtree -- 8 KB tool outputs -- alive); "显示更早的内容" builds it again
      const make = entry.ev && remake(entry);
      if (make) { entryOf.delete(node); entry.node = null; entry.build = make; entry.md = null; streaming.delete(entry); }
      moved.push(entry);
    }
    return moved;
  }
  /** Adds detached entries to `older` in their order: a block kept in place earlier (an approval that was
   *  pending) sorts back between the blocks around it instead of after newer ones. */
  function pushOlder(moved) {
    for (const entry of moved) {
      const n = entry.n ?? 0;
      if (!older.length || (older[older.length - 1].n ?? 0) <= n) { older.push(entry); continue; }
      let lo = 0, hi = older.length;
      while (lo < hi) { const mid = (lo + hi) >> 1; if ((older[mid].n ?? 0) <= n) lo = mid + 1; else hi = mid; }
      older.splice(lo, 0, entry);
    }
  }
  // Stuck to the bottom: keeps the newest DOM_KEEP blocks. Reading above: past DOM_HARD, detaches only the blocks
  // more than a screen above the view, keeping what the user reads where it is.
  function trimStream() {
    const kids = Array.from(stream.children);
    let cut = kids.length - DOM_KEEP;
    if (cut <= 0) return;
    let anchor = null, anchorTop = 0;
    if (!stick) {
      const view = scroller.getBoundingClientRect();
      const line = view.top - view.height;
      let n = 0;
      while (n < cut && kids[n].getBoundingClientRect().bottom < line) n += 1;
      cut = n;
      if (!cut) return;
      anchor = kids[cut];
      anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
    }
    pushOlder(detach(kids.slice(0, cut)));
    if (anchor && anchor.isConnected) scroller.scrollTop += anchor.getBoundingClientRect().top - anchorTop;
    // removing content above the view moves scrollTop up (scroll anchoring): that is not the user scrolling away
    autoTop = scroller.scrollTop;
    dropOlder();
    renderEarlier();
  }
  function remake(entry) {
    const ev = entry.ev;
    switch (ev.type) {
      case "user": return () => userNode(ev.text, ev.attachments, ev.expanded, ev.origin, ev.origin_meta);
      case "command_output": return () => commandOutputNode(ev.text);
      case "message": return ev.role === "user" ? () => userNode(ev.text) : () => assistantNode(ev.text);
      case "thinking": return () => thinkingNode(ev.text, false);
      case "tool": return () => toolNode(ev);
      case "file_change": return () => fileNode(ev);
      case "mail": return () => mailNode(ev);
      default: return null;
    }
  }
  function dropOlder() {
    if (older.length <= OLDER_KEEP) return;
    const gone = older.splice(0, older.length - OLDER_KEEP);
    droppedOlder += gone.length;
    for (const e of gone) if (e.key && blocks.get(e.key) === e) blocks.delete(e.key);
  }
  function beginBulk() { bulk = []; }
  function endBulk() {
    const list = bulk || [];
    bulk = null;
    const cut = Math.max(0, list.length - DOM_KEEP);
    pushOlder(list.slice(0, cut));
    dropOlder();
    stream.append(...list.slice(cut).map(build));
    renderEarlier();
  }
  function renderEarlier() {
    earlier.hidden = !older.length && !droppedOlder;
    earlier.textContent = older.length ? `显示更早的内容（还有 ${older.length} 条）` : `更早的 ${droppedOlder} 条已不在这里显示，可以重新打开会话查看`;
    earlier.disabled = !older.length;
    if (!earlier.hidden && earlier.parentNode !== scroller) stream.before(earlier);
  }
  function showEarlier() {
    if (!older.length) return;
    const page = older.splice(Math.max(0, older.length - PAGE));
    const before = scroller.scrollHeight - scroller.scrollTop;
    // blocks kept in place at the top (an approval that was pending) that belong after some of this page sort in
    const last = page[page.length - 1].n ?? 0;
    const kept = [];
    for (const child of stream.children) { const n = entryOf.get(child)?.n; if (n === undefined || n >= last) break; kept.push(entryOf.get(child)); }
    const merged = [...page, ...kept].sort((a, b) => (a.n ?? 0) - (b.n ?? 0));
    stream.prepend(...merged.map(build));
    scroller.scrollTop = scroller.scrollHeight - before;   // keep the view where it was
    stick = false;
    // the document stays bounded: the newest blocks below the view go back behind the "有 N 条新内容" button
    // (as entries; built again when the user returns to the bottom)
    if (stream.childElementCount > DOM_HARD) {
      const kids = Array.from(stream.children);
      const view = scroller.getBoundingClientRect();
      const tail = [];
      for (let i = kids.length - 1; i >= 0 && kids.length - tail.length > DOM_HARD; i -= 1) {
        if (kids[i].getBoundingClientRect().top < view.bottom + view.height) break;
        tail.unshift(kids[i]);
      }
      const back = detach(tail);
      newer.unshift(...back);
      renderNewer();
    }
    renderEarlier();
  }

  /** 显示图片 / 富文本显示 changed: rebuilds the blocks on screen from their events, the one read stays in place. */
  function rerenderStream() {
    const kids = Array.from(stream.children);
    let anchor = null, anchorTop = 0;
    if (!stick) {
      const top = scroller.getBoundingClientRect().top;
      anchor = kids.find((k) => k.getBoundingClientRect().bottom > top) || null;
      anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
    }
    for (const node of kids) {
      const entry = entryOf.get(node);
      const make = entry?.ev && remake(entry);
      if (!make) continue;
      const fresh = make();
      keepOpen(node, fresh);
      if (node.dataset.t) fresh.dataset.t = node.dataset.t;
      node.replaceWith(fresh);
      entryOf.delete(node);
      entryOf.set(fresh, entry);
      entry.node = fresh;
      entry.md = null;
      streaming.delete(entry);
      if (anchor === node) anchor = fresh;
    }
    if (stick) scrollToEnd();
    else if (anchor?.isConnected) { scroller.scrollTop += anchor.getBoundingClientRect().top - anchorTop; autoTop = scroller.scrollTop; }
    wantScan();
  }

  function keepOpen(oldNode, newNode) {
    if (oldNode.tagName === "DETAILS" && newNode.tagName === "DETAILS" && oldNode.open) newNode.open = true;
  }

  let seqKey = 0;
  let compactSeq = 0;   // the /compact in progress and its divider share a key (§20)
  function ingest(ev, { history = false } = {}) {
    if (!ev || typeof ev !== "object") return;
    const t = Number(ev.t) || null;
    switch (ev.type) {
      case "user": {
        const index = pendingUser.indexOf(String(ev.text || "").trim());
        if (index >= 0) { pendingUser.splice(index, 1); return; }
        put(null, () => userNode(ev.text, ev.attachments, ev.expanded, ev.origin, ev.origin_meta), ev);
        break;
      }
      // slash commands (§20): the CLI's own list, its output, /clear and /compact
      case "commands": if (!history && S.rid) { slashLive.set(S.rid, ev); slash.refresh(); } return;
      case "command_output": {
        const tail = ev.delta && lastBlock && lastBlock.type === "command_output" && lastBlock.key ? lastBlock : null;
        const merged = tail ? { ...tail.ev, text: `${tail.ev.text || ""}${ev.text || ""}` } : { ...ev };
        put(tail ? tail.key : `co${seqKey++}`, () => commandOutputNode(merged.text), merged);
        break;
      }
      case "divider": put(null, el("div", { class: "chat-history-mark chat-divider" }, el("span", {}, String(ev.text || ""))), ev); break;
      case "compact": {
        if (ev.state === "running") { if (!history) put(`compact${compactSeq}`, el("div", { class: "chat-turn-end chat-note-line" }, el("span", { class: "spinner" }), el("span", {}, "正在压缩上下文…")), ev); break; }
        const before = Number(ev.pre_tokens) ? `（原 ${tokenCount(Number(ev.pre_tokens))} tokens）` : "";
        put(`compact${compactSeq++}`, el("div", { class: "chat-history-mark chat-divider" }, el("span", {}, ev.state === "failed" ? `压缩没有完成${ev.message ? `：${ev.message}` : ""}` : `已压缩${before}`)), ev);
        if (!history && ev.state !== "failed") { S.usage = null; renderUsage(); }
        break;
      }
      case "message": {
        if (ev.role === "user") { ingest({ ...ev, type: "user" }, { history }); return; }
        // a block with an id: its deltas append, its whole (non-delta) event replaces the text -- also when another
        // block came in between (an API step's whole thinking and text arrive after both streamed, §16.4)
        const own = ev.id && !history ? blocks.get(`m:${ev.id}`) : null;   // (history: whole events only; ids of older sessions repeat)
        const tail = !ev.id && lastBlock && lastBlock.type === "message" && (ev.delta || ev.partial) ? lastBlock : null;
        const entry = own || tail;
        if (entry) {
          const text = own && !ev.delta && !ev.partial ? ev.text : `${entry.ev.text || ""}${ev.text || ""}`;
          entry.ev = { ...entry.ev, text };
          scheduleText(entry);
        } else {
          put(ev.id && !history ? `m:${ev.id}` : `m${seqKey++}`, () => assistantNode(ev.text), { ...ev });
        }
        break;
      }
      case "thinking": {
        const own = ev.id && !history ? blocks.get(`k:${ev.id}`) : null;   // (history: whole events only; ids of older sessions repeat)
        const tail = !ev.id && lastBlock && lastBlock.type === "thinking" && (ev.delta || ev.partial) ? lastBlock : null;
        const entry = own || tail;
        if (entry) {
          entry.ev = { ...entry.ev, text: own && !ev.delta && !ev.partial ? ev.text : `${entry.ev.text || ""}${ev.text || ""}` };
          scheduleThink(entry, !history);
        } else put(ev.id && !history ? `k:${ev.id}` : `k${seqKey++}`, () => thinkingNode(ev.text, !history), ev);
        break;
      }
      case "tool": {
        const key = `tool:${ev.id || seqKey++}`;
        const prev = blocks.get(key)?.ev || {};
        const merged = { ...prev, ...ev };
        put(key, () => toolNode(merged), merged);
        break;
      }
      case "file_change": put(`fc${seqKey++}`, () => fileNode(ev), ev); break;
      case "approval": {
        const key = `ap:${ev.id}`;
        const merged = { ...(blocks.get(key)?.ev || {}), ...ev };
        put(key, () => approvalNode(merged), merged);
        if (merged.state === "pending" && !history) live.textContent = `需要你的批准：${merged.tool ? toolDisplay({ name: merged.tool }).label : ""} ${merged.summary || ""}`;
        break;
      }
      case "ask": {
        const ask = normalizeAsk(ev);
        const key = `ask:${ask.ask_id}`;
        const prev = blocks.get(key)?.ev;
        const merged = { ...(prev || {}), ...ask };
        if (prev && sameEvent(prev, merged)) return;   // the mailbox poll repeats it every few seconds
        // only whether the Agent still waits changed: update that line, keep what the owner is typing
        const entry = blocks.get(key);
        if (prev && entry?.node && merged.state === "open" && sameEvent({ ...prev, waiting: false }, { ...merged, waiting: false })) {
          entry.ev = merged;
          const line = entry.node.querySelector?.(".chat-ask-wait");
          if (line) { entry.node.classList.toggle("waiting", !!merged.waiting); line.replaceWith(askWaitLine(merged)); }
          return;
        }
        put(key, askNode(merged), merged, { at: prev ? null : t });
        break;
      }
      case "mail": {
        const prev = ev.message_id ? blocks.get(`mail:${ev.message_id}`)?.ev : null;
        if (prev && sameEvent(prev, ev)) return;
        put(`mail:${ev.message_id || seqKey++}`, mailNode(ev), ev, { at: prev ? null : t });
        break;
      }
      case "usage": {
        // the ring shows a real context report only (a turn's tokens alone are not the context's size, §16.3)
        if (ev.context && typeof ev.context === "object" && ev.context.used != null) { S.usage = { ...ev.context }; renderUsage(); }
        // a history turn's figures never label the next live turn's end line
        if (ev.turn && typeof ev.turn === "object" && !history) turnUsage = ev.turn;
        return;   // nothing in the stream itself: the ring and the turn line show it
      }
      case "model": {
        // the run's model (a confirmed switch, or what an ACP agent offers at session start); S.lastModel stays the
        // session metadata's (what the user chose), not the agent's own start-of-session report
        if (Array.isArray(ev.options) && ev.options.length && S.kind) S.modelLists[modelKey(S.kind)] = { ...(S.modelLists[modelKey(S.kind)] || {}), models: ev.options, source: "session" };
        if (!history && ev.model && ev.model !== lastModelLine) {
          lastModelLine = ev.model;
          put(null, el("div", { class: "chat-turn-end chat-note-line" }, xicon("cpu", { size: 13 }), el("span", {}, `模型：${ev.model}`)), ev);
        }
        if (!history) renderBar();
        break;
      }
      case "effort": {
        // a confirmed 思考强度 switch (from the next turn on): one grey line per change
        if (!history && (ev.effort || "") !== (lastEffortLine ?? "")) {
          const first = lastEffortLine === null;
          lastEffortLine = ev.effort || "";
          if (!first || ev.effort) put(null, el("div", { class: "chat-turn-end chat-note-line" }, xicon("brain", { size: 13 }),
            el("span", { title: ev.effort || "" }, `思考强度：${ev.effort ? effortLabel(ev.effort) : "默认"}`)), ev);
        }
        break;
      }
      case "status": {
        if (ev.forked_from && ev.session_id && !history && S.session?.id === ev.forked_from && S.session.kind === S.kind) {
          // "分叉继续" (§5): the run goes on in a new thread; the chat follows it (the old session stays as it was)
          S.session = { ...S.session, id: ev.session_id };
          refreshSessions();
        }
        if (ev.session_id && ev.session_id !== S.sessionId) { S.sessionId = ev.session_id; if (!history) persist(); }
        if (ev.address && ev.address !== S.address) { S.address = ev.address; startConversation(); }
        if (!history) setRunState(ev.state);
        if (ev.note && !history) put(null, el("div", { class: "chat-turn-end chat-note-line" }, icon("info", { size: 13 }), el("span", {}, ev.note)), ev);
        if (["done", "failed", "stopped"].includes(ev.state)) {
          const usage = ev.usage || turnUsage;
          turnUsage = null;
          if (usage || ev.state !== "done") put(null, () => turnEndNode({ ...ev, usage }), ev);
          finishText();
        }
        break;
      }
      case "error": {
        const text = String(ev.text || "").trim() || "出错了";
        if (ev.level === "notice" && ev.permission) {   // the run's permission mode switched (§5): one line per switch
          if (!history && PERMISSION_LABEL[ev.permission]) {
            // switched here or in another window: the chip follows unless it holds a change not sent yet
            const follow = S.permission === S.runPermission;
            S.runPermission = ev.permission;
            // the owner's own switch (here or in another window, `chosen`) is the session's choice from now on (§5)
            // (`wanted`: the owner's choice when the device's gate runs it lower -- never remember the lowered mode)
            const wanted = ev.chosen && PERMISSION_LABEL[ev.wanted] ? ev.wanted : ev.permission;
            if (ev.chosen) rememberSessionPermission(wanted);
            if (follow && wanted !== ev.permission) { S.chosenPermission = null; fitPermission({ quiet: true }); renderBar(); renderComposer(); }
            else if (follow && S.permission !== ev.permission) { S.permission = ev.permission; S.chosenPermission = null; S.permissionCapped = null; renderBar(); renderComposer(); }
          }
          put(null, noticeNode(text), ev);
          break;
        }
        if (ev.level === "notice") {   // the CLI's own config hints (§16.6): grey, one line, said once
          if (notices.has(text)) return;
          notices.add(text);
          put(null, noticeNode(text), ev);
          break;
        }
        const warn = ev.level === "warn";
        // a Codex session another process writes (code thread_busy, §5): "分叉继续" sends the message again in a fork
        const action = ev.action === "fork" && !history && S.rid ? forkButton(S.rid)
          // Codex refused the model (400 model_not_in_accessible_catalog, §16.7): look for a newer Codex / an upgrade
          : ev.action === "model_check" && !history && ev.model ? modelCheckButton(ev.model) : null;
        put(null, el("div", { class: `chat-error ${warn ? "warn" : ""}`, role: history ? null : warn ? "status" : "alert" },
          icon(warn ? "triangle-alert" : "circle-alert", { size: 16 }), el("div", {}, text,
            action ? el("div", { style: { marginTop: "8px" } }, action) : null)), ev);
        break;
      }
      default: break;
    }
    if (ev.type === "approval" || ev.type === "ask") {
      countWaiting(); setWorking(["starting", "running"].includes(S.runState));
      if (!history && !waitingCount && !isBusy()) setTimeout(pumpQueue, 0);   // the last answer: a held message goes
    }
    if (!welcome.hidden || stream.hidden) renderWelcome();
    queueScroll();
  }

  function modelCheckButton(model) {
    const kind = S.kind;
    return el("button", { class: "btn btn-sm", type: "button", title: `看看这台设备上有没有支持 ${model} 的 Codex，或者能不能升级`,
      onclick: async () => {
        let result;
        try { result = await call("agent_model_check", { kind, model }); } catch (error) { toast(`没能检查：${error.message}`, { type: "warn" }); return; }
        if (result?.ok !== false) {
          toast(result?.known ? `${model} 在当前 Codex 的模型列表里，可能是账户暂时不能用它` : result?.note || "无法事先确认这个模型", { type: "info", timeout: 3600 });
          return;
        }
        await modelProblemDialog(kind, model, result, { after: true });
      } }, icon("search", { size: 14 }), "检查可用的 Codex");
  }

  // --- a model the CLI in use does not list (§16.7): said before sending, with what can be done about it
  const modelChecked = new Set();   // "device:kind:model" already checked fine (or sent anyway)
  async function modelCheckBeforeSend() {
    const kind = S.kind;
    const model = kind && modelChoosable(agentInfo(), kind) ? currentModel() : "";
    if (!model || (S.rid && model === (S.runModel || ""))) return true;
    const key = `${modelKey(kind)}:${model}`;
    if (modelChecked.has(key)) return true;
    let list = S.modelLists[modelKey(kind)];
    if (!list) { try { list = await loadModels(kind); } catch { return true; } }
    // only a catalog of the CLI version in use can say "not there" (Codex); a hint list or another version's cannot
    if (!list || !["cli", "saved"].includes(list.source) || list.catalog_version || list.partial || modelListed(list, model)) return true;
    let result;
    try { result = await call("agent_model_check", { kind, model }); } catch { return true; }   // an older device
    if (!result || result.ok !== false) { modelChecked.add(key); return true; }
    return modelProblemDialog(kind, model, result);
  }
  /** Explains result.message; actions: 改用 that Codex / 升级 Codex CLI / 仍然发送 / 取消. Resolves true = send now. */
  function modelProblemDialog(kind, model, result, { after = false } = {}) {
    return new Promise((resolve) => {
      let answer = false;
      const actions = [{ label: after ? "关闭" : "取消" }];
      if (!after) actions.push({ label: "仍然发送", onClick: () => { modelChecked.add(`${modelKey(kind)}:${model}`); answer = true; } });
      if (result.upgrade) actions.push({ label: "升级 Codex CLI", icon: "download", onClick: () => { upgradeCli(kind, result.upgrade); } });
      if (result.alternative) {
        actions.push({ label: `改用 Codex ${result.alternative.version}`, variant: "primary", onClick: async () => {
          try { await call("agent_binary_use", { kind, path: result.alternative.path }); } catch (error) { toast(`没能切换：${error.message}`, { type: "bad" }); return false; }
          delete S.modelLists[modelKey(kind)];
          modelsAsked.delete(modelKey(kind));
          refreshAgents();
          if (S.rid && kind === S.kind) {
            // the open run keeps the binary it started with (sending into it would fail the same way): close it, so
            // the send opens a new run on the new binary that resumes this session (same session id)
            const rid = S.rid;
            try { await call("agent_run_close", { rid }); } catch { /* the next open attaches to it otherwise */ }
            if (S.rid === rid) { Object.assign(S, { rid: null, cursor: 0, runState: "idle", runModel: null, runEffort: null, runPermission: null }); leaveRunPermission(); }
            refreshRuns();
            renderBar(); renderComposer();
            toast(`已改用 Codex ${result.alternative.version}（${shortPath(result.alternative.path)}），这个会话${after ? "下次发送时" : "现在"}用它续接`, { type: "ok", timeout: 3600 });
            answer = !after;
            return true;
          }
          toast(`已改用 ${result.alternative.path}（Codex ${result.alternative.version}）`, { type: "ok", timeout: 3200 });
          answer = !after;
          return true;
        } });
      }
      const body = el("div", { class: "stack" },
        el("p", {}, result.message || `当前 Codex 不支持 ${model}`),
        result.binary?.path ? el("p", { class: "faint xs", title: result.binary.path }, "正在使用 ",
          el("code", { style: { wordBreak: "break-all" } }, shortPath(result.binary.path)), result.cli_version ? `（${result.cli_version}）` : "") : null,
        result.upgrade ? el("p", { class: "faint xs" }, `升级会以执行账户运行 `, el("code", {}, result.upgrade.command), "，输出会显示在这里。") : null);
      const dialog = modal({ title: `当前 Codex 不支持 ${model}`, size: "sm", body, actions });
      dialog.closed.then(() => resolve(answer));
    });
  }
  /** 「升级 Codex CLI」: npm install -g <pkg>@latest as the run-as user, only when the owner clicks it; output shown. */
  async function upgradeCli(kind, upgrade) {
    let job;
    try { job = await call("agent_install", { kind, method: "npm", update: true }); } catch (error) { toast(`没能开始升级：${error.message}`, { type: "bad" }); return; }
    if (!job?.job_id) { toast("设备没有返回升级任务", { type: "bad" }); return; }
    const log = el("pre", { class: "log chat-upgrade-log" }, `$ ${job.command || upgrade?.command || "npm install -g @openai/codex@latest"}`);
    const bar = progressBar(0, { label: "升级进度" });
    const state = el("span", { class: "faint xs" }, "正在升级…");
    const dialog = modal({ title: "升级 Codex CLI", body: el("div", { class: "stack" }, bar, state, log), actions: [{ label: "关闭" }] });
    const watch = watchInstall(api, S.device, job.job_id, (update) => {
      bar.set(update.progress);
      log.textContent = [`$ ${job.command || ""}`, ...update.lines].join("\n");
      log.scrollTop = log.scrollHeight;
      if (!jobActive(update)) {
        const ok = update.state === "done" || update.state === "ok";
        state.textContent = ok ? "升级完成，模型列表会按新版本重新读取" : update.error || "升级没有成功，日志里有原因";
        if (ok) {
          delete S.modelLists[modelKey(kind)];
          modelsAsked.delete(modelKey(kind));
          for (const k of Array.from(modelChecked)) if (k.startsWith(`${modelKey(kind)}:`)) modelChecked.delete(k);
          refreshAgents();
        }
      } else if (update.stage) state.textContent = update.stage;
    });
    dialog.closed.then(() => watch.stop());
  }

  function forkButton(rid) {
    const button = el("button", { class: "btn btn-sm", type: "button", title: "在这个会话的一个分叉（新会话）里重新发送上一条消息，原会话保持不变",
      onclick: async () => {
        if (S.rid !== rid) { toast("这个对话已经结束，重新发消息试试", { type: "info", timeout: 2600 }); return; }
        if (["starting", "running"].includes(S.runState)) return;
        button.disabled = true;
        setRunState("starting");
        try { await call("agent_run_send", { rid, fork: true }); } catch (error) {
          button.disabled = false;
          setRunState("idle");
          toast(`没能分叉继续：${error.message}`, { type: "warn" });
        }
      } }, xicon("git-branch", { size: 14 }), "分叉继续");
    return button;
  }

  function sameEvent(a, b) { try { return JSON.stringify(a) === JSON.stringify(b); } catch { return false; } }
  function countWaiting() {
    waitingCount = 0;
    for (const b of blocks.values()) if ((b.ev.type === "approval" && b.ev.state === "pending") || (b.ev.type === "ask" && b.ev.state === "open")) waitingCount += 1;
  }
  const thinkQueue = new Map();
  function scheduleThink(entry, live) {
    thinkQueue.set(entry, live);
    if (thinkQueue.size > 1) return;
    requestAnimationFrame(() => {
      for (const [item, isLive] of thinkQueue) {
        if (!item.node) { item.build = () => thinkingNode(item.ev.text, isLive); continue; }   // not built yet
        const fresh = thinkingNode(item.ev.text, isLive);
        keepOpen(item.node, fresh);
        if (item.node.isConnected) item.node.replaceWith(fresh);
        entryOf.set(fresh, item);
        item.node = fresh;
      }
      thinkQueue.clear();
      queueScroll();
    });
  }

  // assistant text re-renders at most once per frame while it streams
  const textQueue = new Set();
  function scheduleText(entry) {
    textQueue.add(entry);
    if (textQueue.size > 1) return;
    requestAnimationFrame(() => {
      for (const item of textQueue) streamText(item);
      textQueue.clear();
      queueScroll();
    });
  }

  // Streaming markdown: the text up to its last stable cut (markdown.js stableCut: a blank line outside a code
  // fence before a new top-level block) never changes how it renders, so it is rendered once and kept; only the
  // open tail re-renders per frame. Its nodes carry data-tail: paths in them are not looked up until it is final.
  const streaming = new Set();
  function streamText(item) {
    if (!item.node) { item.build = () => assistantNode(item.ev.text); item.md = null; return; }   // not built yet
    const text = String(item.ev.text || "");
    if (!view.richText) {   // 富文本显示 off: the text as it is, no stable-cut bookkeeping
      const plain = item.node.querySelector?.(":scope > .chat-plain");
      if (plain && !item.md) { plain.textContent = text; return; }
      const fresh = assistantNode(text);
      if (item.node.isConnected) item.node.replaceWith(fresh);
      entryOf.set(fresh, item);
      item.node = fresh;
      item.md = null;
      return;
    }
    let md = item.md;
    if (!md || !text.startsWith(md.prefix)) {
      md = item.md = { prefix: "", root: el("div", { class: "chat-md" }), tail: [], ctx: mdCtx() };
      const fresh = el("div", { class: "chat-assistant" }, md.root);
      if (item.node.isConnected) item.node.replaceWith(fresh);
      entryOf.set(fresh, item);
      item.node = fresh;
    }
    for (const n of md.tail) n.remove();
    const cut = stableCut(text, md.prefix.length);
    if (cut > md.prefix.length) {
      md.root.append(...renderTree(parseBlocks(text.slice(md.prefix.length, cut)), md.ctx));
      md.prefix = text.slice(0, cut);
    }
    md.tail = renderTree(parseBlocks(text.slice(cut)), md.ctx);
    for (const n of md.tail) if (n.nodeType === 1) n.dataset.tail = "1";
    md.root.append(...md.tail);
    streaming.add(item);
  }
  /** The streaming texts are final (another block came, or the turn ended): their paths may be looked up now. */
  function finishText() {
    if (!streaming.size) return;
    for (const item of streaming) for (const n of item.md?.tail || []) if (n.nodeType === 1) delete n.dataset.tail;
    streaming.clear();
    wantScan();
  }

  function userNode(text, files = null, expanded = "", origin = "", meta = null) {
    const list = Array.isArray(files) && files.length ? el("div", { class: "chat-msg-atts" }, files.map((f) => attChip(f, S.device))) : null;
    // an expanded command (§20): what was typed, and the template text that was sent
    const more = expanded ? lazyDetails(el("details", { class: "chat-cmd-expanded" }, el("summary", {}, xicon("file-text", { size: 13 }), "已展开")),
      () => el("pre", { class: "chat-cmd-expanded-body" }, String(expanded))) : null;
    // the owner's answer / mail that the device sent as this turn (§10): not typed here, so it says where it came from
    const from = origin === "mail" ? el("div", { class: "chat-user-origin" }, icon("mail", { size: 12 }), "你的回答 / 邮件，已作为新的一轮发给 Agent")
      : origin === "project" ? projectOrigin(meta) : null;
    const cls = origin === "mail" ? "from-mail" : origin === "project" ? "from-project" : "";
    return el("div", { class: `chat-user ${cls}` }, el("div", { class: "chat-bubble" }, from, String(text || "").trim() ? messageBody(text) : null, list, more));
  }
  /** A turn the gateway sent for a project (docs/projects.md §6.2): 「来自项目 X · @成员」, the name links to the project. */
  function projectOrigin(meta) {
    const pid = meta?.project_id || S.project?.id || "";
    const name = meta?.project_name || (S.project && S.project.id === pid ? S.project.name : "") || "项目";
    const member = meta?.member_name || (S.project && S.project.id === pid ? S.project.member_name : "") || "";
    return el("div", { class: "chat-user-origin chat-user-project" }, icon("folders", { size: 12 }), "来自项目 ",
      pid ? el("a", { class: "chat-proj-link", href: `#/projects/${encodeURIComponent(pid)}` }, name) : el("span", {}, name),
      member ? ` · @${member}` : "");
  }
  /** Output of a command that did not come from the model (§20): a block of its own, no model badge, no usage. */
  function commandOutputNode(text) {
    return el("div", { class: "chat-cmd-out" }, el("div", { class: "chat-cmd-out-head" }, xicon("terminal", { size: 13 }), "指令输出"),
      el("div", { class: "chat-cmd-out-body" }, renderMarkdown(String(text || ""), mdCtx())));
  }
  /** /status (本地): what this chat runs with, from what the console knows. */
  function statusNode(name) {
    const info = agentInfo();
    const view = usageView(S.usage);
    const rows = [
      ["Agent", S.kind ? kindLabel(S.kind, info) : "未选择"],
      ["运行设备", deviceName()],
      ["模型", (S.rid && S.runModel !== null ? S.runModel : currentModel()) || "默认模型"],
      ["思考强度", (S.rid && S.runEffort !== null ? S.runEffort : currentEffort()) || "默认"],
      ["目录", gatewayCtx() ? `${targetName(S.context.device)}:${S.context.workdir}` : S.workdir || "会话文件夹"],
      ["权限", permLabel()],
      ["会话 ID", S.sessionId || "（还没有）"],
      ["状态", S.rid ? { starting: "正在启动", running: "正在运行", stopped: "已停止", failed: "上一轮出错" }[S.runState] || "空闲" : "没有运行中的进程"],
      ["上下文", view ? view.title : "还没有数据"],
    ];
    return el("div", { class: "chat-cmd-out" }, el("div", { class: "chat-cmd-out-head" }, xicon("terminal", { size: 13 }), `指令输出 · /${name}`),
      el("dl", { class: "chat-cmd-status" }, rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, String(v))])));
  }
  /** A sent attachment (§18): an image shows as a thumbnail (click: enlarge, with download), any other file opens
   *  (text: preview) or downloads; all read from the run device through agent_file_read. */
  function attChip(f, device) {
    const name = String(f?.name || String(f?.path || "").split(/[\\/]/).pop() || "file");
    const mime = String(f?.mime || "");
    const image = /^image\/(png|jpeg|gif|webp|bmp)$/.test(mime) || /\.(png|jpe?g|gif|webp|bmp)$/i.test(name);
    const text = !image && (/^text\//.test(mime) || TEXT_NAME.test(name));
    const res = { exists: true, device, path: String(f?.path || ""), name, size: Number.isFinite(f?.size) ? f.size : null,
      kind: image ? "image" : text ? "text" : "binary", mime: mime || (image ? "image/png" : "application/octet-stream") };
    const size = res.size != null ? bytes(res.size) : "";
    if (image) {
      const box = el("button", { class: "chat-msg-att img", type: "button", title: `${name}${size ? ` · ${size}` : ""} · 点击查看`, onclick: () => showImage(res) },
        icon("image", { size: 14 }), el("span", { class: "truncate" }, name));
      if (res.size == null || res.size <= IMAGE_MAX) setTimeout(() => {
        if (!box.isConnected) return;
        imageUrl(res).then((url) => box.replaceChildren(el("img", { src: url, alt: name })), () => box.classList.add("missing"));
      }, 0);
      return box;
    }
    return el("span", { class: "chat-msg-att" },
      el("button", { class: "chat-msg-att-open", type: "button", title: `${res.path}${size ? ` · ${size}` : ""} · 点击${text ? "预览" : "下载"}`, onclick: () => openFile(res, 1) },
        xicon("file", { size: 14 }), el("span", { class: "truncate" }, name), size ? el("span", { class: "faint xs" }, size) : null),
      // every attachment has a visible download control (a binary one's chip also downloads on click)
      el("button", { class: "chat-msg-att-dl", type: "button", "aria-label": `下载 ${name}`, title: "下载", onclick: () => download(res) }, icon("download", { size: 13 })));
  }
  function assistantNode(text) {
    return el("div", { class: "chat-assistant" }, messageBody(text));
  }
  /** A message's text: markdown, or (富文本显示 off) the text as written. Tool rows, diffs and command output stay. */
  function messageBody(text, ctx = null) {
    return view.richText ? renderMarkdown(text, ctx || mdCtx()) : plainText(text);
  }
  /** A <details> whose body is built the first time it opens (most never are; tool output dominates memory). */
  function lazyDetails(details, makeBody) {
    if (!makeBody) return details;
    let built = false;
    details.addEventListener("toggle", () => {
      if (!details.open || built) return;
      built = true;
      details.append(makeBody());
    });
    return details;
  }
  function thinkingNode(text, live) {
    const first = String(text || "").trim().split("\n")[0] || "";
    return lazyDetails(el("details", { class: "chat-think" },
      el("summary", {}, xicon("lightbulb", { size: 14 }), el("span", { class: "chat-think-label" }, "思考过程"), el("span", { class: "chat-think-peek truncate" }, first), icon("chevron-right", { size: 14, cls: "chat-caret" }))),
    () => el("div", { class: "chat-think-body" }, String(text || "")));
  }
  function statusIcon(status) {
    if (status === "running" || status === "pending" || status === "in_progress") return el("span", { class: "spinner chat-tool-spin", "aria-label": "运行中" });
    if (status === "error" || status === "failed") return icon("circle-x", { size: 15, cls: "chat-tool-bad", label: "失败" });
    return icon("circle-check", { size: 15, cls: "chat-tool-ok", label: "完成" });
  }
  // A tool call (§4): a short localized name (tool-format.js; the full name stays in its tooltip and the body), the
  // argument that matters as its title, and in the body the input readably (the command as code, other arguments
  // as key: value lines) and the output (an exec result's own text with 退出码 / 用时 / shell chips, JSON pretty).
  function toolNode(ev) {
    const shown = toolDisplay(ev);
    const output = ev.output === undefined || ev.output === null ? "" : String(ev.output);
    const input = formatToolInput(ev.input, { name: shown.tool });
    const images = toolImages(ev.images);   // §4: images in the result (validated raster data:, or "too large" stubs)
    const hasBody = !!(input.text || output || images.length);
    const title = shown.title;
    // the file a tool read or wrote (Read/Edit/Write: input.file_path; others: input.path) can be opened
    const file = shown.file && shown.file.length <= 1024 ? shown.file.trim() : "";
    const titleNode = file
      ? fileSpan({ path: file, text: title || baseName(file), code: false, line: null }, null, fileTarget(), "chat-tool-title truncate")
      : el("span", { class: "chat-tool-title truncate", title: shown.detail || title || null }, title);
    const nameTip = shown.inner ? `${shown.raw} → ${shown.inner.raw}` : shown.raw;
    const summary = el("summary", {}, statusIcon(ev.status),
      el("span", { class: "chat-tool-name", title: nameTip, "aria-label": `${shown.label}（${nameTip}）` }, shown.label),
      titleNode,
      ev.status === "error" ? el("span", { class: "chat-tool-flag" }, "失败") : null,
      hasBody ? icon("chevron-right", { size: 14, cls: "chat-caret" }) : null,
      // the images stay visible under the one-line row while it is collapsed (a second line of the summary)
      images.length ? el("span", { class: "chat-tool-thumbs" }, images.map((image, i) => toolImage(image, shown, i, "thumb"))) : null);
    return lazyDetails(el("details", { class: `chat-tool ${hasBody ? "" : "no-body"} ${images.length ? "has-images" : ""}`, dataset: { status: ev.status || "ok" } }, summary),
      hasBody ? () => toolBody(ev, shown, input, output, images) : null);
  }
  /** One image of a tool result: a thumbnail (in the row) or a larger view (in the body); a click opens it full size.
   *  A stub says it was too large; with 显示图片 off a one-line placeholder shows it on click. */
  function toolImage(image, shown, i, size) {
    if (image.omitted) return el("span", { class: "chat-tool-omitted" }, icon("image", { size: 13 }), image.text);
    const title = `${shown.label}${shown.title ? ` · ${shown.title}` : ""} · 图片 ${i + 1}`;
    const make = () => {
      const img = el("img", { class: `chat-tool-img ${size}`, src: image.src, alt: title, title: `${title}（点击查看大图）`, tabindex: "0", draggable: "false" });
      const open = (event) => { event.preventDefault(); event.stopPropagation(); showImageModal(image.src, title); };
      img.addEventListener("click", open);
      img.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") open(event); });
      return img;
    };
    return view.showImages ? make() : imagePlaceholder(make, title);
  }
  function toolBody(ev, shown, input, output, images = []) {
    const out = output ? formatToolOutput(output, { name: shown.tool, exitCode: ev.exit_code }) : null;
    const inputNode = input.blocks.length || input.fields.length
      ? el("div", { class: "chat-tool-args" },
        input.fields.length ? el("dl", { class: "chat-tool-fields" }, input.fields.flatMap(([key, value]) => [el("dt", {}, key), el("dd", {}, value)])) : null,
        input.blocks.map((b) => el("div", { class: "chat-tool-block" }, b.label ? el("div", { class: "chat-tool-block-label" }, b.label) : null,
          el("pre", { class: "chat-tool-input" }, b.text))))
      : null;
    return el("div", { class: "chat-tool-body" },
      inputNode,
      out ? el("div", { class: "chat-tool-result" },
        // red: only the chip that says it failed (a non-zero 退出码, 出错), never the shell name or the time
        out.meta.length ? el("div", { class: "chat-tool-meta" }, out.meta.map((m, i) => el("span", { class: `chat-tool-chip ${i === out.badChip ? "bad" : ""}` }, m))) : null,
        out.text ? el("pre", { class: `chat-tool-output ${out.json ? "json" : ""}` }, out.text) : el("div", { class: "faint xs" }, "没有输出"))
        : images.length ? null : el("div", { class: "faint xs" }, ev.status === "running" ? "等待输出…" : "没有输出"),
      images.length ? el("div", { class: "chat-tool-images" }, images.map((image, i) => toolImage(image, shown, i, "full"))) : null,
      // nothing is lost: the full tool name and the arguments exactly as the Agent sent them
      el("details", { class: "chat-tool-raw" }, el("summary", {}, "原始调用"),
        el("div", { class: "chat-tool-raw-name mono" }, shown.raw, shown.server ? el("span", { class: "faint" }, `（${shown.server}）`) : null),
        input.text ? el("pre", {}, input.text) : null));
  }
  /** The device of a remote file_change (§4: `device` is the device's gateway id when the run device knew the
   *  workspace handle -- then `device_name` too -- else the call's workspace id or a device hint): {name, id} -- id
   *  only when it is a device this console knows, so its file can be opened through that device. */
  function remoteDevice(hint, label) {
    const id = typeof hint === "string" ? hint.trim() : "";
    const given = typeof label === "string" ? label.trim() : "";
    if (!id) return { name: given || "远程设备", id: null };
    const known = targetOf(id) || S.devices.find((d) => d.id === id || (d.gid && d.gid === id));
    if (known) return { name: known.name || given || id, id: known.gid && known.gid === id ? known.gid : known.id };
    const name = knownName(id);
    if (name || given) return { name: name || given, id };
    // a workspace handle of another use_device (32 hex): not a device name, so no hex stub
    return { name: /^[0-9a-f]{32}$/i.test(id) ? "远程设备" : id.length > 24 ? `${id.slice(0, 12)}…` : id, id: null };
  }
  function fileNode(ev) {
    const { add, del } = diffStats(ev.diff);
    const kind = { add: ["新增", "ok"], delete: ["删除", "bad"], edit: ["修改", "info"] }[ev.kind] || ["修改", "info"];
    const path = typeof ev.path === "string" ? ev.path : "";
    // an edit an Agent Nexus device tool made (edit_file / file_write / patch_file through the gateway): the device
    // first; its path is that device's, so it opens through that device (never as a file of the run device), if known
    const remote = ev.remote === true ? remoteDevice(ev.device, ev.device_name) : null;
    const target = remote ? (remote.id ? { device: remote.id, base: null } : null) : fileTarget();
    return lazyDetails(el("details", { class: `chat-tool chat-file ${remote ? "remote" : ""}` },
      el("summary", {}, xicon("file-diff", { size: 15, cls: "faint" }),
        el("span", { class: `chat-file-kind tone-${kind[1]}` }, kind[0]),
        remote ? el("span", { class: "chat-file-device truncate", title: ev.device ? `经网关修改 · ${ev.device_name ? `${ev.device_name} · ` : ""}${ev.device}` : "经网关修改" }, icon("monitor", { size: 12 }), remote.name) : null,
        path && ev.kind !== "delete" && path.length <= 1024 && target
          ? fileSpan({ path: path.trim(), text: path, code: true, line: null }, null, target, "chat-tool-title truncate")
          : el("span", { class: "chat-tool-title mono truncate", title: path }, path),
        ev.diff ? el("span", { class: "chat-file-stat" }, el("span", { class: "add" }, `+${add}`), el("span", { class: "del" }, `−${del}`)) : null,
        ev.diff ? el("span", { class: "chat-file-toggle" }, "查看改动", icon("chevron-right", { size: 14, cls: "chat-caret" })) : null)),
    ev.diff ? () => el("div", { class: "chat-tool-body" }, diffView(ev.diff)) : null);
  }
  /** The approval card's tool name: short like a tool row's, the full name in its tooltip. */
  function approvalName(ev) {
    if (!ev.tool) return el("span", { class: "chat-tool-name" }, "");
    const shown = toolDisplay({ name: ev.tool });
    return el("span", { class: "chat-tool-name", title: shown.raw }, shown.label);
  }
  function approvalNode(ev) {
    const state = ev.state || "pending";
    if (state !== "pending") {
      const allowed = state === "allowed";
      // a project turn with full access allowed it itself (docs/projects.md §8.2), or the run is in 完全信任 and
      // allowed what the CLI still asked (docs/agent-chat.md §5): done, nothing to answer
      const byProject = allowed && ev.auto && ev.by === "project";
      const byFull = allowed && ev.auto && ev.by === "full";
      return el("div", { class: `chat-approval done ${allowed ? "allowed" : "denied"} ${byProject ? "by-project" : ""} ${byFull ? "by-full" : ""}` },
        icon(allowed ? "circle-check" : "circle-x", { size: 15 }),
        el("span", {}, byProject ? "已由项目自动允许" : byFull ? "完全信任，已自动允许" : allowed ? (ev.remembered ? "已总是允许" : "已允许") : ev.timeout ? "超时未批准，已拒绝" : "已拒绝"),
        approvalName(ev),
        el("span", { class: "chat-tool-title truncate" }, ev.summary || ""));
    }
    const canRemember = ev.remember === true || (Array.isArray(ev.options) && ev.options.some((o) => /always/.test(o.kind || o)));
    const answer = async (allow, remember, button) => {
      card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      button.prepend(el("span", { class: "spinner" }));
      try {
        await call("agent_run_answer", { rid: S.rid, approval_id: ev.id, allow, remember: !!remember });
        ingest({ type: "approval", id: ev.id, state: allow ? "allowed" : "denied", remembered: !!remember });
      } catch (error) {
        toast(error.message, { type: "bad", title: "没有送达" });
        card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
        button.querySelector(".spinner")?.remove();
      }
    };
    const card = el("div", { class: "chat-approval", role: "group", "aria-label": "需要批准" },
      el("div", { class: "chat-approval-head" }, xicon("shield-alert", { size: 16 }),
        el("span", { class: "strong" }, "需要你的批准"),
        approvalName(ev)),
      ev.summary ? el("pre", { class: "chat-approval-cmd" }, ev.summary) : null,
      ev.reason ? el("p", { class: "small muted" }, ev.reason) : null,
      el("div", { class: "chat-approval-actions" },
        el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: (e) => answer(true, false, e.currentTarget) }, "允许"),
        canRemember ? el("button", { class: "btn btn-sm", type: "button",
          title: ev.remember_scope === "command" ? "本次对话里完全相同的命令不再询问（别的命令仍会询问）"
            : ev.remember_scope === "tool" ? `本次对话里 ${ev.tool ? toolDisplay({ name: ev.tool }).label : "这个工具"} 不再询问` : "按 Agent 自己的规则记住这类操作",
          onclick: (e) => answer(true, true, e.currentTarget) }, ev.remember_scope === "command" ? "总是允许此命令" : "总是允许") : null,
        el("button", { class: "btn btn-sm btn-ghost", type: "button", onclick: (e) => answer(false, false, e.currentTarget) }, "拒绝"),
        el("span", { class: "chat-approval-hint" }, S.rid ? "10 分钟内不回应会自动拒绝" : "")));
    return card;
  }
  function normalizeAsk(ask) {
    return { ...ask, type: "ask", ask_id: ask.ask_id || ask.id, title: ask.title || ask.question || "", state: ask.state || "open" };
  }
  function askNode(ask) {
    const card = el("div", { class: "chat-ask", role: "group", "aria-label": "Agent 的提问" },
      el("div", { class: "chat-ask-head" }, icon("circle-question-mark", { size: 16 }), el("span", { class: "chat-ask-kicker" }, "Agent 在问你"),
        ask.from ? el("span", { class: "chat-ask-from truncate", title: ask.from }, ask.from) : null),
      el("div", { class: "chat-ask-title" }, ask.title),
      ask.context ? el("div", { class: "chat-ask-context" }, renderMarkdown(ask.context, { externalImages: !!api.externalImages })) : null);
    if (ask.state !== "open") {
      const ans = ask.answer;
      const text = typeof ans === "string" ? ans : ans?.text || ans?.choice || (ans?.choices || []).join("、") || "";
      card.classList.add("answered");
      card.append(el("div", { class: "chat-ask-answer" }, icon("check", { size: 14 }), el("span", {}, ask.state === "answered" ? "已回答" : "已关闭"), text ? el("strong", {}, text) : null));
      return card;
    }
    const options = Array.isArray(ask.options) ? ask.options.map((o) => (typeof o === "string" ? o : o.label || o.value)) : [];
    if (ask.recommended && options.includes(ask.recommended)) options.sort((a, b) => (b === ask.recommended) - (a === ask.recommended));
    const multi = ask.kind === "multi";
    const chosen = new Set();
    const optionButtons = options.map((value) => el("button", { class: "chat-opt", type: "button", "aria-pressed": "false",
      onclick: (event) => {
        const btn = event.currentTarget;
        if (!multi) { chosen.clear(); optionButtons.forEach((b) => b.setAttribute("aria-pressed", "false")); }
        if (chosen.has(value)) { chosen.delete(value); btn.setAttribute("aria-pressed", "false"); } else { chosen.add(value); btn.setAttribute("aria-pressed", "true"); }
        submit.disabled = !chosen.size && !other.value.trim();
      } }, value, value === ask.recommended ? el("span", { class: "chat-opt-rec" }, "推荐") : null));
    const other = el("input", { class: "input chat-sm", placeholder: options.length ? "或者直接写下你的回答" : "你的回答", "aria-label": "回答",
      oninput: () => { submit.disabled = !chosen.size && !other.value.trim(); },
      onkeydown: (event) => { if (event.key === "Enter" && !event.isComposing && !submit.disabled) { event.preventDefault(); submit.click(); } } });
    const submit = el("button", { class: "btn btn-sm btn-primary", type: "button", disabled: true, onclick: async () => {
      const text = other.value.trim();
      const answer = text ? { text } : multi ? { choices: Array.from(chosen) } : { choice: Array.from(chosen)[0] };
      submit.disabled = true;
      try {
        const result = await api.answerAsk(ask.ask_id, answer);
        if (result?.error) throw new Error(result.error);
        ingest({ ...ask, state: "answered", answer });
        refreshAsks();
        // only promise what happens (mailbox.ask_answer `reaches`): a client without agent_mail/1 gets no turn
        const said = result?.reaches === "next_call" ? "已回答；Agent 下次调用工具时才看到（这台设备的客户端版本较旧）"
          : result?.reaches === "offline" ? "已回答，Agent 的设备上线后会收到" : "已回答，Agent 会继续";
        toast(result?.already ? "已经有人回答过了" : said, { type: result?.already ? "warn" : "ok", timeout: result?.reaches === "next_call" ? 5000 : 2000 });
      } catch (error) {
        submit.disabled = false;
        toast(error.message || "回答没有送达", { type: "bad" });
      }
    } }, "回答");
    card.classList.toggle("waiting", !!ask.waiting);
    card.append(
      options.length ? el("div", { class: "chat-opts", role: multi ? "group" : "radiogroup" }, optionButtons) : null,
      el("div", { class: "chat-ask-reply" }, other, submit),
      askWaitLine(ask));
    return card;
  }
  // `waiting`: the gateway knows the asker is waiting right now (a blocking ask_user still in its wait, or a device
  // polling for the answer); `blocking` only says how it was asked, and after the wait the answer arrives as mail,
  // which the run's device starts as a new turn of this chat (docs/agent-chat.md §10)
  function askWaitLine(ask) {
    return el("div", { class: "chat-ask-wait", role: "status" }, ask.waiting ? el("span", { class: "chat-live", "aria-hidden": "true" }) : null,
      ask.waiting ? "Agent 正在等你回答" : "回答后会以邮件发给 Agent，并接着这个对话开始新的一轮");
  }
  function mailNode(ev) {
    // a file the Agent sent (send_file, kind "file"): the preview / card instead of a mail body; the caption is its body
    const file = ev.kind === "file" ? fileMessageNode(ev, { showImages: view.showImages, deviceName: targetName }) : null;
    const body = file ? "" : String(ev.body || "");
    const long = body.length > 600;
    const bodyNode = el("div", { class: `chat-mail-body ${long ? "clamped" : ""}` },
      messageBody(body, { externalImages: !!api.externalImages, hideImages: !view.showImages }));
    return el("div", { class: `chat-mail ${file ? "chat-mail-file" : ""}` },
      el("div", { class: "chat-mail-head" }, file ? xicon("paperclip", { size: 15 }) : icon("mail", { size: 15 }),
        el("span", { class: "mono small" }, ev.from || ""), el("span", { class: "faint xs" }, "→ 你"),
        el("span", { class: "spacer" }), el("span", { class: "faint xs" }, ev.t ? relTime(ev.t) : "")),
      ev.subject ? el("div", { class: "chat-mail-subject" }, ev.subject) : null,
      file,
      body ? bodyNode : null,
      long ? el("button", { class: "btn btn-ghost btn-sm chat-mail-more", type: "button", onclick: (e) => { bodyNode.classList.remove("clamped"); e.currentTarget.remove(); } }, "展开全文") : null);
  }
  function noticeNode(text) {
    const first = text.split("\n")[0];
    const more = text.length > first.length || first.length > 90;
    if (!more) return el("div", { class: "chat-notice" }, icon("info", { size: 13 }), el("span", { class: "chat-notice-text" }, first));
    return el("details", { class: "chat-notice" },
      el("summary", {}, icon("info", { size: 13 }), el("span", { class: "chat-notice-text truncate" }, first), icon("chevron-right", { size: 12, cls: "chat-caret" })),
      el("pre", { class: "chat-notice-body" }, text));
  }

  function renderUsage() {
    const view = usageView(S.usage);
    usageNode.hidden = !view;
    if (!view) { mount(usageNode); usageNode.removeAttribute("title"); usageNode.removeAttribute("aria-label"); return; }
    usageNode.className = `chat-usage ${view.tone} ${view.pct === null ? "count" : ""}`;
    usageNode.title = view.title;
    usageNode.setAttribute("aria-label", `上下文${view.title}`);
    mount(usageNode, view.pct === null ? el("span", { class: "chat-usage-num" }, tokenCount(S.usage.used)) : usageRing(view));
  }

  function turnEndNode(ev) {
    const usage = ev.usage || {};
    const parts = [];
    if (ev.state === "failed") parts.push("这一轮失败了");
    else if (ev.state === "stopped") parts.push("已停止");
    else parts.push("完成");
    if (usage.input) parts.push(`输入 ${compact(usage.input)}`);
    if (usage.output) parts.push(`输出 ${compact(usage.output)}`);
    if (usage.cost_usd) parts.push(`$${Number(usage.cost_usd).toFixed(usage.cost_usd < 0.01 ? 4 : 2)}`);
    return el("div", { class: `chat-turn-end ${ev.state}` }, el("span", {}, parts.join(" · ")));
  }

  function setRunState(state) {
    if (!state) return;
    const prev = S.runState;
    S.runState = state;
    const running = state === "starting" || state === "running";
    setWorking(running);
    if (prev !== state && ["done", "failed", "stopped", "idle"].includes(state) && ["starting", "running"].includes(prev)) {
      live.textContent = state === "failed" ? "这一轮失败了" : "这一轮已结束";
      refreshSessions();
      refreshRuns();
      const q = queue();
      if (q) { SQ.turnEnded(q, state); setTimeout(pumpQueue, 0); }
    } else if (prev !== state) renderSessions();  // the row's live dot follows the run
    if (prev !== state) renderComposer();
  }
  function setWorking(on) {
    working.hidden = !on;
    const waiting = waitingCount > 0;
    working.classList.toggle("waiting", waiting);
    const text = !on ? "" : waiting ? "等你回应后继续" : `${kindShort(S.kind, agentInfo())} ${S.runState === "starting" ? "正在启动…" : "正在工作…"}`;
    if (working.lastChild.textContent !== text) working.lastChild.textContent = text;
    syncTop();
  }

  async function refreshRuns() {
    try { S.runs = listOf(await call("agent_run_list", {}), "runs"); } catch { /* keep */ }
    renderSessions();
  }

  // ============================================================ sessions and runs

  // a run left (new chat, another session, the run closed): the chip goes back to the conversation's wanted mode --
  // the session's own remembered choice (full trust included, §5), else the window's default for a new chat; never a
  // mode adopted from that run alone
  function leaveRunPermission() { S.runPermission = null; fitPermission({ quiet: true }); }

  function newChat() {
    S.gen += 1;
    stopConversation();
    if (S.rid || S.session) clearAtts();   // uploaded for that conversation; a fresh chat stages its own
    Object.assign(S, { session: null, rid: null, cursor: 0, runState: "idle", sessionId: null, address: null, runModel: null, runEffort: null, runPermission: null, sessionEffort: null, relocateTo: null, project: null, convKey: `n:${++convSeq}`,
      sessionPermission: null, chosenPermission: null });
    leaveRunPermission();
    persist();
    clearStream();
    renderQueue();
    toggleSide(false);
    renderSessions(); renderWelcome(); renderComposer();
    input.focus();
  }

  async function openSession(s, { restoring = false } = {}) {
    S.gen += 1;
    const gen = S.gen;
    readingSession = gen;
    const needBinding = Boolean(api.sidebar && (s.ownership || Object.hasOwn(s, "source") ||
      (typeof S.device === "string" && S.device.startsWith("peer."))));
    stopConversation();
    if (S.rid || S.session?.id !== s.id) clearAtts();
    Object.assign(S, { session: s, rid: null, cursor: 0, runState: "idle", sessionId: s.id, address: s.address || null, kind: s.kind || S.kind, lastModel: "", runModel: null, runEffort: null, runPermission: null, sessionEffort: null, relocateTo: null, project: s.project || null, convKey: `s:${s.id}`,
      // the session's own choice as this window last knew it; the device's answer below is the word (§5)
      sessionPermission: S.permMemory[`${s.kind}:${s.id}`] || null, chosenPermission: null });
    leaveRunPermission();
    // the session's context comes back with it: a gateway session works on its device's folder again (its cwd is
    // only the run device's base then), a direct one on its folder -- a dead folder never becomes the next chat's
    adoptContext(s.context);
    // the run device's folder is the session's own in either mode (a gateway session's cwd is where its CLI ran):
    // going back to direct mode then resumes it where Claude keeps it, never in the previous chat's folder
    // (a session that ran in its own folder resumes there: no folder, never that folder as a "project")
    if (needBinding && !s.cwd) S.workdir = "";
    if (s.cwd && !s.cwd_missing) S.workdir = s.scratch || isHome(s.cwd) ? "" : s.cwd;
    fitPermission({ quiet: true });
    persist();
    clearStream();
    toggleSide(false);
    renderSessions(); renderBar(); renderComposer();
    welcome.hidden = true; stream.hidden = false;
    mount(stream, el("div", { class: "chat-history-loading" }, el("span", { class: "spinner" }), "读取会话记录…"));
    let events = [], result = {};
    try {
      result = await call("agent_session_read", { kind: s.kind, id: s.id, ...(api.sidebar ? { restore_workspace: true } : {}) });
      if (gen !== S.gen) return;
      readingSession = -1;
      if (result.resume_binding && typeof result.resume_binding === "object") {
        const binding = result.resume_binding;
        s = S.session = { ...s, ...binding, resumeBindingUnavailable: false };
        S.workdir = "";
        adoptContext(binding.context);
        if (binding.cwd && !binding.cwd_missing) S.workdir = binding.scratch || isHome(binding.cwd) ? "" : binding.cwd;
        persist(); renderBar();
      } else if (needBinding) {
        s = S.session = { ...s, resumeBindingUnavailable: true };
      }
      events = listOf(result, "events");
      if (result.address) S.address = result.address;
      S.lastModel = result.model || "";   // the model the console last asked for in this session (§16.7)
      if (result.effort && result.kind) setEffort(result.kind, result.effort, { quiet: true, session: true });   // and its 思考强度
      // the device's word on the project (a session list from before it joined may not say)
      if (result.project !== undefined && gen === S.gen) { S.project = result.project || null; renderBar(); }
      // and on the owner's permission choice for this session, full trust included (§5); a device gate lowering it
      // is said on the chip (and once as a notice), never silently
      if (PERMISSION_LABEL[result.permission] && gen === S.gen && !S.project) { S.sessionPermission = result.permission; persist(); }
      if (gen === S.gen) { fitPermission({ quiet: false }); renderBar(); }
    } catch (error) {
      if (gen !== S.gen) return;
      readingSession = -1;
      if (needBinding) S.session = { ...s, resumeBindingUnavailable: true };
      if (restoring && error.code === "not_found") {
        // the remembered session is gone (deleted): forget it and start fresh, without an error
        Object.assign(S, { session: null, sessionId: null, address: null });
        persist(); clearStream(); renderSessions(); renderWelcome(); renderComposer();
        return;
      }
      mount(stream, el("div", { class: "chat-error" }, icon("circle-alert", { size: 16 }), el("div", {}, `读不到这个会话的记录：${error.message}。${canResume(s.kind) ? "仍然可以发消息续接。" : ""}`)));
      renderComposer();
      return;
    }
    if (gen !== S.gen) return;
    mount(stream);
    const run = runFor(s);
    const since = run && Number(run.started_at) ? toSeconds(run.started_at) : null;
    beginBulk();
    try {
      for (const ev of events) if (!since || !ev.t || toSeconds(ev.t) < since) ingest(ev, { history: true });
    } finally { endBulk(); }
    if (result.note) stream.append(el("div", { class: "chat-history-mark" }, el("span", {}, result.note)));
    else if (!events.length && !run) stream.append(el("div", { class: "chat-history-mark" }, el("span", {}, "这条会话还没有可显示的记录")));
    if (events.length) stream.append(el("div", { class: "chat-history-mark" }, el("span", {}, "以上是历史记录")));
    if (s.cwd_missing) stream.append(el("div", { class: "chat-error", "data-cwd-gone": "" }, icon("circle-alert", { size: 16 }),
      el("div", {}, canRelocate(s.kind)
        ? `这个会话的工作目录 ${shortPath(s.cwd)} 在 ${deviceName()} 上已经不存在。可以选择新目录续接（还是同一个会话，原记录不动），或者在其他目录新开对话。`
        : `这个会话的工作目录 ${shortPath(s.cwd)} 在 ${deviceName()} 上已经不存在。${kindShort(s.kind, agentInfo(s.kind))} 的会话和它的目录绑定，换目录没法续接；可以看记录，或者在其他目录新开对话。`)));
    else if (!canResume(s.kind)) stream.append(el("div", { class: "chat-history-mark" }, el("span", {}, `${kindLabel(s.kind)} 不支持续接已有会话：以上记录只能查看，发消息会开一个新对话`)));
    if (run) attachRun(run, { keep: true });
    else { renderComposer(); renderWelcome(); showQueue(); }
    if (S.address) startConversation();
    scrollToEnd(true);
  }

  function attachRun(run, { keep = false } = {}) {
    if (!keep) {
      S.gen += 1;
      stopConversation();
      clearStream();
      if (S.rid !== run.rid) clearAtts();
      Object.assign(S, { session: S.sessions.find((x) => x.id === run.session_id) || null, sessionId: run.session_id || null, convKey: `r:${run.rid}` });
      S.project = S.session?.project || null;
    }
    if (run.project !== undefined) S.project = run.project || null;
    Object.assign(S, { rid: run.rid, cursor: 0, runState: run.state || "running", kind: run.kind || S.kind, address: run.address || S.address,
      runModel: run.model !== undefined ? run.model || "" : null, runEffort: run.effort !== undefined ? run.effort || "" : null,
      runPermission: PERMISSION_LABEL[run.permission] ? run.permission : null });
    // the run's word on the session's choice (§5): the device's own record of the owner's choice (permission_chosen);
    // an older device names only the run's mode, which is then taken as the choice
    if (!S.project) {
      if (PERMISSION_LABEL[run.permission_chosen]) S.sessionPermission = run.permission_chosen;
      else if (run.permission_chosen === undefined && S.runPermission) S.sessionPermission = S.runPermission;
    }
    // the chip: the run's mode, or the session's choice when that differs (sent with the next message); a choice the
    // device's gate runs lower is shown as such (fitPermission)
    if (S.runPermission) fitPermission({ quiet: true });
    // the open run's 思考强度 is the one the chip shows (a change applies from its next turn)
    if (run.effort !== undefined && S.kind) setEffort(S.kind, run.effort || "", { quiet: true, session: true });
    if (run.context) adoptContext({ ...run.context, name: run.context.name || run.context_device });
    else if (run.mode === "direct") adoptContext(null);
    else if (run.mode === "gateway") {
      // an older AgentHub names the gateway run's device and folder but not the context: find the device by name,
      // else keep a gateway context already shown, else show the run device's folder (sends go to the run anyway)
      const t = run.context_device && run.context_workdir ? targets().find((x) => x.name === run.context_device || x.id === run.context_device) : null;
      if (t) adoptContext({ mode: "gateway", device: t.id, workdir: run.context_workdir, name: t.name });
      else if (!gatewayCtx()) adoptContext(null);
    }
    if (run.workdir) S.workdir = run.scratch || isHome(run.workdir) ? "" : run.workdir;
    toggleSide(false);
    renderSessions(); renderBar(); renderComposer(); renderWelcome();
    setWorking(["starting", "running"].includes(S.runState));
    showQueue();
    persist();
    if (S.address) startConversation();
    poll(run.rid, S.gen);
  }

  async function poll(rid, gen) {
    let failures = 0;
    while (alive() && gen === S.gen && S.rid === rid) {
      const nap = asleep();
      if (nap) { await nap; continue; }
      let result;
      try {
        result = await call("agent_run_read", { rid, cursor: S.cursor, wait: 20 });
        failures = 0;
      } catch (error) {
        if (!alive() || gen !== S.gen) return;
        if (["not_found", "unknown_run", "closed"].includes(error.code)) {
          S.rid = null;
          leaveRunPermission();
          setRunState("idle");
          renderBar();
          put(null, el("div", { class: "chat-turn-end" }, el("span", {}, "对话进程已关闭；再发消息会续接这个会话")), { type: "status" });
          queueClosed();
          renderComposer();
          return;
        }
        failures += 1;
        if (failures === 3) toast(`和 ${deviceName()} 的连接不稳定，正在重试…`, { type: "warn" });
        await sleep(Math.min(10000, 1500 * failures));
        continue;
      }
      if (!alive() || gen !== S.gen || S.rid !== rid) return;
      if (result.commands && typeof result.commands === "object") { slashLive.set(rid, { type: "commands", ...result.commands }); slash.refresh(); }
      for (const ev of result.events || []) ingest(ev);
      if (Number.isFinite(result.cursor)) S.cursor = result.cursor; else S.cursor += (result.events || []).length;
      if (result.dropped) put(null, el("div", { class: "chat-turn-end" }, el("span", {}, `有 ${result.dropped} 条较早的事件没有保留`)), { type: "status" });
      if (result.state) setRunState(result.state);
      if (result.state === "closed") { S.rid = null; leaveRunPermission(); queueClosed(); renderBar(); renderComposer(); return; }
      if (!(result.events || []).length && !result.state) await sleep(300);
    }
  }

  let slashBusy = false;
  /** a queued message was put back while a slash command was awaited: the queue goes on once that is done */
  let pumpAfterSlash = false;
  /** Enter / the box's button: sends what is written, or queues it while a turn runs (§21). */
  async function send() {
    const text = input.value.trim();
    const items = liveAtts();
    if (!text && !items.length) return;
    try {
      if (["starting", "running"].includes(S.runState)) {
        // the console's own commands (本地: /stop, /model…) and unavailable ones run now; only a model turn waits
        const route = text.startsWith("/") ? routeCommand(text, slash.catalog()) : null;
        if (!route || !["local", "unsupported"].includes(route.type)) { enqueueInput(text, items); return; }
        if (slashBusy) return;
        slashBusy = true;
        let routed;
        try { routed = await slashRoute(text, { typed: true }); } finally { slashBusy = false; }
        if (routed) enqueueInput(input.value.trim(), liveAtts());   // the refreshed catalog made it a message
        return;
      }
      return await submit(text, items, { typed: true });
    } finally {
      if (pumpAfterSlash && !slashBusy) { pumpAfterSlash = false; setTimeout(pumpQueue, 0); }
    }
  }

  /** Sends one message: `typed` (from the box: cleared now, put back if it fails) or a queued one (`queued`). */
  async function submit(text, items, { typed = false, queued = null } = {}) {
    // a slash command (§20): handled here (本地 / 不可用), or sent as typed, or with its template to expand; a
    // second Enter while its catalog or preview is awaited sends nothing
    if (slashBusy) { if (queued) { requeue(queued, ""); pumpAfterSlash = true; } return; }
    let routed = { text };
    if (text.startsWith("/")) {
      slashBusy = true;
      try { routed = await slashRoute(text, { typed }); } finally { slashBusy = false; }
    }
    if (!routed) { if (queued) setTimeout(pumpQueue, 0); return; }   // handled here: no turn, the next one may go
    text = routed.text;
    const command = routed.command || null;
    // the command's route was awaited: a turn may have started meanwhile (another window): it waits in the queue
    if (["starting", "running"].includes(S.runState)) { if (queued) requeue(queued, ""); else enqueueInput(input.value.trim(), liveAtts()); return; }
    const blocked = blockedReason();
    if (blocked && (!S.rid || peerModel())) { toast(blocked.text, { type: "warn" }); if (queued) requeue(queued); return; }
    if (items.some((item) => item.state === "up")) { toast("附件还在上传，传完再发", { type: "info", timeout: 2200 }); return; }
    if (items.some((item) => item.state === "err")) { toast("有附件没传上去：先移除它，或者重新添加", { type: "warn" }); return; }
    if (!(await modelCheckBeforeSend())) { if (queued) requeue(queued); return; }
    let promptSetup = {};
    if (!S.rid) {
      const gen = S.gen;
      try { promptSetup = await promptForOpen(); }
      catch (error) { if (queued) requeue(queued); toast(error.message, { type: "warn" }); return; }
      if (gen !== S.gen || !alive()) { if (queued) requeue(queued); return; }
    }
    const files = items.map((item) => ({ path: item.path, name: item.stored || item.name, size: item.size, mime: item.mime }));
    const staged = items.some((item) => item.where?.stage) ? att.stage : null;
    const relocate = !S.rid && S.session?.cwd_missing && S.relocateTo ? S.relocateTo : null;
    if (typed) {
      clearInput();
      att.items = [];   // sent with this message (kept on the device in the run's folder); back below if it fails
      renderAtts();
    }
    pendingUser.push(text);
    const sentKey = command ? `u${seqKey++}` : null;
    const sentEntry = put(sentKey, userNode(text, files), { type: "user", text, attachments: files });
    const showExpanded = (result) => {   // the template's text under the bubble ("/name args" is what was typed)
      if (sentKey && result?.expanded) put(sentKey, () => userNode(text, files, result.expanded), { type: "user", text, attachments: files, expanded: result.expanded });
    };
    renderWelcome();
    scrollToEnd(true);
    setRunState("starting");
    let askedPermission = null;
    try {
      const model = modelChoosable(agentInfo(), S.kind) ? currentModel() : "";
      const effort = modelChoosable(agentInfo(), S.kind) ? currentEffort() : "";
      if (S.rid) {
        const sendParams = { rid: S.rid, prompt: text };
        if (command) sendParams.command = command;
        if (files.length) { sendParams.attachments = files.map((f) => f.path); if (staged) sendParams.stage = staged; }
        if (model !== (S.runModel || "") && modelChoosable(agentInfo(), S.kind)) sendParams.model = model;
        // the 思考强度 like the model: only a change is sent ("" = back to the default); an older device ignores it
        if (S.runEffort !== null && effort !== (S.runEffort || "")) sendParams.effort = effort;
        // the permission like the model: a mode changed on the chip switches the run from this message on (§5)
        // (the chip is the session's own choice, full trust included (§5); a mode the device's gate lowers goes as
        // `permission_wanted`, so the session keeps the owner's choice)
        // a project member's run keeps the project's permission: no switch (and no restart) when the owner writes in it
        if (!S.project && S.runPermission && S.permission !== S.runPermission) sendParams.permission = askedPermission = S.permission;
        if (sendParams.permission !== undefined && S.permissionCapped) sendParams.permission_wanted = S.permissionCapped;
        const sent = await call("agent_run_send", sendParams);
        showExpanded(sent);
        if (sendParams.model !== undefined) S.runModel = model;
        if (sendParams.effort !== undefined) S.runEffort = effort;
        if (sendParams.permission !== undefined) {
          // the mode the run really uses now (a mode the CLI lacks falls back); an older device ignores the switch
          if (sent?.permission) S.runPermission = sent.permission;
          else toast("这台设备的版本不能在对话中切换权限：新开对话时生效", { type: "info", timeout: 3600 });
          if (S.permission !== S.runPermission) { S.permission = S.runPermission; renderBar(); }
          // sent: the session's choice now (the device keeps it too)
          S.chosenPermission = null;
          if (sent?.permission) rememberSessionPermission(sent.permission_chosen || S.permissionCapped || sent.permission);
        }
        else if (S.chosenPermission && S.chosenPermission === S.runPermission) {
          // picked here and already the run's mode: nothing to switch, still the session's choice from now on
          S.chosenPermission = null; rememberSessionPermission(S.runPermission);
        }
      } else {
        const params = {
          // gateway mode: the folder is the other device's; the CLI starts in the session's own folder when resuming
          // (Claude keys its sessions by folder), else in the run device's home (the hub's default)
          // the chip is the session's own choice (§5), full trust included; a mode the device's gate lowers goes as
          // `permission_wanted`; `permission_explicit`: changed here, so it may also switch a run that already exists
          // (another window's) -- a window that merely opened the session never lowers that run
          kind: S.kind, from_chat: true, workdir: peerModel() ? "" : relocate || (gatewayCtx() ? S.session?.cwd || "" : S.workdir), prompt: text,
          permission: S.project ? "ask" : S.permission, ...promptSetup,
          permission_wanted: !S.project && S.permissionCapped ? S.permissionCapped : undefined,
          // false (not left out): the device then prefers the session's stored choice over this chip, which may be
          // stale (another device chose since); an older console sends neither and keeps its chip
          permission_explicit: S.project ? undefined : !!S.chosenPermission,
          resume_id: (S.session ? canResume(S.session.kind) : canResume(S.kind)) ? (S.session?.id || S.sessionId || undefined) : undefined,
          title: S.session ? sessionTitle(S.session) : text.replace(/\s+/g, " ").slice(0, 80),
          context: gatewayCtx() ? { mode: "gateway", device: S.context.device, workdir: S.context.workdir } : { mode: "direct" },
          model: model || undefined,
          effort: effort || undefined,
        };
        if (files.length) { params.attachments = files.map((f) => f.path); if (staged) params.stage = staged; }
        if (command) params.command = command;
        const result = await call("agent_run_open", params);
        showExpanded(result);
        if (staged) { att.stage = null; att.stageKey = null; }   // the stage folder is the run's now (or its files moved there)
        if (result.attached) {  // the session already runs (another tab / console): follow that run instead
          toast(result.note || "这个会话已经在另一个窗口运行，已切换到那个对话", { type: "info", timeout: 3200 });
          refreshRuns();
          attachRun({ ...result, kind: S.kind, workdir: S.workdir, state: result.state });
          return;
        }
        S.rid = result.rid;
        if (S.rid && !result.attached) ownRuns.add(JSON.stringify([S.device, S.rid]));
        S.cursor = 0;
        S.runModel = result.model || model || "";
        S.runEffort = result.effort !== undefined ? result.effort || "" : effort;
        S.runPermission = PERMISSION_LABEL[result.permission] ? result.permission : S.permission;
        if (S.runPermission !== S.permission) { S.permission = S.runPermission; renderBar(); }   // a mode the CLI lacks fell back
        // what the session runs with is the owner's choice for it from now on (§5; remembered once its id is known)
        if (!S.project) { S.sessionPermission = PERMISSION_LABEL[result.permission_chosen] ? result.permission_chosen : S.permissionCapped || S.runPermission; S.chosenPermission = null; }
        if (relocate && S.session) {
          // the session lives in the new folder now (the device lists it there too): no longer "目录已不存在"
          Object.assign(S.session, { cwd: relocate, cwd_missing: false });
          S.relocateTo = null;
          const gone = stream.querySelector("[data-cwd-gone]");
          if (gone) gone.replaceWith(el("div", { class: "chat-history-mark" }, el("span", {}, `在 ${shortPath(relocate)} 续接（原目录已不存在，原记录保持不变）`)));
          toast(`已在 ${shortPath(relocate)} 续接这个会话`, { type: "ok", timeout: 2600 });
          refreshSessions();
        }
        if (result.session_id) S.sessionId = result.session_id;
        if (result.address) { S.address = result.address; startConversation(); }
        persist();
        refreshRuns();
        poll(S.rid, S.gen);
      }
    } catch (error) {
      if (queued && error.code === "busy") {
        // The run's device started a turn first (the owner's answer arriving by mail, §10): this one waits for
        // that turn's end (its status event pumps the queue). The run IS busy: never "idle" here, or the queue
        // would send again at once and get "busy" again, round after round. Only when the poll already saw that
        // turn end is it sent again, once, a moment later.
        if (pendingUser.includes(text)) pendingUser.splice(pendingUser.indexOf(text), 1);
        if (S.runState === "starting") setRunState("running");
        if (sentEntry?.node?.isConnected) sentEntry.node.remove();
        else if (sentEntry) sentEntry.build = () => el("div", { hidden: true });
        requeue(queued, "");
        if (!isBusy()) setTimeout(pumpQueue, 1000);
        return;
      }
      setRunState("idle");
      if (pendingUser.includes(text)) pendingUser.splice(pendingUser.indexOf(text), 1);
      if (queued) requeue(queued);
      else if (items.length && !liveAtts().length) { att.items = items; renderAtts(); renderComposer(); }
      if (error.code === "command_changed") slashCache.clear();   // §20: listed again, and previewed again
      // a mode the device refuses (agents.allow_full_remote) or the CLI lacks: the chip goes back to the run's own
      if (askedPermission && S.runPermission && ["permission_disabled", "bad_permission", "permission_switch_unsupported"].includes(error.code)) { S.permission = S.runPermission; S.chosenPermission = null; renderBar(); renderComposer(); }
      if (error.data?.attached && error.data.rid && !S.rid) {
        attachRun({ rid: error.data.rid, kind: S.kind, workdir: S.workdir, state: "running", session_id: S.session?.id });
      }
      put(null, el("div", { class: "chat-error", role: "alert" }, icon("circle-alert", { size: 16 }),
        el("div", {}, el("div", { class: "strong" }, "没有发出去"), el("div", {}, error.message))), { type: "error" });
      if (!queued && !input.value) { input.value = text; autoGrow(); }
    }
  }
  function clearInput() { input.value = ""; autoGrow(); saveDraft(); }

  let stopping = false;
  async function stop() {
    if (!S.rid || stopping) return;
    stopping = true;
    renderComposer();
    try { await call("agent_run_stop", { rid: S.rid }); }
    catch (error) { toast(error.message, { type: "bad", title: "没能停止" }); }
    finally { stopping = false; renderComposer(); }
  }

  // ------------------------------------------------ §21: the send queue (in memory, per conversation)
  // One queue per conversation, reachable by each of its names (the run, the session, a new chat's own key): a
  // new chat's queue stays the same once its run and session have ids. Not kept across a reload.
  const queues = new Map();
  let convSeq = 0;
  S.convKey = `n:${convSeq}`;
  const queueKeys = () => [S.rid && `r:${S.rid}`, S.sessionId && `s:${S.sessionId}`, S.session?.id && `s:${S.session.id}`, S.convKey].filter(Boolean);
  function queue({ make = false } = {}) {
    const keys = queueKeys();
    let q = null;
    for (const key of keys) if (queues.has(key)) { q = queues.get(key); break; }
    if (!q && make) q = SQ.makeQueue();
    if (q) for (const key of keys) queues.set(key, q);
    return q;
  }
  const isBusy = () => ["starting", "running"].includes(S.runState);
  function enqueueInput(text, items) {
    if (items.some((item) => item.state === "up")) { toast("附件还在上传，传完再加入队列", { type: "info", timeout: 2200 }); return; }
    if (items.some((item) => item.state === "err")) { toast("有附件没传上去：先移除它，或者重新添加", { type: "warn" }); return; }
    SQ.enqueue(queue({ make: true }), { text, atts: items });
    clearInput();
    att.items = [];   // uploaded into the run's folder already: they go with the queued message
    renderAtts();
    renderQueue();
    renderComposer();
    live.textContent = "已加入队列";
  }
  /** A queued message that did not go out: back to the front, the queue paused (`why` "" = only back, not paused). */
  function requeue(item, why = "failed") {
    const q = queue({ make: true });
    if (why) SQ.putBack(q, item, why); else q.items.unshift(item);
    renderQueue();
  }
  /** Sends the next queued message when the run is idle and nothing waits for the owner. */
  function pumpQueue() {
    const q = queue();
    if (!q) return;
    if (slashBusy) { pumpAfterSlash = true; return; }
    const item = SQ.next(q, { busy: isBusy(), waiting: waitingCount });
    renderQueue();
    if (item) submit(item.text, item.atts, { queued: item });
  }
  function queueNow(item) {
    const q = queue();
    if (!q || !SQ.sendNow(q, item.key)) return;
    renderQueue();
    if (isBusy()) stop(); else pumpQueue();
  }
  function queueEdit(item) {
    const q = queue();
    if (!q || !SQ.take(q, item.key)) return;
    // back into the box: its text after what is there, its attachments with the box's own
    input.value = [input.value.trim(), item.text].filter(Boolean).join("\n");
    if (item.atts.length) { att.items = [...liveAtts(), ...item.atts]; renderAtts(); }
    autoGrow(); saveDraft();
    renderQueue();
    input.focus();
  }
  function queueDrop(item) {
    const q = queue();
    if (!q || !SQ.take(q, item.key)) return;
    for (const a of item.atts) dropAtt(a);
    renderQueue();
  }
  function queueResume() {
    const q = queue();
    if (!q) return;
    SQ.resume(q);
    pumpQueue();
  }
  function renderQueue() {
    const q = queue();
    const items = q ? q.items : [];
    queueRow.hidden = !items.length;
    const why = q?.paused ? (q.why === "failed" ? "上一轮失败" : q.why === "stopped" ? "已停止" : q.why === "away" ? "离开期间这一轮已结束" : q.why === "closed" ? "对话进程已关闭" : "") : "";
    mount(queueRow, q?.paused && items.length ? el("div", { class: "chat-queue-paused" }, icon("info", { size: 13 }),
      el("span", { class: "truncate" }, why ? `队列已暂停 · ${why}` : "队列已暂停"),
      el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => queueResume() }, icon("play", { size: 12 }), "继续")) : null,
    items.map((item, i) => {
      const text = SQ.preview(item) || (item.atts.length ? `${item.atts.length} 个附件` : "（空）");
      return el("div", { class: `chat-queue-item ${q.nowKey === item.key ? "now" : ""}`, role: "listitem" },
        el("span", { class: "chat-queue-n", "aria-hidden": "true" }, String(i + 1)),
        el("span", { class: "chat-queue-text truncate", title: item.text || text }, text),
        item.atts.length && item.text ? el("span", { class: "chat-queue-atts", title: `${item.atts.length} 个附件` }, xicon("paperclip", { size: 12 }), String(item.atts.length)) : null,
        el("button", { class: "btn btn-ghost btn-sm chat-queue-now", type: "button", disabled: q.nowKey === item.key, title: isBusy() ? "停止这一轮并马上发送这一条" : "马上发送这一条",
          onclick: () => queueNow(item) }, icon("send", { size: 12 }), el("span", {}, q.nowKey === item.key ? "即将发送" : "立即发送")),
        el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": `编辑：${text}`, title: "编辑（放回输入框）", onclick: () => queueEdit(item) }, icon("pencil", { size: 13 })),
        el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": `删除：${text}`, title: "删除", onclick: () => queueDrop(item) }, icon("trash", { size: 13 })));
    }));
    syncTop();
  }
  /** The run's process is gone: what waits for it is held until the owner says 继续 (the next send resumes). */
  function queueClosed() { const q = queue(); if (q) { SQ.pause(q, "closed"); renderQueue(); } }
  /** Another conversation is shown: its queue, paused when its run ended out of sight (how it ended is unknown). */
  function showQueue() {
    const q = queue();
    if (q && q.items.length && !isBusy() && !q.paused) SQ.pause(q, "away");
    renderQueue();
  }

  // --- ask_user / mail for this run's address (§10)
  function startConversation() {
    stopConversation();
    if (!S.address || !api.conversation) return;
    const gen = S.gen, address = S.address;
    const tick = async () => {
      if (!alive() || gen !== S.gen || S.address !== address) return;
      const nap = asleep();
      if (nap) { await nap; tick(); return; }
      try {
        const result = (await api.conversation(address)) || {};
        if (gen !== S.gen) return;
        for (const m of result.messages || []) {
          if (m.to && m.to !== "me" && !String(m.to).startsWith("me")) continue;
          if (m.ask_id) continue;
          ingest({ type: "mail", message_id: m.id || m.message_id, from: m.from_display || m.from, subject: m.subject, body: m.body, t: m.t || m.created_at,
            kind: m.kind || "", attachments: Array.isArray(m.attachments) ? m.attachments : undefined });
        }
        for (const a of result.asks || []) ingest({ ...a, type: "ask", t: a.t || a.created_at });
      } catch { /* the gateway may be unreachable (本机 + 云端断开): the chat still works */ }
      convTimer = setTimeout(tick, ["starting", "running"].includes(S.runState) ? 4000 : 12000);
    };
    tick();
  }
  function stopConversation() { clearTimeout(convTimer); convTimer = null; }

  // --- open asks of every mailbox address: the session list's 待回答 badges (§3). Every 15 s while the chat is
  // shown (none while the page is hidden or another page has the chat), right away after an answer; quiet on errors.
  const ASK_POLL_MS = 15000;
  let askTimer = null, askBusy = false, askAgain = false;
  function readOpenAsks() {
    if (typeof api.openAsks === "function") return api.openAsks();
    if (!api.conversation) return null;   // a transport without the owner's inbox
    // grouped per asker: every open ask counts (a plain list stops at 50); an older gateway answers {asks}
    return fetchJSON("/api/inbox/asks?state=open&group=from", { quiet: true });
  }
  async function refreshAsks() {
    clearTimeout(askTimer);
    askTimer = null;
    if (!alive()) return;
    // a read in flight may predate what asked for this one (an answer): read again right after it
    if (askBusy) { askAgain = true; return; }
    if (!isHidden() && root.isConnected) {
      askBusy = true;
      askAgain = false;
      try {
        const result = await readOpenAsks();
        if (!alive()) return;
        const next = askCounts(result?.counts || result?.asks);
        if (result && !result.error && !sameCounts(next, openAsks)) { openAsks = next; renderKinds(); renderSessions(); }
      } catch { /* the inbox may be unreachable (本机 + 云端断开): no badges then */ }
      finally { askBusy = false; }
      if (askAgain && alive()) { refreshAsks(); return; }
    }
    if (alive() && !askTimer) askTimer = setTimeout(refreshAsks, ASK_POLL_MS);
  }

  // ============================================================ lifecycle

  let destroyed = false;
  // `persistent` (the 对话 page, §16.2): the instance outlives its page -- detached from the document it keeps
  // its run and long-poll; otherwise it stops by itself once the container leaves the document.
  function alive() {
    if (destroyed) return false;
    if (!opts.persistent && !root.isConnected) { destroy(); return false; }
    return true;
  }

  // Hidden for more than PAUSE_HIDDEN_MS: the long-poll and the mailbox poll wait until the page is shown.
  // (The local console's desktop window reports its own visibility: window.__mcpmNativeVisible.)
  const isHidden = () => document.hidden || window.__mcpmNativeVisible === false;
  let hiddenSince = isHidden() ? Date.now() : 0;
  const wakers = [];
  function onVisibility() {
    // the working dots and the live dot pause while nobody sees them (a hidden desktop window still renders)
    root.classList.toggle("chat-bg", isHidden());
    if (isHidden()) { if (!hiddenSince) hiddenSince = Date.now(); return; }
    hiddenSince = 0;
    for (const wake of wakers.splice(0)) wake();
    refreshAsks();
  }
  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("mcpmvisibilitychange", onVisibility);
  root.classList.toggle("chat-bg", isHidden());
  /** A promise that resolves when the page is shown again, or null while polling may go on. */
  function asleep() {
    if (!hiddenSince || !isHidden() || Date.now() - hiddenSince < (opts.pauseAfter ?? PAUSE_HIDDEN_MS)) return null;
    return new Promise((resolve) => wakers.push(resolve));
  }

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    S.gen += 1;
    saveDraft();
    stopConversation();
    clearTimeout(askTimer);
    for (const entry of installs.values()) entry.watch?.stop();
    installs.clear();
    closePop();
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("mcpmvisibilitychange", onVisibility);
    for (const wake of wakers.splice(0)) wake();
  }

  /** The page put the (persistent) chat back into the document. */
  function attached() {
    if (destroyed) return;
    requestAnimationFrame(() => { chipsEdge(); if (stick) scrollToEnd(true); else jump.hidden = false; });
    if (!S.loading && S.device !== undefined) {
      refreshSessions(); refreshRuns(); refreshAsks();
      // back from Agent 设置 (a key set, models added or enabled there): the pickers and the composer re-read it
      // (re-probing the CLIs only when coming back from 设置密钥; else the device's cached probe is enough)
      refreshAgents({ fresh: apiBack }).then(() => agentMenu.refill?.());
      apiBack = false;
    }
  }
  /** The page took the chat out of the document (another page opened): menus close, the run goes on. */
  function detached() {
    closePop();
    saveDraft();
    if (root.classList.contains("side-open")) toggleSide(false);
  }

  renderAll();
  let ready = init(opts.want || {}).catch(() => {});
  refreshAsks();

  return {
    destroy, attached, detached,
    root,
    get ready() { return ready; },
    /** URL params after the first mount (#/chat?device=&kind=&session=…); they win over the current state. */
    apply(want) { ready = ready.then(() => applyWant(want)).catch(() => {}); return ready; },
    refresh: () => selectDevice(S.device),
    setDevice: (id) => selectDevice(id),
    newChat,
    get state() { return { device: S.device, kind: S.kind, workdir: S.workdir, rid: S.rid, session: S.session?.id || null, runState: S.runState, usage: S.usage }; },
    /** What the Overview's 对话 card lists: the runner device and its sessions / runs as last read. */
    snapshot() { return { device: S.device, devices: S.devices.slice(), sessions: S.sessions.slice(), runs: S.runs.slice(), loading: S.loading || S.sessionsState === "loading", error: S.deviceError || "" }; },
  };
}

export { kindMark as chatKindMark, kindShort as chatKindShort };
