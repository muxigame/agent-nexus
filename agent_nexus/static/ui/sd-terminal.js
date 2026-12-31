// 终端: the console's own terminal tabs (terminal.js), living in a window of the desktop.
import { tabWindow } from "/ui/tab-window.js";
import { queueTerminalInput, terminalKind } from "/ui/terminal.js";
import { el, form, menuUnder, mount, quote, tool, toast } from "/ui/sd-kit.js";

const SAVED = "anx.sd.commands";
const starters = [{ name: "磁盘占用", text: "df -h" }, { name: "内存", text: "free -h" }, { name: "最占内存的进程", text: "ps aux --sort=-%mem | head -15" }, { name: "监听的端口", text: "ss -tulpn" }, { name: "最近的错误", text: "journalctl -p err -n 50 --no-pager" }, { name: "登录记录", text: "last -n 20" }];
const commands = () => { try { return JSON.parse(localStorage.getItem(SAVED)) || starters; } catch { return starters; } };
const keep = (list) => localStorage.setItem(SAVED, JSON.stringify(list));

export function open(win, args, shell) {
  const root = el("div", { class: "sd-terminal" });
  mount(win.body, root);
  win.el.classList.add("dark");
  const tabs = tabWindow(root, { kinds: { terminal: terminalKind({ apiFor: () => shell.terminalApi }) }, embedded: true, movable: false, onEmpty: () => win.close() });
  const start = (extra = {}) => tabs.open({ kind: "terminal", device: shell.device, name: shell.facts.hostname || "终端", os: "linux", ...extra });
  function type(text) { queueTerminalInput(shell.device, { text }); start(); }

  win.tools([], [tool("常用命令", "zap", (event) => menuUnder(event.currentTarget, [...commands().map((c) => ({ label: c.name, hint: c.text.length > 26 ? `${c.text.slice(0, 25)}…` : c.text, run: () => type(c.text) })), "-", { label: "添加命令…", icon: "plus", run: add }, { label: "删除命令…", icon: "trash-2", run: drop }]))]);
  async function add() { const v = await form(win, { title: "添加常用命令", fields: [{ name: "name", label: "名称", required: true }, { name: "text", label: "命令", mono: true, required: true }], ok: "添加" }); if (v) { keep([...commands(), v]); toast("已添加"); } }
  async function drop() { const list = commands(), v = await form(win, { title: "删除常用命令", fields: [{ name: "at", label: "命令", type: "select", options: list.map((c, i) => [String(i), c.name]) }], ok: "删除", danger: true }); if (v) keep(list.filter((_, i) => String(i) !== v.at)); }

  win.receive = (next) => { if (next.cwd) type(`cd ${quote(next.cwd)}`); else if (next.run) type(next.run); };
  if (args.cwd || args.run) win.receive(args); else start(args.session ? { session: args.session } : {});
  win.on("shown", () => window.dispatchEvent(new Event("resize")));
  win.onClose(() => tabs.dispose());
  win.state = () => { const tab = tabs.current(), spec = tab?.view.describe?.(tab, true); return spec?.session ? { session: spec.session } : {}; };
}
