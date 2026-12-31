// 文件 and 回收站: the server's folders, with tabs' worth of history, upload by dropping, and the administrator's view.
import { onClip } from "/ui/sd-clip.js";
import { adminMark, base, entryTile, fileActions, isCut, join, parent, tiles } from "/ui/sd-filekit.js";
import { fileIcon } from "/ui/sd-icons.js";
import { attempt, blank, button, bytes, confirm, copy, el, follow, form, icon, menuUnder, mount, search, segmented, sidebar, table, toast, tool, trouble, when } from "/ui/sd-kit.js";

export function open(win, args, shell) {
  if (win.app.id === "bin") bin(win, shell); else files(win, args, shell);
}

function files(win, args, shell) {
  const { desk } = shell;
  let path = args.path || "~", home = shell.facts.home, root = !!args.root, entries = [], back = [], ahead = [], hidden = false, results = null, ticket = 0, unwatch = null;
  let view = localStorage.getItem("anx.sd.files") || "list", cut = isCut(desk);
  const pin = (id) => ({ id, label: base(id), icon: "folder", menu: () => [{ label: "从侧栏移除", icon: "x", run: () => { shell.setPrefs({ pins: shell.prefs.pins.filter((other) => other !== id) }); side.draw(places()); } }] });
  const places = () => [["常用", [{ id: home, label: "主目录", icon: "house" }, shell.facts.desktop ? { id: shell.facts.desktop, label: "桌面", icon: "monitor" } : null, ...shell.prefs.pins.map(pin)].filter(Boolean)],
    ["位置", [{ id: "/", label: "根目录", icon: "hard-drive" }, { id: "/etc", label: "配置", icon: "settings" }, { id: "/var/log", label: "日志", icon: "file-text" }, { id: "/var/www", label: "网站", icon: "globe" }, { id: "/srv", label: "服务数据", icon: "database" }, { id: "/tmp", label: "临时文件", icon: "clock" }]]];
  const side = sidebar(win, places(), (id) => go(id));
  const reload = () => load();
  const actions = fileActions({ host: win, shell, folder: () => path, root: () => root, reload, go });

  const crumbs = el("div", { class: "sd-crumbs" });
  const backButton = tool("后退", "chevron-left", () => { if (back.length) { ahead.push(path); load(back.pop()); } });
  const aheadButton = tool("前进", "chevron-right", () => { if (ahead.length) { back.push(path); load(ahead.pop()); } });
  const find = search("搜索", (text) => (text ? look(text) : (results = null, draw())));
  const views = segmented([["list", "列表"], ["grid", "图标"]], view, (v) => { view = v; localStorage.setItem("anx.sd.files", v); draw(); });
  win.tools([backButton, aheadButton], [views, tool("新建", "plus", (e) => menuUnder(e.currentTarget, actions.making())), tool("更多", "ellipsis", (e) => menuUnder(e.currentTarget, more())), find]);

  const grid = tiles({ size: 52, onOpen: actions.open, onSelect: foot, menu: context, onDrag: actions.drag });
  const list = table({
    columns: [
      { key: "name", label: "名称", sort: (e) => (e.dir ? "0" : "1") + (e.name || e.path).toLowerCase(), render: (e) => [fileIcon({ name: base(e.path), dir: e.dir, link: !!e.link }, 20), document.createTextNode(e.name ?? e.path)] },
      { key: "mtime", label: "修改时间", width: "140px", from: 420, sort: (e) => e.mtime || 0, render: (e) => when(e.mtime) },
      { key: "size", label: "大小", width: "90px", align: "end", sort: (e) => (e.dir ? -1 : e.size || 0), render: (e) => (e.dir || e.size === undefined ? "" : bytes(e.size)) },
      { key: "mode", label: "权限", width: "110px", from: 640, render: (e) => (e.mode ? `${e.mode} ${e.owner}` : "") }],
    id: (e) => e.path, sort: { key: "name", down: false }, multi: true, empty: "空文件夹",
    onOpen: actions.open, onSelect: foot, menu: context, onDrag: actions.drag, rowClass: (e) => (cut(e.path) ? "cut" : ""),
  });
  const status = el("div", { class: "sd-status-line" }), holder = el("div", { class: "sd-hold" });
  mount(side.main, crumbs, holder, status);
  const listed = () => entries.filter((e) => hidden || !e.name.startsWith("."));
  const chosen = () => (view === "grid" && !results ? grid : list).selection;

  function draw() {
    const rows = results || listed();
    cut = isCut(desk);
    if (view === "grid" && !results) {
      if (grid.el.parentNode !== holder) mount(holder, grid.el);
      grid.set(rows.slice(0, 1500).map((e) => ({ ...entryTile(e), cls: cut(e.path) ? "cut" : "" })), blank("folder", "空文件夹"));
    } else {
      if (list.el.parentNode !== holder) mount(holder, list.el);
      list.empty(results ? "没有找到" : "空文件夹");
      list.set(rows);
    }
    foot();
  }

  function foot() {
    const some = chosen(), total = some.filter((e) => !e.dir).reduce((sum, e) => sum + (e.size || 0), 0);
    mount(status, some.length ? `已选 ${some.length} 项${total ? `，${bytes(total)}` : ""}` : `${(results || listed()).length} 项`, root ? adminMark() : null);
  }
  function trail() {
    const parts = path.split("/").filter(Boolean);
    mount(crumbs, el("button", { type: "button", onclick: () => go("/") }, icon("hard-drive", { size: 14 })), parts.map((part, i) => [el("i", {}, "›"), el("button", { type: "button", onclick: () => go(`/${parts.slice(0, i + 1).join("/")}`) }, part)]),
      el("button", { type: "button", class: "edit", title: "输入路径", "aria-label": "输入路径", onclick: typePath }));
  }
  function typePath() {
    const input = el("input", { class: "input mono", value: path, "aria-label": "路径", onkeydown: (e) => { if (e.key === "Enter") go(input.value.trim() || "~"); if (e.key === "Escape") trail(); }, onblur: trail });
    mount(crumbs, input);
    input.focus(); input.select();
  }

  function go(next) { if (next !== path) { back.push(path); ahead = []; } load(next); }
  async function load(next = path) {
    const mine = ++ticket;
    try {
      const answer = await desk.call("fs.list", { path: next, root }).catch((error) => {  // a server nobody ever sat at has no desktop folder yet
        if (error.code === "missing_path" && next === shell.facts.desktop) return { path: next, home, entries: [], changed: 0 };
        throw error;
      });
      if (mine !== ticket) return;
      if (next !== path || results) { grid.select([]); list.view.scrollTop = 0; }
      path = answer.path; home = answer.home; entries = answer.entries.map((e) => ({ ...e, path: join(answer.path, e.name) })); results = null; find.input.value = "";
      unwatch?.();
      unwatch = desk.watch(path, reload);
      desk.listed(path, answer.changed);
      win.title(path === home ? "主目录" : path === shell.facts.desktop ? "桌面" : base(path), root ? "管理员" : "");
      trail(); draw(); side.mark(path);
      if (answer.truncated) toast(`这个文件夹太大，只显示前 ${entries.length} 项`, { type: "warn" });
    } catch (error) {
      if (mine !== ticket) return;
      if (error.code === "permission" && !root) mount(holder, blank("lock", "没有权限打开这个文件夹", next, button("以管理员身份打开", "shield-check", () => { root = true; load(next); }, "btn-primary")));
      else mount(holder, trouble(error, () => load(next)));
      path = next.startsWith("~") ? next.replace("~", home) : next; trail(); win.title(base(path)); entries = []; foot();
    }
    backButton.disabled = !back.length; aheadButton.disabled = !ahead.length;
  }
  async function look(text) {
    const mine = ++ticket;
    mount(status, el("span", { class: "spinner" }), "正在搜索…");
    try {
      const answer = await desk.call("fs.search", { path, query: text, root });
      if (mine !== ticket) return;
      results = answer.entries; draw();
      if (answer.truncated) mount(status, `只显示前 ${results.length} 个`);
    } catch (error) { if (mine === ticket) mount(holder, trouble(error, () => look(text))); }
  }

  async function grep() { const v = await form(win, { title: "按内容搜索", text: `在 ${path} 里找含有这段文字的文件`, fields: [{ name: "query", label: "文字", required: true }], ok: "搜索" }); if (!v) return; const mine = ++ticket; mount(status, el("span", { class: "spinner" }), "正在搜索…"); try { const a = await desk.call("fs.search", { path, query: v.query, content: true, root }); if (mine === ticket) { results = a.entries; draw(); } } catch (error) { mount(holder, trouble(error, grep)); } }

  const more = () => [{ label: "刷新", icon: "refresh-cw", run: reload }, { label: "显示隐藏文件", checked: hidden, run: () => { hidden = !hidden; draw(); } }, { label: root ? "退出管理员查看" : "以管理员身份查看", icon: "shield-check", checked: root, run: () => { root = !root; load(); } }, "-", { label: "在终端中打开", icon: "terminal", run: () => shell.open("terminal", { cwd: path }) }, { label: "复制路径", icon: "copy", run: () => copy(path) }, { label: "按内容搜索…", icon: "search", run: grep }];
  function context(some) {
    const one = some.length === 1 ? some[0] : null;
    if (!some.length) return [...actions.making(), "-", actions.pasting(), "-", ...more()];
    return actions.context(some, [one?.dir ? { label: "在新窗口打开", icon: "external-link", run: () => shell.open("files", { path: one.path, root }) } : null, one && results ? { label: "打开所在文件夹", icon: "folder", run: () => go(parent(one.path)) } : null,
      one?.dir && !shell.prefs.pins.includes(one.path) ? { label: "固定到侧栏", icon: "map-pin", run: () => { shell.setPrefs({ pins: [...shell.prefs.pins, one.path].slice(-30) }); side.draw(places()); side.mark(path); } } : null]);
  }

  win.el.addEventListener("keydown", (event) => {
    if (actions.key(event, chosen()) || event.target.closest("input, textarea, [contenteditable]") || win.dialog) return;
    if (event.key === "Backspace" || (event.altKey && event.key === "ArrowUp")) go(parent(path)); else if (event.key === "F5") load(); else return;
    event.preventDefault();
  });
  // what is dropped on a folder, in the list or at the side, goes into it; anywhere else, into the folder shown
  actions.zone(win.body, (event) => {
    const row = event.target.closest(".sd-tr, .sd-tile, .sd-nav"), key = row && (row.dataset.key || row.dataset.id || side.idOf(row));
    const folder = row?.matches(".sd-nav") ? key : (results || entries).find((e) => e.path === key)?.dir && key;
    return folder ? { path: folder, el: row } : { path, el: win.body };
  });
  win.state = () => ({ path, root: false });
  win.facts = () => { home = shell.facts.home; side.draw(places()); side.mark(path); };
  const forget = onClip(draw);
  win.onClose(() => { list.dispose(); forget(); unwatch?.(); });
  load(path);
}

