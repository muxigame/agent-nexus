// What is outside a remote window's page: the other remote windows, and the desktop app that moves them.
//
// Two hosts with one interface (tab-window.js uses whichever is there):
//
//   * nativeHost  -- the desktop app (desktop/src-tauri/src/tab_windows.rs; on Ubuntu packaging/ubuntu/
//     remote_windows.py). The page says "this tab left my bar"; from then on the app moves it -- as a real window under
//     the pointer, on Ubuntu by the system's drag and drop -- knows every window's tab strip, and tells the window it is
//     dropped on. Nothing is drawn or measured across windows by a page.
//   * browserHost -- a plain browser: pages cannot move windows there, so the tab becomes a window where it is dropped,
//     or joins the window whose strip is under the pointer. The windows find each other over a BroadcastChannel.
//
// What travels is a tab's spec (tab-layout.js cleanSpec). A terminal's running session goes with it as an id.
import { cleanSpec } from "/ui/tab-layout.js";

const CHANNEL = "anx.tab-windows";
const ADOPT_KEY = "anx.adopt.";
const ADOPT_FRESH_MS = 60000;

function emitter() {
  const listeners = new Map();
  return {
    on(type, fn) { listeners.set(type, fn); },
    emit(type, ...args) { return listeners.get(type)?.(...args); },
  };
}

/** The desktop app's bridge for a remote window (window_shell.rs viewer_script), or null. */
export function viewerBridge(win = globalThis) {
  const bridge = win.__ANX_VIEWER_CAPTION__;
  return bridge && typeof bridge.call === "function" ? bridge : null;
}

export function nativeHost(bridge, win = globalThis) {
  const events = emitter();
  const ask = (action, payload = {}) => Promise.resolve().then(() => bridge.tabs(action, payload));
  const receive = (event) => {
    const { type, ...rest } = event.detail || {};
    const spec = cleanSpec(rest.tab);
    if (type === "adopt" && spec) events.emit("adopt", spec, { x: rest.x, from: rest.from });
    else if (type === "over" && spec) events.emit("over", spec, rest.x);
    else if (type === "leave" || type === "select") events.emit(type, rest.key);
  };
  win.addEventListener("anx:tabs", receive);
  return {
    native: true,
    ...events,
    /** the tab becomes a window of its own or another's; false: it stays (on Ubuntu also after a drag back to its bar) */
    tear: (spec, grab) => ask("tear", { tab: spec, grab }).then((left) => left !== false, (error) => { console.warn("tab tear refused:", error); return false; }),
    /** the window's only tab was dragged: the app moves this window, which another strip can take in */
    lift: (spec, grab) => ask("lift", { tab: spec, grab }).then(() => true, () => false),
    open: (spec) => ask("open", { tab: spec }).then(() => true, () => false),
    adopted: (from) => ask("adopted", { from }).catch(() => {}),
    sync: (state) => ask("sync", state).catch(() => {}),
    /** a window the app made for a tab asks for it once its page is up */
    ready: () => ask("ready").then((answer) => cleanSpec(answer?.tab), () => null),
    dispose() { win.removeEventListener("anx:tabs", receive); },
  };
}

/** window.open's place and size for a tab let go at (x, y) on the screen, the pointer where it held the tab. */
export function dropFeatures(at, grab, size) {
  const left = Math.round(at.x - grab.x - 12), top = Math.round(Math.max(0, at.y - grab.y - 8));
  return `popup=yes,resizable=yes,left=${left},top=${top},width=${Math.round(size.width)},height=${Math.round(size.height)}`;
}

