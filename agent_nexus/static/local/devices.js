// The client's 设备 page (private-network model): every device of the gateway, with 终端,
// 在本机终端打开, 吊销 and 删除 -- as this device, unless it is locked.
import { viewerLink } from "/ui/viewer-window.js";
import { el, mount, icon, iconHTML, fetchJSON, toast, modal, confirmDialog, emptyState, errorState, pill, relTime, leave } from "/ui/ui.js";
import { osMark } from "/ui/os-icons.js";
import { openFiles } from "/local/files.js";
import { createDeviceActivity, deviceExecutionRoute } from "/local/device-activity.js";
import { portMappingDialog, trustedPortTargets } from "/local/port-mapping.js";
import { topology, topologySignature, localEdges, loadWorld, linkText } from "/ui/topology.js";
import { relayDialog, relayEditable, relayTag } from "/ui/relay.js";
import { macPermissionGaps, macPermissionText } from "/local/desktop-protocol.js";
import { LINK_TEXT } from "/local/cloud.js";

const warmedAt = new Map();
/** The pointer is on a 终端 / 远程桌面 button: the client fetches the ticket and starts the
 *  tunnel now, so the page that opens on the click has less to wait for. */
export function warmLink(deviceId, service) {
  const key = `${deviceId} ${service}`;
  if (Date.now() - (warmedAt.get(key) || 0) < 20000) return;
  warmedAt.set(key, Date.now());
  fetchJSON(`/api/remote/devices/${encodeURIComponent(deviceId)}/warm?service=${service}`, { method: "POST", quiet: true, keepCache: true })
    .catch(() => {});
}

/** How this device reaches another one right now (/api/remote/connections). */
function connText(device, conn) {
  // No route until there is a connection: they are built on demand, so "none yet" is the normal case
  if (!device.online || device.self || !conn) return null;
  const link = { kind: conn.state, via: conn.via, rtt_ms: conn.rtt_ms };
  const text = conn.state === "direct" && conn.pinned ? linkText(link).replace("直连", "常驻直连") : linkText(link);
  return el("span", { title: conn.route || "" }, text);
}

/** 在线 with this device's round trip to the gateway (links/1), 离线, 已吊销. */
function presencePill(device, gatewayRtt) {
  if (device.revoked) return pill("revoked");
  if (!device.online) return pill("offline");
  const rtt = device.self ? gatewayRtt : device.gateway_rtt_ms;
  return pill("online", rtt != null ? `在线 · ${rtt}ms` : "在线");
}

function savedView() {
  try {
    const value = localStorage.getItem("anx.devices.view");
    if (value === "map") return "globe";  // the flat map is gone; the globe shows the same
    return ["topology", "globe"].includes(value) ? value : "list";
  } catch { return "list"; }
}

function savedScope() {
  try { return localStorage.getItem("anx.devices.scope") === "global" ? "global" : "local"; } catch { return "local"; }
}

function avatar(device) {
  const mark = osMark(device.os_family);
  if (mark) return el("span", { class: "avatar os-mark", title: mark.label, "aria-label": mark.label, html: mark.svg });
  return el("span", { class: "avatar" }, icon(device.platform === "linux" ? "server" : "monitor", { size: 16 }));
}

function menu(anchor, items) {
  const rect = anchor.getBoundingClientRect();
  const node = el("div", { class: "menu floating", role: "menu" }, items.map((item) => el("button", {
    class: `menu-item ${item.danger ? "danger" : ""}`, type: "button", role: "menuitem", disabled: item.disabled || null,
    onclick: () => { close(); anchor.focus({ preventScroll: true }); item.onClick(); } }, icon(item.icon, { size: 14 }), item.label)));
  document.body.append(node);
  const width = node.offsetWidth || 180;
  node.style.top = `${window.scrollY + Math.max(4, Math.min(rect.bottom + 4, innerHeight - node.offsetHeight - 4))}px`;
  node.style.left = `${Math.max(8, Math.min(window.scrollX + rect.right - width, window.scrollX + document.documentElement.clientWidth - width - 8))}px`;
  const events = new AbortController();
  function close() {
    events.abort();
    leave(node);
    anchor.setAttribute("aria-expanded", "false");
  }
  const outside = (e) => { if (!node.contains(e.target) && !anchor.contains(e.target)) close(); };
  for (const event of ["pointerdown", "focusin"]) document.addEventListener(event, outside, { signal: events.signal });
  node.addEventListener("keydown", (e) => {
    if (e.key === "Escape" || e.key === "Tab") { close(); anchor.focus({ preventScroll: true }); }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const options = Array.from(node.querySelectorAll("button:enabled"));
      const index = options.indexOf(document.activeElement);
      options[(index + (e.key === "ArrowDown" ? 1 : -1) + options.length) % options.length]?.focus();
    }
  });
  anchor.setAttribute("aria-expanded", "true");
  node.querySelector("button:enabled")?.focus();
  return close;
}

