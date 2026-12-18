// The local console (docs/ui-spec.md §4): shell, routing, polling. Runs in the Tauri window and any local browser.
import { renderShell, createRouter, fetchJSON, el, mount, restoreTheme, cacheGets, prefetch, appearanceButton } from "/ui/ui.js";
import { mountInbox } from "/ui/inbox.js";
import { hubHost } from "/ui/invite.js";
import { workbenchHeader, workbenchPage, connectionsPage } from "/local/overview.js";
import { rememberRemote } from "/local/remote-history.js";
import { cloudPage } from "/local/cloud.js";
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
// "/cloud?invite=…" (the old join page) and "#/enroll?invite=…" (agentnexus:// deep links) land on #/cloud.
if (location.pathname === "/cloud") {
  history.replaceState(null, "", `/#/cloud${location.search}`);
} else if (location.hash.startsWith("#/enroll")) {
  history.replaceState(null, "", `/#/cloud${location.hash.slice("#/enroll".length)}`);
} else if (!location.hash) {
  // A normal desktop/browser launch has no fragment. An explicit #/ still opens Agent 工作台.
  history.replaceState(history.state, "", "#" + HOME);
}

const NAV = [
  { path: HOME, label: "设备与连接", short: "连接", icon: "network", primary: true, children: [
    { path: "/devices", label: "设备", icon: "monitor", primary: true, also: ["/desktop", "/terminal"] },
    { path: "/connectors", label: "连接器", icon: "plug" },
    { path: "/cloud", label: "网关", icon: "cloud" },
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
  not_joined: () => ["offline", "仅本机 · 未加入网关"],
};

let cloudState = null;
async function refreshStatus() {
  try {
    const cloud = await fetchJSON("/api/cloud", { quiet: true });
    cloudState = cloud;
    const [state, label] = (CLOUD_LABEL[cloud.state] || CLOUD_LABEL.not_joined)(cloud);
    shell.setStatus(state, label);
  } catch {
    cloudState = null;
    shell.setStatus("offline", "本机服务不可达");
  }
  if (cloudState?.state === "connected") {
    try {
      const summary = await fetchJSON("/api/inbox/summary", { quiet: true });
      shell.setBadge("/inbox", (summary.unread || 0) + (summary.open_asks || 0));
    } catch { shell.setBadge("/inbox", 0); }
  } else shell.setBadge("/inbox", 0);
  try {
    const { plugins } = await fetchJSON("/api/plugins", { quiet: true });
    shell.setBadge("/connectors", plugins.filter((p) => ["needs_config", "crashed", "conflict", "invalid", "unhealthy"].includes(p.status)).length);
  } catch { /* the plugins page shows its own error */ }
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
  if (cloudState && cloudState.state !== "connected") {
    import("/ui/ui.js").then(({ emptyState }) => mount(holder, el("section", { class: "card" }, el("div", { class: "card-body" },
      emptyState({ icon: "cloud-off", title: "收件箱需要连接网关", text: "邮件存放在网关上。加入网关后，这里会显示 Agent 发给你的邮件和提问。",
        action: { label: "连接云端", icon: "cloud", href: "#/cloud" } })))));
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

// One transport for the 对话 page: its chat instance outlives the page (docs/agent-chat.md §16.2).
const agentApi = localAgentApi();
// The 项目 page keeps one instance too; its routes are proxied to the gateway (docs/projects.md §4.1, §12).
const projectsApi = projectApi();
const router = createRouter({
  "/": () => workbenchPage(context("Agent 工作台", { wide: true }), projectsApi, () => cloudState),
  "/connections": () => connectionsPage(context("设备与连接", { wide: true })),
  "/chat": (route) => chatPage(context("对话", { wide: true }), route, { api: agentApi, local: true, onLogin: loginHandler({ local: true }) }),
  "/projects/:id?": (route) => projectsPage(context("项目", { wide: true }), route, { api: agentApi, projects: projectsApi, local: true }),
  "/agent": (route) => agentPage(context("Agent 配置", { wide: true }), route, { api: agentApi, local: true }),
  "/plugins/:name?": ({ params, query }) => router.go("/connectors" + (params.name ? "/plugin/" + encodeURIComponent(params.name) : "") +
    (query.size ? "?" + query : ""), { replace: true }),
  "/connectors/plugin/:name": (route) => localConnectorsPage(context("连接器"), route),
  "/cloud": (route) => cloudPage(context("网关"), route),
  "/devices": (route) => devicesPage(context("设备", { wide: true }), route),
  "/terminal/:device": (route) => terminalPage(remoteContext("终端"), route, CLIENT_TERMINAL_API),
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

refreshStatus().finally(() => { router.start(); warm(); preload(); mentions(); });
setInterval(warm, 30000);
setInterval(() => { if (visible()) refreshStatus(); }, 10000);
window.addEventListener("mcpmvisibilitychange", () => { if (visible()) refreshStatus(); });
document.addEventListener("visibilitychange", () => { if (visible()) refreshStatus(); });
// 项目's nav badge (docs/projects.md §12.1): projects live on the gateway, so only while connected to one.
const refreshMentions = watchProjectMentions({ shell, projects: projectsApi });
function mentions() {
  if (cloudState?.state === "connected" && visible()) refreshMentions();
  else if (cloudState && cloudState.state !== "connected") shell.setBadge("/projects", 0);
}
setInterval(mentions, 30000);
