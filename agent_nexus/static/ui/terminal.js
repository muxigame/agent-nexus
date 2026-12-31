// Remote terminals (xterm.js), shared by the gateway console and the client: what one terminal tab shows in a window of
// remote tabs (tab-window.js). The window has the strip, the bar and the dragging; a view here is one shell.
//
// The shell belongs to the local core, not to this page (agent_nexus/term_sessions.py): the socket's first message is
// the session's id, and a tab moved to another window attaches there with it -- everything printed so far is replayed
// and the shell runs on. (The gateway console has no such sessions: a moved tab opens a new shell there.)
import { el, mount, icon, fetchJSON, cachedJSON, toast, pill, confirmDialog } from "/ui/ui.js";
import { tabWindow } from "/ui/tab-window.js";
import { routeLabel, shellTitle } from "/ui/tab-layout.js";
import { TERMINAL_THEME, TERMINAL_FONT, EXTRA_KEYS, FONT_SIZES, terminalSocketURL, GATEWAY_TERMINAL_API, runCommand, codexPlan } from "/ui/terminal-config.js";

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
 *  {program, args, note}, or {text}: a whole line as it is. Kept in memory only -- a link can never make the terminal type a command. */
const pendingInput = new Map();
export function queueTerminalInput(deviceId, { program = "", args = [], note = "", text = "" } = {}) {
  if (deviceId && (program || text)) pendingInput.set(deviceId, { program, args, note, text, at: Date.now() });
}

function shellKey(deviceId) { return `anx.terminal.shell.${deviceId}`; }
function rememberedShell(deviceId) { try { return localStorage.getItem(shellKey(deviceId)) || ""; } catch { return ""; } }
function rememberShell(deviceId, shell) { try { localStorage.setItem(shellKey(deviceId), shell); } catch { /* private mode */ } }

const FONT_KEY = "anx.terminal.font";
let fontSize = (() => { try { return FONT_SIZES.includes(Number(localStorage.getItem(FONT_KEY))) ? Number(localStorage.getItem(FONT_KEY)) : 14; } catch { return 14; } })();
/** every open terminal of this window follows the font size */
const fontViews = new Set();
function stepFont(step) {
  fontSize = FONT_SIZES[Math.max(0, Math.min(FONT_SIZES.indexOf(fontSize) + step, FONT_SIZES.length - 1))];
  try { localStorage.setItem(FONT_KEY, String(fontSize)); } catch { /* private mode */ }
  for (const apply of fontViews) apply();
}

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

const shellName = (name = "") => name.replace(/^Windows PowerShell$/, "PowerShell").replace(/^命令提示符$/, "CMD");

/**
 * The terminal kind of a tab window. ``apiFor(device)``: where that device's terminals are reached (terminal-config.js).
 * ``onReady(device, "terminal", gateway)``: a shell answered.
 */
export function terminalKind({ apiFor, onReady = null }) {
  /** device id -> its shells and command-line tools: read once per window, shown by every tab and the + menu */
  const infos = new Map();
  function deviceInfo(deviceId, refresh = false) {
    let entry = infos.get(deviceId);
    if (!entry || refresh) {
      entry = { info: entry?.info || null, error: null, listeners: entry?.listeners || new Set() };
      infos.set(deviceId, entry);
      const mine = entry;
      mine.request = fetchJSON(apiFor(deviceId).info(deviceId) + (refresh ? "?refresh=1" : ""), { quiet: true })
        .then((info) => { mine.info = info; }, (error) => { mine.error = error; })
        .then(() => { for (const fn of mine.listeners) fn(); return mine.info; });
    }
    return entry;
  }

  const kind = (spec, tab, win) => terminalView(spec, tab, win, { api: apiFor(spec.device), deviceInfo, onReady });
  /** The + menu's part: one entry per shell of the device. */
  kind.menu = ({ device, gateway, name, os }, win, changed) => {
    const entry = deviceInfo(device);
    if (!entry.info && !entry.error) entry.request.then(changed);
    const shells = entry.info?.shells || [];
    const run = (shell) => () => win.open({ kind: "terminal", device, gateway, name, os, shell });
    return shells.length ? shells.map((s) => ({ label: shellName(s.name), icon: "terminal", run: run(s.id) }))
      : [{ label: "新建终端", icon: "terminal", run: run("") }];
  };
  return kind;
}

