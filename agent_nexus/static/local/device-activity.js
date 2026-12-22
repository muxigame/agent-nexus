import { el, mount } from "/ui/ui.js";

const TASKS = new Set(["诊断", "设备检查", "延迟验收", "维护"]);
const COMMANDS = new Set(["git status", "git status --short", "git diff --check", "git --version",
  "node --version", "python --version", "python3 --version"]);
const FALLBACK = "Workspace 命令（详情未记录）";

function contents(text, ...nodes) {
  return el("div", { class: "card-body stack" }, el("h3", {}, "活跃连接"),
    text ? el("p", { class: "muted small", role: "status" }, text) : null, ...nodes);
}

function execution(entry) {
  const safe = COMMANDS.has(entry?.summary) ? entry.summary : null;
  const ended = entry?.state === "finished" && Number.isInteger(entry.exit_code)
    && Number.isInteger(entry.duration_ms) && entry.duration_ms >= 0;
  const relayStatus = {
    request_pending: "状态未确认",
    gateway_sent: "已发给设备",
    device_running: "设备确认仍运行",
    device_exit: Number.isInteger(entry?.exit_code) ? `设备已返回退出码 ${entry.exit_code}` : "状态未确认",
    unconfirmed: "状态未确认",
  };
  let copyStatus;
  const copy = safe ? el("button", { class: "btn btn-ghost btn-sm", type: "button",
    onclick: async () => {
      try {
        await navigator.clipboard.writeText(safe);
        copyStatus.textContent = "已复制";
      } catch {
        copyStatus.textContent = "未能复制";
      }
    },
  }, "复制命令") : null;
  copyStatus = el("span", { role: "status", class: "muted small" });
  return el("div", { class: "device-activity-command stack sm" },
    el("pre", {}, el("code", {}, safe || FALLBACK)),
    el("div", { class: "row wrap", role: "group", "aria-label": "执行结果" },
      el("span", { class: "tag" }, ended ? `退出码 ${entry.exit_code} · ${entry.duration_ms} ms`
        : entry?.state === "running" ? "运行中" : relayStatus[entry?.state] ?? "结果尚未收到"), copy, safe ? copyStatus : null));
}

// source is injected by its mounting application, never accepted from the URL.
// A source subscription is scoped to one selected authorized device.
export function createDeviceActivity(source) {
  let epoch = 0;
  let unsubscribe;
  let attached;
  function detach() {
    ++epoch;
    const old = attached;
    attached = null;
    if (old?.isConnected) mount(old, contents("执行记录暂不可用。"));
    const close = unsubscribe;
    unsubscribe = null;
    if (typeof close === "function") {
      try { close(); } catch { /* A failed close must never allow stale rendering. */ }
    }
  }
  function attach(node, device) {
    detach();
    if (!node || typeof source?.subscribe !== "function") return;
    attached = node;
    const current = epoch;
    const render = (result) => {
      if (current !== epoch || !node.isConnected) return;
      if (!Array.isArray(result?.sessions)) {
        mount(node, contents("执行记录暂不可用。"));
        return;
      }
      const active = result.sessions.filter((session) =>
        session?.device_id === device && session.state === "active" && TASKS.has(session.task_label)).slice(0, 8);
      mount(node, contents(active.length ? null : "当前没有活跃连接。", ...active.map((session) =>
        el("article", { class: "device-activity-session stack" }, el("h4", {}, session.task_label),
          ...(Array.isArray(session.commands) ? session.commands.slice(-32).map(execution) : [])))));
    };
    mount(node, contents("正在加载活跃连接…"));
    try {
      unsubscribe = source.subscribe(device, render);
    } catch {
      render(null);
    }
  }
  return { attach, detach };
}
