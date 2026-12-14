// 中转设置 (docs/relay-mesh.md): whether a device relays for the others -- 自动 (the gateway picks a few),
// 开启 or 关闭 -- which devices may use it, and its limits. The gateway console's 设备 page and the
// client's 设备 page share it; each passes how to save.
import { el, icon, modal, toast } from "/ui/ui.js";

const MODES = [["auto", "自动"], ["on", "开启"], ["off", "关闭"]];

/** A small 中转 tag for a device that relays now (云中转 for a cloud-tier relay: relay-tier/1). */
export function relayTag(device) {
  if (!device?.relay_on) return null;
  const cloud = device.relay_tier === "cloud";
  return el("span", { class: "tag", title: cloud ? "云中转：其他设备优先经它转发加密流量" : "转发其他设备之间的加密流量" },
    icon("network", { size: 11 }), cloud ? "云中转" : "中转");
}

/** Whether the 中转设置 entry makes sense for this device (offline ones keep a setting for later). */
export function relayEditable(device) {
  return !!device && !device.revoked && (device.relay_capable || !device.online);
}

/** The ``relay`` object the dialog saves (pure: tested in test_console_m16.cjs). */
export function relayChanges({ mode, restrict, allow, maxStreams, maxMembers }) {
  const number = (text) => {
    const value = Number.parseInt(String(text ?? "").trim(), 10);
    return Number.isFinite(value) && value > 0 ? value : null;
  };
  return { mode: MODES.some(([value]) => value === mode) ? mode : "auto", allow: restrict ? [...allow].sort() : null,
    max_streams: number(maxStreams), max_members: number(maxMembers) };
}

/** What the device does now, in one line. */
export function relayStatus(device, nameOf = (id) => id) {
  if (!device.relay_on) return "现在没有中转";
  const load = device.relay_load;
  if (!load) return "正在中转";
  const members = (load.members || []).map(nameOf);
  return members.length ? `正在中转：常驻为 ${members.join("、")} 中转，${load.streams || 0} 条流` : `正在中转，${load.streams || 0} 条流`;
}

/** The dialog. ``devices``: everyone (for the allow list); ``save(relay)`` resolves when stored. */
export function relayDialog(device, devices, { save, onSaved } = {}) {
  const others = (devices || []).filter((d) => d.device_id !== device.device_id && !d.revoked)
    .sort((a, b) => String(a.display_name).localeCompare(String(b.display_name), "zh-CN"));
  const nameOf = (id) => (devices || []).find((d) => d.device_id === id)?.display_name || id;
  const group = `relay-mode-${Math.random().toString(36).slice(2, 8)}`;
  const modeInputs = MODES.map(([value]) => el("input", { type: "radio", name: group, value, checked: (device.relay_mode || "auto") === value }));
  const allow = new Set(device.relay_allow || []);
  const restrict = el("input", { type: "checkbox", checked: Array.isArray(device.relay_allow) });
  const list = el("div", { class: "relay-allow" }, others.length ? others.map((other) => el("label", { class: "check" },
    el("input", { type: "checkbox", checked: allow.has(other.device_id),
      onchange: (event) => { if (event.target.checked) allow.add(other.device_id); else allow.delete(other.device_id); } }),
    el("span", { class: "truncate" }, other.display_name))) : el("span", { class: "faint small" }, "网关里还没有其他设备"));
  const showList = () => { list.style.display = restrict.checked ? "" : "none"; };
  restrict.addEventListener("change", showList);
  showList();
  const maxStreams = el("input", { class: "input", type: "number", min: "1", max: "256", inputmode: "numeric", placeholder: "32",
    value: device.relay_max_streams ?? "" });
  const maxMembers = el("input", { class: "input", type: "number", min: "1", max: "1000", inputmode: "numeric", placeholder: "不限",
    value: device.relay_max_members ?? "" });
  const note = device.relay_local === "off" ? "这台设备的本机配置关闭了中转，这里的设置不生效。"
    : device.online && device.relay_capable && !device.relay_managed ? "这台设备的客户端版本较旧，这里只能关闭中转。" : "";
  modal({
    title: `中转设置 · ${device.display_name}`,
    description: "中转设备转发其他设备之间端到端加密的流量，看不到内容。自动时由网关挑选。",
    body: el("div", { class: "form" },
      el("div", { class: "field" }, el("span", { class: "field-label" }, "中转"),
        el("div", { class: "segmented block", role: "radiogroup", "aria-label": "中转" },
          MODES.map(([value, label], index) => el("label", {}, modeInputs[index], label))),
        el("span", { class: "hint" }, relayStatus(device, nameOf)),
        note ? el("span", { class: "hint" }, note) : null),
      el("div", { class: "field" }, el("span", { class: "field-label" }, "谁可以使用"),
        el("label", { class: "check" }, restrict, "只允许选中的设备"), list),
      el("div", { class: "form-row" },
        el("div", { class: "field" }, el("label", {}, "同时转发的流 ", el("span", { class: "optional" }, "默认 32")), maxStreams),
        el("div", { class: "field" }, el("label", {}, "常驻中转的设备 ", el("span", { class: "optional" }, "默认不限")), maxMembers))),
    actions: [{ label: "取消" }, { label: "保存", variant: "primary", onClick: async () => {
      const relay = relayChanges({ mode: modeInputs.find((input) => input.checked)?.value, restrict: restrict.checked, allow,
        maxStreams: maxStreams.value, maxMembers: maxMembers.value });
      try {
        await save(relay);
      } catch { return false; }  // fetchJSON toasted it
      toast("中转设置已保存");
      onSaved?.();
      return true;
    } }],
  });
}
