// Agent Nexus UI helpers (no build step, no dependencies besides ./icons.js).
//   import { el, toast, modal, drawer, confirmDialog, copy, fetchJSON, createRouter, renderShell } from "/ui/ui.js";
// Contract and examples: docs/ui-spec.md, "Design system".

import { icon, iconHTML, hydrateIcons } from "./icons.js";

export { icon, iconHTML, hydrateIcons };

// ---------------------------------------------------------------- DOM

/**
 * el("button", {class: "btn btn-primary", onclick: fn, dataset: {id: 1}}, "保存")
 * Attribute values: false/null/undefined are skipped, true sets an empty attribute.
 * Children: strings, numbers, nodes, arrays, null. Strings are text, never HTML;
 * pass {html: "..."} only for trusted markup (icons).
 */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === false || value === null || value === undefined) continue;
    if (key === "class" || key === "className") node.className = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key === "style" && typeof value === "object") Object.assign(node.style, value);
    else if (key === "html") node.innerHTML = value;
    else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  append(node, children);
  return node;
}

function append(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

// a file dropped where nothing takes it: without this the browser leaves the page to open the file
for (const name of ["dragover", "drop"]) {
  globalThis.addEventListener?.(name, (event) => {
    if (event.defaultPrevented || !event.dataTransfer?.types.includes("Files") || event.target.closest?.("input[type=file]")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "none";
  });
}

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

/** Replace a node's children. */
export function mount(target, ...children) {
  target.replaceChildren();
  append(target, children);
  return target;
}

// ---------------------------------------------------------------- brand

/** The Agent Nexus mark ("精修枢纽", same drawing as the app icon desktop/src-tauri/icons/source/icon.svg):
 * a hollow hub ring linked to three device nodes, on the accent tile so it follows the theme. */
export function logoSVG(size = 28) {
  return `<svg class="brand-mark" width="${size}" height="${size}" viewBox="0 0 256 256" aria-hidden="true" focusable="false">
<rect width="256" height="256" rx="56" fill="var(--accent)"/>
<g stroke="var(--text-on-accent)" stroke-width="18" stroke-linecap="round">
<path d="M128 136 L128 62 M128 136 L192 173 M128 136 L64 173"/></g>
<circle cx="128" cy="136" r="34" fill="var(--accent)" stroke="var(--text-on-accent)" stroke-width="18"/>
<g fill="var(--text-on-accent)"><circle cx="128" cy="58" r="28"/><circle cx="196" cy="175" r="28"/><circle cx="60" cy="175" r="28"/></g>
</svg>`;
}

export function brand({ sub = "", size = 28, href = "#/" } = {}) {
  return el("a", { class: "brand", href, html: logoSVG(size) },
    el("span", { class: "brand-text" }, "Agent Nexus", sub ? el("span", { class: "brand-sub" }, sub) : null));
}

// ---------------------------------------------------------------- status

/** Every state any page shows, mapped to label and tone (docs/ui-spec.md "Status vocabulary"). */
export const STATUS = {
  online: ["在线", "ok"], offline: ["离线", "neutral"], idle: ["空闲", "info"], revoked: ["已吊销", "bad"],
  needs_login: ["需要登录", "warn"], error: ["错误", "bad"], ok: ["正常", "ok"], connecting: ["连接中", "info"],
  running: ["运行中", "ok"], starting: ["启动中", "info"], stopped: ["已停止", "neutral"], disabled: ["已禁用", "neutral"],
  crashed: ["已崩溃", "bad"], unhealthy: ["不健康", "warn"], conflict: ["端口冲突", "bad"], external: ["外部进程", "info"],
  needs_config: ["需要配置", "warn"], installing: ["安装中", "info"], update_failed: ["更新失败", "bad"],
  pending_device_upgrade: ["设备需升级", "warn"], host_revoked: ["宿主已吊销", "bad"], device_offline: ["设备离线", "neutral"],
  unused: ["未使用", "accent"], used: ["已使用", "neutral"], expired: ["已过期", "neutral"],
  joined: ["已加入", "ok"], not_joined: ["未加入", "neutral"], testing: ["测试中", "info"],
  not_installed: ["未安装", "neutral"], invalid: ["配置错误", "bad"], unsupported: ["不支持此平台", "neutral"],
};

export function pill(state, label) {
  const [text, tone] = STATUS[state] || [state, "neutral"];
  return el("span", { class: `pill ${tone}`, dataset: { state } }, label || text);
}

// ---------------------------------------------------------------- feedback

/** Take ``node`` away as its style does (``.leaving`` in ui.css); at once where nothing moves. */
export function leave(node) {
  if (!node || node.inert) return;
  node.classList.add("leaving");
  node.inert = true;
  const moves = node.getAnimations?.().filter((move) => move.animationName?.endsWith("-out")) || [];
  const gone = () => node.remove();
  if (!moves.length) { gone(); return; }
  Promise.all(moves.map((move) => move.finished)).then(gone, gone);
  setTimeout(gone, 400);  // a hidden page does not move
}

/** A page came up in ``page``: it moves in when it is another ``section`` than before, not when one is drawn again. */
export function enterPage(page, section) {
  if (page.dataset.section === section) return;
  const first = !page.dataset.section;
  page.dataset.section = section;
  page.classList.remove("entering");
  if (first) return;
  void page.offsetWidth;  // the animation starts over
  page.classList.add("entering");
}

/** Change how everything looks at once, faded from one to the other where the browser can. */
export function crossfade(change) {
  if (!document.startViewTransition || document.hidden) { change(); return; }
  document.startViewTransition(change);
}

let toastStack;
/** toast("已保存") · toast("失败", {type: "bad", title: "安装失败", action: {label: "重试", onClick}}) */
export function toast(message, { type = "ok", title = "", timeout = 3600, action = null } = {}) {
  if (!toastStack || !toastStack.isConnected) {
    toastStack = el("div", { class: "toast-stack", role: "status", "aria-live": "polite" });
    document.body.append(toastStack);
  }
  const glyph = { ok: "circle-check", bad: "circle-alert", warn: "triangle-alert", info: "info" }[type] || "info";
  const node = el("div", { class: `toast ${type}` },
    icon(glyph, { size: 16 }),
    el("div", { class: "toast-body" }, title ? el("div", { class: "toast-title" }, title) : null, el("div", {}, message)),
    action ? el("button", { class: "toast-action", type: "button", onclick: () => { action.onClick?.(); dismiss(); } }, action.label) : null,
    el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "关闭", onclick: () => dismiss(), html: iconHTML("x", { size: 14 }) }));
  let timer = timeout ? setTimeout(dismiss, timeout) : null;
  node.addEventListener("mouseenter", () => clearTimeout(timer));
  node.addEventListener("mouseleave", () => { if (timeout) timer = setTimeout(dismiss, 1800); });
  function dismiss() {
    clearTimeout(timer);
    node.classList.add("leaving");
    setTimeout(() => node.remove(), 200);
  }
  toastStack.append(node);
  return { dismiss };
}

