// What the server desktop's applications are built from: tables, side bars, forms, dialogs, charts, long jobs.
// The controls themselves (.btn, .input, .switch, .segmented …) are the console's own, so every look already has them.
import { el, icon, mount, toast } from "/ui/ui.js";
import { MOTION, animate, lookNow } from "/ui/sd-windows.js";

export { el, icon, mount, toast };
export { bytes, copy } from "/ui/ui.js";

export const button = (label, glyph, onclick, cls = "") => el("button", { type: "button", class: `btn btn-sm ${cls}`, onclick }, glyph ? icon(glyph, { size: 15 }) : null, label);
export const tool = (label, glyph, onclick, cls = "") => el("button", { type: "button", class: `btn btn-sm btn-icon btn-ghost ${cls}`, title: label, "aria-label": label, onclick }, icon(glyph, { size: 16 }));
export const mono = (text) => el("code", { class: "sd-mono" }, text);
export const dot = (tone) => el("i", { class: `sd-dot ${tone}` });
export const loading = () => el("div", { class: "sd-loading" }, el("span", { class: "spinner" }));
export const blank = (glyph, title, text = "", action = null) => el("div", { class: "sd-blank" }, icon(glyph, { size: 34 }), el("b", {}, title), text ? el("p", {}, text) : null, action);

export function search(placeholder, onInput) {
  let timer = 0;
  const input = el("input", { class: "input", type: "search", placeholder, "aria-label": placeholder, spellcheck: "false", autocomplete: "off",
    oninput: () => { clearTimeout(timer); timer = setTimeout(() => onInput(input.value.trim()), 120); } });
  return Object.assign(el("label", { class: "input-icon sd-search" }, icon("search", { size: 14 }), input), { input });
}

/** ``options``: [[value, label]…] */
export function segmented(options, value, onPick) {
  const box = el("div", { class: "segmented", role: "group" }, options.map(([v, label]) => el("button", { type: "button", "aria-pressed": String(v === value), onclick: () => { set(v); onPick(v); } }, label)));
  const set = (v) => { [...box.children].forEach((node, i) => node.setAttribute("aria-pressed", String(options[i][0] === v))); };
  return Object.assign(box, { set });
}

export function toggle(checked, onChange, label = "") {
  const input = el("input", { type: "checkbox", role: "switch", checked, "aria-label": label });
  input.addEventListener("change", async () => {
    input.disabled = true;
    try { if (await onChange(input.checked) === false) input.checked = !input.checked; } catch { input.checked = !input.checked; } finally { input.disabled = false; }
  });
  return Object.assign(el("label", { class: "switch" }, input, el("span")), { input });
}

/** A settings list: ``rows`` of [title, description, control]. */
export function group(title, rows, foot = "") {
  return el("section", { class: "sd-group" }, title ? el("h3", {}, title) : null,
    el("div", { class: "sd-rows" }, rows.filter(Boolean).map(([name, text, control]) => el("div", { class: "sd-row" },
      el("div", { class: "sd-row-text" }, el("b", {}, name), text ? el("span", {}, text) : null), control ? el("div", { class: "sd-row-control" }, control) : null))), foot ? el("p", { class: "sd-foot" }, foot) : null);
}

// ---------------------------------------------------------------- menus

