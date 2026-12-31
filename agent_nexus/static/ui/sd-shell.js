// The server desktop (服务器桌面): a real desktop for a Linux device without a screen, drawn here and answered by the device's
// sysdesk (docs/design.md §4.8). The console's three styles are three desktops: 纯净白 has macOS's menu bar and dock,
// Win11 云母 the taskbar and the Start menu, Ubuntu GNOME's top bar, side dock and overview.
import { bytes, cachedJSON, crossfade, fetchJSON, el, icon, mount, setStyle, setTheme, styleMode, themeMode, STYLES, THEMES, toast } from "/ui/ui.js";
import { connectDesk } from "/ui/sd-desk.js";
import { appIcon, fileIcon, MARKS } from "/ui/sd-icons.js";
import { animate, lookNow, MOTION, windowManager } from "/ui/sd-windows.js";
import { button, closeMenu, form, menu, meter, percent, rate, segmented, setZone, span } from "/ui/sd-kit.js";

/** ``needs``: a program the device must have to list it in the dock from the start; ``dock``: there from the start;
 *  ``words``: what else a search finds it by; ``one``: a second opening goes to the first window. */
export const APPS = [
  { id: "files", name: "文件", file: "sd-files.js", size: [940, 600], dock: true, words: "此电脑 文件夹 上传 下载 finder explorer" },
  { id: "terminal", name: "终端", file: "sd-terminal.js", size: [860, 540], dock: true, words: "shell bash 命令行 ssh" },
  { id: "monitor", name: "系统监视器", file: "sd-monitor.js", size: [960, 640], dock: true, one: true, words: "任务管理器 进程 cpu 内存 网络 gpu 显卡" },
  { id: "services", name: "服务", file: "sd-services.js", size: [960, 620], dock: true, one: true, words: "systemd 进程守护 启动 重启" },
  { id: "docker", name: "Docker", file: "sd-docker.js", size: [1000, 640], dock: true, one: true, words: "容器 镜像 compose podman" },
  { id: "web", name: "网站", file: "sd-web.js", size: [940, 600], dock: true, one: true, words: "nginx 域名 证书 反向代理 https" },
  { id: "store", name: "应用中心", file: "sd-store.js", size: [980, 640], dock: true, one: true, words: "软件 安装 更新 apt 软件包" },
  { id: "editor", name: "文本编辑器", file: "sd-editor.js", size: [900, 620], words: "代码 编辑 notepad vim" },
  { id: "logs", name: "日志", file: "sd-logs.js", size: [980, 620], one: true, words: "journal syslog 错误" },
  { id: "database", name: "数据库", file: "sd-database.js", size: [980, 620], one: true, words: "mysql mariadb postgresql redis sql" },
  { id: "firewall", name: "防火墙与端口", file: "sd-firewall.js", size: [880, 580], one: true, words: "ufw iptables 端口 监听" },
  { id: "tasks", name: "计划任务", file: "sd-tasks.js", size: [900, 580], one: true, words: "cron crontab 定时" },
  { id: "ssh", name: "SSH 登录", file: "sd-ssh.js", size: [860, 580], one: true, words: "公钥 密钥 登录记录" },
  { id: "git", name: "Git", file: "sd-git.js", size: [960, 620], words: "仓库 提交 拉取 代码" },
  { id: "disks", name: "磁盘", file: "sd-disks.js", size: [880, 580], one: true, words: "空间 挂载 分区 占用" },
  { id: "history", name: "操作记录", file: "sd-history.js", size: [880, 580], one: true, words: "审计 命令" },
  { id: "settings", name: "设置", file: "sd-settings.js", size: [880, 620], dock: true, one: true, words: "主机名 时区 dns 交换空间 壁纸 外观 关机 重启" },
  { id: "bin", name: "回收站", file: "sd-files.js", size: [820, 540], one: true, words: "删除 恢复 垃圾" },
].map((app) => ({ ...app, icon: (size) => appIcon(app.id, size) }));
const appById = (id) => APPS.find((app) => app.id === id);

export const WALLPAPERS = [["", "跟随风格"], ["pure", "晨雾"], ["mica", "绽放"], ["adwaita", "水母"], ["dusk", "暮色"], ["forest", "松林"], ["graphite", "石墨"]];

const night = matchMedia("(prefers-color-scheme: dark)");

