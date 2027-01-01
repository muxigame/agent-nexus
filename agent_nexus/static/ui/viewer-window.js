// The device pages stay put: a terminal or a desktop opens in a window of remote tabs (tab-window.js), with its own
// document, connections and cleanup. This is both ends of that: the links that open one, and what a window shows.
import { cacheGets, restoreTheme, toast } from "/ui/ui.js";

const windows = new Map();
export function viewerLink(service, device, gateway = "", extra = {}) {
  if (!["terminal", "desktop", "server"].includes(service) || !device) throw new TypeError("invalid viewer");
  const q = new URLSearchParams({ viewer: "1" });
  if (gateway && !device.startsWith("peer.")) q.set("gateway", gateway);
  if (extra.run === "codex") q.set("run", "codex");
  const href = `#/${service}/${encodeURIComponent(device)}?${q}`;
  // Encode the full tuple, including the central enrollment or independent network.
  const name = "anx-view-" + encodeURIComponent(JSON.stringify([location.origin, service, device, q.get("gateway"), q.get("run")]));
  function open() {
    const old = windows.get(name);
    if (old && !old.closed) { try { old.focus(); return; } catch { /* a closed WebView */ } }
    for (const [key, win] of windows) if (win.closed) windows.delete(key);
    const target = window.open(new URL(href, location.origin + location.pathname).href, name,
      "popup=yes,resizable=yes,scrollbars=yes,width=1100,height=740");
    if (target) windows.set(name, target);
    else if (!window.__ANX_DESKTOP__ && !window.__ANX_NATIVE_POPUPS__) {
      toast("浏览器拦截了远程窗口，请允许本机控制台打开弹出窗口。", { type: "warn" });
    }
  }
  const attrs = { href, target: name, onclick(event) { event.preventDefault(); open(); } };
  return { ...attrs, attrs, open };
}

/** The address of a remote window: one device's terminal, desktop or server desktop, or (``service`` null) a window that is given its
 *  tab by the one it was dragged out of. Ordinary deep links and CLI login handoffs keep their existing routes. */
export function viewerRoute(hash) {
  const m = /^#\/(?:(desktop|terminal|server)\/([^/?#]+)|viewer)\?([^#]*)$/.exec(hash);
  if (!m) return null;
  const query = new URLSearchParams(m[3]);
  if (query.get("viewer") !== "1" && !(m[1] === "desktop" && query.get("solo") === "1")) return null;
  try { return { service: m[1] || null, params: { device: m[2] ? decodeURIComponent(m[2]) : "" }, query }; } catch { return null; }
}

/** Fill this document with a window of remote tabs: no main shell, no router. ``kinds``: what it can show. */
export async function mountViewer(route, kinds) {
  const [{ tabWindow }, { specFromRoute }] = await Promise.all([import("/ui/tab-window.js"), import("/ui/tab-layout.js")]);
  restoreTheme();
  cacheGets(["/api/devices", "/api/peer-network/device"]);  // every tab asks for its device's name and what it offers
  document.documentElement.dataset.viewer = "";
  if (window.__ANX_PICTURE__) document.documentElement.dataset.picture = "";
  document.title = "Agent Nexus";
  const win = tabWindow(document.body, { kinds });
  window.addEventListener("pagehide", () => win.dispose(), { once: true });
  const spec = specFromRoute(route) || await win.host.ready();
  if (spec) win.open(spec);
  return win;
}
