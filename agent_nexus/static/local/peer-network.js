// Independent peer networks. This page never changes the existing gateway connection.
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

export function peerNetworkPage(ctx) {
  const content = el("div", { class: "stack lg" });
  const heading = el("div", { class: "page-head" },
    el("div", { class: "titles" }, el("h1", {}, "独立组网"),
      el("p", {}, "创建/加入去中心化网络。设备自己签发邀请，和中心化网关可同时使用。")),
    el("a", { class: "btn", href: "#/cloud" }, icon("cloud"), "连接中心化网关"));
  mount(ctx.page, heading, content);
  let disposed = false, state = null;
  ctx.onLeave(() => { disposed = true; });
  async function load() {
    try {
      state = await fetchJSON(API, { quiet: true });
      if (!disposed) mount(content, ...render());
    } catch (err) {
      if (!disposed) mount(content, errorState(err, load));
    }
  }

  function transport() {
    const data = state.transport;
    const enabled = input({ type: "checkbox", checked: data.enabled, class: "" });
    const bind = input({ value: data.bind, placeholder: "127.0.0.1" });
    const port = input({ type: "number", min: "0", max: "65535", required: true, value: data.port });
    const contacts = text({ rows: 2, value: data.contacts.join("\n"), placeholder: "anx+tls://可达地址:端口", spellcheck: "false" });
    const relayRows = el("div", { class: "stack" });
    const addRelay = (url) => {
      const endpoint = input({ type: "url", placeholder: "wss://中转地址/peer/relay", value: url || "" });
      const token = input({ type: "password", placeholder: url ? "留空沿用已保存的中转密钥" : "中转专用密钥", autocomplete: "off" });
      const row = el("div", { class: "stack", dataset: { relay: "" } },
        el("div", { class: "row between" }, el("span", { class: "muted small" }, "独立中转"),
          el("button", { class: "btn btn-sm", type: "button", onclick: () => row.remove() }, "移除中转")),
        field("中转地址", endpoint), field("中转密钥", token));
      relayRows.append(row);
    };
    for (const url of data.relays) addRelay(url);
    const save = el("button", { type: "submit", class: "btn btn-primary", disabled: state.locked }, "保存连接配置");
    const form = el("form", { class: "form", onsubmit: async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      const relays = Object.fromEntries([...relayRows.children].map(row => Array.from(row.querySelectorAll("input"), x => x.value.trim()))
        .filter(([url]) => url));
      save.disabled = true;
      try {
        await post("settings", { enabled: enabled.checked, bind: bind.value.trim(), port: Number(port.value),
          contacts: contacts.value.split(/\s+/).filter(Boolean), relays });
        await load();
        toast("独立组网配置已保存");
      } catch { /* error is shown by fetchJSON */ } finally { save.disabled = false; }
    } }, el("label", { class: "check" }, enabled, "开启独立组网"),
      el("div", { class: "form-row" }, field("本机监听地址", bind), field("监听端口", port, "0 表示自动，仅用于中转或本机测试。")),
      field("本机对外直连地址（每行一个）", contacts, "填写其他设备实际可达的地址；不会代您开放防火墙或路由器端口。"),
      relayRows, el("div", { class: "row wrap" }, el("button", { type: "button", class: "btn", onclick: () => addRelay() }, "添加中转"), save));
    return el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, "连接配置"),
      state.listener ? el("span", { class: "pill ok" }, "已开启") : el("span", { class: "pill neutral" }, "未开启")),
      el("div", { class: "card-body stack" }, state.error ? el("div", { class: "banner warn" }, state.error) : null, form));
  }

  function join() {
    const code = text({ rows: 3, required: true, placeholder: "anxp2.{…} 或 anxp1.…", autocomplete: "off", spellcheck: "false", "aria-label": "设备邀请码" });
    const button = el("button", { type: "submit", class: "btn btn-primary" }, "验签并预览");
    return el("form", { class: "form", onsubmit: async (event) => {
      event.preventDefault();
      if (button.disabled) return;
      button.disabled = true;
      try {
        const invite = code.value.trim();
        const preview = await post("inspect", { invite });
        if (disposed || code.value.trim() !== invite) return;
        const canJoin = state.listener && !state.locked;
        const result = modal({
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
            !canJoin ? el("p", { class: "hint" }, state.locked ? "解锁本机后才能加入。" : "开启独立组网后才能加入。") : null),
          actions: [{ label: "关闭" }, ...(canJoin ? [{ label: "信任邀请并加入", variant: "primary", onClick: async () => {
            if (disposed || code.value.trim() !== invite) return;
            await post("join", { invite });
            code.value = "";
            toast("已加入设备网络，工具权限需要对方单独授予");
            await load();
          } }] : [])] });
        ctx.onLeave(() => result.close());
      } catch { /* toasted */ } finally { button.disabled = false; }
    } }, field("来自其他设备的单次邀请码", code, "可先验证预览，不会连接对方设备或消耗邀请码。"), button);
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
        })) : null),
      shareModels(net),
      state.port_scope ? el("div", { class: "card-body" }, action("授权本机端口", async () => showPorts(net, { self: true }),
        !net.peers.some(item => !item.revoked))) : null,
      net.peers.length ? net.peers.map(item => grantRow(net, item))
        : el("div", { class: "card-body" }, emptyState({ icon: "monitor", title: "还没有配对设备", compact: true })));
  }

  function createNetwork() {
    const owned = state.networks.find(n => n.owner);
    const name = input({ maxlength: 64, required: true, placeholder: "例如：我的设备网络",
      value: owned?.name || "", disabled: state.locked });
    const submit = el("button", { class: "btn btn-primary", type: "submit", disabled: state.locked },
      owned ? "保存网络名称" : "创建自己的网络");
    const form = el("form", { class: "form", onsubmit: async (e) => {
      e.preventDefault();
      submit.disabled = true;
      try { await post("create", { name: name.value.trim() }); await load(); }
      catch { /* toasted */ } finally { submit.disabled = state.locked; }
    } }, field("网络名称", name, "网络名称由创建者签名，会随新邀请码公开。"), submit);
    return el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, owned ? "本机创建的网络" : "创建去中心化网络")),
      el("div", { class: "card-body stack" }, form));
  }

  function render() {
    return [state.locked ? el("div", { class: "banner warn" }, "本机已锁定。解锁后才能变更独立组网配置。") : null,
      createNetwork(), transport(),
      el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, "加入另一台设备的网络")),
        el("div", { class: "card-body" }, join())),
      ...state.networks.map(network),
      el("section", { class: "card" }, el("div", { class: "card-body stack" }, el("h2", {}, "接入本机 MCP"),
        el("code", { class: "mono" }, `${location.origin}/mcp/peers`),
        el("p", { class: "muted small" }, "设备入网不会自动授予权限。桌面、终端、文件与跨设备对话须分别授权；原网关连接保持不变。")))];
  }
  load();
}
