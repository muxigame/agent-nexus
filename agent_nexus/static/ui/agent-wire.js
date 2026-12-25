// Wiring of the agent chat into the two consoles (docs/agent-chat.md §9, §11): the transport adapters
// ui/chat.js, ui/prompts.js and ui/agent-admin.js take, the "在终端登录" flow, and the sidebar page "Agent".
//
//   cloudAgentApi()  — the gateway console: /api/devices/{id}/agents/{op}; devices from /api/devices.
//   localAgentApi()  — the local console: 本机 → /api/agents/local/{op} (in process, works with the cloud
//                      disconnected); other devices → /api/agents/remote/{id}/{op} through the gateway.
//   loginHandler({local}) → onLogin(kind, device, command, info) for mountChat / mountCliManager.
//   agentPage(ctx, route, {api, local}) — tabs 提示词 / CLI / 存储 (+ agent-admin.js AGENT_PAGE_TABS, e.g. API)
//                      for one runner device. The chat itself is the 对话 page (ui/chat-page.js, §16.1).

import { el, mount, icon, fetchJSON, modal, copy, emptyState } from "./ui.js";
import { mountPromptEditor } from "./prompts.js";
import * as admin from "./agent-admin.js";
import { queueTerminalInput } from "./terminal.js";

const enc = encodeURIComponent;

/** POST an op; transport failures (4xx/5xx, network) come back as {error, code} like a handler's own error. */
async function post(path, params, signal) {
  try {
    // keepCache: the chat polls every few seconds; a POST must not throw away the cached device list
    const { from_chat, ...body } = params || {};
    const headers = path.endsWith("/agent_run_open") && from_chat === true ? { "X-ANX-Chat": "1" } : {};
    return await fetchJSON(path, { method: "POST", body, quiet: true, keepCache: true, headers, signal });
  } catch (error) {
    const data = error?.data;
    if (data && typeof data === "object" && data.error) return { error: String(data.error), code: data.code || `http_${error.status || 0}` };
    return { error: error?.message || "请求失败", code: error?.status ? `http_${error.status}` : "network" };
  }
}

function inboxCalls() {
  return {
    conversation: (address) => fetchJSON(`/api/inbox/conversation?address=${enc(address)}`, { quiet: true }),
    async answerAsk(id, answer) {
      try {
        return await fetchJSON(`/api/inbox/asks/${enc(id)}/answer`, { method: "POST", body: answer, quiet: true });
      } catch (error) {
        return { error: error?.message || "回答没有送达", code: error?.status ? `http_${error.status}` : "network" };
      }
    },
  };
}

/** Why a device of the gateway's list cannot run the chat ("" = it can). */
function deviceHint(device, locked) {
  if (device.revoked) return "已吊销";
  if (!device.online) return "离线";
  if (!device.agents) return "客户端过旧或未开放 Agent";
  if (locked) return "已锁定";
  return "";
}

/** What the chat's 目录 menu needs to offer a device's folders as a gateway context (§1, mode gateway):
 *  reachable = online on the gateway (even without agents/1: use_device works on any device), its registered
 *  workdirs, and whether its folders can be listed (files/1). */
function targetFacts(d, locked) {
  return { reachable: !!d.online && !d.revoked && !locked, workdirs: Array.isArray(d.workdirs) ? d.workdirs.filter((w) => w && w.path) : [],
    files: Array.isArray(d.features) ? d.features.includes("files/1") : !!d.online };
}

/** A files/1 listing ({path, parent, entries, roots}) of another device's folder; throws on failure. */
const listFiles = (base) => async (device, path) => {
  if (!device) throw new Error("先选择一台设备");
  return fetchJSON(`${base}/${enc(device)}/files?path=${enc(path || "")}`, { quiet: true });
};