/** One desktop inside ``root``. ``terminalApi``: the terminal's roads (terminal-config.js). */
export function mountDesktop(root, { device, name = "", base, terminalApi, embedded = null, onName = null }) {
  const desk = connectDesk(device, base);
  const storeKey = `anx.server-desktop.${device}`;
  const saved = (() => { try { return JSON.parse(localStorage.getItem(storeKey)) || {}; } catch { return {}; } })();
  const prefs = { wallpaper: "", dock: null, shortcuts: [], ...saved.prefs };
  let facts = null, gone = false, look = lookNow(), saveTimer = 0, launcher = null, told = false;

  const wall = el("div", { class: "sd-wall", "aria-hidden": "true" });
  const icons = el("div", { class: "sd-shortcuts" });
  const stage = el("div", { class: "sd-stage" });
  const bar = el("header", { class: "sd-bar" }), dock = el("nav", { class: "sd-dock", "aria-label": "应用" });
  const veil = el("div", { class: "sd-veil", hidden: true });
  const frame = el("div", { class: "sd", tabindex: "-1" }, wall, icons, stage, veil, dock, bar);
  mount(root, frame);

  /** The space windows may take: what the bars leave. */
  function area() {
    const w = stage.clientWidth, h = stage.clientHeight, small = w < 700;
    if (look === "mica") return { x: 0, y: 0, w, h: h - 48 };
    if (look === "adwaita") return small ? { x: 0, y: 30, w, h: h - 30 - 58 } : { x: 66, y: 30, w: w - 66, h: h - 30 };
    return { x: 0, y: 28, w, h: h - 28 - (small ? 66 : 0) };
  }
  function dockAt(id) {
    const node = dock.querySelector(`[data-app="${id}"]`) || dock.querySelector(".sd-launch") || dock;
    const a = node.getBoundingClientRect(), b = stage.getBoundingClientRect();
    return { x: a.left - b.left + a.width * .15, y: a.top - b.top + a.height * .15, w: a.width * .7 };
  }
  const wm = windowManager(stage, { area, dockAt, changed: () => { if (!gone) { drawRunning(); keep(); } } });

  // -- opening applications
  /** Open ``id``; ``args`` go to the application (a folder, a file, a unit …). */
  function open(id, args = {}, place = {}) {
    const app = appById(id);
    if (!app) return null;
    shutLauncher();
    const same = app.one && wm.windows.find((win) => win.app.id === id && !win.closing);
    if (same) { wm.focus(same); same.receive?.(args); return same; }
    const win = wm.open({ ...app, size: app.size }, place);
    win.args = args;
    win.body.append(el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
    import(`/ui/${app.file}`).then((module) => {
      if (win.closing) return;
      mount(win.body);
      module.open(win, args, shell);
    }).catch((error) => mount(win.body, el("div", { class: "sd-blank" }, icon("circle-alert", { size: 34 }), el("b", {}, "打不开这个应用"), el("p", {}, error.message))));
    return win;
  }

  const shell = {
    desk, open, wm, prefs, terminalApi, device, appIcon,
    get facts() { return facts || { programs: [], cores: 1, user: "", home: "~", admin: "none" }; },
    has: (program) => !facts || facts.programs.includes(program),
    refreshFacts: loadFacts,
    setPrefs(change) { Object.assign(prefs, change); drawWall(); drawShortcuts(); drawDock(); keep(); },
    /** A file opens by what it is. */
    openFile(path, { root = false } = {}) { open("editor", { path, root }); },
    addShortcut(entry) { if (!prefs.shortcuts.some((s) => s.path === entry.path)) this.setPrefs({ shortcuts: [...prefs.shortcuts, { path: entry.path, dir: !!entry.dir }].slice(-60) }); },
    onLook(fn) { lookers.add(fn); return () => lookers.delete(fn); },
  };
  const lookers = new Set();

  function keep() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      const windows = wm.windows.map((win) => ({ app: win.app.id, args: win.state?.() || win.args || {}, rect: win.free && win.snapped ? win.free : { x: win.x, y: win.y, w: win.w, h: win.h }, snapped: win.forced ? "" : win.snapped, hidden: win.hidden, top: Number(win.el.style.zIndex) || 0 }));
      try { localStorage.setItem(storeKey, JSON.stringify({ prefs, windows })); } catch { /* private mode or full */ }
    }, 300);
  }

  // -- the dock / the taskbar
  const inDock = () => prefs.dock || APPS.filter((app) => app.dock && (app.id !== "docker" || shell.has("docker") || shell.has("podman")) && (app.id !== "web" || shell.has("nginx"))).map((app) => app.id);
  function dockItem(app) {
    const list = () => wm.windows.filter((win) => win.app.id === app.id);
    const node = el("button", { type: "button", class: "sd-item", "data-app": app.id, "aria-label": app.name, onclick: () => {
      const mine = list();
      shutLauncher();
      if (mine.length) wm.toggle(mine);
      else { bounce(node); open(app.id); }
    }, oncontextmenu: (event) => {
      event.preventDefault();
      const mine = list(), pinned = inDock().includes(app.id);
      menu(event.clientX, node.getBoundingClientRect().top - 6, [
        ...mine.map((win) => ({ label: win.name, checked: win === wm.active, run: () => wm.focus(win) })), "-",
        app.one && mine.length ? null : { label: mine.length ? "新窗口" : "打开", icon: "plus", run: () => open(app.id) },
        app.id === "bin" ? null : { label: pinned ? "从这里移除" : "固定在这里", icon: pinned ? "x" : "map-pin", run: () => shell.setPrefs({ dock: pinned ? inDock().filter((x) => x !== app.id) : [...inDock(), app.id] }) },
        mine.length ? "-" : null, mine.length ? { label: mine.length > 1 ? "关闭所有窗口" : "关闭窗口", icon: "x", run: () => mine.forEach((win) => wm.close(win)) } : null], { above: look !== "adwaita" });
    } }, app.icon(look === "mica" ? 26 : look === "adwaita" ? 44 : 46), el("i", { class: "sd-running" }), el("span", { class: "sd-label" }, app.name));
    return node;
  }
  function bounce(node) {
    const target = node.querySelector(".sd-icon");
    if (look === "pure") animate(target, [{ translate: "0 0" }, { translate: "0 -18px", easing: "cubic-bezier(.4,0,.8,.6)" }, { translate: "0 0" }], [420, "cubic-bezier(.2,.6,.4,1)"]);
    else if (look === "mica") animate(target, [{ scale: 1 }, { scale: .78 }, { scale: 1.06 }, { scale: 1 }], [320, "cubic-bezier(0,0,0,1)"]);
    else animate(target, [{ scale: 1, opacity: 1 }, { scale: 1.6, opacity: 0 }], [260, "ease-out"]).then(() => animate(target, [{ opacity: 0 }, { opacity: 1 }], [120, "ease-out"]));
  }
  function drawDock() {
    const apps = inDock().map(appById).filter(Boolean);
    const running = APPS.filter((app) => !apps.includes(app) && app.id !== "bin" && wm.windows.some((win) => win.app.id === app.id));
    const launch = el("button", { type: "button", class: "sd-item sd-launch", "aria-label": look === "mica" ? "开始" : "所有应用", onclick: (event) => { event.stopPropagation(); launcher ? shutLauncher() : openLauncher("apps"); }, html: look === "mica" ? MARKS.mica : MARKS.grid });
    launch.append(el("span", { class: "sd-label" }, look === "mica" ? "开始" : "所有应用"));
    const list = el("div", { class: "sd-items" }, look === "adwaita" ? null : launch, apps.map(dockItem), running.length ? el("hr") : null, running.map(dockItem),
      look === "mica" ? null : el("hr"), look === "mica" ? null : dockItem(appById("bin")), look === "adwaita" ? launch : null);
    mount(dock, list, look === "mica" ? tray() : null);
    drawRunning(true);
  }
  let drawnFor = "";
  function drawRunning(only = false) {
    const key = [...new Set(wm.windows.map((win) => win.app.id))].sort().join();
    if (!only && key !== drawnFor) { drawnFor = key; drawDock(); return; }
    drawnFor = key;
    for (const node of dock.querySelectorAll("[data-app]")) {
      const mine = wm.windows.filter((win) => win.app.id === node.dataset.app);
      node.dataset.windows = String(Math.min(3, mine.length));
      node.classList.toggle("on", !!wm.active && mine.includes(wm.active));
    }
    drawMenus();
    frame.classList.toggle("covered", wm.windows.some((win) => !win.hidden && win.snapped === "max"));
  }
  // macOS: icons grow under the pointer
  dock.addEventListener("pointermove", (event) => {
    if (look !== "pure" || event.pointerType === "touch") return;
    for (const node of dock.querySelectorAll(".sd-item")) {
      const box = node.getBoundingClientRect(), far = Math.abs(event.clientX - (box.left + box.width / 2));
      node.style.setProperty("--grow", String(1 + .42 * Math.max(0, Math.cos(Math.min(1, far / 130) * Math.PI / 2))));
    }
  });
  dock.addEventListener("pointerleave", () => { for (const node of dock.querySelectorAll(".sd-item")) node.style.removeProperty("--grow"); });

  // -- the bar: menus at the left, the machine's state at the right
  const clock = el("time", {}), clockDay = el("time", { class: "day" });
  const load = { cpu: el("b", {}, "–"), memory: el("b", {}, "–"), line: el("span", { class: "sd-load", title: "处理器与内存" }) };
  mount(load.line, icon("cpu", { size: 13 }), load.cpu, icon("activity", { size: 13 }), load.memory);
  const link = el("span", { class: "sd-link-state" });
  const busy = el("button", { type: "button", class: "sd-tray busy", hidden: true, "aria-label": "传输与任务", onclick: (event) => showTransfers(event.currentTarget) }, el("span", { class: "spinner" }), el("span", {}));
  function tick() {
    const now = new Date();
    const zone = facts?.timezone ? { timeZone: facts.timezone } : {};
    clock.textContent = now.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", ...zone });
    clockDay.textContent = now.toLocaleDateString("zh-CN", look === "mica" ? { year: "numeric", month: "numeric", day: "numeric", ...zone } : { month: "long", day: "numeric", weekday: "short", ...zone });
  }
  function tray() {
    return el("div", { class: "sd-status" }, busy, el("button", { type: "button", class: "sd-tray", "aria-label": "系统状态", onclick: (event) => { event.stopPropagation(); quick ? shutQuick() : openQuick(event.currentTarget); } }, load.line, link,
      look === "adwaita" ? icon("power", { size: 14 }) : null, look === "mica" ? null : look === "pure" ? icon("sliders-horizontal", { size: 14 }) : null),
    look === "adwaita" ? null : el("button", { type: "button", class: "sd-tray clock", "aria-label": "日期与时间", onclick: () => open("settings", { page: "time" }) }, look === "mica" ? [clock, clockDay] : [clockDay, clock]),
    look === "mica" ? el("button", { type: "button", class: "sd-showdesk", "aria-label": "显示桌面", title: "显示桌面", onclick: () => (wm.windows.some((w) => !w.hidden) ? wm.hideAll() : wm.windows.forEach((w) => wm.show(w))) }) : null);
  }
  function drawBar() {
    bar.hidden = look === "mica";
    if (look === "pure") {
      mount(bar, el("div", { class: "sd-menus" }), tray());
      drawMenus();
    } else if (look === "adwaita") {
      mount(bar, el("button", { type: "button", class: "sd-activities", "aria-label": "活动", title: "活动", onclick: (event) => { event.stopPropagation(); launcher ? shutLauncher() : openLauncher("windows"); } }, el("i"), el("i", { class: "dim" })),
        el("button", { type: "button", class: "sd-tray clock", onclick: () => open("settings", { page: "time" }) }, clockDay, clock), tray());
    } else mount(bar);
  }
  function drawMenus() {
    const box = bar.querySelector(".sd-menus");
    if (!box || look !== "pure") return;
    const active = wm.active, under = (items) => (event) => { const r = event.currentTarget.getBoundingClientRect(); menu(r.left, r.bottom + 2, items()); };
    mount(box, el("button", { type: "button", class: "mark", "aria-label": "系统菜单", html: MARKS.pure, onclick: under(systemMenu) }),
      el("button", { type: "button", class: "name", onclick: under(() => [active ? { label: `关闭${active.app.name}`, icon: "x", run: () => wm.close(active) } : null, { label: "新建文件窗口", icon: "folder", run: () => open("files") }]) }, active?.app.name || "桌面"),
      el("button", { type: "button", onclick: under(windowMenu) }, "窗口"), el("button", { type: "button", onclick: under(goMenu) }, "前往"));
  }
  const systemMenu = () => [{ label: "关于这台服务器", icon: "info", run: () => open("settings", { page: "about" }) }, "-", { label: "系统设置…", icon: "settings", run: () => open("settings") }, { label: "应用中心…", icon: "package", run: () => open("store") },
    { label: "操作记录…", icon: "history", run: () => open("history") }, "-", desk.hasSudo ? { label: "忘记管理员密码", icon: "lock", run: () => { desk.forgetSudo(); toast("已忘记，下次需要时再输入"); } } : null, "-",
    { label: "重新启动…", icon: "rotate-cw", run: () => power("reboot") }, { label: "关机…", icon: "power", danger: true, run: () => power("off") }];
  const windowMenu = () => { const win = wm.active; return [{ label: "最小化", disabled: !win, run: () => wm.hide(win) }, { label: "缩放", disabled: !win, run: () => win.toggleMax() }, "-",
    { label: "放到左半边", disabled: !win, run: () => wm.snap(win, "left") }, { label: "放到右半边", disabled: !win, run: () => wm.snap(win, "right") }, "-", { label: "显示桌面", disabled: !wm.windows.length, run: () => wm.hideAll() }, "-",
    ...wm.windows.map((w) => ({ label: w.name, checked: w === win, run: () => wm.focus(w) }))]; };
  const goMenu = () => [["主目录", "~", "house"], ["根目录", "/", "hard-drive"], ["配置", "/etc", "settings"], ["日志", "/var/log", "file-text"], ["网站", "/var/www", "globe"]].map(([label, path, glyph]) => ({ label, icon: glyph, hint: path, run: () => open("files", { path }) }));

  async function power(action) {
    const words = action === "reboot" ? ["重新启动这台服务器？", "上面运行的服务会中断，直到它重新启动完成。这个桌面会自动重新连接。", "重新启动"] : ["关闭这台服务器？", "关机后无法从这里再把它打开，需要在云服务商的控制台或机器旁边开机。", "关机"];
    const host = wm.active && !wm.active.hidden ? wm.active : open("settings");
    const { confirm, attempt } = await import("/ui/sd-kit.js");
    if (await confirm(host, { title: words[0], text: words[1], ok: words[2], danger: true, command: `systemctl ${action === "reboot" ? "reboot" : "poweroff"}` })) {
      await attempt(() => desk.call("sys.power", { action }), action === "reboot" ? "正在重新启动，完成后自动连接" : "正在关机");
    }
  }
  shell.power = power;

  // -- quick settings
  let quick = null;
  function shutQuick() { const node = quick; quick = null; if (node) { node.stop(); animate(node, [{ opacity: 1 }, { opacity: 0, transform: look === "mica" ? "translateY(12px)" : "translateY(-6px)" }], [120, "ease-in"], { fill: "forwards" }).then(() => node.remove()); } }
  function openQuick() {
    closeMenu();
    const cpu = meter(0), memory = meter(0), cpuText = el("b", {}), memoryText = el("b", {}), flow = el("span", {}), up = el("span", {});
    const spaces = el("div", { class: "sd-quick-disks" });
    const node = el("div", { class: "sd-quick", onpointerdown: (event) => event.stopPropagation() },
      el("div", { class: "sd-quick-head" }, el("b", {}, facts?.hostname || name), el("span", {}, facts?.os || ""), el("button", { type: "button", class: "btn btn-ghost btn-icon btn-sm", title: "设置", "aria-label": "设置", onclick: () => { shutQuick(); open("settings"); } }, icon("settings", { size: 16 })),
        el("button", { type: "button", class: "btn btn-ghost btn-icon btn-sm", title: "电源", "aria-label": "电源", onclick: (event) => { const r = event.currentTarget.getBoundingClientRect(); shutQuick(); menu(r.left, r.bottom, systemMenu().slice(-2)); } }, icon("power", { size: 16 }))),
      el("div", { class: "sd-quick-row", onclick: () => { shutQuick(); open("monitor"); } }, icon("cpu", { size: 16 }), el("span", {}, "处理器"), cpu, cpuText), el("div", { class: "sd-quick-row", onclick: () => { shutQuick(); open("monitor"); } }, icon("activity", { size: 16 }), el("span", {}, "内存"), memory, memoryText), spaces,
      el("div", { class: "sd-quick-facts" }, flow, up, el("span", {}, desk.route || "")),
      el("div", { class: "sd-quick-look" }, el("label", {}, "风格"), segmented(STYLES.slice(1).map(([v, label]) => [v, label.replace(/（.*/, "").replace("Win11 ", "")]), look, (v) => crossfade(() => setStyle(v))), el("label", {}, "明暗"), segmented(THEMES, themeMode(), (v) => crossfade(() => setTheme(v)))));
    node.stop = desk.stats((samples) => {
      const now = samples.at(-1), raw = now.raw;
      cpu.set(now.cpu); cpuText.textContent = percent(now.cpu);
      memory.set(now.memory); memoryText.textContent = percent(now.memory);
      flow.textContent = `↓ ${rate(now.net[0])}　↑ ${rate(now.net[1])}`;
      up.textContent = `已运行 ${span(raw.uptime)}`;
      mount(spaces, raw.space.slice(0, 3).map((disk) => el("div", { class: "sd-quick-row", onclick: () => { shutQuick(); open("disks"); } }, icon("hard-drive", { size: 16 }), el("span", { class: "truncate" }, disk.path), meter(100 * disk.used / (disk.used + disk.free)), el("b", {}, bytes(disk.free)))));
    }, 2000);
    quick = node;
    frame.append(node);
    animate(node, [{ opacity: 0, transform: look === "mica" ? "translateY(24px)" : look === "pure" ? "scale(.96)" : "translateY(-10px) scale(.98)" }, { opacity: 1, transform: "none" }], MOTION[look].open);
  }

  function showTransfers(at) {
    const r = at.getBoundingClientRect(), list = el("div", { class: "sd-transfers" });
    const draw = () => mount(list, el("h4", {}, "文件传输"), desk.transfers.length ? desk.transfers.slice(0, 12).map((t) => el("div", {}, fileIcon({ name: t.name }, 22), el("span", {}, el("b", { class: "truncate" }, t.name), el("small", { class: t.state === "failed" ? "error-text" : "" }, t.state === "failed" ? t.error : t.state === "done" ? `${t.down ? "已下载" : "已上传"} · ${bytes(t.size)}` : `${bytes(t.moved)} / ${bytes(t.size)}`)), t.state === "running" ? meter(t.size ? 100 * t.moved / t.size : 0) : icon(t.state === "done" ? "circle-check" : "circle-alert", { size: 16 }))) : el("p", {}, "没有传输"));
    draw();
    const stop = desk.onTransfers(draw);
    menu(r.left, look === "mica" ? r.top - 8 : r.bottom + 4, [list], { cls: "transfers", above: look === "mica" });
    list.addEventListener("pointerdown", (event) => event.stopPropagation());
    const watch = setInterval(() => { if (!list.isConnected) { stop(); clearInterval(watch); } }, 1000);
  }

  // -- the launcher: Launchpad, the Start menu, the overview
  function matches(text) {
    const q = text.trim().toLowerCase();
    if (!q) return APPS;
    const score = (app) => (app.name.toLowerCase().startsWith(q) || app.id.startsWith(q) ? 0 : app.name.toLowerCase().includes(q) ? 1 : (app.words || "").toLowerCase().includes(q) ? 2 : 9);
    return APPS.filter((app) => score(app) < 9).sort((a, b) => score(a) - score(b));
  }
  function openLauncher(mode) {
    closeMenu(); shutQuick();
    launcher = mode;
    const grid = el("div", { class: "sd-grid" }), found = el("div", { class: "sd-found" });
    let picked = 0, list = APPS, timer = 0;
    const input = el("input", { type: "search", class: "sd-launch-search", placeholder: look === "mica" ? "搜索应用、文件和命令" : "搜索", "aria-label": "搜索", spellcheck: "false", autocomplete: "off", oninput: () => { picked = 0; draw(); lookForFiles(); }, onkeydown: (event) => {
      if (event.key === "Enter") { const app = list[picked]; if (app) open(app.id); else if (input.value.trim()) open("terminal", { run: input.value.trim() }); }
      else if (event.key === "ArrowRight" && input.value || event.key === "ArrowDown") { event.preventDefault(); picked = Math.min(list.length - 1, picked + 1); draw(); }
      else if (event.key === "ArrowUp") { event.preventDefault(); picked = Math.max(0, picked - 1); draw(); }
      else if (event.key === "Escape") shutLauncher();
    } });
    const pinned = () => (look === "mica" && !input.value ? el("h4", {}, "已固定") : null);
    function draw() {
      list = matches(input.value);
      veil.classList.toggle("searching", !!input.value);
      mount(grid, list.map((app, i) => el("button", { type: "button", class: `sd-app ${input.value && i === picked ? "picked" : ""}`, onclick: (event) => { event.stopPropagation(); open(app.id); }, oncontextmenu: (event) => { event.preventDefault(); const on = inDock().includes(app.id); menu(event.clientX, event.clientY, [{ label: "打开", run: () => open(app.id) }, app.id === "bin" ? null : { label: on ? "从程序坞移除" : "固定到程序坞", run: () => shell.setPrefs({ dock: on ? inDock().filter((x) => x !== app.id) : [...inDock(), app.id] }) }]); } },
        app.icon(look === "mica" ? 34 : look === "adwaita" ? 72 : 76), el("span", {}, app.name))));
    }
    function lookForFiles() {
      clearTimeout(timer);
      const query = input.value.trim();
      mount(found);
      if (query.length < 2) return;
      timer = setTimeout(async () => {
        const answer = await desk.call("fs.search", { path: "~", query }, { quiet: true }).catch(() => null);
        if (!answer?.entries.length || input.value.trim() !== query || !launcher) return;
        mount(found, el("h4", {}, "文件"), answer.entries.slice(0, 6).map((entry) => el("button", { type: "button", onclick: () => (entry.dir ? open("files", { path: entry.path }) : shell.openFile(entry.path)) }, fileIcon({ name: entry.path.split("/").pop(), dir: entry.dir }, 22), el("span", {}, entry.path.split("/").pop()), el("small", {}, entry.path))));
      }, 300);
    }
    draw();
    const foot = look === "mica" ? el("footer", {}, el("span", { class: "sd-user" }, icon("user", { size: 16 }), facts?.user || "", el("small", {}, facts?.hostname || "")), el("button", { type: "button", class: "btn btn-ghost btn-icon", title: "电源", "aria-label": "电源", onclick: (event) => { event.stopPropagation(); const r = event.currentTarget.getBoundingClientRect(); menu(r.left, r.top - 4, systemMenu().slice(-2), { above: true }); } }, icon("power", { size: 17 }))) : null;
    const panel = el("div", { class: "sd-launcher", onpointerdown: (event) => { if (event.target.closest("button, input, .sd-win")) event.stopPropagation(); } }, input, el("div", { class: "sd-launch-body" }, pinned(), grid, found), foot);
    if (look === "mica") panel.addEventListener("pointerdown", (event) => event.stopPropagation());
    mount(veil, panel);
    veil.hidden = false;
    veil.className = `sd-veil ${mode}`;
    frame.classList.add("launching");
    frame.classList.toggle("windows", mode === "windows");
    if (mode === "windows" && look === "adwaita") spread(true);
    const motion = MOTION[look].open;
    animate(veil, [{ opacity: 0 }, { opacity: 1 }], [180, "ease-out"]);
    if (look === "mica") animate(panel, [{ transform: "translateY(60px)", opacity: .3 }, { transform: "none", opacity: 1 }], [260, "cubic-bezier(0,0,0,1)"]);
    else animate(grid, [{ transform: look === "pure" ? "scale(1.18)" : "scale(.86) translateY(30px)", opacity: 0 }, { transform: "none", opacity: 1 }], [look === "pure" ? 320 : 260, motion[1]]);
    input.focus({ preventScroll: true });
  }
  function shutLauncher() {
    if (!launcher) return;
    if (launcher === "windows") spread(false);
    launcher = null;
    frame.classList.remove("launching");
    const panel = veil.firstElementChild;
    if (look === "mica" && panel) animate(panel, [{ transform: "none" }, { transform: "translateY(40px)", opacity: 0 }], [130, "ease-in"], { fill: "forwards" });
    animate(veil, [{ opacity: 1 }, { opacity: 0 }], [150, "ease-in"]).then(() => { if (!launcher) { veil.hidden = true; mount(veil); } });
  }
  veil.addEventListener("pointerdown", () => shutLauncher());

  /** GNOME's overview: every open window shrinks to where all can be seen; a click goes to one. */
  function spread(on) {
    const list = wm.windows.filter((win) => !win.hidden), field = area();
    const columns = Math.ceil(Math.sqrt(list.length)), lines = Math.ceil(list.length / Math.max(1, columns));
    const room = { x: field.x + 30, y: field.y + 78, w: field.w - 60, h: (field.h - 100) * .56 };
    list.forEach((win, i) => {
      const cell = { w: room.w / columns, h: room.h / lines }, scale = Math.min(.9, (cell.w - 26) / win.w, (cell.h - 26) / win.h);
      const x = room.x + (i % columns + .5) * cell.w - win.w / 2, y = room.y + (Math.floor(i / columns) + .5) * cell.h - win.h / 2;
      win.el.style.transition = "transform 260ms cubic-bezier(.16,1,.3,1)";
      win.el.style.transform = on ? `translate(${x - win.x}px, ${y - win.y}px) scale(${scale})` : "";
      win.el.classList.toggle("spread", on);
      if (on) { win.pick = (event) => { event.stopPropagation(); event.preventDefault(); shutLauncher(); wm.focus(win); }; win.el.addEventListener("pointerdown", win.pick, { capture: true }); }
      else { win.el.removeEventListener("pointerdown", win.pick, { capture: true }); setTimeout(() => { win.el.style.transition = ""; }, 280); }
    });
    stage.classList.toggle("spread", on);
  }

  // -- the desktop itself
  function drawShortcuts() {
    const fixed = look === "mica" ? [{ app: "files", name: "此电脑" }, { app: "bin", name: "回收站" }] : [];
    const item = (glyph, label, act, extra = null) => el("button", { type: "button", class: "sd-shortcut", ondblclick: act, onkeydown: (event) => { if (event.key === "Enter") act(); }, onclick: (event) => { if (event.pointerType === "touch") act(); }, oncontextmenu: (event) => { event.preventDefault(); event.stopPropagation(); menu(event.clientX, event.clientY, [{ label: "打开", run: act }, ...(extra || [])]); } }, glyph, el("span", {}, label));
    mount(icons, fixed.map((f) => item(appIcon(f.app, 42), f.name, () => open(f.app))),
      prefs.shortcuts.map((s) => { const title = s.path.split("/").pop() || "/"; return item(fileIcon({ name: title, dir: s.dir, link: true }, 46), title, () => (s.dir ? open("files", { path: s.path }) : shell.openFile(s.path)),
        [{ label: "从桌面移除", icon: "x", run: () => shell.setPrefs({ shortcuts: prefs.shortcuts.filter((other) => other.path !== s.path) }) }]); }));
  }
  function drawWall() {
    const own = prefs.wallpaper === "own" ? (() => { try { return localStorage.getItem(`${storeKey}.wall`); } catch { return ""; } })() : "";
    wall.dataset.wall = own ? "own" : prefs.wallpaper || look;
    wall.style.backgroundImage = own ? `url("${own}")` : "";
  }
  shell.wallKey = `${storeKey}.wall`;
  wall.addEventListener("contextmenu", desktopMenu);
  icons.addEventListener("contextmenu", desktopMenu);
  stage.addEventListener("contextmenu", (event) => { if (event.target === stage) desktopMenu(event); });
  function desktopMenu(event) {
    event.preventDefault();
    menu(event.clientX, event.clientY, [{ label: "打开终端", icon: "terminal", run: () => open("terminal") }, { label: "打开文件", icon: "folder", run: () => open("files") }, "-", { label: "更换壁纸…", icon: "image", run: () => open("settings", { page: "look" }) }, { label: "设置", icon: "settings", run: () => open("settings") }]);
  }
  stage.addEventListener("pointerdown", (event) => { if (event.target === stage) shutQuick(); });
  frame.addEventListener("pointerdown", (event) => { if (quick && !quick.contains(event.target) && !event.target.closest(".sd-tray")) shutQuick(); }, true);
  // files dropped on the desktop go to the home folder; without this the browser would open them
  frame.addEventListener("dragover", (event) => { if (event.dataTransfer?.types.includes("Files")) event.preventDefault(); });
  frame.addEventListener("drop", (event) => {
    if (!event.dataTransfer?.files.length || event.defaultPrevented) return;
    event.preventDefault();
    for (const file of event.dataTransfer.files) desk.upload(file, facts?.home || "").then(() => toast(`${file.name} 已上传到主目录`), (error) => toast(error.message, { type: "bad" }));
  });
  frame.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key === "`") { event.preventDefault(); wm.cycle(); }
    else if (event.key === "Escape") { if (launcher) shutLauncher(); else shutQuick(); }
  });

  // -- the administrator's password
  desk.askPassword = ({ user, wrong }) => new Promise((resolve) => {
    const host = wm.active && !wm.active.hidden ? wm.active : open("settings");
    form(host, { title: "需要管理员密码", text: `这一步要用 sudo 执行。密码只留在这个窗口里，15 分钟不用就忘记。`, ok: "继续",
      fields: [{ name: "password", label: wrong ? "密码不正确，请重新输入" : `${user} 的密码`, type: "password", required: true }] }).then((values) => resolve(values ? values.password : null));
  });

  // -- the connection
  const banner = el("div", { class: "sd-lost", role: "status", hidden: true }, el("span", { class: "spinner" }), "连接已断开，正在重新连接…");
  frame.append(banner);
  let lostTimer = 0;
  desk.onState((state) => {
    clearTimeout(lostTimer);
    if (state === "lost") lostTimer = setTimeout(() => { banner.hidden = false; }, 1500);
    else { banner.hidden = true; for (const win of wm.windows) win.told("shown"); if (!facts) loadFacts(); }
    mount(link, icon(state === "live" ? "wifi" : "wifi-off", { size: 14 }));
    link.title = state === "live" ? desk.route || "已连接" : "连接已断开";
  });
  mount(link, icon("wifi", { size: 14 }));
  desk.onTransfers((list) => { const running = list.filter((t) => t.state === "running"); busy.hidden = !list.length; busy.querySelector(".spinner").hidden = !running.length; busy.lastElementChild.textContent = running.length ? `${running.length} 个传输` : "传输"; });

  async function loadFacts() {
    try {
      facts = await desk.call("sys.hello", {}, { quiet: true });
      if (!told) { told = true; desk.call("job.list", {}, { quiet: true }).then(({ jobs }) => { const job = jobs.find((j) => j.state === "running"); if (job) toast(`还在进行：${job.title}`, { type: "info", action: { label: "查看", onClick: () => open("history") }, timeout: 9000 }); }).catch(() => {}); }
      setZone(facts.timezone);
      onName?.(facts);
      drawDock(); tick();
      link.title = desk.route || "已连接";
      for (const win of wm.windows) win.facts?.();
    } catch (error) {
      if (error.code === "offline" || gone) { if (!gone) setTimeout(loadFacts, 3000); return; }
      mount(veil, el("div", { class: "sd-refused" }, icon("circle-alert", { size: 40 }), el("b", {}, "打不开这台设备的桌面"), el("p", {}, error.message), button("重试", "refresh-cw", () => { veil.hidden = true; loadFacts(); })));
      veil.hidden = false;
    }
  }

  function redraw() {
    look = lookNow();
    frame.dataset.look = look;
    frame.toggleAttribute("data-dark", document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : night.matches);
    shutQuick(); closeMenu();
    if (launcher) shutLauncher();
    drawBar(); drawDock(); drawWall(); drawShortcuts(); tick();
    wm.refit();
    for (const fn of lookers) fn(look);
  }
  const styleWatch = new MutationObserver(redraw);
  styleWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-style", "data-theme"] });
  night.addEventListener("change", redraw);
  const sizeWatch = new ResizeObserver(() => wm.refit());
  sizeWatch.observe(stage);
  redraw();
  const ticking = setInterval(tick, 5000);
  const stopStats = desk.stats((samples) => { const now = samples.at(-1); load.cpu.textContent = percent(now.cpu); load.memory.textContent = percent(now.memory); }, 5000);
  loadFacts();
  for (const w of [...(saved.windows || [])].sort((a, b) => a.top - b.top).slice(0, 12)) open(w.app, w.args || {}, { rect: w.rect, snapped: w.snapped, hidden: w.hidden, animateIn: false });
  animate(frame, [{ opacity: 0 }, { opacity: 1 }], [260, "ease-out"]);

  return {
    el: frame, shell,
    focus() { frame.focus({ preventScroll: true }); },
    refit: () => wm.refit(),
    dispose() {
      if (gone) return;
      keep();
      gone = true;
      clearInterval(ticking); stopStats(); styleWatch.disconnect(); night.removeEventListener("change", redraw); sizeWatch.disconnect(); closeMenu();
      for (const win of [...wm.windows]) win.dispose();
      desk.close();
    },
  };
}

