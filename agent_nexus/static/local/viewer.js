import { fetchJSON } from "/ui/ui.js";
import { mountViewer } from "/ui/viewer-window.js";
import { desktopKind } from "/local/desktop.js";
import { serverKind } from "/ui/sd-shell.js";
import { terminalKind } from "/ui/terminal.js";
import { CLIENT_TERMINAL_API } from "/ui/terminal-config.js";
import { rememberRemote } from "/local/remote-history.js";

/** The client's remote windows show terminals, desktops and server desktops, through the gateway or an independent network. */
export function mountLocalViewer(route) {
  const onReady = (device, service) => {
    if (device.startsWith("peer.")) return;
    fetchJSON("/api/cloud", { quiet: true }).then((cloud) => rememberRemote(cloud, device, service)).catch(() => {});
  };
  const peerApi = { ...CLIENT_TERMINAL_API, external: null, devices: (id) => `/api/peer-network/device/${encodeURIComponent(id)}` };
  return mountViewer(route, {
    terminal: terminalKind({ onReady, apiFor: (device) => (device.startsWith("peer.") ? peerApi : CLIENT_TERMINAL_API) }),
    desktop: desktopKind({ onReady }),
    server: serverKind({ onReady, apiFor: () => CLIENT_TERMINAL_API }),
  });
}
