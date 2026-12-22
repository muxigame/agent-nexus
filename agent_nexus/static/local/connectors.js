// The client catalog. Plugins still own their installation and process lifecycle.
// Explicit local MCP/CLI configs and gateway API connections never share a write path.
import { el, mount, icon, fetchJSON, toast, modal, confirmDialog, emptyState, pill, skeletonRows } from "/ui/ui.js";
import { CLIENT_REGISTRY, gatewayAccess, connectorDrawer, showTools } from "/ui/gateway-connectors.js";
import { catalogGroups, connectorInfo } from "/ui/connector-catalog.js";
import { pluginManager } from "/local/plugins.js";

const TRANSPORT_LABEL = { http: "MCP · HTTP", sse: "MCP · SSE", stdio: "CLI · MCP 命令（stdio）" };

function field(label, control, hint) {
  return el("div", { class: "field" }, el("label", {}, label), control, hint ? el("span", { class: "faint xs" }, hint) : null);
}

function localEditor(existing, onSaved, initial = "http") {
  const name = el("input", { class: "input mono", placeholder: "例如 vscode-mcp", value: existing?.name || "", disabled: !!existing });
  const title = el("input", { class: "input", placeholder: "显示名称（可选）", value: existing?.title && existing.title !== existing.name ? existing.title : "" });
  const description = el("input", { class: "input", placeholder: "给 AI 看的说明（可选）", value: existing?.description || "" });
  const transport = el("select", { class: "select" }, Object.entries(TRANSPORT_LABEL).map(([value, label]) =>
    el("option", { value, selected: (existing?.transport || initial) === value }, label)));
  const url = el("input", { class: "input mono", placeholder: "http://127.0.0.1:3000/mcp", value: existing?.url || "" });
  const command = el("input", { class: "input mono", placeholder: "npx -y @modelcontextprotocol/server-filesystem C:\\data",
    value: (existing?.command || []).join(" ") });
  const cwd = el("input", { class: "input mono", placeholder: "工作目录（可选）", value: existing?.cwd || "" });
  const authType = el("select", { class: "select" }, [["none", "无"], ["bearer", "Bearer 令牌"], ["headers", "自定义请求头"]].map(([value, label]) =>
    el("option", { value, selected: (existing?.auth?.type || "none") === value }, label)));
  const token = el("input", { class: "input mono", type: "password", autocomplete: "off",
    placeholder: existing?.auth?.type === "bearer" ? "已保存；留空则不变" : "令牌" });
  const headers = el("textarea", { class: "textarea mono", rows: 3, placeholder: existing?.auth?.type === "headers"
    ? `已保存（${(existing.auth.headers || []).join("、")}）；留空则不变` : "X-Api-Key: ...\nX-Region: cn-hangzhou" });
  const httpPart = el("div", { class: "stack" }, field("地址", url), field("认证", authType),
    field("令牌", token, "保存在本机 secrets/ 目录，不写进配置文件，也不会显示出来"), field("请求头", headers, "每行一个：名称: 值"));
  const stdioPart = el("div", { class: "stack" }, field("启动命令", command, "agent-nexus 会在需要时启动它并通过标准输入输出通信"), field("工作目录", cwd));
  const sync = () => {
    const isStdio = transport.value === "stdio";
    httpPart.hidden = isStdio; stdioPart.hidden = !isStdio;
    token.parentElement.hidden = authType.value !== "bearer";
    headers.parentElement.hidden = authType.value !== "headers";
  };
  transport.addEventListener("change", sync); authType.addEventListener("change", sync); sync();

  return modal({ title: existing ? `编辑 ${existing.title}` : "添加本机连接器",
    description: "运行位置：本机。配置和凭据仅保存在这台设备上，设备离线后无法调用。",
    body: el("div", { class: "stack" }, field("名称", name, "设备目录里显示为 <设备>/<名称>"), field("显示名称", title), field("说明", description),
      field("接入方式", transport), httpPart, stdioPart),
    actions: [{ label: "取消" }, { label: "保存", variant: "primary", submit: true, onClick: async () => {
      const body = { enabled: existing?.enabled ?? true, title: title.value.trim(), description: description.value.trim(), transport: transport.value };
      if (transport.value === "stdio") {
        body.command = existing?.command && command.value === existing.command.join(" ")
          ? existing.command : command.value.trim().split(/\s+/).filter(Boolean);
        if (cwd.value.trim()) body.cwd = cwd.value.trim();
      } else {
        body.url = url.value.trim();
        body.auth = { type: authType.value };
        if (authType.value === "bearer" && token.value.trim()) body.auth.token = token.value.trim();
        if (authType.value === "headers" && headers.value.trim()) {
          body.auth.headers = Object.fromEntries(headers.value.split("\n").map((line) => line.split(/:(.*)/s))
            .filter((parts) => parts[0]?.trim()).map(([key, value]) => [key.trim(), (value || "").trim()]));
        }
      }
      if (!name.value.trim()) { toast("请填写名称", { type: "bad" }); name.focus(); return false; }
      try {
        if (!existing) {
          const list = await fetchJSON("/api/local-connectors", { quiet: true });
          if (list.connectors.some((c) => c.name === name.value.trim())) {
            toast("本机已有同名连接器，请改名或从列表编辑", { type: "bad" }); return false;
          }
        }
        await fetchJSON(`/api/local-connectors/${encodeURIComponent(name.value.trim())}`, { method: "PUT", body, quiet: true });
      } catch (error) { toast(error.message, { type: "bad" }); return false; }
      toast("已保存到本机");
      onSaved();
    } }] });
}