export async function devicesPage(ctx, { query } = {}) {
  const { page } = ctx;
  const tools = el("div", { class: "device-views" });
  const head = el("div", { class: "row between wrap device-heading" }, el("h1", {}, "设备"), tools);
  const holder = el("div", { class: "stack lg device-body" });
  const alerts = el("div", { class: "stack" });
  const globalExecution = el("div", { class: "device-exec-global" });
  mount(page, head, alerts, holder, globalExecution);

  let selected = query?.get("device") || null;
  let view = selected ? "list" : savedView();
  let scope = savedScope();
  let last = null;
  let drawn = "";
  let request;
  let disposed = false;
  let closeMenu;
  let preview;
  let currentKey;
  let globalExecutionKey;
  const activity = createDeviceActivity();
  const narrow = matchMedia("(max-width: 680px)");
  const search = el("input", { class: "input", type: "search", placeholder: "搜索设备", "aria-label": "搜索设备", oninput: filterRows });
  const list = el("div", { class: "device-rows" });
  const detail = el("section", { class: "device-detail", "aria-label": "设备详情" });
  const directory = el("div", { class: "device-directory" },
    el("aside", { class: "device-rail", "aria-label": "设备列表" }, search, list), detail);
  if (selected) directory.classList.add("picked");

  // A page refresh must see a fresh lock/catalog, not a stale-while-revalidate reply.
  async function load() {
    if (disposed) return;
    request?.abort();
    request = new AbortController();
    const { signal } = request;
    const get = (path) => fetchJSON(path, { quiet: true, signal });
    try {
      const connections = get("/api/remote/connections").catch(() => ({}));
      const topology = view !== "list" && scope === "global" ? get("/api/topology").catch(error => ({ error })) : null;
      const devices = await get("/api/devices");
      if (signal.aborted) return;
      if (devices.link && !last?.link) ctx.refreshStatus?.();  // (it watches the link: anx:link once it is back)
      if (devices.link && !devices.gateway_id && last?.gateway_id) {  // the local service restarted and has no list yet
        render({ ...last, link: devices.link, lock: devices.lock });
        return;
      }
      const sameGateway = devices.gateway_id && devices.gateway_id === last?.gateway_id;
      // A fresh authenticated device catalog is enough for list/detail. RTT, topology
      // and the local Mac's optional permissions must not hold up all other devices.
      render({ ...devices, conns: sameGateway ? last.conns : {}, network: sameGateway ? last.network : null });
      const permissions = freshMacPermissions(devices.devices, signal);
      const [conns, network] = await Promise.all([connections, topology]);
      if (signal.aborted) return;
      devices.link ||= conns.gateway?.link;
      if (conns.gateway?.online === false && devices.gateway_id && !devices.link) {
        const self = devices.devices?.find(device => device.self);
        if (devices.active_exec_self === true && self) {
          render({ ...devices, devices: [self], gateway_id: null, active_exec_local: false, conns, network: null });
          return;
        }
        throw Object.assign(new Error(), { status: 409 });
      }
      render({ ...devices, conns, network });
      if (await permissions && !signal.aborted) render({ ...devices, conns, network });
    } catch (error) {
      if (signal.aborted) return;
      if (last?.gateway_id && (!error.status || error.status >= 500)) {
        render({ ...last, link: error.status ? "reconnecting" : "core" });
        ctx.refreshStatus?.();
        return;
      }
      last = null;
      page.classList.remove("page-device-list");
      forgetDetail();
      mount(alerts);
      if (error.status === 409) {
        mount(holder, emptyState({ icon: "cloud-off", title: "还没有连接网关", text: "这里列出中心化网关管理的设备。与网关断开时，已配对设备仍可从组网打开。",
          action: { label: "打开组网", icon: "network", href: "#/network" } }));
      } else mount(holder, errorState(error, load));
    }
  }

  async function setView(next) {
    if (view === next) return;
    forgetDetail();
    view = next;
    drawn = "";
    if (next === "globe") await loadWorld();
    if (disposed || view !== next) return;
    try { localStorage.setItem("anx.devices.view", next); } catch { /* private mode */ }
    if (next !== "list") rememberSelection(null);
    mount(tools, switcher());
    if (last) render(last);
    if (scope === "global" && next !== "list") load();
  }

  function setScope(next) {
    if (scope === next) return;
    forgetDetail();
    scope = next;
    drawn = "";
    try { localStorage.setItem("anx.devices.scope", next); } catch { /* private mode */ }
    mount(tools, switcher());
    if (last) render(last);
    load();
  }

  function switcher() {
    const option = (key, label, glyph) => el("button", { type: "button", "aria-pressed": view === key ? "true" : "false",
      onclick: () => setView(key) }, icon(glyph, { size: 14 }), label);
    const views = el("div", { class: "segmented", role: "group", "aria-label": "显示方式" },
      option("list", "列表", "list"), option("topology", "拓扑", "network"), option("globe", "地球", "globe"));
    if (view === "list") return views;
    const lens = (key, label, title) => el("button", { type: "button", "aria-pressed": scope === key ? "true" : "false", title,
      onclick: () => setScope(key) }, label);
    return el("div", { class: "row wrap" },
      el("div", { class: "segmented", role: "group", "aria-label": "视角" },
        lens("local", "本机", "本机怎样连到每台设备"), lens("global", "全网", "所有设备之间实际在用的连接（网关汇总）")), views);
  }

  /** What this device may do to another one right now, and why not. */
  function abilities(device, locked, remote) {
    const blocked = locked ? "这台设备已锁定" : device.revoked ? "这台设备已吊销" : !device.online ? "设备不在线"
      : !remote ? "网关版本较旧" : device.self ? "当前设备" : "";
    return {
      terminal: !blocked && !!device.terminal, why: blocked || "对方不支持远程终端",
      files: !blocked && !!device.files, whyFiles: blocked || "对方不支持文件传输",
      desktop: !blocked && !!device.desktop, whyDesktop: blocked || "对方没有可共享的桌面",
      server: !blocked && !!device.server_desktop,
    };
  }

  function render(data) {
    last = data;
    const { devices = [], lock = {}, remote = true, conns = {}, network = null, gateway: listed = {}, link } = data;
    const locked = !!lock.locked;
    const me = devices.find((d) => d.self);
    page.classList.toggle("page-device-list", view === "list" && devices.length > 0);
    mount(alerts,
      link ? el("div", { class: "banner info", role: "status" }, icon("refresh-cw", { size: 18 }), `${LINK_TEXT[link]}…`) : null,
      locked ? el("div", { class: "banner warn" }, icon("lock", { size: 18 }), "本机已锁定，解锁后才能操作其他设备。") : null,
      !remote && !link ? el("div", { class: "banner info" }, icon("info", { size: 18 }), "网关版本较旧，升级后才能远程操作。") : null);
    if (view === "list") {
      if (!devices.length) {
        forgetDetail();
        mount(holder, emptyState({ icon: "monitor", title: "暂无设备", action: { label: "查看网关", href: "#/network" } }));
        return;
      }
      renderList(devices);
      return;
    }
    renderGlobalExecution(locked);
    const global = scope === "global" && network && !network.error;
    const picture = global
      ? { devices: network.devices || devices, edges: network.edges || [], scope: "global",
          gateway: { ...(conns.gateway || {}), geo: network.gateway?.geo || listed.geo || null } }
      : { devices, edges: localEdges(conns, me?.device_id, devices), mesh: conns.mesh, scope: "local",
          gateway: { ...(conns.gateway || {}), geo: listed.geo || null } };
    // A refresh that changes nothing in the picture keeps its animations and open panel.
    const signature = `${view}|${scope}|${locked}|${remote}|${topologySignature(picture)}`;
    if (signature === drawn && holder.querySelector(".topo")) return;
    drawn = signature;
    const others = devices.filter((d) => !d.self);
    mount(holder,
      me ? el("section", { class: "card" }, el("div", { class: "card-body row wrap" }, avatar(me),
        el("div", { class: "stack grow" }, el("span", { class: "title" }, me.display_name, " · 本机"), relayTag(me)),
        presencePill(me, conns.gateway?.rtt_ms), macGrant(me),
        relayEditable(me) ? el("button", { class: "btn btn-ghost btn-sm btn-icon", type: "button", "aria-label": "中转设置", title: "中转设置",
          disabled: locked || null, html: iconHTML("network", { size: 16 }), onclick: () => editRelay(me) }) : null)) : null,
      meshSummary(conns) ? el("span", { class: "muted small" }, meshSummary(conns)) : null,
      scope === "global" && network?.error ? el("div", { class: "banner info" }, icon("info", { size: 18 }),
        el("div", { class: "banner-body" }, el("div", { class: "banner-title" }, "暂时看不到全网连接"),
          el("div", { class: "muted" }, network.error.message || "网关需要 0.8.18 以上"))) : null,
      others.length ? el("section", { class: "card" }, el("div", { class: "card-body" },
        topology(picture, {
          can: (device) => abilities(device, locked, remote),
          terminal: (device) => viewerLink("terminal", device.device_id, last.gateway_id).open(),
          files: (device) => openFiles(device),
          desktop: (device) => viewerLink("desktop", device.device_id, last.gateway_id).open(),
          server: (device) => viewerLink("server", device.device_id, last.gateway_id).open(),
          connect: (device) => connect(device),
          locate: locked ? null : (device, location) => locate(device, location),
        }, { layout: view === "topology" ? "rings" : view })))
        : emptyState({ icon: "monitor", title: "网关里还没有其他设备", text: "前往网关生成邀请码，让其他电脑加入。", compact: true }));
  }

  /** The 本机 card's Mac permissions come from the gateway's presence, which the client refreshes with
   *  its catalog (about every 30 s): while one is missing, ask this Mac itself (GET /api/desktop/permissions)
   *  so a grant shows on the next refresh (10 s, or at once after a button) instead of up to a minute on. */
  async function freshMacPermissions(devices = [], signal) {
    const me = devices.find((d) => d.self);
    if (!macPermissionGaps(me).length) return;
    try {
      const local = await fetchJSON("/api/desktop/permissions", { quiet: true, signal });
      if (local?.supported && !signal.aborted) {
        me.desktop_mac_permissions = { screen: local.screen ?? null, accessibility: local.accessibility ?? null };
        return true;
      }
    } catch { /* the gateway's word stands */ }
  }

  /** This Mac lacks 屏幕录制 / 辅助功能 for the remote desktop (vnc_mac.permissions): ask macOS from here
   *  (POST /api/desktop/permissions, through the desktop app so the entry is "Agent Nexus") or open the
   *  pane. Only on the 本机 card: macOS takes the grant only from someone at this Mac. */
  function macGrant(device) {
    const gaps = macPermissionGaps(device);
    if (!gaps.length) return null;
    const ask = async (action, done) => {
      try {
        const result = await fetchJSON("/api/desktop/permissions", { method: "POST", body: { action } });
        toast(done(result));
      } catch { /* toasted */ }
      load();
    };
    return el("span", { class: "row", style: { gap: "6px" } },
      el("button", { class: "btn btn-sm btn-primary", type: "button", title: macPermissionText(gaps),
        onclick: () => ask("request", () => "已请求授权：在弹出的窗口或 系统设置 → 隐私与安全性 里允许 Agent Nexus，然后重新打开它") },
      icon("shield-check", { size: 14 }), `授予${gaps.map((g) => g.label).join("/")}权限`),
      // one 打开设置 per missing permission: each is its own pane
      gaps.map((gap) => el("button", { class: "btn btn-sm btn-ghost", type: "button", title: `打开 系统设置 → 隐私与安全性 → ${gap.label}`,
        onclick: () => ask(gap.action, () => `已打开「${gap.label}」设置`) }, gaps.length > 1 ? `打开${gap.label}设置` : "打开设置")));
  }

  function meshSummary(conns) {
    const mesh = conns.mesh;
    if (!mesh || !mesh.enabled) return "";
    if (mesh.role === "relay") return "本机是中转设备，转发其他设备的加密流量";
    const home = (mesh.home || []).map((h) => `${nameOf(h.device_id)}（${h.rtt_ms}ms）`);
    return home.length ? `家中转：${home.join("、")}` : "正在选择家中转…";
  }

  function nameOf(id) {
    return (last?.devices || []).find((d) => d.device_id === id)?.display_name || id;
  }

  async function locate(device, location) {
    try {
      await fetchJSON(`/api/devices/${encodeURIComponent(device.device_id)}/location`, { method: "PUT", body: { location } });
      toast(location ? `已把 ${device.display_name} 放到这里` : `${device.display_name} 改回按 IP 自动定位`);
    } catch { /* toasted */ }
    drawn = "";
    load();
  }

  async function connect(device) {
    try {
      const result = await fetchJSON(`/api/remote/devices/${encodeURIComponent(device.device_id)}/connect`, { method: "POST" });
      toast(`已连上 ${device.display_name}：${(result.route || "").split("（")[0]}`);
    } catch { /* toasted */ }
    load();
  }

  /** Another Mac without 屏幕录制 / 辅助功能: says so before 远程桌面 is opened (the grant is made at that Mac). */
  function macTag(device) {
    const gaps = macPermissionGaps(device);
    if (!gaps.length) return null;
    return el("span", { class: "tag", style: { marginLeft: "6px" }, title: macPermissionText(gaps) },
      icon("triangle-alert", { size: 11 }), gaps.some((g) => g.kind === "screen") ? "需要屏幕录制权限" : "只能查看");
  }

  function rememberSelection(id) {
    history.replaceState(history.state, "", id ? `#/devices?device=${encodeURIComponent(id)}` : "#/devices");
  }

  function filterRows() {
    const term = search.value.trim().toLowerCase();
    let shown = 0;
    for (const button of list.querySelectorAll(".device-row")) {
      button.hidden = !button.title.toLowerCase().includes(term);
      if (!button.hidden) shown++;
    }
    list.lastElementChild.hidden = !!shown;
  }

  function choose(deviceId) {
    if (narrow.matches && !directory.classList.contains("picked")) currentKey = null;
    selected = deviceId;
    directory.classList.add("picked");
    rememberSelection(deviceId);
    renderList(last.devices);
    if (narrow.matches) detail.querySelector(".device-back")?.focus();
  }

  function backToList() {
    activity.detach();
    currentKey = null;
    preview?.reset();
    directory.classList.remove("picked");
    rememberSelection(null);
    const current = list.querySelector('[aria-current="true"]');
    (current && !current.hidden ? current : search).focus();
  }

  function renderList(devices) {
    // Keep the explicitly identified local device first, without reordering peers.
    // Prefer the local record if the directory contains the same ID twice.
    const self = devices.find((device) => device.self);
    const seen = new Set();
    devices = (self ? [self, ...devices] : devices).filter((device) => {
      if (seen.has(device.device_id)) return false;
      seen.add(device.device_id);
      return true;
    });
    // Polling should not reset the filter, keyboard focus, scroll position or a manually requested image.
    if (!directory.isConnected) mount(holder, directory);
    let target = devices.find((d) => d.device_id === selected);
    if (!target) {
      if (selected) { directory.classList.remove("picked"); rememberSelection(null); }
      const peers = devices.filter((d) => !d.self && !d.revoked);
      target = peers.find((d) => d.online && d.desktop) || peers.find((d) => d.online) || peers[0] || devices[0];
      selected = target.device_id;
    }
    const rowsKey = JSON.stringify(devices.map((d) => [d.device_id, d.display_name, d.online, d.revoked, d.os_family, d.platform, d.self]));
    if (drawn !== rowsKey) {
      const focus = list.contains(document.activeElement) && document.activeElement.dataset.device;
      const scroll = list.scrollTop;
      drawn = rowsKey;
      mount(list, devices.map((device) => {
        const name = device.display_name || device.device_id;
        const state = device.revoked ? "revoked" : device.online ? "online" : "offline";
        const label = { online: "在线", offline: "离线", revoked: "已吊销" }[state];
        return el("button", { type: "button", class: "device-row", dataset: { device: device.device_id },
          title: `${name}${device.self ? " · 本机" : ""} · ${device.device_id}`, "aria-label": `${name}${device.self ? " · 本机" : ""} · ${label}`,
          onclick: () => choose(device.device_id) },
          el("span", { class: "device-dot", title: label, dataset: { state } }), avatar(device),
          el("span", { class: "truncate" }, name), device.self ? el("span", { class: "faint xs" }, "本机") : null);
      }), el("p", { class: "device-no-results muted small" }, "没有匹配的设备"));
      filterRows();
      list.scrollTop = scroll;
      if (focus) Array.from(list.children).find((row) => row.dataset.device === focus)?.focus({ preventScroll: true });
    }
    for (const row of list.querySelectorAll(".device-row")) row.setAttribute("aria-current", String(row.dataset.device === selected));

    const { lock, remote = true, conns, link, gateway_id, active_exec_local, active_exec_self } = last;
    const locked = !!lock?.locked;
    const d = target;
    // Do not retain a screen across enrollments, reconnects, capability changes or lock transitions.
    const key = JSON.stringify([gateway_id, link, active_exec_local === true, active_exec_self === true, conns.gateway?.online, conns.gateway?.origin, conns.me, selected, locked, remote,
      d.self, d.online, d.revoked, d.last_connected_at, d.desktop, d.desktop_mac_permissions, d.files,
      d.terminal, d.port_mapping, d.port_mapping_auto, d.display_name, d.locked, d.relay_capable, d.relay_on, d.relay_tier, d.relay_mode, d.relay_allow,
      d.relay_local, d.relay_managed, d.relay_max_streams, d.relay_max_members, d.enrolled_via]);
    if (currentKey !== key) {
      forgetDetail();
      currentKey = key;
      mount(detail, deviceDetail(d, abilities(d, locked, remote), locked));
      if (!locked && (!narrow.matches || directory.classList.contains("picked"))) {
        const inline = detail.querySelector(".device-activity-inline");
        activity.attach(inline, d.device_id, deviceName, inline?.dataset.selfOnly === "true");
      }
      detail.scrollTop = 0;
    }
    const rtt = d.self ? conns.gateway?.rtt_ms : d.gateway_rtt_ms;
    mount(detail.querySelector(".device-link"),
      d.online && !d.revoked && rtt != null ? el("span", {}, `到网关 ${rtt} ms`) : null,
      d.revoked ? null : connText(d, conns.devices?.[selected]),
      d.self ? meshSummary(conns) : null);
  }

  function executionCard(reason, global = false, localSelf = false) {
    return el("section", { class: "card device-activity", "aria-label": global ? "全网活跃连接" : "活跃连接" },
      el("div", { class: "card-body stack" }, el("div", { class: "row between wrap" },
        el("h3", {}, global ? "全网活跃连接" : "活跃连接"),
        localSelf ? el("span", { class: "tag" }, "仅本机") : null),
        reason ? el("p", { class: "muted small", role: "status" }, reason)
          : el("div", { class: "owner-exec-list device-activity-inline",
            dataset: localSelf ? { selfOnly: "true" } : {} })));
  }

  function deviceName(id) {
    return last?.devices?.find(peer => peer.device_id === id)?.display_name || id;
  }

  function renderGlobalExecution(locked) {
    const joined = scope === "global" && !!last.gateway_id;
    const localSelf = scope !== "global" && !last.gateway_id
      && last.active_exec_self === true && last.devices?.find(device => device.self);
    const reason = locked ? "解锁本机后可查看。"
      : joined && last.link ? `${LINK_TEXT[last.link]}…`
      : joined && last.active_exec_local !== true ? "当前网关未提供活跃连接，暂时无法显示。" : "";
    const key = JSON.stringify([joined, localSelf?.device_id, reason, last.conns?.gateway?.online, last.conns?.me]);
    if (globalExecutionKey === key) return;
    globalExecutionKey = key;
    activity.detach();
    mount(globalExecution, joined || localSelf ? executionCard(reason, joined, !!localSelf) : null);
    if ((joined || localSelf) && !reason) {
      activity.attach(globalExecution.querySelector(".device-activity-inline"),
        localSelf ? localSelf.device_id : null, deviceName, !!localSelf);
    }
  }

  function forgetDetail() {
    activity.detach();
    preview?.reset();
    preview = null;
    closeMenu?.();
    closeMenu = null;
    currentKey = null;
    globalExecutionKey = null;
    mount(globalExecution);
    mount(detail);
  }

  function moreButton(device, can, locked) {
    const items = [
      ...(can.desktop && can.server ? [{ label: "服务器桌面", icon: "server", onClick: () => viewerLink("server", device.device_id, last.gateway_id).open() }] : []),
      { label: "启动 Codex", icon: "zap", disabled: !can.terminal, onClick: () => viewerLink("terminal", device.device_id, last.gateway_id, { run: "codex" }).open() },
      { label: "在本机终端打开", icon: "external-link", disabled: !can.terminal, onClick: () => external(device) },
      { label: "预先建立连接", icon: "plug", disabled: !can.terminal, onClick: () => connect(device) },
      { label: device.revoked ? "已吊销" : "吊销", icon: "circle-x", danger: true, disabled: locked || device.revoked, onClick: () => revoke(device) },
      { label: "删除", icon: "trash", danger: true, disabled: locked || device.online, onClick: () => remove(device) },
    ];
    return el("button", { class: "device-action device-more", type: "button", "aria-label": "更多操作", title: "更多操作",
      "aria-expanded": "false", "aria-haspopup": "menu", disabled: items.every((item) => item.disabled),
      onclick: ({ currentTarget }) => {
        const wasOpen = currentTarget.getAttribute("aria-expanded") === "true";
        closeMenu?.();
        if (!wasOpen) closeMenu = menu(currentTarget, items);
      } }, icon("grid-2x2", { size: 18 }));
  }

  function deviceDetail(device, can, locked) {
    const name = device.display_name || device.device_id;
    const terminal = viewerLink("terminal", device.device_id, last.gateway_id);
    const me = device.self ? device : null;
    const gatewayId = last.gateway_id;
    const selfAutoPorts = !!gatewayId && !!me && trustedPortTargets(last.devices || []).length > 0;
    const portsBlocked = locked ? "本机已锁定" : !device.online || device.revoked ? "设备不可用"
      : !gatewayId || last.remote === false || !device.port_mapping ? "这台设备或网关尚不支持端口映射" : "";
    const showPorts = () => portMappingDialog(device, last.devices, gatewayId, () =>
      !disposed && view === "list" && selected === device.device_id && last?.gateway_id === gatewayId &&
      !last.lock?.locked && !!last.devices?.find((d) => d.device_id === selected && d.online && !d.revoked));
    const button = (label, glyph, { enabled, title, href, target, action, warm, note }) => el(href ? "a" : "button", {
      type: href ? null : "button", class: "device-action", href: enabled ? href : null, target: enabled ? target : null, title,
      disabled: !href && !enabled, "aria-disabled": enabled ? null : "true",
      onpointerenter: enabled && warm ? () => warmLink(device.device_id, warm) : null, onclick: enabled ? action : null,
    }, icon(glyph, { size: 16 }), el("span", { class: "device-action-copy" }, label, note ? el("small", {}, note) : null));
    // This is gateway-side administration, so an offline relay can still be configured.
    const relayBlocked = locked ? "本机已锁定"
      : device.revoked ? "设备已吊销" : !relayEditable(device) ? "对方不支持中转" : "";
    const localSelf = !!me && last.active_exec_self === true && (!gatewayId || last.active_exec_local !== true);
    const reason = locked ? "解锁本机后可查看。"
      : device.revoked ? "设备已吊销，无法查看。"
      : device.locked ? "设备已锁定，暂时无法查看执行记录。"
      : !device.online && !localSelf ? "设备已离线，暂时无法查看执行记录。"
      : last.link && !localSelf ? `${LINK_TEXT[last.link]}…`
      : ((!localSelf && (last.active_exec_local !== true || !gatewayId)) || !deviceExecutionRoute(device.device_id))
        ? "当前网关未提供活跃连接，暂时无法显示。" : "";
    const activeExecution = gatewayId || localSelf ? executionCard(reason, false, localSelf) : null;
    const host = me ? el("div", { class: "device-screen" },
      el("section", { class: "card", "aria-label": "本机概况" },
        el("div", { class: "card-body stack" },
          el("div", { class: "row wrap" }, avatar(me),
            el("div", { class: "stack grow" },
              el("span", { class: "title" }, "本机概况"),
              el("span", { class: "muted small" }, me.device_id),
              me.version ? el("span", { class: "muted small" }, `Agent Nexus ${me.version}`) : null),
            me.locked || locked ? el("span", { class: "tag" }, icon("lock", { size: 12 }), "已锁定") : null),
          macGrant(me))),
      el("div", { class: "device-actions device-actions-local", role: "group", "aria-label": "本机操作" },
        button("查看网关", "cloud", { enabled: true, href: "#/network" }),
        me.port_mapping ? button(selfAutoPorts ? "端口映射" : "授权本机端口", "plug", {
          enabled: !portsBlocked, title: portsBlocked || (selfAutoPorts ? "映射可信设备的指定本地端口" : "授权其他设备连接本机指定端口"),
          action: showPorts }) : null,
        relayEditable(me) ? button("中转设置", "network", {
          enabled: !locked, title: locked ? "本机已锁定" : "配置本机中转", action: () => editRelay(me) }) : null),
      activeExecution)
      : el("div", { class: "device-screen" }, desktopCard(device, can),
          el("div", { class: "device-actions", role: "group", "aria-label": "设备操作" },
            button("文件传输", "folder-open", { enabled: can.files, title: can.files ? "浏览与传输文件" : can.whyFiles,
              action: () => openFiles(device) }),
            button("终端", "terminal", { enabled: can.terminal, title: can.terminal ? "在独立窗口打开终端" : can.why,
              href: terminal.href, target: terminal.target, action: terminal.onclick, warm: "terminal" }),
            button("端口映射", "plug", { enabled: !portsBlocked, title: portsBlocked || "临时映射目标的本地 TCP 端口",
              action: showPorts, note: !device.port_mapping ? "暂不支持" : null }),
            button("中转配置", "network", { enabled: !relayBlocked, title: relayBlocked || "设置这台设备如何为其他设备中转",
              action: () => editRelay(device) }),
            moreButton(device, can, locked)), activeExecution);
    return el("div", { class: "device-content" },
      el("button", { class: "btn btn-ghost btn-sm device-back", type: "button", onclick: backToList },
        icon("arrow-left", { size: 14 }), "设备列表"),
      el("div", { class: "device-name row" }, pill(device.revoked ? "revoked" : device.online ? "online" : "offline"),
        el("h2", { class: "truncate", title: `${name} · 设备 ID：${device.device_id}` }, name),
        me ? el("span", { class: "tag" }, "本机") : null),
      host,
      el("div", { class: "device-meta row wrap muted small" },
        device.locked && !me ? el("span", { class: "tag", title: "对方不能主动操作其他设备" }, icon("lock", { size: 12 }), "已锁定") : null,
        me ? null : macTag(device), relayTag(device),
        el("div", { class: "device-link row wrap" })));
  }

  function desktopCard(device, can) {
    if (!can.desktop && !can.server) {
      const away = !device.online && !device.revoked;
      return el("div", { class: "device-stage unavailable" }, icon(away ? "wifi-off" : "monitor", { size: 34 }),
        away ? device.last_seen_at ? `上次连接 · ${relTime(device.last_seen_at)}` : "连接后可进入桌面" : can.whyDesktop);
    }
    const link = viewerLink(can.desktop ? "desktop" : "server", device.device_id, last.gateway_id);
    const enter = el("a", { class: "device-enter", ...link.attrs,
      "aria-label": "进入桌面", title: can.desktop ? "远程桌面" : "服务器桌面" },
      el("span", { class: "device-enter-label", onpointerenter: () => warmLink(device.device_id, can.desktop ? "desktop" : "system") },
        "进入桌面", icon("arrow-right", { size: 16 })));
    const stage = el("div", { class: "device-stage" }, enter);
    const gatewayId = last.gateway_id;
    if (!can.desktop || !gatewayId || device.desktop_mac_permissions?.screen === false) return stage;

    // No capture on selection, hover, polling or page load. One explicitly requested, transient
    // frame only; no object URLs, browser storage or background reconnects.
    const message = el("span", { class: "device-preview-note", role: "status" });
    const refresh = el("button", { type: "button", class: "device-preview-btn", onclick: capture });
    const clear = el("button", { type: "button", class: "device-preview-btn", title: "清除预览",
      "aria-label": "清除预览", onclick: reset }, icon("eye-off", { size: 14 }));
    stage.append(el("div", { class: "device-preview-controls" }, refresh, clear), message);
    let pending, canvas;
    function reset() {
      pending?.abort();
      pending = null;
      if (canvas) {
        canvas.width = canvas.height = 0;
        canvas.remove();
        canvas = null;
      }
      stage.classList.remove("captured");
      message.textContent = "";
      clear.hidden = true;
      refresh.disabled = false;
      mount(refresh, icon("eye", { size: 14 }), "预览桌面");
    }
    async function capture() {
      if (document.hidden || window.__mcpmNativeVisible === false || !stage.isConnected || pending) return;
      reset();
      pending = new AbortController();
      const { signal } = pending;
      refresh.disabled = true;
      mount(refresh, el("span", { class: "spinner" }), "获取中…");
      clear.hidden = false;
      try {
        const { loadDesktopPreview } = await import("./device-preview.js");
        if (signal.aborted) return;
        const frame = await loadDesktopPreview(device, { signal, gatewayId });
        if (signal.aborted || document.hidden || window.__mcpmNativeVisible === false
            || !stage.isConnected || last?.gateway_id !== gatewayId) {
          frame.width = frame.height = 0;
          if (!signal.aborted) reset();
          return;
        }
        canvas = frame;
        canvas.setAttribute("aria-hidden", "true");
        stage.prepend(canvas);
        stage.classList.add("captured");
        message.textContent = `快照 · ${new Date().toTimeString().slice(0, 8)}`;
        mount(refresh, icon("refresh-cw", { size: 14 }), "刷新预览");
      } catch {
        if (signal.aborted) return;
        reset();
        message.textContent = "暂时无法预览";
      } finally {
        if (!signal.aborted) { refresh.disabled = false; pending = null; }
      }
    }
    reset();
    preview = { reset };
    return stage;
  }

  function editRelay(device) {
    relayDialog(device, last?.devices || [], {
      save: (relay) => fetchJSON(`/api/devices/${encodeURIComponent(device.device_id)}/relay`, { method: "PUT", body: { relay } }),
      onSaved: load });
  }

  async function external(device) {
    try {
      const result = await fetchJSON(`/api/remote/devices/${encodeURIComponent(device.device_id)}/terminal/external`,
        { method: "POST", body: { title: device.display_name } });
      toast(result.opened === "windows-terminal" ? "已在 Windows Terminal 中打开" : "已在新终端窗口中打开");
    } catch { /* toasted */ }
  }

  async function revoke(device) {
    if (!await confirmDialog({ title: `吊销 ${device.display_name}？`, danger: true, confirmLabel: "吊销",
      message: "吊销后该设备立即断开，它的凭据失效；需要新的邀请才能重新加入。" })) return;
    try {
      await fetchJSON(`/api/devices/${encodeURIComponent(device.device_id)}/revoke`, { method: "POST" });
      toast(`${device.display_name} 已吊销`);
    } catch { /* toasted */ }
    load();
  }

  async function remove(device) {
    if (device.enrolled_via === "invite" && !device.revoked) {
      modal({ title: "先吊销再删除", size: "sm", body: el("p", { class: "muted" }, `${device.display_name} 的凭据仍然有效，删除后它还能重新连上来。先吊销，再删除。`),
        actions: [{ label: "知道了", variant: "primary" }] });
      return;
    }
    if (!await confirmDialog({ title: `删除 ${device.display_name}？`, danger: true, confirmLabel: "删除",
      message: "从设备列表里移除这条记录。" })) return;
    try {
      await fetchJSON(`/api/devices/${encodeURIComponent(device.device_id)}`, { method: "DELETE" });
      toast(`${device.display_name} 已删除`);
    } catch { /* toasted */ }
    load();
  }

  const lifetime = new AbortController();
  const options = { signal: lifetime.signal };
  function hidePreview() { preview?.reset(); }
  function visibility() {
    if (document.hidden || window.__mcpmNativeVisible === false) hidePreview();
    else load();
  }
  ctx.onLeave(() => {
    page.classList.remove("page-device-list");
    disposed = true;
    lifetime.abort();
    request?.abort();
    forgetDetail();
  });
  ctx.every(10000, load);
  window.addEventListener("anx:lockchange", () => {
    // Don't leave the old controls active until the replacement catalog arrives.
    if (last) render({ ...last, lock: { locked: true } });
    load();
  }, options);
  window.addEventListener("anx:unauthorized", () => {
    hidePreview();
    activity.detach("此设备当前无法查看执行记录。");
    currentKey = null;
    globalExecutionKey = null;
  }, options);
  window.addEventListener("offline", () => {
    hidePreview();
    activity.detach("已断开连接，暂时无法查看执行记录。");
    currentKey = null;
    globalExecutionKey = null;
  }, options);
  window.addEventListener("online", load, options);
  window.addEventListener("anx:link", load, options);
  window.addEventListener("pagehide", hidePreview, options);
  window.addEventListener("mcpmvisibilitychange", visibility, options);
  document.addEventListener("visibilitychange", visibility, options);
  narrow.addEventListener("change", () => {
    if (view === "list" && narrow.matches && !directory.classList.contains("picked")) {
      activity.detach();
      hidePreview();
    }
    if (last && view === "list" && last.devices?.length) {
      currentKey = null;
      renderList(last.devices);
    }
  }, options);

  mount(tools, switcher());
  if (view === "globe") await loadWorld();
  await load();
}

