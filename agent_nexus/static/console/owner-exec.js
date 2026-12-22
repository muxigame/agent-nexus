const target = document.querySelector("#owner-exec");
const states = {
  request_pending: "等待发送", gateway_sent: "已发送",
  device_running: "设备确认仍在运行",
  device_exit: "设备已退出", unconfirmed: "状态未确认",
};
if (target) {
  let generation = 0, dead = false, pending = null;
  const signal = typeof BroadcastChannel === "function" ? new BroadcastChannel("anx-owner-session") : null;
  const clear = (message = "") => {
    generation++;
    pending?.abort();
    pending = null;
    target.replaceChildren(document.createTextNode(message));
  };
  function render(rows) {
    const out = document.createDocumentFragment();
    for (const row of rows) {
      if (row.state !== "active" || row.device_id !== target.dataset.device) continue;
      const card = document.createElement("section");
      card.className = "card card-body";
      const name = document.createElement("h2");
      name.textContent = row.task_label;
      card.append(name);
      for (const item of row.commands ?? []) {
        if (!Object.hasOwn(states, item.state) || typeof item.summary !== "string") continue;
        const pre = document.createElement("pre");
        pre.textContent = item.summary;
        const status = document.createElement("small");
        status.textContent = states[item.state] + (item.state === "device_exit" && Number.isInteger(item.exit_code)
          ? " (" + item.exit_code + ")" : "");
        const copy = document.createElement("button");
        copy.type = "button";
        copy.textContent = "复制";
        copy.onclick = () => navigator.clipboard?.writeText(pre.textContent)?.catch(() => {});
        card.append(pre, status, copy);
      }
      out.append(card);
    }
    if (!out.childNodes.length) out.append("没有已分享的活跃会话");
    target.replaceChildren(out);
  }
  async function refresh() {
    if (dead || document.hidden || pending) return;
    const controller = new AbortController();
    pending = controller;
    const request = generation;
    try {
      const res = await fetch(target.dataset.route, { cache: "no-store", credentials: "same-origin", signal: controller.signal });
      if (request !== generation) return;
      if (res.status === 401 || res.status === 403) {
        dead = true;
        clear("已退出登录");
        return;
      }
      if (!res.ok) throw new Error("unavailable");
      const data = await res.json();
      if (request === generation && !dead && !document.hidden && Array.isArray(data.sessions)) render(data.sessions);
    } catch {
      if (request === generation && !dead) clear("暂无可用数据");
    } finally {
      if (pending === controller) pending = null;
    }
  }
  document.addEventListener("visibilitychange", () => document.hidden ? clear() : refresh());
  window.addEventListener("pagehide", () => clear());
  window.addEventListener("pageshow", refresh);
  signal?.addEventListener("message", event => {
    if (event.data === "logout") {
      dead = true;
      clear("已退出登录");
    }
  });
  setInterval(refresh, 2000);
  refresh();
}
