// The server desktop's windows: open, focus, move, resize, snap, minimise into the dock, and the dialogs inside one.
// The three looks share this; what differs is where the buttons sit (sd.css) and how things move (MOTION).
import { el, icon, mount } from "/ui/ui.js";

const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

/** How each look moves. macOS: long, soft landings; Windows 11: short, decelerating; GNOME: springy scale. */
export const MOTION = {
  pure: { open: [260, "cubic-bezier(.16,1,.3,1)", .9], close: [170, "cubic-bezier(.4,0,.9,.6)", .94], dock: [380, "cubic-bezier(.32,.72,0,1)"], size: [320, "cubic-bezier(.32,.72,0,1)"], pop: [180, "cubic-bezier(.16,1,.3,1)"] },
  mica: { open: [220, "cubic-bezier(0,0,0,1)", .92], close: [130, "cubic-bezier(.7,0,1,.5)", .94], dock: [240, "cubic-bezier(.1,.9,.2,1)"], size: [250, "cubic-bezier(0,0,0,1)"], pop: [167, "cubic-bezier(0,0,0,1)"] },
  adwaita: { open: [250, "cubic-bezier(.16,1,.3,1)", .8], close: [160, "cubic-bezier(.4,0,1,1)", .85], dock: [260, "cubic-bezier(.25,.46,.45,.94)"], size: [250, "cubic-bezier(.25,.46,.45,.94)"], pop: [150, "cubic-bezier(.25,.46,.45,.94)"] },
};
export const lookNow = () => MOTION[document.documentElement.dataset.style] ? document.documentElement.dataset.style : "pure";
export function animate(node, frames, [duration, easing], options = {}) {
  return node.animate(frames, { duration: calm() ? 1 : duration, easing, ...options }).finished.catch(() => {});
}

const EDGE = 12;   // this close to a side of the desktop, a dragged window snaps
const SNAPS = {
  max: [0, 0, 1, 1], left: [0, 0, .5, 1], right: [.5, 0, .5, 1], tl: [0, 0, .5, .5], tr: [.5, 0, .5, .5], bl: [0, .5, .5, .5], br: [.5, .5, .5, .5],
  third1: [0, 0, 1 / 3, 1], third2: [1 / 3, 0, 1 / 3, 1], third3: [2 / 3, 0, 1 / 3, 1], wide: [0, 0, 2 / 3, 1],
};
/** Windows 11's layouts under the maximise button: groups of places */
const LAYOUTS = [["left", "right"], ["wide", "third3"], ["third1", "third2", "third3"], ["tl", "tr", "bl", "br"]];

/** Where a drag at (x, y) of the area would snap, or "". */
export function snapAt(area, x, y) {
  const left = x <= area.x + EDGE, right = x >= area.x + area.w - EDGE, high = y <= area.y + area.h * .22, low = y >= area.y + area.h * .78;
  if (left) return high ? "tl" : low ? "bl" : "left";
  if (right) return high ? "tr" : low ? "br" : "right";
  return y <= area.y + 4 ? "max" : "";
}
export function snapRect(area, name) {
  const [x, y, w, h] = SNAPS[name];
  return { x: Math.round(area.x + x * area.w), y: Math.round(area.y + y * area.h), w: Math.round(w * area.w), h: Math.round(h * area.h) };
}
/** A rectangle kept reachable: never larger than the area, its title bar always inside. */
export function clampRect(area, r, min = [320, 220]) {
  const w = Math.min(area.w, Math.max(min[0], r.w)), h = Math.min(area.h, Math.max(min[1], r.h));
  return { w, h, x: Math.max(area.x - w + 120, Math.min(area.x + area.w - 80, r.x)), y: Math.max(area.y, Math.min(area.y + area.h - 40, r.y)) };
}

