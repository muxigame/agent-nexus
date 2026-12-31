// 网站: nginx's sites -- make one, switch it off, give it a certificate, edit its file.
import { attempt, blank, button, confirm, dot, el, follow, form, menuUnder, mount, table, toast, toggle, tool, trouble } from "/ui/sd-kit.js";

export function open(win, args, shell) {
  const { desk } = shell;
  let data = null;
  const holder = el("div", { class: "sd-hold" });
  mount(win.body, holder);
  const list = table({ height: 44, columns: [{ key: "on", label: "", width: "58px", render: (s) => toggle(s.on, (on) => flip(s, on), "启用") }, { key: "name", label: "网站", width: "minmax(150px,1fr)", sort: (s) => s.name, render: (s) => (s.names.filter((n) => n !== "_").join("，") || s.name) },
    { key: "to", label: "内容", width: "minmax(0,1.2fr)", render: (s) => (s.proxy ? `转发到 ${s.proxy}` : s.root || "") }, { key: "listen", label: "端口", width: "90px", from: 560, render: (s) => [...new Set(s.listen.map((l) => l.replace(/^\[::\]:/, "").split(" ")[0]))].join("，") }, { key: "tls", label: "HTTPS", width: "76px", render: (s) => (s.tls ? "已启用" : "") }],
  id: (s) => s.path, sort: { key: "name", down: false }, empty: "还没有网站", onOpen: edit, onSelect: tools, menu: ([s]) => (s ? actions(s) : [{ label: "新建网站…", icon: "plus", run: create }]) });
  win.onClose(() => list.dispose());
  const actions = (s) => [{ label: "在浏览器里打开", icon: "external-link", disabled: !s.names.length, run: () => window.open(`${s.tls ? "https" : "http"}://${s.names[0]}`, "_blank", "noopener") }, { label: "编辑配置", icon: "pencil", run: () => edit(s) }, s.root ? { label: "打开网站目录", icon: "folder", run: () => shell.open("files", { path: s.root }) } : null, { label: "申请 HTTPS 证书…", icon: "lock", run: () => certificate(s) }, "-", { label: "删除…", icon: "trash-2", danger: true, run: () => remove(s) }];
  function tools() {
    const [s] = list.selection;
    win.tools(data?.available ? [el("span", { class: "sd-state" }, dot(data.active ? "ok" : "bad"), data.active ? "Nginx 在运行" : "Nginx 没有运行")] : [], data?.available ? [s ? button("编辑配置", "pencil", () => edit(s)) : null, button("新建网站", "plus", create, "btn-primary"), tool("Nginx", "ellipsis", (e) => menuUnder(e.currentTarget, [{ label: "检查配置", icon: "check", run: test }, { label: "重新载入", icon: "refresh-cw", run: () => service("reload") }, { label: data.active ? "重启 Nginx" : "启动 Nginx", icon: "rotate-cw", run: () => service("restart") }, "-", { label: "编辑 nginx.conf", icon: "pencil", run: () => shell.openFile("/etc/nginx/nginx.conf") }, { label: "访问日志", icon: "file-text", run: () => shell.open("editor", { path: "/var/log/nginx/access.log", root: true }) }, { label: "Nginx 日志", icon: "file-text", run: () => shell.open("logs", { unit: "nginx.service" }) }]))].filter(Boolean) : []);
  }
  async function load() {
    try { data = await desk.call("web.list"); if (data.available) { mount(holder, list.el); list.set(data.sites); } else mount(holder, blank("globe", "这台设备没有安装 Nginx", "", button("去应用中心安装", "download", () => shell.open("store", { find: "nginx" }), "btn-primary"))); win.title("网站", data.version ? `Nginx ${data.version}` : ""); } catch (error) { mount(holder, trouble(error, load)); }
    tools();
  }
  const service = async (action) => { await attempt(() => desk.call("svc.act", { name: "nginx.service", action }), "完成"); load(); };
  const flip = async (s, on) => { const ok = await attempt(() => desk.call("web.switch", { path: s.path, on }), on ? "已启用" : "已停用"); await load(); return ok; };
  function edit(s) { shell.openFile(s.path); }
  async function test() { await attempt(async () => { const a = await desk.call("web.test"); await confirm(win, { title: a.good ? "配置没有问题" : "配置有错误", command: a.text, ok: "知道了" }); }); }
  async function remove(s) { if (await confirm(win, { title: `删除网站“${s.name}”？`, text: "只删除配置，网站目录里的文件会保留；配置会备份到 /var/backups/nginx-sites。", command: `rm ${s.path}`, ok: "删除", danger: true }) && await attempt(() => desk.call("web.remove", { path: s.path }), "已删除")) load(); }
  async function create() {
    const v = await form(win, { title: "新建网站", wide: true, ok: "新建", fields: [{ name: "names", label: "域名", required: true, mono: true, placeholder: "example.com www.example.com", hint: "多个用空格分开；没有域名就写这台设备的 IP" }, { name: "kind", label: "类型", type: "select", value: "static", options: [["static", "静态网页"], ["proxy", "转发到一个程序（反向代理）"], ["php", "PHP"]] }, { name: "root", label: "网站目录", mono: true, value: "/var/www/html", when: (x) => x.kind !== "proxy" }, { name: "target", label: "转发到", mono: true, placeholder: "http://127.0.0.1:3000", when: (x) => x.kind === "proxy" }, { name: "socket", label: "PHP 套接字", mono: true, value: "/run/php/php-fpm.sock", when: (x) => x.kind === "php" }, { name: "port", label: "端口", type: "number", value: "80" }, { name: "spa", label: "单页应用（找不到的地址都交给 index.html）", type: "switch", when: (x) => x.kind === "static" }],
      submit: (x) => desk.call("web.create", { ...x, root: x.kind === "proxy" ? "" : x.root }) });
    if (v) { toast("网站已建好"); load(); }
  }
  async function certificate(s) {
    if (!data.certbot) { if (await confirm(win, { title: "需要先安装 certbot", text: "它从 Let's Encrypt 申请免费证书，并自动续期。", ok: "去安装" })) shell.open("store", { find: "certbot" }); return; }
    const v = await form(win, { title: "申请 HTTPS 证书", text: "向 Let's Encrypt 申请免费证书，之后自动续期，HTTP 会跳到 HTTPS。域名要已经指向这台设备，80 端口要能从外面访问。继续表示同意 Let's Encrypt 的服务条款。", fields: [{ name: "names", label: "域名", mono: true, required: true, value: s.names.filter((n) => n.includes(".") && !/^[\d.]+$/.test(n)).join(" ") }, { name: "mail", label: "邮箱（到期提醒，可不填）", type: "email" }], ok: "同意并申请" });
    if (v) { await attempt(async () => { await follow(win, desk, await desk.call("web.certificate", { names: v.names.split(/[\s,]+/).filter(Boolean), mail: v.mail }), { done: "证书已装好" }); }); load(); }
  }
  load();
}
