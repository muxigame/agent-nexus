// 应用中心: what servers usually need, from the system's own package source; updates; everything installed.
import { attempt, blank, button, bytes, confirm, el, follow, form, icon, mount, search, sidebar, table, toast, trouble } from "/ui/sd-kit.js";
import { appIcon } from "/ui/sd-icons.js";

/** [packages (the first one says whether it is there), name, what it is, icon, colours, application to open, group] */
const SHELF = [
  [["nginx"], "Nginx", "网站服务器和反向代理", "web", "", "web", "网站"], [["certbot", "python3-certbot-nginx"], "Certbot", "免费 HTTPS 证书，自动续期", "ssh", "", "web", "网站"], [["php-fpm", "php-mysql", "php-curl", "php-gd", "php-mbstring", "php-xml", "php-zip"], "PHP", "PHP-FPM 和常用扩展", "editor", "", "", "网站"], [["apache2"], "Apache", "老牌网站服务器", "web", "", "", "网站"],
  [["mysql-server"], "MySQL", "最常见的关系数据库（Ubuntu）", "database", "", "database", "数据库"], [["mariadb-server"], "MariaDB", "与 MySQL 兼容（Debian 推荐）", "database", "", "database", "数据库"], [["postgresql"], "PostgreSQL", "功能最全的关系数据库", "database", "", "database", "数据库"], [["redis-server"], "Redis", "内存缓存和队列", "database", "", "database", "数据库"],
  [["docker.io", "docker-compose-v2"], "Docker", "容器和 compose", "docker", "", "docker", "开发"], [["git"], "Git", "代码版本管理", "git", "", "git", "开发"], [["nodejs", "npm"], "Node.js", "JavaScript 运行环境", "terminal", "", "", "开发"], [["python3-venv", "python3-pip"], "Python 工具", "虚拟环境和 pip", "terminal", "", "", "开发"], [["golang-go"], "Go", "Go 语言", "terminal", "", "", "开发"], [["default-jdk-headless"], "Java", "OpenJDK", "terminal", "", "", "开发"], [["build-essential"], "编译工具", "gcc、make 等", "terminal", "", "", "开发"],
  [["ufw"], "UFW 防火墙", "简单好用的防火墙", "firewall", "", "firewall", "安全与运维"], [["fail2ban"], "Fail2ban", "自动封掉暴力破解的地址", "firewall", "", "services", "安全与运维"], [["unattended-upgrades"], "自动安全更新", "每天自动装安全补丁", "store", "", "", "安全与运维"], [["cron"], "cron", "计划任务", "tasks", "", "tasks", "安全与运维"], [["rsync"], "rsync", "增量同步和备份", "files", "", "", "安全与运维"], [["samba"], "Samba", "给 Windows 共享文件夹", "files", "", "", "安全与运维"], [["nfs-kernel-server"], "NFS", "给 Linux 共享文件夹", "files", "", "", "安全与运维"],
  [["htop"], "htop", "终端里的进程查看", "monitor", "", "", "小工具"], [["ncdu"], "ncdu", "终端里的磁盘占用分析", "disks", "", "", "小工具"], [["tmux"], "tmux", "断开也不停的终端会话", "terminal", "", "", "小工具"], [["zip", "unzip", "p7zip-full"], "压缩工具", "zip、unzip、7z", "files", "", "", "小工具"], [["ffmpeg"], "FFmpeg", "音视频转换", "monitor", "", "", "小工具"], [["vim"], "Vim", "终端编辑器", "editor", "", "", "小工具"],
].map(([names, name, about, mark, , app, group]) => ({ id: names[0], names, name, about, mark, app, group }));

