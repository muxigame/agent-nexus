// Temporary IPv4 loopback mapping. A capable private gateway can authorize
// one exact peer/port lease; legacy and decentralized peers use an explicit grant.
import { el, mount, fetchJSON, modal } from "/ui/ui.js";

const base = "/api/port-mapping";
function field(label, control) {
  control.setAttribute("aria-label", label);
  return el("label", { class: "field" }, el("span", {}, label), control);
}

export function trustedPortTargets(devices) {
  return devices.filter(d => d.online && !d.revoked && !d.locked && !d.self
    && d.port_mapping && d.port_mapping_auto === true);
}

export function portMappingDialog(device, devices, gatewayId, current, peer = null, manual = false) {
  const targets = !peer && gatewayId && !manual ? trustedPortTargets(devices) : [];
  const chooseTarget = device.self && targets.length > 0;
  const auto = chooseTarget || targets.some(d => d.device_id === device.device_id);
  const grantMode = device.self && !chooseTarget;
  const kind = grantMode ? "grants" : "mappings";
  const controller = new AbortController();
  const endpoint = peer?.base || base;
  const call = (path, opts = {}) => fetchJSON(path, { quiet: true, keepCache: true, signal: controller.signal,
    ...opts, headers: peer ? { "X-ANX-Peer": peer.scope } : { "X-ANX-Gateway": gatewayId } });
  const peers = devices.filter((d) => (peer || d.online) && !d.revoked && !d.self && d.port_mapping);
  const peerSelect = grantMode || chooseTarget ? el("select", { class: "input", required: true },
    el("option", { value: "" }, "选择一台设备"),
    ...(chooseTarget ? targets : peers).map((d) => el("option", { value: d.device_id }, d.display_name || d.device_id))) : null;
  const names = new Map(devices.map((d) => [d.device_id, d.display_name || d.device_id]));
  const port = el("input", { type: "number", class: "input", required: true, min: 1, max: 65535, step: 1,
    placeholder: "例如 3000" });
  const local = grantMode ? null : el("input", { type: "number", class: "input", min: 1, max: 65535, step: 1,
    placeholder: "留空自动分配" });
  const rows = el("div", { class: "stack sm" });
  const message = el("p", { class: "muted small", role: "status" });
  const incoming = el("section", { class: "stack sm", hidden: true });
  const source = devices.find(d => d.self);
  const sourceName = source?.display_name ? `本机 · ${source.display_name}` : "本机";
  const submit = el("button", { type: "submit", class: "btn btn-primary", disabled: grantMode && !peers.length },
    grantMode ? "授权 15 分钟" : "开启映射");
  const form = el("form", { class: "stack sm" },
    auto ? el("div", { class: "muted small" }, `源设备：${sourceName}`) : null,
    peerSelect ? field(grantMode ? "授权给" : "目标设备", peerSelect) : auto
      ? el("div", { class: "muted small" }, `目标设备：${device.display_name || device.device_id}`) : null,
    field(grantMode ? "本机服务端口（TCP）" : "目标服务端口（TCP）", port),
    local ? field("本机监听端口（可选）", local) : null, el("div", { class: "row end" }, submit));
  const dialog = modal({ title: grantMode ? "授权本机端口" : "端口映射",
    description: grantMode
      ? `只授权${peer ? "此去中心化网络" : "同一网关"}的一台设备访问本机 127.0.0.1 的指定服务。请只开放你信任的服务和设备，授权 15 分钟后自动撤销。`
      : auto ? "只连接已登记可信设备的指定本地 TCP 服务。无需在对方设备另外开放；连接地址仅限本机，映射会自动到期，也可随时停止。"
      : `把本机 127.0.0.1 的端口连接到 ${device.display_name || device.device_id} 的指定本地服务。请先让对方在「${peer ? "去中心化网络" : "设备 → 本机"} → 授权本机端口」允许本机访问。`,
    body: el("div", { class: "stack" }, form, message, el("strong", {}, grantMode ? "当前授权" : "当前映射"), rows, incoming,
      chooseTarget && peers.some(d => !targets.includes(d)) ? el("button", { type: "button", class: "btn btn-ghost",
        onclick: () => {
          dialog.close();
          dialog.closed.then(() => { if (current()) portMappingDialog(device, devices, gatewayId, current, null, true); });
        } }, "为旧版设备手动授权") : null),
    actions: [{ label: "完成", variant: "ghost" }] });
  if (grantMode && !peers.length) message.textContent = peer ? "暂无已配对设备。" : "没有在线且支持端口映射的其他设备。";
  let timer, busy = false, stamp = 0;
  function alive() {
    if (!current()) { dialog.close(); return false; }
    return !controller.signal.aborted;
  }
  function leaseRow(entry, entryKind) {
    const grant = entryKind === "grants";
    const name = names.get(entry.peer) || entry.peer;
    return el("div", { class: "stack sm" },
      el("div", { class: "row between wrap" },
        el("span", { class: "mono" }, grant ? `${name} → 127.0.0.1:${entry.port}`
          : `127.0.0.1:${entry.local_port} → ${name} :${entry.port}`),
        el("button", { type: "button", class: "btn btn-sm btn-ghost", onclick: () => remove(entry, entryKind) },
          grant ? "撤销授权" : "停止映射")),
      el("span", { class: "muted small" }, `剩余约 ${Math.ceil(entry.remaining_s / 60)} 分钟`
        + (entry.connections ? ` · ${entry.connections} 个连接` : "")),
      entry.last_error ? el("span", { class: "muted small" }, entry.last_error) : null);
  }
  function draw(data) {
    const items = (data[kind] || []).filter((entry) => grantMode || chooseTarget || entry.peer === device.device_id);
    mount(rows, items.length ? items.map(entry => leaseRow(entry, kind))
      : el("span", { class: "muted small" }, grantMode ? "没有授权" : "没有映射"));
    const inbound = chooseTarget ? (data.grants || []) : [];
    incoming.hidden = !inbound.length;
    mount(incoming, inbound.length ? [el("strong", {}, "当前入站授权"), ...inbound.map(entry => leaseRow(entry, "grants"))] : null);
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
  async function remove(entry, entryKind) {
    if (!alive() || busy) return;
    busy = true;
    try {
      await call(`${endpoint}/${entryKind}/${encodeURIComponent(entry.id)}`, { method: "DELETE" });
      if (alive()) { message.textContent = entryKind === "grants" ? "已撤销授权" : "已停止映射"; await refresh(); }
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
      const target = peerSelect ? peerSelect.value : device.device_id;
      if (auto && !targets.some(d => d.device_id === target)) throw new Error("请选择可用的可信设备");
      const body = { peer: target, port: port.valueAsNumber };
      if (!grantMode) body.local_port = local.value ? local.valueAsNumber : 0;
      if (auto) body.auto_grant = true;
      const item = await call(`${endpoint}/${kind}`, { method: "POST", body });
      if (!alive()) return;
      if (typeof item?.id !== "string" || (!grantMode && !Number.isInteger(item.local_port))) {
        throw new Error("无法确认操作结果，请查看列表");
      }
      message.textContent = grantMode ? "已授权，可以在对应设备开启映射。"
        : `已开启：请连接 127.0.0.1:${item.local_port}。`;
      await refresh();
    } catch (e) {
      if (!controller.signal.aborted) {
        const refused = {
          port_auto_unavailable: "一键映射当前不可用。请刷新设备列表，或由目标设备手动授权后重新发起。",
          port_auto_denied: "目标设备拒绝一键映射；本机未确认有可用映射。",
          protected_port: "该端口用于设备管理，不能映射。",
        };
        message.textContent = refused[e.data?.code] || e.message || "操作失败";
      }
    } finally { busy = false; submit.disabled = false; }
  });
  dialog.closed.then(() => { controller.abort(); clearInterval(timer); });
  timer = setInterval(() => { if (!busy) refresh(); }, 2000);
  refresh();
  return dialog;
}
