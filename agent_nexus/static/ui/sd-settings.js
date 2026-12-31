// 设置: the machine's name, time, DNS, swap and power; and how this desktop looks.
import { crossfade, setStyle, setTheme, styleMode, themeMode, STYLES, THEMES } from "/ui/ui.js";
import { attempt, button, bytes, confirm, copy, el, follow, form, group, mount, segmented, sidebar, span, toast, toggle, trouble } from "/ui/sd-kit.js";
import { WALLPAPERS } from "/ui/sd-shell.js";

export function open(win, args, shell) {
  const { desk } = shell;
  const VIRTUAL = { kvm: "KVM 虚拟机", vmware: "VMware 虚拟机", microsoft: "Hyper-V 虚拟机", xen: "Xen 虚拟机", oracle: "VirtualBox 虚拟机", docker: "Docker 容器", lxc: "LXC 容器", wsl: "WSL" };
  let page = args.page || "about", data = null, stop = null;
  const side = sidebar(win, [["", [{ id: "about", label: "关于", icon: "info" }, { id: "look", label: "外观与壁纸", icon: "image" }]], ["系统", [{ id: "time", label: "日期与时间", icon: "clock" }, { id: "network", label: "网络与 DNS", icon: "globe" }, { id: "memory", label: "交换空间", icon: "activity" }, { id: "power", label: "电源", icon: "power" }]], ["更多", [{ id: ">disks", label: "磁盘", icon: "hard-drive" }, { id: ">ssh", label: "SSH 登录", icon: "key-round" }, { id: ">firewall", label: "防火墙与端口", icon: "shield-check" }, { id: ">history", label: "操作记录", icon: "history" }]]], (id) => { if (id[0] === ">") { side.mark(page); shell.open(id.slice(1)); return; } page = id; draw(); });
  win.onClose(() => stop?.());
  const pane = (...parts) => mount(side.main, el("div", { class: "sd-pane" }, parts));
  const text = (value) => el("b", {}, value);
  const set = async (what, value, done = "已修改") => { const ok = await attempt(async () => { await follow(win, desk, await desk.call("sys.set", { what, value })); }, done); await load(); return ok; };
  const PAGES = {
    about() {
      const f = shell.facts, up = text("");
      pane(el("div", { class: "sd-about" }, el("div", { class: "sd-about-mark" }, shell.appIcon("monitor", 64)), el("div", {}, el("h2", {}, f.hostname || "…"), el("p", {}, f.os || ""))), f.reboot_needed ? el("div", { class: "sd-note warn" }, "有更新要重新启动后才生效。", button("重新启动…", "", () => shell.power("reboot"))) : null,
        group("", [["设备名称", "", [text(f.hostname), button("修改", "", async () => { const v = await form(win, { title: "设备名称", fields: [{ name: "name", label: "主机名", mono: true, required: true, value: f.hostname, hint: "字母、数字、连字符" }], ok: "修改", submit: (x) => desk.call("sys.set", { what: "hostname", value: x.name.trim() }) }); if (v) { toast("已修改"); await shell.refreshFacts(); draw(); } })]], ["处理器", "", text(`${f.cpu || ""} × ${f.cores}`)], ["内存", "", text(f.memory ? bytes(f.memory) : "")], ["内核", "", text(`${f.kernel || ""} ${f.arch || ""}`)], ["类型", "", text(VIRTUAL[f.virtual] || (f.virtual ? f.virtual : f.product || "物理机"))], ["已运行", "", up], ["登录账户", "", text(`${f.user || ""}${f.admin === "root" ? "（管理员）" : f.admin === "sudo" ? "（可以用 sudo）" : ""}`)]]));
      stop = desk.stats((s) => { up.textContent = span(s.at(-1).raw.uptime); }, 5000);
    },
    look() {
      const now = shell.prefs.wallpaper;
      const tile = (id, label, extra = {}) => el("button", { type: "button", class: `sd-paper ${now === id ? "on" : ""}`, onclick: () => { shell.setPrefs({ wallpaper: id }); draw(); } }, el("div", { class: "sd-wall", "data-wall": id || document.documentElement.dataset.style, ...extra }), el("span", {}, label));
      const own = (() => { try { return localStorage.getItem(shell.wallKey); } catch { return null; } })();
      pane(group("风格", [["桌面风格", "窗口、任务栏和动画都会跟着变", segmented(STYLES.map(([v, l]) => [v, l.replace(/（.*/, "")]), styleMode(), (v) => crossfade(() => setStyle(v)))], ["明暗", "", segmented(THEMES, themeMode(), (v) => crossfade(() => setTheme(v)))]]), el("section", { class: "sd-group" }, el("h3", {}, "壁纸"), el("div", { class: "sd-papers" }, WALLPAPERS.map(([id, label]) => tile(id, label)), own ? tile("own", "我的图片", { style: { backgroundImage: `url("${own}")` } }) : null, el("button", { type: "button", class: "sd-paper add", onclick: ownPicture }, el("div", { class: "sd-wall-add" }, "＋"), el("span", {}, "选择图片…")))));
    },
    time() {
      const clock = text(""), draw_ = () => { clock.textContent = new Date().toLocaleString("zh-CN", data.timezone ? { timeZone: data.timezone } : {}); }; draw_();
      const timer = setInterval(draw_, 1000); stop = () => clearInterval(timer);
      pane(group("日期与时间", [["现在", "", clock], ["时区", "", [text(data.timezone || "未知"), button("修改", "", zone)]], ["自动校准时间", data.ntp ? (data.synced ? "已经和时间服务器同步" : "正在同步") : "", toggle(data.ntp, (on) => set("ntp", on), "自动校准时间")]]));
    },
    network() {
      const f = shell.facts;
      pane(group("地址", (f.addresses || []).map((a) => [a.name, a.family === "inet6" ? "IPv6" : "IPv4", [el("code", { class: "sd-mono" }, a.address), button("复制", "", () => copy(a.address))]])), group("DNS", [["域名服务器", "", [text(data.dns.join("，") || "没有"), button("修改", "", async () => { const v = await form(win, { title: "域名服务器", text: "改错会导致这台设备打不开网址，但不影响这个桌面的连接。", fields: [{ name: "dns", label: "地址（每行一个，留空恢复默认）", type: "textarea", mono: true, value: data.dns.join("\n") }], ok: "修改" }); if (v) set("dns", v.dns.split(/[\s,，]+/).filter(Boolean)); })]]]));
    },
    memory() {
      const total = data.swaps.reduce((n, s) => n + s.size, 0), used = data.swaps.reduce((n, s) => n + s.used, 0);
      pane(group("交换空间", [["现在", data.swaps.map((s) => s.path).join("，"), text(total ? `${bytes(total)}，已用 ${bytes(used)}` : "没有")], ["交换文件的大小", "内存不够时用磁盘顶上；建在 /swapfile", button("修改…", "", async () => { const v = await form(win, { title: "交换文件的大小", fields: [{ name: "mb", label: "大小", type: "select", value: "2048", options: [["0", "关闭"], ["1024", "1 GB"], ["2048", "2 GB"], ["4096", "4 GB"], ["8192", "8 GB"], ["16384", "16 GB"]] }], ok: "修改" }); if (v) set("swap", Number(v.mb)); })], ["使用倾向", "数字越大越早用交换空间，服务器常用 10", [text(data.swappiness), button("修改", "", async () => { const v = await form(win, { title: "使用倾向（0–100）", fields: [{ name: "n", label: "swappiness", type: "number", value: data.swappiness, required: true }], ok: "修改" }); if (v) set("swappiness", Number(v.n)); })]]]));
    },
    power() { pane(group("电源", [["重新启动", "服务会中断，完成后这个桌面自动重新连接", button("重新启动…", "rotate-cw", () => shell.power("reboot"))], ["关机", "关机后无法从这里再打开它", button("关机…", "power", () => shell.power("off"), "btn-danger")]])); },
  };
  async function zone() { const { zones } = await desk.call("sys.timezones"); const v = await form(win, { title: "时区", fields: [{ name: "zone", label: "时区", required: true, value: data.timezone, list: zones, hint: "例如 Asia/Shanghai" }], ok: "修改", submit: async (x) => { if (!zones.includes(x.zone)) throw new Error("没有这个时区"); await desk.call("sys.set", { what: "timezone", value: x.zone }); } }); if (v) { toast("已修改"); await shell.refreshFacts(); load(); } }
  function ownPicture() {
    const input = el("input", { type: "file", accept: "image/*", onchange: async () => {
      const file = input.files[0];
      if (!file) return;
      try {
        const bitmap = await createImageBitmap(file), scale = Math.min(1, 1920 / bitmap.width), canvas = el("canvas", { width: Math.round(bitmap.width * scale), height: Math.round(bitmap.height * scale) });
        canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
        localStorage.setItem(shell.wallKey, canvas.toDataURL("image/jpeg", .82));
        shell.setPrefs({ wallpaper: "own" }); draw();
      } catch { toast("这张图片用不了，换一张试试", { type: "bad" }); }
    } });
    input.click();
  }
  async function load() { try { data = await desk.call("sys.settings"); draw(); } catch (error) { if (!data) mount(side.main, trouble(error, load)); } }
  function draw() { stop?.(); stop = null; side.mark(page); win.title("设置"); if (["about", "look", "power"].includes(page) || data) PAGES[page](); else load(); }
  win.facts = () => { if (page === "about") draw(); };
  win.receive = (next) => { if (next.page) { page = next.page; draw(); } };
  win.state = () => ({ page });
  const off = shell.onLook(() => { if (page === "look") draw(); });
  win.onClose(off);
  draw();
}
