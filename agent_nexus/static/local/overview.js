// Local landing pages (docs/ui-spec.md §4.1). Keep the actual chat and inbox on their own routes.
import { el, mount, icon, fetchJSON, toast, pill, relTime, errorState, skeletonRows } from "/ui/ui.js";
import { hubHost } from "/ui/invite.js";
import { chatCard } from "/ui/chat-page.js";
import { localAgentApi } from "/ui/agent-wire.js";
import { deferralText, isDeferred } from "/ui/update-state.js";
import { remoteHistory } from "/local/remote-history.js";
import { warmLink } from "/local/devices.js";
import { osMark } from "/ui/os-icons.js";

const PROBLEM = new Set(["needs_config", "crashed", "conflict", "invalid", "unhealthy"]);

function card(title, href, body) {
  return el("section", { class: "card flush" },
    el("div", { class: "card-head" }, el("h2", {}, title), href
      ? el("div", { class: "actions" }, el("a", { class: "btn btn-ghost btn-sm", href }, "全部", icon("chevron-right", { size: 14 })))
      : null), body);
}

function hint(...text) {
  return el("div", { class: "card-body" }, el("p", { class: "muted small" }, text));
}

// Keep local cards usable even when a gateway section is slow or unavailable.
function poll(ctx, holder, ms, render) {
  const controller = new AbortController();
  ctx.onLeave(() => controller.abort());
  let busy = false;
  async function load() {
    if (busy || controller.signal.aborted) return;
    busy = true;
    try {
      const content = await render(controller.signal);
      if (!controller.signal.aborted && !holder.contains(document.activeElement)) mount(holder, content);
    } catch (error) {
      if (!controller.signal.aborted) mount(holder, errorState(error, load));
    } finally { busy = false; }
  }
  ctx.every(ms, load);
  load();
}

export function workbenchHeader(page, inbox = false) {
  const actions = el("div", { class: "actions" });
  const link = (href, label, active) => el("a", { class: active ? "tab active" : "tab", href,
    "aria-current": active ? "page" : null }, label);
  mount(page,
    el("div", { class: "page-head workbench-head" },
      el("div", { class: "titles" }, el("h1", {}, "Agent 工作台")), actions),
    el("nav", { class: "tabs workbench-tabs", "aria-label": "Agent 工作台" },
      link("#/", "最近活动", !inbox), link("#/inbox", "收件箱", inbox)));
  return actions;
}

function activity(href, glyph, title, sub, at) {
  return el("a", { class: "list-item clickable", href },
    el("span", { class: "avatar sm" }, icon(glyph, { size: 16 })),
    el("div", { class: "stack grow", style: { gap: 0 } }, el("span", { class: "title truncate" }, title),
      el("span", { class: "sub truncate" }, sub)),
    el("span", { class: "meta faint xs" }, relTime(at)));
}

export function workbenchPage(ctx, projects, cloudState) {
  workbenchHeader(ctx.page);
  const chat = chatCard({ api: localAgentApi(), local: true });
  const recent = el("div", {}, skeletonRows(2));
  const pending = el("div", {}, skeletonRows(2));
  ctx.page.append(el("div", { class: "grid side workbench-cards" },
    el("div", { class: "stack lg" }, chat.node, card("最近项目", "#/projects", recent)),
    card("待处理消息", "#/inbox", pending)));
  ctx.every(30000, () => chat.refresh());
  const join = () => el("a", { href: "#/cloud" }, "连接网关");
  poll(ctx, recent, 30000, async () => {
    if (cloudState()?.state !== "connected") return hint(join(), "后可在不同设备上继续同一个项目。");
    const result = await projects.list();
    if (result.error) throw new Error(result.error);
    const rows = (result.projects || []).filter((p) => p.state !== "archived")
      .sort((a, b) => b.updated_at - a.updated_at).slice(0, 3);
    return rows.length ? el("div", { class: "list inset" }, rows.map((p) =>
      activity(`#/projects/${encodeURIComponent(p.id)}`, "folders", p.name,
        [p.state === "paused" ? "已暂停" : null, p.mentions ? `@你 ${p.mentions}` : null,
          p.unread ? `${p.unread} 条未读` : p.description].filter(Boolean).join(" · "), p.updated_at)))
      : hint("还没有项目。", el("a", { href: "#/projects" }, "新建项目"));
  });
  poll(ctx, pending, 10000, async (signal) => {
    if (cloudState()?.state !== "connected") return hint(join(), "后可收取 Agent 的消息和提问。");
    const data = await fetchJSON("/api/inbox/threads", { quiet: true, signal });
    const asks = new Set((data.open_asks || []).filter((a) => a.state === "open").map((a) => a.thread_id));
    const waiting = (t) => t.open_asks > 0 || asks.has(t.thread_id);
    const rows = (data.threads || []).filter((t) => t.unread > 0 || waiting(t))
      .sort((a, b) => waiting(b) - waiting(a) || b.last_at - a.last_at).slice(0, 5);
    return rows.length ? el("div", { class: "list inset" }, rows.map((t) =>
      activity(`#/inbox/${encodeURIComponent(t.thread_id)}`, waiting(t) ? "circle-question-mark" : "inbox",
        t.subject || "（无主题）", [waiting(t) ? "待回答" : "未读", t.last_from].filter(Boolean).join(" · "), t.last_at)))
      : hint("没有未读消息或待回答的提问。");
  });
}

