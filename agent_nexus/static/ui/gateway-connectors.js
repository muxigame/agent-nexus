// The owner's console and the device client use the same gateway editor. A client request
// stays bound to the gateway session in which the user opened the form, even after reconnecting.
import { el, mount, icon, iconHTML, fetchJSON, toast, modal, drawer } from "/ui/ui.js";

const TRANSPORT_LABEL = { auto: "自动", http: "HTTP", sse: "SSE" };
const NAME_RULE = /^[a-z0-9][a-z0-9-]{0,39}$/;

export function connectorTabs(devices = false) {
  const link = (title, href, selected) => el("a", { class: "tab", href, role: "tab", "aria-selected": String(selected) }, title);
  return el("div", { class: "tabs", role: "tablist", "aria-label": "连接器管理" },
    link("网关服务", "#/connectors", !devices), link("设备与插件库", "#/connectors/devices", devices));
}

export const CLIENT_REGISTRY = "/api/gateway/connectors";

export function gatewayAccess({ gateway_origin, gateway_id }) {
  const url = new URL(gateway_origin);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password || !gateway_id) {
    throw new Error("无法确认网关，请重新连接");
  }
  return {
    origin: url.origin,
    request(path, options) {
      return fetchJSON(CLIENT_REGISTRY + path, { ...options, headers: { "X-ANX-Gateway": gateway_id } });
    },
    login() {
      // OAuth callback requires an authenticated owner session on the gateway itself.
      modal({ title: "在网关控制台登录", size: "sm",
        body: el("div", { class: "stack" },
          el("p", {}, "以网关所有者身份打开连接器，点击对应服务的「登录」完成授权。"),
          el("a", { href: url.origin + "/#/connectors", target: "_blank", rel: "noopener noreferrer" }, "打开 " + url.host)),
        actions: [{ label: "关闭" }] });
    },
  };
}

const consoleAccess = {
  get origin() { return location.origin; },
  request: (path, options) => fetchJSON("/api/connectors" + path, options),
  login: startLogin,
};

/** A connector name guessed from a URL: mcp.cloudflare.com → cloudflare, openapi-mcp.cn-hangzhou.aliyuncs.com → aliyun. */
export function guessName(url) {
  let host;
  try { host = new URL(url).hostname; } catch { return ""; }
  if (/aliyuncs\.com$|aliyun\.com$/.test(host)) return "aliyun";
  const skip = new Set(["mcp", "www", "api", "com", "cn", "net", "org", "io", "dev", "app", "ai", "co", "localhost"]);
  const parts = host.split(".").filter((part) => part && !skip.has(part) && !/^\d+$/.test(part));
  if (!parts.length) return "";
  const last = parts[parts.length - 1];
  const raw = parts.length > 1 ? `${last}-${parts[0]}` : last;
  const name = raw.toLowerCase().replace(/[^a-z0-9-]/g, "-").replace(/-+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40);
  return NAME_RULE.test(name) ? name : "";
}

export async function startLogin(name) {
  try {
    const { authorize_url: url } = await fetchJSON(`/api/connectors/${encodeURIComponent(name)}/login`, { method: "POST" });
    window.location.href = url;
  } catch { /* toasted */ }
}

export function showTools(connector, result) {
  modal({
    title: `${connector.title || connector.name} 连接正常`,
    description: `${result.tools_count} 个工具 · ${TRANSPORT_LABEL[result.transport] || ""} · ${result.latency_ms} ms${result.server?.name ? ` · ${result.server.name}${result.server.version ? " " + result.server.version : ""}` : ""}`,
    body: result.tools?.length ? el("div", { class: "list" }, result.tools.map((tool) => el("div", { class: "list-item" },
      el("span", { class: "avatar sm" }, icon("zap", { size: 14 })),
      el("div", { class: "stack grow", style: { gap: 0, minWidth: 0 } }, el("span", { class: "title mono truncate" }, tool.name),
        tool.description ? el("span", { class: "sub truncate", title: tool.description }, tool.description) : null)))) :
      el("p", { class: "muted" }, "服务没有提供工具（或都被 allow / deny 过滤了）。"),
    actions: [{ label: "关闭", variant: "primary" }],
  });
}

