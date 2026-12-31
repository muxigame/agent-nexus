// 防火墙与端口: ufw's rules, and what listens on this machine.
import { attempt, blank, button, confirm, el, form, mount, search, segmented, table, toast, toggle, tool, trouble } from "/ui/sd-kit.js";

const VERB = { ALLOW: "允许", DENY: "拒绝", REJECT: "拒绝并告知", LIMIT: "限制次数" };
const open_ = (address) => ["0.0.0.0", "::", "*"].includes(address);

export function open(win, args, shell) {
  const { desk } = shell;
  let page = "ports", data = null, filter = "", root = false;
  const holder = el("div", { class: "sd-hold" });
  mount(win.body, holder);
  const pages = segmented([["ports", "端口"], ["rules", "防火墙规则"]], page, (v) => { page = v; load(); });
  const ports = table({ columns: [{ key: "port", label: "端口", width: "80px", align: "end", sort: (p) => p.port }, { key: "proto", label: "协议", width: "70px", render: (p) => p.proto.toUpperCase() }, { key: "program", label: "程序", width: "minmax(110px,1fr)", sort: (p) => p.program, render: (p) => p.program || "（需要管理员）" }, { key: "address", label: "监听地址", width: "minmax(110px,1fr)", from: 420, render: (p) => p.address }, { key: "who", label: "谁能连", width: "120px", sort: (p) => (open_(p.address) ? 0 : 1), render: (p) => (open_(p.address) ? "所有网络" : /^(127\.|::1)/.test(p.address) ? "只有本机" : "指定地址") }],
    id: (p) => `${p.proto}${p.address}${p.port}${p.pid}`, sort: { key: "port", down: false }, empty: "没有监听的端口", menu: ([p]) => (p ? [{ label: "放行这个端口…", icon: "plus", run: () => add(p) }, { label: "在监视器里找到这个进程", icon: "activity", disabled: !p.pid, run: () => shell.open("monitor", { page: "processes", find: String(p.pid) }) }] : []) });
  const rules = table({ columns: [{ key: "to", label: "端口", width: "minmax(120px,1fr)", render: (r) => r.to }, { key: "action", label: "动作", width: "100px", render: (r) => VERB[r.action] || r.action }, { key: "from", label: "来源", width: "minmax(120px,1fr)", render: (r) => (r.from.startsWith("Anywhere") ? "任何地方" : r.from) }, { key: "note", label: "备注", from: 480, render: (r) => r.note }], id: (r) => r.number, empty: "没有规则", onSelect: tools, menu: ([r]) => (r ? [{ label: "删除…", icon: "trash-2", danger: true, run: () => remove(r) }] : [{ label: "添加规则…", icon: "plus", run: () => add() }]) });
  win.onClose(() => { ports.dispose(); rules.dispose(); });
  const find = search("端口或程序", (text) => { filter = text.toLowerCase(); show(); });
  function tools() {
    if (page === "ports") { win.tools([pages], [tool(root ? "已显示全部程序" : "显示全部程序的名字", "shield-check", () => { root = !root; load(); }, root ? "on" : ""), tool("刷新", "refresh-cw", load), find]); return; }
    const [r] = rules.selection;
    win.tools([pages], data?.available ? [r ? button("删除", "trash-2", () => remove(r)) : null, button("添加规则", "plus", () => add(), "btn-primary"), el("span", { class: "sd-state" }, "防火墙", toggle(data.on, flip, "防火墙"))].filter(Boolean) : []);
  }
  function show() { if (page === "ports" && data?.ports) ports.set(data.ports.filter((p) => !filter || `${p.port} ${p.program} ${p.address}`.toLowerCase().includes(filter))); }
  async function load() {
    const mine = page;
    try {
      if (mine === "ports") { data = await desk.call("net.ports", { root }); if (page !== mine) return; mount(holder, ports.el); show(); win.title("防火墙与端口", `${data.ports.length} 个监听的端口`); }
      else { data = await desk.call("fw.show"); if (page !== mine) return; if (data.available) { mount(holder, data.on ? null : el("div", { class: "sd-note" }, "防火墙没有打开，下面的规则现在不起作用。"), rules.el); rules.set(data.rules); } else mount(holder, blank("shield-check", "这台设备没有安装 ufw 防火墙", "", button("去应用中心安装", "download", () => shell.open("store", { find: "ufw" }), "btn-primary"))); win.title("防火墙与端口", data.available ? (data.on ? `已打开，${data.rules.length} 条规则` : "没有打开") : ""); }
    } catch (error) { root = false; if (page === mine) mount(holder, trouble(error, load)); }
    tools();
  }
  async function flip(on) {
    if (!await confirm(win, on ? { title: "打开防火墙？", text: "会先放行 SSH 端口。其他没有放行的端口从外面就连不上了，请先为网站等服务添加规则。", command: "ufw enable", ok: "打开" } : { title: "关闭防火墙？", text: "所有监听的端口都会对外开放（云服务商的安全组仍然有效）。", command: "ufw disable", ok: "关闭", danger: true })) return false;
    const ok = await attempt(() => desk.call("fw.set", { action: on ? "on" : "off" }), on ? "防火墙已打开" : "防火墙已关闭");
    load();
    return ok;
  }
  async function add(p = null) {
    const v = await form(win, { title: "添加规则", ok: "添加", wide: true, fields: [{ name: "verb", label: "动作", type: "select", value: "allow", options: [["allow", "允许"], ["deny", "拒绝"], ["limit", "允许，但限制次数（防暴力破解）"]] }, { name: "port", label: "端口", mono: true, value: p ? String(p.port) : "", placeholder: "80、8000:8100 或 80,443" }, { name: "proto", label: "协议", type: "select", value: p?.proto || "tcp", options: [["tcp", "TCP"], ["udp", "UDP"], ["", "TCP 和 UDP"]] }, { name: "source", label: "来源地址", mono: true, placeholder: "留空是任何地方，例如 203.0.113.0/24" }, { name: "note", label: "备注" }], submit: (x) => desk.call("fw.set", { action: "add", ...x }) });
    if (v) { toast("规则已添加"); page = "rules"; pages.set(page); load(); }
  }
  async function remove(r) { const ssh = /^22(\/|$)/.test(r.to) && r.action === "ALLOW"; if (await confirm(win, { title: "删除这条规则？", text: ssh ? "这条规则放行 SSH，删除后可能无法再用 SSH 登录。" : "", command: `ufw delete ${r.number}\n${r.to}  ${r.action}  ${r.from}`, ok: "删除", danger: true }) && await attempt(() => desk.call("fw.set", { action: "remove", number: r.number, to: r.to, was: r.action, from: r.from }), "已删除")) load(); }
  tools(); load();
}
