// 数据库: MySQL / MariaDB, PostgreSQL and Redis, as the server's own administrator.
import { attempt, blank, button, bytes, confirm, dot, el, follow, form, group, icon, mount, sidebar, table, toast, trouble } from "/ui/sd-kit.js";

const NAME = { mysql: "MySQL", postgres: "PostgreSQL", redis: "Redis" };

export function open(win, args, shell) {
  const { desk } = shell;
  let engines = {}, databases = {}, now = null, list = null;
  const side = sidebar(win, [], pick);
  win.onClose(() => list?.dispose());
  const wait = () => mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
  function sections() { return Object.keys(engines).map((e) => [NAME[e], [{ id: e, label: "概览", icon: "database" }, ...(databases[e] || []).filter((d) => !d.system).map((d) => ({ id: `${e}/${d.name}`, label: d.name, icon: "folder" }))]]); }
  async function start() {
    wait();
    try {
      ({ engines } = await desk.call("db.show"));
      const first = Object.keys(engines)[0];
      if (!first) { mount(win.body, blank("database", "这台设备没有安装数据库", "", button("去应用中心安装", "download", () => shell.open("store", { find: "mysql" }), "btn-primary"))); return; }
      side.draw(sections()); side.pick(first);
    } catch (error) { mount(side.main, trouble(error, start)); }
  }
  function pick(id) { const [engine, name] = id.split("/"); now = { engine, name }; list?.dispose(); list = null; wait(); (engine === "redis" ? redis() : name ? tables() : overview()).catch((error) => { if (now.engine === engine && now.name === name) mount(side.main, trouble(error, () => pick(id))); }); }

  async function overview() {
    const { engine } = now, service = engines[engine].service;
    if (!service) { mount(side.main, blank("database", `${NAME[engine]} 没有在运行`, "", button("启动", "play", async () => { await attempt(() => desk.call("svc.act", { name: engine === "mysql" ? "mysql.service" : "postgresql.service", action: "start" }), "已启动"); start(); }, "btn-primary"))); return; }
    const a = await desk.call("db.list", { engine });
    databases[engine] = a.databases; side.draw(sections());
    if (now.engine !== engine || now.name) return;
    list = table({ columns: [{ key: "name", label: "数据库", width: "minmax(140px,1fr)", sort: (d) => d.name, render: (d) => d.name + (d.system ? "（系统）" : "") }, { key: "tables", label: "表", width: "80px", align: "end", sort: (d) => d.tables, render: (d) => d.tables || "" }, { key: "size", label: "大小", width: "100px", align: "end", sort: (d) => d.size, render: (d) => bytes(d.size) }], id: (d) => d.name, sort: { key: "name", down: false }, onOpen: (d) => side.pick(`${engine}/${d.name}`),
      menu: ([d]) => (d ? [{ label: "打开", icon: "folder", run: () => side.pick(`${engine}/${d.name}`) }, { label: "备份", icon: "save", run: () => backup(d.name) }, "-", { label: "删除…", icon: "trash-2", danger: true, disabled: d.system || d.name === "postgres", run: () => drop(d.name) }] : []) });
    win.title("数据库", NAME[engine]);
    win.tools([el("span", { class: "sd-state" }, dot("ok"), `${NAME[engine]} 在运行`)], [button("执行 SQL", "terminal", () => ask("")), button("新建数据库", "plus", create, "btn-primary")]);
    mount(side.main, list.el, el("div", { class: "sd-note" }, `用户：${a.users.map((u) => u.name + (u.where && u.where !== "superuser" ? `@${u.where}` : "")).join("，")}`));
    list.set(a.databases);
  }
  async function tables() {
    const { engine, name } = now, a = await desk.call("db.tables", { engine, database: name });
    if (now.engine !== engine || now.name !== name) return;
    const quoted = (t) => (engine === "mysql" ? `\`${t}\`` : t.split(".").map((p) => `"${p}"`).join("."));
    list = table({ columns: [{ key: "name", label: "表", width: "minmax(140px,1fr)", sort: (t) => t.name, render: (t) => t.name }, { key: "rows", label: "行数（约）", width: "110px", align: "end", sort: (t) => t.rows, render: (t) => t.rows.toLocaleString() }, { key: "size", label: "大小", width: "100px", align: "end", sort: (t) => t.size, render: (t) => bytes(t.size) }], id: (t) => t.name, sort: { key: "name", down: false }, empty: "还没有表", onOpen: (t) => ask(`SELECT * FROM ${quoted(t.name)} LIMIT 200;`, true), menu: ([t]) => (t ? [{ label: "看前 200 行", icon: "search", run: () => ask(`SELECT * FROM ${quoted(t.name)} LIMIT 200;`, true) }, engine === "mysql" ? { label: "表结构", icon: "info", run: () => ask(`SHOW CREATE TABLE ${quoted(t.name)};`, true) } : null] : []) });
    win.title(name, NAME[engine]);
    win.tools([], [button("执行 SQL", "terminal", () => ask("")), button("备份", "save", () => backup(name)), button("删除", "trash-2", () => drop(name))]);
    mount(side.main, list.el); list.set(a.tables);
  }
  /** The SQL page: a statement, its answer as a table. */
  function ask(sql, go = false) {
    const { engine, name } = now, text = el("textarea", { class: "textarea mono", rows: 5, spellcheck: "false", placeholder: "SELECT …", "aria-label": "SQL", onkeydown: (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); run(); } } }, sql), answer = el("div", { class: "sd-hold" }), status = el("div", { class: "sd-status-line" });
    const send = button("执行", "play", run, "btn-primary");
    win.tools([button("返回", "chevron-left", () => pick(name ? `${engine}/${name}` : engine))], [send]);
    mount(side.main, el("div", { class: "sd-sql" }, text), answer, status);
    text.focus();
    async function run() {
      const words = text.value.trim();
      if (!words) return;
      if (/\b(drop|truncate|delete|update|alter|grant|revoke)\b/i.test(words) && !await confirm(win, { title: "这条语句会修改数据，继续？", command: words.slice(0, 600), ok: "执行", danger: true })) return;
      send.disabled = true; mount(answer, el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
      const began = performance.now();
      try {
        const a = await desk.call("db.query", { engine, database: name || "", sql: words });
        list?.dispose();
        list = a.columns.length ? table({ columns: a.columns.map((c, i) => ({ key: String(i), label: c, width: "minmax(110px,1fr)", sort: (r) => String(r[i] ?? ""), render: (r) => r[i] ?? "" })), id: (r) => a.rows.indexOf(r), empty: "没有结果", onOpen: (r) => { const s = win.sheet([el("h2", {}, "这一行"), el("div", { class: "sd-pairs" }, a.columns.map((c, i) => [el("span", {}, c), el("b", {}, r[i] ?? "")])), el("footer", {}, button("关闭", "", () => s.done(), "btn-primary"))], { wide: true }); } }) : null;
        if (list) { list.el.style.minWidth = `${a.columns.length * 110}px`; mount(answer, el("div", { class: "sd-wide" }, list.el)); list.set(a.rows); } else mount(answer, blank("circle-check", "已执行"));
        mount(status, `${a.rows.length} 行${a.more ? `（还有 ${a.more} 行没有显示）` : ""}`, el("span", {}, `${Math.round(performance.now() - began)} 毫秒`));
      } catch (error) { mount(answer, error.code === "cancelled" ? null : el("pre", { class: "sd-error" }, error.message)); }
      send.disabled = false;
    }
    if (go) run();
  }
  async function backup(name) { await attempt(async () => { const a = await desk.call("db.act", { engine: now.engine, action: "backup", name }); const job = await follow(win, desk, a, { title: `备份 ${name}` }); if (job?.state === "done") toast(`已备份到 ${a.path}`, { action: { label: "打开位置", onClick: () => shell.open("files", { path: a.path.replace(/\/[^/]*$/, "") }) }, timeout: 9000 }); }); }
  async function drop(name) { const v = await form(win, { title: `删除数据库“${name}”？`, text: "里面的数据会全部删除，无法恢复。请先备份。", danger: true, ok: "删除", fields: [{ name: "name", label: "输入数据库的名字来确认", required: true, mono: true }], submit: async (x) => { if (x.name !== name) throw new Error("名字不一致"); await desk.call("db.act", { engine: now.engine, action: "drop", name }); } }); if (v) { toast("已删除"); side.pick(now.engine); } }
  async function create() { const v = await form(win, { title: "新建数据库", ok: "新建", fields: [{ name: "name", label: "名称", required: true, mono: true }, { name: "own", label: "同时新建一个只能用它的用户", type: "switch", value: true }, { name: "user", label: "用户名", mono: true, when: (x) => x.own }, { name: "password", label: "密码（至少 8 位）", mono: true, value: secret(), when: (x) => x.own }], submit: (x) => desk.call("db.act", { engine: now.engine, action: "create", name: x.name, user: x.own ? x.user || x.name : "", password: x.own ? x.password : "" }) }); if (v) { toast("已新建"); side.pick(now.engine); } }
  const secret = () => btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(12)))).replace(/[+/=]/g, "x");
  async function redis() {
    win.title("数据库", "Redis"); win.tools([], [button("在终端里打开", "terminal", () => shell.open("terminal", { run: "redis-cli" }))]);
    const { info } = await desk.call("db.list", { engine: "redis" }), hit = Number(info.keyspace_hits) + Number(info.keyspace_misses);
    if (now.engine !== "redis") return;
    mount(side.main, el("div", { class: "sd-pane" }, group("Redis", [["版本", "", el("b", {}, info.redis_version)], ["内存", "", el("b", {}, `${info.used_memory_human}${info.maxmemory_human && info.maxmemory_human !== "0B" ? ` / ${info.maxmemory_human}` : ""}`)], ["连接", "", el("b", {}, info.connected_clients)], ["已运行", "", el("b", {}, `${Math.floor(Number(info.uptime_in_seconds) / 86400)} 天`)], ["命中率", "", el("b", {}, hit ? `${(100 * Number(info.keyspace_hits) / hit).toFixed(1)}%` : "–")]]), group("数据", Object.entries(info).filter(([k]) => /^db\d+$/.test(k)).map(([k, v]) => [k, "", el("b", {}, `${/keys=(\d+)/.exec(v)?.[1]} 个键`)]))));
  }
  start();
}
