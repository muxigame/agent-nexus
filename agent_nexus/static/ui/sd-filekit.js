// Files as the 文件 windows and the desktop both handle them: icons to pick from, what can be done with a selection,
// copying to and from this computer or another server, and dragging.
import { bytes, el, icon, mount, toast } from "/ui/ui.js";
import { brought, held, hold, meaning, pasteEvent, picture } from "/ui/sd-clip.js";
import { fileIcon } from "/ui/sd-icons.js";
import { attempt, button, confirm, copy, follow, form, menu, quote } from "/ui/sd-kit.js";

export const base = (path) => path.split("/").pop() || "/";
export const parent = (path) => path.replace(/\/[^/]*$/, "") || "/";
export const join = (dir, name) => (dir === "/" ? `/${name}` : `${dir}/${name}`);
export const ARCHIVE = /\.(tar(\.(gz|xz|bz2|zst))?|tgz|txz|tbz2|zip|7z|rar|gz|xz|bz2)$/i;
/** copied files up to this much go to this computer's clipboard unasked */
const BRING = 20 * 1048576;
const PASTE_KEY = /Mac|iPhone|iPad/.test(globalThis.navigator?.platform || "") ? "⌘V" : "Ctrl+V";
const failed = (error) => { if (error.code !== "cancelled") toast(error.message, { type: "bad", timeout: 8000 }); };

/** what is dragged between the windows of this page */
let dragging = null;
globalThis.addEventListener?.("dragend", () => { dragging = null; });

// ---------------------------------------------------------------- icons

