// Agent 配置 → 账号池与反代 (Codex / Claude Code / Gemini 多账号 2FA 自动登录 + Oxylabs 负载均衡 + 统一反代)
import { el, icon, mount, toast, modal, confirmDialog, copy, emptyState, skeletonRows } from "./ui.js";
import { callOp, normalizeAgents, agentStatus, watchInstall, kindMark, kindLabel } from "./agent-admin.js";

const PROVIDER_META = {
  codex: { label: "Codex (OpenAI)", short: "Codex", kind: "codex" },
  claude: { label: "Claude Code", short: "Claude", kind: "claude" },
  gemini: { label: "Gemini CLI", short: "Gemini", kind: "gemini" },
};
const CLI_KINDS = ["codex", "claude", "gemini"];

function pill(text, tone = "neutral") {
  const colors = {
    ok: { bg: "var(--ok-bg, rgba(22,163,74,.14))", fg: "var(--ok, #16a34a)" },
    warn: { bg: "var(--warn-bg, rgba(217,119,6,.15))", fg: "var(--warn, #d97706)" },
    info: { bg: "var(--accent-soft, rgba(59,130,246,.14))", fg: "var(--accent, #2563eb)" },
    danger: { bg: "var(--danger-bg, rgba(220,38,38,.14))", fg: "var(--danger, #dc2626)" },
    neutral: { bg: "var(--surface-2, rgba(128,128,128,.12))", fg: "var(--muted)" },
  }[tone] || { bg: "var(--surface-2, rgba(128,128,128,.12))", fg: "var(--muted)" };
  return el("span", {
    class: "badge",
    style: {
      background: colors.bg,
      color: colors.fg,
      fontSize: "12px",
      padding: "2px 8px",
      borderRadius: "999px",
      fontWeight: "500",
      whiteSpace: "nowrap",
    },
  }, text);
}

function sectionHeader(title, subtitle, ...actions) {
  return el("div", {
    class: "row",
    style: { justifyContent: "space-between", alignItems: "center", gap: "12px", marginBottom: "12px", flexWrap: "wrap" },
  },
    el("div", {},
      el("h3", { style: { margin: "0", fontSize: "15px", fontWeight: "600" } }, title),
      subtitle ? el("p", { class: "muted xs", style: { margin: "4px 0 0" } }, subtitle) : null),
    actions.length ? el("div", { class: "row", style: { gap: "8px", flexWrap: "wrap" } }, ...actions) : null);
}

function panelBox(...children) {
  return el("div", {
    style: {
      border: "1px solid var(--line)",
      borderRadius: "10px",
      padding: "14px 16px",
      background: "var(--surface)",
    },
  }, ...children);
}