/**
 * modal({title, description, body, actions: [{label, variant: "primary"|"danger"|"ghost", onClick, icon}], size})
 * onClick may return false (or a Promise resolving to false) to keep the dialog open;
 * while the Promise is pending the button shows a spinner.
 * Returns {root, close, closed: Promise<void>}.
 */
export function modal(options) { return overlay("modal", options); }

/** Same options as modal(); slides in from the right (a bottom sheet on phones). */
export function drawer(options) { return overlay("drawer", options); }

function overlay(kind, { title = "", description = "", body = null, actions = [], size = "", footLeft = null, onClose = null } = {}) {
  let resolveClosed;
  const closed = new Promise((resolve) => { resolveClosed = resolve; });
  const previous = document.activeElement;
  const titleId = `ov-${Math.random().toString(36).slice(2, 9)}`;
  const buttons = actions.map((action) => {
    const variant = action.variant ? `btn-${action.variant}` : "";
    const button = el("button", { class: `btn ${variant}`, type: action.submit ? "submit" : "button" },
      action.icon ? icon(action.icon, { size: 16 }) : null, action.label);
    button.addEventListener("click", async (event) => {
      if (!action.onClick) { close(); return; }
      event.preventDefault();
      button.disabled = true;
      const original = Array.from(button.childNodes);
      button.replaceChildren(el("span", { class: "spinner" }), action.label);
      try {
        const keep = await action.onClick({ close, root: panel, event });
        if (keep !== false) close();
      } finally {
        button.disabled = false;
        button.replaceChildren(...original);
      }
    });
    return button;
  });
  const panel = el("div", { class: `${kind} ${size}`, role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
    el("div", { class: `${kind}-head` },
      el("div", { class: "titles" }, el("h2", { id: titleId }, title), description ? el("p", {}, description) : null),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "关闭", onclick: () => close(), html: iconHTML("x", { size: 16 }) })),
    el("div", { class: `${kind}-body` }, body),
    buttons.length || footLeft ? el("div", { class: `${kind}-foot` }, footLeft ? el("div", { class: "left" }, footLeft) : null, buttons) : null);
  const root = el("div", { class: `overlay ${kind === "drawer" ? "drawer-overlay" : ""}` }, panel);
  root.addEventListener("mousedown", (event) => { if (event.target === root) close(); });
  const onKey = (event) => {
    if (event.key === "Escape") close();
    if (event.key === "Tab") trapFocus(panel, event);
  };
  document.addEventListener("keydown", onKey);
  document.body.append(root);
  document.body.style.overflow = "hidden";
  hydrateIcons(panel);
  requestAnimationFrame(() => (panel.querySelector("[autofocus], input:not([type=hidden]), select, textarea") || buttons.at(-1) || panel).focus?.());
  function close() {
    if (!root.isConnected || root.inert) return;
    document.removeEventListener("keydown", onKey);
    leave(root);
    if (!document.querySelector(".overlay:not(.leaving)")) document.body.style.overflow = "";
    previous?.focus?.();
    onClose?.();
    resolveClosed();
  }
  return { root: panel, close, closed };
}

