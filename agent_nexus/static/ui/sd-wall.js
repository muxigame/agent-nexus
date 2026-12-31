// The wallpaper of a server desktop: which one its person chose on this computer (sd-shell.js, sd-settings.js), for the
// desktop itself and for the device's page (devices.js).
export const wallStore = (device) => `anx.server-desktop.${device}`;
const stored = (key) => { try { return localStorage.getItem(key) || ""; } catch { return ""; } };

/** Paint ``node`` (a ``.sd-wall``) with ``chosen``: a name of sd-wall.css, "own" (a picture of the person's), or "" for the look's. */
export function paintWall(node, device, chosen, look) {
  const own = chosen === "own" ? stored(`${wallStore(device)}.wall`) : "";
  node.dataset.wall = own ? "own" : chosen && chosen !== "own" ? chosen : look;
  node.style.backgroundImage = own ? `url("${own}")` : "";
  return node;
}

export function chosenWall(device) {
  try { return JSON.parse(stored(wallStore(device)))?.prefs?.wallpaper || ""; } catch { return ""; }
}
