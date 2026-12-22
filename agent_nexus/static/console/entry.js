import { viewerRoute } from "/ui/viewer-window.js";

const route = viewerRoute(location.hash);
if (route?.service !== "terminal") await import("/console/app.js");
else {
  // Same gateway origin, owner session and /api/devices socket as the ordinary console.
  window.addEventListener("anx:unauthorized", () => {
    location.href = "/auth/login?next=" + encodeURIComponent("/" + location.hash);
  });
  const { viewerContext } = await import("/ui/viewer-context.js");
  const { terminalPage } = await import("/ui/terminal.js");
  await terminalPage(viewerContext("terminal", route.params.device, ""), route);
}
