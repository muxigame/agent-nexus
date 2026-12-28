// The desktop window's own controls (docs/ui-spec.md §1.8, docs/design.md §9.9). Each platform keeps its own
// conventions, so what the page draws depends on the shell's platform:
//   windows (and the Tauri window on Linux): no native title bar; this 40px bar replaces it. Left: 侧边栏 / 后退 /
//     前进 and the menu bar (文件 编辑 视图 帮助); the empty middle drags the window (double-click maximises); right:
//     minimise / maximise / close drawn in-app (Windows 11 look, or GNOME's under the Ubuntu style).
//   macos: the menus live in the system menu bar (desktop/src-tauri/src/app_menu.rs, built from the same commands);
//     the window keeps its traffic lights over the page, which draws only a slim drag strip with 侧边栏 / 后退 / 前进
//     right of them, and takes no accelerators (the native menu has them).
//   linux-gtk (the Ubuntu launcher): a real GTK header bar with a primary menu (packaging/ubuntu/ubuntu_launcher.py);
//     the page draws nothing and takes only Alt+← / Alt+→ (WebKitGTK keeps arrow keys it gets for itself and never
//     hands them back to GTK's accelerators; text fields and the terminal keep them).
// Where the menus are native the shell runs page commands through window.__ANX_RUN__(id) and the page reports what
// the native menu shows (外观 / 风格 checks, 后退 / 前进 enabled) with the "menu_state" action.
//
// The shell, not the page, says it is the desktop app: its initialization script (desktop/src-tauri
// window_shell.rs bridge_script, or the Ubuntu launcher's user script) defines
//   window.__ANX_DESKTOP__ = {shell, platform: "windows"|"macos"|"linux"|"linux-gtk", controls: bool, version, install, call(action, value)}
// and (Tauri) pushes the window state as window.__ANX_WINDOW__ + the "anx:window" event ({maximized, fullscreen, focused}).
// In a normal browser there is no bridge and nothing here runs. The shell only accepts these actions from the
// local console's own origin (a remote capability for exactly that origin, docs/design.md §9.9).
import { el, icon, toast, modal, copy, fetchJSON, confirmDialog, setTheme, setStyle, themeMode, styleMode, logoSVG, $, $$ } from "./ui.js";

/** The desktop shell's bridge, or null in a browser. */
export function desktopBridge(win = globalThis) {
  const bridge = win?.__ANX_DESKTOP__;
  return bridge && typeof bridge === "object" && typeof bridge.call === "function" ? bridge : null;
}

/** Window actions the page may ask the shell for (the Tauri shell accepts exactly these; the Ubuntu launcher, whose
 *  header bar is native, only "menu_state"). */
export const WINDOW_ACTIONS = ["state", "minimize", "toggle_maximize", "close", "start_dragging", "toggle_fullscreen",
  "zoom", "open_data_dir", "open_log_dir", "open_homepage", "quit", "menu_state"];

/** How the window's controls are drawn: "app" (the in-app bar with menus and caption buttons), "mac" (system menu
 *  bar, traffic lights, a slim drag strip), "native" (the GTK header bar; the page draws nothing). */
export function chromeMode(bridge) {
  const platform = bridge?.platform;
  return platform === "macos" ? "mac" : platform === "linux-gtk" ? "native" : "app";
}

/** The page's command API for a native menu: the shell evaluates window.__ANX_RUN__("new-chat"). */
export const PAGE_API = "__ANX_RUN__";

/** "menu_state": what a native menu shows, as one small number (the action takes only a number):
 *  theme index + 3 × style index + 12 × can go back + 24 × can go forward (0..47). Decoded by app_menu.rs and the
 *  Ubuntu launcher. */
export const MENU_THEMES = ["system", "light", "dark"];
export const MENU_STYLES = ["auto", "mica", "pure", "adwaita"];
export function menuStateCode({ theme = "system", style = "auto", back = false, forward = false } = {}) {
  return Math.max(0, MENU_THEMES.indexOf(theme)) + 3 * Math.max(0, MENU_STYLES.indexOf(style)) + (back ? 12 : 0) + (forward ? 24 : 0);
}
export function decodeMenuState(code) {
  const value = code;
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value > 47) return null;
  return { theme: MENU_THEMES[value % 3], style: MENU_STYLES[Math.floor(value / 3) % 4], back: Math.floor(value / 12) % 2 === 1, forward: value >= 24 };
}

// ---------------------------------------------------------------- menu model

/** The commands of every platform's menus: the in-app menu bar draws these; the macOS menu bar (app_menu.rs) and the
 *  Ubuntu header bar's primary menu (ubuntu_launcher.py GTK_MENU) hold the same ids and labels (tests compare them).
 *  "Mod" is Ctrl (Cmd on macOS). ``native``: the webview already does it from the keyboard; only the menu shows it.
 *  ``mac``: macOS's own accelerators where they differ ({accel, alias}). ``notInText``: left to a focused text field
 *  (Alt+← / Alt+→ move by word there, Option+← / Option+→ on macOS). */