/** The server desktop as a tab of a remote window (tab-window.js). ``apiFor(device)``: terminal-config.js. */
export function serverKind({ apiFor, onReady = null }) {
  const listed = (device) => { const { devices } = apiFor(device); return typeof devices === "function" ? devices(device) : devices; };
  const kind = (spec, tab, win) => {
    const root = el("div", { class: "sd-view" }), api = apiFor(spec.device);
    if (!document.querySelector('link[href="/ui/sd.css"]')) document.head.append(el("link", { rel: "stylesheet", href: "/ui/sd.css" }));
    const catalog = listed(spec.device);
    const rename = (list) => { const device = list?.devices?.find((d) => d.device_id === spec.device); if (device) win.update(tab, { name: device.display_name, os: device.os_family || "" }); };
    rename(cachedJSON(catalog));
    fetchJSON(catalog, { quiet: true }).then(rename).catch(() => {});
    win.update(tab, { detail: "服务器桌面" });
    const desktop = mountDesktop(root, { device: spec.device, name: tab.name, base: api.socketBase, terminalApi: api, onName: (facts) => { win.update(tab, { state: "online", ...(tab.name === spec.device ? { name: facts.hostname } : {}) }); onReady?.(spec.device, "server", spec.gateway); } });
    return {
      el: root, right: null,
      show() { root.hidden = false; desktop.refit(); }, hide() { root.hidden = true; }, focus: () => desktop.focus(),
      release() { desktop.dispose(); root.remove(); return true; },
      describe: () => ({ kind: "server", device: spec.device, gateway: spec.gateway || "", name: tab.name, os: tab.os }),
      dispose: () => desktop.dispose(),
    };
  };
  /** The + menu's part: this device's server desktop, when it has one and no tab here shows it. */
  kind.menu = ({ device, gateway, name, os }, win) => {
    const known = cachedJSON(listed(device))?.devices?.find((d) => d.device_id === device);
    if (!known?.server_desktop || win.hasView("server", device, gateway)) return [];
    return [{ label: "服务器桌面", icon: "server", run: () => win.open({ kind: "server", device, gateway, name, os }) }];
  };
  return kind;
}