let openMenu = null;
export function closeMenu() { openMenu?.(); }
/** A menu at (x, y) of the page. ``items``: { label, icon, run, danger, checked, disabled, hint } or "-". */
export function menu(x, y, items, { cls = "", above = false } = {}) {
  closeMenu();
  const host = document.querySelector(".sd") || document.body;
  const list = items.filter((item, i, all) => item && !(item === "-" && (i === 0 || i === all.length - 1 || all[i - 1] === "-")));
  const node = el("div", { class: `sd-menu ${cls}`, role: "menu" }, list.map((item) => (item === "-" ? el("hr") : item.nodeType ? item
    : el("button", { type: "button", role: "menuitem", disabled: item.disabled, class: item.danger ? "danger" : "", onclick: () => { shut(); item.run?.(); } },
      el("span", { class: "sd-menu-icon" }, item.checked ? icon("check", { size: 14 }) : item.icon ? icon(item.icon, { size: 15 }) : null), el("span", {}, item.label), item.hint ? el("kbd", {}, item.hint) : null))));
  host.append(node);
  const box = host.getBoundingClientRect(), w = node.offsetWidth, h = node.offsetHeight;
  const left = Math.max(6, Math.min(x - box.left, box.width - w - 6)), flip = above || y - box.top + h > box.height - 6;
  Object.assign(node.style, { left: `${left}px`, top: `${flip ? Math.max(6, y - box.top - h) : y - box.top}px`, transformOrigin: `${x - box.left > left + w / 2 ? "right" : "left"} ${flip ? "bottom" : "top"}` });
  animate(node, [{ opacity: 0, transform: lookNow() === "mica" ? `translateY(${flip ? 8 : -8}px)` : "scale(.94)" }, { opacity: 1, transform: "none" }], MOTION[lookNow()].pop);
  const outside = (event) => { if (!node.contains(event.target)) shut(); };
  const keys = (event) => {
    const all = [...node.querySelectorAll("button:not(:disabled)")], at = all.indexOf(document.activeElement);
    if (event.key === "Escape") { shut(); event.stopPropagation(); }
    else if (event.key === "ArrowDown" || event.key === "ArrowUp") { event.preventDefault(); all[(at + (event.key === "ArrowDown" ? 1 : all.length - 1) + (at < 0 && event.key === "ArrowUp" ? 1 : 0)) % all.length]?.focus(); }
  };
  function shut() {
    if (openMenu !== shut) return;
    openMenu = null;
    removeEventListener("pointerdown", outside, true);
    removeEventListener("keydown", keys, true);
    removeEventListener("blur", shut);
    animate(node, [{ opacity: 1 }, { opacity: 0 }], [90, "ease-in"], { fill: "forwards" }).then(() => node.remove());
  }
  openMenu = shut;
  addEventListener("pointerdown", outside, true);
  addEventListener("keydown", keys, true);
  addEventListener("blur", shut);
  return shut;
}
/** The menu of a button: under it. */
export function menuUnder(node, items) { const r = node.getBoundingClientRect(); return menu(r.left, r.bottom + 4, items); }

// ---------------------------------------------------------------- questions

/** Ask before something that cannot be taken back; ``command``: what will run, in the system's own words. */
export function confirm(win, { title, text = "", command = "", ok = "确定", danger = false }) {
  return new Promise((resolve) => {
    const sheet = win.sheet([el("h2", {}, title), text ? el("p", {}, text) : null, command ? el("pre", { class: "sd-command" }, command) : null,
      el("footer", {}, el("button", { type: "button", class: "btn", onclick: () => sheet.done(false) }, "取消"),
        el("button", { type: "button", class: `btn ${danger ? "btn-danger solid" : "btn-primary"}`, onclick: () => sheet.done(true) }, ok))], { onClose: (value) => resolve(!!value) });
  });
}

/** A form; its values, or null. ``fields``: { name, label, type, value, options, placeholder, hint, required, mono, when }.
 *  ``submit(values)`` may do the work itself: the form stays open (with the error) until it succeeds. */