/** Dialogs over ``host`` (a window, the desktop); ``touched``: one was clicked. */
export function sheetsOver(host, touched = () => {}) {
  let open = null;
  /** A dialog over the content. ``onClose`` gets what ``done(value)`` was called with (null: dismissed). */
  function sheet(content, { wide = false, onClose = null } = {}) {
    open?.done(null);
    const panel = el("div", { class: `sd-sheet ${wide ? "wide" : ""}`, role: "alertdialog", "aria-modal": "true" }, content);
    const scrim = el("div", { class: "sd-scrim", onpointerdown: (e) => { e.stopPropagation(); touched(); } }, panel);
    const before = document.activeElement;
    let over = false;
    const mine = { panel, done(value = null) {
      if (over) return;
      over = true;
      if (open === mine) open = null;
      const out = lookNow() === "pure" ? { transform: "translateY(-24px)", opacity: 0 } : { transform: "scale(.94)", opacity: 0 };
      animate(panel, [{ transform: "none", opacity: 1 }, out], [130, "ease-in"], { fill: "forwards" });
      animate(scrim, [{ opacity: 1 }, { opacity: 0 }], [140, "ease-in"], { fill: "forwards" }).then(() => scrim.remove());
      if (scrim.contains(document.activeElement)) before?.focus?.({ preventScroll: true });
      onClose?.(value);
    } };
    open = mine;
    scrim.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); mine.done(null); } });
    host.append(scrim);
    const motion = MOTION[lookNow()];
    animate(scrim, [{ opacity: 0 }, { opacity: 1 }], [160, "ease-out"]);
    animate(panel, [lookNow() === "pure" ? { transform: "translateY(-32px)", opacity: 0 } : lookNow() === "mica" ? { transform: "scale(1.05)", opacity: 0 } : { transform: "translateY(24px) scale(.96)", opacity: 0 }, { transform: "none", opacity: 1 }], motion.open);
    (panel.querySelector("[autofocus], input:not([type=checkbox]), textarea, select") || panel.querySelector(".btn-primary, button"))?.focus({ preventScroll: true });
    return mine;
  }
  return { sheet, get open() { return open; } };
}

