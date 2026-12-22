import { mountOwnerExecution } from "/ui/owner-exec.js";

export function deviceExecutionRoute(id) {
  if (typeof id !== "string" || !id || id.length > 200 || [".", ".."].includes(id)
      || /[\\/\x00-\x1f\x7f]/u.test(id)) return null;
  return "/api/active-exec/" + encodeURIComponent(id);
}

function unavailable(node, text) {
  const hint = document.createElement("p");
  hint.setAttribute("role", "status");
  hint.textContent = text;
  node.replaceChildren(hint);
}

export function createDeviceActivity() {
  let stop;
  let target;
  function detach(text) {
    stop?.();
    stop = null;
    if (text && target?.isConnected) unavailable(target, text);
    target = null;
  }
  function attach(node, device, deviceName, localSelf = false) {
    detach();
    const scoped = deviceExecutionRoute(device);
    const route = device === null && !localSelf ? "/api/active-exec"
      : localSelf && scoped ? "/api/active-exec-self" : scoped;
    if (!node || !route) return;
    node.dataset.route = route;
    if (device === null) node.dataset.scope = "gateway";
    else node.dataset.device = device;
    target = node;
    stop = mountOwnerExecution(node, { deviceName, localDevice: true, localSelf });
  }
  return { attach, detach };
}
