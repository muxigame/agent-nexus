import { mountViewer, viewerRoute } from "/ui/viewer-window.js";

const route = viewerRoute(location.hash);
if (!route || route.service === "desktop") await import("/console/app.js");
else {
  // Same gateway origin, owner session and /api/devices socket as the ordinary console.
  window.addEventListener("anx:unauthorized", () => {
    location.href = "/auth/login?next=" + encodeURIComponent("/" + location.hash);
  });
  const [{ terminalKind }, { serverKind }, { GATEWAY_TERMINAL_API }] = await Promise.all([import("/ui/terminal.js"), import("/ui/sd-shell.js"), import("/ui/terminal-config.js")]);
  const apiFor = () => GATEWAY_TERMINAL_API;
  await mountViewer(route, { terminal: terminalKind({ apiFor }), server: serverKind({ apiFor }) });
}
