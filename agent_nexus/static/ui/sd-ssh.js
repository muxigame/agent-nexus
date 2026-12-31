// SSH 登录: the keys that are let in, how the server lets people in, and who came or tried.
import { attempt, button, confirm, copy, dot, el, form, group, mount, segmented, sidebar, table, toast, toggle, trouble, when } from "/ui/sd-kit.js";

export function open(win, args, shell) {
  const { desk } = shell;
  let page = args.page || "keys", root = false, list = null, show = "ok";
  const side = sidebar(win, [["", [{ id: "keys", label: "公钥", icon: "key-round" }, { id: "rules", label: "登录方式", icon: "shield-check" }, { id: "logins", label: "登录记录", icon: "history" }]]], (id) => { page = id; load(); });
  win.onClose(() => list?.dispose());
  const PAGES = {
    async keys() {
      const a = await desk.call("ssh.show");
      win.tools([], [button("添加公钥", "plus", add, "btn-primary")]);
      mount(side.main, el("div", { class: "sd-pane" }, a.keys.length ? group(`可以登录 ${a.user} 的公钥`, a.keys.map((k) => [k.note || "没有备注", `${k.type.replace("ssh-", "")}　${k.print}`, button("删除", "trash-2", () => remove(k, a.keys.length))])) : group(`可以登录 ${a.user} 的公钥`, [["还没有公钥", "添加你电脑上的公钥（~/.ssh/id_ed25519.pub）后，登录就不用输密码", button("添加", "plus", add)]])));
    },
    async rules() {
      const { config } = await desk.call("ssh.show", { root: true });
      win.tools([], []);
      const set = (what, value, done) => attempt(() => desk.call("ssh.set", { what, value }), done).then((ok) => { load(); return ok; });
      const select = el("select", { class: "select", "aria-label": "root 登录", onchange: () => set("root", select.value, "已修改") }, [["prohibit-password", "只能用公钥"], ["yes", "可以"], ["no", "不可以"]].map(([v, label]) => el("option", { value: v, selected: v === config.permitrootlogin || (v === "prohibit-password" && config.permitrootlogin === "without-password") }, label)));
      mount(side.main, el("div", { class: "sd-pane" }, group("登录方式", [["密码登录", "关掉后只能用公钥登录，暴力破解就没用了", toggle(config.passwordauthentication === "yes", async (on) => { if (!on && !await confirm(win, { title: "关闭密码登录？", text: "之后只能用公钥登录。请先确认你的公钥能用。", ok: "关闭", danger: true })) return false; return set("password", on ? "yes" : "no", on ? "已允许密码登录" : "已关闭密码登录"); }, "密码登录")], ["root 用户", "是否可以直接用 root 登录", select], ["端口", "在 /etc/ssh/sshd_config 里修改，记得先放行新端口", [el("b", {}, config.port || "22"), button("编辑", "pencil", () => shell.openFile("/etc/ssh/sshd_config"))]]])));
    },
    async logins() {
      const a = await desk.call("ssh.logins", { root });
      list?.dispose();
      list = table({ columns: [{ key: "at", label: "时间", width: "150px", sort: (l) => l.at, render: (l) => when(l.at) }, { key: "ok", label: "结果", width: "90px", render: (l) => [dot(l.ok ? "ok" : "bad"), document.createTextNode(l.ok ? "成功" : "失败")] }, { key: "user", label: "用户", width: "minmax(80px,1fr)", sort: (l) => l.user, render: (l) => l.user + (l.unknown ? "（不存在）" : "") }, { key: "from", label: "来自", width: "minmax(120px,1fr)", sort: (l) => l.from, render: (l) => l.from }, { key: "method", label: "方式", width: "90px", from: 520, render: (l) => ({ password: "密码", publickey: "公钥" }[l.method] || l.method) }], id: (l) => `${l.at}${l.from}`, sort: { key: "at", down: true }, empty: "两周内没有记录", menu: ([l]) => (l ? [{ label: "复制地址", icon: "copy", run: () => copy(l.from) }, l.ok ? null : { label: "禁止这个地址…", icon: "x", danger: true, run: () => ban(l) }] : []) });
      const fill = () => list.set(a.logins.filter((l) => show === "all" || (show === "ok") === l.ok)), bad = a.logins.filter((l) => !l.ok).length;
      win.tools([segmented([["ok", "成功"], ["bad", "失败"], ["all", "全部"]], show, (v) => { show = v; fill(); })], root ? [] : [button("管理员记录", "shield-check", () => { root = true; load(); })]);
      mount(side.main, el("div", { class: "sd-note" }, a.online.length ? `现在登录着：${a.online.map((o) => `${o.user}（${o.from || o.tty}）`).join("，")}` : "现在没有人通过 SSH 登录", bad ? `　两周内有 ${bad} 次失败的尝试` : ""), list.el);
      fill();
    },
  };
  async function load() { const mine = page; side.mark(page); mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }))); try { await PAGES[mine](); } catch (error) { root = false; if (mine === page) mount(side.main, trouble(error, load)); } }
  async function add() { const v = await form(win, { title: "添加公钥", wide: true, fields: [{ name: "key", label: "公钥（一整行）", type: "textarea", mono: true, required: true, placeholder: "ssh-ed25519 AAAA… 我的电脑" }], ok: "添加", submit: (x) => desk.call("ssh.key", { add: x.key.trim() }) }); if (v) { toast("已添加"); load(); } }
  async function remove(k, count) { if (await confirm(win, { title: `删除公钥“${k.note || k.print}”？`, text: count === 1 ? "这是最后一把。如果密码登录也关着，就无法再用 SSH 登录了。" : "用这把钥匙的电脑将无法再登录。", ok: "删除", danger: true }) && await attempt(() => desk.call("ssh.key", { remove: k.print }), "已删除")) load(); }
  async function ban(l) { if (await confirm(win, { title: `禁止 ${l.from} 连接这台设备？`, command: `ufw deny from ${l.from}`, ok: "禁止", danger: true })) attempt(() => desk.call("fw.set", { action: "add", verb: "deny", source: l.from, note: "SSH" }), "已禁止"); }
  load();
}
