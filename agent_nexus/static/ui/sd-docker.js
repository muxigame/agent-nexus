// Docker: containers (with their compose projects), images, volumes and networks.
import { attempt, blank, button, confirm, copy, dot, el, follow, form, icon, menuUnder, mount, search, sidebar, table, toast, tool, trouble } from "/ui/sd-kit.js";

const STATE = { running: ["ok", "运行中"], exited: ["off", "已停止"], created: ["off", "未启动"], paused: ["warn", "已暂停"], restarting: ["warn", "重启中"], dead: ["bad", "已损坏"], removing: ["warn", "删除中"] };
const lines = (text) => String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
const ports = (text) => [...new Set(String(text).split(", ").map((p) => p.replace(/^(0\.0\.0\.0|\[::\]|::):/, "").replace("->", " → ").replace("/tcp", "")).filter(Boolean))].join("，");

export function open(win, args, shell) {
  const { desk } = shell;
  let page = "containers", filter = "", list = null, stats = new Map(), rows = [], ticket = 0;
  const side = sidebar(win, [["", [{ id: "containers", label: "容器", icon: "package" }, { id: "projects", label: "Compose 项目", icon: "grid-2x2" }, { id: "images", label: "镜像", icon: "hard-drive" }, { id: "volumes", label: "数据卷", icon: "database" }, { id: "networks", label: "网络", icon: "network" }, { id: "space", label: "占用与清理", icon: "trash-2" }]]], go);
  const find = search("搜索", (text) => { filter = text.toLowerCase(); show(); });
  function go(id) { page = id; list?.dispose(); list = null; rows = []; mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }))); load(); }
  const act = async (kind, id, action, done, extra = {}) => { await attempt(() => desk.call("docker.act", { kind, id, action, ...extra }), done); load(); };
  const work = async (op, body, title, done) => { await attempt(async () => { await follow(win, desk, await desk.call(op, body), { title, done }); }); load(); };
  function show() { list?.set(rows.filter((r) => !filter || JSON.stringify(r).toLowerCase().includes(filter))); }
  function use(options) { list = table(options); mount(side.main, list.el); show(); }
  win.onClose(() => list?.dispose());

  const actions = (c) => [c.state === "running" ? { label: "停止", icon: "square", run: () => act("container", c.id, "stop", `${c.name} 已停止`) } : { label: "启动", icon: "play", run: () => act("container", c.id, "start", `${c.name} 已启动`) }, { label: "重启", icon: "rotate-cw", run: () => act("container", c.id, "restart", `${c.name} 已重启`) }, c.state === "paused" ? { label: "继续", run: () => act("container", c.id, "unpause", "已继续") } : { label: "暂停", disabled: c.state !== "running", run: () => act("container", c.id, "pause", "已暂停") }, "-",
    { label: "日志", icon: "file-text", run: () => logs(c) }, { label: "进入容器", icon: "terminal", disabled: c.state !== "running", run: () => shell.open("terminal", { run: `${engine === "podman" ? "podman" : "docker"} exec -it ${c.name} sh -c 'command -v bash >/dev/null && exec bash || exec sh'` }) }, { label: "详细信息", icon: "info", run: () => inspect(c) }, { label: "重命名…", run: () => rename(c) }, "-", { label: "删除…", icon: "trash-2", danger: true, run: () => remove(c) }];
  let engine = "docker";
  const PAGES = {
    async containers() {
      const a = await desk.call("docker.containers", {}, { quiet: !!list }); engine = a.engine; rows = a.containers;
      if (!list) use({ columns: [{ key: "name", label: "容器", width: "minmax(130px,1.2fr)", sort: (c) => c.name, render: (c) => [dot(STATE[c.state]?.[0] || "off"), document.createTextNode(c.name)] }, { key: "image", label: "镜像", from: 560, sort: (c) => c.image, render: (c) => c.image }, { key: "state", label: "状态", width: "88px", sort: (c) => c.state, render: (c) => STATE[c.state]?.[1] || c.state }, { key: "cpu", label: "CPU", width: "68px", align: "end", from: 420, sort: (c) => parseFloat(stats.get(c.id)?.CPUPerc) || 0, render: (c) => stats.get(c.id)?.CPUPerc || "" },
        { key: "mem", label: "内存", width: "82px", align: "end", from: 420, sort: (c) => parseFloat(stats.get(c.id)?.MemPerc) || 0, render: (c) => (stats.get(c.id)?.MemUsage || "").split(" / ")[0] }, { key: "ports", label: "端口", width: "150px", from: 700, render: (c) => ports(c.ports) }],
        sort: { key: "name", down: false }, multi: true, empty: "还没有容器", onOpen: logs, onSelect: tools, menu: (some) => (some.length === 1 ? actions(some[0]) : some.length ? [{ label: "全部启动", run: () => some.forEach((c) => act("container", c.id, "start")) }, { label: "全部停止", run: () => some.forEach((c) => act("container", c.id, "stop")) }] : []) });
      win.title("Docker", `${rows.filter((c) => c.state === "running").length} 个在运行，共 ${rows.length} 个`);
    },
    async projects() {
      const a = await desk.call("docker.containers", {}, { quiet: !!list }), found = new Map();
      for (const c of a.containers) if (c.project) { const p = found.get(c.project) || { id: c.project, files: c.files, folder: c.folder, all: [] }; p.all.push(c); found.set(c.project, p); }
      rows = [...found.values()];
      if (!list) use({ columns: [{ key: "id", label: "项目", width: "minmax(120px,1fr)", render: (p) => [dot(p.all.every((c) => c.state === "running") ? "ok" : p.all.some((c) => c.state === "running") ? "warn" : "off"), document.createTextNode(p.id)] }, { key: "n", label: "容器", width: "90px", render: (p) => `${p.all.filter((c) => c.state === "running").length} / ${p.all.length}` }, { key: "files", label: "文件", width: "minmax(0,1.6fr)", render: (p) => p.files }],
        empty: "没有用 compose 启动的项目", onOpen: (p) => p.files && shell.openFile(p.files.split(",")[0]), onSelect: tools, menu: ([p]) => (p ? [{ label: "启动或更新（up）", icon: "play", run: () => compose(p, "up") }, { label: "重启", icon: "rotate-cw", run: () => compose(p, "restart") }, { label: "拉取新镜像", icon: "download", run: () => compose(p, "pull") }, { label: "停止", icon: "square", run: () => compose(p, "stop") }, "-", { label: "编辑配置文件", icon: "pencil", run: () => shell.openFile(p.files.split(",")[0]) }, { label: "打开文件夹", icon: "folder", run: () => shell.open("files", { path: p.folder }) }, "-", { label: "停止并删除容器（down）…", icon: "trash-2", danger: true, run: () => compose(p, "down") }] : []) });
    },
    async images() {
      rows = (await desk.call("docker.images", {}, { quiet: !!list })).images;
      if (!list) use({ columns: [{ key: "Repository", label: "镜像", width: "minmax(140px,1.4fr)", sort: (i) => i.Repository, render: (i) => i.Repository }, { key: "Tag", label: "标签", width: "minmax(80px,.7fr)", render: (i) => i.Tag }, { key: "Size", label: "大小", width: "90px", align: "end", sort: (i) => amount(i.Size), render: (i) => i.Size }, { key: "CreatedSince", label: "创建于", width: "130px", from: 520, render: (i) => i.CreatedSince || i.CreatedAt || "" }], id: (i) => `${i.ID}${i.Repository}${i.Tag}`, sort: { key: "Repository", down: false }, empty: "还没有镜像", onSelect: tools,
        menu: ([i]) => (i ? [{ label: "用它新建容器…", icon: "plus", run: () => run(label(i)) }, { label: "重新拉取", icon: "download", disabled: i.Repository === "<none>", run: () => work("docker.pull", { image: label(i) }, `拉取 ${label(i)}`, "已是最新") }, { label: "复制名称", icon: "copy", run: () => copy(label(i)) }, "-", { label: "删除…", icon: "trash-2", danger: true, run: async () => { if (await confirm(win, { title: "删除这个镜像？", command: `${engine} rmi ${label(i)}`, ok: "删除", danger: true })) act("image", i.Repository === "<none>" ? i.ID : label(i), "remove", "已删除"); } }] : []) });
    },
    async volumes() { rows = (await desk.call("docker.volumes", {}, { quiet: !!list })).volumes; if (!list) use(plain("volume", "数据卷", "里面的数据会一起删除，无法恢复。")); },
    async networks() { rows = (await desk.call("docker.volumes", {}, { quiet: !!list })).networks; if (!list) use(plain("network", "网络", "")); },
    async space() {
      const { space } = await desk.call("docker.volumes"), NAMES = { Images: ["镜像", "all_images", "没有容器在用的镜像都会删除。"], Containers: ["容器", "containers", "已停止的容器都会删除。"], "Local Volumes": ["数据卷", "volumes", "没有容器在用的数据卷连同数据都会删除，无法恢复。"], "Build Cache": ["构建缓存", "build", "下次构建会慢一些。"] };
      const { group } = await import("/ui/sd-kit.js");
      mount(side.main, el("div", { class: "sd-pane" }, group("占用与清理", space.map((s) => { const [name, what, text] = NAMES[s.Type] || [s.Type, "", ""]; return [name, `共 ${s.TotalCount ?? s.Total ?? "?"} 个，${s.Active} 个在用；可以清出 ${s.Reclaimable}`, [el("b", {}, s.Size), what ? button("清理…", "", async () => { if (await confirm(win, { title: `清理${name}？`, text, ok: "清理", danger: true })) work("docker.prune", { what }, `清理${name}`, "已清理"); }) : null]]; }))));
    },
  };
  const label = (i) => (i.Repository === "<none>" ? i.ID : `${i.Repository}:${i.Tag}`);
  const amount = (text) => { const m = /([\d.]+)\s*([kKMGT]?)i?B/.exec(text || ""); return m ? Number(m[1]) * { "": 1, k: 1e3, K: 1e3, M: 1e6, G: 1e9, T: 1e12 }[m[2]] : 0; };
  const plain = (kind, name, text) => ({ columns: [{ key: "Name", label: name, sort: (r) => r.Name, render: (r) => r.Name }, { key: "Driver", label: "驱动", width: "120px", render: (r) => r.Driver }], id: (r) => r.Name, sort: { key: "Name", down: false }, empty: `没有${name}`, onSelect: tools, menu: ([r]) => (r ? [{ label: "详细信息", icon: "info", run: () => inspect({ id: r.Name, name: r.Name }) }, { label: "删除…", icon: "trash-2", danger: true, run: async () => { if (await confirm(win, { title: `删除${name}“${r.Name}”？`, text, command: `${engine} ${kind} rm ${r.Name}`, ok: "删除", danger: true })) act(kind, r.Name, "remove", "已删除"); } }] : []) });

  function tools() {
    const [one] = list?.selection || [];
    const start = page === "containers" && one ? [button(one.state === "running" ? "停止" : "启动", one.state === "running" ? "square" : "play", () => actions(one)[0].run()), tool("日志", "file-text", () => logs(one)), tool("更多", "ellipsis", (e) => menuUnder(e.currentTarget, actions(one)))] : [];
    const make = { containers: button("新建容器", "plus", () => run()), images: button("拉取镜像", "download", pull), volumes: button("新建", "plus", () => create("volume")), networks: button("新建", "plus", () => create("network")), projects: button("打开 compose 文件", "folder", composeFile) }[page];
    win.tools(start, [make, tool("刷新", "refresh-cw", () => load()), page === "space" ? null : find].filter(Boolean));
  }
  const load = win.every(6000, async () => {
    const mine = ++ticket, now = page;
    if (now === "space" && side.main.querySelector(".sd-group")) return;
    try { await PAGES[now](); if (now !== page || mine !== ticket) return; show(); } catch (error) {
      if (now !== page || list) return;
      mount(side.main, error.code === "stopped" ? blank("package", "Docker 没有在运行", "", button("启动 Docker", "play", async () => { await attempt(() => desk.call("svc.act", { name: "docker.service", action: "start" }), "已启动"); load(); }, "btn-primary")) : error.code === "missing" ? blank("package", "这台设备没有安装 Docker", "", button("去应用中心安装", "download", () => shell.open("store", { find: "docker" }), "btn-primary")) : trouble(error, async () => { await desk.call("docker.containers").catch(() => {}); load(); }));
    }
    tools();
  });
  win.every(6000, async () => { if (page !== "containers" || !rows.some((c) => c.state === "running")) return; const a = await desk.call("docker.stats", {}, { quiet: true }); stats = new Map(a.stats.map((s) => [String(s.ID || s.id || "").slice(0, 12), s])); if (page === "containers") show(); });

  async function logs(c) {
    const text = el("pre", { class: "sd-output tall" }, "…");
    let since = "", over = false;
    const s = win.sheet([el("h2", {}, `${c.name} 的日志`), text, el("footer", {}, button("复制", "copy", () => copy(text.textContent)), button("关闭", "", () => s.done(), "btn-primary"))], { wide: true, onClose: () => { over = true; } });
    while (!over && !win.closing) {
      try { const a = await desk.call("docker.logs", { id: c.id, since }, { quiet: !!since }); if (over) return; const add = lines(a.text).map((l) => l.replace(/^(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)\S*/, "$1 $2")).join("\n"); if (!since) text.textContent = add || "（没有输出）"; else if (add) text.textContent = `${text.textContent}\n${add}`.slice(-400000); if (add) text.scrollTop = text.scrollHeight; since = a.now; } catch (error) { if (!since) { text.textContent = error.message; return; } }
      await new Promise((r) => setTimeout(r, 2000));
    }
  }
  async function inspect(c) { try { const { text } = await desk.call("docker.inspect", { id: c.id }); const s = win.sheet([el("h2", {}, c.name), el("pre", { class: "sd-output tall" }, text), el("footer", {}, button("复制", "copy", () => copy(text)), button("关闭", "", () => s.done(), "btn-primary"))], { wide: true }); } catch (error) { toast(error.message, { type: "bad" }); } }
  async function rename(c) { const v = await form(win, { title: "重命名容器", fields: [{ name: "name", label: "名称", required: true, value: c.name }], ok: "重命名" }); if (v) act("container", c.id, "rename", "已重命名", { name: v.name }); }
  async function remove(c) { if (await confirm(win, { title: `删除容器“${c.name}”？`, text: c.state === "running" ? "它正在运行，会先停下。没有放进数据卷的文件会丢失。" : "没有放进数据卷的文件会丢失。", command: `${engine} rm -f ${c.name}`, ok: "删除", danger: true })) act("container", c.id, "remove", "已删除"); }
  async function pull() { const v = await form(win, { title: "拉取镜像", fields: [{ name: "image", label: "镜像", mono: true, required: true, placeholder: "nginx:latest" }], ok: "拉取" }); if (v) work("docker.pull", { image: v.image.trim() }, `拉取 ${v.image}`, "已拉取"); }
  async function create(kind) { const v = await form(win, { title: kind === "volume" ? "新建数据卷" : "新建网络", fields: [{ name: "name", label: "名称", required: true, mono: true }], ok: "新建" }); if (v) act(kind, v.name, "create", "已新建"); }
  async function run(image = "") {
    const v = await form(win, { title: "新建容器", wide: true, ok: "新建并启动", fields: [{ name: "image", label: "镜像", mono: true, required: true, value: image, placeholder: "nginx:latest" }, { name: "name", label: "名称", mono: true, placeholder: "留空自动取名" }, { name: "ports", label: "端口（每行 主机:容器）", type: "textarea", mono: true, placeholder: "8080:80" }, { name: "volumes", label: "目录映射（每行 主机:容器）", type: "textarea", mono: true, placeholder: "/srv/data:/data" }, { name: "env", label: "环境变量（每行 名称=值）", type: "textarea", mono: true }, { name: "command", label: "启动命令", mono: true, placeholder: "留空用镜像自己的" }, { name: "network", label: "网络", mono: true, placeholder: "留空用默认网络" }, { name: "restart", label: "停止后", type: "select", value: "unless-stopped", options: [["unless-stopped", "自动重启，除非手动停止"], ["always", "总是重启"], ["no", "不重启"]] }] });
    if (v) { go("containers"); side.mark("containers"); work("docker.run", { ...v, ports: lines(v.ports), volumes: lines(v.volumes), env: lines(v.env) }, "新建容器", "已启动"); }
  }
  async function compose(p, action) { if (action === "down" && !await confirm(win, { title: `停止并删除“${p.id}”的容器？`, text: "数据卷会保留。", command: `${engine} compose -p ${p.id} down`, ok: "停止并删除", danger: true })) return; work("docker.compose", { action, file: p.files, project: p.id }, `${p.id}：${action}`, "完成"); }
  async function composeFile() { const v = await form(win, { title: "启动 compose 项目", fields: [{ name: "file", label: "compose 文件", mono: true, required: true, placeholder: "/srv/app/docker-compose.yml" }], ok: "启动" }); if (v) work("docker.compose", { action: "up", file: v.file.trim() }, "compose up", "已启动"); }
  side.mark(page); mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }))); tools();
}