// ---------------------------------------------------------------- 锁定

/** The lock button in the client's header; unlocking asks for the password only when one is set. */
export function lockButton() {
  const button = el("button", { class: "btn btn-ghost btn-icon", type: "button", "aria-label": "锁定", title: "锁定" });
  let current = { locked: false, has_password: false };
  function paint() {
    mount(button, icon(current.locked ? "lock" : "lock-open", { size: 18 }));
    button.title = current.locked ? "已锁定：不能操作其他设备。点击解锁" : "未锁定。点击锁定（锁定后只能被其他设备操作）";
    button.setAttribute("aria-label", button.title);
    button.classList.toggle("is-locked", current.locked);
  }
  async function refresh() {
    try { current = await fetchJSON("/api/lock", { quiet: true }); } catch { /* old manager */ }
    paint();
  }
  async function set(body) {
    current = await fetchJSON("/api/lock", { method: "POST", body, quiet: true });
    paint();
    window.dispatchEvent(new Event("anx:lockchange"));
  }
  button.addEventListener("click", async () => {
    if (!current.locked) {
      try { await set({ action: "lock" }); toast("已锁定：这台设备现在只能被操作"); } catch (error) { toast(error.message, { type: "bad" }); }
      return;
    }
    if (!current.has_password) {
      try { await set({ action: "unlock" }); toast("已解锁"); } catch (error) { toast(error.message, { type: "bad" }); }
      return;
    }
    const input = el("input", { class: "input", type: "password", autocomplete: "current-password", placeholder: "锁定密码" });
    const error = el("p", { class: "small", style: { color: "var(--bad)" } });
    const dialog = modal({ title: "解锁", size: "sm", body: el("div", { class: "stack" }, input, error),
      actions: [{ label: "取消" }, { label: "解锁", variant: "primary", submit: true, onClick: async () => {
        try { await set({ action: "unlock", password: input.value }); toast("已解锁"); }
        catch (failure) { error.textContent = failure.message; input.select(); return false; }
      } }] });
    setTimeout(() => input.focus(), 50);
    return dialog;
  });
  paint();
  refresh();
  window.addEventListener("anx:lockchange", refresh);
  return button;
}

