// The remote windows' tabs without a DOM (tab-strip.js draws them, tab-window.js owns them): where a dragged tab
// goes, when it leaves the strip, what a tab is called, and what travels with it to another window.
// No imports: node's tests load it as it is (tests/test_tab_window.cjs).

/** The strip lets a tab go once the pointer is this far above or below the bar (px)... */
export const TEAR_Y = 16;
/** ... or this far past the window's sides: along the bar a tab is only being moved. */
export const TEAR_X = 24;
/** The pointer moves this far before a press becomes a drag. */
export const DRAG_START = 5;

/** Whether the pointer has left the bar with the tab. ``bar``: its rectangle in the page. */
export function leftBar(bar, x, y) {
  return y < bar.top - TEAR_Y || y > bar.bottom + TEAR_Y || x < bar.left - TEAR_X || x > bar.right + TEAR_X;
}

/** A tab dragged by ``dx`` along the strip. ``boxes``: every tab's { left, width } before the drag, in order.
 *  Returns ``offset`` (the dragged tab's own shift, kept inside the strip), ``to`` (its new index) and ``shift``
 *  (each tab's shift that makes room for it). */
export function dragLayout(boxes, from, dx) {
  const tab = boxes[from], first = boxes[0], last = boxes[boxes.length - 1];
  const left = Math.max(first.left, Math.min(tab.left + dx, last.left + last.width - tab.width));
  const right = left + tab.width;
  let to = from;
  // its leading edge is past the middle of a neighbour: they change places
  while (to > 0 && left < boxes[to - 1].left + boxes[to - 1].width / 2) to -= 1;
  while (to < boxes.length - 1 && right > boxes[to + 1].left + boxes[to + 1].width / 2) to += 1;
  const step = boxes.length > 1 ? tab.width + Math.max(0, gapOf(boxes)) : 0;
  const shift = boxes.map((_, i) => (i === from ? left - tab.left : i > from && i <= to ? -step : i < from && i >= to ? step : 0));
  return { offset: left - tab.left, to, shift };
}

function gapOf(boxes) { return boxes[1].left - (boxes[0].left + boxes[0].width); }

/** Where a tab dropped at ``x`` goes among ``boxes`` (0..boxes.length). */
export function insertAt(boxes, x) {
  let index = 0;
  for (const box of boxes) { if (x < box.left + box.width / 2) break; index += 1; }
  return index;
}

/** ``list`` with the item at ``from`` moved to ``to``. */
export function moved(list, from, to) {
  const out = [...list];
  out.splice(to, 0, ...out.splice(from, 1));
  return out;
}

// ---------------------------------------------------------------- what a tab is

const text = (value, limit) => (typeof value === "string" ? value.slice(0, limit) : "");

/** What travels with a tab to another window (through the desktop app, or between browser windows): only known
 *  fields of the right type; null when it is not a tab. ``session``: the running terminal to take over
 *  (agent_nexus/term_sessions.py); ``poster``: the remote screen's last picture, shown until it is live again. */
export function cleanSpec(value) {
  if (!value || typeof value !== "object" || !["terminal", "desktop", "server"].includes(value.kind)) return null;
  const device = text(value.device, 200);
  if (!device) return null;
  const spec = { kind: value.kind, device, gateway: device.startsWith("peer.") ? "" : text(value.gateway, 200) };
  if (value.kind === "terminal") {
    spec.shell = text(value.shell, 100);
    if (/^[\w-]{16,64}$/.test(value.session || "")) spec.session = value.session;
    if (value.run === "codex") spec.run = "codex";
  } else if (value.kind === "desktop") {
    if (Number.isInteger(value.screen) && value.screen >= 0 && value.screen < 100) spec.screen = value.screen;
    if (value.only) spec.only = true;
    if (/^data:image\/(jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(value.poster || "") && value.poster.length < 400000) spec.poster = value.poster;
    // the desktop app's picture goes with the tab (local/desktop-native.js)
    for (const key of ["picture", "copy"]) if (/^[A-Za-z0-9]{16,64}$/.test(value[key] || "")) spec[key] = value[key];
    if (spec.picture && Array.isArray(value.size) && value.size.length === 2 && value.size.every((n) => n > 0 && n < 65536)) spec.size = [...value.size];
  }
  for (const key of ["name", "detail", "os"]) if (value[key]) spec[key] = text(value[key], 200);
  return spec;
}

/** Which tab a link means: opening a device's terminal again goes back to the one that is open. */
export function tabKey({ kind, device, gateway = "", screen = null, only = false }) {
  return JSON.stringify([kind, device, gateway, only ? screen : null]);
}

/** The tab a viewer's address asks for (viewer-window.js viewerRoute), or null for a window that waits for one. */
export function specFromRoute(route) {
  if (!route?.service) return null;
  const q = route.query;
  const screen = /^\d{1,2}$/.test(q.get("screen") || "") ? Number(q.get("screen")) : null;
  return cleanSpec({ kind: route.service, device: route.params.device, gateway: q.get("gateway") || "", shell: q.get("shell") || "",
    run: q.get("run") || "", ...(screen === null ? {} : { screen }), only: q.get("solo") === "1" && screen !== null });
}

/** What a shell says its title is, when that is worth showing: PowerShell and cmd announce the path of their own
 *  program (with "Administrator: " before it), a prompt often the same directory line as its last one. */
export function shellTitle(raw) {
  const title = String(raw || "").replace(/[\x00-\x1f\x7f]/g, " ").replace(/^(?:管理员|Administrator|選擇|选择|Select)\s*[:：]\s*/i, "").trim();
  if (!title || /^[a-z]:\\.*\.(exe|cmd|bat)$/i.test(title) || /^\/(usr\/)?bin\/\w+$/.test(title)) return "";
  return title.length > 80 ? `${title.slice(0, 79)}…` : title;
}

/** The words on each tab: ``name`` (the device) and ``detail`` (the shell or the screen). Tabs that would read the
 *  same are numbered in the order they were opened (``seq``), so a tab keeps its number when it is moved. ``same``:
 *  every tab is on one device, so the detail is what tells them apart. */
export function tabLabels(tabs) {
  const same = tabs.every((tab) => tab.device === tabs[0].device);
  const alike = (a, b) => a.device === b.device && a.kind === b.kind && a.detail === b.detail;
  return tabs.map((tab) => {
    const n = 1 + tabs.filter((other) => alike(tab, other) && other.seq < tab.seq).length;
    return { name: tab.name, detail: n > 1 ? `${tab.detail} ${n}` : tab.detail, same };
  });
}

/** How a terminal's data goes, in one word and in full. The core's sentence for a relay device is
 *  "经 <设备> 中转（…）"; ``p2p`` false is the gateway's own relay. */
export function routeLabel({ route = "", p2p = false, peer = false } = {}) {
  if (peer) return { short: "直连", full: "去中心化网络：端到端加密，不经过网关", direct: true };
  if (!p2p) return { short: "网关中转", full: route || "经网关转发", direct: false };
  if (/^经.*中转/.test(route)) return { short: "中转", full: route, direct: false };
  return { short: "直连", full: route ? `${route}：不经过网关` : "打洞直连：不经过网关", direct: true };
}
