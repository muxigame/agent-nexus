// 计划任务: the account's (and the administrator's) crontab, line by line, and what the system runs by itself.
import { attempt, blank, button, confirm, el, form, mount, segmented, table, toast, toggle, tool, trouble } from "/ui/sd-kit.js";

const DAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const two = (n) => String(n).padStart(2, "0");
/** What a crontab's five fields say, in words; the fields themselves when they say something unusual. */
export function spoken(when) {
  const named = { "@reboot": "开机时", "@hourly": "每小时", "@daily": "每天 00:00", "@midnight": "每天 00:00", "@weekly": "每周日 00:00", "@monthly": "每月 1 日 00:00", "@yearly": "每年 1 月 1 日", "@annually": "每年 1 月 1 日" }[when];
  if (named) return named;
  const [m, h, d, mo, w] = when.split(/\s+/), number = (v) => /^\d+$/.test(v), step = (v) => /^\*\/(\d+)$/.exec(v)?.[1];
  if (mo !== "*") return when;
  if (d === "*" && w === "*") {
    if (m === "*" && h === "*") return "每分钟";
    if (step(m) && h === "*") return `每 ${step(m)} 分钟`;
    if (number(m) && h === "*") return `每小时的第 ${m} 分`;
    if (number(m) && step(h)) return `每 ${step(h)} 小时`;
    if (number(m) && number(h)) return `每天 ${two(h)}:${two(m)}`;
  }
  if (number(m) && number(h) && d === "*" && /^[0-7](,[0-7])*$/.test(w)) return `${w.split(",").map((x) => DAYS[x]).join("、")} ${two(h)}:${two(m)}`;
  if (number(m) && number(h) && d === "*" && w === "1-5") return `工作日 ${two(h)}:${two(m)}`;
  if (number(m) && number(h) && number(d) && w === "*") return `每月 ${d} 日 ${two(h)}:${two(m)}`;
  return when;
}

