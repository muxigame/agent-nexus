// 文件 and 回收站: the server's folders, with tabs' worth of history, upload by dropping, and the administrator's view.
import { fileIcon } from "/ui/sd-icons.js";
import { attempt, blank, button, bytes, confirm, copy, el, follow, form, icon, menu, menuUnder, mount, quote, search, segmented, sidebar, table, toast, tool, trouble, when } from "/ui/sd-kit.js";

const base = (path) => path.split("/").pop() || "/";
const parent = (path) => path.replace(/\/[^/]*$/, "") || "/";
const join = (dir, name) => (dir === "/" ? `/${name}` : `${dir}/${name}`);
const ARCHIVE = /\.(tar(\.(gz|xz|bz2|zst))?|tgz|txz|tbz2|zip|7z|rar|gz|xz|bz2)$/i;
/** what was cut or copied: one for the whole desktop */
let clipboard = null;

export function open(win, args, shell) {
  if (win.app.id === "bin") bin(win, shell); else files(win, args, shell);
}

function files(win, args, shell) {
  const { desk } = shell;
  let path = args.path || "~", home = shell.facts.home, root = !!args.root, entries = [], back = [], ahead = [], hidden = false, results = null, ticket = 0;
  let view = localStorage.getItem("anx.sd.files") || "list";
  const places = () => [["常用", [{ id: home, label: "主目录", icon: "house" }, ...shell.prefs.shortcuts.filter((s) => s.dir).map((s) => ({ id: s.path, label: base(s.path), icon: "folder" }))]],
    ["位置", [{ id: "/", label: "根目录", icon: "hard-drive" }, { id: "/etc", label: "配置", icon: "settings" }, { id: "/var/log", label: "日志", icon: "file-text" }, { id: "/var/www", label: "网站", icon: "globe" }, { id: "/srv", label: "服务数据", icon: "database" }, { id: "/tmp", label: "临时文件", icon: "clock" }]]];
  const side = sidebar(win, places(), (id) => go(id));

  const crumbs = el("div", { class: "sd-crumbs" });
  const backButton = tool("后退", "chevron-left", () => { if (back.length) { ahead.push(path); load(back.pop()); } });
  const aheadButton = tool("前进", "chevron-right", () => { if (ahead.length) { back.push(path); load(ahead.pop()); } });
  const find = search("搜索", (text) => (text ? look(text) : (results = null, draw())));
  const views = segmented([["list", "列表"], ["grid", "图标"]], view, (v) => { view = v; localStorage.setItem("anx.sd.files", v); draw(); });
  win.tools([backButton, aheadButton], [views, tool("新建", "plus", (e) => menuUnder(e.currentTarget, making())), tool("更多", "ellipsis", (e) => menuUnder(e.currentTarget, more())), find]);

  const grid = el("div", { class: "sd-tiles", tabindex: "0" });
  const list = table({
    columns: [
      { key: "name", label: "名称", sort: (e) => (e.dir ? "0" : "1") + (e.name || e.path).toLowerCase(), render: (e) => [fileIcon({ name: base(e.name || e.path), dir: e.dir, link: !!e.link }, 20), document.createTextNode(e.name ?? e.path)] },
      { key: "mtime", label: "修改时间", width: "140px", from: 420, sort: (e) => e.mtime || 0, render: (e) => when(e.mtime) },
      { key: "size", label: "大小", width: "90px", align: "end", sort: (e) => (e.dir ? -1 : e.size || 0), render: (e) => (e.dir || e.size === undefined ? "" : bytes(e.size)) },
      { key: "mode", label: "权限", width: "110px", from: 640, render: (e) => (e.mode ? `${e.mode} ${e.owner}` : "") }],
    id: (e) => e.path || join(path, e.name), sort: { key: "name", down: false }, multi: true, empty: "空文件夹",
    onOpen: enter, onSelect: foot, menu: context, rowClass: (e) => (clipboard?.move && clipboard.paths.includes(at(e)) ? "cut" : ""),
  });
  const status = el("div", { class: "sd-status-line" }), holder = el("div", { class: "sd-hold" });
  mount(side.main, crumbs, holder, status);
  const at = (e) => e.path || join(path, e.name);
  const chosen = () => (view === "grid" && !results ? entries.filter((e) => tiles.has(at(e))) : list.selection);
  const tiles = new Set();

  function draw() {
    const rows = results || entries.filter((e) => hidden || !e.name.startsWith("."));
    if (view === "grid" && !results) {
      mount(holder, grid);
      mount(grid, rows.length ? rows.slice(0, 1500).map((e) => { const node = el("button", { type: "button", class: `sd-tile ${tiles.has(at(e)) ? "selected" : ""}`, title: e.name, onclick: (event) => { if (!event.ctrlKey && !event.metaKey) tiles.clear(); tiles.has(at(e)) ? tiles.delete(at(e)) : tiles.add(at(e)); for (const n of grid.children) n.classList.toggle("selected", tiles.has(n.dataset.path)); foot(); }, ondblclick: () => enter(e) }, fileIcon({ name: e.name, dir: e.dir, link: !!e.link }, 52), el("span", {}, e.name)); node.dataset.path = at(e); return node; }) : blank("folder", "空文件夹"));
    } else {
      mount(holder, list.el);
      list.empty(results ? "没有找到" : "空文件夹");
      list.set(rows);
    }
    foot();
  }
  grid.addEventListener("contextmenu", (event) => { event.preventDefault(); const p = event.target.closest(".sd-tile")?.dataset.path; if (p && !tiles.has(p)) { tiles.clear(); tiles.add(p); } if (!p) tiles.clear(); for (const n of grid.children) n.classList.toggle("selected", tiles.has(n.dataset.path)); menu(event.clientX, event.clientY, context(chosen())); });
  grid.addEventListener("pointerdown", (event) => { if (event.target === grid) { tiles.clear(); draw(); } });

  function foot() {
    const some = chosen(), all = results || entries.filter((e) => hidden || !e.name.startsWith("."));
    const total = some.filter((e) => !e.dir).reduce((sum, e) => sum + (e.size || 0), 0);
    mount(status, some.length ? `已选 ${some.length} 项${total ? `，${bytes(total)}` : ""}` : `${all.length} 项`, root ? el("span", { class: "sd-root" }, icon("shield-check", { size: 13 }), "管理员") : null);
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
      const answer = await desk.call("fs.list", { path: next, root });
      if (mine !== ticket) return;
      if (next !== path || results) { tiles.clear(); list.view.scrollTop = 0; }
      path = answer.path; home = answer.home; entries = answer.entries; results = null; find.input.value = "";
      win.title(path === home ? "主目录" : base(path), root ? "管理员" : "");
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

  function enter(e) {
    if (e.dir) go(at(e));
    else if (ARCHIVE.test(at(e))) extract(e);
    else if (/\.(png|jpe?g|gif|webp|bmp|ico|avif|svg|pdf)$/i.test(at(e))) preview(e);
    else shell.openFile(at(e), { root });
  }
  /** A picture or a PDF, shown here. */
  function preview(e) {
    const src = desk.link(at(e)), pdf = /\.pdf$/i.test(at(e));
    if (!src || e.size > 60 * 1048576) { desk.download(at(e)).catch((error) => toast(error.message, { type: "bad" })); return; }
    const node = pdf ? el("iframe", { src, title: base(at(e)) }) : el("img", { src, alt: base(at(e)) });
    const sheet = win.sheet([el("div", { class: "sd-preview" }, node), el("footer", {}, button("下载", "download", () => desk.download(at(e))), button("关闭", "", () => sheet.done(), "btn-primary"))], { wide: true });
  }

  const act = async (op, body, done = "") => { const ok = await attempt(async () => { const answer = await desk.call(op, { ...body, root }); if (answer?.job) { const job = await follow(win, desk, answer); if (job && job.state !== "done") throw Object.assign(new Error(""), { code: "cancelled" }); } }, done); load(); return ok; };
  const names = (some) => (some.length === 1 ? `“${base(at(some[0]))}”` : `${some.length} 项`);
  async function make(dir) { const v = await form(win, { title: dir ? "新建文件夹" : "新建文件", fields: [{ name: "name", label: "名称", required: true, value: dir ? "新建文件夹" : "新建文件.txt" }], ok: "新建", submit: (values) => desk.call("fs.make", { path, name: values.name, dir, root }) }); if (v) load(); }
  async function rename(e) { const v = await form(win, { title: "重命名", fields: [{ name: "name", label: "名称", required: true, value: base(at(e)) }], ok: "重命名", submit: (values) => desk.call("fs.rename", { path: at(e), name: values.name, root }) }); if (v) load(); }
  async function remove(some, forever = false) {
    if (!some.length) return;
    if (!forever) { act("fs.trash", { paths: some.map(at) }, `已把${names(some)}移到回收站`); return; }
    if (await confirm(win, { title: `彻底删除${names(some)}？`, text: "删除后无法恢复。", command: `rm -rf ${some.slice(0, 5).map((e) => quote(at(e))).join(" ")}${some.length > 5 ? " …" : ""}`, ok: "彻底删除", danger: true })) act("fs.delete", { paths: some.map(at) }, "已删除");
  }
  function take(some, move) { clipboard = { paths: some.map(at), move, root }; list.set(list.rows); toast(`${move ? "已剪切" : "已复制"}${names(some)}`); }
  async function paste(to = path) { if (!clipboard) return; const { paths, move } = clipboard; if (move) clipboard = null; await act("fs.place", { paths, to, move }); }
  async function compress(some) { const v = await form(win, { title: `压缩${names(some)}`, fields: [{ name: "name", label: "压缩包名称", required: true, value: `${some.length === 1 ? base(at(some[0])).replace(/\.[^.]+$/, "") : base(path) || "archive"}.tar.gz`, hint: "以 .tar.gz 或 .zip 结尾" }], ok: "压缩" }); if (v) act("fs.compress", { paths: some.map(at), name: v.name }, "已压缩"); }
  async function extract(e) { const name = base(at(e)); const v = await form(win, { title: `解压 ${name}`, fields: [{ name: "to", label: "解压到", mono: true, required: true, value: join(parent(at(e)), name.replace(ARCHIVE, "")) }], ok: "解压" }); if (v) act("fs.extract", { path: at(e), to: v.to }, "已解压"); }
  async function fetchURL() { const v = await form(win, { title: "从网址下载到这里", fields: [{ name: "url", label: "网址", mono: true, required: true, placeholder: "https://" }, { name: "name", label: "保存为", placeholder: "留空用网址里的名字" }], ok: "下载" }); if (v) act("fs.fetch", { url: v.url, path, name: v.name || decodeURIComponent(v.url.split(/[?#]/)[0].split("/").pop() || "download") }, "下载完成"); }
  function pick() { const input = el("input", { type: "file", multiple: true, onchange: () => upload(input.files) }); input.click(); }
  async function upload(list) {
    if (root) { toast("上传用的是登录账户，请先退出管理员查看", { type: "warn" }); return; }
    const here = path, done = await Promise.allSettled([...list].map((file) => desk.upload(file, here)));
    const bad = done.filter((d) => d.status === "rejected");
    if (bad.length) toast(bad[0].reason.message, { type: "bad" }); else toast(`已上传 ${done.length} 个文件`);
    if (here === path) load();
  }
  async function facts(e) {
    const more = el("b", {}, e.dir ? "计算中…" : bytes(e.size));
    if (e.dir) desk.call("fs.size", { paths: [at(e)], root }, { quiet: true }).then((a) => { more.textContent = bytes(a.size); }, () => { more.textContent = "读不到"; });
    const v = await form(win, { title: base(at(e)), text: `${at(e)}${e.link ? ` → ${e.link}` : ""}`, ok: "保存", fields: [{ name: "mode", label: "权限（数字）", value: e.mode, mono: true, hint: "例如 644（文件）、755（文件夹和程序）" }, { name: "owner", label: "所有者:组", value: `${e.owner}:${e.group}`, mono: true }, ...(e.dir ? [{ name: "deep", label: "包括里面的所有文件", type: "switch" }] : [])] , wide: false });
    if (!v) return;
    act("fs.mode", { paths: [at(e)], mode: v.mode !== e.mode ? v.mode : "", owner: v.owner !== `${e.owner}:${e.group}` ? v.owner : "", deep: v.deep }, "已修改");
  }

  const making = () => [{ label: "新建文件夹", icon: "folder-plus", run: () => make(true) }, { label: "新建文件", icon: "file-text", run: () => make(false) }, "-", { label: "上传文件…", icon: "upload", run: pick }, { label: "从网址下载…", icon: "download", run: fetchURL }];
  const more = () => [{ label: "刷新", icon: "refresh-cw", run: () => load() }, { label: "显示隐藏文件", checked: hidden, run: () => { hidden = !hidden; draw(); } }, { label: root ? "退出管理员查看" : "以管理员身份查看", icon: "shield-check", checked: root, run: () => { root = !root; load(); } }, "-", { label: "在终端中打开", icon: "terminal", run: () => shell.open("terminal", { cwd: path }) }, { label: "复制路径", icon: "copy", run: () => copy(path) }, { label: "按内容搜索…", icon: "search", run: grep }];
  async function grep() { const v = await form(win, { title: "按内容搜索", text: `在 ${path} 里找含有这段文字的文件`, fields: [{ name: "query", label: "文字", required: true }], ok: "搜索" }); if (!v) return; const mine = ++ticket; mount(status, el("span", { class: "spinner" }), "正在搜索…"); try { const a = await desk.call("fs.search", { path, query: v.query, content: true, root }); if (mine === ticket) { results = a.entries; draw(); } } catch (error) { mount(holder, trouble(error, grep)); } }
  function context(some) {
    if (!some.length) return [...making(), "-", { label: "粘贴", icon: "clipboard", disabled: !clipboard, run: () => paste() }, "-", ...more()];
    const one = some.length === 1 ? some[0] : null;
    return [one ? { label: "打开", icon: one.dir ? "folder" : "file-text", run: () => enter(one) } : null, one && !one.dir ? { label: "用编辑器打开", icon: "pencil", run: () => shell.openFile(at(one), { root }) } : null, one?.dir ? { label: "在新窗口打开", icon: "external-link", run: () => shell.open("files", { path: at(one), root }) } : null,
      one && results ? { label: "打开所在文件夹", icon: "folder", run: () => go(parent(at(one))) } : null, "-", { label: "剪切", icon: "scissors", run: () => take(some, true) }, { label: "复制", icon: "copy", run: () => take(some, false) }, one?.dir && clipboard ? { label: "粘贴到里面", icon: "clipboard", run: () => paste(at(one)) } : null, "-",
      one && !one.dir ? { label: "下载", icon: "download", run: () => desk.download(at(one)).catch((error) => toast(error.message, { type: "bad" })) } : null, one && ARCHIVE.test(at(one)) ? { label: "解压…", icon: "package", run: () => extract(one) } : { label: "压缩…", icon: "package", run: () => compress(some) }, "-",
      one ? { label: "重命名…", icon: "pencil", run: () => rename(one) } : null, one ? { label: "复制路径", icon: "copy", run: () => copy(at(one)) } : null, one ? { label: "放到桌面", icon: "map-pin", run: () => shell.addShortcut({ path: at(one), dir: one.dir }) } : null, one && one.mode ? { label: "权限与属性…", icon: "info", run: () => facts(one) } : null, "-",
      { label: "移到回收站", icon: "trash-2", run: () => remove(some) }, { label: "彻底删除…", icon: "trash-2", danger: true, run: () => remove(some, true) }];
  }

  win.el.addEventListener("keydown", (event) => {
    if (event.target.closest("input, textarea") || win.dialog) return;
    const key = event.key.toLowerCase(), some = chosen(), cmd = event.ctrlKey || event.metaKey;
    if (cmd && key === "c" && some.length) take(some, false); else if (cmd && key === "x" && some.length) take(some, true); else if (cmd && key === "v") paste();
    else if (event.key === "Delete" || (event.metaKey && event.key === "Backspace")) remove(some, event.shiftKey); else if (event.key === "F2" && some.length === 1) rename(some[0]);
    else if (event.key === "Backspace" || (event.altKey && event.key === "ArrowUp")) go(parent(path)); else if (event.key === "F5") load(); else return;
    event.preventDefault();
  });
  win.body.addEventListener("dragover", (event) => { if (event.dataTransfer.types.includes("Files")) { event.preventDefault(); win.body.classList.add("dropping"); } });
  win.body.addEventListener("dragleave", (event) => { if (!win.body.contains(event.relatedTarget)) win.body.classList.remove("dropping"); });
  win.body.addEventListener("drop", (event) => { win.body.classList.remove("dropping"); if (event.dataTransfer.files.length) { event.preventDefault(); upload(event.dataTransfer.files); } });
  win.state = () => ({ path, root: false });
  win.onClose(() => list.dispose());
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
