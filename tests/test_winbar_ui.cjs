"use strict";
// The desktop window bar (docs/ui-spec.md §1.8, docs/design.md §9.9): the menu model and its accelerators, the
// desktop detection (only the shell's bridge turns it on), and static checks on the pages that carry it.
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
  // both shells accept exactly the actions the page sends
  const launcher = fs.readFileSync(path.join(REPO, "packaging/ubuntu/ubuntu_launcher.py"), "utf8");
  const python = launcher.match(/WINDOW_ACTIONS = \(([^)]*)\)/)[1].match(/"([a-z_]+)"/g).map((s) => s.slice(1, -1));
  assert.deepEqual(python, WINDOW_ACTIONS);
  const rust = fs.readFileSync(path.join(REPO, "desktop/src-tauri/src/window_shell.rs"), "utf8");
  for (const action of WINDOW_ACTIONS) assert.ok(rust.includes(`"${action}" =>`), action);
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
  assert.match(page, /var bridge=window\.__ANX_DESKTOP__;if\(!bridge\|\|typeof bridge\.call!=='function'\)return;/);
  assert.match(page, /call\(e\.detail===2\?'toggle_maximize':'start_dragging'\)/);
});
