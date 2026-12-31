// The local console (docs/ui-spec.md §4): shell, routing, polling. Runs in the Tauri window and any local browser.
import { renderShell, createRouter, fetchJSON, el, mount, restoreTheme, cacheGets, prefetch, appearanceButton, emptyState, enterPage } from "/ui/ui.js";
import { mountInbox } from "/ui/inbox.js";
import { hubHost } from "/ui/invite.js";
import { workbenchHeader, workbenchPage, connectionsPage } from "/local/overview.js";
import { rememberRemote } from "/local/remote-history.js";
import { LINK_TEXT } from "/local/cloud.js";
import { networkPage } from "/local/peer-network.js";
import { settingsPage } from "/local/settings.js";
import { devicesPage, lockButton } from "/local/devices.js";
import { desktopPage, loadNoVNC } from "/local/desktop.js";
import { localConnectorsPage } from "/local/connectors.js";
import { terminalPage, loadVendor } from "/ui/terminal.js";
import { CLIENT_TERMINAL_API } from "/ui/terminal-config.js";
import { agentPage, localAgentApi, loginHandler } from "/ui/agent-wire.js";
import { chatPage } from "/ui/chat-page.js";
import { projectsPage, watchProjectMentions } from "/ui/project-page.js";
import { projectApi } from "/ui/project-wire.js";
import { mountWindowBar } from "/ui/winbar.js";

restoreTheme();
// What the gateway answers (devices, inbox, 插件库): pages show the last answer at once.
const GATEWAY_GETS = ["/api/devices", "/api/inbox/threads", "/api/inbox/summary", "/api/plugin-repo"];
cacheGets(GATEWAY_GETS);

const HOME = "/connections";
// "/cloud?invite=…" (the old join page) and "#/enroll?invite=…" (agentnexus:// deep links) land on #/network.
if (location.pathname === "/cloud") {
  history.replaceState(null, "", `/#/network${location.search}`);
} else if (location.hash.startsWith("#/enroll")) {
  history.replaceState(null, "", `/#/network${location.hash.slice("#/enroll".length)}`);
} else if (!location.hash) {
  // A normal desktop/browser launch has no fragment. An explicit #/ still opens Agent 工作台.
  history.replaceState(history.state, "", "#" + HOME);
}

const NAV = [
  { path: HOME, label: "设备与连接", short: "连接", icon: "network", primary: true, children: [
    { path: "/devices", label: "设备", icon: "monitor", primary: true, also: ["/desktop", "/terminal"] },
    { path: "/connectors", label: "连接器", icon: "plug" },
    { path: "/network", label: "组网", icon: "network" },
  ] },
  { path: "/", label: "Agent 工作台", short: "工作台", icon: "bot", primary: true, also: ["/inbox"], badgeFor: "/inbox", children: [
    { path: "/chat", label: "对话", icon: "message-square", primary: true },
    { path: "/projects", label: "项目", icon: "folders", primary: true },
    { path: "/agent", label: "Agent 配置", icon: "sliders-horizontal" },
  ] },
];

const shell = renderShell(document.body, {
  sub: "本机", nav: NAV, home: HOME, footer: [{ path: "/settings", label: "设置", icon: "settings" }],
  status: { state: "connecting", label: "正在读取…" },
});
shell.setActions(lockButton(), appearanceButton());
// Inside the desktop app: the window bar replaces the native title bar (no-op in a browser; docs/ui-spec.md §1.8).
mountWindowBar(shell);

/** The Tauri shell hides the window without making the document hidden (WebView2); it tells us instead. */
export function visible() {
  return !document.hidden && window.__mcpmNativeVisible !== false;
}

let cleanup = [];
function context(title, { wide = false } = {}) {
  for (const fn of cleanup) fn();
  cleanup = [];
  const section = "/" + router.current().path.split("/")[1];
  const group = NAV.find((g) => g.also?.includes(section) || g.children.some((item) => item.path === section || item.also?.includes(section)));
  shell.setTitle(title, [{ label: group?.label || "本机", href: "#" + (group?.path || HOME) }]);
  shell.page.classList.toggle("wide", wide);
  mount(shell.page);
  enterPage(shell.page, section);
  window.scrollTo(0, 0);
  return {
    page: shell.page, shell,
    every(ms, fn) {
      const timer = setInterval(() => { if (visible()) fn(); }, ms);
      cleanup.push(() => clearInterval(timer));
    },
    onLeave(fn) { cleanup.push(fn); },
    refreshStatus: () => refreshStatus(),
  };
}