function terminalView(spec, tab, win, { api, deviceInfo, onReady }) {
  const deviceId = spec.device;
  const peer = deviceId.startsWith("peer.");
  const catalog = typeof api.devices === "function" ? api.devices(deviceId) : api.devices;
  let device = findDevice(cachedJSON(catalog), deviceId);
  let shellId = spec.shell || rememberedShell(deviceId);
  let session = spec.session || "";
  let launchCodex = spec.run === "codex";
  let term = null;
  let fit = null;
  let socket = null;
  let ready = false;
  let away = false;  // connected before, and being connected again: the shell over there is kept meanwhile
  let ended = false;  // the shell is over (or the connection is): Enter starts a new one
  let left = false;
  let live = false;   // the replay is written: from here on the terminal follows the window's size
  let running = "";   // what the shell says it is doing (OSC 0 / 2)
  let shellLabel = "";
  let route = null;
  let landed = null;
  const landing = new Promise((resolve) => { landed = resolve; });

  // -- the parts
  const screen = el("div", { class: "term-screen" });
  const cover = el("div", { class: "term-cover" });
  const endText = el("span", { class: "truncate" });
  const endBar = el("div", { class: "term-end", role: "status", hidden: true }, icon("circle-alert", { size: 14 }), endText,
    el("button", { class: "desktop-btn", type: "button", onclick: () => connect() }, icon("refresh-cw", { size: 13 }), "重新连接", el("kbd", {}, "Enter")),
    el("button", { class: "desktop-btn", type: "button", onclick: () => win.close(tab) }, "关闭标签页"));
  const keyButtons = (cls, done = () => {}) => EXTRA_KEYS.map(([label, bytes]) =>
    el("button", { class: cls, type: "button", onclick: () => { send(bytes); done(); term?.focus(); } }, label));
  const keys = el("div", { class: "term-keys", hidden: true }, keyButtons("desktop-btn"));
  const status = el("span", { class: "tw-status" });

  // -- 控制中心
  const select = el("select", { class: "desktop-select", "aria-label": "Shell", onchange: () => {
    shellId = select.value;
    rememberShell(deviceId, shellId);
    closePanel();
    connect();
  } });
  const sizeText = el("output", { class: "mono" });
  const cliHolder = el("div", { class: "term-cc-clis" });
  const cliCount = el("span", { class: "faint xs" });
  const codexButton = el("button", { class: "desktop-btn is-primary", type: "button", onclick: () => { closePanel(); codex(); } }, icon("zap", { size: 14 }), "Codex");
  const keysToggle = el("input", { type: "checkbox", role: "switch", onchange: () => { keys.hidden = !keysToggle.checked; refit(); } });
  const fullButton = el("button", { class: "desktop-btn", type: "button", onclick: () => { closePanel(); win.toggleFullscreen(); } }, icon("maximize", { size: 14 }), "全屏");
  const openExternal = api.external ? el("button", { class: "desktop-btn", type: "button", title: "在这台电脑自己的终端里打开",
    onclick: async () => {
      closePanel();
      try {
        const result = await fetchJSON(api.external(deviceId), { method: "POST", body: { shell: shellId, title: device?.display_name || deviceId } });
        toast(result.opened === "windows-terminal" ? "已在 Windows Terminal 中打开" : "已在新终端窗口中打开");
      } catch { /* toasted */ }
    } }, icon("external-link", { size: 14 }), "本机终端") : null;
  const group = (title, ...rows) => el("section", { class: "desk-cc-group" }, el("h3", {}, title), ...rows);
  const row = (label, ...controls) => el("div", { class: "desk-cc-row" }, el("span", { class: "desk-cc-label" }, label), ...controls);
  const panel = el("div", { class: "desk-cc", role: "dialog", "aria-label": "控制中心", hidden: true,
    onkeydown: (event) => { if (event.key === "Escape") { event.stopPropagation(); closePanel(true); } } },
  group("会话", row("Shell", select),
    el("div", { class: "desk-cc-row desk-cc-wrap" },
      el("button", { class: "desktop-btn", type: "button", onclick: () => { closePanel(); connect(); } }, icon("refresh-cw", { size: 14 }), "重新连接"), openExternal)),
  group("外观", row("字号", el("button", { class: "desktop-btn", type: "button", "aria-label": "缩小", onclick: () => stepFont(-1) }, "A−"), sizeText,
    el("button", { class: "desktop-btn", type: "button", "aria-label": "放大", onclick: () => stepFont(1) }, "A+"), fullButton)),
  group("快捷按键", el("div", { class: "desk-cc-keys" }, keyButtons("desktop-btn", closePanel)),
    el("label", { class: "desk-cc-row desk-cc-switch" }, keysToggle, el("span", {}, "在底部显示按键栏"))),
  group("命令行工具", el("div", { class: "desk-cc-row desk-cc-actions" }, codexButton, el("span", { class: "row", style: { gap: "6px" } }, cliCount,
    el("button", { class: "desktop-btn", type: "button", title: "重新检测（刚装了工具时）", onclick: () => loadInfo(true) }, icon("refresh-cw", { size: 13 }), "刷新"))), cliHolder));
  const ccButton = el("button", { class: "tw-btn", type: "button", title: "控制中心", "aria-label": "控制中心", "aria-haspopup": "dialog", "aria-expanded": "false",
    onclick: (event) => { event.stopPropagation(); if (panel.hidden) openPanel(); else closePanel(true); } }, icon("sliders-horizontal", { size: 15 }));
  function openPanel() {
    showShells();
    showClis();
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
  const outside = (event) => { if (!panel.hidden && !panel.contains(event.target) && !ccButton.contains(event.target)) closePanel(); };
  document.addEventListener("pointerdown", outside, true);

  const node = el("div", { class: "tw-view term-view" }, screen, cover, endBar, keys, panel);

  // -- words
  function describeTab() {
    win.update(tab, { name: device?.display_name || spec.name || deviceId, os: device?.os_family || spec.os || "", shell: shellId,
      detail: running || shellLabel || spec.detail || "终端", state: ended ? "offline" : ready ? "online" : "connecting",
      tip: [running && shellLabel, route?.full].filter(Boolean).join("\n") });
  }
  function drawStatus() {
    const state = ended ? "offline" : ready && !away ? "online" : "connecting";
    mount(status, pill(state, ended ? "已断开" : away ? "正在重连…" : ready ? route?.short || "已连接" : "连接中…"));
    status.title = route?.full || "";
    status.dataset.route = ready && route ? (route.direct ? "direct" : "relayed") : "";
    describeTab();
  }
  function showCover(text, { busy = true, action = null } = {}) {
    cover.hidden = false;
    mount(cover, busy ? el("span", { class: "tw-spin" }) : null, el("p", {}, text), action);
  }
  function end(text) {
    if (left) return;
    ready = false;
    ended = true;
    cover.hidden = true;
    endText.textContent = text;
    endBar.hidden = false;
    landed();
    drawStatus();
    refit();
  }

  // -- the terminal
  function refit() {
    if (!live || !node.clientWidth) return;
    try { fit?.fit(); } catch { /* not laid out */ }
  }
  const applyFont = () => {
    sizeText.textContent = String(fontSize);
    if (term) { term.options.fontSize = fontSize; refit(); }
  };
  fontViews.add(applyFont);
  applyFont();
  const observer = new ResizeObserver(refit);

  function mountTerminal() {
    term = new window.Terminal({
      fontFamily: TERMINAL_FONT, fontSize, lineHeight: 1, cursorBlink: true, cursorStyle: "bar", cursorWidth: 2, cursorInactiveStyle: "outline",
      scrollback: 10000, theme: TERMINAL_THEME, allowProposedApi: false, macOptionIsMeta: true,
    });
    fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(screen);
    try { fit.fit(); } catch { /* not laid out */ }
    term.onData((data) => { if (ended) { if (data === "\r") connect(); return; } send(data); });
    term.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0) & 0xff)));
    term.onResize(({ cols, rows }) => { if (live) tell({ type: "resize", cols, rows }); });
    term.onTitleChange((title) => { running = shellTitle(title); describeTab(); });
    observer.observe(screen);
  }

  const encoder = new TextEncoder();
  const isOpen = () => socket?.readyState === WebSocket.OPEN;
  function send(data) { if (isOpen()) socket.send(typeof data === "string" ? encoder.encode(data) : data); }
  function tell(message) { if (isOpen()) socket.send(JSON.stringify(message)); }

  function connect({ take = "" } = {}) {
    if (!term || left) return;
    const old = socket;
    socket = null;
    old?.close();
    ready = ended = away = false;
    live = !take;
    session = take;
    running = "";
    route = null;
    endBar.hidden = true;
    term.reset();
    refit();
    showCover(`正在连接 ${device?.display_name || spec.name || deviceId}`);
    drawStatus();
    const address = new URL(terminalSocketURL(deviceId, { shell: shellId, cols: term.cols, rows: term.rows }, location, api.socketBase));
    if (spec.gateway) address.searchParams.set("gateway_id", spec.gateway);
    if (take) address.searchParams.set("session", take);
    const ws = new WebSocket(address.href);
    ws.binaryType = "arraybuffer";
    socket = ws;
    ws.onmessage = (event) => {
      if (ws !== socket) return;
      if (typeof event.data !== "string") { term.write(new Uint8Array(event.data)); return; }
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      receive(message);
    };
    ws.onclose = (event) => {
      if (ws !== socket) return;
      socket = null;
      if (event.code === 4401) { window.dispatchEvent(new Event("anx:unauthorized")); return; }
      if (!ended) end(ready ? "连接已断开" : "连接失败");
    };
  }

  function receive(message) {
    switch (message.type) {
      case "session":
        session = message.id;
        // the replay was printed at this size: write it at the same one, then follow the window
        if (!live) term.resize(message.cols, message.rows);
        break;
      case "live":
        if (live) break;
        term.write("", () => { if (left) return; live = true; refit(); tell({ type: "resize", cols: term.cols, rows: term.rows }); });
        cover.hidden = true;
        landed();
        break;
      case "gone":  // the running shell did not wait for this window: a new one
        toast("原来的终端会话已经结束，已打开新会话", { type: "warn" });
        connect();
        break;
      case "moved":  // another window has the session now
        ended = true;
        win.dropTab(tab);
        break;
      case "away":  // the connection dropped; the device keeps the shell while the core looks for a new one
        away = true;
        drawStatus();
        break;
      case "route":
        away = false;
        route = routeLabel({ ...message, peer });
        drawStatus();
        break;
      case "ready": {
        ready = true;
        cover.hidden = true;
        onReady?.(deviceId, "terminal", spec.gateway);
        if (message.shell?.id) shellId = message.shell.id;
        shellLabel = shellName(message.shell?.name || "");
        drawStatus();
        landed();
        if (win.isShown(view)) term.focus();
        if (launchCodex) { launchCodex = false; codex(); }
        const queued = pendingInput.get(deviceId);
        pendingInput.delete(deviceId);
        if (queued && Date.now() - queued.at < 120000) {
          send(`${queued.text || [runCommand(queued.program, shellId), ...queued.args].join(" ")}\r`);
          if (queued.note) toast(queued.note, { type: "info", timeout: 12000 });
        }
        break;
      }
      case "exit":
        end(Number.isInteger(message.code) && message.code !== 0 ? `会话已结束，退出码 ${message.code}` : "会话已结束");
        break;
      case "error":
        if (/unknown shell/.test(message.error || "") && shellId) {
          shellId = "";
          rememberShell(deviceId, "");
          connect();
          break;
        }
        end(message.error || "终端出错");
        break;
      default:
    }
  }

  // -- the device: its name, its shells and tools
  function showShells() {
    const shells = deviceInfo(deviceId).info?.shells || [];
    const now = shellId || (shells.find((s) => s.default) || shells[0])?.id || "";
    mount(select, shells.length ? shells.map((s) => el("option", { value: s.id, selected: s.id === now, title: s.command }, shellName(s.name)))
      : el("option", { value: shellId }, shellLabel || "默认 Shell"));
  }
  const codexCli = () => (deviceInfo(deviceId).info?.clis || []).find((cli) => cli.id === "codex") || null;
  function showClis() {
    const { info, error } = deviceInfo(deviceId);
    const clis = info?.clis || [];
    cliCount.textContent = clis.length ? `${clis.length} 个` : "";
    const entry = codexCli();
    codexButton.title = entry ? `在这台设备上启动 Codex（${entry.version || entry.path}）` : "这台设备还没有装 Codex：点击用 OpenAI 官方脚本安装，再登录启动";
    mount(cliHolder, clis.length ? el("div", { class: "chips" }, clis.map((cli) =>
      el("button", { class: "chip", type: "button", title: `输入 ${cli.path}`, onclick: () => { send(`${typed(cli)} `); closePanel(); term?.focus(); } },
        el("span", {}, cli.name), cli.version ? el("span", { class: "mono faint" }, cli.version) : null)))
      : el("p", { class: "desk-cc-hint" }, error ? `读取失败：${error.message}` : !info || info.clis_scanning ? "正在检测这台设备上的命令行工具…" : "PATH 里没有找到常见的命令行工具"));
  }
  const typed = (cli) => (cli.id === "python" ? cli.path.split(/[\\/]/).pop().replace(/\.exe$/i, "") : runCommand(cli.command || cli.id, shellId));
  const infoChanged = () => { if (!panel.hidden) { showShells(); showClis(); } };
  function loadInfo(refresh = false) {
    const entry = deviceInfo(deviceId, refresh);
    entry.listeners.add(infoChanged);
    if (refresh) mount(cliHolder, el("p", { class: "desk-cc-hint" }, "正在重新检测…"));
    return entry.request;
  }

  async function codex() {
    if (!ready) { launchCodex = true; toast("连上后自动启动 Codex"); return; }
    const info = await loadInfo();
    if (left) return;
    if (!info) { toast("还没读到这台设备上的工具列表，稍后再试", { type: "warn" }); return; }
    const plan = codexPlan({ platform: info.platform || device?.platform || "", shell: shellId, cli: codexCli() });
    if (plan.kind === "install") {
      const yes = await confirmDialog({ title: `在 ${device?.display_name || deviceId} 上安装 Codex？`, confirmLabel: "安装并启动",
        message: `这台设备上没有检测到 Codex。将在下面的终端里运行 OpenAI 官方安装脚本（${plan.install}），装到当前用户目录，然后用设备码登录 ChatGPT 并启动。` });
      if (!yes) return;
    }
    if (plan.kind !== "launch") {
      toast("登录用设备码：在你自己的浏览器打开终端里显示的网址，输入验证码。需先在 ChatGPT 的安全设置里开启“设备码登录”。",
        { title: "Codex 还没登录", timeout: 12000 });
    }
    send(`${plan.text}\r`);
    term?.focus();
    if (plan.kind === "install") setTimeout(() => { if (!left) loadInfo(true); }, 60000);
  }

  /** The device refuses, or the terminal cannot be drawn here: the reason instead of the terminal. */
  function fail(message) {
    if (left || ready) return;
    const old = socket;
    socket = null;
    old?.close();
    ended = true;
    landed();
    drawStatus();
    showCover(message, { busy: false, action: el("button", { class: "desktop-btn", type: "button", onclick: start }, icon("refresh-cw", { size: 13 }), "重试") });
  }

  async function start() {
    showCover(`正在连接 ${device?.display_name || spec.name || deviceId}`);
    fetchJSON(catalog, { quiet: true }).then((list) => {
      if (left) return;
      device = findDevice(list, deviceId) || device;
      describeTab();
      const why = refusal(list, findDevice(list, deviceId));
      if (why) fail(why);
    }, () => { /* the socket says what is wrong */ });
    try { await loadVendor(); } catch (error) { fail(error.message); return; }
    if (left) return;
    if (!term) mountTerminal();
    const take = session;
    session = "";
    connect({ take });
  }

  function dispose() {
    if (left) return;
    left = true;
    landed();
    observer.disconnect();
    fontViews.delete(applyFont);
    deviceInfo(deviceId).listeners.delete(infoChanged);
    document.removeEventListener("pointerdown", outside, true);
    const old = socket;
    socket = null;
    old?.close();
    term?.dispose();
  }

  const view = {
    el: node,
    right: el("div", { class: "tw-view-right" }, status, ccButton),
    show() { node.classList.remove("hidden"); refit(); },
    hide() { node.classList.add("hidden"); closePanel(); },
    focus() { term?.focus(); },
    describe: () => ({ shell: shellId, ...(session && !ended ? { session } : {}) }),
    landed: () => landing,
    add() { win.open({ kind: "terminal", device: deviceId, gateway: spec.gateway, name: tab.name, os: tab.os, shell: shellId }); },
    tabMenu: (own) => [{ label: "复制标签页", icon: "copy", run: () => win.open({ kind: "terminal", device: deviceId, gateway: spec.gateway, name: own.name, os: own.os, shell: shellId }) }],
    release(_tab, moved) {
      if (moved && session && isOpen()) {
        // another window takes the session over; until it has, this socket keeps it (and holds it, should this window go first)
        tell({ type: "hold" });
        const old = socket;
        socket = null;
        old.onclose = old.onmessage = null;
        setTimeout(() => old.close(), 10000);
      }
      dispose();
      return true;
    },
    dispose,
  };
  drawStatus();
  loadInfo();
  start();
  return view;
}

/** One window's worth of terminals inside a console page (``#/terminal/<device>``). */
export async function terminalPage(ctx, { params, query }, api = GATEWAY_TERMINAL_API) {
  const { page, shell: appShell } = ctx;
  appShell.setTitle("终端", [api.back]);
  page.classList.add("wide", "tabwin-page");
  const win = tabWindow(page, { embedded: true, onEmpty: () => { location.hash = api.back?.href || "#/devices"; },
    kinds: { terminal: terminalKind({ apiFor: () => api }) } });
  ctx.onLeave(() => { win.dispose(); page.classList.remove("wide", "tabwin-page"); });
  win.open({ kind: "terminal", device: params.device, gateway: ctx.gatewayId || "", shell: query?.get?.("shell") || "", run: query?.get?.("run") || "" });
}