function trapFocus(panel, event) {
  const focusable = $$("a[href], button:not(:disabled), input:not(:disabled):not([type=hidden]), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex='-1'])", panel);
  if (!focusable.length) return;
  const first = focusable[0], last = focusable.at(-1);
  if (event.shiftKey && document.activeElement === first) { last.focus(); event.preventDefault(); }
  else if (!event.shiftKey && document.activeElement === last) { first.focus(); event.preventDefault(); }
}

/** await confirmDialog({title: "吊销设备？", message: "…", confirmLabel: "吊销", danger: true}) → boolean */
export function confirmDialog({ title, message = "", confirmLabel = "确定", cancelLabel = "取消", danger = false } = {}) {
  return new Promise((resolve) => {
    let answer = false;
    const dialog = modal({
      title, size: "sm", body: message ? el("p", { class: "muted" }, message) : null,
      onClose: () => resolve(answer),
      actions: [
        { label: cancelLabel, onClick: () => { answer = false; } },
        { label: confirmLabel, variant: danger ? "danger solid" : "primary", onClick: () => { answer = true; } },
      ],
    });
    return dialog;
  });
}

/** Copy text; toasts "已复制". Falls back to a hidden textarea when the Clipboard API is unavailable (http, Tauri). */
export async function copy(text, { label = "已复制到剪贴板", quiet = false } = {}) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    const area = el("textarea", { style: { position: "fixed", opacity: "0", top: "0" }, readonly: true });
    area.value = text;
    document.body.append(area);
    area.select();
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    area.remove();
  }
  if (!quiet) toast(ok ? label : "复制失败，请手动选择复制", { type: ok ? "ok" : "bad", timeout: 2000 });
  return ok;
}

// ---------------------------------------------------------------- building blocks

/** Read-only monospace value with a copy button; masked values get a reveal toggle. */
export function tokenField(value, { masked = false, multiline = false, large = false, copyLabel = "复制" } = {}) {
  const code = el("code", {}, masked ? "•".repeat(Math.min(32, value.length)) : value);
  let shown = !masked;
  const reveal = masked ? el("button", {
    class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "显示", html: iconHTML("eye", { size: 14 }),
    onclick: (event) => {
      shown = !shown;
      code.textContent = shown ? value : "•".repeat(Math.min(32, value.length));
      event.currentTarget.innerHTML = iconHTML(shown ? "eye-off" : "eye", { size: 14 });
    },
  }) : null;
  return el("div", { class: `token ${multiline ? "multiline" : ""} ${large ? "lg" : ""}` }, code, reveal,
    el("button", { class: "btn btn-sm", type: "button", onclick: () => copy(value) }, icon("copy", { size: 14 }), copyLabel));
}

/** emptyState({icon: "plug", title, text, action: {label, icon, onClick, href}, secondary}) */
export function emptyState({ icon: glyph = "inbox", title, text = "", action = null, secondary = null, compact = false }) {
  const button = (spec, primary) => spec && el(spec.href ? "a" : "button", {
    class: `btn ${primary ? "btn-primary" : ""}`, type: spec.href ? null : "button", href: spec.href || null, onclick: spec.onClick || null,
  }, spec.icon ? icon(spec.icon, { size: 16 }) : null, spec.label);
  return el("div", { class: `empty ${compact ? "compact" : ""}` },
    el("div", { class: "empty-icon", html: iconHTML(glyph, { size: 22 }) }),
    el("h3", {}, title), text ? el("p", {}, text) : null,
    action || secondary ? el("div", { class: "actions" }, button(action, true), button(secondary, false)) : null);
}

/** skeletonRows(3) → placeholder list rows while data loads. */
export function skeletonRows(count = 3) {
  return el("div", { class: "list", "aria-busy": "true", "aria-label": "加载中" },
    Array.from({ length: count }, (_, index) => el("div", { class: "list-item" },
      el("span", { class: "skeleton circle" }),
      el("div", { class: "stack grow" }, el("span", { class: `skeleton ${index % 2 ? "w-40" : "w-60"}` }), el("span", { class: "skeleton w-80", style: { height: "10px" } })))));
}

