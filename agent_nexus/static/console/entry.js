import { mountViewer, viewerRoute } from "/ui/viewer-window.js";

const route = viewerRoute(location.hash);
if (!route || route.service === "desktop") await import("/console/app.js");
else {
  // Same gateway origin, owner session and /api/devices socket as the ordinary console.
  window.addEventListener("anx:unauthorized", () => {
    location.href = "/auth/login?next=" + encodeURIComponent("/" + location.hash);
  });
  const [{ terminalKind }, { GATEWAY_TERMINAL_API }] = await Promise.all([import("/ui/terminal.js"), import("/ui/terminal-config.js")]);
  await mountViewer(route, { terminal: terminalKind({ apiFor: () => GATEWAY_TERMINAL_API }) });
}
