// 系统监视器: the machine at a glance, and its processes.
import { attempt, blank, button, bytes, chart, confirm, copy, el, form, icon, meter, mount, percent, rate, search, segmented, span, table, tool, trouble } from "/ui/sd-kit.js";

export function open(win, args, shell) {
  const { desk } = shell;
  let page = args.page || "overview", clean = [];
  const holder = el("div", { class: "sd-hold" });
  mount(win.body, holder);
  const tabs = segmented([["overview", "概览"], ["processes", "进程"]], page, (v) => { page = v; draw(); });
  function draw() {
    for (const fn of clean.splice(0)) fn();
    (page === "overview" ? overview : processes)();
  }
  win.onClose(() => { for (const fn of clean.splice(0)) fn(); });
  win.receive = (next) => { if (next.page) { page = next.page; tabs.set(page); draw(); } };
  win.state = () => ({ page });

  function overview() {
    win.tools([tabs], []);
    const card = (title, lines, options = {}) => {
      const now = el("span", {}), foot = el("small", {}), graph = chart({ lines, ...options });
      clean.push(graph.dispose);
      return { node: el("section", { class: "sd-card" }, el("header", {}, el("b", {}, title), now), graph.el, foot), now, foot, graph };
    };
    const cpu = card("处理器", [{ color: "--accent", get: (s) => s.cpu }]), memory = card("内存", [{ color: "#8b5cf6", get: (s) => s.memory }, { color: "#e6a117", get: (s) => s.swap, fill: false }]);
    const net = card("网络", [{ color: "#0ea5a4", get: (s) => s.net[0] }, { color: "#f0803c", get: (s) => s.net[1], fill: false }], { max: 0, format: rate });
    const disk = card("磁盘读写", [{ color: "#28b463", get: (s) => s.disk[0] }, { color: "#d6409f", get: (s) => s.disk[1], fill: false }], { max: 0, format: rate });
    const cores = el("div", { class: "sd-cores" }), spaces = el("div", { class: "sd-spaces" }), gpus = el("div", { class: "sd-spaces" }), gpuCard = el("section", { class: "sd-card", hidden: true }, el("header", {}, el("b", {}, "显卡")), gpus);
    const facts = el("div", { class: "sd-facts" });
    mount(holder, el("div", { class: "sd-pane" }, facts, el("div", { class: "sd-cards" }, cpu.node, memory.node, net.node, disk.node, el("section", { class: "sd-card" }, el("header", {}, el("b", {}, "各核心")), cores), el("section", { class: "sd-card" }, el("header", {}, el("b", {}, "磁盘空间"), button("占用分析", "", () => shell.open("disks"), "btn-ghost")), spaces), gpuCard)));
    let bars = [];
    const stop = desk.stats((samples) => {
      if (win.hidden) return;
      const s = samples.at(-1), raw = s.raw;
      for (const c of [cpu, memory, net, disk]) c.graph.set(samples);
      cpu.now.textContent = percent(s.cpu); cpu.foot.textContent = `负载 ${raw.load.map((n) => n.toFixed(2)).join("  ")}${raw.temperature ? `　${Math.round(raw.temperature)} °C` : ""}`;
      memory.now.textContent = percent(s.memory); memory.foot.textContent = `已用 ${bytes(raw.memory.total - raw.memory.available)} / ${bytes(raw.memory.total)}${raw.memory.swap_total ? `　交换 ${bytes(raw.memory.swap_total - raw.memory.swap_free)}` : ""}`;
      net.now.textContent = rate(s.net[0] + s.net[1]); net.foot.textContent = `↓ ${rate(s.net[0])}　↑ ${rate(s.net[1])}`;
      disk.now.textContent = rate(s.disk[0] + s.disk[1]); disk.foot.textContent = `读 ${rate(s.disk[0])}　写 ${rate(s.disk[1])}`;
      if (bars.length !== s.cores.length) { bars = s.cores.map((_, i) => { const m = meter(0); m.title = `核心 ${i}`; return m; }); mount(cores, bars); }
      s.cores.forEach((v, i) => bars[i].set(v));
      mount(spaces, raw.space.map((d) => { const p = 100 * d.used / (d.used + d.free || 1); return el("div", {}, el("span", { class: "truncate" }, d.path), el("small", {}, `剩余 ${bytes(d.free)} / ${bytes(d.total)}`), meter(p)); }));
      const f = shell.facts;
      mount(facts, el("b", {}, f.hostname), el("span", {}, f.os), el("span", {}, `${f.cpu || ""} × ${f.cores}`), el("span", {}, `已运行 ${span(raw.uptime)}`));
    }, 2000);
    clean.push(stop);
    if (shell.has("nvidia-smi")) {
      let over = false;
      const look = win.every(3000, async () => { if (over || page !== "overview") return; const { gpus: list } = await desk.call("sys.gpu", {}, { quiet: true }); gpuCard.hidden = !list.length; mount(gpus, list.map((g) => el("div", {}, el("span", { class: "truncate" }, g.name), el("small", {}, `${g.use === null ? "–" : Math.round(g.use)}%　${bytes(g.memory)} / ${bytes(g.memory_total)}　${g.temperature ?? "–"} °C${g.power ? `　${Math.round(g.power)} W` : ""}`), meter(g.use || 0)))); });
      clean.push(() => { over = true; }); void look;
    }
  }

  function processes() {
    let last = null, filter = "", all = false, over = false;
    const list = table({
      columns: [{ key: "name", label: "进程", sort: (p) => p.name.toLowerCase(), render: (p) => p.name, width: "minmax(120px,1fr)" }, { key: "pid", label: "PID", width: "76px", align: "end", sort: (p) => p.pid },
        { key: "user", label: "用户", width: "100px", from: 520, sort: (p) => p.user }, { key: "cpu", label: "CPU", width: "76px", align: "end", sort: (p) => p.cpu, render: (p) => (p.cpu < .05 ? "0" : percent(p.cpu)) }, { key: "memory", label: "内存", width: "90px", align: "end", sort: (p) => p.memory, render: (p) => (p.memory ? bytes(p.memory) : "") },
        { key: "threads", label: "线程", width: "64px", align: "end", from: 700, sort: (p) => p.threads }, { key: "command", label: "命令", width: "minmax(0,2fr)", from: 620, sort: (p) => p.command, render: (p) => p.command }],
      id: (p) => `${p.pid}:${p.start}`, sort: { key: "cpu", down: true }, onSelect: tools, onOpen: details,
      menu: ([p]) => (p ? [{ label: "详细信息", icon: "info", run: () => details(p) }, { label: "复制命令", icon: "copy", run: () => copy(p.command || p.name) }, "-", { label: "暂停", run: () => send(p, "STOP") }, { label: "继续", run: () => send(p, "CONT") }, { label: "调整优先级…", run: () => nice(p) }, "-", { label: "结束进程…", icon: "x", run: () => end(p) }, { label: "强制结束…", icon: "x", danger: true, run: () => end(p, true) }] : []),
    });
    mount(holder, list.el);
    clean.push(() => { over = true; list.dispose(); });
    const find = search("名称、PID、命令", (text) => { filter = text.toLowerCase(); show(); });
    const kernel = tool("显示内核线程", "cpu", () => { all = !all; kernel.classList.toggle("on", all); show(); });
    function tools() { const p = list.selection[0]; win.tools([tabs], [p ? button("结束进程", "x", () => end(p)) : null, kernel, find].filter(Boolean)); }
    tools();
    let rows = [];
    function show() { list.set(rows.filter((p) => (all || p.command || p.name === "systemd") && (!filter || `${p.name} ${p.pid} ${p.command} ${p.user}`.toLowerCase().includes(filter)))); }
    const fresh = win.every(2500, async () => {
      if (over) return;
      try {
        const now = await desk.call("sys.processes", {}, { quiet: true }), before = new Map((last?.rows || []).map((r) => [`${r[0]}:${r[9]}`, r[6]])), seconds = last ? now.at - last.at : 0;
        if (over) return;
        rows = now.rows.map(([pid, parent, uid, state, name, command, ticks, memory, threads, start]) => { const was = before.get(`${pid}:${start}`); return { pid, parent, user: now.users[uid] || String(uid), state, name, command, memory, threads, start, cpu: was === undefined || !seconds ? 0 : 100 * (ticks - was) / now.ticks / seconds, age: now.uptime - start / now.ticks }; });
        last = now; show(); win.title("系统监视器", `${rows.length} 个进程`);
      } catch (error) { if (!last && !over) mount(holder, trouble(error, draw)); }
    });
    if (args.find) { find.input.value = args.find; filter = args.find.toLowerCase(); }
    const send = (p, signal, done = "") => attempt(() => desk.call("sys.signal", { pid: p.pid, start: p.start, signal }), done).then(fresh);
    async function end(p, hard = false) { if (await confirm(win, { title: `${hard ? "强制结束" : "结束"}“${p.name}”？`, text: hard ? "程序来不及保存数据。" : "让程序自己收尾后退出。", command: `kill ${hard ? "-9 " : ""}${p.pid}\n${p.command || p.name}`, ok: hard ? "强制结束" : "结束", danger: true })) send(p, hard ? "KILL" : "TERM", "已发送"); }
    async function nice(p) { const v = await form(win, { title: `“${p.name}”的优先级`, fields: [{ name: "nice", label: "优先级", type: "select", value: "0", options: [["-10", "高"], ["-5", "较高"], ["0", "正常"], ["10", "低"], ["19", "最低"]] }], ok: "调整" }); if (v) attempt(() => desk.call("sys.renice", { pid: p.pid, nice: Number(v.nice) }), "已调整"); }
    function details(p) { const s = win.sheet([el("h2", {}, p.name), el("pre", { class: "sd-command" }, p.command || "（内核线程）"), el("div", { class: "sd-pairs" }, [["PID", p.pid], ["父进程", p.parent], ["用户", p.user], ["状态", { R: "运行中", S: "休眠", D: "等待磁盘", Z: "僵尸", T: "已暂停", I: "空闲" }[p.state] || p.state], ["内存", bytes(p.memory)], ["线程", p.threads], ["已运行", span(Math.max(0, p.age))]].map(([k, v]) => [el("span", {}, k), el("b", {}, String(v))])), el("footer", {}, button("结束进程", "x", () => { s.done(); end(p); }), button("关闭", "", () => s.done(), "btn-primary"))]); }
  }
  draw();
}
