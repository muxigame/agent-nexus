// One network page with independent gateway and peer protocols.
import { gatewayMembership } from "/local/cloud.js";
import { decodeInvite, inviteFromText, hubHost } from "/ui/invite.js";
import { viewerLink } from "/ui/viewer-window.js";
import { el, mount, icon, fetchJSON, toast, confirmDialog, copy as copyText, modal, emptyState, errorState } from "/ui/ui.js";

import { openFiles } from "/local/files.js";
import { portMappingDialog } from "/local/port-mapping.js";

const API = "/api/peer-network";
const SERVICES = [["mcp.device_info", "设备信息"], ["mcp.device_time", "设备时间"], ["agents.run", "在本机运行对话"],
  ["agents.workspace.read", "读取我选中的会话目录"], ["agents.workspace.write", "写入我选中的会话目录"],
  ["desktop", "远程桌面"], ["terminal", "独立终端"], ["files.read", "读取独立文件分享"], ["files.write", "写入独立文件分享"]];
const post = (op, body) => fetchJSON(`${API}/${op}`, { method: "POST", body, keepCache: true });
const input = (attrs) => el("input", { class: "input", ...attrs });
const text = ({ value = "", ...attrs }) => el("textarea", { class: "textarea mono", ...attrs }, value);
const field = (label, control, hint) => el("label", { class: "field" }, el("span", { class: "field-label" }, label),
  control, hint ? el("span", { class: "hint" }, hint) : null);

