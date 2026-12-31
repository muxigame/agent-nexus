// 服务: systemd's services -- on, off, at boot, their files and last words; and new ones (进程守护).
import { attempt, button, bytes, confirm, dot, el, form, icon, menuUnder, mount, search, segmented, table, toast, tool, trouble } from "/ui/sd-kit.js";

const STATE = { active: ["ok", "运行中"], inactive: ["off", "未运行"], failed: ["bad", "失败"], activating: ["warn", "启动中"], deactivating: ["warn", "停止中"], reloading: ["warn", "重新载入"] };
const BOOT = { enabled: "开机启动", disabled: "不自动启动", static: "按需", masked: "已屏蔽", generated: "自动生成", indirect: "间接", alias: "别名", "enabled-runtime": "本次启用", transient: "临时" };
export const stateOf = (unit) => (unit.active === "active" && unit.sub === "exited" ? ["ok", "已完成"] : STATE[unit.active] || ["off", unit.active]);
const short = (name) => name.replace(/\.service$/, "");

export function open(win, args, shell) {
  const { desk } = shell;
  let units = [], filter = "", show = "main", shown = null;
  const holder = el("div", { class: "sd-hold" }), detail = el("div", { class: "sd-detail", hidden: true });
  mount(win.body, holder, detail);
  const list = table({
    columns: [{ key: "name", label: "服务", width: "minmax(150px,1fr)", sort: (u) => u.name.toLowerCase(), render: (u) => [dot(stateOf(u)[0]), document.createTextNode(short(u.name))] }, { key: "state", label: "状态", width: "90px", sort: (u) => ["failed", "activating", "active", "inactive"].indexOf(u.active), render: (u) => stateOf(u)[1] },
      { key: "enabled", label: "开机", width: "100px", from: 520, sort: (u) => u.enabled || "", render: (u) => BOOT[u.enabled] || u.enabled || "" }, { key: "description", label: "说明", width: "minmax(0,1.6fr)", from: 640, render: (u) => u.description }],
    id: (u) => u.name, sort: { key: "name", down: false }, onSelect: ([u]) => pick(u), menu: ([u]) => (u ? actions(u) : []), empty: "没有匹配的服务" });
  mount(holder, list.el);
  win.onClose(() => list.dispose());
  const find = search("搜索服务", (text) => { filter = text.toLowerCase(); draw(); });
  win.tools([segmented([["main", "常用"], ["failed", "有问题"], ["all", "全部"]], show, (v) => { show = v; draw(); })], [tool("新建服务", "plus", create), tool("刷新", "refresh-cw", () => load()), find]);

  function draw() {
    const rows = units.filter((u) => (!filter || `${u.name} ${u.description}`.toLowerCase().includes(filter)) && (filter || show === "all" || (show === "failed" ? u.active === "failed" || u.active === "activating" : (u.active !== "inactive" || u.enabled === "enabled" || u.enabled === "disabled") && !/^(systemd-|user@|user-runtime|getty@|serial-getty|modprobe@|dbus-org)/.test(u.name))));
    list.set(rows);
    const bad = units.filter((u) => u.active === "failed").length;
    win.title("服务", `${units.filter((u) => u.active === "active").length} 个在运行${bad ? `，${bad} 个失败` : ""}`);
  }
  const load = win.every(8000, async () => { try { ({ units } = await desk.call("svc.list", {}, { quiet: true })); if (!list.el.isConnected) mount(holder, list.el); draw(); } catch (error) { if (!units.length) mount(holder, trouble(error, load)); } });

  async function pick(unit) {
    shown = unit?.name || null;
    if (!unit) { detail.hidden = true; return; }
    detail.hidden = false;
    const name = unit.name, on = unit.active === "active" || unit.active === "activating";
    const head = el("header", {}, dot(stateOf(unit)[0]), el("b", {}, short(name)), el("span", { class: "grow" }), button(on ? "停止" : "启动", on ? "square" : "play", () => act(unit, on ? "stop" : "start")), button("重启", "rotate-cw", () => act(unit, "restart")), button("日志", "file-text", () => shell.open("logs", { unit: name })), tool("更多", "ellipsis", (e) => menuUnder(e.currentTarget, actions(unit))));
    const facts = el("div", { class: "sd-pairs" }), text = el("pre", {});
    mount(detail, head, el("p", {}, unit.description), facts);
    try {
      const answer = await desk.call("svc.show", { name }, { quiet: true });
      if (shown !== name) return;
      const f = answer.facts, number = (v) => (/^\d+$/.test(v) && Number(v) < 2 ** 60 ? Number(v) : null);
      mount(facts, [["进程", f.MainPID && f.MainPID !== "0" ? f.MainPID : ""], ["内存", number(f.MemoryCurrent) ? bytes(number(f.MemoryCurrent)) : ""], ["已用 CPU", number(f.CPUUsageNSec) ? `${(number(f.CPUUsageNSec) / 1e9).toFixed(1)} 秒` : ""], ["启动于", on ? f.ActiveEnterTimestamp : ""], ["自动重启过", f.NRestarts && f.NRestarts !== "0" ? `${f.NRestarts} 次` : ""], ["用户", f.User], ["结果", f.Result && f.Result !== "success" ? f.Result : ""], ["文件", f.FragmentPath]].filter(([, v]) => v).map(([k, v]) => [el("span", {}, k), el("b", {}, v)]));
      text.textContent = answer.text.trim();
      detail.append(el("details", {}, el("summary", {}, "配置文件"), text));
    } catch { /* the row above still says the state */ }
  }
  const actions = (u) => [
    { label: "启动", icon: "play", disabled: u.active === "active", run: () => act(u, "start") }, { label: "停止", icon: "square", disabled: u.active === "inactive", run: () => act(u, "stop") }, { label: "重启", icon: "rotate-cw", run: () => act(u, "restart") }, { label: "重新载入配置", run: () => act(u, "reload") }, "-",
    u.enabled === "enabled" ? { label: "取消开机启动", run: () => act(u, "disable") } : { label: "开机启动", disabled: !["disabled", "enabled"].includes(u.enabled), run: () => act(u, "enable") }, u.enabled === "masked" ? { label: "取消屏蔽", run: () => act(u, "unmask") } : { label: "屏蔽（不许任何程序启动它）", run: () => act(u, "mask") }, u.active === "failed" ? { label: "清除失败状态", run: () => act(u, "reset-failed") } : null, "-",
    { label: "查看日志", icon: "file-text", run: () => shell.open("logs", { unit: u.name }) }, { label: "编辑配置文件", icon: "pencil", run: () => edit(u) }, "-", { label: "删除这个服务…", icon: "trash-2", danger: true, run: () => remove(u) }];
  const WORDS = { start: "已启动", stop: "已停止", restart: "已重启", reload: "已重新载入", enable: "已设为开机启动", disable: "已取消开机启动", mask: "已屏蔽", unmask: "已取消屏蔽", "reset-failed": "已清除" };
  async function act(u, action) {
    if (["stop", "mask"].includes(action) || (action === "restart" && /^(ssh|sshd|docker|network|systemd-networkd|NetworkManager)/.test(u.name))) {
      const ssh = /^sshd?\./.test(u.name);
      if (!await confirm(win, { title: `${{ stop: "停止", mask: "屏蔽", restart: "重启" }[action]}“${short(u.name)}”？`, text: ssh ? "SSH 登录会受影响。" : /docker/.test(u.name) ? "上面的容器也会停下。" : "用到它的程序会受影响。", command: `systemctl ${action} ${u.name}`, ok: { stop: "停止", mask: "屏蔽", restart: "重启" }[action], danger: true })) return;
    }
    try { await desk.call("svc.act", { name: u.name, action }); toast(`${short(u.name)}：${WORDS[action]}`); } catch (error) { if (error.code !== "cancelled") await confirm(win, { title: `“${short(u.name)}”没有成功`, command: error.message, ok: "知道了" }); }
    await load();
    const now = units.find((x) => x.name === u.name);
    if (now && shown === u.name) pick(now);
  }
  async function edit(u) { const { facts } = await desk.call("svc.show", { name: u.name }).catch(() => ({ facts: {} })); if (facts.FragmentPath) { shell.openFile(facts.FragmentPath); toast("保存后重启这个服务才会生效", { type: "info" }); } }
  async function remove(u) { if (await confirm(win, { title: `删除服务“${short(u.name)}”？`, text: "先停止它，再删除 /etc/systemd/system 里的配置文件。软件包自带的服务不能在这里删除。", ok: "删除", danger: true }) && await attempt(() => desk.call("svc.remove", { name: u.name }), "已删除")) { pick(null); load(); } }
  async function create() {
    const v = await form(win, { title: "新建服务", text: "让一个程序一直运行：开机启动，退出后自动重启。", wide: true, ok: "新建并启动", fields: [{ name: "name", label: "名称", required: true, placeholder: "my-app", mono: true }, { name: "description", label: "说明" }, { name: "exec", label: "启动命令", required: true, mono: true, placeholder: "/usr/bin/node /srv/app/index.js", hint: "从程序的完整路径写起" }, { name: "cwd", label: "运行目录", mono: true, placeholder: "/srv/app" }, { name: "user", label: "用哪个用户运行", value: shell.facts.user === "root" ? "" : shell.facts.user, placeholder: "留空是 root" }, { name: "restart", label: "退出后", type: "select", value: "always", options: [["always", "总是重启"], ["on-failure", "出错才重启"], ["no", "不重启"]] }, { name: "env", label: "环境变量（每行一个 名称=值）", type: "textarea", mono: true }],
      submit: (values) => desk.call("svc.create", values) });
    if (v) { toast(`${v.name} 已启动`); await load(); list.select([v.name]); }
  }
  win.receive = (next) => { if (next.name) { find.input.value = short(next.name); filter = short(next.name).toLowerCase(); draw(); list.select([next.name]); } };
  if (args.name) win.receive(args);
}