/** Icons one can select, sweep a frame over, open and drag. A row: { id, name, title, glyph(size), fixed, cls }. */
export function tiles({ size, cls = "", onOpen, onSelect = null, menu: items, onDrag = null }) {
  let rows = [], anchor = null, single = null;
  const selected = new Set(), nodes = new Map();
  const node = el("div", { class: `sd-tiles ${cls}`, tabindex: "0", role: "listbox", "aria-multiselectable": "true" }), band = el("div", { class: "sd-band", hidden: true });
  const picked = () => rows.filter((row) => selected.has(row.id));
  const told = () => { for (const [id, n] of nodes) { n.classList.toggle("selected", selected.has(id)); n.setAttribute("aria-selected", String(selected.has(id))); } onSelect?.(picked()); };
  const at = (event) => { const id = event.target.closest?.(".sd-tile")?.dataset.id; return id === undefined ? null : rows.find((row) => String(row.id) === id) || null; };
  const only = (id) => { selected.clear(); if (id !== null) selected.add(id); anchor = id; told(); };

  function set(next, nothing = null) {
    rows = next;
    const known = new Set(rows.map((row) => row.id));
    for (const id of selected) if (!known.has(id)) selected.delete(id);
    nodes.clear();
    mount(node, rows.length ? rows.map((row) => {
      const n = el("div", { class: `sd-tile ${row.cls || ""}`, role: "option", title: row.title || row.name }, row.glyph(size), el("span", {}, row.name));
      n.dataset.id = row.id;
      n.draggable = !!onDrag && !row.fixed;
      nodes.set(row.id, n);
      return n;
    }) : nothing, band);
    told();
  }
  node.addEventListener("pointerdown", (event) => {
    if (event.button > 0 && event.button !== 2) return;
    const row = at(event), more = event.ctrlKey || event.metaKey;
    single = null;
    if (!row) { if (!more) only(null); if (event.button === 0 && event.pointerType !== "touch" && event.offsetX < node.clientWidth) sweep(event); return; }
    if (event.button === 2) { if (!selected.has(row.id)) only(row.id); return; }
    if (more) { selected.has(row.id) ? selected.delete(row.id) : selected.add(row.id); anchor = row.id; told(); return; }
    if (event.shiftKey && anchor !== null) {
      const ids = rows.map((r) => r.id), a = ids.indexOf(anchor), b = ids.indexOf(row.id);
      selected.clear();
      ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((id) => selected.add(id));
      told();
    } else if (selected.has(row.id)) single = row.id;  // perhaps all of them are about to be dragged
    else only(row.id);
  });
  node.addEventListener("click", (event) => { const row = at(event); if (row && event.pointerType === "touch") onOpen(row); else if (row && single === row.id && selected.size > 1) only(row.id); single = null; });
  node.addEventListener("dblclick", (event) => { const row = at(event); if (row && !event.ctrlKey && !event.metaKey) onOpen(row); });
  node.addEventListener("contextmenu", (event) => { event.preventDefault(); event.stopPropagation(); const list = items(at(event) ? picked() : []); if (list?.length) menu(event.clientX, event.clientY, list); });
  node.addEventListener("dragstart", (event) => { const some = picked().filter((row) => !row.fixed); if (at(event) && some.length) onDrag?.(event, some); });

  function sweep(event) {
    const box = node.getBoundingClientRect(), zoom = box.width / node.offsetWidth || 1, before = new Set(selected);
    const where = (e) => [(e.clientX - box.left) / zoom + node.scrollLeft, (e.clientY - box.top) / zoom + node.scrollTop];
    const [x0, y0] = where(event);
    const move = (e) => {
      const [x, y] = where(e), l = Math.min(x0, x), t = Math.min(y0, y), r = Math.max(x0, x), b = Math.max(y0, y);
      if (band.hidden && r - l < 4 && b - t < 4) return;
      band.hidden = false;
      Object.assign(band.style, { left: `${l}px`, top: `${t}px`, width: `${r - l}px`, height: `${b - t}px` });
      selected.clear();
      before.forEach((id) => selected.add(id));
      for (const [id, n] of nodes) if (n.offsetLeft < r && n.offsetLeft + n.offsetWidth > l && n.offsetTop < b && n.offsetTop + n.offsetHeight > t) selected.add(id);
      told();
    };
    const end = () => { band.hidden = true; node.removeEventListener("pointermove", move); node.removeEventListener("pointerup", end); node.removeEventListener("pointercancel", end); };
    node.setPointerCapture(event.pointerId);
    node.addEventListener("pointermove", move); node.addEventListener("pointerup", end); node.addEventListener("pointercancel", end);
  }
  node.addEventListener("keydown", (event) => {
    if (event.target !== node || event.altKey) return;
    const way = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (way && rows.length) {
      const from = nodes.get(anchor), next = from ? nearest(from, way) : rows[0].id;
      if (next !== null) { only(next); nodes.get(next).scrollIntoView({ block: "nearest" }); }
    } else if (event.key === "Enter" && selected.size) onOpen(picked()[0]);
    else if (event.key === "a" && (event.ctrlKey || event.metaKey)) { rows.forEach((row) => selected.add(row.id)); told(); }
    else return;
    event.preventDefault();
  });
  /** The icon next to ``from`` in that direction, by where they lie. */
  function nearest(from, [dx, dy]) {
    let best = null, least = Infinity;
    for (const [id, n] of nodes) {
      const x = n.offsetLeft - from.offsetLeft, y = n.offsetTop - from.offsetTop, along = x * dx + y * dy, off = Math.abs(x * dy) + Math.abs(y * dx);
      if (along > 4 && along + off * 3 < least) { least = along + off * 3; best = id; }
    }
    return best;
  }
  return { el: node, set, get selection() { return picked(); }, select(ids) { selected.clear(); ids.forEach((id) => selected.add(id)); anchor = ids[0] ?? null; told(); } };
}

// ---------------------------------------------------------------- what can be done

/** ``host``: a window or the desktop (``el``, ``sheet``, ``dialog``); ``folder()``: the folder it shows; ``root()``: as the
 *  administrator; ``reload``: look at the folder again -- the function it watches the folder with (desk.watch);
 *  ``go(path)``: show a folder. An entry has ``path``, ``dir``, ``size`` … (fs.list). */
