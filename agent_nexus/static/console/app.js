// The gateway console (docs/ui-spec.md §3): shell, routing, polling.
import { renderShell, createRouter, fetchJSON, el, mount, restoreTheme, icon, appearanceButton, enterPage } from "/ui/ui.js";
import { mountInbox } from "/ui/inbox.js";
import { overviewPage, devicesPage, settingsPage, pluginsPage } from "/console/pages.js";
import { renderDownloads } from "/console/downloads.js";
import { connectorsPage } from "/console/connectors.js";
import { terminalPage, loadVendor } from "/ui/terminal.js";
import { topologyPage } from "/console/topology.js";
import { agentPage, cloudAgentApi, loginHandler } from "/ui/agent-wire.js";
import { chatPage } from "/ui/chat-page.js";
import { projectsPage, watchProjectMentions } from "/ui/project-page.js";
import { projectApi } from "/ui/project-wire.js";

restoreTheme();
const NAV = [
  { path: "/", label: "概览", icon: "layout-dashboard", primary: true },
  { path: "/chat", label: "对话", icon: "message-square", primary: true },
  { path: "/projects", label: "项目", icon: "folders", primary: true },
  { path: "/devices", label: "设备", icon: "monitor", primary: true },
  { path: "/agent", label: "Agent", icon: "bot" },
  { path: "/topology", label: "拓扑", icon: "network" },
  { path: "/connectors", label: "连接器", icon: "plug" },
  { path: "/inbox", label: "收件箱", icon: "inbox", primary: true },
  { section: "其他" },
  { path: "/downloads", label: "下载", icon: "download" },
  { path: "/settings", label: "设置", icon: "settings" },
];

window.addEventListener("anx:unauthorized", () => {
  location.href = `/auth/login?next=${encodeURIComponent("/" + location.hash)}`;
});

async function logout() {
  if (typeof BroadcastChannel === "function") {
    const channel = new BroadcastChannel("anx-owner-session");
    channel.postMessage("logout");
    channel.close();
  }
  try { await fetchJSON("/auth/logout", { method: "POST", quiet: true }); } catch { /* signed out anyway */ }
  location.href = "/auth/login";
}


const shell = renderShell(document.body, {
  sub: "云端控制台", nav: NAV, status: { state: "connecting", label: "正在连接网关…" },
  footer: [{ label: "退出登录", icon: "log-out", onClick: logout }],
});
shell.setActions(appearanceButton());

/** Everything a page needs: where to draw, the shell, and a way to poll while it is shown. */
let cleanup = [];
function context(title, { wide = false } = {}) {
  for (const fn of cleanup) fn();
  cleanup = [];
  shell.setTitle(title, [{ label: "云端控制台", href: "#/" }]);
  shell.page.classList.toggle("wide", wide);
  mount(shell.page);
  enterPage(shell.page, location.hash.split(/[/?]/)[1] || "");
  window.scrollTo(0, 0);
  return {
    page: shell.page, shell,
    every(ms, fn) {
      const timer = setInterval(() => { if (!document.hidden) fn(); }, ms);
      cleanup.push(() => clearInterval(timer));
    },
    onLeave(fn) { cleanup.push(fn); },
  };
}

let gatewayInfo = null;
async function refreshStatus() {
  try {
    const summary = await fetchJSON("/api/inbox/summary", { quiet: true });
    shell.setBadge("/inbox", (summary.unread || 0) + (summary.open_asks || 0));
  } catch { /* the mailbox may be disabled */ }
  try {
    const health = await fetchJSON("/healthz", { quiet: true });
    gatewayInfo = health;
    shell.setStatus("online", `网关在线 · v${health.version}`);
  } catch {
    shell.setStatus("offline", "网关不可达");
  }
}

function inboxPage({ params }) {
  const ctx = context("收件箱", { wide: true });
  const holder = el("div");
  const head = el("div", { class: "page-head" },
    el("div", { class: "titles" }, el("h1", {}, "收件箱"),
      el("p", {}, "Agent 发给你（", el("span", { class: "mono" }, "me"), "）的邮件和提问。回复会唤醒对方的会话。")),
    el("div", { class: "actions" }));
  mount(ctx.page, head, holder);
  const inbox = mountInbox(holder, {
    base: "/api/inbox", threadId: params.thread || null,
    onUnread: (unread, asks) => { if (unread !== null) shell.setBadge("/inbox", unread + asks); },
    onOpen: (id) => history.replaceState(null, "", id ? `#/inbox/${encodeURIComponent(id)}` : "#/inbox"),
  });
  mount(head.querySelector(".actions"), inbox.viewerSelect, inbox.composeButton);
  inbox.refresh();
  ctx.every(10000, () => inbox.refresh());
}

async function downloadsPage() {
  const ctx = context("下载");
  const holder = el("div", { class: "stack xl" });
  mount(ctx.page, holder);
  await renderDownloads(holder, { inviteHref: "#/devices?invite=1" });
}

// One transport for the 对话 page: its chat instance outlives the page (docs/agent-chat.md §16.2).
const agentApi = cloudAgentApi();
// The 项目 page keeps one instance too (docs/projects.md §12): its long poll outlives a visit to another page.
const projectsApi = projectApi();
const router = createRouter({
  "/": (route) => overviewPage(context("概览", { wide: true }), route),
  "/chat": (route) => chatPage(context("对话", { wide: true }), route, { api: agentApi, local: false, onLogin: loginHandler() }),
  "/projects/:id?": (route) => projectsPage(context("项目", { wide: true }), route, { api: agentApi, projects: projectsApi, local: false }),
  "/agent": (route) => agentPage(context("Agent", { wide: true }), route, { api: agentApi }),
  "/devices": (route) => devicesPage(context("设备"), route),
  "/topology": (route) => topologyPage(context("拓扑", { wide: true }), route),
  "/connectors": (route) => connectorsPage(context("连接器"), route),
  "/plugins/:device?": ({ params, query }) => router.go("/connectors/devices" + (params.device ? "/" + encodeURIComponent(params.device) : "") +
    (query.size ? "?" + query : ""), { replace: true }),
  "/connectors/devices/:device?": (route) => pluginsPage(context("连接器"), route),
  "/terminal/:device": (route) => terminalPage(context("终端", { wide: true }), route),
  "/inbox/:thread?": inboxPage,
  "/downloads": downloadsPage,
  "/settings": (route) => settingsPage(context("设置"), route),
}, { fallback: "/" });
router.start();
// xterm.js while idle: the 终端 page then draws without loading it
(window.requestIdleCallback || ((fn) => setTimeout(fn, 1500)))(() => loadVendor().catch(() => {}), { timeout: 5000 });
refreshStatus();
setInterval(() => { if (!document.hidden) refreshStatus(); }, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshStatus(); });
// 项目's nav badge: Agents' @主人 not read yet (docs/projects.md §12.1)
const refreshMentions = watchProjectMentions({ shell, projects: projectsApi });
refreshMentions();
setInterval(() => { if (!document.hidden) refreshMentions(); }, 30000);
export { gatewayInfo };