export function open(win, args, shell) {
  const { desk } = shell;
  let root = false, page = "mine", data = null;
  const holder = el("div", { class: "sd-hold" });
  mount(win.body, holder);
  const mine = table({ columns: [{ key: "on", label: "", width: "58px", render: (j) => toggle(j.on, (on) => flip(j, on), "启用") }, { key: "when", label: "时间", width: "170px", render: (j) => spoken(j.when) }, { key: "command", label: "命令", render: (j) => [el("code", { class: "sd-mono" }, j.command)] }],
    id: (j) => j.line, height: 38, empty: "还没有计划任务", onOpen: (j) => edit(j), onSelect: tools, menu: ([j]) => (j ? [{ label: "编辑…", icon: "pencil", run: () => edit(j) }, { label: "现在运行一次", icon: "play", run: () => shell.open("terminal", { run: j.command }) }, "-", { label: "删除…", icon: "trash-2", danger: true, run: () => remove(j) }] : [{ label: "新建…", icon: "plus", run: () => edit() }]) });
  const system = table({ columns: [{ key: "name", label: "任务", width: "minmax(140px,1fr)", render: (r) => r.name }, { key: "when", label: "时间", width: "190px", render: (r) => r.when }, { key: "about", label: "说明", width: "minmax(0,1.4fr)", from: 560, render: (r) => r.about }], id: (r) => r.key, empty: "没有" });
  win.onClose(() => { mine.dispose(); system.dispose(); });
  const pages = segmented([["mine", "计划任务"], ["system", "系统自带"]], page, (v) => { page = v; draw(); });
  function tools() { const [j] = mine.selection; win.tools([pages], page === "mine" ? [j ? button("编辑", "pencil", () => edit(j)) : null, button("新建", "plus", () => edit(), "btn-primary"), tool("编辑全部内容", "file-text", raw), tool(root ? "看我的任务" : "看管理员的任务", "shield-check", () => { root = !root; load(); }, root ? "on" : "")].filter(Boolean) : []); }
  function draw() {
    win.title("计划任务", root ? "管理员" : "");
    if (!data) return;
    if (page === "mine") { mount(holder, data.available ? mine.el : blank("clock", "这台设备没有安装 cron", "", button("安装 cron", "download", () => shell.open("store", { install: "cron" })))); mine.set(data.jobs); }
    else { mount(holder, system.el); system.set([...data.timers.map((t) => ({ key: t.Id, name: t.Id, when: (t.NextElapseUSecRealtime || "").replace(/^\w+ /, "").replace(/ \w+$/, "") || "未安排", about: t.Description })), ...data.system.map((j) => ({ key: `${j.file}:${j.line}`, name: j.file, when: spoken(j.when), about: j.command }))]); }
    tools();
  }
  async function load() { try { data = await desk.call("cron.list", { root }); draw(); } catch (error) { if (root && error.code === "cancelled") { root = false; return; } mount(holder, trouble(error, load)); } }
  const write = async (change) => { const rows = data.text.replace(/\n$/, "").split("\n"); if (rows.length === 1 && !rows[0]) rows.pop(); change(rows); const ok = await attempt(() => desk.call("cron.save", { text: rows.length ? `${rows.join("\n")}\n` : "", seen: data.text, root })); await load(); return ok; };
  const flip = (j, on) => write((rows) => { rows[j.line] = on ? rows[j.line].replace(/^#~ /, "") : `#~ ${rows[j.line]}`; });
  async function remove(j) { if (await confirm(win, { title: "删除这个计划任务？", command: `${j.when} ${j.command}`, ok: "删除", danger: true })) write((rows) => { rows.splice(j.line, 1); }); }
  async function edit(j = null) {
    const now = j?.when || "0 3 * * *", part = now.startsWith("@") ? [] : now.split(/\s+/), text = spoken(now);
    const kind = now === "@reboot" ? "boot" : /^每天/.test(text) ? "day" : /^每 \d+ 分钟/.test(text) ? "minutes" : /^每小时/.test(text) ? "hour" : /^周.? /.test(text) || /^周\S+ \d\d:/.test(text) && !/、/.test(text) ? "week" : /^每月/.test(text) ? "month" : "own";
    const clock = /(\d\d:\d\d)/.exec(text)?.[1] || "03:00", at = (v) => v.kind;
    const v = await form(win, { title: j ? "编辑计划任务" : "新建计划任务", ok: "保存", wide: true, fields: [
      { name: "command", label: "命令", mono: true, required: true, value: j?.command || "", placeholder: "/home/me/backup.sh" },
      { name: "kind", label: "什么时候", type: "select", value: kind, options: [["day", "每天"], ["week", "每周"], ["month", "每月"], ["hour", "每小时"], ["minutes", "每隔几分钟"], ["boot", "开机时"], ["own", "自己写"]] },
      { name: "clock", label: "时间", type: "time", value: clock, when: (x) => ["day", "week", "month"].includes(at(x)) }, { name: "week", label: "星期", type: "select", value: kind === "week" ? part[4] : "1", options: DAYS.slice(0, 7).map((d, i) => [String(i), d]), when: (x) => at(x) === "week" },
      { name: "day", label: "几号", type: "number", value: kind === "month" ? part[2] : "1", when: (x) => at(x) === "month" }, { name: "minute", label: "第几分钟", type: "number", value: kind === "hour" ? part[0] || "0" : "0", when: (x) => at(x) === "hour" }, { name: "every", label: "间隔（分钟）", type: "number", value: /每 (\d+) 分钟/.exec(text)?.[1] || "10", when: (x) => at(x) === "minutes" },
      { name: "own", label: "时间（分 时 日 月 周）", mono: true, value: now, when: (x) => at(x) === "own" }],
    submit(x) {
      const [h, m] = (x.clock || "03:00").split(":").map(Number), inside = (value, low, high, what) => { const n = Number(value); if (!Number.isInteger(n) || n < low || n > high) throw new Error(`${what}要在 ${low} 到 ${high} 之间`); return n; };
      if (/[\n\r]/.test(x.command)) throw new Error("命令只能写一行");
      const when = { day: () => `${m} ${h} * * *`, week: () => `${m} ${h} * * ${x.week}`, month: () => `${m} ${h} ${inside(x.day, 1, 31, "日期")} * *`, hour: () => `${inside(x.minute, 0, 59, "分钟")} * * * *`, minutes: () => `*/${inside(x.every, 1, 59, "间隔")} * * * *`, boot: () => "@reboot", own: () => x.own.trim() }[x.kind]();
      if (!/^(@(reboot|hourly|daily|midnight|weekly|monthly|yearly|annually)|([\d*/,A-Za-z-]+\s+){4}[\d*/,A-Za-z-]+)$/.test(when)) throw new Error("时间要写成五段，例如 0 3 * * *");
      return { line: `${when} ${x.command.trim()}` };
    } });
    if (v && await write((rows) => { if (j) rows[j.line] = (j.on ? "" : "#~ ") + v.line; else rows.push(v.line); })) toast("已保存");
  }
  async function raw() { const v = await form(win, { title: "crontab", wide: true, ok: "保存", fields: [{ name: "text", label: "每行一个任务", type: "textarea", rows: 14, mono: true, value: data.text }] }); if (v) { await attempt(() => desk.call("cron.save", { text: v.text, seen: data.text, root }), "已保存"); load(); } }
  tools(); load();
}
