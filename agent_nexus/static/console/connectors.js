// Connectors page (docs/ui-spec.md §3.4; design §7, decision D10): third-party MCP servers hosted on the gateway.
import {
  el, mount, icon, iconHTML, fetchJSON, toast, modal, confirmDialog, copy, emptyState, errorState,
  skeletonRows, pill, relTime, leave,
} from "/ui/ui.js";
import { connectorDrawer, connectorTabs, showTools, startLogin } from "/ui/gateway-connectors.js";
import { connectorInfo, catalogGroups } from "/ui/connector-catalog.js";
export { connectorDrawer, guessName } from "/ui/gateway-connectors.js";

const AUTH_LABEL = { none: "无", bearer: "Bearer", headers: "Header", oauth: "OAuth" };
const TRANSPORT_LABEL = { auto: "自动", http: "HTTP", sse: "SSE", stdio: "stdio" };

function head(title, text, actions = []) {
  return el("div", { class: "page-head" }, el("div", { class: "titles" }, el("h1", {}, title), text ? el("p", {}, text) : null),
    actions.length ? el("div", { class: "actions" }, actions) : null);
}

function openMenu(anchor, items) {
  document.querySelector(".menu.floating")?.remove();
  const rect = anchor.getBoundingClientRect();
  const menu = el("div", { class: "menu floating", role: "menu" }, items.filter(Boolean).map((item) => item.separator ? el("div", { class: "menu-sep" }) :
    el("button", { class: `menu-item ${item.danger ? "danger" : ""}`, type: "button", role: "menuitem",
      onclick: () => { leave(menu); item.onClick(); } }, icon(item.icon, { size: 14 }), item.label)));
  document.body.append(menu);
  const width = menu.offsetWidth || 180;
  menu.style.top = `${window.scrollY + rect.bottom + 4}px`;
  menu.style.left = `${Math.max(8, Math.min(window.scrollX + rect.right - width, window.scrollX + document.documentElement.clientWidth - width - 8))}px`;
  const close = (event) => { if (!menu.contains(event.target) && event.target !== anchor) { leave(menu); document.removeEventListener("mousedown", close); } };
  setTimeout(() => document.addEventListener("mousedown", close));
  menu.querySelector("button")?.focus();
}

function transportText(connector) {
  if (connector.transport === "auto") return connector.transport_detected ? `自动 → ${TRANSPORT_LABEL[connector.transport_detected]}` : "自动";
  return TRANSPORT_LABEL[connector.transport] || connector.transport;
}

function initial(connector) {
  const text = (connector.title || connector.name || "?").trim();
  return text.slice(0, 1).toUpperCase();
}

/** The connector's icon (found on its server or uploaded), else its initial. */
function connectorAvatar(connector, size = "") {
  const fallback = () => el("span", { class: `avatar accent ${size}` }, initial(connector));
  if (!connector.icon_url) return fallback();
  const holder = el("span", { class: `avatar icon-avatar ${size}` });
  const img = el("img", { src: connector.icon_url, alt: "", loading: "lazy", decoding: "async" });
  img.addEventListener("error", () => holder.replaceWith(fallback()), { once: true });
  holder.append(img);
  return holder;
}

const ICON_SOURCE = { upload: "手动上传", server: "MCP 服务声明", site: "网站图标" };
const ICON_MAX_KB = 256;

