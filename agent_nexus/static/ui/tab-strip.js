// The tab strip of a remote window (tab-window.js): browser-like tabs that shrink, scroll, close, and are dragged.
//
// The strip only handles what happens *inside* it: a tab follows the pointer along the bar and its neighbours make
// room. The moment the pointer leaves the bar with it the strip hands the drag over (``on.tear``) and lets go --
// a page cannot draw outside its window, so what follows the pointer over the screen is a real window, moved by the
// desktop app (desktop/src-tauri/src/tab_windows.rs), or in a browser the window that opens where it is dropped.
import { el, icon } from "/ui/ui.js";
import { osMark } from "/ui/os-icons.js";
import { DRAG_START, dragLayout, insertAt, leftBar, moved, tabLabels } from "/ui/tab-layout.js";

const LONG_PRESS_MS = 450;
const SETTLE_MS = 160;

/** The tab's picture: the remote system for a desktop, a prompt in the shell's colour for a terminal. */
function tabIcon(tab) {
  if (tab.state === "connecting") return el("span", { class: "tw-spin", role: "img", "aria-label": "连接中" });
  if (tab.kind === "terminal") return el("span", { class: "tw-prompt", dataset: { shell: shellTone(tab.shell) }, "aria-hidden": "true" });
  const mark = osMark(tab.os, { size: 16 });
  return mark ? el("span", { class: "tw-os", title: mark.label, html: mark.svg }) : icon("monitor", { size: 15 });
}

function shellTone(shell = "") {
  if (/^(pwsh|powershell)/.test(shell)) return "ps";
  if (shell === "cmd") return "cmd";
  return /^wsl/.test(shell) ? "wsl" : "sh";
}

/**
 * on.select(id) / on.close(id) / on.order(ids) / on.menu(id, x, y) / on.add() / on.more(button)
 * on.lift(id, event, grab): the tab starts to move; true = someone else moves it (a window's only tab moves the window)
 * on.tear(id, event, grab): the pointer left the bar with it; true = taken over, the strip is done with it
 * on.float(event) / on.drop(event) / on.cancel(): the pointer after a tear() that answered "page"
 * ``grab``: the pointer's place in the tab, { x, y }
 */
