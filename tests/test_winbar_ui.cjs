"use strict";
// The desktop window's controls (docs/ui-spec.md §1.8, docs/design.md §9.9): the menu model and its accelerators, the
// same commands in the macOS menu bar (app_menu.rs) and the Ubuntu header bar (ubuntu_launcher.py), the desktop
// detection (only the shell's bridge turns it on), and static checks on the pages that carry it.
// The bar in a browser (drag, caption buttons, accelerators, keyboard menus) is driven by tests/test_window_bar.py.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { pathToFileURL } = require("node:url");

const REPO = path.join(__dirname, "..");
const STATIC = path.join(REPO, "agent_nexus/static");
const load = () => import(pathToFileURL(path.join(STATIC, "ui/winbar.js")).href);
const key = (init) => ({ ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, code: "", target: null, ...init });

test("the four menus hold every command the owner asked for, in Chinese, each id once", async () => {
  const { MENUS, menuItems } = await load();
  assert.deepEqual(MENUS.map((m) => m.label), ["文件", "编辑", "视图", "帮助"]);
  const labels = (id) => MENUS.find((m) => m.id === id).items.filter((i) => i !== "-").map((i) => i.label);
  assert.deepEqual(labels("file"), ["新对话", "新终端", "打开数据目录", "关闭窗口", "退出 Agent Nexus"]);
  assert.deepEqual(labels("edit"), ["撤销", "重做", "剪切", "复制", "粘贴", "全选", "查找"]);
  assert.deepEqual(labels("view"), ["显示/隐藏侧边栏", "后退", "前进", "重新加载", "放大", "缩小", "实际大小", "外观", "风格", "全屏"]);
  assert.deepEqual(labels("help"), ["检查更新", "打开日志目录", "复制诊断信息", "项目主页", "关于 Agent Nexus"]);
  const view = MENUS.find((m) => m.id === "view").items;
  assert.deepEqual(view.find((i) => i.id === "theme").submenu.map((i) => i.label), ["跟随系统", "浅色", "深色"]);
  assert.deepEqual(view.find((i) => i.id === "style").submenu.map((i) => [i.label, i.value]),
    [["自动", "auto"], ["云母", "mica"], ["纯净", "pure"], ["Ubuntu", "adwaita"]]);
  const ids = menuItems().map((i) => i.id);
  assert.equal(new Set(ids).size, ids.length);
  // the accelerators the menus show
  const accel = Object.fromEntries(menuItems().filter((i) => i.accel).map((i) => [i.id, i.accel]));
  assert.deepEqual(accel, {
    "new-chat": "Mod+N", undo: "Mod+Z", redo: "Mod+Y", cut: "Mod+X", copy: "Mod+C", paste: "Mod+V", "select-all": "Mod+A",
    find: "Mod+F", "toggle-sidebar": "Mod+B", back: "Alt+Left", forward: "Alt+Right", reload: "Mod+R",
    "zoom-in": "Mod+=", "zoom-out": "Mod+-", "zoom-reset": "Mod+0", fullscreen: "F11" });
});