function iconDialog(connector, reload) {
  const preview = el("div", { class: "row", style: { gap: "12px", alignItems: "center" } });
  const fileInput = el("input", { type: "file", accept: "image/png,image/jpeg,image/gif,image/webp,image/svg+xml,image/x-icon,.ico,.svg", hidden: true });
  let current = connector;
  const show = () => mount(preview, connectorAvatar(current, "lg"),
    el("div", { class: "stack", style: { gap: 0 } },
      el("span", { class: "title" }, current.icon_url ? ICON_SOURCE[current.icon_source] || "已设置" : "还没有图标"),
      el("span", { class: "faint xs" }, current.icon_url ? "" : "连接成功后会自动从 MCP 服务或它的网站获取；也可以手动上传。")));
  show();
  fileInput.addEventListener("change", async () => {
    const file = fileInput.files?.[0];
    fileInput.value = "";
    if (!file) return;
    if (file.size > ICON_MAX_KB * 1024) { toast(`图标不能超过 ${ICON_MAX_KB} KB`, { type: "bad" }); return; }
    try {
      const result = await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}/icon`, { method: "PUT", body: file });
      current = result.connector; show(); toast("图标已更新"); reload();
    } catch { /* toasted */ }
  });
  modal({
    title: `${connector.title || connector.name} 的图标`, size: "sm",
    description: `PNG、JPEG、GIF、WebP、ICO 或 SVG，最大 ${ICON_MAX_KB} KB；建议正方形、至少 64×64。`,
    body: el("div", { class: "stack" }, preview, fileInput),
    actions: [
      { label: "完成" },
      { label: "恢复自动获取", variant: "ghost", icon: "refresh-cw", onClick: async () => {
        try {
          const result = await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}/icon`, { method: "DELETE" });
          current = result.connector; show();
          toast(current.icon_url ? `已从${ICON_SOURCE[current.icon_source] || "服务"}获取图标` : "没有找到图标", { type: current.icon_url ? "ok" : "info" });
          reload();
        } catch { /* toasted */ }
        return false;
      } },
      { label: "上传图片", variant: "primary", icon: "upload", onClick: () => { fileInput.click(); return false; } },
    ],
  });
}

// ---------------------------------------------------------------- page