export function browserHost({ win = globalThis, blocked = () => {} } = {}) {
  const events = emitter();
  const me = win.crypto?.randomUUID?.() || String(Math.random());
  const channel = typeof win.BroadcastChannel === "function" ? new win.BroadcastChannel(CHANNEL) : null;
  const post = (message) => channel?.postMessage({ ...message, sender: me });
  let bar = () => null;
  let usedAt = Date.now();
  /** the other windows' strips on the screen, while one of this window's tabs is out of its bar */
  let strips = new Map();
  let over = null;
  let waiting = null;
  const used = () => { usedAt = Date.now(); };
  win.addEventListener("focus", used);

  if (channel) channel.onmessage = ({ data }) => {
    if (!data || data.sender === me) return;
    if (data.type === "where") {
      const rect = bar();
      if (!rect || win.document.visibilityState === "hidden") return;
      const y = win.screenY + (win.outerHeight - win.innerHeight), x = win.screenX + (win.outerWidth - win.innerWidth) / 2;
      post({ type: "here", to: data.sender, usedAt, rect: { left: x + rect.left, right: x + rect.right, top: y + rect.top, bottom: y + rect.bottom }, origin: x });
    } else if (data.to !== me) return;
    else if (data.type === "here") strips.set(data.sender, data);
    else if (data.type === "over") { const spec = cleanSpec(data.tab); if (spec) events.emit("over", spec, data.x); }
    else if (data.type === "leave") events.emit("leave");
    else if (data.type === "adopt") { const spec = cleanSpec(data.tab); if (spec) events.emit("adopt", spec, { x: data.x, from: data.sender }); }
    else if (data.type === "adopted") waiting?.(true);
  };

  function under(event) {
    const hits = [...strips.values()].filter(({ rect }) => event.screenX >= rect.left && event.screenX <= rect.right
      && event.screenY >= rect.top - 8 && event.screenY <= rect.bottom + 8);
    return hits.sort((a, b) => b.usedAt - a.usedAt)[0] || null;  // the window used last is the one in front
  }

  /** Leave the tab where the window that is about to open finds it. */
  function open(spec, features) {
    const id = win.crypto?.randomUUID?.() || String(Date.now());
    try { win.localStorage.setItem(ADOPT_KEY + id, JSON.stringify({ at: Date.now(), tab: spec })); } catch { return false; }
    const opened = win.open(`${win.location.href.split("#")[0]}#/viewer?viewer=1&adopt=${id}`, `anx-tab-${id}`, features);
    // an app opens it itself and gives the page nothing back
    if (opened || win.__ANX_DESKTOP__ || win.__ANX_NATIVE_POPUPS__) return true;
    win.localStorage.removeItem(ADOPT_KEY + id);
    blocked();
    return false;
  }

  return {
    native: false,
    ...events,
    tear() { strips = new Map(); over = null; post({ type: "where" }); return "page"; },
    float(event, spec) {
      const hit = under(event);
      if (over && over !== hit?.sender) post({ type: "leave", to: over });
      over = hit?.sender || null;
      if (hit) post({ type: "over", to: over, tab: spec, x: event.screenX - hit.origin });
    },
    cancel() { if (over) post({ type: "leave", to: over }); over = null; },
    /** Let go: into the strip under the pointer, else a window of its own. Resolves true when the tab has a new home. */
    drop(event, spec, grab, { alone = false } = {}) {
      const hit = under(event);
      const target = over;
      over = null;
      if (!hit) {
        if (target) post({ type: "leave", to: target });
        if (alone) return Promise.resolve(false);  // a window's only tab already has a window of its own
        return Promise.resolve(open(spec, dropFeatures({ x: event.screenX, y: event.screenY }, grab, { width: win.innerWidth, height: win.innerHeight })));
      }
      return new Promise((resolve) => {
        const timer = setTimeout(() => waiting?.(false), 4000);
        waiting = (ok) => { clearTimeout(timer); waiting = null; resolve(ok); };
        post({ type: "adopt", to: hit.sender, tab: spec, x: event.screenX - hit.origin });
      });
    },
    open: (spec) => Promise.resolve(open(spec, "popup=yes,resizable=yes,width=1100,height=740")),
    adopted: (from) => post({ type: "adopted", to: from }),
    sync({ rect }) { bar = rect; },
    ready() {
      const id = new URLSearchParams(win.location.hash.split("?")[1] || "").get("adopt");
      if (!id) return Promise.resolve(null);
      let left = null;
      try { left = JSON.parse(win.localStorage.getItem(ADOPT_KEY + id)); win.localStorage.removeItem(ADOPT_KEY + id); } catch { /* unreadable */ }
      return Promise.resolve(left && Date.now() - left.at < ADOPT_FRESH_MS ? cleanSpec(left.tab) : null);
    },
    dispose() { channel?.close(); win.removeEventListener("focus", used); },
  };
}