const CLOUD_LABEL = {
  connected: (c) => ["online", `已连接 ${hubHost(c.hub || c.url) || "网关"}`],
  connecting: (c) => ["connecting", `正在连接 ${hubHost(c.hub || c.url) || "网关"}`],
  error: () => ["error", "连接错误"],
  revoked: () => ["revoked", "已被吊销"],
  not_joined: () => ["offline", "未连接中心化网关"],
};

let cloudState = null;
let statusPending = false;
let online = false;  // connected to the gateway, or only briefly away from it
let away = "";  // why the link is away while it heals by itself (LINK_TEXT)
let watching;
async function refreshStatus() {
  if (statusPending) return;
  statusPending = true;
  clearTimeout(watching);
  try {
    const cloud = await fetchJSON("/api/cloud", { quiet: true, signal: AbortSignal.timeout(3000) });
    cloudState = cloud;
    const [state, label] = cloud.link ? ["connecting", LINK_TEXT[cloud.link]] : (CLOUD_LABEL[cloud.state] || CLOUD_LABEL.not_joined)(cloud);
    shell.setStatus(state, label);
  } catch {
    cloudState = null;
    shell.setStatus("offline", "网关状态暂不可用");
  }
  statusPending = false;
  const link = cloudState ? cloudState.link || "" : "core";
  if (link) watching = setTimeout(() => { if (visible()) refreshStatus(); }, 1000);
  if (link !== away) {  // the pages that show the gateway's devices follow at once
    away = link;
    window.dispatchEvent(new CustomEvent("anx:link"));
  }
  if (online && cloudState?.link) return;  // back in seconds: the open page and the badges stay
  if (cloudState?.state === "connected") {
    // These badges must not delay route startup or repaint local content.
    const state = cloudState;
    fetchJSON("/api/inbox/summary", { quiet: true, signal: AbortSignal.timeout(3000) }).then(summary => {
      if (cloudState === state) shell.setBadge("/inbox", (summary.unread || 0) + (summary.open_asks || 0));
    }).catch(() => {});
  } else shell.setBadge("/inbox", 0);
  fetchJSON("/api/plugins", { quiet: true, signal: AbortSignal.timeout(3000) }).then(({ plugins }) =>
    shell.setBadge("/connectors", plugins.filter(p => ["needs_config", "crashed", "conflict", "invalid", "unhealthy"].includes(p.status)).length)
  ).catch(() => {});
  const connected = cloudState ? cloudState.state === "connected" : online;
  if (connected !== online) {
    online = connected;
    if (/^\/(projects|inbox)(\/|$)/.test(router.current().path) || router.current().path === "/") router.resolve();
    warm();
    mentions();
  }
}

function remoteContext(title) {
  const ctx = context(title, { wide: true });
  const cloud = cloudState;
  ctx.remoteReady = (id, service) => rememberRemote(cloud, id, service);
  return ctx;
}

function inboxPage({ params }) {
  const ctx = context("收件箱", { wide: true });
  const actions = workbenchHeader(ctx.page, true);
  const holder = el("div");
  ctx.page.append(holder);
  if (cloudState?.state !== "connected") {
    cloudOnly(holder, "收件箱");
    return;
  }
  const inbox = mountInbox(holder, {
    base: "/api/inbox", threadId: params.thread || null,
    onUnread: (unread, asks) => { if (unread !== null) shell.setBadge("/inbox", unread + asks); },
    onOpen: (id) => history.replaceState(null, "", id ? `#/inbox/${encodeURIComponent(id)}` : "#/inbox"),
  });
  mount(actions, inbox.viewerSelect, inbox.composeButton);
  inbox.refresh();
  ctx.every(10000, () => inbox.refresh());
}