function quickDevice(device, last, allow) {
  const id = device.device_id;
  const label = { desktop: "远程桌面", terminal: "终端" };
  const services = last?.service === "terminal" ? ["terminal", "desktop"] : ["desktop", "terminal"];
  const mark = osMark(device.os_family);
  return el("div", { class: "list-item quick-device", dataset: { device: id } },
    el("button", { type: "button", class: "quick-open row", title: `查看 ${device.display_name || id} 的详情`,
      onclick: () => { location.hash = `#/devices?device=${encodeURIComponent(id)}`; } },
      mark ? el("span", { class: "row", html: mark.svg, title: mark.label }) : icon("monitor", { size: 18 }),
      el("span", { class: "stack", style: { gap: 0 } },
        el("span", { class: "title truncate" }, device.display_name || id),
        last ? el("span", { class: "sub truncate" }, `${label[last.service]} · ${relTime(last.at)}`) : null)),
    pill(device.online ? "online" : "offline"),
    device.online && allow ? el("div", { class: "row" }, services.filter((s) => device[s]).map((s) =>
      el("a", { class: "btn btn-sm", href: `#/${s}/${encodeURIComponent(id)}`, onpointerenter: () => warmLink(id, s) }, label[s]))) : null);
}

function remoteCards(cloud, data) {
  const peers = (data.devices || []).filter((d) => !d.self && !d.revoked);
  const online = peers.filter((d) => d.online);
  const allow = !data.lock?.locked && data.remote !== false;
  const recent = remoteHistory(cloud).map((entry) => ({ entry, device: peers.find((d) => d.device_id === entry.id) }))
    .filter(({ device }) => device);
  const others = online.filter((d) => !recent.some((r) => r.device === d));
  return [
    allow ? null : el("div", { class: "banner warn" }, data.lock?.locked
      ? "本机已锁定，解锁后才能操作其他设备。" : "网关版本过旧，不支持远程操作。"),
    recent.length ? card("最近远程", null, el("div", { class: "list inset" },
      recent.map(({ entry, device }) => quickDevice(device, entry, allow)))) : null,
    card(`在线设备 · ${online.length} / ${peers.length}`, "#/devices", others.length
      ? el("div", { class: "list inset" }, others.slice(0, 5).map((d) => quickDevice(d, null, allow)))
      : hint(online.length ? "所有在线设备都在最近远程中。" : "当前没有其他在线设备。")),
  ];
}

