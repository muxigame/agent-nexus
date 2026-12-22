// A temporary local TCP mapping is not an internet share. The target's owner
// approves this exact calling device and port from their own console.
import { el, mount, fetchJSON, modal } from "/ui/ui.js";

const base = "/api/port-mapping";
function field(label, control) {
  control.setAttribute("aria-label", label);
  return el("label", { class: "field" }, el("span", {}, label), control);
}

export function portMappingDialog(device, devices, gatewayId, current, peer = null) {
  const grantMode = device.self;
  const kind = grantMode ? "grants" : "mappings";
  const controller = new AbortController();
  const endpoint = peer?.base || base;
  const call = (path, opts = {}) => fetchJSON(path, { quiet: true, keepCache: true, signal: controller.signal,
    ...opts, headers: peer ? { "X-ANX-Peer": peer.scope } : { "X-ANX-Gateway": gatewayId } });
  const peers = devices.filter((d) => (peer || d.online) && !d.revoked && !d.self && d.port_mapping);
  const peerSelect = grantMode ? el("select", { class: "input", required: true },
    el("option", { value: "" }, "选择一台设备"),
    ...peers.map((d) => el("option", { value: d.device_id }, d.display_name || d.device_id))) : null;
  const names = new Map(devices.map((d) => [d.device_id, d.display_name || d.device_id]));
  const port = el("input", { type: "number", class: "input", required: true, min: 1, max: 65535, step: 1,
    placeholder: "例如 3000" });
  const local = grantMode ? null : el("input", { type: "number", class: "input", min: 1, max: 65535, step: 1,
    placeholder: "留空自动分配" });
  const rows = el("div", { class: "stack sm" });
  const message = el("p", { class: "muted small", role: "status" });
  const submit = el("button", { type: "submit", class: "btn btn-primary", disabled: grantMode && !peers.length },
    grantMode ? "授权 15 分钟" : "开启映射");
  const form = el("form", { class: "stack sm" },
    peerSelect ? field("授权给", peerSelect) : null, field(grantMode ? "本机服务端口（TCP）" : "目标服务端口（TCP）", port),
    local ? field("本机监听端口（可选）", local) : null, el("div", { class: "row end" }, submit));
  const dialog = modal({ title: grantMode ? "授权本机端口" : "端口映射",
    description: grantMode
      ? `只授权${peer ? "此去中心化网络" : "同一网关"}的一台设备访问本机 127.0.0.1 的指定服务。请只开放你信任的服务和设备，授权 15 分钟后自动撤销。`
      : `把本机 127.0.0.1 的端口连接到 ${device.display_name || device.device_id} 的指定本地服务。请先让对方在「${peer ? "去中心化网络" : "设备 → 本机"} → 授权本机端口」允许本机访问。`,
    body: el("div", { class: "stack" }, form, message, el("strong", {}, grantMode ? "当前授权" : "当前映射"), rows),
    actions: [{ label: "完成", variant: "ghost" }] });
  if (grantMode && !peers.length) message.textContent = peer ? "暂无已配对设备。" : "没有在线且支持端口映射的其他设备。";
  let timer, busy = false, stamp = 0;
  function alive() {
    if (!current()) { dialog.close(); return false; }
    return !controller.signal.aborted;
  }
  function draw(data) {
    const items = (data[kind] || []).filter((entry) => grantMode || entry.peer === device.device_id);
    mount(rows, ...(items.length ? items.map((entry) => el("div", { class: "stack sm" },
      el("div", { class: "row between wrap" },
        el("span", { class: "mono" }, grantMode ? `${names.get(entry.peer) || entry.peer} → 127.0.0.1:${entry.port}`
          : `127.0.0.1:${entry.local_port} → 对方 :${entry.port}`),
        el("button", { type: "button", class: "btn btn-sm btn-ghost", onclick: () => remove(entry) },
          grantMode ? "撤销授权" : "停止映射")),
      el("span", { class: "muted small" }, `剩余约 ${Math.ceil(entry.remaining_s / 60)} 分钟`
        + (entry.connections ? ` · ${entry.connections} 个连接` : "")),
      entry.last_error ? el("span", { class: "muted small" }, entry.last_error) : null))
      : [el("span", { class: "muted small" }, grantMode ? "没有授权" : "没有映射")]));
  }
  async function refresh() {
    const version = ++stamp;
    try {
      if (!alive()) return;
      const data = await call(endpoint);
      if (version === stamp && alive()) draw(data);
    } catch (e) {
      if (!controller.signal.aborted) message.textContent = e.message || "无法读取，请稍后重试";
    }
  }
  async function remove(entry) {
    if (!alive() || busy) return;
    busy = true;
    try {
      await call(`${endpoint}/${kind}/${encodeURIComponent(entry.id)}`, { method: "DELETE" });
      if (alive()) { message.textContent = grantMode ? "已撤销授权" : "已停止映射"; await refresh(); }
    } catch (e) {
      if (!controller.signal.aborted) message.textContent = e.message;
    } finally { busy = false; }
  }
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!alive() || busy || !form.reportValidity()) return;
    busy = true;
    submit.disabled = true;
    message.textContent = grantMode ? "正在授权…" : "正在连接目标设备…";
    try {
      const body = { peer: grantMode ? peerSelect.value : device.device_id, port: port.valueAsNumber };
      if (!grantMode) body.local_port = local.value ? local.valueAsNumber : 0;
      const item = await call(`${endpoint}/${kind}`, { method: "POST", body });
      if (!alive()) return;
      if (typeof item?.id !== "string" || (!grantMode && !Number.isInteger(item.local_port))) {
        throw new Error("无法确认操作结果，请查看列表");
      }
      message.textContent = grantMode ? "已授权，可以在对应设备开启映射。"
        : `已开启：请连接 127.0.0.1:${item.local_port}。`;
      await refresh();
    } catch (e) {
      if (!controller.signal.aborted) message.textContent = e.message || "操作失败";
    } finally { busy = false; submit.disabled = false; }
  });
  dialog.closed.then(() => { controller.abort(); clearInterval(timer); });
  timer = setInterval(() => { if (!busy) refresh(); }, 2000);
  refresh();
  return dialog;
}
