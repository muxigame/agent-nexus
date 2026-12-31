// 日志: the journal as it is written, and the log files under /var/log.
import { attempt, button, bytes, copy, el, form, icon, mount, search, segmented, sidebar, toast, tool, trouble, when } from "/ui/sd-kit.js";

const LEVEL = ["紧急", "警报", "严重", "错误", "警告", "提示", "信息", "调试"];
const KEPT = 3000;

export function open(win, args, shell) {
  const { desk } = shell;
  let source = { unit: args.unit || "" }, level = "all", since = "", find = "", root = false, cursor = "", offset = null, following = true, ticket = 0, files = [], units = [];
  const lines = el("div", { class: "sd-log", tabindex: "0" }), jump = button("回到最新", "chevron-down", () => { following = true; bottom(); }, "sd-latest"), note = el("div", { class: "sd-status-line" });
  jump.hidden = true;
  const side = sidebar(win, sections(), pick);
  mount(side.main, el("div", { class: "sd-hold" }, lines, jump), note);
  const levels = segmented([["all", "全部"], ["warning", "警告以上"], ["error", "只看错误"]], level, (v) => { level = v; restart(); });
  const time = el("select", { class: "select", "aria-label": "时间", onchange: () => { since = time.value; restart(); } }, [["", "最近"], ["hour", "1 小时内"], ["day", "1 天内"], ["week", "7 天内"]].map(([v, label]) => el("option", { value: v }, label)));
  const box = search("搜索内容", (text) => { find = text; restart(); });
  function tools() { win.tools([levels, time], [tool("复制显示的内容", "copy", () => copy(lines.innerText)), tool("占用空间", "hard-drive", trim), box]); levels.hidden = time.hidden = !!source.file; }
  function sections() {
    const services = [...new Set([...(args.unit ? [args.unit] : []), ...units.filter((u) => u.active !== "inactive" && !/^(systemd-|user|getty|modprobe)/.test(u.name)).map((u) => u.name)])];
    return [["系统", [{ id: "", label: "全部日志", icon: "history" }, { id: "kernel", label: "内核", icon: "cpu" }]], ["服务", services.map((u) => ({ id: `unit:${u}`, label: u.replace(".service", ""), icon: "settings" }))], ["文件", files.map((f) => ({ id: `file:${f.path}`, label: f.path.replace("/var/log/", ""), icon: "file-text" }))]];
  }
  function pick(id) { source = id.startsWith("unit:") ? { unit: id.slice(5) } : id.startsWith("file:") ? { file: id.slice(5) } : id === "kernel" ? { kernel: true } : {}; tools(); restart(); }
  lines.addEventListener("scroll", () => { following = lines.scrollHeight - lines.scrollTop - lines.clientHeight < 30; jump.hidden = following; });
  const bottom = () => { lines.scrollTop = lines.scrollHeight; };

  const row = (e) => el("div", { class: `sd-log-row l${e.level}`, title: `${when(e.at, true)}　${LEVEL[e.level] || ""}　${e.unit || e.from}${e.pid ? `[${e.pid}]` : ""}` }, el("time", {}, when(e.at, true).slice(5)), source.unit ? null : el("b", {}, e.from || e.unit), el("span", {}, e.message));
  function add(nodes, fresh) {
    if (fresh) mount(lines, nodes.length ? nodes : el("p", { class: "sd-empty-line" }, "没有日志")); else if (nodes.length) { lines.querySelector(".sd-empty-line")?.remove(); lines.append(...nodes); while (lines.childElementCount > KEPT) lines.firstChild.remove(); }
    if (nodes.length && following) bottom();
  }
  async function read(fresh) {
    const mine = ticket;
    if (source.file) {
      const a = await desk.call("fs.tail", { path: source.file, offset: fresh ? null : offset, root }, { quiet: !fresh });
      if (mine !== ticket) return;
      offset = a.offset;
      const wanted = a.text.split("\n").filter((l) => l && (!find || l.toLowerCase().includes(find.toLowerCase())));
      add(wanted.map((l) => el("div", { class: `sd-log-row file ${/\b(error|fatal|crit|panic|fail(ed|ure)?)\b/i.test(l) ? "l3" : /\bwarn/i.test(l) ? "l4" : ""}` }, el("span", {}, l))), fresh || a.fresh);
      mount(note, `${source.file}　${bytes(a.size)}`);
      return;
    }
    const a = await desk.call("log.read", { ...(fresh ? { since } : { cursor }), unit: source.unit || undefined, kernel: source.kernel, level, find, root }, { quiet: !fresh });
    if (mine !== ticket) return;
    if (a.entries.length) cursor = a.entries.at(-1).cursor;
    add(a.entries.map(row), fresh);
    mount(note, a.limited && !root ? [icon("lock", { size: 13 }), "只有这个账户自己的日志", button("看全部", "", () => { root = true; restart(); }, "btn-ghost")] : `${lines.childElementCount} 行${following ? "，实时更新" : ""}`);
  }
  let state = "new";
  async function restart() { ticket += 1; state = "new"; cursor = ""; offset = null; following = true; mount(lines, el("div", { class: "sd-loading" }, el("span", { class: "spinner" }))); win.title("日志", source.file || source.unit || (source.kernel ? "内核" : "")); await loop(); }
  const loop = win.every(2000, async () => {
    if (state === "bad") return;
    try { const fresh = state === "new"; if (!fresh && !source.file && !cursor) { state = "new"; } await read(state === "new"); state = "live"; }
    catch (error) {
      if (error.code === "permission" && !root) { root = true; state = "new"; try { await read(true); state = "live"; return; } catch (again) { error = again; } root = false; }
      if (state === "new" || error.code !== "offline") { state = "bad"; mount(lines, trouble(error, restart)); }
    }
  });
  async function trim() {
    const { text } = await desk.call("log.size", {}, { quiet: true }).catch(() => ({ text: "" })), size = /take up ([\d.]+\w)/.exec(text)?.[1];
    const v = await form(win, { title: "日志占用的空间", text: size ? `系统日志现在占 ${size}。` : text, fields: [{ name: "mb", label: "只保留最近的", type: "select", value: "500", options: [["200", "200 MB"], ["500", "500 MB"], ["1000", "1 GB"], ["4000", "4 GB"]] }], ok: "清理更早的", danger: true });
    if (v) attempt(() => desk.call("log.trim", { mb: Number(v.mb) }), "已清理");
  }
  win.receive = (next) => { if (next.unit !== undefined) { args.unit = next.unit; side.draw(sections()); side.pick(next.unit ? `unit:${next.unit}` : ""); } };
  win.state = () => ({ unit: source.unit || "" });
  tools(); side.mark(source.unit ? `unit:${source.unit}` : ""); restart();
  Promise.all([desk.call("svc.list", {}, { quiet: true }), desk.call("fs.logs", {}, { quiet: true })]).then(([a, b]) => { units = a.units; files = b.files; side.draw(sections()); side.mark(side.current); }).catch(() => {});
}