export function connectionsPage(ctx) {
  const remote = el("div", { class: "stack lg" }, skeletonRows(3));
  const local = el("div", { class: "stack lg" }, skeletonRows(3));
  mount(ctx.page,
    el("div", { class: "page-head overview-head" },
      el("div", { class: "titles" }, el("h1", {}, "设备与连接")),
      el("div", { class: "actions" },
        el("a", { class: "btn", href: "#/devices" }, icon("monitor", { size: 16 }), "全部设备"),
        el("a", { class: "btn btn-primary", href: "#/connectors?open=add-connector" }, icon("plus", { size: 16 }), "添加连接器"))),
    el("div", { class: "grid side" }, remote, local));

  poll(ctx, remote, 10000, async (signal) => {
    const cloud = await fetchJSON("/api/cloud", { quiet: true, signal });
    if (cloud.state !== "connected") return card("在线设备", "#/devices",
      hint(el("a", { href: "#/cloud" }, "连接网关"), "后可在这里打开其他设备的桌面和终端。"));
    const data = await fetchJSON("/api/devices", { quiet: true, signal });
    return remoteCards(cloud, data);
  });
  poll(ctx, local, 10000, async (signal) => {
    const get = (path) => fetchJSON(path, { quiet: true, signal });
    const [{ manager = {} }, { plugins = [] }, cloud, autostart] = await Promise.all([
      get("/api/services"), get("/api/plugins"), get("/api/cloud"), get("/api/app/autostart").catch(() => ({})),
    ]);
    const installed = plugins.filter((p) => p.installed);
    const running = installed.filter((p) => p.status === "running");
    const problems = installed.filter((p) => PROBLEM.has(p.status));
    const update = manager.app_update || {};
    const joined = cloud.state !== "not_joined" && cloud.state !== "revoked";
    const cloudCard = el("section", { class: "card" },
      el("div", { class: "card-head" }, el("h2", {}, "网关"),
        pill(cloud.state === "connected" ? "online" : cloud.state === "not_joined" ? "not_joined" : cloud.state === "revoked" ? "revoked" : cloud.state === "error" ? "error" : "connecting",
          { connected: "已连接", not_joined: "未加入", revoked: "已被吊销", error: "连接错误" }[cloud.state] || "连接中")),
      el("div", { class: "card-body stack" },
        joined ? el("dl", { class: "kv" },
          el("dt", {}, "网关"), el("dd", {}, cloud.hub ? hubHost(cloud.hub) : "—"),
          el("dt", {}, "设备 ID"), el("dd", { class: "mono" }, cloud.agent_id || "—"),
          el("dt", {}, "显示名"), el("dd", {}, cloud.display_name || cloud.hostname || "—"))
          : el("p", { class: "muted small" }, "加入网关后，ChatGPT、Claude 和其他设备上的 Agent 就能用这台电脑的插件，并给你发邮件。"),
        el("div", { class: "row wrap" }, joined
          ? el("a", { class: "btn btn-sm", href: "#/cloud" }, "查看连接", icon("chevron-right", { size: 14 }))
          : el("a", { class: "btn btn-primary btn-sm", href: "#/cloud" }, icon("link", { size: 14 }), "加入网关"))));

    const appCard = el("section", { class: "card" },
      el("div", { class: "card-head" }, el("h2", {}, "应用"), el("span", { class: "tag mono" }, `v${manager.anx}`)),
      el("div", { class: "card-body stack" },
        update.available ? el("div", { class: "banner accent" }, icon("arrow-up-right", { size: 18 }), el("div", { class: "banner-body" },
          el("div", { class: "banner-title" }, `Agent Nexus v${update.version} 已可用`),
          el("div", { class: "muted" }, isDeferred(update) ? `${deferralText(update)} · 当前 v${update.current}` : `当前 v${update.current}`)),
          el("div", { class: "banner-actions" }, el("button", { class: "btn btn-primary btn-sm", type: "button", onclick: async () => {
            try { await fetchJSON("/api/app/update/apply", { method: "POST" }); toast("正在安装更新，完成后会自动重启"); } catch { /* toasted */ }
          } }, isDeferred(update) ? "立即更新" : `更新到 v${update.version}`))) : el("p", { class: "muted small" }, update.checked_at ? `已是最新版本 · 上次检查 ${relTime(update.checked_at)}` : "已是最新版本"),
        autostart.enabled === null || autostart.enabled === undefined ? null : el("label", { class: "switch" },
          el("input", { type: "checkbox", role: "switch", checked: autostart.enabled, disabled: Boolean(autostart.system),
            title: autostart.system ? "核心是系统服务：开机即运行，界面在登录后自动出现" : "", onchange: async (event) => {
            const box = event.currentTarget;
            try {
              const result = await fetchJSON("/api/app/autostart", { method: "PUT", body: { enabled: box.checked } });
              box.checked = Boolean(result.enabled);
              toast(result.enabled ? "已开启开机自启" : "已关闭开机自启");
            } catch { box.checked = !box.checked; }
          } }), el("span"), "开机自动启动"),
        el("a", { class: "btn btn-ghost btn-sm", href: "#/settings", style: { alignSelf: "flex-start" } }, "设置", icon("chevron-right", { size: 14 }))));

    const connectors = card("本机插件", "#/connectors", el("div", { class: "card-body row wrap" },
      el("a", { class: "small", href: "#/connectors?tab=running" }, `${running.length} / ${installed.length} 运行中`),
      problems.length ? el("a", { class: "small", href: "#/connectors?tab=attention" }, `${problems.length} 个需要处理`) : null,
      plugins.some((p) => !p.installed) ? el("a", { class: "small", href: "#/connectors?open=install" }, "安装插件") : null));
    return [cloudCard, connectors, manager.anx ? appCard : null];
  });
}
