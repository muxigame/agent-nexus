// Remote terminal page (xterm.js), shared by the gateway console and the client's 设备 page.
// Multi-tab browser / Windows Terminal tab strip inside a single-row caption bar, with "+" to open a new
// terminal tab, long-press / drag-out to tear a tab into a new window, collapsible Control Center, and
// zero outer page scroll.
import { el, mount, icon, fetchJSON, cachedJSON, toast, errorState, pill, confirmDialog } from "/ui/ui.js";
import { mountViewerCaption } from "/ui/winbar.js";
import { osMark } from "/ui/os-icons.js";
import { TERMINAL_THEME, TERMINAL_FONT, EXTRA_KEYS, terminalSocketURL, GATEWAY_TERMINAL_API, runCommand, codexPlan } from "/ui/terminal-config.js";

let vendor = null;
/** xterm.js and its fit addon (once per window; the shell preloads them while idle). */
export function loadVendor() {
  if (window.Terminal && window.FitAddon) return Promise.resolve();
  if (vendor) return vendor;
  const script = (src) => new Promise((resolve, reject) => {
    const tag = document.createElement("script");
    tag.src = src; tag.onload = resolve; tag.onerror = () => reject(new Error(`无法加载 ${src}`));
    document.head.append(tag);
  });
  if (!document.querySelector('link[href="/ui/xterm.css"]')) {
    document.head.append(el("link", { rel: "stylesheet", href: "/ui/xterm.css" }));
  }
  vendor = script("/ui/xterm.js").then(() => script("/ui/addon-fit.js"));
  vendor.catch(() => { vendor = null; });
  return vendor;
}

/** Something to type once the next 终端 page of a device is connected (the agent chat's 在终端登录):
 *  {program, args, note}. Kept in memory only -- a link can never make the terminal type a command. */
const pendingInput = new Map();
export function queueTerminalInput(deviceId, { program, args = [], note = "" } = {}) {
  if (deviceId && program) pendingInput.set(deviceId, { program, args, note, at: Date.now() });
}

function shellKey(deviceId) { return `anx.terminal.shell.${deviceId}`; }
function rememberedShell(deviceId) { try { return localStorage.getItem(shellKey(deviceId)) || ""; } catch { return ""; } }
function rememberShell(deviceId, shell) { try { localStorage.setItem(shellKey(deviceId), shell); } catch { /* private mode */ } }

function findDevice(list, deviceId) {
  return (list?.devices || []).find((d) => d.device_id === deviceId || d.agent_id === deviceId) || null;
}

/** Why this device's terminal cannot open, from the device list ("" = it can). */
function refusal(list, device) {
  if (list.lock?.locked) return "这台设备已锁定，解锁后才能操作其他设备（右上角的锁）";
  if (!device) return "没有这台设备";
  if (!device.online) return `${device.display_name} 现在不在线`;
  if (!device.terminal) return `${device.display_name} 的客户端（${device.version || "旧版本"}）不支持远程终端，升级到 0.3.0 以上后重试`;
  return "";
}

function tabDraggedOut(barRect, x, y, margin = 36) {
  return x < barRect.left - margin || x > barRect.right + margin || y < barRect.top - margin || y > barRect.bottom + margin;
}