test("accelerators: Ctrl on Windows and Linux, Cmd on macOS, exact modifiers, shifted and numpad keys", async () => {
  const { commandForKey: cmd } = await load();
  assert.equal(cmd(key({ ctrlKey: true, key: "n", code: "KeyN" })), "new-chat");
  assert.equal(cmd(key({ ctrlKey: true, key: "N", shiftKey: true, code: "KeyN" })), null);
  assert.equal(cmd(key({ ctrlKey: true, altKey: true, key: "n" })), null);
  assert.equal(cmd(key({ metaKey: true, key: "n" })), null);
  assert.equal(cmd(key({ metaKey: true, key: "n" }), { mac: true }), "new-chat");
  assert.equal(cmd(key({ ctrlKey: true, key: "n" }), { mac: true }), null);
  assert.equal(cmd(key({ ctrlKey: true, key: "b" })), "toggle-sidebar");
  assert.equal(cmd(key({ ctrlKey: true, key: "f" })), "find");
  assert.equal(cmd(key({ ctrlKey: true, key: "r" })), "reload");
  assert.equal(cmd(key({ key: "F5" })), "reload");
  assert.equal(cmd(key({ key: "F11" })), "fullscreen");
  assert.equal(cmd(key({ altKey: true, key: "ArrowLeft" })), "back");
  assert.equal(cmd(key({ altKey: true, key: "ArrowRight" })), "forward");
  assert.equal(cmd(key({ key: "ArrowLeft" })), null);
  // zoom: "=" and "+" (shifted, or the numpad), "-" and "_", "0"
  assert.equal(cmd(key({ ctrlKey: true, key: "=", code: "Equal" })), "zoom-in");
  assert.equal(cmd(key({ ctrlKey: true, shiftKey: true, key: "+", code: "Equal" })), "zoom-in");
  assert.equal(cmd(key({ ctrlKey: true, key: "+", code: "NumpadAdd" })), "zoom-in");
  assert.equal(cmd(key({ ctrlKey: true, key: "-", code: "Minus" })), "zoom-out");
  assert.equal(cmd(key({ ctrlKey: true, shiftKey: true, key: "_", code: "Minus" })), "zoom-out");
  assert.equal(cmd(key({ ctrlKey: true, key: "0", code: "Digit0" })), "zoom-reset");
  // another layout's character on the same physical key still counts
  assert.equal(cmd(key({ ctrlKey: true, key: "т", code: "KeyN" })), "new-chat");
  // the webview's own edit keys are never taken
  for (const k of ["c", "v", "x", "z", "y", "a"]) assert.equal(cmd(key({ ctrlKey: true, key: k })), null, k);
  assert.equal(cmd(key({ ctrlKey: true, shiftKey: true, key: "Z" })), null);
});

test("inside the terminal or the remote desktop the keys belong to the page, except F11", async () => {
  const { commandForKey: cmd, KEY_CAPTURE } = await load();
  const inside = { closest: (selector) => (selector === KEY_CAPTURE ? {} : null) };
  for (const k of ["b", "r", "n", "f"]) assert.equal(cmd(key({ ctrlKey: true, key: k, target: inside })), null, k);
  assert.equal(cmd(key({ altKey: true, key: "ArrowLeft", target: inside })), null);
  assert.equal(cmd(key({ key: "F11", target: inside })), "fullscreen");
  assert.match(KEY_CAPTURE, /\.xterm/);
  assert.match(KEY_CAPTURE, /\.desktop-screen/);
});

test("F10 (⌃F2 on macOS) enters the menu bar; history keys stay with a text field; macOS's own accelerators", async () => {
  const { commandForKey: cmd, isMenubarKey, itemAccels, isTextField, menuItems } = await load();
  assert.ok(isMenubarKey(key({ key: "F10" })));
  assert.ok(!isMenubarKey(key({ key: "F10", shiftKey: true })));
  assert.ok(!isMenubarKey(key({ key: "F10" }), { mac: true }));
  assert.ok(isMenubarKey(key({ key: "F2", ctrlKey: true }), { mac: true }));
  assert.ok(!isMenubarKey(key({ key: "F2", ctrlKey: true })));
  // Alt+← / Alt+→ (Option+← / Option+→) move by word in a text field: not taken there
  const field = (tag, extra = {}) => ({ nodeType: 1, tagName: tag, isContentEditable: false, closest: () => null, ...extra });
  for (const target of [field("INPUT", { type: "text" }), field("INPUT", { type: "search" }), field("TEXTAREA"), field("DIV", { isContentEditable: true })]) {
    assert.ok(isTextField(target));
    assert.equal(cmd(key({ altKey: true, key: "ArrowLeft", target })), null);
    assert.equal(cmd(key({ metaKey: true, key: "[", target }), { mac: true }), null);
    assert.equal(cmd(key({ ctrlKey: true, key: "b", target })), "toggle-sidebar");  // the others still work there
  }
  assert.ok(!isTextField(field("INPUT", { type: "checkbox" })) && !isTextField(field("BUTTON")) && !isTextField(null));
  assert.equal(cmd(key({ altKey: true, key: "ArrowLeft", target: field("BUTTON") })), "back");
  // macOS: ⌘[ / ⌘] for history (Option+arrows stay word moves), ⇧⌘Z first for redo
  assert.equal(cmd(key({ altKey: true, key: "ArrowLeft" }), { mac: true }), null);
  assert.equal(cmd(key({ metaKey: true, key: "[" }), { mac: true }), "back");
  assert.equal(cmd(key({ metaKey: true, key: "]" }), { mac: true }), "forward");
  const item = (id) => menuItems().find((i) => i.id === id);
  assert.deepEqual(itemAccels(item("redo"), { mac: true }), ["Mod+Shift+Z", "Mod+Y"]);
  assert.deepEqual(itemAccels(item("redo")), ["Mod+Y", "Mod+Shift+Z"]);
  assert.deepEqual(itemAccels(item("back"), { mac: true }), ["Mod+["]);
});

