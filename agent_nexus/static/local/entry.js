import { viewerRoute } from "/ui/viewer-window.js";

const route = viewerRoute(location.hash);
if (!route) await import("/local/app.js");
else {
  const { mountLocalViewer } = await import("/local/viewer.js");
  await mountLocalViewer(route);
}