/** 设置 → 锁定密码: set, change or remove; never required. */
export function lockPasswordCard() {
  const body = el("div", { class: "card-body stack" });
  const card = el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, "锁定密码")), body);
  async function render() {
    let state = { has_password: false, locked: false };
    try { state = await fetchJSON("/api/lock", { quiet: true }); } catch { /* shown below */ }
    const current = el("input", { class: "input", type: "password", autocomplete: "current-password", placeholder: "当前锁定密码" });
    const next = el("input", { class: "input", type: "password", autocomplete: "new-password", placeholder: state.has_password ? "新密码（留空则移除密码）" : "新密码（至少 4 个字符）" });
    const save = el("button", { class: "btn btn-primary", type: "button", onclick: async () => {
      try {
        await fetchJSON("/api/lock/password", { method: "PUT", body: { current: current.value || null, new: next.value || null }, quiet: true });
        toast(next.value ? "锁定密码已保存" : "锁定密码已移除");
        render();
      } catch (error) { toast(error.message, { type: "bad" }); }
    } }, state.has_password ? "修改" : "设置");
    mount(body,
      el("p", { class: "small muted" }, "可选。设置后，解锁这台设备需要输入它；不设置时锁定按钮直接切换。锁定期间这台电脑不能操作其他设备，但其他设备仍然可以操作它。"),
      el("p", { class: "small" }, state.has_password ? "已设置锁定密码。" : "还没有设置锁定密码。"),
      state.has_password ? current : null, next, el("div", { class: "row" }, save));
  }
  render();
  return card;
}