export async function terminalPage(ctx, { params, query }, api = GATEWAY_TERMINAL_API) {
  const deviceId = params.device;
  const independent = deviceId.startsWith("peer.");
  const requests = new AbortController();
  const { page, shell: appShell } = ctx;
  appShell.setTitle("终端", [api.back]);
  page.classList.add("wide", "term-page");
  let launchOnReady = query?.get?.("run") === "codex";

  let device = findDevice(cachedJSON(api.devices), deviceId);
  let info = null;
  let defaultShellId = query?.get?.("shell") || rememberedShell(deviceId);
  let failed = false;
  let left = false;
  let vendorReady = false;

  const tabsList = [];
  let activeId = null;
  let nextTabSeq = 1;
  let drag = null;

  const activeTab = () => tabsList.find((t) => t.id === activeId) || tabsList[0] || null;

  const nameNode = el("span", { class: "term-name truncate" }, device?.display_name || deviceId);
  const markNode = el("span", { class: "desktop-mark" }, icon("monitor", { size: 15 }));
  const drawMark = () => {
    if (ctx.detached) document.title = `${device?.display_name || deviceId} · 终端`;
    const mark = device ? osMark(device.os_family) : null;
    if (mark) { markNode.className = "desktop-mark os-mark"; markNode.innerHTML = mark.svg; markNode.title = mark.label; }
  };
  drawMark();

  const tabStrip = el("div", { class: "desk-tabs term-tabs", role: "tablist", "aria-label": "终端标签页" });
  const tabMenu = el("div", { class: "desktop-menu desk-tab-menu term-tab-menu", role: "menu", hidden: true });
  const status = el("span", { class: "term-status" }, pill("connecting", "连接中"));
  const routeTag = el("span", { class: "tag term-route", hidden: true });
  const stage = el("div", { class: "term-stage" });

  const select = el("select", { class: "select", "aria-label": "Shell", onchange: () => {
    const tab = activeTab();
    defaultShellId = select.value;
    rememberShell(deviceId, defaultShellId);
    if (tab) { tab.shellId = defaultShellId; connectTab(tab); }
    closePanel();
  } }, el("option", { value: defaultShellId }, defaultShellId || "默认 Shell"));

  const encoder = new TextEncoder();
  function sendTo(tab, data) {
    if (tab?.socket && tab.socket.readyState === WebSocket.OPEN) {
      tab.socket.send(typeof data === "string" ? encoder.encode(data) : data);
    }
  }
  function send(data) { sendTo(activeTab(), data); }

  const keys = el("div", { class: "term-keys", hidden: true }, EXTRA_KEYS.map(([label, bytes]) =>
    el("button", { class: "btn btn-sm", type: "button", onclick: () => { send(bytes); activeTab()?.term?.focus(); } }, label)));
  const keysToggle = el("input", { type: "checkbox", checked: false, onchange: () => {
    keys.hidden = !keysToggle.checked;
    refitActive();
  } });
  const panelKeys = el("div", { class: "term-cc-keys" }, EXTRA_KEYS.map(([label, bytes]) =>
    el("button", { class: "desktop-btn", type: "button", onclick: () => { send(bytes); closePanel(); activeTab()?.term?.focus(); } }, label)));

  const codexButton = el("button", { class: "desktop-btn is-primary", type: "button", title: "在这台设备上启动 Codex（OpenAI 的编程 Agent）",
    onclick: () => { closePanel(); codex(); } }, icon("zap", { size: 14 }), "Codex");
  const openExternal = api.external ? el("button", { class: "desktop-btn", type: "button", title: "在这台电脑的终端（Windows Terminal 等）里打开",
    onclick: async () => {
      closePanel();
      const tab = activeTab();
      try {
        const result = await fetchJSON(api.external(deviceId), { method: "POST", body: { shell: tab?.shellId || defaultShellId, title: device?.display_name || deviceId } });
        toast(result.opened === "windows-terminal" ? "已在 Windows Terminal 中打开" : "已在新终端窗口中打开");
      } catch { /* toasted */ }
    } }, icon("external-link", { size: 14 }), "本机终端") : null;
  const reconnectButton = el("button", { class: "desktop-btn", type: "button", title: "重新连接当前标签页",
    onclick: () => { closePanel(); const t = activeTab(); if (t) connectTab(t); } }, icon("refresh-cw", { size: 14 }), "重连");
  const fullButton = el("button", { class: "desktop-btn", type: "button", title: "全屏",
    onclick: () => { closePanel(); if (document.fullscreenElement) document.exitFullscreen(); else shellNode.requestFullscreen?.(); } }, icon("maximize", { size: 14 }), "全屏");

  const exitAction = () => {
    for (const t of [...tabsList]) disposeTab(t);
    if (document.fullscreenElement) document.exitFullscreen();
    if (ctx.detached) { window.close(); return; }
    location.hash = api.back?.href || "#/devices";
  };
  const exitButton = el("button", { class: "desktop-btn is-danger", type: "button", title: ctx.detached ? "结束此终端并关闭窗口" : "结束会话并返回设备列表",
    "data-action": "exit", onclick: exitAction }, icon("log-out", { size: 14 }), ctx.detached ? "关闭" : "退出");

  const cliHolder = el("div", { class: "term-cc-clis" }, el("p", { class: "desk-cc-hint" }, "正在读取命令行工具…"));
  const cliCount = el("span", { class: "faint xs" });
  const cliRefresh = el("button", { class: "desktop-btn", type: "button", title: "重新检测（刚装了工具时）",
    onclick: () => loadInfo(true) }, icon("refresh-cw", { size: 13 }), "刷新");

  const panel = el("div", { class: "desk-cc term-cc", id: `term-cc-${deviceId}`, role: "dialog", "aria-label": "终端控制中心", hidden: true,
    onkeydown: (event) => { if (event.key === "Escape") { event.stopPropagation(); closePanel(true); } } },
    el("section", { class: "desk-cc-group" }, el("h3", {}, "会话"),
      el("label", { class: "desk-cc-row" }, el("span", { class: "desk-cc-label" }, "Shell"), select),
      el("div", { class: "desk-cc-row desk-cc-wrap" }, reconnectButton, fullButton, openExternal, exitButton)),
    el("section", { class: "desk-cc-group" }, el("h3", {}, "快捷按键"),
      panelKeys,
      el("label", { class: "desk-cc-row desk-cc-switch" }, keysToggle, el("span", {}, "底部显示快捷按键栏"))),
    el("section", { class: "desk-cc-group" },
      el("div", { class: "desk-cc-row", style: { justifyContent: "space-between" } },
        el("h3", { style: { margin: 0 } }, "命令行工具"), el("div", { class: "row", style: { gap: "6px" } }, cliCount, cliRefresh)),
      el("div", { class: "desk-cc-row" }, codexButton),
      cliHolder));

  const ccButton = el("button", { class: "desktop-btn desk-cc-button", type: "button", title: "控制中心", "aria-label": "控制中心",
    "aria-haspopup": "dialog", "aria-expanded": "false", "aria-controls": panel.id,
    onclick: (event) => { event.stopPropagation(); if (panel.hidden) openPanel(); else closePanel(true); } }, icon("sliders-horizontal", { size: 15 }));

  function openPanel() {
    panel.hidden = false;
    ccButton.setAttribute("aria-expanded", "true");
    panel.querySelector("select, button, input")?.focus();
  }
  function closePanel(refocus = false) {
    if (panel.hidden) return;
    panel.hidden = true;
    ccButton.setAttribute("aria-expanded", "false");
    if (refocus) ccButton.focus();
  }
  const outside = (event) => {
    if (!panel.hidden && !panel.contains(event.target) && !ccButton.contains(event.target)) closePanel();
    if (!tabMenu.hidden && !tabMenu.contains(event.target)) tabMenu.hidden = true;
  };
  document.addEventListener("pointerdown", outside, true);
  const escape = (event) => {
    if (event.key !== "Escape") return;
    if (!tabMenu.hidden) { tabMenu.hidden = true; return; }
    if (!panel.hidden) closePanel(true);
  };
  document.addEventListener("keydown", escape);

  const captionDrag = el("div", { "aria-hidden": "true" });
  const toolbar = el("div", { class: "term-toolbar" },
    el("div", { class: "desktop-bar-left term-bar-left" }, markNode, nameNode, tabStrip),
    el("div", { class: "desktop-bar-right term-bar-right" }, status, routeTag, ccButton));
  let unmountCaption = null;
  if (window.__ANX_VIEWER_CAPTION__ && ctx.detached) {
    toolbar.insertBefore(captionDrag, toolbar.lastElementChild);
    unmountCaption = mountViewerCaption(toolbar, captionDrag, exitAction);
  }
  const shellNode = el("div", { class: "term-shell" }, toolbar, panel, tabMenu, stage, keys);
  mount(page, shellNode);

  function popoutURL(shell) {
    const base = location.href.split("#")[0];
    const params = new URLSearchParams();
    if (shell) params.set("shell", shell);
    if (ctx.gatewayId) params.set("gateway", ctx.gatewayId);
    const qs = params.toString();
    return `${base}#/terminal/${encodeURIComponent(deviceId)}${qs ? `?${qs}` : ""}`;
  }

  function openTabInWindow(tab) {
    const url = popoutURL(tab?.shellId || defaultShellId);
    const winName = `anx-term-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const opened = window.open(url, winName, "width=1024,height=680,resizable=yes");
    if (!opened && !window.__ANX_DESKTOP__ && !window.__ANX_NATIVE_POPUPS__) {
      toast("浏览器拦截了新窗口：请允许这个页面打开弹出窗口", { type: "warn" });
      return;
    }
    if (tab && tabsList.length > 1) closeTab(tab.id);
  }

  function syncActiveBar() {
    const tab = activeTab();
    if (!tab) return;
    mount(status, pill(tab.state, tab.statusLabel));
    routeTag.hidden = !tab.routeText;
    if (tab.routeText) {
      routeTag.textContent = tab.routeText;
      routeTag.title = tab.routeTitle || "";
      routeTag.classList.toggle("is-p2p", tab.isP2p);
    }
    showShells();
  }

  function refitActive() {
    const tab = activeTab();
    try { tab?.fit?.fit(); } catch { /* hidden */ }
  }

  function selectTab(id) {
    if (activeId === id) return;
    activeId = id;
    for (const t of tabsList) t.frame.hidden = t.id !== activeId;
    drawTabs();
    syncActiveBar();
    refitActive();
    activeTab()?.term?.focus();
  }

  function disposeTab(tab) {
    tab.closedByUs = true;
    tab.observer?.disconnect();
    tab.socket?.close();
    tab.term?.dispose();
    tab.frame.remove();
  }

  function closeTab(id) {
    const idx = tabsList.findIndex((t) => t.id === id);
    if (idx < 0) return;
    if (tabsList.length <= 1) { exitAction(); return; }
    const [removed] = tabsList.splice(idx, 1);
    disposeTab(removed);
    if (activeId === id) {
      const next = tabsList[Math.min(idx, tabsList.length - 1)];
      activeId = next.id;
      for (const t of tabsList) t.frame.hidden = t.id !== activeId;
    }
    drawTabs();
    syncActiveBar();
    refitActive();
    activeTab()?.term?.focus();
  }

  function startTabDrag(event, tab) {
    if (event.button !== 0 || event.target.closest?.(".term-tab-close")) return;
    const node = event.currentTarget;
    drag = { tab, x: event.clientX, y: event.clientY, moved: false, out: false, timer: null };
    node.setPointerCapture?.(event.pointerId);
    drag.timer = setTimeout(() => {
      if (!drag || drag.moved) return;
      drag.moved = true;
      node.classList.add("dragging");
      tabStrip.classList.add("is-dragging");
    }, 320);
    const move = (e) => {
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 6) {
        clearTimeout(drag.timer);
        drag.moved = true;
      }
      drag.out = drag.moved && tabDraggedOut(toolbar.getBoundingClientRect(), e.clientX, e.clientY);
      node.classList.toggle("dragging", drag.moved);
      tabStrip.classList.toggle("is-dragging", drag.moved);
      node.classList.toggle("tearing", drag.out);
      if (drag.moved) node.style.transform = `translate(${e.clientX - drag.x}px, ${e.clientY - drag.y}px)`;
    };
    const up = () => {
      clearTimeout(drag.timer);
      node.removeEventListener("pointermove", move);
      node.removeEventListener("pointerup", up);
      node.removeEventListener("pointercancel", up);
      node.classList.remove("dragging", "tearing");
      tabStrip.classList.remove("is-dragging");
      node.style.transform = "";
      const done = drag;
      if (done.out) openTabInWindow(done.tab);
      setTimeout(() => { if (drag === done) drag = null; }, 0);
    };
    node.addEventListener("pointermove", move);
    node.addEventListener("pointerup", up);
    node.addEventListener("pointercancel", up);
  }

  function showTabMenu(tab, x, y) {
    mount(tabMenu,
      el("button", { class: "desktop-menu-item", type: "button", role: "menuitem",
        onclick: () => { tabMenu.hidden = true; openTabInWindow(tab); } }, icon("external-link", { size: 14 }), " 在新窗口打开"),
      tabsList.length > 1 ? el("button", { class: "desktop-menu-item", type: "button", role: "menuitem",
        onclick: () => { tabMenu.hidden = true; closeTab(tab.id); } }, icon("x", { size: 14 }), " 关闭标签页") : null);
    const box = shellNode.getBoundingClientRect();
    tabMenu.style.left = `${Math.max(4, x - box.left)}px`;
    tabMenu.style.top = `${Math.max(4, y - box.top)}px`;
    tabMenu.hidden = false;
    tabMenu.querySelector("button")?.focus();
  }

  function drawTabs() {
    const addBtn = el("button", {
      class: "desk-tab-add", type: "button", title: "新建终端标签页", "aria-label": "新建终端标签页",
      onclick: () => createTab({ switchTo: true }),
    }, icon("plus", { size: 14 }));
    mount(tabStrip, [...tabsList.map((tab) => {
      const active = tab.id === activeId;
      return el("button", {
        class: `desk-tab term-tab${active ? " active" : ""}`, type: "button", role: "tab",
        "aria-selected": String(active), tabindex: active ? "0" : "-1",
        title: `${tab.label}\n长按或拖出标签栏可在新窗口打开`,
        onclick: () => { if (drag?.moved) return; selectTab(tab.id); },
        oncontextmenu: (event) => { event.preventDefault(); showTabMenu(tab, event.clientX, event.clientY); },
        onpointerdown: (event) => startTabDrag(event, tab),
      },
      el("span", { class: "truncate" }, tab.label),
      tabsList.length > 1 ? el("span", {
        class: "term-tab-close", role: "button", title: "关闭标签页", "aria-label": "关闭标签页",
        onclick: (event) => { event.stopPropagation(); closeTab(tab.id); },
      }, icon("x", { size: 12 })) : null);
    }), addBtn]);
  }

  function createTab({ switchTo = true, shell = defaultShellId } = {}) {
    const seq = nextTabSeq++;
    const frame = el("div", { class: "term-frame", tabindex: "-1" });
    stage.append(frame);
    const tab = {
      id: `t-${seq}`,
      seq,
      label: `终端 ${seq}`,
      frame,
      term: null,
      fit: null,
      observer: null,
      socket: null,
      shellId: shell || "",
      ready: false,
      closedByUs: false,
      state: "connecting",
      statusLabel: "连接中",
      routeText: "",
      routeTitle: "",
      isP2p: false,
    };
    tabsList.push(tab);
    if (switchTo || activeId === null) {
      activeId = tab.id;
      for (const t of tabsList) t.frame.hidden = t.id !== activeId;
    } else {
      frame.hidden = true;
    }
    drawTabs();
    syncActiveBar();
    if (vendorReady && !failed && !left) mountXterm(tab);
    return tab;
  }

  function mountXterm(tab) {
    if (tab.term || left || failed) return;
    tab.term = new window.Terminal({
      fontFamily: TERMINAL_FONT, fontSize: 14, lineHeight: 1.15, cursorBlink: true, scrollback: 5000,
      theme: TERMINAL_THEME, allowProposedApi: false, macOptionIsMeta: true,
    });
    tab.fit = new window.FitAddon.FitAddon();
    tab.term.loadAddon(tab.fit);
    tab.term.open(tab.frame);
    try { tab.fit.fit(); } catch { /* hidden */ }
    tab.term.onData((data) => sendTo(tab, data));
    tab.term.onBinary((data) => sendTo(tab, Uint8Array.from(data, (c) => c.charCodeAt(0) & 0xff)));
    tab.term.onResize(({ cols, rows }) => {
      if (tab.socket && tab.socket.readyState === WebSocket.OPEN) {
        tab.socket.send(JSON.stringify({ type: "resize", cols, rows }));
      }
    });
    tab.observer = new ResizeObserver(() => {
      if (!tab.frame.hidden) { try { tab.fit?.fit(); } catch { /* hidden */ } }
    });
    tab.observer.observe(tab.frame);
    connectTab(tab);
  }

  function connectTab(tab) {
    if (!tab.term) return;
    if (tab.socket) { tab.closedByUs = true; tab.socket.close(); }
    tab.closedByUs = false;
    tab.ready = false;
    tab.term.reset();
    tab.routeText = "";
    tab.state = "connecting";
    tab.statusLabel = "连接中";
    if (tab.id === activeId) syncActiveBar();
    const address = new URL(terminalSocketURL(deviceId, { shell: tab.shellId, cols: tab.term.cols, rows: tab.term.rows }, location, api.socketBase));
    if (ctx.gatewayId) address.searchParams.set("gateway_id", ctx.gatewayId);
    const ws = new WebSocket(address.href);
    ws.binaryType = "arraybuffer";
    tab.socket = ws;
    ws.onmessage = (event) => {
      if (ws !== tab.socket) return;
      if (typeof event.data !== "string") { tab.term?.write(new Uint8Array(event.data)); return; }
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.type === "route") {
        tab.routeText = independent ? "去中心化网络" : message.p2p ? `直连 · ${message.route}` : message.route;
        tab.routeTitle = independent ? "端到端加密，不经过中心化网关"
          : message.p2p ? "打洞直连：数据不经过网关" : "经网关转发；直连可用时会自动优先使用";
        tab.isP2p = !!message.p2p;
        if (tab.id === activeId) syncActiveBar();
      } else if (message.type === "ready") {
        tab.ready = true;
        ctx.remoteReady?.(deviceId, "terminal");
        const opened = message.shell?.id;
        if (opened && opened !== tab.shellId) tab.shellId = opened;
        tab.label = message.shell?.name ? `${message.shell.name} ${tab.seq > 1 ? tab.seq : ""}`.trim() : tab.label;
        tab.state = "online";
        tab.statusLabel = message.shell?.name || "已连接";
        drawTabs();
        if (tab.id === activeId) {
          syncActiveBar();
          tab.term?.focus();
        }
        if (launchOnReady && tab.id === activeId) { launchOnReady = false; codex(); }
        const queued = pendingInput.get(deviceId);
        pendingInput.delete(deviceId);
        if (queued && Date.now() - queued.at < 120000) {
          sendTo(tab, `${[runCommand(queued.program, tab.shellId), ...queued.args].join(" ")}\r`);
          if (queued.note) toast(queued.note, { type: "info", timeout: 12000 });
        }
      } else if (message.type === "exit") {
        tab.ready = false;
        tab.state = "offline";
        tab.statusLabel = "已退出";
        if (tab.id === activeId) syncActiveBar();
        tab.term?.write(`\r\n\x1b[90m[会话结束${message.code !== null && message.code !== undefined ? `，退出码 ${message.code}` : ""}，点“重连”开新会话]\x1b[0m\r\n`);
      } else if (message.type === "error") {
        tab.ready = false;
        if (/unknown shell/.test(message.error || "") && tab.shellId) {
          tab.shellId = "";
          defaultShellId = "";
          rememberShell(deviceId, "");
          connectTab(tab);
          return;
        }
        tab.state = "error";
        tab.statusLabel = "失败";
        if (tab.id === activeId) syncActiveBar();
        tab.term?.write(`\r\n\x1b[31m${message.error}\x1b[0m\r\n`);
      }
    };
    ws.onclose = (event) => {
      if (ws !== tab.socket || tab.closedByUs) return;
      tab.ready = false;
      if (event.code === 4401) { window.dispatchEvent(new Event("anx:unauthorized")); return; }
      tab.state = "offline";
      tab.statusLabel = "已断开";
      if (tab.id === activeId) syncActiveBar();
    };
    ws.onerror = () => {
      if (ws === tab.socket) {
        tab.state = "error";
        tab.statusLabel = "连接失败";
        if (tab.id === activeId) syncActiveBar();
      }
    };
  }

  ctx.onLeave(() => {
    left = true;
    requests.abort();
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", escape);
    unmountCaption?.();
    for (const t of [...tabsList]) disposeTab(t);
    tabsList.length = 0;
    page.classList.remove("wide", "term-page");
  });

  /** Replace the page with the reason it cannot work (from the device list or the socket). */
  function fail(error) {
    if (failed) return;
    failed = true;
    for (const t of [...tabsList]) disposeTab(t);
    tabsList.length = 0;
    mount(page, el("div", { class: "page-head" }, el("div", { class: "titles" }, el("h1", {}, "终端"))),
      errorState(error, () => terminalPage(ctx, { params, query }, api)));
  }

  function showShells() {
    const shells = info?.shells || [];
    if (!shells.length) return;
    const current = activeTab()?.shellId || defaultShellId || (shells.find((s) => s.default) || shells[0]).id;
    mount(select, shells.map((s) => el("option", { value: s.id, selected: s.id === current, title: s.command }, s.name)));
  }

  const codexCli = () => (info?.clis || []).find((cli) => cli.id === "codex") || null;

  function showClis() {
    const clis = info?.clis || [];
    cliCount.textContent = info?.clis_scanning && !clis.length ? "检测中…" : `${clis.length} 个 · 点击输入`;
    const codexEntry = codexCli();
    codexButton.title = codexEntry ? `在这台设备上启动 Codex（${codexEntry.version || codexEntry.path}）`
      : "这台设备还没有装 Codex：点击用 OpenAI 官方脚本安装，再登录启动";
    mount(cliHolder, clis.length ? el("div", { class: "chips" }, clis.map((cli) =>
      el("button", { class: "chip", type: "button", title: cli.path, onclick: () => { send(`${typed(cli)} `); closePanel(); activeTab()?.term?.focus(); } },
        el("span", {}, cli.name), cli.version ? el("span", { class: "mono faint" }, cli.version) : null)))
      : el("p", { class: "desk-cc-hint" }, info?.clis_scanning ? "正在检测这台设备上的命令行工具，稍后点“刷新”。" : "PATH 里没有找到常见的命令行工具。"));
  }

  const typed = (cli) => {
    const currentShell = activeTab()?.shellId || defaultShellId;
    if (cli.id === "python") return cli.path.split(/[\\/]/).pop().replace(/\.exe$/i, "");
    return runCommand(cli.command || cli.id, currentShell);
  };

  let infoRequest = null;
  function loadInfo(refresh = false) {
    if (refresh) mount(cliHolder, el("p", { class: "desk-cc-hint" }, "正在重新检测…"));
    infoRequest = fetchJSON(api.info(deviceId) + (refresh ? "?refresh=1" : ""), { quiet: true, signal: requests.signal }).then((fetched) => {
      if (left) return null;
      info = fetched;
      showShells();
      showClis();
      return info;
    }, (error) => {
      if (!left) mount(cliHolder, el("p", { class: "desk-cc-hint" }, `读取命令行工具失败：${error.message}`));
      return null;
    });
    return infoRequest;
  }

  async function codex() {
    const tab = activeTab();
    if (!tab?.ready) { launchOnReady = true; toast("连上后自动启动 Codex"); return; }
    if (!info) await infoRequest;
    if (!info) { toast("还没读到这台设备上的工具列表，稍后再试", { type: "warn" }); return; }
    const plan = codexPlan({ platform: info?.platform || device?.platform || "", shell: tab.shellId || defaultShellId, cli: codexCli() });
    if (plan.kind === "install") {
      const yes = await confirmDialog({ title: `在 ${device?.display_name || deviceId} 上安装 Codex？`, confirmLabel: "安装并启动",
        message: `这台设备上没有检测到 Codex。将在下面的终端里运行 OpenAI 官方安装脚本（${plan.install}），装到当前用户目录，然后用设备码登录 ChatGPT 并启动。` });
      if (!yes) return;
    }
    if (plan.kind !== "launch") {
      toast("登录用设备码：在你自己的浏览器打开终端里显示的网址，输入验证码。需先在 ChatGPT 的安全设置里开启“设备码登录”。",
        { title: "Codex 还没登录", timeout: 12000 });
    }
    sendTo(tab, `${plan.text}\r`);
    tab.term?.focus();
    if (plan.kind === "install") setTimeout(() => loadInfo(true), 60000);
  }

  // Create the initial tab right away so the tab strip paints immediately.
  createTab({ switchTo: true, shell: defaultShellId });
  loadInfo();
  fetchJSON(api.devices, { quiet: true, signal: requests.signal }).then((list) => {
    if (left) return;
    device = findDevice(list, deviceId) || device;
    nameNode.textContent = device?.display_name || deviceId;
    drawMark();
    const why = refusal(list, findDevice(list, deviceId));
    if (why && !tabsList.some((t) => t.ready) && !left) fail(new Error(why));
  }, () => { /* the socket says what is wrong */ });

  try {
    await loadVendor();
  } catch (error) {
    if (!left) fail(error);
    return;
  }
  if (failed || left) return;
  vendorReady = true;
  for (const tab of tabsList) mountXterm(tab);
}