export const MENUS = [
  { id: "file", label: "文件", key: "f", items: [
    { id: "new-chat", label: "新对话", accel: "Mod+N" },
    { id: "new-terminal", label: "新终端" },
    "-",
    { id: "open-data-dir", label: "打开数据目录" },
    "-",
    { id: "close-window", label: "关闭窗口", hint: "核心继续在托盘运行", mac: { accel: "Mod+W" } },
    { id: "quit", label: "退出 Agent Nexus", mac: { accel: "Mod+Q" } },
  ] },
  { id: "edit", label: "编辑", key: "e", items: [
    { id: "undo", label: "撤销", accel: "Mod+Z", native: true },
    { id: "redo", label: "重做", accel: "Mod+Y", alias: ["Mod+Shift+Z"], mac: { accel: "Mod+Shift+Z", alias: ["Mod+Y"] }, native: true },
    "-",
    { id: "cut", label: "剪切", accel: "Mod+X", native: true },
    { id: "copy", label: "复制", accel: "Mod+C", native: true },
    { id: "paste", label: "粘贴", accel: "Mod+V", native: true },
    { id: "select-all", label: "全选", accel: "Mod+A", native: true },
    "-",
    { id: "find", label: "查找", accel: "Mod+F" },
  ] },
  { id: "view", label: "视图", key: "v", items: [
    { id: "toggle-sidebar", label: "显示/隐藏侧边栏", accel: "Mod+B", mac: { accel: "Ctrl+Mod+S" } },
    "-",
    { id: "back", label: "后退", accel: "Alt+Left", mac: { accel: "Mod+[" }, notInText: true },
    { id: "forward", label: "前进", accel: "Alt+Right", mac: { accel: "Mod+]" }, notInText: true },
    { id: "reload", label: "重新加载", accel: "Mod+R", alias: ["F5"] },
    "-",
    { id: "zoom-in", label: "放大", accel: "Mod+=", alias: ["Mod++", "Mod+Shift+="] },
    { id: "zoom-out", label: "缩小", accel: "Mod+-", alias: ["Mod+Shift+-"] },
    { id: "zoom-reset", label: "实际大小", accel: "Mod+0" },
    "-",
    { id: "theme", label: "外观", submenu: [
      { id: "theme:system", label: "跟随系统", radio: "theme", value: "system" },
      { id: "theme:light", label: "浅色", radio: "theme", value: "light" },
      { id: "theme:dark", label: "深色", radio: "theme", value: "dark" },
    ] },
    { id: "style", label: "风格", submenu: [
      { id: "style:auto", label: "自动", radio: "style", value: "auto" },
      { id: "style:mica", label: "云母", radio: "style", value: "mica" },
      { id: "style:pure", label: "纯净", radio: "style", value: "pure" },
      { id: "style:adwaita", label: "Ubuntu", radio: "style", value: "adwaita" },
    ] },
    "-",
    { id: "fullscreen", label: "全屏", accel: "F11", mac: { accel: "Ctrl+Mod+F" } },
  ] },
  { id: "help", label: "帮助", key: "h", items: [
    { id: "check-update", label: "检查更新" },
    { id: "open-log-dir", label: "打开日志目录" },
    { id: "copy-diagnostics", label: "复制诊断信息" },
    "-",
    { id: "homepage", label: "项目主页" },
    { id: "about", label: "关于 Agent Nexus" },
  ] },
];

/** Every menu item with a command (submenus flattened). */
export function menuItems(menus = MENUS) {
  const out = [];
  const walk = (items) => { for (const item of items) { if (item === "-") continue; if (item.submenu) walk(item.submenu); else out.push(item); } };
  for (const menu of menus) walk(menu.items);
  return out;
}

const KEY_NAMES = { left: "ArrowLeft", right: "ArrowRight", up: "ArrowUp", down: "ArrowDown", esc: "Escape", plus: "+" };

/** "Mod+Shift+Z" → {mod, ctrl, alt, shift, key: "z"}. */
export function parseAccel(accel) {
  const parts = accel.split("+");
  // "Mod++": the key is "+" itself
  const key = parts.at(-1) === "" ? "+" : parts.at(-1);
  const mods = new Set(parts.slice(0, parts.at(-1) === "" ? -2 : -1).map((part) => part.toLowerCase()));
  const named = KEY_NAMES[key.toLowerCase()] || key;
  return { mod: mods.has("mod"), ctrl: mods.has("ctrl"), alt: mods.has("alt"), shift: mods.has("shift"),
    key: named.length === 1 ? named.toLowerCase() : named };
}

/** Does a keydown match ``accel``? Mod = Ctrl, or Cmd on macOS; any other modifier must be exactly as written. */
export function matchAccel(event, accel, { mac = false } = {}) {
  const want = parseAccel(accel);
  const ctrl = want.ctrl || (want.mod && !mac), meta = want.mod && mac;
  if (Boolean(event.ctrlKey) !== ctrl || Boolean(event.metaKey) !== meta || Boolean(event.altKey) !== want.alt) return false;
  let key = event.key || "";
  if (key.length === 1) key = key.toLowerCase();
  // with Shift the key is the shifted character ("+" for "=", "_" for "-", "Z" for "z") on most layouts
  const shifted = { "+": "=", _: "-" };
  if (want.key.length === 1 && !want.shift && event.shiftKey) return false;
  if (want.shift && !event.shiftKey) return false;
  if (key === want.key) return true;
  if (want.shift && shifted[key] === want.key) return true;
  // the physical key, for layouts whose Ctrl+key reports another character
  const code = event.code || "";
  if (want.key.length === 1 && /^[a-z0-9]$/.test(want.key)) return code === `Key${want.key.toUpperCase()}` || code === `Digit${want.key}`;
  if (want.key === "=" && (code === "Equal" || code === "NumpadAdd")) return true;
  if (want.key === "-" && (code === "Minus" || code === "NumpadSubtract")) return true;
  if (want.key === "+" && code === "NumpadAdd") return true;
  return false;
}

/** How a menu shows an accelerator: "Ctrl+Shift+Z", "Alt+←", on macOS "⌘N". */
export function accelLabel(accel, { mac = false } = {}) {
  const { mod, ctrl, alt, shift, key } = parseAccel(accel);
  const arrows = { ArrowLeft: "←", ArrowRight: "→", ArrowUp: "↑", ArrowDown: "↓", Escape: "Esc" };
  const name = arrows[key] || (key.length === 1 ? key.toUpperCase() : key);
  if (mac) return `${ctrl ? "⌃" : ""}${alt ? "⌥" : ""}${shift ? "⇧" : ""}${mod ? "⌘" : ""}${name}`;
  return [mod || ctrl ? "Ctrl" : "", alt ? "Alt" : "", shift ? "Shift" : "", name].filter(Boolean).join("+");
}