// ---------------------------------------------------------------- add / edit drawer

function segmented(options, value, onChange, label) {
  const group = el("div", { class: "segmented block", role: "group", "aria-label": label });
  for (const [key, text] of options) {
    group.append(el("button", { type: "button", "aria-pressed": String(key === value), dataset: { value: key }, onclick: () => set(key) }, text));
  }
  function set(key) {
    for (const button of group.children) button.setAttribute("aria-pressed", String(button.dataset.value === key));
    onChange(key);
  }
  return { node: group, set };
}

export function connectorDrawer(existing, reload, access = consoleAccess) {
  const client = access !== consoleAccess;
  const editing = Boolean(existing);
  const hidden = client && existing?.url_hidden;
  const lockedUrl = hidden || (client && editing && existing.auth?.type !== "none");
  const secretHint = editing ? "已设置，留空保持不变" : "只写不读，保存后不再显示";
  const state = {
    transport: existing?.transport || "auto",
    auth: existing?.auth?.type || "none",
    clientMode: existing?.auth?.client?.mode || "dynamic",
  };
  const url = el("input", { class: "input mono", id: "c-url", value: existing?.url || "", readOnly: lockedUrl, autocomplete: "off", spellcheck: "false",
    placeholder: hidden ? "地址已隐藏" : "https://mcp.example.com/mcp", inputmode: "url" });
  const probeButton = el("button", { hidden, class: "btn", type: "button", onclick: () => probe() }, icon("search", { size: 14 }), "探测");
  const probeBox = el("div");
  const name = el("input", { class: "input mono", id: "c-name", value: existing?.name || "", maxlength: "40", disabled: editing,
    autocomplete: "off", spellcheck: "false", placeholder: "例如 cloudflare" });
  const callback = el("code");
  const updateCallback = () => { callback.textContent = `${access.origin}/oauth/connectors/callback/${name.value.trim() || "<名称>"}`; };
  updateCallback();
  name.addEventListener("input", updateCallback);
  const nameHint = el("span", { class: "hint" }, `工具显示为 hub/${existing?.name || "<名称>"}`);
  const title = el("input", { class: "input", id: "c-title", value: existing?.title || "", maxlength: "64", placeholder: "例如 Cloudflare" });
  name.addEventListener("input", () => { nameHint.textContent = `工具显示为 hub/${name.value || "<名称>"}`; });
  url.addEventListener("change", () => { if (!editing && !name.value) { name.value = guessName(url.value); name.dispatchEvent(new Event("input")); } });

  const transport = segmented([["auto", "自动"], ["http", "HTTP"], ["sse", "SSE"]], state.transport, (v) => { state.transport = v; }, "传输");

  // auth panes
  const token = el("input", { class: "input mono", id: "c-token", type: "password", autocomplete: "new-password", placeholder: existing?.auth?.type === "bearer" ? secretHint : "API Token" });
  const headerRows = el("div", { class: "stack" });
  const addHeader = (key = "", placeholder = "") => {
    const keyInput = el("input", { class: "input mono", value: key, "aria-label": "Header 名", placeholder: "Authorization", autocomplete: "off", spellcheck: "false" });
    const valueInput = el("input", { class: "input mono", type: "password", "aria-label": "Header 值", placeholder: placeholder || "值", autocomplete: "new-password" });
    const line = el("div", { class: "header-row" }, keyInput, valueInput,
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "删除这个 Header", html: iconHTML("x", { size: 14 }), onclick: () => line.remove() }));
    headerRows.append(line);
  };
  if (existing?.auth?.type === "headers") for (const key of existing.auth.header_names || []) addHeader(key, secretHint);
  else addHeader("Authorization", "Bearer <key>");
  const clientId = el("input", { class: "input mono", id: "c-client", value: existing?.auth?.client?.client_id || "", placeholder: "预先在服务商注册的 Client ID", autocomplete: "off" });
  const clientSecret = el("input", { class: "input mono", id: "c-client-secret", type: "password", autocomplete: "new-password",
    placeholder: existing?.auth?.client?.secret_set ? secretHint : "公共客户端可留空" });
  const scopes = el("input", { class: "input mono", id: "c-scopes", value: (existing?.auth?.scopes || []).join(" "), placeholder: "留空 = 按服务的要求" });
  const staticFields = el("div", { class: "stack" },
    el("div", { class: "form-row" },
      el("div", { class: "field" }, el("label", { for: "c-client" }, "Client ID"), clientId),
      el("div", { class: "field" }, el("label", { for: "c-client-secret" }, "Client Secret ", el("span", { class: "optional" }, "可选")), clientSecret)),
    el("span", { class: "hint" }, "在服务商的应用设置里登记回调地址：", callback));
  const clientSeg = segmented([["dynamic", "自动注册（推荐）"], ["static", "预注册的 Client ID"]], state.clientMode, (v) => {
    state.clientMode = v;
    staticFields.hidden = v !== "static";
  }, "OAuth 客户端");
  staticFields.hidden = state.clientMode !== "static";
  const panes = {
    none: el("div", { class: "hint" }, "服务不需要认证（或只在内网可用）。"),
    bearer: el("div", { class: "field" }, el("label", { for: "c-token" }, "Token"), token, el("span", { class: "hint" }, client ? "以 Authorization: Bearer <token> 发送。令牌保存在网关。" : "以 Authorization: Bearer <token> 发送。可写 {env:变量名} 引用网关的环境变量。")),
    headers: el("div", { class: "stack" }, headerRows,
      el("button", { class: "btn btn-ghost btn-sm", type: "button", style: { alignSelf: "flex-start" }, onclick: () => addHeader() }, icon("plus", { size: 14 }), "添加 Header"),
      el("span", { class: "hint" }, `Header 值只写不读${editing ? "；留空的值保持不变" : ""}。`)),
    oauth: el("div", { class: "stack" },
      el("span", { class: "hint" }, client ? "保存后在网关控制台登录，令牌由网关管理。" : "保存后会跳到服务商的登录页；在网关域名上完成授权，令牌保存在网关，不会下发到设备，到期自动刷新。"),
      clientSeg.node, staticFields,
      el("div", { class: "field" }, el("label", { for: "c-scopes" }, "Scope ", el("span", { class: "optional" }, "可选，空格分隔")), scopes)),
  };
  const paneBox = el("div", { style: { marginTop: "8px" } });
  const showPane = (key) => { state.auth = key; mount(paneBox, panes[key]); };
  const authSeg = segmented([["none", "无"], ["bearer", "Bearer"], ["headers", "Header"], ["oauth", "OAuth"]], state.auth, showPane, "鉴权");
  showPane(state.auth);

  const expose = el("select", { class: "select", id: "c-expose" },
    el("option", { value: "search", selected: (existing?.expose || "search") === "search" }, "仅搜索（toolsearch / tooluse）"),
    el("option", { value: "direct", selected: existing?.expose === "direct" }, "直接列出（即将推出，现按仅搜索处理）"));
  const timeout = el("input", { class: "input", id: "c-timeout", type: "number", min: "5", max: "600", value: String(existing?.timeout_s || 120) });
  const allow = el("input", { class: "input mono", id: "c-allow", value: (existing?.tools?.allow || []).join(", "), placeholder: "留空 = 全部" });
  const deny = el("input", { class: "input mono", id: "c-deny", value: (existing?.tools?.deny || []).join(", "), placeholder: "例如 delete_zone" });
  const list = (input) => input.value.split(/[,\s]+/).map((item) => item.trim()).filter(Boolean);

  const runOn = client
    ? el("span", { class: "row wrap" }, icon("cloud", { size: 16 }), "网关 · " + access.origin)
    : el("div", { class: "choices" },
    el("label", { class: "choice" }, el("input", { type: "radio", name: "run_on", value: "gateway", checked: true }), icon("cloud", { size: 18 }),
      el("span", { class: "stack", style: { gap: 0 } }, el("span", { class: "choice-title" }, "网关（推荐）"), el("span", { class: "choice-sub" }, "7×24 可用，不依赖设备"))),
    el("label", { class: "choice disabled", title: "即将推出" }, el("input", { type: "radio", name: "run_on", value: "device", disabled: true }), icon("monitor", { size: 18 }),
      el("span", { class: "stack", style: { gap: 0 } }, el("span", { class: "choice-title" }, "固定到设备 ", el("span", { class: "tag" }, "即将推出")),
        el("span", { class: "choice-sub" }, "stdio、内网或限制 IP 的服务"))));

  function body() {
    const auth = { type: state.auth };
    if (state.auth === "bearer") auth.token = token.value.trim() || undefined;
    if (state.auth === "headers") {
      auth.headers = Object.create(null);
      for (const line of headerRows.children) {
        const [key, value] = line.querySelectorAll("input");
        if (key.value.trim()) auth.headers[key.value.trim()] = value.value.trim() || null;
      }
    }
    if (state.auth === "oauth") {
      auth.scopes = scopes.value.split(/\s+/).filter(Boolean);
      auth.client = state.clientMode === "static"
        ? { mode: "static", client_id: clientId.value.trim(), client_secret: clientSecret.value.trim() || undefined }
        : { mode: "dynamic" };
    }
    const data = { url: url.value.trim(), title: title.value.trim() || null, transport: state.transport, run_on: "gateway",
      auth, expose: expose.value, timeout_s: Number(timeout.value) || 120, tools: { allow: list(allow), deny: list(deny) } };
    if (!editing) data.name = name.value.trim();
    if (lockedUrl) delete data.url;
    // An unchanged auth section in edit mode keeps every stored secret.
    if (editing && state.auth === existing.auth?.type && state.auth !== "oauth" && state.auth !== "headers" && !auth.token) delete data.auth;
    return data;
  }

  function validAddress() {
    if (hidden) return true;
    if (!url.value.trim()) { toast("请填写 MCP 地址", { type: "bad" }); url.focus(); return false; }
    if (client) {
      try {
        const endpoint = new URL(url.value.trim());
        if (!["http:", "https:"].includes(endpoint.protocol) || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) throw new Error();
      } catch {
        toast("请填写不含凭据、查询参数或片段的 HTTP / SSE 地址，令牌请填在鉴权栏。", { type: "bad" });
        url.focus(); return false;
      }
    }
    return true;
  }

  async function probe() {
    if (hidden || !validAddress()) return null;
    mount(probeBox, el("div", { class: "banner info" }, el("span", { class: "spinner" }), el("div", { class: "banner-body" }, el("div", { class: "banner-title" }, "正在探测…"))));
    let result;
    try {
      const request = { url: url.value.trim(), transport: state.transport };
      if (state.auth === "bearer" && token.value.trim()) request.auth = { type: "bearer", token: token.value.trim() };
      if (state.auth === "headers") request.auth = body().auth;
      result = await access.request("/probe", { method: "POST", body: request, quiet: true });
    } catch (error) {
      mount(probeBox, banner("bad", "探测失败", error.message));
      return null;
    }
    if (!editing && !name.value) { name.value = guessName(url.value); name.dispatchEvent(new Event("input")); }
    if (!title.value && result.server?.name) title.placeholder = result.server.name;
    if (result.error && !result.needs_oauth && result.auth_hint !== "bearer") {
      mount(probeBox, banner("bad", "探测失败", result.error));
      return result;
    }
    if (result.transport && state.transport === "auto") { /* keep 自动; the detected value shows after saving */ }
    if (result.needs_oauth) authSeg.set("oauth");
    else if (result.auth_hint === "bearer" && state.auth === "none") authSeg.set("bearer");
    const parts = [result.transport ? `服务使用 ${TRANSPORT_LABEL[result.transport]} 传输` : "服务需要认证",
      result.needs_oauth ? "需要 OAuth 登录（已为你选好）" : result.auth_hint === "bearer" ? "需要 Token 或 Header（已切到 Bearer，也可以选 Header）" : "不需要登录",
      result.tools_count != null ? `发现 ${result.tools_count} 个工具` : null].filter(Boolean);
    mount(probeBox, banner(result.error ? "warn" : "ok", result.error ? "探测完成，有提示" : "探测成功", parts.join("，") + "。" + (result.error ? ` ${result.error}` : "")));
    return result;
  }

  const panel = drawer({
    title: editing ? `编辑 ${existing.title || existing.name}` : "添加连接器",
    description: `API · 网关 ${access.origin}。${editing ? "编辑会影响所有使用 hub/" + existing.name + " 的设备。" : "保存后所有接入该网关的客户端都可使用。"}`,
    body: el("form", { class: "form", onsubmit: (event) => event.preventDefault() },
      el("div", { class: "field" }, el("label", { for: "c-url" }, "MCP 地址"),
        el("div", { class: "input-group" }, url, probeButton),
        el("span", { class: "hint" }, lockedUrl ? "保留原地址。如需更改，请前往网关控制台。"
          : "仅支持 MCP 的 Streamable HTTP 或 SSE 地址，不是通用 REST 接口。")),
      probeBox,
      el("div", { class: "form-row" },
        el("div", { class: "field" }, el("label", { for: "c-name" }, "名称"), name, nameHint),
        el("div", { class: "field" }, el("label", { for: "c-title" }, "显示名 ", el("span", { class: "optional" }, "可选")), title)),
      el("div", { class: "field" }, el("span", { class: "field-label" }, "运行位置"), runOn),
      el("div", { class: "field" }, el("span", { class: "field-label" }, "传输"), transport.node,
        el("span", { class: "hint" }, "自动：先试 Streamable HTTP，不支持时退回 SSE。")),
      el("div", { class: "field" }, el("span", { class: "field-label" }, "鉴权"), authSeg.node, paneBox),
      el("details", { class: "advanced" }, el("summary", {}, "高级选项"),
        el("div", { class: "form", style: { marginTop: "12px" } },
          el("div", { class: "form-row" },
            el("div", { class: "field" }, el("label", { for: "c-expose" }, "工具暴露方式"), expose),
            el("div", { class: "field" }, el("label", { for: "c-timeout" }, "超时（秒）"), timeout)),
          el("div", { class: "form-row" },
            el("div", { class: "field" }, el("label", { for: "c-allow" }, "只允许这些工具 ", el("span", { class: "optional" }, "逗号分隔")), allow),
            el("div", { class: "field" }, el("label", { for: "c-deny" }, "屏蔽这些工具 ", el("span", { class: "optional" }, "逗号分隔")), deny))))),
    footLeft: hidden ? null : el("button", { class: "btn btn-ghost", type: "button", onclick: () => probe() }, icon("activity", { size: 16 }), "测试连接"),
    actions: [{ label: "取消" }, { label: editing ? "保存" : "保存并连接", variant: "primary", onClick: save }],
  });
  if (!editing) requestAnimationFrame(() => url.focus());

  async function save() {
    const data = body();
    if (!validAddress()) return false;
    if (!editing && !NAME_RULE.test(data.name || "")) { toast("名称只能使用小写字母、数字和连字符", { type: "bad" }); name.focus(); return false; }
    let saved;
    try {
      saved = editing
        ? await access.request(`/${encodeURIComponent(existing.name)}`, { method: "PUT", body: data })
        : await access.request("", { method: "POST", body: data });
    } catch { return false; }
    const connector = saved.connector;
    reload?.();
    if (connector.auth?.type === "oauth" && !connector.oauth?.logged_in) {
      toast(client ? "已保存到网关，请在网关控制台登录" : "已保存，正在打开登录页…", { type: "info" });
      access.login(connector.name);
      return true;
    }
    toast(editing ? "已保存到网关" : "已添加到网关，正在连接…");
    setTimeout(() => reload?.(), 1500);
    return true;
  }
  return panel;
}

function banner(tone, title, text) {
  const glyph = { ok: "circle-check", bad: "circle-alert", warn: "triangle-alert", info: "info" }[tone];
  return el("div", { class: `banner ${tone}` }, icon(glyph, { size: 18 }),
    el("div", { class: "banner-body" }, el("div", { class: "banner-title" }, title), text ? el("div", { class: "muted" }, text) : null));
}