const enc = encodeURIComponent;
const LOCAL = "/api/local-connectors/";

function chooseMethod(access, reason, onPick) {
  function option(key, glyph, title, hint, disabled = false) {
    return el("button", { class: "choice connector-choice", type: "button", disabled, dataset: { method: key },
      onclick: () => { dialog.close(); onPick(key); } }, icon(glyph, { size: 18 }),
      el("span", { class: "stack grow", style: { gap: 2 } },
        el("span", { class: "choice-title" }, title), el("span", { class: "choice-sub" }, hint)));
  }
  const dialog = modal({ title: "添加连接器", size: "sm",
    body: el("div", { class: "stack" },
      option("api", "cloud", "API · 网关", access
        ? `在 ${access.origin} 添加 MCP 服务（HTTP / SSE），设备离线仍可用。`
        : reason || "正在确认网关…", !access),
      !access ? el("a", { href: "#/network", onclick: () => dialog.close() }, "查看网关连接") : null,
      option("mcp", "plug", "MCP · 本机", "连接编辑器或内网中的 MCP 地址（HTTP / SSE）。"),
      option("cli", "terminal", "CLI · 本机", "用本机命令启动 MCP 服务，通过标准输入输出通信。"),
      option("package", "package", "安装插件包", "从网关插件库、文件夹、Git 或压缩包安装到本机。")),
    actions: [{ label: "取消" }] });
  return dialog;
}

function connectionRow(entry, actions) {
  const { item, scope, method, host, source } = entry;
  const remote = source === "gateway";
  const label = item.title || item.name;
  const login = remote && item.state === "needs_login";
  const state = remote ? pill(item.state) : pill(item.enabled ? "ok" : "disabled", item.enabled ? "已启用" : "已停用");
  const details = [remote ? "hub/" + item.name : item.name, host, item.transport === "stdio" ? "stdio" : null,
    remote && item.tools_count != null ? item.tools_count + " 个工具" : null].filter(Boolean).join(" · ");
  const test = el("button", { class: "btn btn-sm", type: "button", disabled: remote && !login && !item.enabled,
    onclick: async () => {
      test.disabled = true;
      try { await actions.test(); } finally { test.disabled = false; }
    } }, login ? "登录" : "测试");
  return el("div", { class: "list-item wrap-sm connector-row", dataset: { connector: item.name, scope: source } },
    el("span", { class: "avatar lg" }, icon(remote ? "cloud" : method === "CLI" ? "terminal" : "plug", { size: 18 })),
    el("div", { class: "stack grow", style: { gap: "2px" } },
      el("div", { class: "row wrap" }, el("span", { class: "title truncate" }, label),
        el("span", { class: "tag" }, `${scope} · ${method}`)),
      el("span", { class: "sub mono truncate" }, details)),
    el("div", { class: "meta" }, state, test,
      el("button", { class: "btn btn-sm", type: "button", onclick: actions.edit }, "编辑"),
      el("button", { class: "btn btn-ghost btn-sm btn-icon", type: "button", "aria-label": "删除", title: "删除", onclick: actions.remove },
        icon("trash", { size: 14 }))));
}