export function createTabStrip(on) {
  const list = el("div", { class: "tw-tabs", role: "tablist", "aria-label": "标签页" });
  const add = el("button", { class: "tw-btn tw-add", type: "button", title: "新建标签页", "aria-label": "新建标签页", onclick: () => on.add() },
    icon("plus", { size: 15 }));
  const more = el("button", { class: "tw-btn tw-more", type: "button", title: "新建…", "aria-label": "选择要新建的标签页", "aria-haspopup": "menu",
    onclick: () => on.more(more) }, icon("chevron-down", { size: 14 }));
  const node = el("div", { class: "tw-strip" }, list, el("div", { class: "tw-strip-end" }, add, more));
  /** id -> { root, icon, name, detail, close, key } -- kept while the tab lives, so a drag never loses its element */
  const nodes = new Map();
  let order = [];
  let active = null;
  let drag = null;
  let ghost = null;

  function build(id) {
    const parts = { icon: el("span", { class: "tw-icon" }), name: el("span", { class: "tw-name" }), detail: el("span", { class: "tw-detail" }) };
    parts.close = el("button", { class: "tw-x", type: "button", tabindex: "-1", title: "关闭标签页", "aria-label": "关闭标签页",
      onclick: (event) => { event.stopPropagation(); on.close(id); } }, icon("x", { size: 12 }));
    parts.root = el("div", { class: "tw-tab", role: "tab", dataset: { id },
      onpointerdown: (event) => press(event, id),
      oncontextmenu: (event) => { event.preventDefault(); on.menu(id, event.clientX, event.clientY); },
      onauxclick: (event) => { if (event.button === 1) { event.preventDefault(); on.close(id); } },
      onmousedown: (event) => event.preventDefault(),  // the keyboard stays in the page; no autoscroll on a middle click
      onkeydown: (event) => key(event, id) },
    parts.icon, el("span", { class: "tw-text" }, parts.name, parts.detail), parts.close);
    return parts;
  }

  function key(event, id) {
    const at = order.indexOf(id);
    const go = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: order.length - 1 }[event.key];
    if (go !== undefined) {
      event.preventDefault();
      const next = order[(go + order.length) % order.length];
      on.select(next);
      nodes.get(next)?.root.focus();
    } else if (event.key === "Enter" || event.key === " ") { event.preventDefault(); on.select(id); }
    else if (event.key === "Delete") { event.preventDefault(); on.close(id); }
    else if (event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey)) {
      event.preventDefault();
      const box = event.currentTarget.getBoundingClientRect();
      on.menu(id, box.left + 8, box.bottom);
    }
  }

  function set(tabs, activeId) {
    const labels = tabs.length ? tabLabels(tabs) : [];
    order = tabs.map((tab) => tab.id);
    for (const [id, parts] of nodes) if (!order.includes(id)) { parts.root.remove(); nodes.delete(id); }
    tabs.forEach((tab, i) => {
      let parts = nodes.get(tab.id);
      if (!parts) { parts = build(tab.id); nodes.set(tab.id, parts); }
      const { name, detail, same } = labels[i];
      const { root } = parts;
      root.classList.toggle("active", tab.id === activeId);
      root.classList.toggle("same", same && tabs.length > 1);
      root.dataset.kind = tab.kind;
      root.dataset.state = tab.state || "";
      root.setAttribute("aria-selected", String(tab.id === activeId));
      root.tabIndex = tab.id === activeId ? 0 : -1;
      root.title = [`${name}${detail ? ` — ${detail}` : ""}`, tab.tip].filter(Boolean).join("\n");
      parts.name.textContent = name;
      parts.detail.textContent = detail || "";
      const picture = [tab.kind, tab.state === "connecting", tab.shell, tab.os].join("|");
      if (parts.key !== picture) { parts.key = picture; parts.icon.replaceChildren(tabIcon(tab)); }
      if (list.children[i] !== root) list.insertBefore(root, list.children[i] || null);
    });
    if (active !== activeId) {
      active = activeId;
      nodes.get(activeId)?.root.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  const boxes = () => order.map((id) => {
    const root = nodes.get(id).root;
    return { left: root.offsetLeft, width: root.offsetWidth };
  });
  const bar = () => (node.closest(".tw-bar") || node).getBoundingClientRect();
  const toList = (clientX) => clientX - list.getBoundingClientRect().left + list.scrollLeft;

  // -- dragging
  function press(event, id) {
    if (event.button !== 0 || event.target.closest(".tw-x") || drag) return;
    on.select(id);
    const root = nodes.get(id)?.root;
    if (!root) return;
    if (event.pointerType === "touch") { longPress(event, id); return; }
    const box = root.getBoundingClientRect();
    drag = { id, pointer: event.pointerId, x: event.clientX, y: event.clientY, scroll: list.scrollLeft, phase: "pressed",
      grab: { x: event.clientX - box.left, y: event.clientY - box.top } };
    // the strip keeps the pointer: it outlives a redraw and hears the pointer outside the window too
    try { node.setPointerCapture(event.pointerId); } catch { /* a synthetic event */ }
    node.addEventListener("pointermove", move);
    node.addEventListener("pointerup", up);
    node.addEventListener("pointercancel", cancel);
    window.addEventListener("keydown", escape, true);
  }

  function longPress(event, id) {
    const timer = setTimeout(() => { stop(); on.menu(id, event.clientX, event.clientY); }, LONG_PRESS_MS);
    const stop = () => {
      clearTimeout(timer);
      for (const type of ["pointerup", "pointercancel", "pointermove"]) window.removeEventListener(type, check);
    };
    const check = (e) => { if (e.type !== "pointermove" || Math.hypot(e.clientX - event.clientX, e.clientY - event.clientY) > 8) stop(); };
    for (const type of ["pointerup", "pointercancel", "pointermove"]) window.addEventListener(type, check);
  }

  function move(event) {
    if (!drag || event.pointerId !== drag.pointer) return;
    if (drag.phase === "pressed") {
      if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < DRAG_START) return;
      if (on.lift?.(drag.id, event, drag.grab)) { finish(); return; }
      drag.phase = "sliding";
      drag.boxes = boxes();
      drag.from = order.indexOf(drag.id);
      node.classList.add("dragging");
      nodes.get(drag.id).root.classList.add("lifted");
    }
    if (drag.phase === "handing") return;  // the app is taking it over
    const out = leftBar(bar(), event.clientX, event.clientY);
    if (drag.phase === "sliding" && out) {
      const taken = on.tear(drag.id, event, drag.grab);
      if (taken === "page") {
        drag.phase = "floating";
        nodes.get(drag.id).root.classList.add("floating");
      } else if (taken) {
        const mine = drag;
        drag.phase = "handing";
        // refused after all (no window could be made): the tab slides back
        Promise.resolve(taken).then((ok) => { if (drag === mine) { if (ok) finish(); else cancel(); } });
        return;
      }
    }
    if (drag.phase === "floating") {
      if (!out) {  // back over its own bar
        drag.phase = "sliding";
        nodes.get(drag.id).root.classList.remove("floating");
        on.cancel?.();
      } else {
        settle(drag.boxes.map(() => 0), event.clientX - drag.x, event.clientY - drag.y);
        on.float?.(event);
        return;
      }
    }
    const layout = dragLayout(drag.boxes, drag.from, event.clientX - drag.x + list.scrollLeft - drag.scroll);
    drag.to = layout.to;
    settle(layout.shift);
  }

  function settle(shift, x = null, y = 0) {
    order.forEach((id, i) => {
      const own = id === drag.id && x !== null;
      nodes.get(id).root.style.transform = own ? `translate(${x}px, ${y}px)` : shift[i] ? `translateX(${shift[i]}px)` : "";
    });
  }

  function up(event) {
    if (!drag || event.pointerId !== drag.pointer) return;
    const { phase, id, from, to } = drag;
    if (phase === "floating") {
      finish();
      on.drop?.(event);
      return;
    }
    if (phase === "sliding" && to !== undefined && to !== from) {
      const root = nodes.get(id).root;
      const before = root.getBoundingClientRect().left;
      const ids = moved(order, from, to);
      finish();
      on.order(ids);
      glide(root, before);
      return;
    }
    const root = nodes.get(id)?.root;
    const before = root?.getBoundingClientRect().left;
    finish();
    if (phase === "sliding" && root) glide(root, before);
  }

  /** The tab goes the last few pixels from where it was let go. */
  function glide(root, before) {
    const rest = before - root.getBoundingClientRect().left;
    if (Math.abs(rest) < 1) return;
    root.animate([{ transform: `translateX(${rest}px)` }, { transform: "none" }], { duration: SETTLE_MS, easing: "cubic-bezier(.2, 0, 0, 1)" });
  }

  function cancel() {
    if (!drag) return;
    if (drag.phase === "floating") on.cancel?.();
    finish();
  }
  function escape(event) {
    if (event.key !== "Escape" || drag?.phase === "pressed") return;
    event.preventDefault();
    event.stopPropagation();
    cancel();
  }

  function finish() {
    if (!drag) return;
    const { pointer } = drag;
    drag = null;
    node.classList.remove("dragging");
    for (const { root } of nodes.values()) { root.style.transform = ""; root.classList.remove("lifted", "floating"); }
    try { node.releasePointerCapture(pointer); } catch { /* already gone */ }
    node.removeEventListener("pointermove", move);
    node.removeEventListener("pointerup", up);
    node.removeEventListener("pointercancel", cancel);
    window.removeEventListener("keydown", escape, true);
  }

  // -- a tab from another window, held over this strip: its place opens up under the pointer
  function preview(tab, clientX) {
    const at = insertAt(boxes(), toList(clientX));  // the tabs stand where the open place has pushed them: over it nothing changes
    if (!ghost) {
      ghost = el("div", { class: "tw-tab ghost", "aria-hidden": "true", dataset: { kind: tab.kind } },
        el("span", { class: "tw-icon" }, tabIcon({ ...tab, state: "" })),
        el("span", { class: "tw-text" }, el("span", { class: "tw-name" }, tab.name || tab.device), el("span", { class: "tw-detail" }, tab.detail || "")));
    }
    const before = at < order.length ? nodes.get(order[at]).root : null;
    if (ghost.nextSibling !== before || !ghost.isConnected) list.insertBefore(ghost, before);
    return at;
  }
  /** Take the preview away; the index it was at (the end when there was none). */
  function clearPreview() {
    if (!ghost) return order.length;
    const at = [...list.children].indexOf(ghost);
    ghost.remove();
    ghost = null;
    return at < 0 ? order.length : at;
  }

  list.addEventListener("wheel", (event) => {
    if (list.scrollWidth <= list.clientWidth) return;
    event.preventDefault();
    list.scrollLeft += Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
  }, { passive: false });

  return { node, set, preview, clearPreview, more, dragging: () => Boolean(drag && drag.phase !== "pressed"),
    /** the first tab's place in the page: a torn-off window puts its only tab under the pointer (an empty strip says
     *  where one will be: .tw-tabs' padding, .tw-tab's height) */
    firstTab: () => {
      const tab = order.length ? nodes.get(order[0]).root.getBoundingClientRect() : null;
      const box = list.getBoundingClientRect();
      return tab ? { x: tab.left, y: tab.top } : { x: box.left + 9, y: box.bottom - 35 };
    } };
}