test("accelerator labels and zoom steps", async () => {
  const { accelLabel, nextZoom, parseAccel } = await load();
  assert.equal(accelLabel("Mod+N"), "Ctrl+N");
  assert.equal(accelLabel("Mod+Shift+Z"), "Ctrl+Shift+Z");
  assert.equal(accelLabel("Alt+Left"), "Alt+←");
  assert.equal(accelLabel("Mod+="), "Ctrl+=");
  assert.equal(accelLabel("F11"), "F11");
  assert.equal(accelLabel("Mod+N", { mac: true }), "⌘N");
  assert.equal(accelLabel("Mod+Shift+Z", { mac: true }), "⇧⌘Z");
  assert.deepEqual(parseAccel("Mod++"), { mod: true, ctrl: false, alt: false, shift: false, key: "+" });
  assert.equal(nextZoom(1, 1), 1.1);
  assert.equal(nextZoom(1, -1), 0.9);
  assert.equal(nextZoom(1.3, 1), 1.5);
  assert.equal(nextZoom(2, 1), 2);
  assert.equal(nextZoom(0.5, -1), 0.5);
  assert.equal(nextZoom(1.75, 0), 1);
});

test("the bridge is the shell's object with a call function, nothing else", async () => {
  const { desktopBridge, WINDOW_ACTIONS } = await load();
  assert.equal(desktopBridge({}), null);
  assert.equal(desktopBridge({ __ANX_DESKTOP__: { platform: "windows" } }), null);
  assert.equal(desktopBridge({ __ANX_DESKTOP__: "yes" }), null);
  const bridge = { platform: "windows", call() {} };
  assert.equal(desktopBridge({ __ANX_DESKTOP__: bridge }), bridge);
  // the Tauri shell accepts exactly the actions the page sends; the GTK launcher (native header bar) only menu_state
  const launcher = fs.readFileSync(path.join(REPO, "packaging/ubuntu/ubuntu_launcher.py"), "utf8");
  const python = launcher.match(/WINDOW_ACTIONS = \(([^)]*)\)/)[1].match(/"([a-z_]+)"/g).map((s) => s.slice(1, -1));
  assert.deepEqual(python, ["menu_state"]);
  for (const action of python) assert.ok(WINDOW_ACTIONS.includes(action), action);
  const rust = fs.readFileSync(path.join(REPO, "desktop/src-tauri/src/window_shell.rs"), "utf8");
  for (const action of WINDOW_ACTIONS) assert.ok(rust.includes(`"${action}" =>`), action);
});