/** The accelerators of ``item`` on this platform: [primary, ...aliases]. */
export function itemAccels(item, { mac = false } = {}) {
  const own = mac && item.mac ? item.mac : item;
  return own.accel ? [own.accel, ...(own.alias || [])] : [];
}

/** A focused text field: an input that takes text, a textarea, or contenteditable. */
export function isTextField(node) {
  if (!node || node.nodeType !== 1) return false;
  if (node.isContentEditable || node.closest?.("[contenteditable=''], [contenteditable='true']")) return true;
  const tag = (node.tagName || "").toLowerCase();
  if (tag === "textarea") return true;
  if (tag !== "input") return false;
  return !/^(button|checkbox|color|file|hidden|image|radio|range|reset|submit)$/i.test(node.type || "text");
}

/** Where keys belong to the page (the terminal, the remote desktop): no accelerator but F11 is taken from them. */
export const KEY_CAPTURE = ".xterm, .term-frame, .desktop-screen, [data-keys=\"capture\"]";

/** The command a keydown asks for, or null. Native edit keys are left to the webview. */
export function commandForKey(event, { mac = false, menus = MENUS } = {}) {
  const captured = event.target?.closest?.(KEY_CAPTURE);
  const typing = isTextField(event.target);
  for (const item of menuItems(menus)) {
    if (!item.accel || item.native) continue;
    if (captured && item.accel !== "F11") continue;
    if (typing && item.notInText) continue;
    for (const accel of itemAccels(item, { mac })) if (matchAccel(event, accel, { mac })) return item.id;
  }
  return null;
}

/** The key that moves the keyboard into the menu bar: F10 (Windows, Linux), ⌃F2 (macOS's "focus the menu bar"). */
export function isMenubarKey(event, { mac = false } = {}) {
  if (event.altKey || event.metaKey || event.shiftKey) return false;
  return mac ? event.key === "F2" && Boolean(event.ctrlKey) : event.key === "F10" && !event.ctrlKey;
}

/** The keys the page itself handles under the GTK header bar: WebKitGTK uses Alt+arrow for itself and never hands
 *  it back to the window, so the launcher's accelerators cannot see it (docs/design.md §9.9). */
export const NATIVE_PAGE_KEYS = ["back", "forward"];

/** Zoom steps (Chromium's); ``direction`` 1 / -1 / 0 (reset). */
export const ZOOM_STEPS = [0.5, 0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2];
export function nextZoom(current, direction) {
  if (!direction) return 1;
  const value = Number(current) || 1;
  if (direction > 0) return ZOOM_STEPS.find((step) => step > value + 0.001) ?? ZOOM_STEPS.at(-1);
  return [...ZOOM_STEPS].reverse().find((step) => step < value - 0.001) ?? ZOOM_STEPS[0];
}

function storedZoom() {
  try { const value = Number(localStorage.getItem("anx-zoom")); return ZOOM_STEPS.includes(value) ? value : 1; } catch { return 1; }
}

/** Shown under 帮助 → 复制诊断信息: versions, platform, install mode, core URL. Never a token, a key or a path
 *  (the data directory's path names the OS user; it is pasted into bug reports). */
export function diagnosticsText({ bridge, ping = {}, update = {}, origin = "", userAgent = "", style = "", theme = "", zoom = 1, now = new Date() }) {
  const install = { system: "所有用户（系统服务）", user: "当前用户" }[bridge?.install] || bridge?.install || "未知";
  const lines = [
    "Agent Nexus 诊断信息",
    `核心版本：${ping.anx || ping.mcpm || "未知"}`,
    `桌面外壳：${bridge ? `${bridge.shell || "desktop"} ${bridge.version || ""}`.trim() : "浏览器"}`,
    `平台：${bridge?.platform || "未知"}${ping.platform ? `（核心 ${ping.platform}）` : ""}`,
    `安装方式：${install}${ping.system_service ? " · 核心为系统服务" : ""}`,
    `核心地址：${origin}`,
    `更新：${update.current ? `v${update.current}` : "未知"}${update.available ? ` → v${update.version} 可用` : ""}${update.mode ? ` · ${update.mode}` : ""}${update.updater ? ` · ${update.updater}` : ""}`,
    `外观：${style || "auto"} · ${theme || "system"} · 缩放 ${Math.round(zoom * 100)}%`,
    `浏览器内核：${userAgent}`,
    `时间：${now.toISOString()}`,
  ];
  return lines.join("\n");
}

// ---------------------------------------------------------------- caption buttons

const CAPTION = {
  // Windows 11 caption glyphs (10px, hairline), and GNOME's symbolic window icons
  minimize: '<svg viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><path d="M0 5.5h10" stroke="currentColor" fill="none"/></svg>',
  maximize: '<svg viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><rect x=".5" y=".5" width="9" height="9" rx="1" stroke="currentColor" fill="none"/></svg>',
  restore: '<svg viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><rect x=".5" y="2.5" width="7" height="7" rx="1" stroke="currentColor" fill="none"/><path d="M2.5 2.5V1.5a1 1 0 0 1 1-1h5a1 1 0 0 1 1 1v5a1 1 0 0 1-1 1h-1" stroke="currentColor" fill="none"/></svg>',
  close: '<svg viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><path d="M.5.5l9 9M9.5.5l-9 9" stroke="currentColor" fill="none"/></svg>',
};

