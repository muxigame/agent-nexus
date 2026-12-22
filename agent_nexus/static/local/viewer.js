import { viewerContext } from "/ui/viewer-context.js";
import { fetchJSON } from "/ui/ui.js";
import { desktopPage } from "/local/desktop.js";
import { terminalPage } from "/ui/terminal.js";
import { CLIENT_TERMINAL_API } from "/ui/terminal-config.js";
import { rememberRemote } from "/local/remote-history.js";

// No main shell or router: its selected tab, badge refresh and WebView are separate.
export async function mountViewer(route) {
  const { service, params: { device }, query } = route;
  const peer = device.startsWith("peer.");
  const binding = peer ? "" : query.get("gateway") || "";
  const ctx = viewerContext(service, device, binding, (id, kind, signal) => {
    if (!peer) fetchJSON("/api/cloud", { quiet: true, signal }).then(cloud => {
      if (!signal.aborted) rememberRemote(cloud, id, kind);
    }).catch(() => {});
  });
  if (service === "desktop") await desktopPage(ctx, route);
  else await terminalPage(ctx, route, peer ? { ...CLIENT_TERMINAL_API, external: null,
    devices: `/api/peer-network/device/${encodeURIComponent(device)}` } : CLIENT_TERMINAL_API);
}