export function form(win, { title, text = "", fields, ok = "确定", danger = false, wide = false, submit = null }) {
  return new Promise((resolve) => {
    const inputs = {}, boxes = {};
    const values = () => Object.fromEntries(fields.filter((f) => f.name).map((f) => [f.name, f.type === "switch" ? inputs[f.name].checked : inputs[f.name].value]));
    const refresh = () => { const now = values(); for (const f of fields) if (f.when) boxes[f.name].hidden = !f.when(now); };
    const parts = fields.map((f) => {
      const shared = { name: f.name, id: `sdf-${f.name}`, placeholder: f.placeholder || "", spellcheck: "false", autocomplete: "off" };
      let node;
      if (f.type === "switch") { inputs[f.name] = el("input", { type: "checkbox", role: "switch", checked: !!f.value }); node = el("label", { class: "switch" }, inputs[f.name], el("span"), el("span", {}, f.label)); }
      else if (f.type === "select") node = inputs[f.name] = el("select", { ...shared, class: "select" }, f.options.map(([v, label]) => el("option", { value: v, selected: v === f.value }, label)));
      else if (f.type === "textarea") node = inputs[f.name] = el("textarea", { ...shared, class: `textarea ${f.mono ? "mono" : ""}`, rows: f.rows || 3 }, f.value || "");
      else node = inputs[f.name] = el("input", { ...shared, class: `input ${f.mono ? "mono" : ""}`, type: f.type || "text", value: f.value ?? "", list: f.list ? `sdl-${f.name}` : null });
      return boxes[f.name] = el("div", { class: "field" }, f.type === "switch" ? null : el("label", { for: shared.id }, f.label), node,
        f.list ? el("datalist", { id: `sdl-${f.name}` }, f.list.map((v) => el("option", { value: v }))) : null, f.hint ? el("span", { class: "hint" }, f.hint) : null);
    });
    const problem = el("p", { class: "error-text", role: "alert", hidden: true });
    const send = el("button", { type: "submit", class: `btn ${danger ? "btn-danger solid" : "btn-primary"}` }, ok);
    const node = el("form", { novalidate: true, oninput: refresh, onsubmit: async (event) => {
      event.preventDefault();
      const now = values(), missing = fields.find((f) => f.required && !boxes[f.name].hidden && !String(now[f.name]).trim());
      if (missing) { problem.textContent = `请填写${missing.label}`; problem.hidden = false; inputs[missing.name].focus(); return; }
      if (!submit) { sheet.done(now); return; }
      send.disabled = true;
      send.prepend(el("span", { class: "spinner" }));
      try { sheet.done((await submit(now)) ?? now); } catch (error) {
        if (error.code !== "cancelled") { problem.textContent = error.message; problem.hidden = false; }
      } finally { send.disabled = false; send.querySelector(".spinner")?.remove(); }
    } }, el("h2", {}, title), text ? el("p", {}, text) : null, el("div", { class: "sd-fields" }, parts), problem,
    el("footer", {}, el("button", { type: "button", class: "btn", onclick: () => sheet.done(null) }, "取消"), send));
    const sheet = win.sheet(node, { wide, onClose: resolve });
    refresh();
    const first = inputs[fields.find((f) => f.type !== "switch" && f.type !== "select")?.name];
    first?.select?.();
  });
}

/** Do ``fn``; a refusal is shown, a cancelled password is not. True when it worked. */
export async function attempt(fn, done = "") {
  try { await fn(); if (done) toast(done); return true; } catch (error) {
    if (error.code !== "cancelled" && error.code !== "closed") toast(error.message, { type: "bad", timeout: 8000 });
    return false;
  }
}

/** What went wrong in place of a view's content, with the way on. */
export function trouble(error, retry, extra = null) {
  if (error.code === "missing") return blank("package", error.message, "", extra);
  return blank(error.code === "sudo" ? "lock" : "circle-alert", error.code === "sudo" ? "需要管理员密码" : "没有读到", error.code === "sudo" ? "" : error.message,
    extra || button(error.code === "sudo" ? "输入密码" : "重试", error.code === "sudo" ? "key-round" : "refresh-cw", retry));
}

/** Follow a job the device runs (``{ job }`` as its operations return it): nothing to see when it is over at once, else
 *  its output in a dialog that can be left. The finished job; ``watch`` false: only wait. */
