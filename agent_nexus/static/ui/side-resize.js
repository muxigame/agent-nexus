// The chat's session list can be made wider or narrower (docs/agent-chat.md §3): a splitter on its right edge.
// Drag it, or focus it and use ←/→ (16px), Home/End; a double-click goes back to the default width. The width is
// a per-viewer preference in the chat's stored state (`sideWidth`), applied as --chat-side-user on the chat root;
// ui.css keeps the default (272px, 248px under 1000px) when it is not set and ignores it in the phone drawer.
// The pure helpers are tested from node (tests/side_resize.test.cjs).

export const SIDE_MIN = 200;
export const SIDE_MAX = 480;
/** The chat column never gets narrower than this because of the list. */
export const CHAT_MIN = 420;
export const SIDE_STEP = 16;

/** The widest the list may be in a chat this wide (never under SIDE_MIN). */
export function sideMax(containerWidth) {
  const room = Number.isFinite(containerWidth) && containerWidth > 0 ? containerWidth - CHAT_MIN : SIDE_MAX;
  return Math.max(SIDE_MIN, Math.min(SIDE_MAX, Math.floor(room)));
}

/** A width kept between SIDE_MIN and sideMax(containerWidth), in whole pixels. */
export function clampWidth(width, containerWidth) {
  const value = Number(width);
  if (!Number.isFinite(value)) return null;
  return Math.max(SIDE_MIN, Math.min(sideMax(containerWidth), Math.round(value)));
}

/** A stored `sideWidth` that can be used (a number in range), else null: the default width applies. */
export function storedWidth(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= SIDE_MIN && value <= SIDE_MAX ? Math.round(value) : null;
}

/** The width a key on the splitter asks for, or null for a key it does not handle. */
export function keyWidth(key, width, containerWidth) {
  const max = sideMax(containerWidth);
  if (key === "ArrowLeft") return clampWidth(width - SIDE_STEP, containerWidth);
  if (key === "ArrowRight") return clampWidth(width + SIDE_STEP, containerWidth);
  if (key === "Home") return SIDE_MIN;
  if (key === "End") return max;
  return null;
}

/**
 * Put the splitter on `side` (the chat's <aside>) and restore the stored width on `root` (the .chat element).
 * `store` is the chat's chatStore. `make(tag, attrs)` creates the element (ui.js `el`). Returns {handle, reset}.
 */
export function mountSideResize({ root, side, store, make }) {
  let width = storedWidth(store.read().sideWidth);   // the owner's choice; null = the default
  const containerWidth = () => root.getBoundingClientRect().width || root.clientWidth || 0;
  const current = () => Math.round(side.getBoundingClientRect().width) || clampWidth(width ?? 272, containerWidth());
  const handle = make("div", {
    class: "chat-side-resize", role: "separator", tabindex: "0", "aria-orientation": "vertical", "aria-label": "调整会话列表宽度",
    title: "拖动调整宽度，双击恢复默认", "aria-valuemin": String(SIDE_MIN), "aria-valuemax": String(SIDE_MAX),
  });

  function apply(next, { save = false } = {}) {
    width = next;
    if (width === null) root.style.removeProperty("--chat-side-user");
    else root.style.setProperty("--chat-side-user", `${clampWidth(width, containerWidth())}px`);
    if (save) store.write({ sideWidth: width === null ? undefined : width });
    sync();
  }
  function sync() {
    const max = sideMax(containerWidth());
    handle.setAttribute("aria-valuemax", String(max));
    handle.setAttribute("aria-valuenow", String(Math.min(max, Math.max(SIDE_MIN, current()))));
  }
  function reset() { apply(null, { save: true }); }

  handle.addEventListener("pointerdown", (down) => {
    if (down.button !== 0) return;
    down.preventDefault();
    const startX = down.clientX, start = current();
    try { handle.setPointerCapture(down.pointerId); } catch { /* an old engine: window listeners below still follow */ }
    root.classList.add("side-resizing");
    const move = (e) => {
      if (e.pointerId !== down.pointerId) return;
      if (e.pointerType === "mouse" && e.buttons === 0) { finish(e); return; }
      apply(clampWidth(start + (e.clientX - startX), containerWidth()));
    };
    let done = false;
    const finish = (e) => {
      if (done || (e && e.pointerId !== undefined && e.pointerId !== down.pointerId)) return;
      done = true;
      for (const [name, fn] of off) window.removeEventListener(name, fn);
      handle.removeEventListener("lostpointercapture", finish);
      root.classList.remove("side-resizing");
      if (width !== null && width !== start) store.write({ sideWidth: width });
    };
    // on window: captured events bubble up to it, and without capture the drag still follows a pointer that left the handle
    const off = [["pointermove", move], ["pointerup", finish], ["pointercancel", finish]];
    for (const [name, fn] of off) window.addEventListener(name, fn);
    handle.addEventListener("lostpointercapture", finish);
  });
  handle.addEventListener("dblclick", reset);
  handle.addEventListener("keydown", (event) => {
    const next = keyWidth(event.key, current(), containerWidth());
    if (next === null) return;
    event.preventDefault();
    apply(next, { save: true });
  });
  // a narrower window: the list gives way first (the stored choice is kept for when there is room again)
  if (typeof ResizeObserver === "function") new ResizeObserver(() => { if (width !== null) apply(width); else sync(); }).observe(root);
  side.append(handle);
  if (width !== null) apply(width);
  return { handle, reset };
}
