// 操作记录: what was changed from this desktop, by which device, and whether it worked.
import { attempt, button, dot, el, follow, mount, search, span, table, trouble, when } from "/ui/sd-kit.js";

const WHAT = { "svc.act": "服务", "svc.create": "新建服务", "svc.remove": "删除服务", "sys.signal": "结束进程", "sys.renice": "进程优先级", "sys.set": "系统设置", "sys.power": "电源", "disk.mount": "挂载", "fs.make": "新建文件", "fs.rename": "重命名", "fs.tree": "上传文件夹", "fs.place": "复制或移动", "fs.trash": "移到回收站", "fs.restore": "还原", "fs.empty": "清空回收站", "fs.delete": "彻底删除", "fs.mode": "修改权限", "fs.compress": "压缩", "fs.extract": "解压", "fs.fetch": "从网址下载", "fs.write": "保存文件", "log.trim": "清理日志", "cron.save": "计划任务", "docker.act": "Docker", "docker.run": "新建容器", "docker.pull": "拉取镜像", "docker.prune": "清理 Docker", "docker.compose": "compose", "fw.set": "防火墙", "ssh.key": "SSH 公钥", "ssh.set": "SSH 设置", "web.create": "新建网站", "web.switch": "网站开关", "web.remove": "删除网站", "web.save": "网站配置", "web.certificate": "申请证书", "pkg.act": "软件包", "db.query": "执行 SQL", "db.act": "数据库", "git.act": "Git", "job.stop": "停止任务" };

export function open(win, args, shell) {
  let rows = [], filter = "";
  const holder = el("div", { class: "sd-hold" }), running = el("div", {});  // what still runs, also what an earlier page started
  mount(win.body, running, holder);
  const list = table({ columns: [{ key: "at", label: "时间", width: "150px", sort: (r) => r.at, render: (r) => when(r.at) }, { key: "op", label: "操作", width: "130px", sort: (r) => WHAT[r.op] || r.op, render: (r) => [dot(r.error ? "bad" : "ok"), document.createTextNode(WHAT[r.op] || r.op)] }, { key: "commands", label: "执行的命令", render: (r) => r.commands?.join("；") || "" }, { key: "by", label: "来自", width: "110px", from: 600, render: (r) => r.by || "" }],
    id: (r) => r.at + r.op, sort: { key: "at", down: true }, empty: "还没有记录", onOpen: (r) => { const s = win.sheet([el("h2", {}, WHAT[r.op] || r.op), el("p", {}, `${when(r.at, true)}　${r.by || ""}　${r.ms} 毫秒`), el("pre", { class: "sd-command" }, (r.commands || []).join("\n") || "（没有命令）"), r.error ? el("p", { class: "error-text" }, r.error) : null, el("footer", {}, button("关闭", "", () => s.done(), "btn-primary"))], { wide: true }); } });
  win.onClose(() => list.dispose());
  const show = () => list.set(rows.filter((r) => !filter || JSON.stringify([WHAT[r.op], r]).toLowerCase().includes(filter)));
  win.tools([], [search("搜索", (text) => { filter = text.toLowerCase(); show(); })]);
  function jobs(list) {
    mount(running, list.filter((job) => job.state === "running" || job.state === "stopping").map((job) => el("div", { class: "sd-note" }, el("span", { class: "spinner" }), el("b", {}, job.title), el("span", { class: "grow" }, `已运行 ${span(Date.now() / 1000 - job.started)}`),
      button("查看", "", () => attempt(() => follow(win, shell.desk, { job }))), button("停止", "square", () => attempt(() => shell.desk.call("job.stop", { id: job.id }))))));
  }
  const load = win.every(5000, async () => { shell.desk.call("job.list", {}, { quiet: true }).then((a) => jobs(a.jobs), () => {}); try { rows = (await shell.desk.call("history", {}, { quiet: true })).entries; if (!list.el.isConnected) mount(holder, list.el); show(); } catch (error) { if (!rows.length) mount(holder, trouble(error, load)); } });
}