function cloudOnly(holder, title) {
  mount(holder, el("section", { class: "card" }, el("div", { class: "card-body stack" },
    emptyState({ icon: "cloud-off", title: title + "需要连接网关",
      text: title === "项目" ? "独立组网尚不支持项目调度。项目成员、消息、文档和记忆保存在中心化网关；断开后仍可使用本机和已配对设备进行普通对话。"
        : "这里的数据由中心化网关保存。无网关时仍可使用本机和已配对设备。",
      action: { label: "打开组网", icon: "network", href: "#/network" } }),
    el("div", { class: "row wrap" }, el("button", { class: "btn", type: "button", onclick: refreshStatus }, "刷新连接状态")))));
}

// One transport for the 对话 page: its chat instance outlives the page (docs/agent-chat.md §16.2).
const agentApi = localAgentApi();
// The 项目 page keeps one instance too; its routes are proxied to the gateway (docs/projects.md §4.1, §12).
const projectsApi = projectApi();
const router = createRouter({
  "/": () => workbenchPage(context("Agent 工作台", { wide: true }), projectsApi, () => cloudState),
  "/connections": () => connectionsPage(context("设备与连接", { wide: true })),
  "/chat": (route) => chatPage(context("对话", { wide: true }), route, { api: agentApi, local: true, onLogin: loginHandler({ local: true }) }),
  "/projects/:id?": (route) => {
    const ctx = context("项目", { wide: true });
    if (cloudState?.state !== "connected") cloudOnly(ctx.page, "项目");
    else projectsPage(ctx, route, { api: agentApi, projects: projectsApi, local: true });
  },
  "/agent": (route) => agentPage(context("Agent 配置", { wide: true }), route, { api: agentApi, local: true }),
  "/plugins/:name?": ({ params, query }) => router.go("/connectors" + (params.name ? "/plugin/" + encodeURIComponent(params.name) : "") +
    (query.size ? "?" + query : ""), { replace: true }),
  "/connectors/plugin/:name": (route) => localConnectorsPage(context("连接器"), route),
  "/network": (route) => networkPage(context("组网"), route),
  "/cloud": ({ query }) => router.go("/network" + (query.size ? "?" + query : ""), { replace: true }),
  "/peer-network": ({ query }) => router.go("/network" + (query.size ? "?" + query : ""), { replace: true }),
  "/devices": (route) => devicesPage(context("设备", { wide: true }), route),
  "/terminal/:device": (route) => terminalPage(remoteContext("终端"), route,
    route.params.device.startsWith("peer.") ? { ...CLIENT_TERMINAL_API, external: null,
      devices: `/api/peer-network/device/${encodeURIComponent(route.params.device)}`,
      back: { label: "组网", href: "#/network" } } : CLIENT_TERMINAL_API),
  "/desktop-passive/:device": (route) => desktopPage(remoteContext("Passive desktop"), { ...route, passive: true }),
  "/desktop/:device": (route) => desktopPage(remoteContext("远程桌面"), route),
  "/connectors": (route) => localConnectorsPage(context("连接器"), route),
  "/inbox/:thread?": inboxPage,
  "/settings": (route) => settingsPage(context("设置"), route),
}, { fallback: HOME });

function warm() {
  if (cloudState?.state !== "connected" || !visible()) return;
  for (const path of ["/api/devices", "/api/inbox/threads", "/api/plugin-repo"]) prefetch(path);
}

/** xterm.js and noVNC while the window is idle: the 终端 / 远程桌面 pages then draw without them. */
function preload() {
  const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 1500));
  idle(() => { loadVendor().catch(() => {}); loadNoVNC().catch(() => {}); }, { timeout: 5000 });
}

router.start();
refreshStatus();
preload();
setInterval(warm, 30000);
setInterval(() => { if (visible()) refreshStatus(); }, 10000);
window.addEventListener("mcpmvisibilitychange", () => { if (visible()) refreshStatus(); });
document.addEventListener("visibilitychange", () => { if (visible()) refreshStatus(); });
// 项目's nav badge (docs/projects.md §12.1): projects live on the gateway, so only while connected to one.
const refreshMentions = watchProjectMentions({ shell, projects: projectsApi });
function mentions() {
  if (cloudState?.state === "connected" && visible()) refreshMentions();
  else if (cloudState && cloudState.state !== "connected" && !cloudState.link) shell.setBadge("/projects", 0);
}
setInterval(mentions, 30000);