/** Shared caption buttons, independent of the main console menu and navigation. */
function captionControls(call, { close, tabIndex = "-1" }) {
  const max = el("button", { class: "winbar-cap max", type: "button", tabindex: tabIndex,
    "aria-label": "最大化", title: "最大化", onclick: () => call("toggle_maximize"), html: CAPTION.maximize });
  const controls = el("div", { class: "winbar-caps", role: "group", "aria-label": "窗口控制" },
    el("button", { class: "winbar-cap min", type: "button", tabindex: tabIndex,
      "aria-label": "最小化", title: "最小化", onclick: () => call("minimize"), html: CAPTION.minimize }),
    max,
    el("button", { class: "winbar-cap close", type: "button", tabindex: tabIndex,
      "aria-label": "关闭", title: close.title, onclick: close.run, html: CAPTION.close }));
  const apply = (state) => {
    if (!state) return;
    const maximized = Boolean(state.maximized || state.fullscreen);
    max.innerHTML = maximized ? CAPTION.restore : CAPTION.maximize;
    const label = state.fullscreen ? "退出全屏" : maximized ? "向下还原" : "最大化";
    max.setAttribute("aria-label", label);
    max.title = label;
  };
  return { controls, apply };
}

/** Native remote popup only. The supplied close action follows the viewer's own teardown. */
export function mountViewerCaption(bar, drag, close, win = globalThis) {
  const bridge = win.__ANX_VIEWER_CAPTION__;
  if (!bridge || typeof bridge.call !== "function") return null;
  const call = (action) => Promise.resolve().then(() => bridge.call(action)).then(apply, () => {});
  const { controls, apply: update } = captionControls(call, {
    tabIndex: "0", close: { title: "断开并关闭这个窗口", run: close },
  });
  let active = true;
  const apply = (state) => {
    if (!active || !state) return;
    update(state);
    bar.dataset.windowFocused = String(state.focused !== false);
  };
  const onWindow = (event) => apply(event.detail);
  win.addEventListener("anx:window", onWindow);
  const onDrag = (event) => {
    if (event.button !== 0 || event.target !== drag || !event.detail) return;
    event.preventDefault();
    call(event.detail === 2 ? "toggle_maximize" : "start_dragging");
  };
  drag.addEventListener("mousedown", onDrag);
  bar.classList.add("desktop-caption", "winbar");
  drag.classList.add("winbar-drag");
  if (bridge.controls !== false) bar.append(controls);  // macOS keeps its own buttons over the bar
  apply(win.__ANX_WINDOW__);
  call("state");
  return () => {
    active = false;
    win.removeEventListener("anx:window", onWindow);
    drag.removeEventListener("mousedown", onDrag);
  };
}

// ---------------------------------------------------------------- the bar

/**
 * mountWindowBar(shell) inside the desktop app (no-op in a browser). ``shell`` is renderShell()'s result.
 * Returns {bar, run(commandId), destroy()} or null; ``bar`` is null where the shell's own header bar is native.
 */
