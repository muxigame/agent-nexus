// The device picker stays put. A viewer owns its own document, transport and cleanup.
import { toast } from "/ui/ui.js";

const windows = new Map();
export function viewerLink(service, device, gateway = "", extra = {}) {
  if (!["terminal", "desktop"].includes(service) || !device) throw new TypeError("invalid viewer");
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

// Select only dedicated viewer URLs. Ordinary deep links and CLI login handoffs keep their existing routes.
export function viewerRoute(hash) {
  const m = /^#\/(desktop|terminal)\/([^/?#]+)\?([^#]*)$/.exec(hash);
  if (!m) return null;
  const query = new URLSearchParams(m[3]);
  if (query.get("viewer") !== "1" && !(m[1] === "desktop" && query.get("solo") === "1")) return null;
  try { return { service: m[1], params: { device: decodeURIComponent(m[2]) }, query }; } catch { return null; }
}
