// A window of remote tabs: terminals and remote desktops of any device side by side, like a browser's
// (docs/design.md §22.10). It owns the tabs and the one bar at the top -- strip, status, window buttons; what a tab
// shows is a *view* from ``kinds`` (ui/terminal.js, local/desktop.js, ui/sd-shell.js), and what is outside the page is a *host*
// (tab-host.js). The same thing sits inside the console's own pages (``embedded``: no window buttons there).
//
// A view: { el, right, show(tab), hide(), focus(), release(tab, moved) -> true when it is over, describe(tab) -> spec,
//   take?(spec) -> tab it absorbed, scope?(tab) -> what tells its tabs apart for a link, landed?() -> promise,
//   add?() for the + button, menu?() / tabMenu?(tab) -> items, dispose() }
import { el, icon, mount, toast } from "/ui/ui.js";
import { mountViewerCaption } from "/ui/winbar.js";
import { createTabStrip } from "/ui/tab-strip.js";
import { browserHost, nativeHost, viewerBridge } from "/ui/tab-host.js";
import { cleanSpec, tabKey } from "/ui/tab-layout.js";

const mac = /Mac/.test(globalThis.navigator?.platform || "");

/** ``onEmpty()``: the last tab is gone (embedded: where the console goes then). */
export function tabWindow(root, { kinds, embedded = false, onEmpty = null, movable = true }) {
  const bridge = embedded ? null : viewerBridge();
  const host = bridge?.tabs ? nativeHost(bridge)
    : browserHost({ blocked: () => toast("浏览器拦截了新窗口：请允许这个页面打开弹出窗口", { type: "warn" }) });
  const tabs = [];
  const views = new Set();
  let current = null;
  let sequence = 0;
  let floating = null;  // browserHost: { tab, grab } while a tab is out of the bar
  let disposed = false;
  let lastSpec = null;

  const byId = (id) => tabs.find((tab) => tab.id === id) || null;
  const strip = createTabStrip({
    select, close: (id) => closeTab(byId(id)), menu: tabMenu, add: addTab, more: moreMenu,
    order(ids) { tabs.sort((a, b) => ids.indexOf(a.id) - ids.indexOf(b.id)); draw(); },
    lift(id, event, grab) {
      if (!host.native || !movable || tabs.length > 1) return false;
      host.lift(specOf(byId(id)), grab);  // the window's only tab moves the window
      return true;
    },
    tear(id, event, grab) {
      const tab = byId(id);
      if (!movable || !tab) return false;
      if (!host.native) { floating = { tab, grab }; return host.tear(); }
      return host.tear(specOf(tab), grab).then((ok) => { if (ok) remove(tab, { moved: true }); return ok; });
    },
    float: (event) => host.float(event, specOf(floating.tab, { light: true })),
    cancel() { floating = null; host.cancel?.(); },
    drop(event) {
      const { tab, grab } = floating;
      floating = null;
      const alone = tabs.length === 1 && !embedded;
      host.drop(event, specOf(tab), grab, { alone }).then((ok) => { if (ok && !disposed) remove(tab, { moved: true }); });
    },
  });

  const right = el("div", { class: "tw-right" });
  const drag = el("div", { class: "tw-drag", "aria-hidden": "true" });
  const bar = el("header", { class: "tw-bar" }, strip.node, drag, right);
  const stage = el("div", { class: "tw-stage" });
  const menu = el("div", { class: "tw-menu", role: "menu", hidden: true, onkeydown: menuKey });
  const reveal = el("div", { class: "tw-reveal", "aria-hidden": "true" });
  const frame = el(embedded ? "section" : "main", { class: `tabwin${embedded ? " embedded" : ""}` }, reveal, bar, stage, menu);
  mount(root, frame);
  const unmountCaption = bridge ? mountViewerCaption(bar, drag, () => closeWindow()) : null;
  if (bridge?.platform) frame.dataset.platform = bridge.platform;

  // -- the tabs
  /** Open ``spec`` in this window; the tab, or null when this console cannot show it. */
  function open(spec, { index = tabs.length, activate = true } = {}) {
    spec = cleanSpec(spec);
    if (!spec || disposed) return null;
    if (!kinds[spec.kind]) { toast("网关页面里不能打开远程桌面，请用客户端打开", { type: "warn" }); return null; }
    for (const view of views) {
      const taken = view.take?.(spec);
      if (taken) { if (activate) select(taken.id); return taken; }
    }
    const tab = newTab(spec);
    tab.view = kinds[spec.kind](spec, tab, api);
    views.add(tab.view);
    stage.append(tab.view.el);
    tabs.splice(index, 0, tab);
    if (activate || !current) select(tab.id); else { tab.view.hide(); draw(); }
    return tab;
  }

  function newTab(spec) {
    return { id: `t${++sequence}`, seq: sequence, kind: spec.kind, device: spec.device, gateway: spec.gateway || "", name: spec.name || spec.device,
      detail: spec.detail || "", os: spec.os || "", shell: spec.shell || "", state: "connecting", tip: "", view: null };
  }

  function select(id) {
    const tab = byId(id);
    if (!tab) return;
    const before = current;
    if (before !== tab) {
      current = tab;
      for (const view of views) if (view !== tab.view) view.hide();
      if (before?.view !== tab.view) { mount(right, tab.view.right); frame.dataset.kind = tab.kind; }
      hideMenu();
      draw();
    }
    tab.view.show(tab);
    if (!strip.dragging()) tab.view.focus();
  }

  function closeTab(tab) { if (tab) remove(tab, { moved: false }); }

  function remove(tab, { moved }) {
    const at = tabs.indexOf(tab);
    if (at < 0) return;
    if (!moved) lastSpec = specOf(tab, { light: true });
    tabs.splice(at, 1);
    if (tab.view.release(tab, moved)) { views.delete(tab.view); tab.view.el.remove(); }
    if (current === tab) {
      current = null;
      if (tabs.length) select(tabs[Math.min(at, tabs.length - 1)].id);
    }
    draw();
    if (!tabs.length) empty();
  }

  /** Every tab is gone: the window goes too. A browser tab opened by hand cannot be closed by its page. */
  function empty() {
    if (onEmpty) { onEmpty(); return; }
    window.close();
    setTimeout(() => {
      if (disposed || tabs.length || window.closed) return;
      right.replaceChildren();
      mount(stage, el("div", { class: "tw-empty" }, el("p", {}, "已断开，可以关闭这个窗口了"),
        lastSpec ? el("button", { class: "btn btn-primary", type: "button", onclick: () => { stage.replaceChildren(); open(lastSpec); } },
          icon("refresh-cw", { size: 14 }), "重新连接") : null));
    }, 500);
  }

  function closeWindow() {
    for (const view of views) view.dispose();
    views.clear();
    tabs.length = 0;
    current = null;
    empty();
  }

  /** What travels with ``tab``. ``light``: without the picture (sent on every move of a drag). */
  function specOf(tab, { light = false } = {}) {
    const spec = cleanSpec({ ...tab.view.describe(tab, light), kind: tab.kind, device: tab.device, gateway: tab.gateway, name: tab.name, detail: tab.detail, os: tab.os });
    return spec;
  }

  let drawing = 0;
  function draw() {
    if (disposed) return;
    strip.set(tabs, current?.id);
    if (current && !embedded) document.title = [current.name, current.detail].filter(Boolean).join(" — ");
    if (!drawing) drawing = requestAnimationFrame(() => { drawing = 0; sync(); });
  }

  /** Tell the host where the bar is and what is in it: a tab from another window lands here, a link finds its tab. */
  function sync() {
    if (disposed) return;
    const box = bar.getBoundingClientRect();
    if (!host.native) { host.sync({ rect: () => (disposed || !movable ? null : bar.getBoundingClientRect()) }); return; }
    host.sync({ bar: { x: box.left, y: box.top, width: box.width, height: box.height }, tab: strip.firstTab(), keys: tabs.map(keyOf) });
  }
  const keyOf = (tab) => tabKey({ kind: tab.kind, device: tab.device, gateway: tab.gateway, ...tab.view.scope?.(tab) });

  const api = {
    embedded,
    /** a view's words for its tab: name, detail, os, shell, state ("connecting" | "online" | "offline" | "error"), tip */
    update(tab, patch) {
      if (Object.entries(patch).every(([k, v]) => tab[k] === v)) return;
      Object.assign(tab, patch);
      draw();
    },
    /** another tab on the same view (one more monitor), next to its others */
    addTab(view, spec) {
      const last = tabs.reduce((at, tab, i) => (tab.view === view ? i : at), tabs.length - 1);
      const tab = Object.assign(newTab(spec), { view });
      tabs.splice(last + 1, 0, tab);
      draw();
      return tab;
    },
    dropTab(tab) { remove(tab, { moved: false }); },
    tabsOf: (view) => tabs.filter((tab) => tab.view === view),
    hasView: (kind, device, gateway = "") => tabs.some((tab) => tab.kind === kind && tab.device === device && tab.gateway === (gateway || "")),
    reorder(view, ordered) {  // its tabs in this order, in the places they already have
      const places = tabs.map((tab, i) => (tab.view === view ? i : -1)).filter((i) => i >= 0);
      ordered.forEach((tab, i) => { tabs[places[i]] = tab; });
      draw();
    },
    select: (tab) => select(tab.id),
    close: closeTab,
    isShown: (view) => current?.view === view,
    current: () => current,
    open,
    openInWindow,
    toggleFullscreen: () => (document.fullscreenElement ? document.exitFullscreen() : frame.requestFullscreen?.()),
    fullscreen: () => document.fullscreenElement === frame,
  };

  // -- new tabs and menus
  function addTab() {
    const add = current?.view.add;
    if (add) add();
    else if (current) moreMenu(strip.more);
  }

  function item(label, glyph, run, { disabled = false, hint = "" } = {}) {
    return el("button", { class: "tw-menu-item", type: "button", role: "menuitem", tabindex: "-1", disabled,
      onclick: () => { hideMenu(); run(); } }, glyph ? icon(glyph, { size: 14 }) : el("span", { class: "tw-menu-gap" }), el("span", { class: "truncate" }, label),
    hint ? el("kbd", {}, hint) : null);
  }

  function showMenu(x, y, items) {
    mount(menu, items);
    menu.hidden = false;
    const box = frame.getBoundingClientRect();
    const place = (at, start, size, room) => `${Math.max(4, Math.min(at - start, room - size - 4))}px`;
    menu.style.left = place(x, box.left, menu.offsetWidth, box.width);
    menu.style.top = place(y, box.top, menu.offsetHeight, box.height);
    menu.querySelector("button:not(:disabled)")?.focus();
  }
  function hideMenu() { if (!menu.hidden) { menu.hidden = true; menu.replaceChildren(); } }
  function menuKey(event) {
    const items = [...menu.querySelectorAll("button:not(:disabled)")];
    const at = items.indexOf(document.activeElement);
    const go = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: items.length - 1 }[event.key];
    if (go !== undefined) { event.preventDefault(); items[(go + items.length) % items.length]?.focus(); }
    else if (event.key === "Escape" || event.key === "Tab") { event.preventDefault(); event.stopPropagation(); hideMenu(); current?.view.focus(); }
  }

  function tabMenu(id, x, y) {
    const tab = byId(id);
    if (!tab) return;
    const at = tabs.indexOf(tab);
    const others = tabs.filter((other) => other !== tab);
    showMenu(x, y, [
      ...(tab.view.tabMenu?.(tab) || []).map((entry) => item(entry.label, entry.icon, entry.run)),
      movable && (tabs.length > 1 || embedded) ? item("移到新窗口", "external-link", () => openInWindow(tab)) : null,
      el("hr"),
      item("关闭标签页", "x", () => closeTab(tab), { hint: shortcut("W") }),
      item("关闭其他标签页", null, () => others.forEach(closeTab), { disabled: !others.length }),
      item("关闭右侧标签页", null, () => tabs.slice(at + 1).forEach(closeTab), { disabled: at === tabs.length - 1 }),
    ]);
  }

  async function openInWindow(tab) {
    if (await host.open(specOf(tab)) && !disposed) remove(tab, { moved: true });
  }

  function moreMenu(button) {
    if (!menu.hidden) { hideMenu(); return; }
    if (!current) return;
    const { device, gateway, name, os } = current;
    const box = button.getBoundingClientRect();
    const fill = () => {
      const sections = Object.values(kinds).map((kind) => kind.menu?.({ device, gateway, name, os }, api, refill) || []);
      const own = current?.view.menu?.() || [];
      showMenu(box.left, box.bottom + 4, [el("div", { class: "tw-menu-title truncate" }, name),
        ...[own, ...sections].filter((list) => list.length).flatMap((list, i) => [i ? el("hr") : null,
          ...list.map((entry) => item(entry.label, entry.icon, entry.run, entry))])]);
    };
    const refill = () => { if (!menu.hidden && !disposed) fill(); };
    fill();
  }

  // -- keys: a terminal window's own, as in Windows Terminal (a remote desktop's keys all go to the remote)
  const shortcut = (letter) => (current?.kind !== "terminal" ? "" : mac ? `⌘${letter}` : `Ctrl+Shift+${letter}`);
  function keydown(event) {
    if (current?.kind !== "terminal" || !frame.contains(event.target)) return;
    const step = event.ctrlKey && !event.metaKey && !event.altKey && event.key === "Tab" ? (event.shiftKey ? -1 : 1) : 0;
    const command = mac ? event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey : event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey;
    const digit = mac && command && /^Digit[1-9]$/.test(event.code) ? Number(event.code.slice(5)) : 0;
    let run = null;
    if (step) run = () => select(tabs[(tabs.indexOf(current) + step + tabs.length) % tabs.length].id);
    else if (command && event.code === "KeyT") run = addTab;
    else if (command && event.code === "KeyW") run = () => closeTab(current);
    else if (digit) run = () => { const tab = digit === 9 ? tabs.at(-1) : tabs[digit - 1]; if (tab) select(tab.id); };
    if (!run) return;
    event.preventDefault();
    event.stopPropagation();
    run();
  }
  const outside = (event) => { if (!menu.hidden && !menu.contains(event.target) && !event.target.closest?.(".tw-more")) hideMenu(); };
  const resized = () => { hideMenu(); sync(); };
  window.addEventListener("keydown", keydown, true);
  window.addEventListener("resize", resized);
  document.addEventListener("pointerdown", outside, true);

  // -- tabs from other windows
  host.on("over", (spec, x) => { strip.preview(spec, x); });
  host.on("leave", () => { strip.clearPreview(); });
  host.on("select", (key) => {
    const tab = tabs.find((t) => keyOf(t) === key);
    if (tab && (!current || keyOf(current) !== key)) select(tab.id);
  });
  host.on("adopt", async (spec, { x, from }) => {
    if (Number.isFinite(x)) strip.preview(spec, x);
    const tab = open(spec, { index: strip.clearPreview() });
    // the window it comes from goes away once this one has the running session
    if (tab) { await tab.view.landed?.(); host.adopted(from); }
  });

  function dispose() {
    if (disposed) return;
    disposed = true;
    cancelAnimationFrame(drawing);
    window.removeEventListener("keydown", keydown, true);
    window.removeEventListener("resize", resized);
    document.removeEventListener("pointerdown", outside, true);
    unmountCaption?.();
    host.dispose();
    for (const view of views) view.dispose();
    views.clear();
  }

  return { ...api, host, dispose };
}
