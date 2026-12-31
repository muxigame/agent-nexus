// Local quick access: a successful desktop/terminal/server desktop connection, never a link click or failed attempt.
// Keep only device IDs, service and time, scoped to the current gateway and local enrollment.
function historyKey(cloud) {
  if (!cloud?.agent_id || (cloud.state !== "connected" && !cloud.link)) return null;
  try {
    const origin = new URL(cloud.hub || cloud.url).origin;
    return origin === "null" ? null : `anx.recentRemote:${origin}:${cloud.agent_id}`;
  } catch { return null; }
}

export function remoteHistory(cloud) {
  const key = historyKey(cloud);
  if (!key) return [];
  try {
    const rows = JSON.parse(localStorage.getItem(key) || "[]");
    return rows.filter((row) => row && typeof row.id === "string" && ["desktop", "terminal", "server"].includes(row.service)
      && Number.isFinite(row.at)).slice(0, 5);
  } catch { return []; }
}

export function rememberRemote(cloud, id, service) {
  const key = historyKey(cloud);
  if (!key || !id || !["desktop", "terminal", "server"].includes(service)) return;
  const rows = remoteHistory(cloud).filter((row) => row.id !== id);
  rows.unshift({ id, service, at: Date.now() });
  try { localStorage.setItem(key, JSON.stringify(rows.slice(0, 5))); } catch { /* private mode */ }
}