export async function follow(win, desk, started, { title = "", done = "" } = {}) {
  let job = started?.job;
  if (!job) return null;
  let sheet = null, output = null, text = "", offset = 0, left = false;
  const head = el("h2", {}, title || job.title), status = el("p", {}), stop = button("停止", "square", () => { stop.disabled = true; desk.call("job.stop", { id: job.id }).catch(() => {}); });
  const show = () => {
    output = el("pre", { class: "sd-output" });
    sheet = win.sheet([head, status, output, el("footer", {}, stop, button("放到后台", "minimize", () => { left = true; sheet.done(); }))], { wide: true, onClose: () => { sheet = null; left = true; } });
  };
  const began = Date.now();
  while (true) {
    let read;
    try { read = await desk.call("job.read", { id: job.id, offset, wait: 1 }, { quiet: true }); } catch (error) {
      if (error.code !== "offline") { sheet?.done(); throw error; }
      await new Promise((r) => setTimeout(r, 2000));
      continue;
    }
    offset = read.offset;
    text = (text + read.text).slice(-200000);
    job = read;
    if (job.state === "running" && !sheet && !left && Date.now() - began > 500 && !win.closing) show();
    if (output) {
      const low = output.scrollHeight - output.scrollTop - output.clientHeight < 40;
      output.textContent = screen(text);
      if (low) output.scrollTop = output.scrollHeight;
      status.textContent = `已运行 ${Math.round((Date.now() / 1000 - job.started) || 0)} 秒`;
    }
    if (job.state !== "running" && !read.text) break;
  }
  const words = screen(text).trim();
  if (job.state === "done") { sheet?.done(); if (done) toast(done); }
  else if (sheet) { status.textContent = job.state === "stopped" ? "已停止" : `没有成功（退出码 ${job.code}）`; status.className = "error-text"; stop.replaceWith(); mount(sheet.panel.querySelector("footer"), button("关闭", "", () => sheet.done(), "btn-primary")); }
  else if (job.state !== "stopped") toast(words.split("\n").slice(-3).join("\n") || `${job.title}：没有成功`, { type: "bad", timeout: 10000 });
  return { ...job, text: words };
}

/** What a terminal would show of a program's output: carriage returns write over the line, colours are left out. */
export function screen(text) {
  return text.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").split("\n").map((line) => { const parts = line.replace(/\r+$/, "").split("\r"); return parts.at(-1) || parts.at(-2) || ""; }).join("\n");
}

// ---------------------------------------------------------------- side bar and main

/** ``sections``: [title, [{ id, label, icon, badge }…]]; ``onPick(id)``. */
export function sidebar(win, sections, onPick) {
  const main = el("div", { class: "sd-main" }), nav = el("nav", { class: "sd-side" });
  const buttons = new Map();
  let current = "";
  function draw(list = sections) {
    sections = list;
    buttons.clear();
    mount(nav, list.filter(([, items]) => items.length).map(([title, items]) => [title ? el("h4", {}, title) : null, items.map((item) => {
      const node = el("button", { type: "button", class: "sd-nav", title: item.label, "aria-current": item.id === current ? "true" : null, onclick: () => pick(item.id), oncontextmenu: item.menu ? (e) => { e.preventDefault(); menu(e.clientX, e.clientY, item.menu()); } : null },
        item.node || icon(item.icon, { size: 16 }), el("span", {}, item.label), item.badge ? el("em", {}, item.badge) : null);
      buttons.set(item.id, node);
      return node;
    })]));
  }
  function mark(id) { current = id; for (const [key, node] of buttons) key === id ? node.setAttribute("aria-current", "true") : node.removeAttribute("aria-current"); }
  function pick(id) { mark(id); onPick(id); }
  draw();
  mount(win.body, el("div", { class: "sd-split" }, nav, main));
  return { main, draw, mark, pick, idOf: (node) => [...buttons].find(([, n]) => n === node)?.[0], get current() { return current; } };
}

// ---------------------------------------------------------------- table

/** A list of any length: only what can be seen is in the document. ``columns``: { key, label, width, align, render(row),
 *  sort(row), from } -- ``from``: shown only when the table is at least that wide. */