/** errorState(err, retry) for a failed section load. */
export function errorState(error, retry) {
  return emptyState({ icon: "circle-alert", title: "加载失败", text: error?.message || String(error), action: retry ? { label: "重试", icon: "refresh-cw", onClick: retry } : null, compact: true });
}

// ---------------------------------------------------------------- formatting

export function relTime(input) {
  if (input === null || input === undefined || input === "") return "—";
  const then = typeof input === "number" ? (input < 1e12 ? input * 1000 : input) : Date.parse(input);
  if (Number.isNaN(then)) return "—";
  const seconds = Math.round((Date.now() - then) / 1000);
  const future = seconds < 0, s = Math.abs(seconds);
  const unit = s < 45 ? "刚刚" : s < 3600 ? `${Math.round(s / 60)} 分钟` : s < 86400 ? `${Math.round(s / 3600)} 小时` : s < 86400 * 30 ? `${Math.round(s / 86400)} 天` : null;
  if (unit === "刚刚") return future ? "即将" : "刚刚";
  if (unit) return future ? `${unit}后` : `${unit}前`;
  return new Date(then).toLocaleDateString("zh-CN");
}

export function bytes(n) {
  if (n === null || n === undefined) return "—";
  const units = ["B", "KB", "MB", "GB"];
  let value = Number(n), index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${value >= 10 || index === 0 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
}

/** The supervisor's English status lines (shared with the CLI and logs) in the console's words. */
const SUPERVISOR_TEXT = [
  [/^exited with code (-?\d+)$/, (m) => `进程意外退出（代码 ${m[1]}），日志里有原因`],
  [/^process exited$/, () => "进程已退出"],
  [/^(\S+) started \(pid (\d+)\)$/, (m) => `${m[1]} 已启动`],
  [/^(\S+) already running \(pid (\d+)\)$/, (m) => `${m[1]} 已在运行`],
  [/^(\S+) stopped(?: \((\d+) processes\))?$/, (m) => `${m[1]} 已停止`],
  [/^port (\d+) still in use after stop$/, (m) => `停止后端口 ${m[1]} 仍被占用`],
  [/^refresh failed: (.*)$/, (m) => `刷新失败：${m[1]}`],
  [/^auto-restart failed: (.*)$/, (m) => `自动重启失败：${m[1]}`],
  [/^health check: (.*)$/, (m) => `健康检查未通过：${m[1]}`],
  [/^port (\d+) is held by (.*)$/, (m) => `端口 ${m[1]} 被 ${m[2]} 占用`],
  [/^not listening on (\d+) after (\d+)s$/, (m) => `启动 ${m[2]} 秒后仍未监听端口 ${m[1]}`],
  [/^port (\d+) served by (.*), not started by mcpm$/, (m) => `端口 ${m[1]} 由 ${m[2]} 提供（不是 Agent Nexus 启动的）`],
  [/^platforms: (.*)$/, (m) => `只支持这些平台：${m[1]}`],
];
export function supervisorText(message) {
  const text = String(message || "");
  for (const [pattern, render] of SUPERVISOR_TEXT) {
    const match = text.match(pattern);
    if (match) return render(match);
  }
  return text;
}

// ---------------------------------------------------------------- API

export class ApiError extends Error {
  constructor(message, status, data) { super(message); this.status = status; this.data = data; }
}

const ERROR_TEXT = {
  0: "网络不可用，请检查连接", 401: "登录已过期，请重新登录", 403: "没有权限执行此操作", 404: "找不到请求的内容",
  409: "当前状态不允许此操作", 413: "文件太大", 429: "操作太频繁，请稍后再试", 502: "上游服务不可用", 504: "等待超时",
};

/**
 * fetchJSON("/api/devices") · fetchJSON("/api/invites", {method: "POST", body: {ttl_s: 86400}})
 * - JSON in and out; non-GET requests carry X-ANX: 1 (both servers require it).
 * - Errors throw ApiError(message, status, data) and toast the message unless {quiet: true}.
 * - 401 dispatches the "anx:unauthorized" window event (pages redirect to their login).
 */
// Answers that come from the gateway (overseas, ~0.3 s or more per round trip) are kept: a page
// renders at once from the last answer while a fresh one is fetched in the background. Any
// change (a non-GET request) forgets them all, so a page reloading after an action sees the truth.
const swr = { prefixes: [], maxAge: 0, fresh: 0, store: new Map(), inflight: new Map(), key: "anx-swr" };

/** Keep GET answers of these path prefixes: shown for up to ``maxAge`` ms, refetched when older than ``fresh`` ms. */
export function cacheGets(prefixes, { maxAge = 120000, fresh = 3000 } = {}) {
  Object.assign(swr, { prefixes, maxAge, fresh });
  try {
    const saved = JSON.parse(sessionStorage.getItem(swr.key) || "{}");
    for (const [path, entry] of Object.entries(saved)) swr.store.set(path, entry);
  } catch { /* no storage: memory only */ }
}

function swrSave() {
  try { sessionStorage.setItem(swr.key, JSON.stringify(Object.fromEntries(swr.store))); } catch { /* full or blocked */ }
}

/** Fetch ``path`` into the cache now (the shell warms the gateway pages before they are opened). */
export function prefetch(path) {
  return swrFetch(path).catch(() => null);
}

/** The cached answer for ``path`` right now (no request), or null: a page draws with it at once
 *  and checks the fresh answer when it arrives. */
export function cachedJSON(path) {
  const entry = swr.store.get(path);
  return entry && Date.now() - entry.at < swr.maxAge ? clone(entry.data) : null;
}

function swrFetch(path) {
  if (!swr.inflight.has(path)) {
    const request = rawFetchJSON(path, { quiet: true }).then((data) => {
      swr.store.set(path, { at: Date.now(), data });
      swrSave();
      return data;
    }).finally(() => swr.inflight.delete(path));
    swr.inflight.set(path, request);
  }
  return swr.inflight.get(path);
}

const clone = (data) => (typeof structuredClone === "function" ? structuredClone(data) : JSON.parse(JSON.stringify(data)));

export async function fetchJSON(path, options = {}) {
  const method = options.method || "GET";
  if (method !== "GET") {
    // a change may make any cached answer stale; ``keepCache``: a POST that changes nothing shown
    // (preparing a tunnel) -- clearing made the page after it wait for the device list again
    if (!options.keepCache && swr.store.size) { swr.store.clear(); swrSave(); }
    return rawFetchJSON(path, options);
  }
  if (!options.signal && swr.prefixes.some((prefix) => path === prefix || path.startsWith(prefix + "/") || path.startsWith(prefix + "?"))) {
    const entry = swr.store.get(path);
    const age = entry ? Date.now() - entry.at : Infinity;
    if (entry && age < swr.maxAge) {
      if (age > swr.fresh) swrFetch(path).catch(() => {});
      return clone(entry.data);
    }
    try {
      return clone(await swrFetch(path));
    } catch (error) {
      if (!options.quiet) toast(error.message, { type: "bad" });
      throw error;
    }
  }
  return rawFetchJSON(path, options);
}

async function rawFetchJSON(path, { method = "GET", body, headers = {}, quiet = false, signal } = {}) {
  const init = { method, credentials: "same-origin", cache: "no-store", signal, headers: { Accept: "application/json", ...headers } };
  if (method !== "GET" && method !== "HEAD") init.headers["X-ANX"] = "1";
  if (body !== undefined) {
    if (body instanceof FormData) init.body = body;
    else if (body instanceof Blob) { init.headers["Content-Type"] = body.type || "application/octet-stream"; init.body = body; }
    else { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (cause) {
    if (cause?.name === "AbortError") throw cause;
    const error = new ApiError(ERROR_TEXT[0], 0, null);
    if (!quiet) toast(error.message, { type: "bad" });
    throw error;
  }
  let data = null;
  const text = await response.text();
  if (text) { try { data = JSON.parse(text); } catch { data = { error: text.slice(0, 300) }; } }
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new CustomEvent("anx:unauthorized", { detail: { path } }));
    const message = (data && (data.message || data.error)) || ERROR_TEXT[response.status] || `请求失败（HTTP ${response.status}）`;
    const error = new ApiError(message, response.status, data);
    if (!quiet) toast(message, { type: "bad", title: ERROR_TEXT[response.status] && message !== ERROR_TEXT[response.status] ? ERROR_TEXT[response.status] : "" });
    throw error;
  }
  return data ?? {};
}

// ---------------------------------------------------------------- router

/**
 * const router = createRouter({"/": overview, "/devices": devices, "/inbox/:thread?": inbox}, {fallback: "/"});
 * router.start(); router.go("/devices");
 * Handlers get ({params, path, query}); the shell's nav highlights the first path segment.
 */
export function createRouter(routes, { fallback = "/", onChange = null } = {}) {
  const table = Object.entries(routes).map(([pattern, handler]) => {
    const keys = [];
    const source = pattern.replace(/\/:(\w+)(\?)?/g, (_, key, optional) => { keys.push(key); return optional ? "(?:/([^/]+))?" : "/([^/]+)"; });
    return { regex: new RegExp(`^${source === "/" ? "/?" : source}/?$`), keys, handler };
  });
  function current() {
    const raw = location.hash.replace(/^#/, "") || "/";
    const [path, search = ""] = raw.split("?");
    return { path, query: new URLSearchParams(search) };
  }
  function resolve() {
    const { path, query } = current();
    for (const { regex, keys, handler } of table) {
      const match = path.match(regex);
      if (match) {
        const params = Object.fromEntries(keys.map((key, index) => [key, match[index + 1] && decodeURIComponent(match[index + 1])]));
        setActiveNav(path);
        onChange?.({ path, params, query });
        handler({ path, params, query });
        return;
      }
    }
    go(fallback, { replace: true });
  }
  function go(path, { replace = false } = {}) {
    if (replace) { history.replaceState(null, "", `#${path}`); resolve(); }
    else location.hash = path;
  }
  return { start() { window.addEventListener("hashchange", resolve); resolve(); }, go, resolve, current };
}

function setExpanded(group, expanded) {
  $(".nav-heading", group).setAttribute("aria-expanded", String(expanded));
  $(".nav-children", group).hidden = !expanded;
}

function setActiveNav(path) {
  const section = `/${path.split("/")[1] || ""}`;
  for (const link of $$("[data-nav]")) {
    const on = link.dataset.nav === section || !!link.dataset.also?.split(" ").includes(section);
    link.classList.toggle("active", on);
    if (on) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  // Reveal child deep links transiently. Landing on a group must not undo a deliberate fold.
  for (const group of $$(".nav-group")) {
    const child = $(".nav-children .active", group);
    if (child) setExpanded(group, true);
  }
}

// ---------------------------------------------------------------- shell

/**
 * renderShell(document.body, {
 *   sub: "云端控制台",
 *   nav: [{path: "/", label: "概览", icon: "layout-dashboard", primary: true}, {section: "管理"}, ...],
 *   status: {state: "online", label: "网关在线"},
 *   footer: [{label: "退出登录", icon: "log-out", onClick}],
 * }) → {main, topbar, page, setTitle(title, crumbs?), setActions(...nodes), setBadge(path, n)}
 *
 * Desktop: sidebar. 769–1023px: icon rail. Phone: bottom tab bar with the
 * `primary` items plus "更多", which opens the full sidebar as a drawer.
 */
export function renderShell(target, { sub = "", nav = [], home = "/", status = null, footer = [], active = null } = {}) {
  const navAttrs = (item) => ({ href: `#${item.path}`, dataset: { nav: item.path, also: item.also?.join(" ") || "" } });
  const badge = (item) => el("span", { class: "nav-badge", hidden: !item.badge, dataset: { badgeFor: item.badgeFor || item.path } }, item.badge || "");
  const navLink = (item) => el("a", { class: "nav-item", ...navAttrs(item), title: item.label },
    icon(item.icon, { size: 18 }), el("span", { class: "nav-label" }, item.label), badge(item));
  function navEntry(item, index) {
    if (item.section) return el("div", { class: "nav-section" }, item.section);
    if (!item.children) return navLink(item);
    const key = "anx.nav.folded:" + item.path;
    const id = "nav-group-" + index;
    const heading = navLink(item);
    heading.classList.add("nav-heading");
    heading.setAttribute("aria-controls", id);
    heading.append(icon("chevron-right", { size: 15, cls: "nav-chevron" }));
    const group = el("div", { class: "nav-group" }, heading,
      el("div", { class: "nav-children", id }, item.children.map(navLink)));
    let folded = false;
    try { folded = localStorage.getItem(key) === "true"; } catch { /* private mode */ }
    setExpanded(group, !folded);
    // Keep the anchor's normal navigation, including opening deep links in a new tab.
    heading.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const expanded = heading.getAttribute("aria-expanded") === "true";
      const route = (location.hash.slice(1) || "/").split("?")[0];
      const onHeading = route.replace(/\/+$/, "") === item.path.replace(/\/+$/, "");
      // An expanded heading on another page is a normal navigation link.
      if (expanded && !onHeading) return;
      // On the heading page, toggle in place without losing its query or reloading it.
      if (onHeading) event.preventDefault();
      const collapse = expanded && onHeading;
      setExpanded(group, !collapse);
      try { localStorage.setItem(key, String(collapse)); } catch { /* private mode */ }
    });
    heading.addEventListener("keydown", (event) => {
      if (event.key !== " " || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (!event.repeat) heading.click();
    });
    return group;
  }
  const sidebar = el("aside", { class: "sidebar", "aria-label": "主导航" },
    el("div", { class: "sidebar-brand" }, brand({ sub, href: "#" + home })),
    el("nav", { class: nav.some((item) => item.children) ? "nav nav-groups" : "nav" }, nav.map(navEntry)),
    el("div", { class: "sidebar-foot" },
      status ? el("div", { class: "sidebar-status", title: status.label }, el("span", { class: `dot ${STATUS[status.state]?.[1] || "neutral"}` }), el("span", { class: "label truncate" }, status.label)) : null,
      footer.map((item) => item.path ? navLink(item) : el("a", { class: "nav-item", href: item.href || "#", title: item.label, onclick: item.onClick ? (event) => { event.preventDefault(); item.onClick(); } : null },
        icon(item.icon, { size: 18 }), el("span", { class: "nav-label" }, item.label)))));
  const title = el("div", { class: "crumbs" });
  const actions = el("div", { class: "topbar-actions" });
  const topbar = el("header", { class: "topbar" }, el("div", { class: "only-sm brand" }, brand({ size: 26, href: "#" + home })), title, actions);
  const page = el("main", { class: "page", id: "page" });
  const main = el("div", { class: "main" }, topbar, page);
  const primary = nav.flatMap((item) => [item, ...(item.children || [])]).filter((item) => item.primary);
  const scrim = el("div", { class: "scrim", hidden: true, onclick: () => toggleMore(false) });
  const tabbar = el("nav", { class: "tabbar", "aria-label": "主导航" },
    primary.map((item) => el("a", navAttrs(item), icon(item.icon, { size: 20 }), item.short || item.label, badge(item))),
    el("button", { type: "button", onclick: () => toggleMore(true) }, icon("menu", { size: 20 }), "更多"));
  function toggleMore(open) {
    sidebar.classList.toggle("open", open);
    scrim.hidden = !open;
  }
  sidebar.addEventListener("click", (event) => { if (!event.defaultPrevented && event.target.closest(".nav-item")) toggleMore(false); });
  const app = el("div", { class: "app" }, sidebar, main);
  target.prepend(app, tabbar, scrim);
  window.addEventListener("scroll", () => topbar.classList.toggle("scrolled", window.scrollY > 4), { passive: true });
  if (active) setActiveNav(active);
  return {
    main, topbar, page,
    /** 显示/隐藏侧边栏 (the desktop window bar, docs/ui-spec.md §1.8): wide windows hide the sidebar (remembered);
     *  narrow ones, where it is already a drawer, open the drawer. */
    toggleSidebar() {
      if (matchMedia("(max-width: 768px)").matches) { toggleMore(!sidebar.classList.contains("open")); return; }
      const root = document.documentElement, hidden = root.dataset.sidebar !== "hidden";
      if (hidden) root.dataset.sidebar = "hidden"; else delete root.dataset.sidebar;
      try { localStorage.setItem("anx-sidebar", hidden ? "hidden" : "shown"); } catch { /* storage may be unavailable */ }
    },
    setTitle(text, crumbs = []) {
      mount(title, crumbs.flatMap((crumb) => [el("a", { href: crumb.href }, crumb.label), icon("chevron-right", { size: 14, cls: "faint" })]), el("span", { class: "current" }, text));
      document.title = `${text} · Agent Nexus`;
    },
    setActions(...nodes) { mount(actions, nodes); },
    setBadge(path, count) {
      for (const badge of $$(`[data-badge-for="${CSS.escape(path)}"]`)) { badge.textContent = count > 99 ? "99+" : String(count || ""); badge.hidden = !count; }
    },
    setStatus(state, label) {
      const node = $(".sidebar-status", sidebar);
      if (!node) return;
      mount(node, el("span", { class: `dot ${STATUS[state]?.[1] || "neutral"}` }), el("span", { class: "label truncate" }, label));
      node.title = label;
    },
  };
}

// ---------------------------------------------------------------- theme

/** setTheme("light" | "dark" | "system"); remembered per browser. */
export function setTheme(mode) {
  const root = document.documentElement;
  if (mode === "light" || mode === "dark") root.dataset.theme = mode; else delete root.dataset.theme;
  try { localStorage.setItem("anx-theme", mode); } catch { /* storage may be unavailable */ }
  appearanceChanged();
}

/** Tell the desktop window's native menu (winbar.js, docs/ui-spec.md §1.8) that 外观 or 风格 changed. */
function appearanceChanged() {
  try { window.dispatchEvent(new Event("anx:appearance")); } catch { /* no window (tests) */ }
}

/** The remembered light/dark choice: "system" | "light" | "dark". */
export function themeMode() {
  try { const mode = localStorage.getItem("anx-theme"); return mode === "light" || mode === "dark" ? mode : "system"; } catch { return "system"; }
}

// Appearance style (skin), independent of light/dark. /ui/appearance.js applies it before first paint;
// the stylesheets /ui/style-pure.css, /ui/style-mica.css and /ui/style-adwaita.css are scoped under <html data-style>.
export const STYLES = [["auto", "自动"], ["pure", "纯净白"], ["mica", "Win11 云母"], ["adwaita", "Ubuntu（Adwaita）"]];
export const THEMES = [["system", "跟随系统"], ["light", "亮"], ["dark", "暗"]];
const STYLE_NAMES = ["pure", "mica", "adwaita"];

/** True on Windows (User-Agent Client Hints first, then the UA string). */
export function isWindows() {
  try { const platform = navigator.userAgentData?.platform; if (platform) return /windows/i.test(platform); } catch { /* ignore */ }
  return /windows/i.test(navigator.userAgent || "") || /^win/i.test(navigator.platform || "");
}

/** True on a Linux desktop (Ubuntu, the Tauri/WebKitGTK window); Android and ChromeOS are not. Same rule as appearance.js. */
export function isLinuxDesktop() {
  const ua = navigator.userAgent || "";
  if (/android|cros/i.test(ua)) return false;
  try { const platform = navigator.userAgentData?.platform; if (platform) return /linux/i.test(platform); } catch { /* ignore */ }
  return /linux|x11|ubuntu/i.test(ua) || /linux/i.test(navigator.platform || "");
}

/** The style "auto" resolves to: mica on Windows, adwaita on Linux desktops, pure elsewhere (macOS, phones). */
export function autoStyle() {
  return isWindows() ? "mica" : isLinuxDesktop() ? "adwaita" : "pure";
}

/** The remembered style choice: "auto" | "pure" | "mica" | "adwaita". */
export function styleMode() {
  try { const mode = localStorage.getItem("anx-style"); return STYLE_NAMES.includes(mode) ? mode : "auto"; } catch { return "auto"; }
}

/** setStyle("auto" | "pure" | "mica" | "adwaita"); auto follows autoStyle(). Remembered per browser; an explicit choice always wins. */
export function setStyle(mode) {
  const value = STYLE_NAMES.includes(mode) ? mode : "auto";
  document.documentElement.dataset.style = value === "auto" ? autoStyle() : value;
  try { localStorage.setItem("anx-style", value); } catch { /* storage may be unavailable */ }
  appearanceChanged();
}

export function restoreTheme() {
  try { const mode = localStorage.getItem("anx-theme"); if (mode) setTheme(mode); } catch { /* ignore */ }
  if (!document.documentElement.dataset.style) setStyle(styleMode());
}

/** The 外观 settings: two segmented groups (风格 and 明暗), each applied and remembered at once. */
export function appearanceControls() {
  const group = (label, options, current, apply) => {
    const node = el("div", { class: "segmented appearance-seg", role: "group", "aria-label": label },
      options.map(([value, text]) => el("button", { type: "button", "data-value": value, "aria-pressed": String(current === value),
        onclick: (event) => {
          const chosen = event.currentTarget;
          crossfade(() => { apply(value); for (const button of node.children) button.setAttribute("aria-pressed", String(button === chosen)); });
        } }, text)));
    return node;
  };
  const style = group("外观风格", STYLES, styleMode(), setStyle);
  const theme = group("明暗", THEMES, themeMode(), setTheme);
  return { style, theme };
}

/** Topbar button that opens a small 外观 panel with both groups, so 跟随系统 and the style stay one click away. */
export function appearanceButton() {
  let panel = null;
  const close = () => {
    if (!panel) return;
    leave(panel); panel = null;
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", onKey, true);
    button.setAttribute("aria-expanded", "false");
  };
  const outside = (event) => { if (panel && !panel.contains(event.target) && !button.contains(event.target)) close(); };
  const onKey = (event) => { if (event.key === "Escape") { close(); button.focus(); } };
  const open = () => {
    const { style, theme } = appearanceControls();
    panel = el("div", { class: "menu appearance-menu", role: "dialog", "aria-label": "外观" },
      el("div", { class: "appearance-row" }, el("span", { class: "appearance-label" }, "风格"), style),
      el("div", { class: "appearance-row" }, el("span", { class: "appearance-label" }, "明暗"), theme));
    document.body.append(panel);
    const rect = button.getBoundingClientRect();
    panel.style.position = "fixed";
    panel.style.top = `${Math.round(rect.bottom + 6)}px`;
    const right = Math.max(8, Math.round(window.innerWidth - rect.right));
    panel.style.right = `${right}px`;
    panel.style.maxWidth = `${window.innerWidth - right - 8}px`; // keep an 8px gutter on the left too; the groups wrap
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", onKey, true);
    button.setAttribute("aria-expanded", "true");
    panel.querySelector("button")?.focus();
  };
  const button = el("button", { class: "btn btn-ghost btn-icon", type: "button", "aria-label": "外观", title: "外观",
    "aria-haspopup": "dialog", "aria-expanded": "false", onclick: () => (panel ? close() : open()) }, icon("sun", { size: 18 }));
  return button;
}