export function fileActions({ host, shell, folder, root = () => false, reload, go }) {
  const { desk } = shell;
  const names = (some) => (some.length === 1 ? `“${base(some[0].path)}”` : `${some.length} 项`);
  /** Show what changed at once, here and wherever else these folders are open. */
  const settle = (...dirs) => { if (!desk.touched([folder(), ...dirs]).has(reload)) reload(); };
  async function act(op, body, done = "", dirs = []) {
    const ok = await attempt(async () => { const answer = await desk.call(op, { root: root(), ...body }); if (answer?.job) { const job = await follow(host, desk, answer); if (job && job.state !== "done") throw Object.assign(new Error(""), { code: "cancelled" }); } }, done);
    settle(...dirs);
    return ok;
  }

  // -- opening
  function open(e) {
    if (e.dir) go(e.path);
    else if (ARCHIVE.test(e.path)) extract(e);
    else if (/\.(png|jpe?g|gif|webp|bmp|ico|avif|svg|pdf)$/i.test(e.path)) preview(e);
    else shell.openFile(e.path, { root: root() });
  }
  const download = (e) => desk.download(e.path).catch(failed);
  /** A picture or a PDF, shown here. */
  function preview(e) {
    const src = desk.link(e.path), pdf = /\.pdf$/i.test(e.path);
    if (!src || e.size > 60 * 1048576) { download(e); return; }
    const node = pdf ? el("iframe", { src, title: base(e.path) }) : el("img", { src, alt: base(e.path) });
    const sheet = host.sheet([el("div", { class: "sd-preview" }, node), el("footer", {}, button("下载", "download", () => download(e)), button("关闭", "", () => sheet.done(), "btn-primary"))], { wide: true });
  }

  // -- changing
  async function make(dir) { const v = await form(host, { title: dir ? "新建文件夹" : "新建文件", fields: [{ name: "name", label: "名称", required: true, value: dir ? "新建文件夹" : "新建文件.txt" }], ok: "新建", submit: (values) => desk.call("fs.make", { path: folder(), name: values.name, dir, root: root() }) }); if (v) settle(); }
  async function rename(e) { const v = await form(host, { title: "重命名", fields: [{ name: "name", label: "名称", required: true, value: base(e.path) }], ok: "重命名", submit: (values) => desk.call("fs.rename", { path: e.path, name: values.name, root: root() }) }); if (v) settle(parent(e.path)); }
  async function remove(some, forever = false) {
    const paths = some.map((e) => e.path), dirs = [...new Set(paths.map(parent))];
    if (!some.length) return;
    if (!forever) { act("fs.trash", { paths }, `已把${names(some)}移到回收站`, dirs); return; }
    if (await confirm(host, { title: `彻底删除${names(some)}？`, text: "删除后无法恢复。", command: `rm -rf ${paths.slice(0, 5).map(quote).join(" ")}${some.length > 5 ? " …" : ""}`, ok: "彻底删除", danger: true })) act("fs.delete", { paths }, "已删除", dirs);
  }
  async function compress(some) { const v = await form(host, { title: `压缩${names(some)}`, fields: [{ name: "name", label: "压缩包名称", required: true, value: `${some.length === 1 ? base(some[0].path).replace(/\.[^.]+$/, "") : base(folder()) || "archive"}.tar.gz`, hint: "以 .tar.gz 或 .zip 结尾" }], ok: "压缩" }); if (v) act("fs.compress", { paths: some.map((e) => e.path), name: v.name }, "已压缩"); }
  async function extract(e) { const name = base(e.path); const v = await form(host, { title: `解压 ${name}`, fields: [{ name: "to", label: "解压到", mono: true, required: true, value: join(parent(e.path), name.replace(ARCHIVE, "")) }], ok: "解压" }); if (v) act("fs.extract", { path: e.path, to: v.to }, "已解压", [parent(v.to)]); }
  async function fetchURL() { const v = await form(host, { title: "从网址下载到这里", fields: [{ name: "url", label: "网址", mono: true, required: true, placeholder: "https://" }, { name: "name", label: "保存为", placeholder: "留空用网址里的名字" }], ok: "下载" }); if (v) act("fs.fetch", { url: v.url, path: folder(), name: v.name || decodeURIComponent(v.url.split(/[?#]/)[0].split("/").pop() || "download") }, "下载完成"); }
  async function facts(e) {
    const more = el("b", {}, e.dir ? "计算中…" : bytes(e.size));
    if (e.dir) desk.call("fs.size", { paths: [e.path], root: root() }, { quiet: true }).then((a) => { more.textContent = bytes(a.size); }, () => { more.textContent = "读不到"; });
    const v = await form(host, { title: base(e.path), text: [`${e.path}${e.link ? ` → ${e.link}` : ""}　`, more], ok: "保存", fields: [{ name: "mode", label: "权限（数字）", value: e.mode, mono: true, hint: "例如 644（文件）、755（文件夹和程序）" }, { name: "owner", label: "所有者:组", value: `${e.owner}:${e.group}`, mono: true }, ...(e.dir ? [{ name: "deep", label: "包括里面的所有文件", type: "switch" }] : [])] });
    if (v) act("fs.mode", { paths: [e.path], mode: v.mode !== e.mode ? v.mode : "", owner: v.owner !== `${e.owner}:${e.group}` ? v.owner : "", deep: v.deep }, "已修改");
  }

  // -- copying
  async function take(some, move) {
    const paths = some.map((e) => e.path), text = paths.join("\n"), sizes = some.map((e) => [base(e.path), e.dir ? null : e.size ?? null]);
    const clip = { id: Math.random().toString(36).slice(2), device: desk.id, from: shell.facts.hostname || "", paths, sizes, move, root: root(), text, wrote: false };
    hold(clip);
    const wrote = await (navigator.clipboard?.writeText(text) || Promise.reject()).then(() => { if (held()?.id === clip.id) hold({ ...clip, wrote: true }); return true; }, () => false);
    const said = `${move ? "已剪切" : "已复制"}${names(some)}`;
    if (move || root()) { toast(said); return; }
    const total = sizes.reduce((sum, [, size]) => sum + (size ?? Infinity), 0);
    if (!desk.client) {
      toast(said, some.some((e) => !e.dir) ? { timeout: 6000, action: { label: "下载", onClick: () => some.filter((e) => !e.dir).forEach((e, i) => setTimeout(download, i * 400, e)) } } : {});
    } else if (total <= BRING) {
      const here = desk.carry({ from: { device: desk.id, paths }, to: "clipboard", expect: wrote ? text : "" }).then((done) => (done.kept ? "" : "，在本机也能粘贴"), () => "");
      toast(said + await Promise.race([here, new Promise((resolve) => { setTimeout(resolve, 1500, ""); })]));
    } else {
      toast(`${said}${Number.isFinite(total) ? `（${bytes(total)}）` : ""}`, { timeout: 9000, action: { label: "放到本机剪贴板", onClick: () => desk.carry({ from: { device: desk.id, paths }, to: "clipboard" }, names(some)).then((done) => toast(`可以在本机粘贴${names(some)}了${done.message ? `，${done.message}` : ""}`), failed) } });
    }
  }
  async function paste(got, to = folder()) {
    const clip = held(), what = meaning(clip, got);
    if (what === "files") { upload(got, to); return; }
    if (!what) { toast(got ? "剪贴板里没有文件" : `本机复制的文件请按 ${PASTE_KEY} 粘贴`, { type: "info" }); return; }
    if (clip.device === desk.id) {
      if (clip.move) hold(null);
      act("fs.place", { paths: clip.paths, to, move: clip.move, root: root() || clip.root }, "", [to, ...(clip.move ? clip.paths.map(parent) : [])]);
      return;
    }
    if (!desk.client) { toast("在两台服务器之间粘贴，请用客户端打开", { type: "info" }); return; }
    if (root()) { toast("从别的服务器复制用的是登录账户，请先退出管理员查看", { type: "warn" }); return; }
    const label = clip.paths.length === 1 ? base(clip.paths[0]) : `${clip.paths.length} 项`;
    toast(`正在从 ${clip.from || "另一台服务器"} 复制 ${label}`, { type: "info" });
    desk.carry({ from: { device: clip.device, paths: clip.paths }, to: { device: desk.id, path: to } }, label)
      .then((done) => toast(`已从 ${clip.from || "另一台服务器"} 复制 ${label}${clip.move ? "，原来的文件还在那里" : ""}${done.message ? `，${done.message}` : ""}`), failed).finally(() => settle(to));
  }
  /** From a menu: a page may read a copied picture there, never files. */
  async function pasteChosen(to) {
    if (held()) { paste(null, to); return; }
    let found = null;
    try {
      for (const item of await navigator.clipboard.read()) { const type = item.types.find((t) => t === "image/png" || t === "image/jpeg"); if (type) found = { files: [picture(await item.getType(type))], trees: null, text: "" }; }
    } catch { /* not allowed, or nothing a page can read */ }
    paste(found, to);
  }
  function pick() { const input = el("input", { type: "file", multiple: true, onchange: () => upload({ files: [...input.files], trees: null }) }); input.click(); }
  async function upload(got, to = folder()) {
    if (root()) { toast("上传用的是登录账户，请先退出管理员查看", { type: "warn" }); return; }
    try {
      const { done, bad } = await desk.uploadAll(got, to);
      if (bad.length) toast(done ? `${bad.length} 个文件没有上传：${bad[0].message}` : bad[0].message, { type: "bad", timeout: 8000 });
      else toast(`已上传 ${done} 个文件`);
    } catch (error) { failed(error); }
    settle(to);
  }

  // -- dragging
  function drag(event, some) {
    dragging = { device: desk.id, paths: some.map((e) => e.path), root: root() };
    event.dataTransfer.effectAllowed = "copyMove";
    event.dataTransfer.setData("text/plain", dragging.paths.join("\n"));
    // out of the window, onto this computer's desktop: browsers made from Chromium save the file there
    const link = some.length === 1 && !some[0].dir && !root() ? desk.link(some[0].path, false) : "";
    if (link) event.dataTransfer.setData("DownloadURL", `application/octet-stream:${base(some[0].path).replace(/:/g, "_")}:${new URL(link, location.href)}`);
  }
  /** ``node`` takes what is dropped on it. ``spot(event)``: { path: the folder it falls into, el: what shows that }. */
  function zone(node, spot) {
    let lit = null;
    const light = (next = null, cls = "") => { lit?.classList.remove("drop", "dropping"); lit = next; if (cls) lit?.classList.add(cls); };
    const mine = () => dragging?.device === desk.id;
    const copies = (event) => event.ctrlKey || event.altKey;
    node.addEventListener("dragover", (event) => {
      if (!mine() && !event.dataTransfer?.types.includes("Files")) return;
      const on = spot(event);
      event.preventDefault(); event.stopPropagation();
      event.dataTransfer.dropEffect = !mine() || copies(event) ? "copy" : "move";
      light(on.el, mine() || on.el.matches(".sd-tr, .sd-tile, .sd-nav") ? "drop" : "dropping");
    });
    node.addEventListener("dragleave", (event) => { if (!node.contains(event.relatedTarget)) light(); });
    node.addEventListener("drop", (event) => {
      if (!mine() && !event.dataTransfer?.files.length) return;
      event.preventDefault(); event.stopPropagation();
      const { path: to } = spot(event), move = !copies(event);
      light();
      if (!mine()) { upload(brought(event.dataTransfer), to); return; }
      const { paths, root: admin } = dragging;
      dragging = null;
      if (paths.includes(to) || (move && paths.every((path) => parent(path) === to))) return;
      act("fs.place", { paths, to, move, root: root() || admin }, "", [to, ...paths.map(parent)]);
    });
  }

  // -- menus and keys
  const making = () => [{ label: "新建文件夹", icon: "folder-plus", run: () => make(true) }, { label: "新建文件", icon: "file-text", run: () => make(false) }, "-", { label: "上传文件…", icon: "upload", run: pick }, { label: "从网址下载…", icon: "download", run: fetchURL }];
  const pasting = (to) => ({ label: to ? "粘贴到里面" : "粘贴", icon: "clipboard", run: () => pasteChosen(to) });
  /** The menu of a selection; ``more``: what only this place offers, after "打开". */
  function context(some, more = []) {
    const one = some.length === 1 ? some[0] : null, desktop = shell.facts.desktop;
    return [one ? { label: "打开", icon: one.dir ? "folder" : "file-text", run: () => open(one) } : null, one && !one.dir ? { label: "用编辑器打开", icon: "pencil", run: () => shell.openFile(one.path, { root: root() }) } : null, ...more, "-",
      { label: "剪切", icon: "scissors", run: () => take(some, true) }, { label: "复制", icon: "copy", run: () => take(some, false) }, one?.dir && held() ? pasting(one.path) : null, "-",
      one && !one.dir ? { label: "下载", icon: "download", run: () => download(one) } : null, one && !one.dir && ARCHIVE.test(one.path) ? { label: "解压…", icon: "package", run: () => extract(one) } : { label: "压缩…", icon: "package", run: () => compress(some) }, "-",
      one ? { label: "重命名…", icon: "pencil", run: () => rename(one) } : null, one ? { label: "复制路径", icon: "copy", run: () => copy(one.path) } : null,
      desktop && some.every((e) => parent(e.path) !== desktop) ? { label: "在桌面上放链接", icon: "map-pin", run: () => act("fs.place", { paths: some.map((e) => e.path), to: desktop, link: true, root: false }, "已放到桌面", [desktop]) } : null,
      one?.mode ? { label: "权限与属性…", icon: "info", run: () => facts(one) } : null, "-",
      { label: "移到回收站", icon: "trash-2", run: () => remove(some) }, { label: "彻底删除…", icon: "trash-2", danger: true, run: () => remove(some, true) }];
  }
  /** True when the key was one of these. */
  function key(event, some) {
    if (event.target.closest("input, textarea, [contenteditable]") || host.dialog) return false;
    const pressed = event.key.toLowerCase(), cmd = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey;
    if (cmd && pressed === "v") { if (!event.repeat) pasteEvent(host.el).then((got) => paste(got)); return true; }  // not prevented: it is the browser that pastes
    if (cmd && pressed === "c" && some.length) take(some, false); else if (cmd && pressed === "x" && some.length) take(some, true);
    else if (some.length && (event.key === "Delete" || (event.metaKey && event.key === "Backspace"))) remove(some, event.shiftKey);
    else if (event.key === "F2" && some.length === 1) rename(some[0]);
    else return false;
    event.preventDefault();
    return true;
  }
  return { act, open, make, making, pasting, context, key, drag, zone };
}

/** An entry of fs.list as an icon. */
export const entryTile = (e) => ({ ...e, id: e.path, name: e.name ?? base(e.path), glyph: (size) => fileIcon({ name: e.name, dir: e.dir, link: !!e.link }, size) });
/** Is this entry cut, waiting to be pasted elsewhere? */
export function isCut(desk) { const clip = held(); return clip?.move && clip.device === desk.id ? (path) => clip.paths.includes(path) : () => false; }
/** "管理员" beside a status line. */
export const adminMark = () => el("span", { class: "sd-root" }, icon("shield-check", { size: 13 }), "管理员");
