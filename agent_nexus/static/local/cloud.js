// Status and normal management for the existing gateway link.
import { el, mount, icon, fetchJSON, toast, confirmDialog, errorState, pill, relTime } from "/ui/ui.js";
import { hubHost } from "/ui/invite.js";

/** Why the link to the gateway is away while it heals by itself (``link`` of /api/cloud and /api/devices). */
export const LINK_TEXT = { updating: "网关正在更新", reconnecting: "正在重连网关", connecting: "正在连接网关", core: "正在重启本机服务" };
const STATE_TEXT = { connected: "已连接", connecting: "连接中", error: "连接错误", revoked: "已被吊销", not_joined: "未加入", disabled: "未加入" };

export function gatewayMembership(ctx, onLeaveGateway) {
  const holder = el("div");
  const controller = new AbortController();
  ctx.onLeave(() => controller.abort());
  let loading = false;
  let snapshot = "";
  async function load() {
    if (loading || controller.signal.aborted) return;
    loading = true;
    try {
      const info = await fetchJSON("/api/cloud", { quiet: true, signal: controller.signal });
      if (controller.signal.aborted) return;
      const key = JSON.stringify(info);
      if (key !== snapshot) {
        snapshot = key;
        const inactive = !info.joined && ["not_joined", "disabled"].includes(info.state);
        mount(holder, inactive ? null : joinedCard(info, load, onLeaveGateway));
      }
    } catch (error) {
      if (!controller.signal.aborted) { snapshot = ""; mount(holder, errorState(error, load)); }
    } finally { loading = false; }
  }
  ctx.every(4000, load);
  load();
  return { holder, load };
}

function joinedCard(info, load, onLeaveGateway) {
  const leave = el("button", { class: "btn btn-danger", type: "button", onclick: async () => {
    if (!await confirmDialog({ title: "退出网关？", danger: true, confirmLabel: "退出",
      message: "会删除本机的设备凭据并断开连接。网关控制台里的设备记录保留，之后可以用新邀请重新加入。" })) return;
    try {
      await fetchJSON("/api/cloud/leave", { method: "POST" });
      toast("已退出网关");
      await onLeaveGateway?.();
    } catch { /* toasted */ }
    load();
  } }, icon("log-out", { size: 16 }), "退出网关");
  const since = info.state === "connected" && info.since ? relTime(info.since).replace("前", "") : "—";
  return el("section", { class: "card" },
    el("div", { class: "card-head" }, el("h2", {}, "网关"), pill(info.state === "connected" ? "online" : info.state === "error" ? "error" : "connecting", info.joined && ["not_joined", "disabled"].includes(info.state) ? "已登记，未连接" : LINK_TEXT[info.link] || STATE_TEXT[info.state] || info.state)),
    el("div", { class: "card-body stack lg" },
      info.state === "revoked" ? el("div", { class: "banner bad", role: "status" },
        "此设备的网关凭据已被吊销。退出后可以用新邀请码重新加入。") : null,
      info.state === "error" ? el("div", { class: "banner bad" }, icon("circle-alert", { size: 18 }), el("div", { class: "banner-body" },
        el("div", { class: "banner-title" }, "连接不上网关"), el("div", { class: "muted" }, `原因：${info.error || "未知"}。客户端会自动重试。`))) : null,
      el("dl", { class: "kv" },
        el("dt", {}, "网关"), el("dd", {}, info.hub ? el("a", { href: info.hub, target: "_blank", rel: "noopener" }, hubHost(info.hub)) : "—"),
        el("dt", {}, "设备 ID"), el("dd", { class: "mono" }, info.agent_id || "—"),
        el("dt", {}, "显示名"), el("dd", {}, info.display_name || info.hostname || "—", " ",
          info.hub ? el("a", { class: "small", href: `${info.hub}/#/devices`, target: "_blank", rel: "noopener" }, "在云端控制台修改备注名") : null),
        el("dt", {}, "已连接"), el("dd", {}, since)),
      (info.features || []).length ? el("details", { class: "advanced" }, el("summary", {}, "网关特性"),
        el("div", { class: "row wrap", style: { marginTop: "8px" } }, info.features.map((f) => el("span", { class: "tag mono" }, f)))) : null,
      el("div", { class: "row wrap" },
        info.hub ? el("a", { class: "btn btn-primary", href: info.hub, target: "_blank", rel: "noopener" }, icon("external-link", { size: 16 }), "打开云端控制台") : null,
        info.managed ? el("span", { class: "faint small" }, "由私有入网配置管理") : leave)));
}