export function open(win, args, shell) {
  const { desk } = shell;
  let page = "shelf", state = { installed: {}, known: [] }, updates = null, list = null, ticket = 0;
  const side = sidebar(win, sections(), go);
  const find = search("搜索软件包", (text) => { if (text) look(text); else go(page === "search" ? "shelf" : page); });
  win.tools([], [find]);
  win.onClose(() => list?.dispose());
  function sections() { return [["", [{ id: "shelf", label: "精选", icon: "zap" }, { id: "updates", label: "更新", icon: "refresh-cw", badge: updates?.length || "" }, { id: "installed", label: "已安装", icon: "package" }]]]; }
  function go(id) { page = id; side.mark(id); list?.dispose(); list = null; mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }))); PAGES[id]().catch((error) => { if (page === id) mount(side.main, error.code === "missing" ? blank("package", "应用中心只支持用 apt 的系统", "Ubuntu、Debian 和它们的衍生版") : trouble(error, () => go(id))); }); }

  async function run(body, title, done) { let ok = false; await attempt(async () => { const job = await follow(win, desk, await desk.call("pkg.act", body), { title, done }); ok = job?.state === "done"; }); shell.refreshFacts(); await refresh(); return ok; }
  async function refresh() { state = await desk.call("pkg.state", { names: SHELF.flatMap((s) => s.names) }); }
  async function install(item) { if (await confirm(win, { title: `安装 ${item.name}？`, command: `apt-get install ${item.names.join(" ")}`, ok: "安装" }) && await run({ action: "install", names: item.names.filter((n) => state.known.includes(n) || n === item.id) }, `安装 ${item.name}`, `${item.name} 已安装`)) { if (page === "shelf") shelf(); } else if (page === "shelf") shelf(); }
  async function remove(name, label = name) {
    const v = await form(win, { title: `卸载 ${label}？`, text: "依赖它的软件包也会一起卸载，具体会在下一步的输出里列出。", danger: true, ok: "卸载", fields: [{ name: "purge", label: "连同配置文件一起删除", type: "switch" }] });
    if (v) { await run({ action: v.purge ? "purge" : "remove", names: [name] }, `卸载 ${label}`, `${label} 已卸载`); go(page); }
  }
  function shelf() {
    const groups = [...new Set(SHELF.map((s) => s.group))];
    mount(side.main, el("div", { class: "sd-pane" }, groups.map((g) => { const items = SHELF.filter((s) => s.group === g && (state.known.includes(s.id) || state.installed[s.id])); return items.length ? el("section", { class: "sd-shelf" }, el("h3", {}, g), el("div", {}, items.map((s) => { const has = state.installed[s.id];
      return el("div", { class: "sd-product" }, appIcon(s.mark, 44), el("div", {}, el("b", {}, s.name), el("span", {}, s.about), has ? el("small", {}, has.replace(/^\d+:/, "")) : null), has ? (s.app ? button("打开", "", () => shell.open(s.app)) : null) : button("安装", "", () => install(s), "btn-primary"), has ? el("button", { type: "button", class: "btn btn-sm btn-ghost btn-icon", title: "卸载", "aria-label": `卸载 ${s.name}`, onclick: () => remove(s.id, s.name) }, icon("trash-2", { size: 15 })) : null); }))) : null; })));
  }
  const PAGES = {
    async shelf() { await refresh(); if (page === "shelf") shelf(); },
    async updates() {
      ({ updates } = await desk.call("pkg.updates")); side.draw(sections()); side.mark(page);
      if (page !== "updates") return;
      const safe = updates.filter((u) => u.security).length;
      list = table({ columns: [{ key: "name", label: "软件包", width: "minmax(140px,1fr)", sort: (u) => u.name, render: (u) => u.name }, { key: "security", label: "", width: "90px", sort: (u) => (u.security ? 0 : 1), render: (u) => (u.security ? [el("span", { class: "pill warn" }, "安全")] : "") }, { key: "old", label: "现在", width: "minmax(100px,1fr)", from: 480, render: (u) => u.old }, { key: "new", label: "更新到", width: "minmax(100px,1fr)", render: (u) => u.new }], id: (u) => u.name, sort: { key: "security", down: false }, empty: "已是最新" });
      mount(side.main, el("div", { class: "sd-toolbar" }, el("b", {}, updates.length ? `${updates.length} 个更新${safe ? `，其中 ${safe} 个是安全更新` : ""}` : "已是最新"), el("span", { class: "grow" }), button("检查更新", "refresh-cw", async () => { await run({ action: "refresh" }, "检查更新"); go("updates"); }), updates.length ? button("全部更新", "download", async () => { if (await confirm(win, { title: `更新 ${updates.length} 个软件包？`, text: "用到这些软件的服务可能会重启。", command: "apt-get upgrade", ok: "更新" })) { await run({ action: "upgrade" }, "更新全部软件", "已更新"); go("updates"); } }, "btn-primary") : null), list.el);
      list.set(updates);
    },
    async installed() {
      const { packages } = await desk.call("pkg.installed");
      if (page !== "installed") return;
      list = table({ columns: [{ key: "name", label: "软件包", width: "minmax(150px,1fr)", sort: (p) => p.name, render: (p) => p.name }, { key: "about", label: "说明", width: "minmax(0,1.4fr)", from: 560, render: (p) => p.about }, { key: "version", label: "版本", width: "140px", from: 420, render: (p) => p.version }, { key: "size", label: "大小", width: "88px", align: "end", sort: (p) => p.size, render: (p) => bytes(p.size) }], id: (p) => p.name, sort: { key: "size", down: true }, menu: ([p]) => (p ? [{ label: "卸载…", icon: "trash-2", danger: true, run: () => remove(p.name) }] : []) });
      const count = el("b", {}, `${packages.length} 个软件包`), filter = search("筛选", (text) => list.set(packages.filter((p) => !text || `${p.name} ${p.about}`.toLowerCase().includes(text.toLowerCase()))));
      mount(side.main, el("div", { class: "sd-toolbar" }, count, el("span", { class: "grow" }), button("清理没用的", "trash-2", async () => { if (await confirm(win, { title: "清理没用的软件包？", text: "卸载不再被任何软件需要的依赖，并清空下载缓存。", command: "apt-get autoremove\napt-get clean", ok: "清理" })) { await run({ action: "clean" }, "清理", "已清理"); go("installed"); } }), filter), list.el);
      list.set(packages);
    },
  };
  async function look(text) {
    const mine = ++ticket; page = "search"; side.mark(""); mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
    try {
      const { packages } = await desk.call("pkg.search", { query: text });
      const here = packages.length ? (await desk.call("pkg.state", { names: packages.slice(0, 100).map((p) => p.name) })).installed : {};
      if (mine !== ticket || page !== "search") return;
      list?.dispose();
      list = table({ height: 40, columns: [{ key: "name", label: "软件包", width: "minmax(150px,.8fr)", render: (p) => p.name }, { key: "about", label: "说明", width: "minmax(0,1.4fr)", render: (p) => p.about }, { key: "act", label: "", width: "90px", align: "end", render: (p) => (here[p.name] ? "已安装" : [button("安装", "", async () => { if (await confirm(win, { title: `安装 ${p.name}？`, text: p.about, command: `apt-get install ${p.name}`, ok: "安装" })) { await run({ action: "install", names: [p.name] }, `安装 ${p.name}`, `${p.name} 已安装`); look(text); } })]) }], id: (p) => p.name, empty: "没有找到" });
      mount(side.main, list.el); list.set(packages);
    } catch (error) { if (mine === ticket) mount(side.main, trouble(error, () => look(text))); }
  }
  win.receive = (next) => { const text = next.find || next.install; if (text) { const item = SHELF.find((s) => s.names.includes(text) || s.id.startsWith(text)); if (item && page === "shelf") { const reveal = () => [...side.main.querySelectorAll(".sd-product")].find((n) => n.querySelector("b").textContent === item.name); const tick = setInterval(() => { const node = reveal(); if (node) { clearInterval(tick); node.scrollIntoView({ block: "center" }); node.classList.add("found"); } }, 100); setTimeout(() => clearInterval(tick), 6000); } else { find.input.value = text; look(text); } } };
  go("shelf");
  if (args.find || args.install) win.receive(args);
  desk.call("pkg.updates", {}, { quiet: true }).then((a) => { updates = a.updates; side.draw(sections()); side.mark(side.current); }).catch(() => {});
}