export function mountProxyAdmin(container, api, { device = null } = {}) {
  let alive = true;
  let state = null;
  let cliAgents = [];
  let filterProvider = "all";
  let lastToken = "";
  const watchers = new Map();

  const root = el("div", { class: "stack", style: { gap: "16px" } });
  const cliBox = el("div");
  const serverBox = el("div");
  const oxylabsBox = el("div");
  const accountsBox = el("div");
  mount(container, root);
  mount(root, cliBox, serverBox, oxylabsBox, accountsBox);
  mount(accountsBox, skeletonRows(3));

  function stopWatchers() {
    for (const w of watchers.values()) w.stop();
    watchers.clear();
  }

  async function loadCli() {
    try {
      const info = await callOp(api, "agent_info", {}, device);
      if (!alive) return;
      cliAgents = normalizeAgents(info).filter((a) => CLI_KINDS.includes(a.kind));
      for (const a of cliAgents) {
        if (a.install && ["queued", "running", "starting"].includes(a.install.state) && a.install.job_id && !watchers.has(a.kind)) {
          watchCliJob(a.kind, a.install.job_id);
        }
      }
      renderCli();
    } catch (err) {
      if (!alive) return;
      mount(cliBox, panelBox(sectionHeader("CLI 安装与就绪", `检测失败：${err.message}`)));
    }
  }

  function watchCliJob(kind, jobId) {
    watchers.get(kind)?.stop();
    const w = watchInstall(api, device, jobId, (update) => {
      if (!alive) return;
      const item = cliAgents.find((a) => a.kind === kind);
      if (item) {
        item.install = { job_id: jobId, state: update.state, progress: update.progress, error: update.error };
      }
      renderCli();
      if (!["queued", "running", "starting"].includes(update.state)) {
        watchers.delete(kind);
        if (update.state === "done") toast(`${kindLabel(kind)} 安装完成`, "ok");
        else if (update.error) toast(`${kindLabel(kind)} 安装失败：${update.error}`, "error");
        loadCli();
      }
    });
    watchers.set(kind, w);
  }

  async function installCli(kind, update = false) {
    try {
      const res = await callOp(api, "agent_install", { kind, update }, device);
      if (res?.job_id) {
        toast(`开始${update ? "更新" : "安装"} ${kindLabel(kind)}…`, "info");
        watchCliJob(kind, res.job_id);
      } else {
        await loadCli();
      }
    } catch (err) {
      toast(`${kindLabel(kind)} 安装启动失败：${err.message}`, "error");
    }
  }

  function renderCli() {
    const cards = CLI_KINDS.map((kind) => {
      const info = cliAgents.find((a) => a.kind === kind) || { kind, label: PROVIDER_META[kind].label, installed: false };
      const st = agentStatus(info);
      const installing = st.state === "installing";
      return el("div", {
        style: {
          flex: "1 1 210px",
          border: "1px solid var(--line)",
          borderRadius: "8px",
          padding: "10px 12px",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "10px",
          background: "var(--bg)",
        },
      },
        el("div", { class: "row", style: { gap: "10px", alignItems: "center", minWidth: "0" } },
          kindMark(kind, { size: "sm" }),
          el("div", { style: { minWidth: "0" } },
            el("div", { style: { fontWeight: "600", fontSize: "13px" } }, kindLabel(kind, info)),
            el("div", { style: { marginTop: "3px" } }, pill(st.label, st.tone)))),
        el("button", {
          class: info.installed ? "btn sm" : "btn primary sm",
          type: "button",
          disabled: installing,
          onclick: () => installCli(kind, !!info.installed),
        }, installing ? `${st.progress}%` : (info.installed ? "更新" : "一键安装")));
    });
    mount(cliBox, panelBox(
      sectionHeader(
        "CLI 安装与就绪",
        "与「对话 / CLI」页共用同一套本机安装与探测能力，支持 Codex、Claude Code、Gemini CLI。",
        el("button", { class: "btn sm", type: "button", onclick: loadCli }, icon("refresh-cw", { size: 14 }), "重新检测"),
      ),
      el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap" } }, ...cards),
    ));
  }

  async function loadStatus() {
    try {
      const data = await callOp(api, "model_proxy_status", {}, device);
      if (!alive) return;
      state = data;
      renderServer();
      renderOxylabs();
      renderAccounts();
    } catch (err) {
      if (!alive) return;
      mount(accountsBox, panelBox(sectionHeader("多账号池", `加载失败：${err.message}`)));
    }
  }

  function renderServer() {
    const srv = state?.server || { running: false, port: 8410, failover: true };
    const portInput = el("input", {
      class: "input",
      type: "number",
      min: "1",
      max: "65535",
      value: String(srv.port || 8410),
      style: { width: "96px" },
    });
    const failoverCheck = el("input", { type: "checkbox", checked: srv.failover !== false });

    const customTokenIn = el("input", {
      class: "input",
      type: "text",
      placeholder: "自定义 Token（留空自动生成）",
      style: { width: "210px" },
    });

    const toggleBtn = el("button", {
      class: srv.running ? "btn danger sm" : "btn primary sm",
      type: "button",
      onclick: async () => {
        toggleBtn.disabled = true;
        try {
          const op = srv.running ? "model_proxy_server_stop" : "model_proxy_server_start";
          const params = srv.running ? {} : {
            port: Number(portInput.value) || 8410,
            failover: failoverCheck.checked,
            token: customTokenIn.value.trim() || undefined,
          };
          const res = await callOp(api, op, params, device);
          state = res;
          if (res.token) lastToken = res.token;
          toast(srv.running ? "合并反代节点已停止" : "合并反代节点已启动，并已自动同步到「模型与 API」与「对话」", "ok");
          renderServer();
        } catch (err) {
          toast(err.message, "error");
        } finally {
          toggleBtn.disabled = false;
        }
      },
    }, srv.running ? "停止反代" : "启动合并反代");

    const tokenBtn = el("button", {
      class: "btn sm",
      type: "button",
      onclick: async () => {
        try {
          const res = await callOp(api, "model_proxy_token_rotate", { token: customTokenIn.value.trim() || undefined }, device);
          lastToken = res.token || "";
          state = res;
          customTokenIn.value = "";
          if (lastToken) copy(lastToken, "已生成并复制 Bearer Token，并已同步至模型与 API");
          renderServer();
        } catch (err) {
          toast(err.message, "error");
        }
      },
    }, icon("key", { size: 14 }), "生成");

    const endpointRows = srv.running ? [
      ["OpenAI / Codex", srv.base_url],
      ["Anthropic / Claude", srv.anthropic_url],
      ["Gemini", srv.gemini_url],
    ].map(([label, url]) => el("div", {
      class: "row",
      style: { justifyContent: "space-between", alignItems: "center", gap: "8px", padding: "6px 10px", background: "var(--bg)", borderRadius: "6px", border: "1px solid var(--line)" },
    },
      el("span", { class: "muted xs", style: { minWidth: "120px" } }, label),
      el("code", { class: "mono xs", style: { flex: "1", overflow: "hidden", textOverflow: "ellipsis" } }, url),
      el("button", { class: "btn sm", type: "button", onclick: () => copy(url, `已复制 ${label} 地址`) }, "复制"))) : [];

    mount(serverBox, panelBox(
      sectionHeader(
        "合并反向代理 API 节点",
        "统一暴露 OpenAI (/v1/chat/completions, /v1/responses)、Anthropic (/v1/messages) 与 Gemini (/v1beta) 协议，启动后自动同步到「模型与 API」与「对话」。",
        pill(srv.running ? `运行中 :${srv.port}` : "未启动", srv.running ? "ok" : "neutral"),
        customTokenIn,
        tokenBtn,
        toggleBtn,
      ),
      el("div", { class: "row", style: { gap: "14px", alignItems: "center", flexWrap: "wrap", marginBottom: endpointRows.length || lastToken ? "10px" : "0" } },
        el("label", { class: "row", style: { gap: "6px", alignItems: "center" } }, el("span", { class: "muted xs" }, "监听端口"), portInput),
        el("label", { class: "row", style: { gap: "6px", alignItems: "center", cursor: "pointer" } }, failoverCheck, el("span", { class: "xs" }, "429 / 5xx 自动故障转移"))),
      lastToken ? el("div", {
        class: "row",
        style: { justifyContent: "space-between", alignItems: "center", gap: "8px", padding: "8px 10px", marginBottom: "8px", background: "var(--accent-soft, rgba(59,130,246,.1))", borderRadius: "6px" },
      },
        el("span", { class: "xs", style: { fontWeight: "600" } }, "当前 Bearer Token（仅展示本次）"),
        el("code", { class: "mono xs" }, lastToken),
        el("button", { class: "btn sm", type: "button", onclick: () => copy(lastToken, "已复制 Token") }, "复制")) : null,
      endpointRows.length ? el("div", { class: "stack", style: { gap: "6px" } }, ...endpointRows) : null,
      srv.error ? el("p", { class: "xs", style: { color: "var(--danger)", margin: "8px 0 0" } }, `启动失败：${srv.error}`) : null,
    ));
  }

  function renderOxylabs() {
    const oxy = state?.oxylabs || { mode: "direct", host: "pr.oxylabs.io", port: 7777, country: "", session_minutes: 30, local_ips: "" };
    const publicIps = Array.isArray(state?.local_public_ips) ? state.local_public_ips : [];
    const showLocalIpPool = publicIps.length > 0 || oxy.mode === "local_ip_pool";
    const modeSel = el("select", { class: "select", style: { minWidth: "240px" } },
      el("option", { value: "direct", selected: oxy.mode === "direct" }, "直连（不经代理池）"),
      showLocalIpPool ? el("option", { value: "local_ip_pool", selected: oxy.mode === "local_ip_pool" }, `本机多公网 IP 端口负载均衡（检测到 ${publicIps.length} 个公网 IP）`) : null,
      el("option", { value: "residential_sticky", selected: oxy.mode === "residential_sticky" }, "Oxylabs 住宅粘性会话（每账号独立 IP）"),
      el("option", { value: "dedicated_isp", selected: oxy.mode === "dedicated_isp" }, "Oxylabs 独享 ISP（端口段负载均衡）"));
    const localIpsIn = el("input", {
      class: "input mono",
      placeholder: publicIps.join(", ") || "公网 IP 列表（逗号分隔）",
      value: oxy.local_ips || publicIps.join(", "),
      style: { minWidth: "320px" },
    });
    const hostIn = el("input", { class: "input", placeholder: "pr.oxylabs.io / disp.oxylabs.io", value: oxy.host || "" });
    const portIn = el("input", { class: "input", type: "number", placeholder: "7777", value: oxy.port ? String(oxy.port) : "", style: { width: "90px" } });
    const portStartIn = el("input", { class: "input", type: "number", placeholder: "8001", value: oxy.port_start ? String(oxy.port_start) : "", style: { width: "90px" } });
    const portEndIn = el("input", { class: "input", type: "number", placeholder: "8010", value: oxy.port_end ? String(oxy.port_end) : "", style: { width: "90px" } });
    const countryIn = el("input", { class: "input", placeholder: "us", value: oxy.country || "", style: { width: "72px" } });
    const sessIn = el("input", { class: "input", type: "number", value: String(oxy.session_minutes || 30), style: { width: "76px" } });
    const userIn = el("input", { class: "input", placeholder: oxy.has_credentials ? "已配置（留空保持不变）" : "Oxylabs 用户名" });
    const passIn = el("input", { class: "input", type: "password", placeholder: oxy.has_credentials ? "已配置（留空保持不变）" : "Oxylabs 密码" });

    const detailGrid = el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap", alignItems: "flex-end", marginTop: "10px" } });
    function syncModeFields() {
      const m = modeSel.value;
      if (m === "direct") {
        mount(detailGrid);
        return;
      }
      if (m === "local_ip_pool") {
        mount(detailGrid,
          el("label", { class: "stack", style: { gap: "4px", flex: "1" } },
            el("span", { class: "muted xs" }, "参与负载均衡的本机公网 IP（按账号轮询绑定出口 IP）"),
            localIpsIn));
        return;
      }
      if (!hostIn.value) hostIn.value = m === "residential_sticky" ? "pr.oxylabs.io" : "disp.oxylabs.io";
      if (!portIn.value) portIn.value = m === "residential_sticky" ? "7777" : "8000";
      const fields = [
        el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "主机"), hostIn),
        m === "dedicated_isp"
          ? el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "起始端口"), portStartIn)
          : el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "端口"), portIn),
        m === "dedicated_isp"
          ? el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "结束端口"), portEndIn)
          : el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "国家代码"), countryIn),
        m === "residential_sticky"
          ? el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "粘性分钟"), sessIn)
          : null,
        el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "用户名"), userIn),
        el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "密码"), passIn),
      ];
      mount(detailGrid, ...fields);
    }
    modeSel.onchange = syncModeFields;
    syncModeFields();

    const saveBtn = el("button", {
      class: "btn primary sm",
      type: "button",
      onclick: async () => {
        saveBtn.disabled = true;
        try {
          state = await callOp(api, "model_proxy_oxylabs_save", {
            mode: modeSel.value,
            host: hostIn.value.trim(),
            port: Number(portIn.value) || undefined,
            port_start: portStartIn.value.trim() ? Number(portStartIn.value) : undefined,
            port_end: portEndIn.value.trim() ? Number(portEndIn.value) : undefined,
            country: countryIn.value.trim(),
            session_minutes: Number(sessIn.value) || 30,
            local_ips: localIpsIn.value.trim(),
            username: userIn.value.trim(),
            password: passIn.value,
          }, device);
          toast("Oxylabs 上游代理池已保存", "ok");
          renderOxylabs();
          renderAccounts();
        } catch (err) {
          toast(err.message, "error");
        } finally {
          saveBtn.disabled = false;
        }
      },
    }, "保存代理池");

    const clearBtn = oxy.configured ? el("button", {
      class: "btn sm",
      type: "button",
      onclick: async () => {
        state = await callOp(api, "model_proxy_oxylabs_clear", {}, device);
        toast("已清除全局 Oxylabs 代理池", "ok");
        renderOxylabs();
        renderAccounts();
      },
    }, "清除") : null;

    mount(oxylabsBox, panelBox(
      sectionHeader(
        "Oxylabs 上游负载均衡池",
        "为每个账号自动分配独立粘性 IP 或独享 ISP 端口，登录与反代请求统一走各自出口。",
        pill(oxy.configured ? `${oxy.mode} · 已启用` : "直连", oxy.configured ? "ok" : "neutral"),
        clearBtn,
        saveBtn,
      ),
      el("div", { class: "row", style: { gap: "10px", alignItems: "center", flexWrap: "nowrap" } },
        el("span", { class: "muted xs", style: { whiteSpace: "nowrap" } }, "代理模式"),
        modeSel),
      detailGrid,
    ));
  }

  function openAccountModal(existing = null) {
    const provSel = el("select", { class: "select" },
      ...CLI_KINDS.map((k) => el("option", { value: k, selected: (existing?.provider || "codex") === k }, PROVIDER_META[k].label)));
    const authSel = el("select", { class: "select" },
      el("option", { value: "oauth", selected: (existing?.auth_mode || "oauth") === "oauth" }, "邮箱密码 + 2FA 自动登录"),
      el("option", { value: "api_key", selected: existing?.auth_mode === "api_key" }, "API Key"));
    const nameIn = el("input", { class: "input", placeholder: "例如 codex-1（小写字母数字_-）", value: existing?.name || "", disabled: !!existing });
    const emailIn = el("input", { class: "input", type: "email", placeholder: "user@example.com", value: existing?.email || "" });
    const passIn = el("input", { class: "input", type: "password", placeholder: existing?.has_password ? "已保存（留空保持不变）" : "登录密码" });
    const totpIn = el("input", { class: "input", placeholder: existing?.has_2fa ? "已保存（留空保持不变）" : "Base32 密钥或 otpauth:// 链接（可选）" });
    const mailUrlIn = el("input", { class: "input", type: "url", placeholder: "http://.../getcode?id=...（邮箱验证码接码地址，可选）", value: existing?.mail_code_url || "" });
    const keyIn = el("input", { class: "input", type: "password", placeholder: "sk-... / sk-ant-... / AIza..." });
    const oxyPortIn = el("input", { class: "input", type: "number", placeholder: "留空使用全局 Oxylabs 池" });
    const autoLoginCheck = el("input", { type: "checkbox", checked: !existing });

    const oauthWrap = el("div", { class: "stack", style: { gap: "10px" } },
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "登录邮箱"), emailIn),
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "登录密码"), passIn),
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "2FA TOTP Key"), totpIn),
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "邮箱接码地址（Check your inbox 自动接码）"), mailUrlIn),
      el("label", { class: "row", style: { gap: "6px", alignItems: "center", cursor: "pointer" } }, autoLoginCheck, el("span", { class: "xs" }, "保存后立即执行内部自动登录")));
    const keyWrap = el("div", { class: "stack", style: { gap: "10px" } },
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "API Key"), keyIn));

    function syncAuth() {
      const isKey = authSel.value === "api_key";
      oauthWrap.hidden = isKey;
      keyWrap.hidden = !isKey;
    }
    authSel.onchange = syncAuth;
    syncAuth();

    const body = el("div", { class: "stack", style: { gap: "10px" } },
      el("div", { class: "row", style: { gap: "10px" } },
        el("label", { class: "stack", style: { gap: "4px", flex: "1" } }, el("span", { class: "muted xs" }, "平台"), provSel),
        el("label", { class: "stack", style: { gap: "4px", flex: "1" } }, el("span", { class: "muted xs" }, "认证方式"), authSel)),
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "账号标识名"), nameIn),
      oauthWrap,
      keyWrap,
      el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "单账号 Oxylabs 端口（可选）"), oxyPortIn));

    const dlg = modal({
      title: existing ? `编辑账号 ${existing.name}` : "添加账号",
      body,
      actions: [
        { label: "取消" },
        {
          label: "保存",
          primary: true,
          async onClick() {
            const name = nameIn.value.trim().toLowerCase() || (emailIn.value.trim().split("@")[0] || "").replace(/[^a-z0-9_-]+/g, "-").toLowerCase();
            const isKey = authSel.value === "api_key";
            try {
              state = await callOp(api, "model_proxy_account_save", {
                name,
                provider: provSel.value,
                auth_mode: authSel.value,
                email: emailIn.value.trim(),
                password: passIn.value,
                totp_secret: totpIn.value.trim(),
                mail_code_url: mailUrlIn.value.trim(),
                api_key: keyIn.value.trim(),
                oxylabs_port: oxyPortIn.value.trim() ? Number(oxyPortIn.value) : undefined,
                keep_secrets: !!existing,
              }, device);
              dlg.close();
              toast(`已保存账号 ${name}`, "ok");
              renderAccounts();
              if (!isKey && autoLoginCheck.checked) {
                triggerLogin(name);
              }
            } catch (err) {
              toast(err.message, "error");
            }
          },
        },
      ],
    });
  }

  function openImportModal() {
    const provSel = el("select", { class: "select" },
      ...CLI_KINDS.map((k) => el("option", { value: k }, PROVIDER_META[k].label)));
    const area = el("textarea", {
      class: "input mono",
      rows: "8",
      placeholder: "每行一个账号：\nuser1@example.com----password123----JBSWY3DPEHPK3PXP----http://host/getcode?id=user1@example.com\nuser2@example.com:password456:BASE32SECRET:8002\n\n或粘贴 JSON / CSV",
      style: { width: "100%", fontSize: "12px" },
    });
    const dlg = modal({
      title: "批量导入多账号",
      body: el("div", { class: "stack", style: { gap: "10px" } },
        el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "默认平台"), provSel),
        el("label", { class: "stack", style: { gap: "4px" } }, el("span", { class: "muted xs" }, "账号列表（邮箱:密码:2FA_Key[:Oxylabs端口]）"), area)),
      actions: [
        { label: "取消" },
        {
          label: "批量导入",
          primary: true,
          async onClick() {
            try {
              const res = await callOp(api, "model_proxy_account_import", {
                provider: provSel.value,
                text: area.value,
              }, device);
              state = res;
              dlg.close();
              toast(`已导入 ${(res.imported || []).length} 个账号`, "ok");
              renderAccounts();
            } catch (err) {
              toast(err.message, "error");
            }
          },
        },
      ],
    });
  }

  async function triggerLogin(name = "") {
    toast(name ? `正在为 ${name} 执行内部 2FA 自动登录…` : "正在为所有未登录账号执行内部自动登录…", "info");
    try {
      state = await callOp(api, "model_proxy_account_login", name ? { name } : {}, device);
      toast(name ? `${name} 登录完成` : "批量自动登录完成", "ok");
      renderAccounts();
    } catch (err) {
      toast(`自动登录失败：${err.message}`, "error");
      loadStatus();
    }
  }

  function renderAccounts() {
    const all = state?.accounts || [];
    const list = filterProvider === "all" ? all : all.filter((a) => (a.provider || "codex") === filterProvider);

    const filterBtns = [["all", `全部 (${all.length})`], ...CLI_KINDS.map((k) => [k, `${PROVIDER_META[k].short} (${all.filter((a) => (a.provider || "codex") === k).length})`])].map(
      ([id, label]) => el("button", {
        class: filterProvider === id ? "btn primary sm" : "btn sm",
        type: "button",
        onclick: () => { filterProvider = id; renderAccounts(); },
      }, label),
    );

    const rows = list.length ? list.map((acc) => {
      const prov = acc.provider || "codex";
      const q5 = acc.quota_primary_used != null ? `5h 剩余 ${Math.max(0, Math.round(100 - acc.quota_primary_used))}%` : "";
      const q7 = acc.quota_secondary_used != null ? `7d 剩余 ${Math.max(0, Math.round(100 - acc.quota_secondary_used))}%` : "";
      const quotaText = [q5, q7].filter(Boolean).join(" · ") || (acc.auth_mode === "api_key" ? "API Key" : "配额未拉取");
      const job = acc.login_job;
      const loginBadge = job?.state === "running"
        ? pill(job.message || "登录中…", "info")
        : acc.logged_in ? pill("已就绪", "ok") : pill("未登录", "warn");

      return el("div", {
        style: {
          border: "1px solid var(--line)",
          borderRadius: "8px",
          padding: "10px 12px",
          background: "var(--bg)",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "12px",
          flexWrap: "wrap",
        },
      },
        el("div", { class: "row", style: { gap: "10px", alignItems: "center", minWidth: "240px", flex: "1" } },
          kindMark(prov, { size: "sm" }),
          el("div", { style: { minWidth: "0" } },
            el("div", { class: "row", style: { gap: "6px", alignItems: "center", flexWrap: "wrap" } },
              el("strong", { style: { fontSize: "13px" } }, acc.name),
              loginBadge,
              acc.has_2fa ? pill("2FA", "info") : null,
              acc.has_mail_code ? pill("接码", "info") : null,
              acc.plan_type ? pill(acc.plan_type, "neutral") : null),
            el("div", { class: "muted xs", style: { marginTop: "3px" } },
              `${acc.email || "API Key 模式"} · ${quotaText} · 出口 ${acc.proxy_route}`),
            acc.last_error ? el("div", { class: "xs", style: { color: "var(--danger)", marginTop: "2px" } }, acc.last_error) : null)),
        el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } },
          acc.auth_mode === "oauth" ? el("button", { class: "btn sm", type: "button", onclick: () => triggerLogin(acc.name) }, "自动登录") : null,
          acc.has_2fa ? el("button", {
            class: "btn sm",
            type: "button",
            onclick: async () => {
              try {
                const res = await callOp(api, "model_proxy_totp", { name: acc.name }, device);
                copy(res.code, `2FA 码 ${res.code}（剩余 ${res.remaining_seconds}s，已复制）`);
              } catch (err) {
                toast(err.message, "error");
              }
            },
          }, "2FA 码") : null,
          acc.auth_mode === "oauth" && acc.logged_in ? el("button", {
            class: "btn sm",
            type: "button",
            onclick: async () => {
              try {
                state = await callOp(api, "model_proxy_account_refresh", { name: acc.name, force: true }, device);
                toast(`${acc.name} Token 刷新完成`, "ok");
                renderAccounts();
              } catch (err) {
                toast(err.message, "error");
              }
            },
          }, "刷新") : null,
          el("button", { class: "btn sm", type: "button", onclick: () => openAccountModal(acc) }, "编辑"),
          el("button", {
            class: "btn danger sm",
            type: "button",
            onclick: async () => {
              const ok = await confirmDialog({ title: "删除账号", message: `确认删除账号 ${acc.name} 及其本地凭据？`, danger: true, confirmText: "删除" });
              if (!ok) return;
              state = await callOp(api, "model_proxy_account_remove", { name: acc.name }, device);
              toast(`已删除 ${acc.name}`, "ok");
              renderAccounts();
            },
          }, "删除")));
    }) : [emptyState({ icon: "users", title: "还没有配置多账号", compact: true, text: "点击右上角「添加账号」或「批量导入」，输入邮箱、密码与 2FA Key 即可内部自动登录并加入统一反代池。" })];

    mount(accountsBox, panelBox(
      sectionHeader(
        "多账号池（Codex / Claude Code / Gemini）",
        "支持单账号添加与批量导入（兼容 ---- / : / CSV / JSON），所有账号通过 Oxylabs 负载均衡池隔离出口并合并至统一 API 节点。",
        el("button", { class: "btn primary sm", type: "button", onclick: () => openAccountModal() }, icon("plus", { size: 14 }), "添加账号"),
        el("button", { class: "btn sm", type: "button", onclick: openImportModal }, "批量导入"),
        el("button", { class: "btn sm", type: "button", onclick: () => triggerLogin("") }, "一键登录全部"),
        el("button", {
          class: "btn sm",
          type: "button",
          onclick: async () => {
            try {
              state = await callOp(api, "model_proxy_account_quota", {}, device);
              toast("配额已刷新", "ok");
              renderAccounts();
            } catch (err) {
              toast(err.message, "error");
            }
          },
        }, "刷新配额"),
      ),
      el("div", { class: "row", style: { gap: "6px", marginBottom: "12px", flexWrap: "wrap" } }, ...filterBtns),
      el("div", { class: "stack", style: { gap: "8px" } }, ...rows),
    ));
  }

  loadCli();
  loadStatus();

  return {
    destroy() {
      alive = false;
      stopWatchers();
    },
  };
}
