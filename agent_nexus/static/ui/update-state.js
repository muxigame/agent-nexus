// The automatic update waiting for the device to be idle (agent_nexus/auto_update.py, docs/design.md §9.4
// "忙时推迟"): what the 设置 page and the Overview's 应用 card say about `GET /api/app/update`'s `deferral`.
// Pure functions: tests/update_deferral.test.cjs.

/** Minutes from `now` (ms) to `at` (epoch seconds), at least 1. */
function minutesUntil(at, now) {
  return Math.max(1, Math.ceil((at * 1000 - now) / 60000));
}

/** Whether an automatic install is waiting (the 立即更新 button then says so). */
export function isDeferred(update) {
  return Boolean(update && update.deferral && update.deferral.deferred);
}

/**
 * One line for a waiting automatic install, or "" when nothing waits:
 * busy → "有新版本 v0.8.42，等Agent 对话进行中、远程终端已连接结束后自动安装";
 * idle → "…，设备空闲，约 2 分钟后自动安装"; after the longest wait (the toast went out) → "…，将在 5 分钟内自动安装";
 * the installer running → "…，正在自动安装".
 */
export function deferralText(update, now = Date.now()) {
  if (!isDeferred(update)) return "";
  const d = update.deferral;
  const version = d.version || update.version || "";
  const head = `有新版本 v${version}`;
  if (d.installing) return `${head}，正在自动安装`;
  const busy = Array.isArray(d.busy) ? d.busy.filter(Boolean) : [];
  const warned = d.deadline && now / 1000 >= d.deadline && busy.length;
  if (warned && d.install_at) return `${head}，已等待 24 小时，将在 ${minutesUntil(d.install_at, now)} 分钟内自动安装`;
  if (busy.length) return `${head}，等对话/远程会话结束后自动安装（${busy.join("、")}）`;
  if (d.install_at) return `${head}，设备空闲，约 ${minutesUntil(d.install_at, now)} 分钟后自动安装`;
  return `${head}，等设备空闲后自动安装`;
}