export function windowManager(stage, { area, dockAt, changed }) {
  const windows = [];
  const ghost = el("div", { class: "sd-ghost", hidden: true });
  stage.append(ghost);
  let top = 10, active = null, sequence = 0, dragging = false;
  /** Its tab is in the background: there is no size to go by. */
  const unseen = () => !stage.clientWidth || !stage.clientHeight;
  const phone = () => !unseen() && stage.clientWidth < 700;

  function place(win, rect) {
    Object.assign(win, rect);
    Object.assign(win.el.style, { translate: `${rect.x}px ${rect.y}px`, width: `${rect.w}px`, height: `${rect.h}px` });
  }
  const rectOf = ({ x, y, w, h }) => ({ x, y, w, h });

  function focus(win) {
    if (!win || win.closing) return;
    if (win.hidden) { show(win); return; }
    if (active !== win) {
      active?.el.classList.remove("active");
      active = win;
      win.el.classList.add("active");
      win.el.style.zIndex = String(++top);
      changed();
    }
  }
  /** The desktop itself was clicked: no window is in front any more. */
  function blur() { if (active) { active.el.classList.remove("active"); active = null; changed(); } }
  function next() {
    const rest = windows.filter((w) => !w.hidden && !w.closing).sort((a, b) => b.el.style.zIndex - a.el.style.zIndex);
    active?.el.classList.remove("active");
    active = null;
    if (rest[0]) focus(rest[0]); else changed();
  }

  /** Move to ``rect`` as one gesture: the window is there at once, its picture glides. */
  function glide(win, rect, motion = MOTION[lookNow()].size) {
    const from = rectOf(win);
    place(win, rect);
    win.resized();
    return animate(win.el, [{ transformOrigin: "0 0", transform: `translate(${from.x - rect.x}px, ${from.y - rect.y}px) scale(${from.w / rect.w}, ${from.h / rect.h})` },
      { transformOrigin: "0 0", transform: "none" }], motion);
  }

  function snap(win, name) {
    if (!win.snapped) win.free = rectOf(win);
    win.snapped = win.el.dataset.snap = name;
    win.forced = false;
    glide(win, snapRect(area(), name));
    changed();
  }
  function unsnap(win, rect = null) {
    if (!win.snapped) return;
    win.snapped = "";
    win.forced = false;
    delete win.el.dataset.snap;
    if (rect) place(win, rect); else glide(win, clampRect(area(), win.free, win.min));
    win.resized();
    changed();
  }
  const toggleMax = (win) => (win.snapped === "max" ? unsnap(win) : snap(win, "max"));

  /** Into its icon in the dock, and back out of it. */
  function towardsDock(win) {
    const spot = dockAt(win.app.id), r = rectOf(win);
    const scale = Math.max(.04, spot.w / r.w);
    return { transformOrigin: "0 0", transform: `translate(${spot.x - r.x}px, ${spot.y - r.y}px) scale(${scale}, ${Math.max(.04, spot.w / r.h)})`, opacity: 0 };
  }
  function hide(win) {
    if (win.hidden) return;
    win.hidden = true;
    animate(win.el, [{ transformOrigin: "0 0", transform: "none", opacity: 1 }, { opacity: .85, offset: .6 }, towardsDock(win)], MOTION[lookNow()].dock)
      .then(() => { if (win.hidden) win.el.style.display = "none"; });
    win.told("hidden");
    next();
  }
  function show(win) {
    win.hidden = false;
    win.el.style.display = "";
    animate(win.el, [towardsDock(win), { opacity: 1, offset: .5 }, { transformOrigin: "0 0", transform: "none", opacity: 1 }], MOTION[lookNow()].dock);
    win.told("shown");
    focus(win);
  }

  function close(win) {
    if (win.closing || win.guard?.() === false) return;
    win.closing = true;
    windows.splice(windows.indexOf(win), 1);
    const [duration, easing, scale] = MOTION[lookNow()].close;
    animate(win.el, [{ opacity: 1, transform: "none" }, { opacity: 0, transform: `scale(${scale})` }], [duration, easing], { fill: "forwards" }).then(() => win.el.remove());
    win.dispose();
    next();
  }

  // -- the pointer on a title bar or an edge
  function drag(win, event) {
    if (event.button || event.target.closest("button, input, select, a, [data-no-drag], .segmented")) return;
    focus(win);
    if (phone()) return;
    const start = { x: event.clientX, y: event.clientY }, box = stage.getBoundingClientRect(), handle = event.currentTarget;
    let from = rectOf(win), moved = false, target = "", at = null, frame = 0;
    const draw = () => {
      frame = 0;
      win.x = from.x + at.x - start.x;
      win.y = Math.max(area().y, from.y + at.y - start.y);
      win.el.style.translate = `${win.x}px ${win.y}px`;
      const hit = snapAt(area(), at.x - box.left, at.y - box.top);
      if (hit !== target) { target = hit; preview(hit, win); }
    };
    const move = (e) => {
      at = { x: e.clientX, y: e.clientY };
      if (!moved) {
        if (Math.hypot(at.x - start.x, at.y - start.y) < 5) return;
        moved = dragging = true;
        handle.setPointerCapture(event.pointerId);
        stage.classList.add("dragging");
        win.el.classList.add("lifted");
        if (win.snapped) {  // it comes loose under the pointer at its own size
          const free = win.free, share = (start.x - box.left - win.x) / win.w;
          from = { ...free, x: start.x - box.left - free.w * share, y: win.y };
          unsnap(win, from);
        }
      }
      frame ||= requestAnimationFrame(draw);
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
      if (!moved) return;
      cancelAnimationFrame(frame);
      dragging = false;
      stage.classList.remove("dragging");
      win.el.classList.remove("lifted");
      preview("");
      if (target) { win.free = { ...from, x: Math.max(area().x, win.x), y: Math.max(area().y, win.y) }; const free = win.free; snap(win, target); win.free = free; }
      else { place(win, clampRect(area(), rectOf(win), win.min)); changed(); }
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
  }

  function preview(name, win) {
    if (!name) {
      if (!ghost.hidden) animate(ghost, [{ opacity: 1 }, { opacity: 0 }], [120, "ease-out"]).then(() => { if (!ghost.dataset.on) ghost.hidden = true; });
      delete ghost.dataset.on;
      return;
    }
    const r = snapRect(area(), name), fresh = !ghost.dataset.on;
    if (fresh) Object.assign(ghost.style, { transition: "none", translate: `${win.x + win.w * .1}px ${win.y + win.h * .1}px`, width: `${win.w * .8}px`, height: `${win.h * .8}px` });
    ghost.hidden = false;
    ghost.dataset.on = "1";
    ghost.style.zIndex = String(top - 1);
    if (fresh) { ghost.getBoundingClientRect(); ghost.style.transition = ""; }
    Object.assign(ghost.style, { translate: `${r.x}px ${r.y}px`, width: `${r.w}px`, height: `${r.h}px` });
  }

  function resize(win, event, side) {
    if (event.button) return;
    event.preventDefault();
    focus(win);
    const start = { x: event.clientX, y: event.clientY }, from = rectOf(win), handle = event.currentTarget;
    let at = start, frame = 0;
    handle.setPointerCapture(event.pointerId);
    stage.classList.add("dragging");
    const draw = () => {
      frame = 0;
      const dx = at.x - start.x, dy = at.y - start.y, r = { ...from };
      if (side.includes("e")) r.w = Math.max(win.min[0], from.w + dx);
      if (side.includes("s")) r.h = Math.max(win.min[1], from.h + dy);
      if (side.includes("w")) { r.w = Math.max(win.min[0], from.w - dx); r.x = from.x + from.w - r.w; }
      if (side.includes("n")) { r.y = Math.max(area().y, Math.min(from.y + dy, from.y + from.h - win.min[1])); r.h = from.y + from.h - r.y; }
      if (win.snapped) { win.snapped = ""; delete win.el.dataset.snap; }
      place(win, r);
      win.resized();
    };
    const move = (e) => { at = { x: e.clientX, y: e.clientY }; frame ||= requestAnimationFrame(draw); };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      stage.classList.remove("dragging");
      changed();
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
  }

  /** Windows 11: the layouts that open over the maximise button. */
  function layouts(win, button) {
    let timer = 0, flyout = null;
    const shut = () => { clearTimeout(timer); timer = setTimeout(() => { flyout?.remove(); flyout = null; }, 160); };
    button.addEventListener("pointerenter", () => {
      clearTimeout(timer);
      if (lookNow() !== "mica" || flyout || phone()) return;
      timer = setTimeout(() => {
        flyout = el("div", { class: "sd-layouts", onpointerenter: () => clearTimeout(timer), onpointerleave: shut }, LAYOUTS.map((group) => el("div", { class: "sd-layout" },
          group.map((name) => { const [x, y, w, h] = SNAPS[name];
            return el("button", { type: "button", "aria-label": "放到这里", style: `left:${x * 100}%;top:${y * 100}%;width:${w * 100}%;height:${h * 100}%`, onclick: () => { flyout?.remove(); flyout = null; snap(win, name); } }, el("i")); }))));
        win.el.append(flyout);
        animate(flyout, [{ opacity: 0, transform: "translateY(-8px)" }, { opacity: 1, transform: "none" }], MOTION.mica.pop);
      }, 420);
    });
    button.addEventListener("pointerleave", shut);
  }

  // -- a window
  function open(app, { rect = null, snapped = "", hidden = false, animateIn = true } = {}) {
    const caption = (name, label, glyph, act) => el("button", { type: "button", class: `sd-cap ${name}`, "aria-label": label, title: label, onclick: act }, icon(glyph, { size: 12 }));
    const win = { id: ++sequence, app, min: app.min || [360, 260], snapped: "", hidden: false, closing: false, free: null };
    const maximise = caption("max", "最大化", "square", () => toggleMax(win));
    const title = el("div", { class: "sd-title" }), lead = el("div", { class: "sd-tools lead" }), trail = el("div", { class: "sd-tools trail" });
    const mark = el("div", { class: "sd-mark" }, app.icon(16));
    const head = el("header", { class: "sd-head", onpointerdown: (e) => drag(win, e), ondblclick: (e) => { if (!e.target.closest("button, input, .segmented")) toggleMax(win); } },
      el("div", { class: "sd-caps" }, caption("close", "关闭", "x", () => close(win)), caption("min", "最小化", "minus", () => hide(win)), maximise),
      mark, lead, title, trail);
    const body = el("div", { class: "sd-body" });
    win.el = el("section", { class: "sd-win", role: "dialog", "aria-label": app.name, tabindex: "-1", "data-app": app.id, onpointerdown: () => focus(win) }, head, body,
      ["n", "s", "e", "w", "ne", "nw", "se", "sw"].map((side) => el("div", { class: `sd-edge ${side}`, onpointerdown: (e) => resize(win, e, side) })));
    layouts(win, maximise);

    // what an application gets
    const cleanups = [], loops = [], listeners = { shown: [], hidden: [], resized: [] };
    const sheets = sheetsOver(win.el, () => focus(win));
    Object.defineProperty(win, "dialog", { get: () => sheets.open });
    Object.assign(win, {
      sheet: sheets.sheet,
      body,
      title(text, sub = "") { mount(title, el("b", {}, text), sub ? el("span", {}, sub) : null); win.name = text; win.el.setAttribute("aria-label", text); changed(); },
      tools(start = [], end = []) { mount(lead, start); mount(trail, end); win.el.classList.toggle("has-tools", start.length + end.length > 0); },
      on(name, fn) { listeners[name].push(fn); },
      told(name) { for (const fn of listeners[name]) fn(); if (name === "shown") for (const loop of loops) loop.run(); },
      onClose(fn) { cleanups.push(fn); },
      /** ``fn`` now and every ``ms`` while the window can be seen; never twice at once. */
      every(ms, fn) {
        let timer = 0, busy = false, again = false;
        const loop = { async run() {
          clearTimeout(timer);
          if (busy) { again = true; return; }
          if (win.closing || win.hidden || document.hidden) return;
          busy = true;
          try { await fn(); } catch { /* fn shows its own errors */ }
          busy = false;
          if (win.closing) return;
          if (again) { again = false; loop.run(); } else if (ms) timer = setTimeout(loop.run, ms);
        } };
        loops.push(loop);
        cleanups.push(() => clearTimeout(timer));
        loop.run();
        return loop.run;
      },
      resized() { for (const fn of listeners.resized) fn(); },
      dispose() { for (const fn of cleanups.splice(0)) { try { fn(); } catch { /* the others still run */ } } },
      close: () => close(win), focus: () => focus(win), hide: () => hide(win), snap: (name) => snap(win, name), toggleMax: () => toggleMax(win),
    });
    title.append(el("b", {}, app.name));
    win.name = app.name;
    windows.push(win);
    stage.append(win.el);

    const field = unseen() ? { x: 0, y: 30, w: 1280, h: 720 } : area(), [w, h] = app.size || [860, 560], shift = (windows.length - 1) % 6 * 28;
    const middle = { w: Math.min(w, field.w - 24), h: Math.min(h, field.h - 24) };
    const start = rect || { ...middle, x: field.x + Math.max(12, (field.w - middle.w) / 2 - 60) + shift, y: field.y + Math.max(8, (field.h - middle.h) / 2.6 - 20) + shift };
    place(win, clampRect(field, start, win.min));
    if (phone() && !snapped) { snapped = "max"; win.forced = true; }
    if (snapped && SNAPS[snapped]) { win.free = rectOf(win); win.snapped = snapped; win.el.dataset.snap = snapped; place(win, snapRect(field, snapped)); }
    if (hidden) { win.hidden = true; win.el.style.display = "none"; }
    else {
      focus(win);
      const [duration, easing, scale] = MOTION[lookNow()].open;
      if (animateIn) animate(win.el, [{ opacity: 0, transform: `scale(${scale})` }, { opacity: 1, transform: "none" }], [duration, easing]);
    }
    return win;
  }

  /** The desktop changed size (or its bars moved): everything stays inside. */
  function refit() {
    if (dragging || unseen()) return;
    for (const win of windows) {
      if (phone() && !win.snapped) { win.free = rectOf(win); win.snapped = win.el.dataset.snap = "max"; win.forced = true; }
      else if (win.forced && !phone()) {  // full only for want of room, and there is room again
        win.forced = false;
        if (win.snapped === "max") { win.snapped = ""; delete win.el.dataset.snap; place(win, win.free); }
      }
      place(win, win.snapped ? snapRect(area(), win.snapped) : clampRect(area(), rectOf(win), win.min));
      win.resized();
    }
  }

  return {
    open, focus, blur, close, hide, show, refit, snap, unsnap, windows,
    get active() { return active; },
    /** A click on an application's icon in the dock. */
    toggle(list) {
      const seen = list.filter((w) => !w.hidden);
      if (!seen.length) { list.forEach(show); return; }
      if (seen.includes(active)) {
        if (list.length > 1) focus(list.filter((w) => w !== active).sort((a, b) => a.el.style.zIndex - b.el.style.zIndex)[0]);
        else hide(active);
      } else focus(seen.sort((a, b) => b.el.style.zIndex - a.el.style.zIndex)[0]);
    },
    hideAll() { for (const win of [...windows]) hide(win); },
    cycle() { const list = windows.filter((w) => !w.hidden).sort((a, b) => a.el.style.zIndex - b.el.style.zIndex); if (list.length > 1) focus(list[0]); },
  };
}