export function table({ columns, id = (row) => row.id, sort = null, multi = false, onOpen = null, onSelect = null, menu: rowMenu = null, empty = "没有内容", rowClass = null, height = 0, onDrag = null }) {
  let rows = [], shown = [], visible = columns, order = sort || { key: "", down: false }, anchor = null, single = null, frame = 0, rowH = height || 32;
  const selected = new Set(), nodes = new Map();
  const head = el("div", { class: "sd-thead", role: "row" }), space = el("div", { class: "sd-tspace" }), view = el("div", { class: "sd-tview", tabindex: "0", role: "grid", onscroll: () => { frame ||= requestAnimationFrame(paint); } }, space);
  const note = el("div", { class: "sd-tempty" }, empty);
  const node = el("div", { class: "sd-table" }, head, view, note);
  const watch = new ResizeObserver(() => { fit(); paint(); });
  watch.observe(view);

  function fit() {
    if (!height) rowH = parseFloat(getComputedStyle(node).getPropertyValue("--row")) || 32;
    const width = view.clientWidth;
    const next = columns.filter((c) => !c.from || width >= c.from);
    if (next.length === visible.length && head.childElementCount) return;
    visible = next;
    node.style.setProperty("--cols", visible.map((c) => c.width || "minmax(0,1fr)").join(" "));
    mount(head, visible.map((c) => el("button", { type: "button", class: `${c.align || ""} ${order.key === c.key ? (order.down ? "down" : "up") : ""}`, disabled: !c.sort, onclick: () => {
      order = { key: c.key, down: order.key === c.key ? !order.down : c.align === "end" };
      head.replaceChildren(); fit(); arrange(); paint();
    } }, c.label)));
    nodes.forEach((n) => n.node.remove());
    nodes.clear();
  }
  function arrange() {
    const column = columns.find((c) => c.key === order.key);
    shown = rows;
    if (column?.sort) {
      const value = new Map(rows.map((row) => [row, column.sort(row)]));
      shown = [...rows].sort((a, b) => { const x = value.get(a), y = value.get(b); return (typeof x === "string" ? x.localeCompare(y, "zh", { numeric: true }) : x - y) * (order.down ? -1 : 1); });
    }
    space.style.height = `${shown.length * rowH}px`;
    note.hidden = shown.length > 0;
  }
  function paint() {
    frame = 0;
    if (!head.childElementCount) fit();
    const first = Math.max(0, Math.floor(view.scrollTop / rowH) - 4), last = Math.min(shown.length, Math.ceil((view.scrollTop + view.clientHeight) / rowH) + 4);
    const keep = new Set();
    for (let i = first; i < last; i += 1) {
      const row = shown[i], key = id(row);
      keep.add(key);
      let entry = nodes.get(key);
      if (!entry) {
        const cells = visible.map((c) => el("div", { class: `sd-td ${c.align || ""}`, role: "gridcell" }));
        entry = { cells, last: [], node: el("div", { class: "sd-tr", role: "row" }, cells) };
        entry.node.dataset.key = key;
        entry.node.draggable = !!onDrag;
        nodes.set(key, entry);
        space.append(entry.node);
      }
      entry.node.style.transform = `translateY(${i * rowH}px)`;
      entry.node.className = `sd-tr ${selected.has(key) ? "selected" : ""} ${i % 2 ? "odd" : ""} ${rowClass?.(row) || ""}`;
      visible.forEach((c, at) => {
        const value = c.render ? c.render(row) : row[c.key] ?? "";
        if (value?.nodeType || Array.isArray(value)) { entry.cells[at].replaceChildren(...[value].flat().filter((v) => v !== null && v !== undefined)); entry.last[at] = null; }
        else if (entry.last[at] !== value) { entry.cells[at].textContent = value; entry.last[at] = value; }
      });
    }
    for (const [key, entry] of nodes) if (!keep.has(key)) { entry.node.remove(); nodes.delete(key); }
  }
  const picked = () => shown.filter((row) => selected.has(id(row)));
  const told = () => { paint(); onSelect?.(picked()); };
  function choose(key, event = {}) {
    if (multi && event.shiftKey && anchor !== null) {
      const keys = shown.map(id), a = keys.indexOf(anchor), b = keys.indexOf(key);
      selected.clear();
      keys.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((k) => selected.add(k));
    } else if (multi && (event.ctrlKey || event.metaKey)) { selected.has(key) ? selected.delete(key) : selected.add(key); anchor = key; }
    else { selected.clear(); selected.add(key); anchor = key; }
    told();
  }
  const keyAt = (event) => event.target.closest(".sd-tr")?.dataset.key;
  const real = (text) => shown.map(id).find((k) => String(k) === text);
  view.addEventListener("pointerdown", (event) => {
    if (event.button === 1) return;
    const key = real(keyAt(event));
    if (key === undefined) { if (selected.size && event.target.closest(".sd-tview") && !event.target.closest("button, input")) { selected.clear(); told(); } return; }
    if (event.target.closest("button, input, .switch")) return;
    single = null;
    if (selected.has(key) && (event.button === 2 || (onDrag && !event.shiftKey && !event.ctrlKey && !event.metaKey))) { if (event.button === 0) single = key; return; }  // perhaps all of them are about to be dragged
    choose(key, event);
  });
  view.addEventListener("click", (event) => { if (single !== null && selected.size > 1 && real(keyAt(event)) === single) choose(single); single = null; });
  view.addEventListener("dragstart", (event) => { if (picked().length) onDrag?.(event, picked()); });
  view.addEventListener("dblclick", (event) => { const key = real(keyAt(event)); if (key !== undefined && !event.target.closest("button, input, .switch")) onOpen?.(shown.find((row) => id(row) === key)); });
  view.addEventListener("contextmenu", (event) => { if (!rowMenu) return; event.preventDefault(); const items = rowMenu(real(keyAt(event)) === undefined ? [] : picked()); if (items?.length) menu(event.clientX, event.clientY, items); });
  view.addEventListener("keydown", (event) => {
    if (event.target !== view) return;
    const keys = shown.map(id), at = keys.indexOf(anchor);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const to = Math.max(0, Math.min(keys.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)));
      if (keys.length) { choose(keys[to]); reveal(to); }
    } else if (event.key === "Enter" && picked().length) onOpen?.(picked()[0]);
    else if (multi && event.key === "a" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); keys.forEach((k) => selected.add(k)); told(); }
  });
  function reveal(i) { const y = i * rowH; if (y < view.scrollTop) view.scrollTop = y; else if (y + rowH > view.scrollTop + view.clientHeight) view.scrollTop = y + rowH - view.clientHeight; }
  return {
    el: node, view, get rows() { return rows; }, get selection() { return picked(); }, get shown() { return shown; },
    set(next, { keep = true } = {}) {
      rows = next;
      if (!keep) { selected.clear(); view.scrollTop = 0; anchor = null; }
      const known = new Set(rows.map(id));
      for (const key of selected) if (!known.has(key)) selected.delete(key);
      arrange(); paint();
      if (!keep) onSelect?.([]);
    },
    select(keys) { selected.clear(); keys.forEach((k) => selected.add(k)); anchor = keys[0] ?? null; const i = shown.findIndex((row) => id(row) === keys[0]); if (i >= 0) reveal(i); told(); },
    empty(text) { mount(note, text); }, dispose() { watch.disconnect(); },
  };
}