export function mountWindowBar(shell, { bridge = desktopBridge(), win = globalThis } = {}) {
  if (!bridge) return null;
  const doc = win.document, root = doc.documentElement;
  const mode = chromeMode(bridge), mac = mode === "mac";
  const call = (action, value) => { try { return Promise.resolve(bridge.call(action, value)).catch(() => null); } catch { return Promise.resolve(null); } };
  root.dataset.desktop = bridge.platform || "desktop";
  if (bridge.controls === false) root.dataset.desktopControls = "none"; else delete root.dataset.desktopControls;

  // ---- left: navigation buttons (the in-app bar and macOS's strip; the GTK header bar has its own)
  const button = (glyph, label, command, accel) => el("button", { class: "winbar-btn", type: "button", "aria-label": label,
    title: accel ? `${label}（${accelLabel(accel, { mac })}）` : label, tabindex: "-1", onclick: () => run(command) }, icon(glyph, { size: 16 }));
  const accelOf = (id) => itemAccels(menuItems().find((item) => item.id === id), { mac })[0];
  const backButton = mode === "native" ? null : button("arrow-left", "后退", "back", accelOf("back"));
  const forwardButton = mode === "native" ? null : button("arrow-right", "前进", "forward", accelOf("forward"));
  const nav = mode === "native" ? null
    : el("div", { class: "winbar-nav" }, button("panel-left", "显示/隐藏侧边栏", "toggle-sidebar", accelOf("toggle-sidebar")), backButton, forwardButton);

  // ---- the menu bar (only the in-app bar: macOS and GTK menus are native)
  const tops = mode !== "app" ? [] : MENUS.map((menu) => el("button", { class: "winbar-menu", type: "button", role: "menuitem", "aria-haspopup": "menu",
    "aria-expanded": "false", tabindex: "-1", dataset: { menu: menu.id } }, menu.label));
  const menubar = mode !== "app" ? null : el("div", { class: "winbar-menus", role: "menubar", "aria-label": "菜单栏" }, tops);

  // ---- right: caption buttons
  const caption = mode === "app" && bridge.controls !== false ? captionControls(call, {
    close: { title: "关闭（Agent Nexus 继续在托盘运行）", run: () => call("close") },
  }) : null;
  const controls = caption?.controls;

  const drag = el("div", { class: "winbar-drag", "aria-hidden": "true" });
  const bar = mode === "native" ? null
    : el("header", { class: "winbar", role: "banner", dataset: { platform: bridge.platform || "" } }, nav, menubar, drag, controls);
  if (bar) doc.body.prepend(bar);

  // ---- dragging: the bar's empty space (the middle, and the gaps between buttons)
  let downAt = null;
  bar?.addEventListener("mousedown", (event) => {
    if (event.button !== 0 || event.target.closest("button, a, input, [role=menuitem]")) return;
    event.preventDefault();
    if (event.detail === 2) {
      if (mac) { downAt = [event.clientX, event.clientY]; return; }  // macOS zooms on mouseup, like its own title bars
      call("toggle_maximize");
      return;
    }
    if (event.detail === 1) call("start_dragging");
  });
  bar?.addEventListener("mouseup", (event) => {
    if (mac && downAt && event.detail === 2 && event.clientX === downAt[0] && event.clientY === downAt[1]) call("toggle_maximize");
    downAt = null;
  });

  // ---- window state from the shell
  const applyState = (state) => {
    if (!state) return;
    const maximized = Boolean(state.maximized || state.fullscreen);
    root.dataset.windowMaximized = String(maximized);
    root.dataset.windowFocused = String(state.focused !== false);
    root.dataset.windowFullscreen = String(Boolean(state.fullscreen));
    caption?.apply(state);
  };
  const onWindow = (event) => applyState(event.detail);
  win.addEventListener("anx:window", onWindow);
  applyState(win.__ANX_WINDOW__);
  if (mode !== "native") call("state");

  // ---- history (Navigation API where the webview has it)
  const history = () => {
    const navigation = win.navigation;
    return { back: navigation && "canGoBack" in navigation ? navigation.canGoBack : true,
      forward: navigation && "canGoForward" in navigation ? navigation.canGoForward : true };
  };
  // ---- what a native menu shows (macOS, GTK): the 外观 / 风格 checks and whether 后退 / 前进 can act
  let reported = null;
  const reportMenuState = () => {
    if (mode === "app") return;
    const code = menuStateCode({ theme: themeMode(), style: styleMode(), ...history() });
    if (code === reported) return;
    reported = code;
    call("menu_state", code);
  };
  const syncHistory = () => {
    const { back, forward } = history();
    if (backButton) backButton.disabled = !back;
    if (forwardButton) forwardButton.disabled = !forward;
    reportMenuState();
  };
  const onHash = () => setTimeout(syncHistory);
  win.addEventListener("hashchange", onHash);
  win.addEventListener("anx:appearance", reportMenuState);
  syncHistory();

  // ---- zoom, remembered for this console (the GTK launcher zooms the view itself)
  let zoom = storedZoom();
  if (zoom !== 1 && mode !== "native") call("zoom", zoom);
  const setZoom = (value) => {
    zoom = value;
    try { if (value === 1) localStorage.removeItem("anx-zoom"); else localStorage.setItem("anx-zoom", String(value)); } catch { /* ignore */ }
    call("zoom", value);
    toast(`缩放 ${Math.round(value * 100)}%`, { type: "info", timeout: 1200 });
  };

  // ---- menus
  let openMenu = null;     // {index, popup, sub}
  let keyboardMode = false;
  let restoreFocus = null;
  let altAlone = false;

  const itemNode = (item, popup) => {
    if (item === "-") return el("div", { class: "winbar-sep", role: "separator" });
    const checked = item.radio ? (item.radio === "theme" ? themeMode() : styleMode()) === item.value : null;
    const node = el("button", { class: "winbar-item", type: "button", tabindex: "-1",
      role: item.radio ? "menuitemradio" : "menuitem", "aria-checked": item.radio ? String(checked) : null,
      "aria-haspopup": item.submenu ? "menu" : null, "aria-expanded": item.submenu ? "false" : null, title: item.hint || null, dataset: { command: item.id } },
      el("span", { class: "winbar-check" }, checked ? icon("check", { size: 14 }) : null),
      el("span", { class: "winbar-label" }, item.label),
      item.submenu ? icon("chevron-right", { size: 14, cls: "winbar-more" }) : el("span", { class: "winbar-accel" }, item.accel ? accelLabel(itemAccels(item, { mac })[0], { mac }) : ""));
    node.addEventListener("mousedown", (event) => event.preventDefault());  // keep the page's focus (编辑 acts on it)
    node.addEventListener("mouseenter", () => {
      if (keyboardMode) node.focus({ preventScroll: true });  // the mouse only highlights (:hover): the page keeps its focus
      if (item.submenu) openSub(popup, node, item); else closeSub(popup);
    });
    node.addEventListener("click", () => {
      if (item.submenu) { openSub(popup, node, item, true); return; }
      closeMenus(true);
      run(item.id);
    });
    return node;
  };

  const place = (popup, rect, side) => {
    popup.style.position = "fixed";
    doc.body.append(popup);
    const width = popup.offsetWidth, height = popup.offsetHeight;
    const vw = win.innerWidth, vh = win.innerHeight;
    let left = side ? rect.right - 2 : rect.left;
    let top = side ? rect.top - 5 : rect.bottom + 2;
    if (left + width > vw - 4) left = side ? rect.left - width + 2 : vw - width - 4;
    if (top + height > vh - 4) top = Math.max(4, vh - height - 4);
    popup.style.left = `${Math.max(4, Math.round(left))}px`;
    popup.style.top = `${Math.round(top)}px`;
  };

  const items = (popup) => $$(":scope > .winbar-item:not(:disabled)", popup);

  function openSub(popup, node, item, focusFirst = false) {
    if (popup.sub?.item === item) { if (focusFirst) items(popup.sub.node)[0]?.focus(); return; }
    closeSub(popup);
    const sub = el("div", { class: "winbar-popup winbar-sub", role: "menu", "aria-label": item.label });
    sub.append(...item.submenu.map((child) => itemNode(child, sub)));
    place(sub, node.getBoundingClientRect(), true);
    node.setAttribute("aria-expanded", "true");
    popup.sub = { item, node: sub, anchor: node };
    if (focusFirst) items(sub)[0]?.focus();
  }

  function closeSub(popup) {
    if (!popup?.sub) return;
    closeSub(popup.sub.node);
    popup.sub.node.remove();
    popup.sub.anchor.setAttribute("aria-expanded", "false");
    popup.sub = null;
  }

  function open(index, { focusFirst = false } = {}) {
    if (openMenu?.index === index) return;
    closeMenus(false);
    const menu = MENUS[index], top = tops[index];
    const popup = el("div", { class: "winbar-popup", role: "menu", "aria-label": menu.label });
    popup.append(...menu.items.map((item) => itemNode(item, popup)));
    syncMenuState(popup);
    place(popup, top.getBoundingClientRect(), false);
    top.setAttribute("aria-expanded", "true");
    top.classList.add("open");
    openMenu = { index, popup };
    if (focusFirst) items(popup)[0]?.focus();
    else if (keyboardMode) top.focus({ preventScroll: true });
    doc.addEventListener("pointerdown", outside, true);
  }

  function syncMenuState(popup) {
    for (const node of $$(".winbar-item", popup)) {
      const id = node.dataset.command;
      if (id === "back") node.disabled = backButton.disabled;
      if (id === "forward") node.disabled = forwardButton.disabled;
      if (id === "fullscreen") node.querySelector(".winbar-label").firstChild.textContent = root.dataset.windowFullscreen === "true" ? "退出全屏" : "全屏";
    }
  }

  function closeMenus(returnFocus) {
    if (openMenu) {
      closeSub(openMenu.popup);
      openMenu.popup.remove();
      tops[openMenu.index].setAttribute("aria-expanded", "false");
      tops[openMenu.index].classList.remove("open");
      openMenu = null;
      doc.removeEventListener("pointerdown", outside, true);
    }
    if (returnFocus) leaveMenubar();
  }

  function leaveMenubar() {
    keyboardMode = false;
    bar.classList.remove("keyboard");
    const target = restoreFocus;
    restoreFocus = null;
    const inMenus = () => bar.contains(doc.activeElement) || doc.activeElement?.closest?.(".winbar-popup");
    if (target?.isConnected && target !== doc.body && inMenus()) target.focus?.({ preventScroll: true });
    if (inMenus()) doc.activeElement.blur();
  }

  function enterMenubar() {
    if (!bar.contains(doc.activeElement)) restoreFocus = doc.activeElement;
    keyboardMode = true;
    bar.classList.add("keyboard");
    tops[0].focus();
  }

  const outside = (event) => {
    if (!openMenu) return;
    const inside = event.target.closest?.(".winbar-popup") || tops.includes(event.target.closest?.(".winbar-menu"));
    if (!inside) closeMenus(false);
  };

  tops.forEach((top, index) => {
    top.addEventListener("mousedown", (event) => {
      event.preventDefault();  // the page keeps its focus
      if (!bar.contains(doc.activeElement)) restoreFocus = doc.activeElement;
      if (openMenu?.index === index) closeMenus(true); else open(index);
    });
    top.addEventListener("click", (event) => { if (event.detail === 0) open(index, { focusFirst: true }); });  // Enter / Space
    top.addEventListener("mouseenter", () => { if (openMenu && openMenu.index !== index) open(index); });
  });

  const focusedTop = () => tops.indexOf(doc.activeElement);
  const activePopup = () => {
    let popup = openMenu?.popup;
    while (popup?.sub && popup.sub.node.contains(doc.activeElement)) popup = popup.sub.node;
    return popup;
  };

  // ---- keyboard: menus first, then accelerators
  function onKey(event) {
    if (event.defaultPrevented && !openMenu) return;
    // the terminal and the remote desktop keep F10 (htop, mc) and a lone Alt (Meta, the remote side's menus)
    const captured = Boolean(event.target?.closest?.(KEY_CAPTURE));
    if (event.key === "Alt" && !event.ctrlKey && !event.metaKey && !event.shiftKey) { altAlone = !event.repeat && !captured; return; }
    altAlone = false;
    if (event.isComposing) return;
    const inBar = bar.contains(doc.activeElement) || openMenu?.popup.contains(doc.activeElement) || Boolean(openMenu);
    if (isMenubarKey(event, { mac }) && !captured) {
      event.preventDefault();
      if (keyboardMode || openMenu) closeMenus(true); else enterMenubar();
      return;
    }
    // Alt+F / Alt+E / Alt+V / Alt+H open a menu (Windows and Linux)
    if (!mac && event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && !captured) {
      const index = MENUS.findIndex((menu) => menu.key === (event.key || "").toLowerCase() || `Key${menu.key.toUpperCase()}` === event.code);
      if (index >= 0) {
        event.preventDefault();
        if (!bar.contains(doc.activeElement)) restoreFocus = doc.activeElement;
        keyboardMode = true; bar.classList.add("keyboard");
        open(index, { focusFirst: true });
        return;
      }
    }
    if (inBar && (keyboardMode || openMenu)) {
      if (menuKey(event)) { event.preventDefault(); event.stopPropagation(); }
      return;
    }
    const command = commandForKey(event, { mac });
    if (command) { event.preventDefault(); event.stopPropagation(); run(command); }
  }

  function menuKey(event) {
    const key = event.key;
    const popup = activePopup();
    const topIndex = focusedTop();
    if (key === "Escape") {
      if (popup && popup !== openMenu?.popup) {  // a submenu: back to its parent item
        const parent = findParent(popup);
        if (parent) { const anchor = parent.sub.anchor; closeSub(parent); anchor.focus(); }
        return true;
      }
      if (openMenu) { const index = openMenu.index; closeMenus(false); if (keyboardMode) tops[index].focus(); else leaveMenubar(); return true; }
      leaveMenubar();
      return true;
    }
    if (topIndex >= 0 && !openMenu?.popup.contains(doc.activeElement)) {
      if (key === "ArrowRight" || key === "ArrowLeft") {
        const next = (topIndex + (key === "ArrowRight" ? 1 : -1) + tops.length) % tops.length;
        if (openMenu) open(next, { focusFirst: true }); else tops[next].focus();
        return true;
      }
      if (key === "ArrowDown" || key === "Enter" || key === " ") { open(topIndex, { focusFirst: true }); return true; }
      if (key === "ArrowUp") { open(topIndex); const list = items(openMenu.popup); list.at(-1)?.focus(); return true; }
      if (key === "Tab") { closeMenus(true); return true; }
      return false;
    }
    if (!popup) return false;
    const list = items(popup);
    const index = list.indexOf(doc.activeElement);
    if (key === "ArrowDown" || key === "ArrowUp") {
      const next = key === "ArrowDown" ? (index + 1) % list.length : (index <= 0 ? list.length - 1 : index - 1);
      list[next]?.focus();
      return true;
    }
    if (key === "Home") { list[0]?.focus(); return true; }
    if (key === "End") { list.at(-1)?.focus(); return true; }
    const current = list[index];
    if (key === "ArrowRight") {
      if (current?.getAttribute("aria-haspopup") === "menu") { current.click(); return true; }
      open((openMenu.index + 1) % tops.length, { focusFirst: true });
      return true;
    }
    if (key === "ArrowLeft") {
      const parent = findParent(popup);
      if (parent) { const anchor = parent.sub.anchor; closeSub(parent); anchor.focus(); return true; }
      open((openMenu.index - 1 + tops.length) % tops.length, { focusFirst: true });
      return true;
    }
    if (key === "Enter" || key === " ") { current?.click(); return true; }
    if (key === "Tab") { closeMenus(true); return true; }
    return false;
  }

  function findParent(popup) {
    let node = openMenu?.popup;
    while (node?.sub) { if (node.sub.node === popup) return node; node = node.sub.node; }
    return null;
  }

  const onKeyUp = (event) => {
    if (event.key !== "Alt" || !altAlone || mac || event.target?.closest?.(KEY_CAPTURE)) { altAlone = false; return; }
    altAlone = false;
    event.preventDefault();
    if (keyboardMode || openMenu) closeMenus(true); else enterMenubar();
  };
  const onBlur = () => { altAlone = false; closeMenus(false); if (keyboardMode) leaveMenubar(); };
  const onResize = () => closeMenus(false);
  // Only the in-app bar takes keys: macOS's menu bar and GTK's accelerators already have them (no double handling;
  // GTK gives the page the first chance, so text fields and the terminal keep theirs).
  if (mode === "app") {
    win.addEventListener("keydown", onKey, true);
    win.addEventListener("keyup", onKeyUp, true);
    win.addEventListener("blur", onBlur);
    win.addEventListener("resize", onResize);
    bar.addEventListener("focusout", () => setTimeout(() => {
      const inside = bar.contains(doc.activeElement) || doc.activeElement?.closest?.(".winbar-popup");
      if (!inside && keyboardMode) { keyboardMode = false; bar.classList.remove("keyboard"); closeMenus(false); }
    }));
  }

  // GTK: back / forward from the keyboard (NATIVE_PAGE_KEYS). Bubble phase, so the terminal or an editor that took
  // the key (preventDefault) keeps it; handled keys are prevented, so WebKit does not hand them to GTK as well.
  const onNativeKey = (event) => {
    if (event.defaultPrevented || event.isComposing) return;
    const command = commandForKey(event);
    if (NATIVE_PAGE_KEYS.includes(command)) { event.preventDefault(); run(command); }
  };
  if (mode === "native") {
    win.addEventListener("keydown", onNativeKey);
    try { localStorage.removeItem("anx-zoom"); } catch { /* the launcher keeps the zoom (ubuntu_launcher.py) */ }
  }

  // ---- commands
  const editTarget = () => {
    const target = restoreFocus?.isConnected ? restoreFocus : doc.activeElement;
    if (target && target !== doc.body && !bar?.contains(target)) target.focus?.({ preventScroll: true });
    return target;
  };
  const exec = (name) => { editTarget(); try { return doc.execCommand(name); } catch { return false; } };

  const commands = {
    "new-chat": () => { win.location.hash = "#/chat?new=1"; },
    "new-terminal": () => newTerminal(),
    "open-data-dir": () => call("open_data_dir"),
    "close-window": () => call("close"),
    quit: () => quit(),
    undo: () => exec("undo"),
    redo: () => exec("redo"),
    cut: () => exec("cut"),
    copy: () => exec("copy"),
    paste: () => paste(),
    "select-all": () => exec("selectAll"),
    find: () => openFind(),
    "toggle-sidebar": () => shell?.toggleSidebar?.(),
    // never back out of the console: the window's previous page can be the startup page (both shells replace it
    // now, but a webview with the Navigation API says so for certain)
    back: () => { if (history().back) win.history.back(); },
    forward: () => { if (history().forward) win.history.forward(); },
    reload: () => reload(),
    "zoom-in": () => setZoom(nextZoom(zoom, 1)),
    "zoom-out": () => setZoom(nextZoom(zoom, -1)),
    "zoom-reset": () => setZoom(1),
    fullscreen: () => call("toggle_fullscreen"),
    "check-update": () => checkUpdate(),
    "open-log-dir": () => call("open_log_dir"),
    "copy-diagnostics": () => copyDiagnostics(),
    homepage: () => call("open_homepage"),
    about: () => about(),
  };
  for (const value of MENU_THEMES) commands[`theme:${value}`] = () => setTheme(value);
  for (const value of MENU_STYLES) commands[`style:${value}`] = () => setStyle(value);

  function run(id) {
    if (typeof id !== "string" || !Object.hasOwn(commands, id)) return;
    try { const result = commands[id](); if (result?.catch) result.catch(() => {}); } catch { /* a command never breaks the bar */ }
    reportMenuState();
  }
  // the native menus' way in (macOS menu bar, GTK header bar): a command id, nothing else
  Object.defineProperty(win, PAGE_API, { value: (id) => { run(id); }, configurable: true });

  async function newTerminal() {
    let devices = [];
    try { ({ devices = [] } = await fetchJSON("/api/devices", { quiet: true })); } catch { /* not joined */ }
    const me = devices.find((device) => device.self && device.online && device.terminal);
    if (me) { win.location.hash = `#/terminal/${encodeURIComponent(me.device_id)}`; return; }
    win.location.hash = "#/devices";
    toast("在设备列表里选择要打开终端的设备", { type: "info" });
  }

  async function quit() {
    const system = bridge.install === "system";
    const ok = await confirmDialog({ title: "退出 Agent Nexus？",
      message: system ? "只关闭桌面界面和托盘，核心服务继续在后台运行。" : "会停止 Agent Nexus 和它管理的所有服务；只想收起窗口请用“关闭窗口”。",
      confirmLabel: "退出", danger: !system });
    if (ok) call("quit");
  }

  async function paste() {
    const target = editTarget();
    let done = false;
    try { done = doc.execCommand("paste"); } catch { done = false; }
    if (done) return;
    try {
      const text = await win.navigator.clipboard.readText();
      target?.focus?.({ preventScroll: true });
      if (!doc.execCommand("insertText", false, text)) throw new Error("not editable");
    } catch { toast("请用 Ctrl+V 粘贴", { type: "info", timeout: 2000 }); }
  }

  async function reload() {
    try {
      const response = await win.fetch("/api/ping", { cache: "no-store" });
      if (!response.ok) throw new Error(String(response.status));
    } catch {
      toast("核心服务暂时没有响应，稍后再重新加载", { type: "warn" });
      return;
    }
    win.location.reload();
  }

  async function checkUpdate() {
    let data;
    try { data = await fetchJSON("/api/app/update", { quiet: true }); } catch { toast("无法读取更新状态", { type: "bad" }); return; }
    if (!(data.desktop_app || data.updater)) { toast("这台设备不能在这里更新", { type: "warn" }); return; }
    const note = toast("正在检查更新…", { type: "info", timeout: 0 });
    try {
      await fetchJSON("/api/app/update/check", { method: "POST" });
      const before = data.checked_at;
      for (let i = 0; i < 30; i += 1) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const next = await fetchJSON("/api/app/update", { quiet: true });
        if (next.checked_at !== before) { data = next; break; }
      }
    } catch { note.dismiss(); return; }
    note.dismiss();
    if (data.available) toast(`v${data.version} 可以更新（当前 v${data.current}）`, { action: { label: "前往设置", onClick: () => { win.location.hash = "#/settings"; } }, timeout: 8000 });
    else toast(data.error ? `检查失败：${data.error}` : `已是最新版本（v${data.current}）`, { type: data.error ? "bad" : "ok" });
  }

  async function copyDiagnostics() {
    const [ping, update] = await Promise.all([
      fetchJSON("/api/ping", { quiet: true }).catch(() => ({})),
      fetchJSON("/api/app/update", { quiet: true }).catch(() => ({}))]);
    const text = diagnosticsText({ bridge, ping, update, origin: win.location.origin, userAgent: win.navigator.userAgent,
      style: styleMode(), theme: themeMode(), zoom });
    await copy(text, { label: "诊断信息已复制" });
  }

  async function about() {
    const ping = await fetchJSON("/api/ping", { quiet: true }).catch(() => ({}));
    const version = ping.anx || ping.mcpm || bridge.version || "";
    modal({ title: "关于 Agent Nexus", size: "sm",
      body: el("div", { class: "winbar-about" },
        el("div", { class: "winbar-about-mark", html: logoSVG(56) }),
        el("div", { class: "stack" },
          el("strong", {}, "Agent Nexus"),
          el("span", { class: "muted small" }, `版本 ${version ? `v${version}` : "未知"}`),
          bridge.version && bridge.version !== version ? el("span", { class: "muted small" }, `桌面外壳 v${bridge.version}`) : null,
          el("span", { class: "faint xs" }, "在你自己的设备之间连接 Agent、终端和工具。"))),
      actions: [
        { label: "项目主页", icon: "external-link", onClick: () => { call("open_homepage"); return false; } },
        { label: "好", variant: "primary" },
      ] });
  }

  // ---- find in page: a page's own search box when it has one, else a small find bar
  let findBar = null;
  function openFind() {
    const scope = $(".overlay") || $("#page") || doc.body;
    const search = $$('input[type="search"], [data-find]', scope).find((node) => node.offsetParent !== null);
    if (search) { search.focus(); search.select?.(); return; }
    if (findBar) { findBar.querySelector("input").select(); findBar.querySelector("input").focus(); return; }
    const input = el("input", { class: "input winbar-find-input", type: "text", placeholder: "在页面中查找", "aria-label": "在页面中查找" });
    const status = el("span", { class: "winbar-find-status faint xs" });
    const go = (backwards) => {
      const text = input.value;
      if (!text) return;
      let found = false;
      try { found = win.find(text, false, backwards, true, false, false, false); } catch { found = false; }
      status.textContent = found ? "" : "无结果";
      input.focus();
    };
    const close = () => { findBar?.remove(); findBar = null; try { win.getSelection()?.collapseToStart(); } catch { /* ignore */ } };
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); go(event.shiftKey); }
      if (event.key === "Escape") { event.preventDefault(); close(); }
    });
    input.addEventListener("input", () => { status.textContent = ""; });
    findBar = el("div", { class: "winbar-find", role: "search" }, icon("search", { size: 14, cls: "faint" }), input, status,
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "上一个", title: "上一个（Shift+Enter）", onclick: () => go(true) }, icon("chevron-down", { size: 14, cls: "flip" })),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "下一个", title: "下一个（Enter）", onclick: () => go(false) }, icon("chevron-down", { size: 14 })),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "关闭查找", onclick: close }, icon("x", { size: 14 })));
    doc.body.append(findBar);
    input.focus();
  }

  return {
    bar, run,
    destroy() {
      closeMenus(false);
      win.removeEventListener("keydown", onKey, true);
      win.removeEventListener("keyup", onKeyUp, true);
      win.removeEventListener("keydown", onNativeKey);
      win.removeEventListener("blur", onBlur);
      win.removeEventListener("resize", onResize);
      win.removeEventListener("anx:window", onWindow);
      win.removeEventListener("hashchange", onHash);
      win.removeEventListener("anx:appearance", reportMenuState);
      delete win[PAGE_API];
      bar?.remove();
    },
  };
}
