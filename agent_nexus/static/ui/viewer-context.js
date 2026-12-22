import { el, mount, restoreTheme } from "/ui/ui.js";

/** Isolated DOM and teardown for one popup; no subscriptions to the dashboard router. */
export function viewerContext(service, device, binding, onReady) {
  restoreTheme();
  const title = service === "desktop" ? "远程桌面" : "终端";
  const page = el("main", { class: "page wide detached-page" });
  const stop = new AbortController();
  const cleanup = [];
  let disposed = false;
  function dispose() {
    if (disposed) return;
    disposed = true;
    stop.abort();
    for (const fn of cleanup.splice(0).reverse()) { try { fn(); } catch {} }
  }
  window.addEventListener("pagehide", dispose, { once: true });
  const ctx = {
    page, detached: true, gatewayId: binding,
    shell: { setTitle() { document.title = `${device} · ${title}`; } },
    onLeave(fn) { if (disposed) fn(); else cleanup.push(fn); },
    remoteReady: (id, kind) => onReady?.(id, kind, stop.signal),
  };
  ctx.shell.setTitle();
  document.documentElement.dataset.viewer = service;
  mount(document.body, page);
  return ctx;
}