export async function connectorsPage(ctx, route) {
  const { page } = ctx;
  const addButton = el("button", { class: "btn btn-primary", type: "button", onclick: () => connectorDrawer(null, reload) }, icon("plus", { size: 16 }), "添加连接器");
  const holder = el("div", { class: "stack lg" }, skeletonRows(3));
  const search = el("input", { class: "input", type: "search", "aria-label": "搜索连接器",
    placeholder: "搜索名称、用途或接入方式", oninput: render, hidden: true });
  mount(page, head("连接器", "网关 API 连接器使用 MCP（HTTP / SSE）。设备离线时，网关上的服务仍可用。", [addButton]),
    connectorTabs(), search, holder, howBanner());
  const testing = new Set();
  let disposed = false;
  ctx.onLeave(() => { disposed = true; });
  let items = [];

  async function reload() {
    try {
      items = (await fetchJSON("/api/connectors", { quiet: true })).connectors || [];
    } catch (error) {
      search.hidden = true;
      mount(holder, errorState(error, reload));
      return;
    }
    render();
  }

  function render() {
    search.hidden = !items.length;
    if (!items.length) {
      mount(holder, el("section", { class: "card" }, el("div", { class: "card-body" }, emptyState({
        icon: "plug", title: "还没有连接器", text: "粘贴任意 HTTP / SSE MCP 地址，网关会自动识别传输方式和登录方式。",
        action: { label: "添加连接器", icon: "plus", onClick: () => connectorDrawer(null, reload) },
        secondary: { label: "阿里云 / Cloudflare 怎么填", href: "#/connectors?help=1" } }))));
      return;
    }
    const groups = catalogGroups(items.map((item) => connectorInfo(item, "gateway")), search.value);
    mount(holder, groups.length ? groups.map(([purpose, cards]) => el("section", { class: "stack", dataset: { purpose } },
      el("h2", { class: "card-title" }, purpose),
      el("div", { class: "table-wrap" }, el("table", { class: "table stack-sm connectors-table" },
      el("thead", {}, el("tr", {}, ["连接器", "状态", "传输", "鉴权", "运行位置", "工具", ""].map((h, i) => el("th", { class: i === 5 ? "num" : null }, h)))),
      el("tbody", {}, cards.flat().map(({ item }) => row(item)))))))
      : emptyState({ icon: "plug", title: "没有匹配的连接器", compact: true }));
  }

  function row(connector) {
    const busy = testing.has(connector.name);
    const state = busy ? "testing" : connector.state;
    const needsLogin = connector.state === "needs_login";
    const primary = needsLogin
      ? el("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => startLogin(connector.name) }, icon("log-in", { size: 14 }), "登录")
      : el("button", { class: "btn btn-sm", type: "button", disabled: busy || !connector.enabled, onclick: () => runTest(connector) },
        busy ? el("span", { class: "spinner" }) : icon("activity", { size: 14 }), "测试");
    return el("tr", { dataset: { connector: connector.name } },
      el("td", { class: "cell-first" }, el("div", { class: "cell-main" },
        connectorAvatar(connector),
        el("div", { class: "stack", style: { gap: 0, minWidth: 0 } },
          el("span", { class: "title" }, connector.title || connector.name, connector.title ? el("span", { class: "faint xs mono" }, ` hub/${connector.name}`) : null),
          el("span", { class: "sub mono truncate" }, connectorInfo(connector, "gateway").host),
          connector.error && !busy && connector.state === "error" ? el("span", { class: "error-text xs truncate", title: connector.error }, connector.error) : null))),
      el("td", { "data-label": "状态" }, pill(state)),
      el("td", { "data-label": "传输" }, el("span", { class: "tag" }, "API · " + transportText(connector))),
      el("td", { "data-label": "鉴权" }, AUTH_LABEL[connector.auth?.type] || "—",
        connector.auth?.type === "oauth" && connector.oauth?.logged_in ? el("span", { class: "faint xs" }, " · 已登录") : null),
      el("td", { "data-label": "运行位置" }, el("span", { class: "row nowrap", style: { gap: "6px" } }, icon("cloud", { size: 14 }), connector.run_on_display || "网关")),
      el("td", { "data-label": "工具", class: "num" }, connector.tools_count == null ? "—" : String(connector.tools_count)),
      el("td", { class: "actions" }, el("div", { class: "btn-group" }, primary,
        el("button", { class: "btn btn-ghost btn-sm btn-icon", type: "button", "aria-label": "更多操作", html: iconHTML("ellipsis", { size: 16 }),
          onclick: (event) => openMenu(event.currentTarget, [
            { label: "编辑", icon: "pencil", onClick: () => connectorDrawer(connector, reload) },
            { label: "图标", icon: "image", onClick: () => iconDialog(connector, reload) },
            connector.auth?.type === "oauth" && !needsLogin ? { label: "重新登录", icon: "log-in", onClick: () => startLogin(connector.name) } : null,
            connector.auth?.type === "oauth" && connector.oauth?.logged_in ? { label: "退出登录", icon: "log-out", onClick: () => logout(connector) } : null,
            { label: connector.enabled ? "停用" : "启用", icon: "power", onClick: () => toggle(connector) },
            { label: "复制 MCP ID", icon: "copy", onClick: () => copy(connector.mcp_id) },
            { separator: true },
            { label: "删除", icon: "trash", danger: true, onClick: () => remove(connector) },
          ]) }))));
  }

  async function runTest(connector) {
    testing.add(connector.name);
    render();
    let result;
    try {
      result = await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}/test`, { method: "POST", quiet: true });
    } catch (error) {
      result = { ok: false, error: error.message };
    }
    testing.delete(connector.name);
    await reload();
    if (result.ok) showTools(connector, result);
    else if (result.state === "needs_login") toast(result.error || "需要登录", { type: "warn", title: "需要登录", action: { label: "登录", onClick: () => startLogin(connector.name) } });
    else toast(result.error || "测试失败", { type: "bad", title: `${connector.title || connector.name} 连接失败`, timeout: 8000 });
  }

  async function logout(connector) {
    if (!await confirmDialog({ title: `退出 ${connector.title || connector.name} 的登录？`, message: "网关上的令牌会被删除（服务支持时也会撤销）。之后需要重新登录才能调用它的工具。", confirmLabel: "退出登录", danger: true })) return;
    try { await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}/logout`, { method: "POST" }); toast("已退出登录"); } catch { /* toasted */ }
    reload();
  }

  async function toggle(connector) {
    try {
      await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}`, { method: "PUT", body: { enabled: !connector.enabled } });
      toast(connector.enabled ? "已停用：Agent 不再看到它的工具" : "已启用");
    } catch { /* toasted */ }
    reload();
  }

  async function remove(connector) {
    if (!await confirmDialog({ title: `删除 ${connector.title || connector.name}？`, message: "定义、密钥和登录令牌都会从网关删除，Agent 不再能调用 hub/" + connector.name + "。", confirmLabel: "删除", danger: true })) return;
    try { await fetchJSON(`/api/connectors/${encodeURIComponent(connector.name)}`, { method: "DELETE" }); toast("连接器已删除"); } catch { /* toasted */ }
    reload();
  }

  await reload();
  if (disposed) return;
  ctx.every(15000, () => { if (!testing.size && !document.querySelector(".overlay")) reload(); });
  const login = route.query.get("login");
  if (login) {
    const ok = route.query.get("result") === "ok";
    history.replaceState(null, "", "#/connectors");
    toast(ok ? `${login} 登录成功，工具已就绪` : `${login} 登录未完成（${route.query.get("reason") || "未知原因"}）`, { type: ok ? "ok" : "bad", timeout: 6000 });
  }
  if (route.query.get("open") === "add-connector") { history.replaceState(null, "", "#/connectors"); connectorDrawer(null, reload); }
  if (route.query.get("help")) { history.replaceState(null, "", "#/connectors"); helpDialog(); }
}

function howBanner() {
  return el("div", { class: "banner" }, icon("info", { size: 18 }),
    el("div", { class: "banner-body" },
      el("div", { class: "banner-title" }, "Agent 怎么用这些连接器？"),
      el("div", { class: "muted" }, "连接器的工具通过 ", el("code", {}, "toolsearch"), " / ", el("code", {}, "tooluse"), " 出现，MCP ID 为 ",
        el("code", {}, "hub/<名称>"), "。ChatGPT、Claude、Codex 都不需要重新连接；所有设备离线时也能调用。"),
      el("div", { style: { marginTop: "6px" } }, el("a", { href: "#/connectors?help=1" }, "阿里云、Cloudflare 的地址和鉴权怎么填"))));
}

function helpDialog() {
  const item = (title, url, text) => el("div", { class: "step" }, el("div", { class: "step-body" },
    el("span", { class: "step-title" }, title), el("span", { class: "step-desc" }, text), url ? el("pre", { class: "code-block" }, url) : null));
  modal({
    title: "常见服务怎么填", description: "粘贴地址后点“探测”，传输和鉴权会自动选好。",
    body: el("div", { class: "steps" },
      item("Cloudflare（API 全量）", "https://mcp.cloudflare.com/mcp", "传输 HTTP，鉴权 OAuth：保存后点“登录”，在 Cloudflare 页面授权。也可以改用 Bearer，填 Cloudflare API Token。"),
      item("Cloudflare 文档 / 其他产品", "https://docs.mcp.cloudflare.com/mcp", "其他官方服务器：bindings、observability、browser、containers 等，地址形如 https://<产品>.mcp.cloudflare.com/mcp。"),
      item("阿里云 OpenAPI MCP Server", "https://openapi-mcp.cn-hangzhou.aliyuncs.com/accounts/<账号>/custom/<名称>/id/<ID>/mcp",
        "在阿里云 OpenAPI 门户创建 MCP Server 后复制 Streamable HTTP 地址；鉴权 OAuth，登录用阿里云账号授权。"),
      item("只给了 API Key 的服务", null, "鉴权选 Header，例如 Authorization = Bearer <key> 或 X-Api-Key = <key>。值只写不读。")),
    actions: [{ label: "知道了", variant: "primary" }],
  });
}