// ---------------------------------------------------------------- charts

/** A small history, newest at the right. ``lines``: [{ color: "--a CSS variable", get(sample) }]; ``max``: fixed top, or 0
 *  for the largest value in sight; ``format(value)`` for the reading under the pointer. */
export function chart({ lines, max = 100, format = (v) => `${Math.round(v)}%`, points = 60 }) {
  const canvas = el("canvas", { "aria-hidden": "true" }), tip = el("span", { class: "sd-tip", hidden: true });
  const node = el("div", { class: "sd-chart" }, canvas, tip);
  let samples = [], hover = null;
  function draw() {
    const w = node.clientWidth, h = node.clientHeight, ratio = devicePixelRatio || 1;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) { canvas.width = Math.round(w * ratio); canvas.height = Math.round(h * ratio); }
    const g = canvas.getContext("2d"), style = getComputedStyle(node);
    g.setTransform(ratio, 0, 0, ratio, 0, 0);
    g.clearRect(0, 0, w, h);
    g.strokeStyle = style.getPropertyValue("--border");
    g.lineWidth = 1;
    for (let i = 1; i < 4; i += 1) { const y = Math.round(h * i / 4) + .5; g.beginPath(); g.moveTo(0, y); g.lineTo(w, y); g.stroke(); }
    const seen = samples.slice(-points), step = w / (points - 1), x = (i) => w - (seen.length - 1 - i) * step;
    const peak = max || Math.max(1, ...lines.flatMap((line) => seen.map(line.get))) * 1.15;
    for (const line of lines) {
      const color = style.getPropertyValue(line.color).trim() || line.color, y = (v) => h - 1.5 - Math.min(1, v / peak) * (h - 4);
      if (seen.length < 2) continue;
      g.beginPath();
      seen.forEach((sample, i) => {
        const px = x(i), py = y(line.get(sample));
        if (!i) { g.moveTo(px, py); return; }
        const qx = x(i - 1), qy = y(line.get(seen[i - 1])), half = (qx + px) / 2;
        g.bezierCurveTo(half, qy, half, py, px, py);
      });
      g.strokeStyle = color; g.lineWidth = 1.75; g.lineJoin = "round"; g.stroke();
      if (line.fill !== false) {
        g.lineTo(w, h); g.lineTo(x(0), h); g.closePath();
        const paint = g.createLinearGradient(0, 0, 0, h);
        try { paint.addColorStop(0, `color-mix(in srgb, ${color} 34%, transparent)`); paint.addColorStop(1, `color-mix(in srgb, ${color} 3%, transparent)`); g.fillStyle = paint; g.fill(); }
        catch { g.globalAlpha = .16; g.fillStyle = color; g.fill(); g.globalAlpha = 1; }  // a canvas without color-mix
      }
    }
    if (hover !== null && seen.length > 1) {
      const i = Math.max(0, Math.min(seen.length - 1, Math.round((hover - x(0)) / step))), px = x(i);
      g.strokeStyle = style.getPropertyValue("--text-3"); g.lineWidth = 1; g.beginPath(); g.moveTo(px, 0); g.lineTo(px, h); g.stroke();
      tip.textContent = `${when(seen[i].time, true).slice(11)}  ${lines.map((l) => format(l.get(seen[i]))).join(" / ")}`;
      tip.style.left = `${Math.max(0, Math.min(w - tip.offsetWidth, px - tip.offsetWidth / 2))}px`;
    }
  }
  node.addEventListener("pointermove", (event) => { hover = event.offsetX; tip.hidden = false; draw(); });
  node.addEventListener("pointerleave", () => { hover = null; tip.hidden = true; draw(); });
  const watch = new ResizeObserver(draw);
  watch.observe(node);
  return { el: node, set(next) { samples = next; draw(); }, dispose() { watch.disconnect(); } };
}