export function networkPage(ctx, route) {
  const content = el("div", { class: "stack lg" });
  const flow = el("div");
  const actions = el("div", { class: "row wrap" });
  const gateway = gatewayMembership(ctx, () => load());
  const heading = el("div", { class: "page-head" },
    el("div", { class: "titles" }, el("h1", {}, "组网"),
      el("p", {}, "创建自己的设备网络，或用邀请码加入现有网络。")));
  const createButton = el("button", { class: "btn btn-primary", type: "button", onclick: () => open("create") }, icon("plus"), "创建");
  const joinButton = el("button", { class: "btn", type: "button", onclick: () => open("join") }, icon("link"), "加入");
  mount(ctx.page, heading, actions, flow, gateway.holder, content);
  let disposed = false, state = null, draft = route.query.get("invite") || "", mode = draft ? "join" : null;
  let readSequence = 0;
  ctx.onLeave(() => { disposed = true; });
  function open(next) {
    mode = next;
    if (state?.network_mode !== "none") { mount(flow); return; }
    createButton.setAttribute("aria-expanded", String(mode === "create"));
    joinButton.setAttribute("aria-expanded", String(mode === "join"));
    mount(flow, mode === "create" ? createNetwork() : mode === "join" ? join() : null);
  }
  async function load(modeOnly = false) {
    const sequence = ++readSequence;
    try {
      const latest = await fetchJSON(API, { quiet: true });
      if (disposed || sequence !== readSequence) return;
      if (!["none", "gateway", "peer", "conflict"].includes(latest.network_mode)) {
        throw new Error("暂时无法确认本机的组网状态");
      }
      const changed = state?.network_mode !== latest.network_mode;
      if (modeOnly && !changed && state?.locked === latest.locked) return;
      state = { networks: [], ...latest };
      mount(actions, state.network_mode === "none" ? [createButton, joinButton] : null);
      if (changed || state.network_mode !== "none") open(mode);
      mount(content, ...render());
    } catch (err) {
      if (disposed || sequence !== readSequence) return;
      mount(actions);
      mount(flow);
      state = null;
      mount(content, errorState(err, () => load()));
    }
  }

  function join() {
    const code = text({ id: "invite", rows: 3, value: draft, required: true, placeholder: "粘贴网关或设备网络的邀请码",
      autocomplete: "off", spellcheck: "false", "aria-label": "邀请码" });
    const error = el("div", { class: "error-text", role: "alert", hidden: true });
    const hint = el("p", { class: "hint", role: "status" });
    const button = el("button", { type: "submit", class: "btn btn-primary" }, "继续");
    const kind = () => {
      const value = code.value.trim();
      const cloud = decodeInvite(value);
      return cloud ? { type: "gateway", cloud, invite: inviteFromText(value) }
        : /^anxp[12]\./.test(value) ? { type: "peer", invite: value } : null;
    };
    const previewKind = () => {
      draft = code.value;
      error.hidden = true;
      code.removeAttribute("aria-invalid");
      const target = kind();
      hint.textContent = target?.type === "gateway" ? `网关：${hubHost(target.cloud.hub)}`
        : target?.type === "peer" ? "设备网络邀请码，继续后可查看签名和邀请设备。"
        : "支持网关邀请码、网关邀请链接和设备网络邀请码。";
    };
    const fail = (message) => {
      error.textContent = message;
      error.hidden = false;
      code.setAttribute("aria-invalid", "true");
    };
    const finish = () => {
      draft = "";
      history.replaceState(history.state, "", "#/network");
      open(null);
    };
    code.addEventListener("input", previewKind);
    previewKind();
    return el("section", { class: "card" },
      el("div", { class: "card-head" }, el("h2", {}, "加入网络")),
      el("div", { class: "card-body" }, el("form", { class: "form", onsubmit: async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        const target = kind();
        if (!target) { fail("无法识别这个邀请码，请检查是否完整。"); return; }
        const entered = code.value;
        const stillCurrent = () => !disposed && mode === "join" && code.isConnected && code.value === entered;
        button.disabled = true;
        try {
          if (target.type === "gateway") {
            const result = await fetchJSON("/api/cloud/join", { method: "POST", quiet: true, body: { invite: target.invite } });
            if (stillCurrent()) {
              finish();
              toast(`已加入 ${hubHost(result.hub)}`);
            }
            if (!disposed) await Promise.all([gateway.load(), load()]);
            return;
          }
          const preview = await fetchJSON(API + "/inspect", { method: "POST", quiet: true, body: { invite: target.invite }, keepCache: true });
          if (!stillCurrent()) return;
          const locked = state?.locked;
          const dialog = modal({
            title: preview.network_name || "设备网络",
            description: preview.name_verified
              ? "已验证网络名称和设备签名。验签通过不代表您认识或信任邀请者。"
              : "设备签名已验证；此邀请码没有经网络创建者签名的名称。",
            body: el("div", { class: "stack" },
              el("strong", {}, "已签名设备"),
              (preview.devices || [{ fingerprint: preview.issuer, inviter: true }]).map(d =>
                el("div", { class: "stack", style: { minWidth: 0 } },
                  el("span", {}, [d.name, d.inviter ? "邀请设备" : "已签名成员"].filter(Boolean).join(" · ")),
                  el("code", { class: "truncate", title: d.fingerprint }, d.fingerprint))),
              el("strong", {}, "邀请设备联系地址"),
              ...preview.contacts.map(address => el("code", { class: "truncate", title: address }, address)),
              el("p", { class: "hint" }, "这些是签发时的信息，不表示设备在线或已经授权。请通过你信任的渠道核对邀请设备指纹。"),
              locked ? el("p", { class: "hint" }, "解锁本机后才能加入。") : null),
            actions: [{ label: "关闭" }, ...(!locked ? [{ label: "信任邀请并加入", variant: "primary", onClick: async () => {
              if (!stillCurrent()) return;
              try { await post("join", { invite: target.invite, start_transport: true }); }
              catch { return false; }
              if (stillCurrent()) finish();
              toast("已加入设备网络，工具权限需要对方单独授予");
              await load();
            } }] : [])] });
          ctx.onLeave(() => dialog.close());
          await dialog.closed;
        } catch (err) {
          const errors = { expired: "邀请已过期，请重新生成", used: "这个邀请已经使用过了", revoked: "这个邀请已被作废",
            hub_unreachable: "无法连接网关，请检查邀请中的地址是否可达", invalid_invite: "邀请码无效", already_joined: "这台设备已经加入了网关" };
          if (stillCurrent()) fail(errors[err.data?.code] || err.message);
          if (err.status === 409) await load(true);
        } finally { button.disabled = false; }
      } }, field("邀请码", code), error, hint, button)));
  }

  function showPorts(net, device) {
    const scope = state.port_scope;
    const peers = net.peers.filter(p => !p.revoked).map(p => ({
      device_id: p.id, display_name: p.id.slice(0, 12), port_mapping: true,
    }));
    const dialog = portMappingDialog(device, peers, null, () => !disposed && state.port_scope === scope && !state.locked,
      { base: `${API}/ports/${encodeURIComponent(net.id)}`, scope });
    ctx.onLeave(() => dialog.close());
  }

  function modelChoices(rows, selected) {
    return rows.map(row => {
      const check = input({ type: "checkbox", class: "", checked: selected.includes(row.kind), disabled: state.locked });
      return [row.kind, check, el("label", { class: "check" }, check,
        `${row.label} · ${row.provider_label}${row.ready ? "" : "（本机未就绪）"}`)];
    });
  }

  function shareModels(net) {
    const rows = state.local_models || [];
    const controls = modelChoices(rows, net.models || []);
    return el("details", { class: "card-body stack" }, el("summary", {}, "共享本机 API 模型"),
      el("p", { class: "hint" }, "只同步模型名和就绪状态。密钥留在本机，调用仍需向配对设备逐个授予。"),
      el("div", { class: "row wrap" }, ...controls.map(x => x[2])),
      controls.length ? action("保存共享模型", async () => {
        await post("models-share", { network: net.id, models: controls.filter(x => x[1].checked).map(x => x[0]) });
        await load();
      }) : el("a", { href: "#/agent?tab=api&device=" }, "在这台设备配置模型和密钥"));
  }

  function grantRow(net, item) {
    const checks = SERVICES.map(([id, label]) => {
      const control = input({ type: "checkbox", class: "", checked: item.grants.includes(id), disabled: item.revoked || state.locked });
      return [id, control, el("label", { class: "check" }, control, label)];
    });
    const body = { network: net.id, peer: item.id };
    const modelControls = modelChoices((state.local_models || []).filter(r => (net.models || []).includes(r.kind)), item.models || []);
    return el("div", { class: "card-body stack" },
      el("div", { class: "row between wrap" }, el("code", { class: "mono truncate", title: item.id }, item.id),
        item.revoked ? el("span", { class: "pill bad" }, "本机已撤销") : null),
      item.revoked ? null : el("div", { class: "row wrap" }, ...checks.map(entry => entry[2]),
        action("保存授予此设备的权限", async () => {
          await post("grant", { ...body, services: checks.filter(([, c]) => c.checked).map(([id]) => id) });
          toast("已保存。只影响这台目标设备的工具权限。");
          await load();
        }),
        action("打开设备", async () => {
          const ref = `peer.${net.id}.${item.id}`;
          const request = new AbortController();
          const inner = el("div", { class: "stack", role: "status" }, "正在连接设备，读取可用功能…");
          const panel = modal({ title: "独立设备", description: "空白的功能未获授权或对方不支持。端口需要对方另行授权。",
            body: inner, actions: [{ label: "关闭" }] });
          panel.closed.then(() => request.abort());
          ctx.onLeave(() => { request.abort(); panel.close(); });
          let row;
          try {
            const info = await fetchJSON(`${API}/device/${encodeURIComponent(ref)}`, { quiet: true, signal: request.signal });
            row = info.devices[0];
          } catch { /* use the inline explanation, no toast after close */ }
          if (request.signal.aborted) return;
          if (!row) { mount(inner, "设备不可达或未授权。请检查设备是否运行、联系地址和中转设置。"); return; }
          const go = (name, service) => {
            const link = viewerLink(service, ref);
            return el("a", { class: "btn", href: link.href, target: link.target,
              onclick: (event) => { link.onclick(event); panel.close(); } }, name);
          };
          mount(inner, el("strong", {}, row.display_name), el("div", { class: "row wrap" },
              row.desktop ? go("进入桌面", "desktop") : null,
              row.terminal ? go("终端", "terminal") : null,
              row.files ? el("button", { class: "btn", type: "button", onclick: () => {
                panel.close(); openFiles(row);
              } }, "文件传输") : null,
              row.port_mapping && state.port_scope ? el("button", { class: "btn", type: "button", onclick: () => {
                panel.close(); showPorts(net, { ...row, device_id: item.id });
              } }, "端口映射") : null,
              !row.desktop && !row.terminal && !row.files && !row.port_mapping ? "对方还没有授权可用的远程功能" : null));
        }, !state.listener),
        action("刷新联系地址", async () => { await post("contact", body); toast("已更新联系地址"); }, !state.listener),
        action("撤销", async () => {
          if (!await confirmDialog({ title: "撤销这台设备？", confirmLabel: "撤销", danger: true,
            message: "这台设备将无法调用本机工具。其他设备上的权限不会被代为更改。" })) return;
          await post("revoke", body);
          await load();
        })),
      item.revoked || !modelControls.length ? null : el("details", { class: "stack" }, el("summary", {}, "授予此设备模型调用权限"),
        el("div", { class: "row wrap" }, ...modelControls.map(x => x[2])),
        action("保存模型调用权限", async () => {
          await post("models-grant", { ...body, models: modelControls.filter(x => x[1].checked).map(x => x[0]) });
          await load();
        })));
  }

  function action(label, run, disabled = false) {
    return el("button", { class: "btn", type: "button", disabled: disabled || state.locked, onclick: async (e) => {
      const button = e.currentTarget;
      button.disabled = true;
      try { await run(); } catch { /* toasted */ } finally { button.disabled = false; }
    } }, label);
  }

  function network(net) {
    const canInvite = state.listener && net.can_invite && (state.transport.contacts.length || state.transport.relays.length);
    const delegate = input({ type: "checkbox", class: "", disabled: !canInvite || state.locked });
    const share = input({ type: "checkbox", class: "", disabled: !canInvite || state.locked });
    const publicName = input({ maxlength: 64, placeholder: "不填写就只显示指纹", disabled: !canInvite || state.locked });
    return el("section", { class: "card" }, el("div", { class: "card-head row wrap" },
      el("div", { class: "stack", style: { minWidth: 0 } }, el("h2", {}, net.name || "设备网络"), el("code", { class: "truncate", title: net.id }, net.id)),
      canInvite ? el("div", { class: "stack" }, field("公开设备名（可选）", publicName),
        el("div", { class: "row wrap" }, el("label", { class: "check" }, delegate, "允许对方继续邀请"),
        el("label", { class: "check" }, share, "同时公开部分已签名成员的指纹")),
        action("签发单次邀请", async () => {
          const issued = await post("invite", { network: net.id, can_invite: delegate.checked,
            device_name: publicName.value.trim(), share_devices: share.checked });
          modal({ title: "设备网络邀请码", description: "网络名、邀请设备指纹和联系地址是明文。谁拿到都能读，并可能在 15 分钟内使用一次。只发给你想邀请的人。",
            body: text({ rows: 4, value: issued.invite, readOnly: true, "aria-label": "已签发的邀请码" }),
            actions: [{ label: "关闭" }, { label: "复制", variant: "primary", onClick: async () => copyText(issued.invite) }] });
        })) : net.can_invite && !state.locked ?
        el("p", { class: "hint" }, "暂时无法签发邀请码：尚无其他设备可达的直连或中转地址。") : null),
      shareModels(net),
      state.port_scope ? el("div", { class: "card-body" }, action("授权本机端口", async () => showPorts(net, { self: true }),
        !net.peers.some(item => !item.revoked))) : null,
      net.peers.length ? net.peers.map(item => grantRow(net, item))
        : el("div", { class: "card-body" }, emptyState({ icon: "monitor", title: "还没有配对设备", compact: true })));
  }

  function createNetwork() {
    const owned = state?.networks.find(n => n.owner);
    const name = input({ maxlength: 64, required: true, placeholder: "例如：我的设备网络",
      value: owned?.name || "", disabled: !state || state.locked });
    const submit = el("button", { class: "btn btn-primary", type: "submit", disabled: !state || state.locked },
      owned ? "重新启用设备网络" : "创建网络");
    const form = el("form", { class: "form", onsubmit: async (e) => {
      e.preventDefault();
      submit.disabled = true;
      try { await post("create", { name: name.value.trim(), start_transport: true }); if (!disposed) open(null); await load(); }
      catch { /* toasted */ } finally { submit.disabled = state.locked; }
    } }, field("网络名称", name, "网络名称由创建者签名，会随新邀请码公开。"), submit);
    return el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, owned ? "重新启用本机网络" : "创建设备网络")),
      el("div", { class: "card-body stack" }, el("p", { class: "hint" }, "这里创建的是设备网络。中心化网关由管理员独立部署。"), form));
  }

  function render() {
    const peerActive = state.network_mode === "peer" || state.network_mode === "conflict";
    const detach = action("断开设备网络", async () => {
      if (!await confirmDialog({ title: "断开设备网络？", danger: true, confirmLabel: "断开",
        message: "这台设备会停止所有设备网络连接。配对成员和权限保留，之后重新启用设备网络时会恢复。" })) return;
      await post("leave", {});
      toast("已断开设备网络");
      await load();
    });
    return [
      state.network_mode === "conflict" ? el("div", { class: "banner warn", role: "status" },
        "本机保留了两种组网登记。请选择保留一种：退出网关，或断开设备网络。现有数据不会自动删除。") : null,
      state.locked && state.network_mode !== "gateway" ? el("div", { class: "banner warn" }, "本机已锁定。解锁后才能变更设备网络。") : null,
      peerActive ? el("section", { class: "card" }, el("div", { class: "card-head" },
        el("h2", {}, "设备网络"), el("span", { class: "pill neutral" }, state.listener ? "已启用" : "已登记，未连接")),
        el("div", { class: "card-body stack" }, state.error ? el("p", { class: "hint" }, state.error) : null, detach)) : null,
      ...(peerActive ? state.networks.map(network) : []),
      peerActive && state.networks.length ? el("details", { class: "card-body stack" },
        el("summary", {}, "接入本机 MCP"),
        el("code", { class: "mono" }, location.origin + "/mcp/peers"),
        el("p", { class: "hint" }, "设备入网不会自动授予权限。桌面、终端、文件与跨设备对话仍使用各自的权限。")) : null];
  }

  load();
  ctx.every(4000, () => load(true));
}