/** Reads `length` bytes at `offset` of a GET response body (a whole-file download), then stops reading. */
async function sliceBody(response, offset, length) {
  const reader = response.body.getReader();
  const parts = [];
  let seen = 0, kept = 0, eof = false;
  while (kept < length) {
    const { done, value } = await reader.read();
    if (done) { eof = true; break; }
    const from = Math.max(0, offset - seen), to = Math.min(value.length, offset + length - seen);
    if (to > from) { parts.push(value.subarray(from, to)); kept += to - from; }
    seen += value.length;
  }
  if (!eof) reader.cancel().catch(() => {});
  const bytes = new Uint8Array(kept);
  let at = 0;
  for (const part of parts) { bytes.set(part, at); at += part.length; }
  return { bytes, eof, size: eof ? seen : null };
}

async function readPromptLibrary(path) {
  try { return await fetchJSON(path, { quiet: true, signal: AbortSignal.timeout(10000) }); }
  catch (error) { return error.data?.error ? error.data : { error: "提示词库暂时不可用", code: "prompt_library_unavailable" }; }
}

const ACTIVE_PROMPT = "/api/agents/prompt-library-active/";
async function activePromptRequest(action, selected, payload) {
  try {
    return await fetchJSON(ACTIVE_PROMPT + action, { quiet: true,
      ...(payload === undefined ? {} : { method: "POST", body: payload, keepCache: true }),
      headers: { "X-ANX": "1", ...(selected ? { "X-ANX-Prompt-Binding": selected.binding } : {}) },
      signal: AbortSignal.timeout(10000) });
  } catch (error) {
    return error.data?.error ? error.data : { error: "当前提示词库暂不可用，没有改用其他库", code: "prompt_library_unavailable" };
  }
}

