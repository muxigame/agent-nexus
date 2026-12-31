// 磁盘: disks and partitions, how full they are, and which folders take the space.
import { attempt, button, bytes, confirm, el, form, icon, meter, mount, sidebar, toast, tool, trouble } from "/ui/sd-kit.js";

export function open(win, args, shell) {
  const { desk } = shell;
  let page = args.path ? "usage" : "disks", path = args.path || "/", root = false, ticket = 0;
  const side = sidebar(win, [["", [{ id: "disks", label: "磁盘", icon: "hard-drive" }, { id: "usage", label: "占用分析", icon: "search" }]]], (id) => { page = id; load(); });
  const load = () => { side.mark(page); mount(side.main, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }), page === "usage" ? el("p", {}, `正在统计 ${path}…`) : null)); (page === "disks" ? disks() : usage()).catch((error) => mount(side.main, trouble(error, load))); };
  async function disks() {
    win.title("磁盘"); win.tools([], [tool("刷新", "refresh-cw", load)]);
    const a = await desk.call("disk.list");
    if (page !== "disks") return;
    const space = new Map(a.space.map((s) => [s.device, s]));
    const flat = (d, depth = 0) => [{ ...d, depth }, ...(d.children || []).flatMap((c) => flat(c, depth + 1))];
    mount(side.main, el("div", { class: "sd-pane" }, a.disks.map((d) => el("section", { class: "sd-group" }, el("h3", {}, `${d.name}　${bytes(Number(d.size))}`, el("small", {}, [d.model?.trim(), d.rota === true || d.rota === "1" ? "机械硬盘" : "固态硬盘"].filter(Boolean).join("，"))),
      el("div", { class: "sd-rows" }, flat(d).filter((p) => p.depth || !d.children?.length).map((p) => { const s = [...space.values()].find((x) => x.device === p.path || (p.mountpoint && x.path === p.mountpoint));
        return el("div", { class: "sd-row" }, icon("hard-drive", { size: 20 }), el("div", { class: "sd-row-text" }, el("b", {}, p.mountpoint || p.label || p.name), el("span", {}, [p.path, p.fstype, s ? `已用 ${bytes(s.used)}，剩余 ${bytes(s.free)}` : bytes(Number(p.size))].filter(Boolean).join("　")), s ? meter(100 * s.used / (s.used + s.free || 1)) : null),
          el("div", { class: "sd-row-control" }, s ? button("分析", "search", () => { page = "usage"; path = s.path; load(); }) : null, p.mountpoint && !["/", "/boot", "/boot/efi", "[SWAP]"].includes(p.mountpoint) ? button("卸载", "", () => off(p)) : !p.mountpoint && p.fstype && !/swap|LVM|crypto|raid/i.test(p.fstype) ? button("挂载…", "", () => on(p)) : null)); }))))));
  }
  async function on(p) { const v = await form(win, { title: `挂载 ${p.path}`, text: `${p.fstype}，${bytes(Number(p.size))}`, fields: [{ name: "path", label: "挂载到", mono: true, required: true, value: `/mnt/${p.label || p.name}` }, { name: "keep", label: "开机自动挂载", type: "switch", value: true }], ok: "挂载", submit: (x) => desk.call("disk.mount", { device: p.path, path: x.path, keep: x.keep }) }); if (v) { toast("已挂载"); load(); } }
  async function off(p) { if (await confirm(win, { title: `卸载 ${p.mountpoint}？`, text: "正在用里面文件的程序会出错。", command: `umount ${p.path}`, ok: "卸载", danger: true }) && await attempt(() => desk.call("disk.mount", { device: p.path, off: true }), "已卸载")) load(); }
  async function usage() {
    const mine = ++ticket, here = path;
    win.title("占用分析", here); win.tools([tool("上一级", "chevron-left", () => { if (path !== "/") { path = path.replace(/\/[^/]*$/, "") || "/"; load(); } })], [tool(root ? "已包括需要管理员的文件夹" : "包括需要管理员的文件夹", "shield-check", () => { root = !root; load(); }, root ? "on" : ""), button("在文件里打开", "folder", () => shell.open("files", { path }))]);
    const a = await desk.call("disk.usage", { path: here, root });
    if (mine !== ticket || page !== "usage") return;
    const top = a.entries[0]?.size || 1;
    mount(side.main, el("div", { class: "sd-pane" }, el("div", { class: "sd-usage-head" }, el("b", {}, bytes(a.total)), a.partial && !root ? el("span", {}, "有些文件夹没有权限读，没有算进来") : null), el("div", { class: "sd-usage" }, a.entries.filter((e) => e.size > 4096).slice(0, 80).map((e) => el("button", { type: "button", disabled: e.file, onclick: () => { path = e.path; load(); } }, icon(e.file ? "file-text" : "folder", { size: 16 }), el("span", { class: "truncate" }, e.path.split("/").pop()), el("i", {}, el("i", { style: { transform: `scaleX(${e.size / top})` } })), el("b", {}, bytes(e.size)), el("small", {}, `${Math.round(100 * e.size / (a.total || 1))}%`))))));
  }
  win.receive = (next) => { if (next.path) { page = "usage"; path = next.path; load(); } };
  load();
}