function bin(win, shell) {
  const { desk } = shell;
  let root = false, total = 0;
  const list = table({ columns: [{ key: "name", label: "名称", sort: (e) => e.id.toLowerCase(), render: (e) => [fileIcon({ name: base(e.path), dir: e.dir }, 20), document.createTextNode(base(e.path))] }, { key: "path", label: "原来的位置", from: 480, sort: (e) => e.path, render: (e) => parent(e.path) },
    { key: "deleted", label: "删除时间", width: "150px", sort: (e) => e.deleted, render: (e) => e.deleted.replace("T", " ").slice(0, 16) }, { key: "size", label: "大小", width: "90px", align: "end", sort: (e) => e.size, render: (e) => (e.dir ? "" : bytes(e.size)) }],
  sort: { key: "deleted", down: true }, multi: true, empty: "回收站是空的", onSelect: tools, onOpen: (e) => restore([e]), menu: (some) => (some.length ? [{ label: "还原", icon: "history", run: () => restore(some) }, { label: "彻底删除…", icon: "trash-2", danger: true, run: () => destroy(some) }] : []) });
  mount(win.body, list.el);
  function tools() {
    const some = list.selection;
    win.tools([], [some.length ? button("还原", "history", () => restore(some)) : null, some.length ? button("彻底删除", "trash-2", () => destroy(some)) : button("清空", "trash-2", empty), tool(root ? "看自己的回收站" : "看管理员的回收站", "shield-check", () => { root = !root; load(); }, root ? "on" : "")].filter(Boolean));
  }
  async function load() {
    try { const answer = await desk.call("fs.bin", { root }); total = answer.total; mount(win.body, list.el); list.set(answer.entries); win.title("回收站", total ? `${total} 项${root ? "（管理员）" : ""}` : ""); } catch (error) { mount(win.body, trouble(error, load)); }
    tools();
  }
  async function restore(some) { await attempt(async () => { for (const e of some) await desk.call("fs.restore", { id: e.id, path: e.path, root }); }, `已还原 ${some.length} 项`); load(); }
  async function destroy(some) { if (await confirm(win, { title: `彻底删除 ${some.length} 项？`, text: "删除后无法恢复。", ok: "彻底删除", danger: true })) { await attempt(async () => { for (const e of some) await follow(win, desk, await desk.call("fs.empty", { id: e.id, root })); }, "已删除"); load(); } }
  async function empty() { if (total && await confirm(win, { title: `清空回收站里的 ${total} 项？`, text: "删除后无法恢复。", ok: "清空", danger: true })) { await attempt(async () => { await follow(win, desk, await desk.call("fs.empty", { root })); }, "已清空"); load(); } }
  win.on("shown", load);
  load();
}