export function cloudAgentApi() {
  return {
    promptScopes: () => Promise.resolve({ gateway: true, gateway_connected: true, networks: [], gateway_owner: true }),
    promptScope: () => "gateway",
    activePromptSelection: () => Promise.resolve({ scope: "gateway", binding: "owner-gateway" }),
    activePromptOperation: (_, action, payload) => action === "read" ? readPromptLibrary("/api/gateway/prompt-library/read")
      : post(`/api/gateway/prompt-library/${enc(action)}`, payload),
    promptLibrary: (scope, action, params) => action === "read" ? readPromptLibrary("/api/gateway/prompt-library/read")
      : post(`/api/gateway/prompt-library/${enc(action)}`, params),
    call: (op, params, device) => (device
      ? post(`/api/devices/${enc(device)}/agents/${enc(op)}`, params)
      : Promise.resolve({ error: "先选择一台设备", code: "no_device" })),
    sidebar: (device, params, signal) => post(`/api/devices/${enc(device)}/agents/agent_sidebar`, params, signal),
    async conversations(source, device, signal) {
      const params = new URLSearchParams({ source });
      if (typeof device === "string") params.set("device", device);
      try {
        const result = await fetchJSON("/api/agents/conversations?" + params, { quiet: true, signal });
        return Array.isArray(result?.sessions) && Array.isArray(result?.devices) ? result : null;
      } catch (error) {
        if ([404, 405].includes(error?.status)) return null; // older same-origin gateway
        return { error: error?.message || "读取会话失败" };
      }
    },
    async devices() {
      const list = await fetchJSON("/api/devices", { quiet: true });
      return (list.devices || []).filter((d) => !d.revoked).map((d) => {
        const hint = deviceHint(d, false);
        return { id: d.device_id, name: d.display_name || d.device_id, online: !hint, hint, os: d.os_family || "", ...targetFacts(d, false) };
      });
    },
    files: listFiles("/api/devices"),
    // §17: the page's CSP allows only 'self' and data: images -- an external image opens in a new tab instead
    externalImages: false,
    fileDownloadUrl: () => null,
    /** files/1 read of a device without agent_file_read (an older AgentHub): {bytes, size, eof}. */
    async fileBytes(device, path, { offset = 0, length = 1 << 20 } = {}) {
      const response = await fetch(`/api/devices/${enc(device)}/files/read?path=${enc(path)}&offset=${offset}&length=${length}`,
        { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw new Error(`读取失败（HTTP ${response.status}）`);
      const bytes = new Uint8Array(await response.arrayBuffer());
      return { bytes, size: Number(response.headers.get("X-ANX-Size")) || null, eof: response.headers.get("X-ANX-EOF") === "1" };
    },
    ...inboxCalls(),
  };
}

export function localAgentApi() {
  let note = "", gateway = false;
  return {
    promptScopes: () => readPromptLibrary("/api/agents/prompt-libraries"),
    activePromptSelection: () => activePromptRequest("scope"),
    activePromptOperation: (bound, action, payload) => activePromptRequest(action, bound, payload),
    promptScope: (id) => String(id).startsWith("peer.") ? String(id).split(".")[1] : (gateway || id ? "gateway" : "local"),
    promptLibrary: (scope, action, params) => {
      const path = `/api/agents/prompt-libraries/${enc(scope)}/${enc(action)}`;
      return action === "read" ? readPromptLibrary(path) : post(path, params);
    },
    call: (op, params, device) => post(device ? `/api/agents/remote/${enc(device)}/${enc(op)}` : `/api/agents/local/${enc(op)}`, params),
    sidebar: (device, params, signal) => post(device ? `/api/agents/remote/${enc(device)}/agent_sidebar` : "/api/agents/local/agent_sidebar", params, signal),
    async devices() {
      const self = { id: null, name: "本机", online: true, self: true };
      note = "";
      const [cloud, peerData] = await Promise.all([
        fetchJSON("/api/cloud", { quiet: true, signal: AbortSignal.timeout(2200) }).catch(() => null),
        fetchJSON("/api/agents/peer-catalog", { quiet: true }).catch(() => null),
      ]);
      const peers = peerData?.devices || [];
      gateway = cloud?.state === "connected";
      try {
        const local = await fetchJSON("/api/peer-network", { quiet: true, signal: AbortSignal.timeout(1200) });
        self.models = Array.isArray(local.local_models) ? local.local_models : [];
      } catch { /* local models still appear in agent_info */ }
      if (!cloud || cloud.state !== "connected") {
        note = peers.length ? "" : !cloud ? "" : cloud.state === "not_joined" ? "也可创建/加入去中心化网络或连接网关" : "网关未连接：可使用本机或已配对的去中心化设备";
        if (cloud?.display_name || cloud?.hostname) self.name = cloud.display_name || cloud.hostname;
        return [self, ...peers];
      }
      let list;
      try { list = await fetchJSON("/api/devices", { quiet: true, signal: AbortSignal.timeout(2500) }); } catch { note = peers.length ? "" : "读不到网关的设备列表：暂时只能用本机"; return [self, ...peers]; }
      const locked = !!list.lock?.locked;
      if (locked) note = "这台设备已锁定，解锁后才能用其他设备";
      const devices = list.devices || [];
      const me = devices.find((d) => d.self);
      if (me) {
        self.name = me.display_name || self.name;
        self.gid = me.device_id;   // 本机's id on the gateway: a run on another device can work on 本机's folders
        self.workdirs = targetFacts(me, false).workdirs;
      }
      const others = devices.filter((d) => !d.self && !d.revoked).map((d) => {
        const hint = deviceHint(d, locked);
        return { id: d.device_id, name: d.display_name || d.device_id, online: !hint, hint, gatewayScope: cloud.hub || cloud.url || list.gateway_id, ...targetFacts(d, locked) };
      });
      return [self, ...others, ...peers];
    },
    devicesNote: () => note,
    files: listFiles("/api/remote/devices"),
    externalImages: true,
    /** Another device's file as a same-origin attachment URL (files/1, streamed P2P or relayed); 本机: none. */
    fileDownloadUrl: (device, path) => (device ? `/api/remote/devices/${enc(device)}/files/download?path=${enc(path)}` : null),
    async fileBytes(device, path, { offset = 0, length = 1 << 20 } = {}) {
      if (!device) throw new Error("本机不需要这条路");
      const response = await fetch(`/api/remote/devices/${enc(device)}/files/download?path=${enc(path)}`, { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw new Error(`读取失败（HTTP ${response.status}）`);
      return sliceBody(response, offset, length);
    },
    ...inboxCalls(),
  };
}

// ---------------------------------------------------------------- 在终端登录

// What each CLI's sign-in types after the program (registry login_command is the bare default; codex signs in
// with a device code: the browser sign-in would open on that computer's screen and call back to its localhost).
const LOGIN_ARGS = { claude: ["auth", "login"], codex: ["login", "--device-auth"], gemini: [], dsh: ["web"] };
const LOGIN_NOTE = {
  claude: "按终端里的提示完成登录：打开它给出的网址，用你的 Claude 账号授权。",
  codex: "用设备码登录：在你自己的浏览器打开终端里显示的网址并输入验证码（需先在 ChatGPT 安全设置里开启“设备码登录”）。",
  gemini: "首次运行会引导登录：选择用 Google 账号登录，或者设置 GEMINI_API_KEY。",
  dsh: "dsh web 会在那台电脑上打开配置页，填好模型凭据后回来点“重新检测”。",
};

/** program + args for kind; the full path when the CLI was found outside PATH (e.g. the dsh desktop app). */
function loginPlan(kind, command, info) {
  const words = String(command || "").trim().split(/\s+/).filter(Boolean);
  const path = typeof info?.path === "string" && /[\\/]/.test(info.path) ? info.path : "";
  const bare = words[0] || kind;
  const args = LOGIN_ARGS[kind] || words.slice(1);
  const quote = (value) => (/\s/.test(value) ? `"${value}"` : value);
  // typed into the device's terminal: the full path (the dsh desktop app's launcher is on no PATH);
  // shown to a person: the short command, with the full path as the fallback
  return { program: path || bare, args, text: [bare, ...args].join(" "), full: path ? [quote(path), ...args].join(" ") : "" };
}

function commandBlock(text) {
  return el("div", { class: "row", style: { gap: "8px", alignItems: "stretch" } },
    el("code", { class: "mono grow", style: { padding: "8px 10px", borderRadius: "var(--radius-sm)", background: "var(--surface-2)", overflowX: "auto", whiteSpace: "nowrap" } }, text),
    el("button", { class: "btn btn-sm", type: "button", onclick: () => copy(text) }, icon("copy", { size: 14 }), "复制"));
}

/**
 * onLogin for the chat and the CLI manager. ``local``: the local console (device null = 本机, signed in at
 * this computer's own terminal); otherwise the device's 终端 page opens and the command is typed there.
 */
export function loginHandler({ local = false } = {}) {
  return (kind, device, command, info) => {
    const plan = loginPlan(kind, command, info);
    const name = kindLabel(kind, info);
    const openTerminal = () => {
      queueTerminalInput(device, { program: plan.program, args: plan.args, note: LOGIN_NOTE[kind] || "" });
      location.hash = `#/terminal/${enc(device)}`;
    };
    const here = local && !device;
    if (kind !== "dsh" && !here) { openTerminal(); return; }
    const body = el("div", { class: "stack" });
    const append = (...nodes) => body.append(...nodes.filter(Boolean));
    if (kind === "dsh") {
      append(
        el("p", { class: "muted" }, "DeepSeek Harness 需要模型凭据。两种方式任选一种："),
        el("div", { class: "strong" }, "方式一：在配置页里填写"),
        el("p", { class: "muted small" }, here ? "在这台电脑的终端里运行下面的命令，会在浏览器里打开 dsh 的配置页。"
          : "在那台设备的终端里运行下面的命令，会在那台电脑的浏览器里打开 dsh 的配置页（需要有人在那台电脑前）。"),
        commandBlock(plan.text),
        plan.full ? el("p", { class: "faint xs" }, "提示找不到命令时，用完整路径：") : null,
        plan.full ? commandBlock(plan.full) : null,
        el("div", { class: "strong" }, "方式二：设置环境变量"),
        el("p", { class: "muted small" }, "给运行 Agent 的执行账户设置 DEEPSEEK_API_KEY（或 OPENROUTER_API_KEY），重启 Agent Nexus 后生效。"),
        commandBlock("DEEPSEEK_API_KEY=sk-…"),
        el("p", { class: "faint xs" }, "配置好以后，在 Agent 菜单里点“重新检测”。"));
    } else {
      append(
        el("p", { class: "muted" }, `在这台电脑上打开一个终端（PowerShell、终端.app 等），运行：`),
        commandBlock(plan.text),
        plan.full ? el("p", { class: "faint xs" }, "提示找不到命令时，用完整路径：") : null,
        plan.full ? commandBlock(plan.full) : null,
        el("p", { class: "muted small" }, LOGIN_NOTE[kind] || ""),
        el("p", { class: "faint xs" }, "登录好以后，在 Agent 菜单里点“重新检测”。"));
    }
    modal({
      title: `登录 ${name}`, size: "sm", body,
      actions: [
        { label: "关闭" },
        here ? { label: "复制命令", variant: "primary", onClick: () => { copy(plan.text); return true; } }
          : { label: "在终端运行", variant: "primary", onClick: () => { openTerminal(); return true; } },
      ],
    });
  };
}

// ---------------------------------------------------------------- the 「Agent」 page

const { mountStorageManager, mountCliManager, kindLabel, xicon } = admin;
// Tabs other modules add ({id, label, mount(container, api, {device, local})}, e.g. API §16.5); read through the
// namespace so a build without them still loads.
const EXTRA_TABS = Array.isArray(admin.AGENT_PAGE_TABS) ? admin.AGENT_PAGE_TABS.filter((t) => t && t.id && typeof t.mount === "function") : [];
const TABS = [["prompts", "提示词"], ["cli", "CLI"], ["storage", "存储"], ...EXTRA_TABS.map((t) => [t.id, t.label || t.id])];
const PAGE_KEY = "anx.agentpage.";

function remember(key, value) { try { localStorage.setItem(PAGE_KEY + key, JSON.stringify(value)); } catch { /* private mode */ } }
function recall(key, fallback) { try { const raw = localStorage.getItem(PAGE_KEY + key); return raw ? JSON.parse(raw) : fallback; } catch { return fallback; } }

/**
 * #/agent?tab=prompts|cli|storage&device=<id>. The device picker sits above the tabs: prompts, CLIs and temp
 * folders all live on the runner device (本机 = this console's device in the local console).
 */
function mountPromptLibrary(container, api) {
  const note = el("p", { class: "hint prompt-scope-note", role: "status" });
  const reload = el("button", { class: "btn btn-sm", type: "button", hidden: true, onclick: open }, "重新读取当前提示词库");
  const stage = el("div", { class: "stack lg" });
  mount(container, el("div", { class: "prompt-library stack" }, el("div", { class: "row wrap" }, note, reload), stage));
  let alive = true, epoch = 0, editor, selection, blocked = false, checking = false;
  const error = (message, code = "prompt_scope") => ({ error: message, code });
  const same = (one, two) => one && two && one.scope === two.scope && one.binding === two.binding;
  const valid = result => ["gateway", "local"].includes(result?.scope) && typeof result.binding === "string" && !!result.binding;
  const labelFor = result => result.scope === "gateway" ? "中心化网关" : "本机私有";
  function blockedNotice(message) {
    blocked = true;
    reload.hidden = false;
    note.textContent = message + "。不会改用其他提示词库。重新读取会替换当前编辑内容。";
  }
  async function open() {
    const token = ++epoch;
    editor?.destroy?.();
    selection = null;
    blocked = false;
    reload.hidden = true;
    note.textContent = "正在读取提示词库…";
    mount(stage);
    const selected = await api.activePromptSelection();
    if (!alive || token !== epoch) return;
    if (!valid(selected)) {
      blockedNotice(selected?.error || "无法确认当前网络模式");
      return;
    }
    selection = selected;
    const result = await api.activePromptOperation(selected, "read");
    if (!alive || token !== epoch) return;
    if (!result || result.error || (selected.scope === "gateway" && (!result.revision || !result.digest))) {
      blockedNotice(result?.error || "当前提示词库不可用");
      return;
    }
    const gateway = selected.scope === "gateway";
    const writable = result.writable === true;
    const name = labelFor(selected);
    const publishNote = doc => name + (gateway ? " · 第 " + doc.revision + " 版"
      + (writable ? " · 发布前不会同步" : " · 当前设备只读") : " · 只保存在本机");
    note.textContent = publishNote(result);
    let base = result;
    const readOnly = !writable;
    editor = mountPromptEditor(stage, { async call(op, params) {
      if (!alive || token !== epoch || blocked) return error("连接或网络模式已改变，请重新读取");
      if (op === "agent_prompts") return base;
      if (readOnly) return error("此提示词库只读", "forbidden");
      let action, payload;
      if (op === "agent_prompt_preview") {
        action = "preview";
        payload = gateway ? { preset: params.preset, context: params.context, doc: { version: 1, ...params.draft } } : params;
      } else if (op === "agent_prompt_save") {
        action = "save";
        payload = gateway ? { revision: base.revision, digest: base.digest,
          ...(base.authority ? { authority: base.authority } : {}),
          doc: { version: 1, fragments: params.fragments, presets: params.presets } } : params;
      } else return error("不支持的提示词操作", "unknown_op");
      const value = await api.activePromptOperation(selected, action, payload);
      if (!alive || token !== epoch || blocked) return error("连接或网络模式已改变，请重新读取并确认结果");
      if (value?.error && ["prompt_scope", "prompt_library_unavailable", "forbidden", "locked"].includes(value.code)) {
        blockedNotice(value.error);
      }
      if (action === "save" && gateway && !value?.error && value?.revision) {
        base = value;
        note.textContent = publishNote(value) + " · 已发布";
      }
      return value;
    } }, { readOnly, explicitPublish: gateway && writable });
  }

  async function watch() {
    if (!alive || !selection || blocked || checking || document.hidden) return;
    const token = epoch;
    checking = true;
    try {
      const current = await api.activePromptSelection();
      if (alive && token === epoch && !same(selection, current)) {
        blockedNotice("连接或网络模式已改变");
      }
    } finally { checking = false; }
  }
  const timer = setInterval(watch, 3000);
  window.addEventListener("anx:lockchange", watch);
  window.addEventListener("offline", watch);
  window.addEventListener("online", watch);
  open();
  return { destroy() {
    alive = false;
    clearInterval(timer);
    window.removeEventListener("anx:lockchange", watch);
    window.removeEventListener("offline", watch);
    window.removeEventListener("online", watch);
    editor?.destroy?.();
  } };
}

export async function agentPage(ctx, { query } = {}, { api, local = false } = {}) {
  const { page } = ctx;
  const requestedTab = query?.get?.("tab") || recall("tab", "prompts");
  let tab = requestedTab === "tmp" ? "storage" : TABS.some(([id]) => id === requestedTab) ? requestedTab : "prompts";
  const asked = query?.get?.("device");
  let device = asked !== null && asked !== undefined ? (asked || null) : recall(local ? "device.local" : "device.cloud", local ? null : undefined);
  let devices = [];
  let current = null;   // the mounted component ({destroy})
  let left = false;
  ctx.onLeave(() => { left = true; current?.destroy?.(); });

  const select = el("select", { class: "select", "aria-label": "运行设备", style: { minWidth: "180px" },
    onchange: () => { device = select.value === "" ? null : select.value; show(); } });
  const tabs = el("div", { class: "tabs", role: "tablist", "aria-label": local ? "Agent 配置" : "Agent 设置" });
  const note = el("p", { class: "faint xs", hidden: true });
  const body = el("div", { class: "aa-page-body" });
  mount(page,
    el("div", { class: "page-head" },
      el("div", { class: "titles" }, el("h1", {}, local ? "Agent 配置" : "Agent"),
        el("p", {}, `系统提示词片段、各设备上的 CLI（安装与登录）、工作目录与会话缓存${EXTRA_TABS.some((t) => t.id === "api") ? "、API 模型" : ""}。对话本身在“对话”页。`), note),
      el("div", { class: "actions", style: { alignItems: "center" } },
        el("label", { class: "row", style: { gap: "8px", flexWrap: "nowrap" } }, el("span", { class: "muted small hide-sm", style: { whiteSpace: "nowrap" } }, "运行设备"), select),
        el("a", { class: "btn", href: "#/chat" }, xicon("bot", { size: 16 }), "去对话"))),
    tabs, body);

  function renderTabs() {
    mount(tabs, TABS.map(([id, label]) => el("button", { class: "tab", role: "tab", type: "button", "aria-selected": String(tab === id),
      onclick: () => { if (tab !== id) { tab = id; show(); } } }, local && id === "api" ? "模型与 API" : label)));
  }

  function bound() {
    const id = device;
    return { ...api, call: (op, params) => api.call(op, params, id) };
  }

  function show() {
    remember("tab", tab);
    if (device !== undefined) remember(local ? "device.local" : "device.cloud", device);
    const params = new URLSearchParams({ tab });
    if (tab !== "prompts" && device) params.set("device", device);
    history.replaceState(null, "", `#/agent?${params}`);
    renderTabs();
    current?.destroy?.();
    current = null;
    const holder = el("section", { class: "card" }, el("div", { class: "card-body" }));
    mount(body, holder);
    const inner = holder.firstElementChild;
    select.closest("label").hidden = tab === "prompts";
    if (device === undefined && !["api", "prompts"].includes(tab)) {
      mount(inner, emptyState({ icon: "monitor", title: "还没有能运行 Agent 的设备", compact: true,
        text: "设备需要在线，且客户端版本支持 Agent 对话。", action: { label: "查看设备", icon: "monitor", href: "#/devices" } }));
      return;
    }
    if (tab === "prompts") {
      current = mountPromptLibrary(body, api);
    } else if (tab === "cli") {
      current = mountCliManager(inner, api, { device, onLogin: loginHandler({ local }) });
    } else if (EXTRA_TABS.some((t) => t.id === tab)) {
      current = EXTRA_TABS.find((t) => t.id === tab).mount(inner, api, { device, local }) || null;
    } else {
      current = mountStorageManager(inner, api, { device, local });
    }
  }

  renderTabs();
  try { devices = (await api.devices()) || []; } catch { devices = local ? [{ id: null, name: "本机", online: true, self: true }] : []; }
  if (left) return;  // a slow device list must not rewrite another page's deep link
  const usable = devices.filter((d) => d.online !== false);
  if (device !== undefined && !usable.some((d) => d.id === device)) device = usable[0] ? usable[0].id : (local ? null : undefined);
  if (device === undefined && usable[0]) device = usable[0].id;
  mount(select, devices.length ? devices.map((d) => el("option", { value: d.id ?? "", selected: d.id === device, disabled: d.online === false },
    d.self ? `本机${d.name && d.name !== "本机" ? `（${d.name}）` : ""}` : `${d.name}${d.hint ? `（${d.hint}）` : ""}`))
    : el("option", { value: "" }, "没有可用的设备"));
  select.disabled = !usable.length;
  const text = typeof api.devicesNote === "function" ? api.devicesNote() : "";
  note.hidden = !text;
  note.textContent = text;
  show();
}