/** A bar that fills up; it turns to the warning colours by itself. */
export function meter(percent) {
  const node = el("div", { class: "sd-meter" }, el("i"));
  const set = (value) => { const p = Math.max(0, Math.min(100, value || 0)); node.firstChild.style.transform = `scaleX(${p / 100})`; node.dataset.tone = p >= 92 ? "bad" : p >= 80 ? "warn" : ""; };
  set(percent);
  return Object.assign(node, { set });
}

export const rate = (n) => (n < 1024 ? `${Math.round(n)} B/s` : n < 1048576 ? `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB/s` : `${(n / 1048576).toFixed(1)} MB/s`);
export const percent = (n) => `${n < 10 ? n.toFixed(1) : Math.round(n)}%`;
export function span(seconds) {
  const d = Math.floor(seconds / 86400), h = Math.floor(seconds % 86400 / 3600), m = Math.floor(seconds % 3600 / 60);
  return d ? `${d} 天 ${h} 小时` : h ? `${h} 小时 ${m} 分` : m ? `${m} 分` : `${Math.round(seconds)} 秒`;
}
let clock = null, dayNow = "", dayAt = 0;
/** The server's own zone: its files and logs are read in its time, wherever the reader sits. */
export function setZone(zone) {
  const parts = { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" };
  try { clock = new Intl.DateTimeFormat("sv-SE", { ...parts, timeZone: zone || undefined }); } catch { clock = new Intl.DateTimeFormat("sv-SE", parts); }
  dayAt = 0;
}
/** A point in time (seconds), short: today's by the clock. */
export function when(seconds, full = false) {
  if (!seconds) return "";
  if (!clock) setZone("");
  if (Date.now() - dayAt > 60000) { dayAt = Date.now(); dayNow = clock.format(dayAt).slice(0, 10); }
  const text = clock.format(seconds * 1000);
  return full ? text : text.startsWith(dayNow) ? `今天 ${text.slice(11, 16)}` : text.slice(0, 16);
}
export const quote = (text) => (/^[\w@%+=:,./-]+$/.test(text) ? text : `'${String(text).replace(/'/g, "'\\''")}'`);