export function localConnectorsPage(ctx, route) {
  let local = [], gateway = [], access, localError, gatewayError, dialog, disposed = false;
  let tab = route.query.get("tab") === "attention" ? "attention" : route.query.get("tab") === "running" ? "running" : "all";
  const plugins = pluginManager(ctx, render);
  const holder = el("div", { class: "stack lg" }, skeletonRows(4));
  const search = el("input", { class: "input", type: "search", "aria-label": "搜索连接器", placeholder: "搜索名称、用途或接入方式", oninput: render });
  const status = el("div", { class: "tabs", role: "tablist", "aria-label": "连接器状态" });
  const add = el("button", { class: "btn btn-primary", type: "button", onclick: openPicker }, icon("plus", { size: 16 }), "添加连接器");
  const scope = el("p");
  mount(ctx.page, el("div", { class: "page-head" },
    el("div", { class: "titles" }, el("h1", {}, "连接器"), scope),
    el("div", { class: "actions" }, plugins.rescan, plugins.install, add)),
  el("div", { class: "connector-filters" }, search, status), holder);

  function openPicker() {
    const target = access;
    dialog = chooseMethod(target, gatewayError, (method) => {
      if (method === "package") plugins.openInstall();
      else if (method === "api") dialog = connectorDrawer(null, loadGateway, target);
      else dialog = localEditor(null, loadLocal, method === "cli" ? "stdio" : "http");
    });
  }

  async function loadLocal() {
    try {
      const data = await fetchJSON("/api/local-connectors", { quiet: true });
      local = data.connectors.map((item) => connectorInfo(item, "local"));
      localError = null;
    } catch (error) { localError = error.message; local = []; }
    render();
  }

  // Do not use the stale-while-revalidate cache for gateway definitions, and never use
  // /api/local-connectors as a fallback for an unavailable or old gateway.
  let generation = 0;
  async function loadGateway() {
    const current = ++generation;
    try {
      const data = await fetchJSON(CLIENT_REGISTRY, { quiet: true, signal: AbortSignal.timeout(2500) });
      if (current !== generation) return;
      access = gatewayAccess(data);
      gateway = data.connectors.map((item) => ({ ...connectorInfo(item, "gateway"),
        attention: ["needs_login", "error"].includes(item.state), running: item.state === "ok" }));
      gatewayError = null;
    } catch (error) {
      if (current !== generation) return;
      access = null;
      gateway = [];
      gatewayError = ({ unsupported_gateway: "请先升级网关", locked: "请先解锁设备", no_gateway: "尚未连接网关" })[error.data?.code] || error.message;
    }
    render();
  }

  function localActions(item) {
    const path = LOCAL + enc(item.name);
    return {
      edit: () => { dialog = localEditor(item, loadLocal); },
      async test() {
        try {
          const result = await fetchJSON(path + "/test", { method: "POST", quiet: true });
          if (result.ok) toast(`连接正常：${result.tools.length} 个工具${result.tools.length ? `（${result.tools.slice(0, 5).join("、")}${result.tools.length > 5 ? "…" : ""}）` : ""}`);
          else toast(`连接失败：${result.error}`, { type: "bad", timeout: 8000 });
        } catch (error) { toast(error.message, { type: "bad" }); }
      },
      async remove() {
        if (!await confirmDialog({ title: `删除本机的 ${item.title || item.name}？`, danger: true, confirmLabel: "删除",
          message: "仅从这台设备移除这个连接器及其凭据。不会修改网关的同名连接器。" }) || disposed) return;
        try { await fetchJSON(path, { method: "DELETE" }); toast("已从本机删除"); } catch { /* toasted */ }
        loadLocal();
      },
    };
  }

  function gatewayActions(item, target) {
    const path = "/" + enc(item.name);
    return {
      edit: () => { dialog = connectorDrawer(item, loadGateway, target); },
      async test() {
        if (item.state === "needs_login") { target.login(); return; }
        try {
          const result = await target.request(path + "/test", { method: "POST" });
          if (disposed) return;
          if (result.ok) showTools(item, result);
          else toast(result.error || "测试失败", { type: "bad" });
        } catch { /* toasted */ }
        loadGateway();
      },
      async remove() {
        if (!await confirmDialog({ title: `从网关删除 ${item.title || item.name}？`, danger: true, confirmLabel: "从网关删除",
          message: `将从 ${target.origin} 删除 hub/${item.name} 及凭据。所有接入此网关的客户端都将无法再调用它。` }) || disposed) return;
        try { await target.request(path, { method: "DELETE" }); toast("已从网关删除"); } catch { /* toasted */ }
        loadGateway();
      },
    };
  }

  function row(entry) {
    if (entry.source === "package") return plugins.row(entry.item);
    return connectionRow(entry, entry.source === "gateway" ? gatewayActions(entry.item, access) : localActions(entry.item));
  }

  function render() {
    if (disposed) return;
    const packages = plugins.entries;
    const entries = [...packages, ...local, ...gateway];
    const disabled = packages.filter(({ item }) => item.installed && item.status === "disabled").map(({ item }) => item);
    const tabs = { all: entries, running: entries.filter((e) => e.running), attention: entries.filter((e) => e.attention) };
    const button = (id, label) => el("button", { class: "tab", role: "tab", type: "button", "aria-selected": String(tab === id),
      onclick: () => { tab = id; render(); } }, label, " ", el("span", { class: "count" }, tabs[id].length));
    mount(status, button("all", "全部"), button("running", "运行中"), button("attention", "需要处理"));
    const groups = catalogGroups(tabs[tab], search.value);
    mount(scope, access ? `本机与网关 · ${access.origin}` : gatewayError
      ? ["本机 · 网关 API 不可用：", gatewayError, " ", el("a", { href: "#/network" }, "打开组网"), " ",
        el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: loadGateway }, "重试")]
      : "正在确认网关…");
    const problem = (source, message, reload) => message && el("div", { class: "banner warn" },
      el("div", { class: "banner-body" }, source, "：", message),
      el("button", { class: "btn btn-sm", type: "button", onclick: reload }, "重试"));
    mount(holder,
      problem("本机插件", plugins.error?.message, plugins.load), problem("本机 MCP", localError, loadLocal),
      disabled.length && tab === "all" && !search.value ? el("div", { class: "row wrap" },
        el("span", { class: "muted small" }, `${disabled.length} 个已安装的本机插件尚未启用`),
        el("button", { class: "btn btn-sm", type: "button", onclick: () => plugins.enableAll(disabled) }, "全部启用")) : null,
      groups.length ? groups.map(([purpose, cards]) => el("section", { class: "stack", dataset: { purpose } },
        el("h2", { class: "card-title" }, purpose),
        el("div", { class: "list" }, cards.map((card) => card.length === 1 ? row(card[0])
          : el("div", { class: "connector-service", dataset: { service: card[0].service } },
            el("h3", { class: "card-title" }, card[0].service), card.map(row))))))
        : emptyState({ icon: "plug", title: search.value ? "没有匹配的连接器" : tab === "attention" ? "没有需要处理的连接器"
          : tab === "running" ? "没有运行中的连接器" : "还没有连接器", compact: true }));
  }

  ctx.onLeave(() => { disposed = true; dialog?.close(); });
  plugins.start(route);
  loadLocal();
  loadGateway().then(() => {
    if (!disposed && route.query.get("open") === "add-connector") {
      history.replaceState(null, "", "#/connectors");
      openPicker();
    }
  });
  ctx.every(15000, () => { if (!document.querySelector(".overlay")) loadGateway(); });
}