test("each platform draws its own chrome: in-app bar, macOS strip, GTK header bar", async () => {
  const { chromeMode, menuStateCode, decodeMenuState, MENU_THEMES, MENU_STYLES, PAGE_API } = await load();
  assert.equal(chromeMode({ platform: "windows" }), "app");
  assert.equal(chromeMode({ platform: "linux" }), "app");  // the Tauri window on Linux keeps the in-app bar
  assert.equal(chromeMode({ platform: "macos" }), "mac");
  assert.equal(chromeMode({ platform: "linux-gtk" }), "native");
  assert.equal(PAGE_API, "__ANX_RUN__");
  // menu_state: one number for the native menus, decoded the same way by app_menu.rs and the launcher
  assert.equal(menuStateCode({ theme: "dark", style: "adwaita", back: true }), 23);
  for (let code = 0; code <= 47; code += 1) assert.equal(menuStateCode(decodeMenuState(code)), code);
  for (const bad of [-1, 48, 1.5, "x", null]) assert.equal(decodeMenuState(bad), null);
  const ui = fs.readFileSync(path.join(STATIC, "ui/ui.js"), "utf8");
  assert.deepEqual(MENU_THEMES, [...ui.matchAll(/\["(system|light|dark)", "/g)].map((m) => m[1]));
  assert.equal(new Set(MENU_STYLES).size, 4);
  assert.match(ui, /window\.dispatchEvent\(new Event\("anx:appearance"\)\)/);
});

/** JS accelerator ("Mod+Shift+Z", macOS form) -> the Tauri menu's ("CmdOrCtrl+Shift+Z"). */
const tauriAccel = (accel) => accel.split("+").map((part) => (part === "Mod" ? "CmdOrCtrl" : part)).join("+");

test("the macOS menu bar holds the same commands, labels and macOS accelerators (app_menu.rs)", async () => {
  const { menuItems, itemAccels } = await load();
  const rust = fs.readFileSync(path.join(REPO, "desktop/src-tauri/src/app_menu.rs"), "utf8");
  const table = rust.slice(rust.indexOf("pub const MENUS"), rust.indexOf("/// Where a menu command goes."));
  const commands = Object.fromEntries([...table.matchAll(/Cmd\("([^"]+)", "([^"]+)", (?:None|Some\("([^"]+)"\))\)/g)]
    .map((m) => [m[1], { label: m[2], accel: m[3] || null }]));
  const checks = Object.fromEntries([...table.matchAll(/Check\("([^"]+)", "([^"]+)"\)/g)].map((m) => [m[1], m[2]]));
  const natives = Object.fromEntries([...table.matchAll(/Entry::Native\(Native::(\w+), "([^"]+)"\)/g)].map((m) => [m[1], m[2]]));
  const NATIVE = { undo: "Undo", redo: "Redo", cut: "Cut", copy: "Copy", paste: "Paste", "select-all": "SelectAll", about: "About" };
  const seen = new Set();
  for (const item of menuItems()) {
    seen.add(item.id);
    if (NATIVE[item.id]) { assert.equal(natives[NATIVE[item.id]], item.label, item.id); continue; }
    if (item.radio) { assert.equal(checks[item.id], item.label, item.id); continue; }
    assert.ok(commands[item.id], `${item.id} is missing from the macOS menu`);
    assert.equal(commands[item.id].label, item.label, item.id);
    const accel = itemAccels(item, { mac: true })[0];
    assert.equal(commands[item.id].accel, accel ? tauriAccel(accel) : null, item.id);
  }
  for (const id of [...Object.keys(commands), ...Object.keys(checks)]) assert.ok(seen.has(id), `${id} is not a winbar.js command`);
  // macOS's own items around them
  assert.deepEqual(Object.keys(natives), ["About", "Services", "Hide", "HideOthers", "ShowAll", "Undo", "Redo", "Cut", "Copy", "Paste",
    "SelectAll", "Minimize", "Zoom", "BringAllToFront"]);
  assert.deepEqual([...table.matchAll(/^    \("([^"]+)", &\[/gm)].map((m) => m[1]), ["Agent Nexus", "文件", "编辑", "视图", "窗口", "帮助"]);
});

/** JS accelerator -> GTK's ("<Primary>n", "<Alt>Left", "F11"). */
const gtkAccel = (accel) => {
  const parts = accel.split("+");
  const key = parts.at(-1);
  const name = { "=": "equal", "-": "minus", Left: "Left", Right: "Right" }[key] || (key.length === 1 ? key.toLowerCase() : key);
  return parts.slice(0, -1).map((m) => ({ Mod: "<Primary>", Ctrl: "<Primary>", Alt: "<Alt>", Shift: "<Shift>" })[m]).join("") + name;
};

test("the Ubuntu header bar holds the same commands, labels and accelerators (ubuntu_launcher.py)", async () => {
  const { menuItems, MENUS } = await load();
  const launcher = fs.readFileSync(path.join(REPO, "packaging/ubuntu/ubuntu_launcher.py"), "utf8");
  // a top-level tuple: from "NAME = (" to the line that closes it (")" alone, or the line ending in "))")
  const block = (name) => {
    const start = launcher.indexOf(`${name} = (`);
    const end = launcher.slice(start).search(/\)\n(?!\s)/);
    return launcher.slice(start, start + end + 1);
  };
  const rows = (text) => [...text.matchAll(/\("([a-z-]+)", "([^"]+)", (?:None|"([^"]*)")\)/g)].map((m) => ({ id: m[1], label: m[2], accel: m[3] || null }));
  const menu = rows(block("GTK_MENU")), keys = rows(block("GTK_KEYS"));
  const gtk = Object.fromEntries([...menu, ...keys].map((row) => [row.id, row]));
  const pairs = (name) => [...launcher.match(new RegExp(`^${name} = (.*)$`, "m"))[1].matchAll(/\("([a-z]+)", "([^"]+)"\)/g)].map((m) => [m[1], m[2]]);
  const view = MENUS.find((m) => m.id === "view").items;
  assert.deepEqual(pairs("THEMES"), view.find((i) => i.id === "theme").submenu.map((i) => [i.value, i.label]));
  assert.deepEqual(pairs("STYLES"), view.find((i) => i.id === "style").submenu.map((i) => [i.value, i.label]));
  // GNOME's own keys where Windows has none (Alt+F4 there)
  const GNOME = { "close-window": "<Primary>w", quit: "<Primary>q" };
  // every command but the WebView's own edit keys (its context menu has them) is in the menu or on a key
  for (const item of menuItems()) {
    if (item.native || item.radio) continue;
    assert.ok(gtk[item.id], `${item.id} is missing from the GTK header bar`);
    assert.equal(gtk[item.id].label, item.label, item.id);
    assert.equal(gtk[item.id].accel, item.accel ? gtkAccel(item.accel) : GNOME[item.id] || null, item.id);
  }
  const known = new Set([...menuItems().map((i) => i.id), "theme", "style", "shortcuts"]);
  for (const id of Object.keys(gtk)) assert.ok(known.has(id), `${id} is not a winbar.js command`);
  // GNOME's primary menu: sections, 退出 last; no 文件 / 编辑 / 视图 / 帮助 bar
  assert.deepEqual(menu.map((r) => r.id), ["new-chat", "new-terminal", "open-data-dir", "theme", "style", "zoom-out", "zoom-reset",
    "zoom-in", "fullscreen", "check-update", "open-log-dir", "copy-diagnostics", "homepage", "shortcuts", "about", "quit"]);
  assert.ok(!/"文件"|"编辑"/.test(block("GTK_MENU")));
  // WebKitGTK never hands Alt+arrow back to GTK: the page handles back / forward itself under the header bar, and only
  // keys a text field keeps (notInText) are left to it, so the launcher's accelerator never runs as well
  const { NATIVE_PAGE_KEYS } = await load();
  assert.deepEqual(NATIVE_PAGE_KEYS, ["back", "forward"]);
  for (const id of NATIVE_PAGE_KEYS) assert.ok(menuItems().find((i) => i.id === id).notInText, id);
  const winbar = fs.readFileSync(path.join(STATIC, "ui/winbar.js"), "utf8");
  assert.match(winbar, /if \(mode === "native"\) \{\n\s+win\.addEventListener\("keydown", onNativeKey\);/);
  assert.match(winbar, /if \(event\.defaultPrevented \|\| event\.isComposing\) return;\n\s+const command = commandForKey\(event\);\n\s+if \(NATIVE_PAGE_KEYS\.includes\(command\)\) \{ event\.preventDefault\(\); run\(command\); \}/);
  // the zoom steps are the page's
  const { ZOOM_STEPS } = await load();
  assert.deepEqual(launcher.match(/ZOOM_STEPS = \(([^)]*)\)/)[1].split(",").map(Number), ZOOM_STEPS);
});

test("diagnostics carry versions, platform, install mode and the core URL, never a secret", async () => {
  const { diagnosticsText } = await load();
  const text = diagnosticsText({
    bridge: { shell: "tauri", version: "0.8.38", platform: "windows", install: "system" },
    ping: { anx: "0.8.38", platform: "win32", root: "C:\\anx", system_service: true, token: "secret-token-value" },
    update: { current: "0.8.38", available: true, version: "0.8.39", mode: "notify", updater: "tauri", key: "k3y" },
    origin: "http://127.0.0.1:8399", userAgent: "UA/1", style: "mica", theme: "dark", zoom: 1.25, now: new Date(0) });
  assert.ok(!text.includes("C:\\anx"), "no path: it names the OS user");
  for (const needle of ["核心版本：0.8.38", "桌面外壳：tauri 0.8.38", "平台：windows（核心 win32）", "所有用户（系统服务）",
    "核心地址：http://127.0.0.1:8399", "v0.8.39 可用", "缩放 125%", "1970-01-01T00:00:00.000Z"]) assert.ok(text.includes(needle), needle);
  assert.ok(!text.includes("secret-token-value") && !text.includes("k3y"));
  assert.ok(!text.includes("数据目录"));
});

function runAppearance(win) {
  const attrs = {};
  const root = { setAttribute: (k, v) => { attrs[k] = String(v); }, hasAttribute: (k) => k in attrs };
  const store = win.storage || {};
  const context = { window: win, document: { documentElement: root }, navigator: { userAgent: win.ua || "Mozilla/5.0 (Windows NT 10.0)", platform: "" },
    localStorage: { getItem: (k) => (k in store ? store[k] : null) } };
  vm.runInNewContext(fs.readFileSync(path.join(STATIC, "ui/appearance.js"), "utf8"), context);
  return attrs;
}

test("only the shell's bridge marks the page as the desktop app, before first paint", () => {
  assert.equal(runAppearance({})["data-desktop"], undefined);
  assert.equal(runAppearance({ __ANX_DESKTOP__: { platform: "windows" } })["data-desktop"], undefined);
  const win = runAppearance({ __ANX_DESKTOP__: { platform: "windows", controls: true, call() {} } });
  assert.equal(win["data-desktop"], "windows");
  assert.equal(win["data-desktop-controls"], undefined);
  const mac = runAppearance({ __ANX_DESKTOP__: { platform: "macos", controls: false, call() {} } });
  assert.equal(mac["data-desktop-controls"], "none");
  const hidden = runAppearance({ __ANX_DESKTOP__: { platform: "linux", call() {} }, storage: { "anx-sidebar": "hidden" } });
  assert.equal(hidden["data-sidebar"], "hidden");
  assert.equal(runAppearance({ __ANX_DESKTOP__: { platform: "linux-gtk", controls: false, call() {} } })["data-desktop"], "linux-gtk");
  assert.equal(runAppearance({ storage: { "anx-sidebar": "hidden" } })["data-sidebar"], undefined);
});

test("the local console mounts the bar, the styles reserve its height only in the desktop app", () => {
  const app = fs.readFileSync(path.join(STATIC, "local/app.js"), "utf8");
  assert.match(app, /import \{ mountWindowBar \} from "\/ui\/winbar\.js";/);
  assert.match(app, /mountWindowBar\(shell\);/);
  const tokens = fs.readFileSync(path.join(STATIC, "ui/tokens.css"), "utf8");
  assert.match(tokens, /--winbar-h: 0px;/);
  const css = fs.readFileSync(path.join(STATIC, "ui/ui.css"), "utf8");
  assert.match(css, /:root\[data-desktop\] \{\n  --winbar-h: 40px;/);
  assert.match(css, /:root\[data-desktop="linux-gtk"\] \{ --winbar-h: 0px; \}/);
  assert.match(css, /\.winbar, \.winbar-popup, \.winbar-find \{ display: none; \}/);
  assert.match(css, /:root\[data-desktop\] \.sidebar-brand, :root\[data-desktop\] \.topbar > \.brand \{ display: none; \}/);
  assert.match(css, /\.sidebar \{\n  position: fixed; top: var\(--winbar-h\);/);
  // nothing measured against the viewport forgets the bar
  for (const line of css.split("\n")) if (/100d?vh -/.test(line)) assert.match(line, /var\(--winbar-h\)/, line);
  for (const name of ["mica", "pure", "adwaita"]) {
    assert.ok(fs.readFileSync(path.join(STATIC, `ui/style-${name}.css`), "utf8").includes(`:where(:root[data-style="${name}"][data-desktop]) .winbar`), name);
  }
  // the gateway console is never inside the desktop app: no bar there
  assert.ok(!fs.readFileSync(path.join(STATIC, "console/app.js"), "utf8").includes("winbar"));
});

test("the startup page has a drag strip and the window buttons, shown only with the bridge", () => {
  const page = fs.readFileSync(path.join(REPO, "desktop/dist/index.html"), "utf8");
  assert.match(page, /<div id="winbar"><button id="w-min"[^>]*aria-label="最小化"/);
  assert.match(page, /id="w-max"[^>]*aria-label="最大化"/);
  assert.match(page, /id="w-close"[^>]*aria-label="关闭"/);
  assert.match(page, /#winbar\{position:fixed;[^}]*display:none/);
  assert.match(page, /\.desktop #winbar\{display:flex\}/);
  // not under the Ubuntu launcher's GTK header bar
  assert.match(page, /var bridge=window\.__ANX_DESKTOP__;if\(!bridge\|\|typeof bridge\.call!=='function'\|\|bridge\.platform==='linux-gtk'\)return;/);
  assert.match(page, /call\(e\.detail===2\?'toggle_maximize':'start_dragging'\)/);
});
