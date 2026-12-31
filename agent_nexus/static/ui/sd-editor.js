// 文本编辑器: one file of the server per tab; a plain text area over a coloured copy of the same text.
import { attempt, blank, button, bytes, confirm, copy, el, form, icon, menuUnder, mount, toast, tool, trouble } from "/ui/sd-kit.js";
import { fileIcon } from "/ui/sd-icons.js";
import { language, paint } from "/ui/sd-paint.js";

const base = (path) => path.split("/").pop();
/** beyond this, colours cost more than they give */
const PAINTED = 300_000;

export function open(win, args, shell) {
  const { desk } = shell;
  const files = [];
  let now = null, wrap = localStorage.getItem("anx.sd.wrap") === "1", paintTimer = 0;
  const strip = el("div", { class: "sd-tabs" }), area = el("textarea", { class: "sd-code-text", spellcheck: "false", autocapitalize: "off", autocomplete: "off", wrap: "off", "aria-label": "内容" });
  const colours = el("pre", { class: "sd-code-paint", "aria-hidden": "true" }), numbers = el("pre", { class: "sd-code-lines", "aria-hidden": "true" }), sheet = el("div", { class: "sd-code" }, numbers, el("div", { class: "sd-code-field" }, colours, area));
  const status = el("div", { class: "sd-status-line" }), holder = el("div", { class: "sd-hold" }), finder = el("div", { class: "sd-find", hidden: true });
  mount(win.body, strip, finder, holder, status);
  const save = button("保存", "save", () => write(), "btn-primary");
  win.tools([], [tool("查找与替换", "search", () => showFind()), tool("更多", "ellipsis", (e) => menuUnder(e.currentTarget, [{ label: "新建…", icon: "plus", run: create }, { label: "打开…", icon: "folder", run: ask }, { label: "另存为…", icon: "save", disabled: !now, run: saveAs }, { label: "重新读取", icon: "refresh-cw", disabled: !now, run: () => reload(true) }, "-", { label: "自动换行", checked: wrap, run: () => { wrap = !wrap; localStorage.setItem("anx.sd.wrap", wrap ? "1" : ""); look(); } }, { label: "跳到行…", run: jump, disabled: !now }, { label: "复制路径", icon: "copy", disabled: !now, run: () => copy(now.path) }])), save]);

  function look() { sheet.classList.toggle("wrap", wrap); area.wrap = wrap ? "soft" : "off"; colour(); }
  function tabs() {
    strip.hidden = files.length < 2;
    mount(strip, files.map((f) => el("div", { class: `sd-tab ${f === now ? "on" : ""}`, title: f.path, onclick: () => show(f) }, fileIcon({ name: base(f.path) }, 16), el("span", {}, base(f.path)), f.text !== f.saved ? el("i", { class: "sd-dirty" }) : null, el("button", { type: "button", "aria-label": "关闭", onclick: (e) => { e.stopPropagation(); shut(f); } }, icon("x", { size: 12 })))));
    win.title(now ? base(now.path) + (now.text !== now.saved ? " •" : "") : "文本编辑器", now?.root ? "管理员" : "");
    save.disabled = !now || now.text === now.saved;
  }
  function show(f) {
    if (now) Object.assign(now, { from: area.selectionStart, to: area.selectionEnd, top: area.scrollTop, left: area.scrollLeft });
    now = f;
    if (!f) { mount(holder, blank("file-text", "没有打开的文件", "", button("打开…", "folder", ask))); mount(status); tabs(); return; }
    mount(holder, sheet);
    area.value = f.text; look();
    area.setSelectionRange(f.from || 0, f.to || 0);
    area.scrollTop = f.top || 0; area.scrollLeft = f.left || 0;
    follow(); caret(); tabs(); area.focus({ preventScroll: true });
  }
  function colour() {
    clearTimeout(paintTimer);
    const text = area.value, lines = text.split("\n").length;
    numbers.textContent = Array.from({ length: lines }, (_, i) => i + 1).join("\n");
    numbers.style.minWidth = `${String(lines).length + 2.5}ch`;
    const small = text.length < PAINTED;
    sheet.classList.toggle("plain", !small);
    if (small) colours.innerHTML = paint(text, language(now?.path || "", text)) + "\n";
  }
  const follow = () => { colours.style.transform = `translate(${-area.scrollLeft}px, ${-area.scrollTop}px)`; numbers.style.transform = `translateY(${-area.scrollTop}px)`; };
  function caret() {
    if (!now) return;
    const head = area.value.slice(0, area.selectionStart), line = head.split("\n").length, some = area.selectionEnd - area.selectionStart;
    mount(status, el("span", { class: "truncate" }, now.path), el("span", { class: "grow" }), `行 ${line}，列 ${head.length - head.lastIndexOf("\n")}${some ? `（选中 ${some}）` : ""}`, el("span", {}, now.encoding === "gb18030" ? "GB18030" : "UTF-8"), el("span", {}, now.crlf ? "CRLF" : "LF"), el("span", {}, language(now.path, now.text) || "纯文本"));
  }
  area.addEventListener("input", () => { now.text = area.value; if (area.value.length < 60_000) colour(); else { clearTimeout(paintTimer); paintTimer = setTimeout(colour, 200); } tabs(); });
  area.addEventListener("scroll", follow);
  document.addEventListener("selectionchange", caretSoon);
  function caretSoon() { if (document.activeElement === area) caret(); }
  win.onClose(() => document.removeEventListener("selectionchange", caretSoon));
  area.addEventListener("keydown", (event) => {
    if (event.key === "Tab" && !event.ctrlKey) {
      event.preventDefault();
      const text = area.value, from = area.selectionStart, to = area.selectionEnd, start = text.lastIndexOf("\n", from - 1) + 1, unit = /\n\t/.test(text) ? "\t" : /\n {2}\S/.test(text) ? "  " : "    ";
      if (from === to && !event.shiftKey) { document.execCommand("insertText", false, unit); return; }
      const block = text.slice(start, to), next = event.shiftKey ? block.replace(new RegExp(`^(\\t| {1,${unit.length}})`, "gm"), "") : block.replace(/^(?=.)/gm, unit);
      area.setSelectionRange(start, to); document.execCommand("insertText", false, next); area.setSelectionRange(start, start + next.length);
    } else if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      const start = area.value.lastIndexOf("\n", area.selectionStart - 1) + 1, indent = /^[ \t]*/.exec(area.value.slice(start, area.selectionStart))[0];
      if (indent) { event.preventDefault(); document.execCommand("insertText", false, `\n${indent}`); }
    }
  });
  win.el.addEventListener("keydown", (event) => {
    if (win.dialog || !(event.ctrlKey || event.metaKey)) return;
    const key = event.key.toLowerCase();
    if (key === "s") write(); else if (key === "f") showFind(); else if (key === "g") jump(); else if (key === "o") ask(); else return;
    event.preventDefault(); event.stopPropagation();
  });

  async function load(path, root = false) {
    const known = files.find((f) => f.path === path);
    if (known) { show(known); return; }
    if (!files.length) mount(holder, el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
    try {
      const file = await desk.call("fs.read", { path, root });
      const f = { ...file, text: file.text.replace(/\r\n/g, "\n"), root };
      f.saved = f.text;
      files.push(f); show(f);
    } catch (error) {
      if (error.code === "permission" && !root) { load(path, true); return; }
      if (files.length) { toast(error.message, { type: "bad" }); return; }
      win.title(base(path));
      mount(holder, error.code === "missing_path" ? blank("file-text", "没有这个文件", path, button("新建它", "plus", () => { const f = { path, text: "", saved: null, encoding: "utf-8", mtime: null, root }; files.push(f); show(f); }, "btn-primary"))
        : ["binary", "large"].includes(error.code) ? blank("file-text", error.message, `${path}（${bytes(error.body.size)}）`, button("下载", "download", () => desk.download(path))) : trouble(error, () => load(path, root)));
    }
  }
  async function write(force = false) {
    const f = now;
    if (!f || (f.text === f.saved && !force)) return true;
    const text = f.crlf ? f.text.replace(/\n/g, "\r\n") : f.text, sent = f.text;
    save.disabled = true;
    try {
      const nginx = f.path.startsWith("/etc/nginx/");
      const answer = nginx ? await desk.call("web.save", { path: f.path, text }) : await desk.call("fs.write", { path: f.path, text, encoding: f.encoding, mtime: force ? null : f.mtime, root: f.root });
      f.mtime = answer.mtime ?? (await desk.call("fs.read", { path: f.path, root: f.root })).mtime;
      f.saved = sent; toast(nginx ? "已保存，Nginx 已重新载入" : "已保存"); tabs();
      return true;
    } catch (error) {
      tabs();
      if (error.code === "permission" && !f.root) {
        if (await confirm(win, { title: "没有权限写这个文件", text: "可以用管理员身份保存。", ok: "以管理员身份保存" })) { f.root = true; return write(force); }
      } else if (error.code === "changed") {
        if (await confirm(win, { title: "文件已被别的程序改过", text: "继续保存会盖掉那些改动。", ok: "仍然保存", danger: true })) return write(true);
      } else if (error.code !== "cancelled") await confirm(win, { title: "没有保存", command: error.message, ok: "知道了" });
      return false;
    }
  }
  async function shut(f) {
    if (f.text !== f.saved) { show(f); if (!await confirm(win, { title: `不保存就关闭“${base(f.path)}”？`, text: "改动会丢失。", ok: "不保存", danger: true })) return; }
    files.splice(files.indexOf(f), 1);
    if (now === f) { now = null; show(files.at(-1) || null); } else tabs();
  }
  async function reload(asked) { const f = now; if (f.text !== f.saved && !await confirm(win, { title: "放弃没有保存的改动？", ok: "重新读取", danger: true })) return; files.splice(files.indexOf(f), 1); now = null; load(f.path, f.root); }
  const inFolder = () => (now ? now.path.replace(/[^/]*$/, "") : `${shell.facts.home}/`);
  async function ask() { const v = await form(win, { title: "打开文件", fields: [{ name: "path", label: "路径", mono: true, required: true, value: inFolder() }], ok: "打开" }); if (v) load(v.path.trim()); }
  async function create() { const v = await form(win, { title: "新建文件", fields: [{ name: "path", label: "路径", mono: true, required: true, value: `${inFolder()}新建文件.txt` }], ok: "新建" }); if (v) { const f = { path: v.path.trim(), text: "", saved: null, encoding: "utf-8", mtime: null, root: false }; files.push(f); show(f); } }
  async function saveAs() { const f = now, v = await form(win, { title: "另存为", fields: [{ name: "path", label: "路径", mono: true, required: true, value: f.path }], ok: "保存" }); if (v) { files.push({ ...f, path: v.path.trim(), saved: null, mtime: null }); show(files.at(-1)); write(); } }
  async function jump() { const v = await form(win, { title: "跳到行", fields: [{ name: "line", label: "行号", type: "number", required: true }], ok: "跳转" }); if (v) reach(area.value.split("\n").slice(0, v.line - 1).reduce((n, l) => n + l.length + 1, 0)); }
  function reach(from, to = from) { area.focus(); area.setSelectionRange(from, to); const line = area.value.slice(0, from).split("\n").length; area.scrollTop = Math.max(0, line * parseFloat(getComputedStyle(area).lineHeight) - area.clientHeight / 2); follow(); caret(); }

  function showFind() {
    if (!now) return;
    const word = el("input", { class: "input", placeholder: "查找", "aria-label": "查找", value: area.value.slice(area.selectionStart, area.selectionEnd).split("\n")[0], onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); step(e.shiftKey ? -1 : 1); } if (e.key === "Escape") hide(); } });
    const other = el("input", { class: "input", placeholder: "替换为", "aria-label": "替换为", onkeydown: (e) => { if (e.key === "Enter") one(); if (e.key === "Escape") hide(); } }), count = el("span", {});
    const spots = () => { const q = word.value.toLowerCase(), t = area.value.toLowerCase(), found = []; if (q) for (let i = t.indexOf(q); i >= 0 && found.length < 9999; i = t.indexOf(q, i + q.length)) found.push(i); return found; };
    const step = (way) => { const found = spots(); if (!found.length) { count.textContent = "没有找到"; return; } const at = way > 0 ? found.findIndex((i) => i >= area.selectionEnd) : found.findLastIndex((i) => i < area.selectionStart), i = at < 0 ? (way > 0 ? 0 : found.length - 1) : at; reach(found[i], found[i] + word.value.length); count.textContent = `${i + 1} / ${found.length}`; };
    const one = () => { if (area.value.slice(area.selectionStart, area.selectionEnd).toLowerCase() === word.value.toLowerCase() && word.value) { area.focus(); document.execCommand("insertText", false, other.value); } step(1); };
    const all = () => { const found = spots(); if (!found.length) return; let text = "", last = 0; for (const i of found) { text += area.value.slice(last, i) + other.value; last = i + word.value.length; } area.select(); document.execCommand("insertText", false, text + area.value.slice(last)); count.textContent = `已替换 ${found.length} 处`; };
    const hide = () => { finder.hidden = true; area.focus(); };
    mount(finder, word, tool("上一个", "chevron-left", () => step(-1)), tool("下一个", "chevron-right", () => step(1)), other, button("替换", "", one), button("全部替换", "", all), count, el("span", { class: "grow" }), tool("关闭", "x", hide));
    finder.hidden = false; word.focus(); word.select();
  }

  win.guard = () => {
    const dirty = files.filter((f) => f.text !== f.saved);
    if (!dirty.length || win.sure) return true;
    confirm(win, { title: dirty.length > 1 ? `${dirty.length} 个文件没有保存` : `“${base(dirty[0].path)}”没有保存`, text: "关闭会丢掉这些改动。", ok: "不保存，关闭", danger: true }).then((yes) => { if (yes) { win.sure = true; win.close(); } });
    return false;
  };
  win.receive = (next) => { if (next.path) load(next.path, next.root); };
  win.state = () => ({ path: now?.path || "", root: false });
  if (args.path) load(args.path, args.root); else show(null);
}
