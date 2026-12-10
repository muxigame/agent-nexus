// The inbox on the design system (docs/ui-spec.md §3.5; decision D11, design §8.12).
//   import { mountInbox } from "/ui/inbox.js";
//   const inbox = mountInbox(target, { base: "/api/inbox", threadId, onUnread(unread, openAsks), onOpen(threadId) });
//   inbox.refresh();
// The cloud console, the PWA (/inbox/) and the local console all mount it. Everything user-supplied is text.
// 归档与删除 (design §8.12): me's threads can be archived (toast with 撤销), deleted (confirm) and the archive
// cleared (清空已归档, top right of the 已归档 view); shown only when the gateway's /threads reports `archive`.

import { el, mount, icon, iconHTML, fetchJSON, toast, relTime, emptyState, skeletonRows, pill, drawer, confirmDialog } from "./ui.js";
import { fileMessageNode } from "./file-message.js";

/** Question-card order: the recommended option first, the others in order, then the free answer. */
export function orderOptions(ask) {
  const options = Array.isArray(ask.options) ? ask.options.slice() : [];
  if (ask.recommended && options.includes(ask.recommended)) return [ask.recommended, ...options.filter((item) => item !== ask.recommended)];
  return options;
}

const KIND_TEXT = { question: "提问", answer: "回答", system: "系统", notice: "提醒", reply: "回复", file: "文件" };

function answerText(answer) {
  if (!answer) return "";
  if (answer.choice) return answer.choice;
  if (answer.choices) return answer.choices.join("、");
  return answer.text || "";
}

function agoText(seconds) {
  if (seconds === null || seconds === undefined) return "";
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  return `${Math.floor(seconds / 86400)} 天前`;
}

function folderName(path) {
  const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || "";
}

/** A legacy anonymous address (one per reconnect, from before automatic names; design §8.2). */
function legacyAnon(a) {
  return a.name_source === "anon" || (!a.name_source && /^anon-/.test(a.name || a.address || ""));
}

/** One viewer option: title (or workdir folder) — name · last seen · unread（只读）. */
export function viewerLabel(a) {
  const name = a.name || String(a.address || "").split("@")[0];
  const label = a.title || folderName(a.workdir);
  const parts = [label && label !== name ? `${label} — ${name}` : name];
  const ago = agoText(a.last_seen_s_ago);
  if (ago) parts.push(ago);
  if (a.unread) parts.push(`${a.unread} 未读`);
  return `${parts.join(" · ")}（只读）`;
}

/** The viewer dropdown: addresses grouped by device, most recently seen first; legacy anon rows only with mail (read or unread). */
export function viewerGroups(addresses, current = null) {
  const seen = (a) => (a.last_seen_s_ago === null || a.last_seen_s_ago === undefined ? Infinity : a.last_seen_s_ago);
  const rows = (addresses || []).filter((a) => a.address !== "me" && (!legacyAnon(a) || a.unread > 0 || a.mail > 0 || a.address === current))
    .sort((x, y) => (seen(x) - seen(y)) || String(x.address).localeCompare(String(y.address)));
  const groups = new Map();
  for (const a of rows) {
    const device = a.device_display || a.agent_id || "其他";
    if (!groups.has(device)) groups.set(device, []);
    groups.get(device).push({ value: a.address, text: viewerLabel(a), title: a.address_display || a.address });
  }
  return [...groups].map(([label, items]) => ({ label, items }));
}

function initial(name) {
  const text = String(name || "?").replace(/^[^A-Za-z0-9一-鿿]+/, "");
  return (text[0] || "?").toUpperCase();
}

export function mountInbox(target, { base = "/api/inbox", threadId = null, onUnread = null, onOpen = null, api = null } = {}) {
  const call = api || ((method, path, body) => fetchJSON(base + path, { method, body }));
  const enc = encodeURIComponent;
  const state = { threads: [], asks: [], unread: 0, viewer: "me", addresses: [], current: threadId, view: null,
    composing: false, loaded: false, error: null, query: "", generation: 0, folder: "inbox", archive: null };

  const search = el("input", { class: "input", placeholder: "搜索主题或发件人", "aria-label": "搜索", type: "search",
    oninput: (event) => { state.query = event.target.value.trim().toLowerCase(); renderList(); } });
  const listBody = el("div", { class: "inbox-threads" });
  const listPane = el("div", { class: "inbox-list" },
    el("div", { class: "inbox-toolbar" }, el("div", { class: "input-icon grow" }, icon("search", { size: 14 }), search)),
    listBody);
  const threadPane = el("div", { class: "thread-view" });
  const bar = el("div", { class: "inbox-bar", hidden: true });
  const grid = el("div", { class: "inbox" }, listPane, threadPane);
  const container = el("div", { class: "inbox-wrap" }, bar, grid);
  const viewerSelect = el("select", { class: "select", "aria-label": "查看邮箱", style: { width: "auto", maxWidth: "100%" },
    onchange: (event) => {
      state.viewer = event.target.value || "me"; state.current = null; state.view = null;
      if (state.viewer !== "me") state.folder = "inbox";   // another mailbox is read-only: no archive
      refresh();
    } });
  const composeButton = el("button", { class: "btn btn-primary", type: "button", onclick: () => compose() }, icon("send", { size: 16 }), "写邮件");
  mount(target, container);

  function renderViewer() {
    const options = [el("option", { value: "me" }, "me（我）"),
      ...viewerGroups(state.addresses, state.viewer).map((group) => el("optgroup", { label: group.label },
        group.items.map((item) => el("option", { value: item.value, title: item.title }, item.text))))];
    mount(viewerSelect, options);
    viewerSelect.value = state.viewer;
  }

  function renderList() {
    if (!state.loaded) { mount(listBody, skeletonRows(4)); return; }
    if (state.error) { mount(listBody, emptyState({ icon: "circle-alert", title: "收件箱不可用", text: state.error, compact: true })); return; }
    const openAsks = state.viewer === "me" ? new Set(state.asks.filter((a) => a.state === "open").map((a) => a.thread_id)) : new Set();
    let threads = state.threads.slice().sort((a, b) => (openAsks.has(b.thread_id) - openAsks.has(a.thread_id)) || ((b.last_at || 0) - (a.last_at || 0)));
    if (state.query) {
      threads = threads.filter((t) => [t.subject, t.last_from, t.last_snippet, ...(t.participants || [])].join(" ").toLowerCase().includes(state.query));
    }
    if (!threads.length) {
      const archive = state.folder === "archive";
      mount(listBody, emptyState({ icon: archive ? "archive" : "inbox", compact: true,
        title: state.query ? "没有匹配的邮件" : archive ? "没有已归档的邮件" : "收件箱是空的",
        text: state.query ? "" : archive ? "回复或回答过的线程会自动归档；也可以在线程上点“归档”"
          : "Agent 用 mail_send 发给 me 或调用 ask_user 时会出现在这里" }));
      return;
    }
    mount(listBody, threads.map((thread) => {
      const asking = openAsks.has(thread.thread_id) || thread.open_asks > 0;
      return el("div", { class: `thread-item ${thread.unread ? "unread" : ""} ${thread.thread_id === state.current ? "active" : ""}`,
        role: "button", tabindex: "0", dataset: { thread: thread.thread_id },
        onclick: () => open(thread.thread_id), onkeydown: (event) => { if (event.key === "Enter" && event.target === event.currentTarget) open(thread.thread_id); } },
        el("div", { class: "who" }, thread.unread ? el("span", { class: "dot info" }) : null,
          el("span", { class: "truncate" }, thread.last_from || (thread.participants || []).join("、")), el("span", { class: "when" }, relTime(thread.last_at))),
        el("div", { class: "subject" }, thread.subject || "（无主题）"),
        el("div", { class: "snippet" }, asking ? "待回答 · " : "", thread.last_snippet || ""),
        threadActions(thread, { compact: true }));
    }));
  }

  /** 归档 / 移回收件箱 / 删除 for one of me's threads (nothing for another mailbox, or a gateway without them). */
  function threadActions(thread, { compact = false } = {}) {
    if (!canArchive()) return null;
    const archived = typeof thread.archived === "boolean" ? thread.archived : state.folder === "archive";
    const button = (glyph, label, handler, extra = "") => el("button", {
      class: `btn btn-ghost btn-sm ${compact ? "btn-icon" : ""} ${extra}`, type: "button", title: label, "aria-label": label,
      dataset: { action: glyph }, onclick: (event) => { event.stopPropagation(); handler(); },
      onkeydown: (event) => event.stopPropagation() }, icon(glyph, { size: compact ? 14 : 16 }), compact ? null : label);
    return el("div", { class: compact ? "thread-actions" : "row" },
      archived ? button("archive-restore", "移回收件箱", () => archive(thread.thread_id, false))
        : button("archive", "归档", () => archive(thread.thread_id, true, { upto: thread.last_id })),
      button("trash", "删除", () => remove(thread), "danger-hover"));
  }

  function canArchive() { return state.viewer === "me" && Boolean(state.archive); }

  /** `upto`: the newest message shown — mail that arrived after it is never filed away unseen (§8.12). */
  async function archive(id, archived, { quiet = false, upto } = {}) {
    let result;
    try {
      result = await call("POST", `/threads/${enc(id)}/archive`, upto ? { archived, upto } : { archived });
    } catch { return; /* toasted by fetchJSON */ }
    const stays = archived && result?.filed === false;   // newer mail arrived: the thread stays in the inbox
    if (state.current === id && !stays) { state.current = null; state.view = null; onOpen?.(null); }
    if (stays) toast("有新邮件，线程留在收件箱", { type: "info" });
    else if (!quiet) {
      toast(archived ? "已归档" : "已移回收件箱", { action: { label: "撤销", onClick: () => archive(id, !archived, { quiet: true }) } });
    }
    await refresh();
  }

  async function remove(thread) {
    const asking = thread.open_asks > 0 || (state.view && state.view.thread_id === thread.thread_id && (state.view.asks || []).some((a) => a.state === "open"));
    const ok = await confirmDialog({ title: "删除这个线程？", confirmLabel: "删除", danger: true,
      message: `“${thread.subject || "（无主题）"}”将从你的邮箱删除，不能撤销；发件的会话仍保留它们自己的副本。${asking ? "其中待回答的提问会被取消，提问的会话会收到通知。" : ""}` });
    if (!ok) return;
    try {
      await call("POST", `/threads/${enc(thread.thread_id)}/delete`, thread.last_id ? { upto: thread.last_id } : {});
    } catch { return; }
    if (state.current === thread.thread_id) { state.current = null; state.view = null; onOpen?.(null); }
    toast("已删除");
    await refresh();
  }

  async function clearArchive() {
    const count = state.archive?.count || 0;
    if (!count) { toast("没有已归档的邮件", { type: "info" }); return; }
    const ok = await confirmDialog({ title: "清空已归档？", confirmLabel: "全部删除", danger: true,
      message: `将删除 ${count} 个已归档的线程，不能撤销；发件的会话仍保留它们自己的副本。` });
    if (!ok) return;
    try {
      // as_of: only what was archived when the list loaded (not threads another device archived meanwhile)
      const result = await call("POST", "/archive/clear", state.archive?.as_of != null ? { as_of: state.archive.as_of } : {});
      toast(`已删除 ${result.deleted ?? count} 个线程`);
    } catch { return; }
    if (state.folder === "archive") { state.current = null; state.view = null; onOpen?.(null); }
    await refresh();
  }

  async function setAutoArchive(enabled, input) {
    input.disabled = true;
    try {
      const result = await call("PUT", "/settings", { auto_archive: enabled });
      state.archive = { ...(state.archive || {}), auto_archive: Boolean(result.auto_archive) };
      toast(result.auto_archive ? "已开启：回复或回答后自动归档" : "已关闭自动归档");
    } catch { input.checked = !enabled; }
    input.disabled = false;
  }

  function setFolder(folder) {
    if (folder === state.folder) return;
    state.folder = folder;
    state.current = null;
    state.view = null;
    state.threads = [];
    state.loaded = false;
    onOpen?.(null);
    renderBar();
    renderList();
    renderThread();
    refresh();
  }

  /** 收件箱 | 已归档 on the left; the auto-archive switch and 清空已归档 on the right (the 已归档 view). */
  function renderBar() {
    bar.hidden = !canArchive();
    if (bar.hidden) { bar.replaceChildren(); return; }
    const tab = (folder, label, count) => el("button", { type: "button", "aria-pressed": String(state.folder === folder), dataset: { folder },
      onclick: () => setFolder(folder) }, label, count ? el("span", { class: "count" }, String(count)) : null);
    const auto = el("input", { type: "checkbox", role: "switch", checked: Boolean(state.archive.auto_archive),
      onchange: (event) => setAutoArchive(event.target.checked, event.target) });
    mount(bar,
      el("div", { class: "segmented", role: "group", "aria-label": "文件夹" },
        tab("inbox", "收件箱", state.folder === "inbox" ? state.unread : 0), tab("archive", "已归档", state.archive.count)),
      el("div", { class: "inbox-bar-right" },
        el("label", { class: "switch small", title: "回复或回答一个线程后，把它移到已归档；对方再来信时回到收件箱" }, auto, el("span"), "已回答自动归档"),
        state.folder === "archive" ? el("button", { class: "btn btn-danger btn-sm", type: "button", dataset: { action: "clear-archive" },
          disabled: !state.archive.count, onclick: () => clearArchive() }, icon("trash", { size: 14 }), "清空已归档") : null));
  }

  function questionCard(ask) {
    const readOnly = state.viewer !== "me";
    const card = el("div", { class: "ask-card", dataset: { ask: ask.ask_id } }, el("div", { class: "strong" }, ask.question));
    if (ask.context) card.append(el("div", { class: "message-body small muted" }, ask.context));
    if (ask.state !== "open") {
      card.append(el("div", { class: "row" }, pill(ask.state === "answered" ? "ok" : "neutral", ask.state === "answered" ? "已回答" : ask.state),
        el("span", { class: "small" }, answerText(ask.answer)), ask.answered_via ? el("span", { class: "faint xs" }, `经 ${ask.answered_via}`) : null));
      return card;
    }
    const name = `ask-${ask.ask_id}`;
    const options = orderOptions(ask);
    const multi = ask.kind === "multi";
    const inputs = options.map((value, index) => {
      const input = el("input", { type: multi ? "checkbox" : "radio", name, value, disabled: readOnly, checked: !multi && index === 0 });
      return { input, node: el("label", { class: "choice" }, input, el("span", { class: "choice-title" }, value,
        value === ask.recommended ? el("span", { class: "pill accent plain", style: { marginLeft: "8px" } }, "推荐") : null)) };
    });
    const other = ask.allow_other !== false || !options.length
      ? el("input", { class: "input", placeholder: options.length ? "其他（自由填写）" : "你的回答", "aria-label": "其他", disabled: readOnly }) : null;
    const submit = el("button", { class: "btn btn-primary", type: "button", disabled: readOnly, dataset: { submit: ask.ask_id }, onclick: async () => {
      let payload;
      if (other && other.value.trim()) payload = { text: other.value.trim() };
      else if (multi) {
        const choices = inputs.filter((item) => item.input.checked).map((item) => item.input.value);
        if (choices.length) payload = { choices };
      } else {
        const chosen = inputs.find((item) => item.input.checked);
        if (chosen) payload = { choice: chosen.input.value };
      }
      if (!payload) { toast("请选择一个选项或填写回答", { type: "warn" }); return; }
      submit.disabled = true;
      try {
        const result = await call("POST", `/asks/${enc(ask.ask_id)}/answer`, payload);
        if (result.already) toast(result.message || "已经回答过了", { type: "warn" });
        else archivedToast(answeredText(result), result);
      } catch { /* toasted by fetchJSON */ }
      await refresh();
    } }, "提交回答");
    card.append(el("div", { class: "stack" }, inputs.map((item) => item.node), other), el("div", { class: "row" }, submit,
      readOnly ? el("span", { class: "faint xs" }, "只读：切回 me 才能作答") : null));
    return card;
  }

  function messageNode(message, ask) {
    // a file an Agent sent (send_file, kind "file"): an image preview or a card with 下载, read from its device on demand
    const file = message.kind === "file" && !ask ? fileMessageNode(message) : null;
    return el("div", { class: "message", dataset: { message: message.id } },
      el("div", { class: "message-head" }, el("span", { class: `avatar sm ${message.mine ? "accent" : ""}` }, initial(message.from)),
        el("span", { class: "strong truncate" }, message.from_display || message.from),
        el("span", { class: "faint xs" }, `${message.to ? `→ ${[].concat(message.to).join("、")} · ` : ""}${relTime(message.created_at)}`),
        message.kind && message.kind !== "message" ? el("span", { class: "tag" }, KIND_TEXT[message.kind] || message.kind) : null,
        message.priority === "urgent" ? el("span", { class: "pill bad plain" }, "紧急") : null),
      file || (message.body && !ask ? el("div", { class: "message-body" }, message.body) : null),
      message.mine && Array.isArray(message.recipients) && message.recipients.length
        ? el("div", { class: "row wrap" }, message.recipients.map((r) => el("span", { class: "tag" }, `${r.to_display || r.to}：${r.status}`))) : null,
      ask ? questionCard(ask) : null);
  }

  /** After a reply or an answer: say so, and offer 撤销 when the gateway filed the thread away (§8.12). */
  function archivedToast(text, result) {
    if (!result?.auto_archived || !result.thread_id) { toast(text); return; }
    const id = result.thread_id;
    toast(`${text}，线程已自动归档`, { action: { label: "撤销归档", onClick: () => archive(id, false, { quiet: true }) } });
  }

  // how the answer reaches the asker (mailbox.ask_answer `reaches`, design §8.12): only promise what happens
  function answeredText(result) {
    const reaches = result?.reaches;
    if (reaches === "offline") return "已回答，Agent 的设备上线后会收到";
    if (reaches === "next_call") return "已回答；这个会话不会被唤醒，它下次调用工具时才看到";
    return reaches ? "已回答，Agent 会继续" : "已回答";
  }
  // the reply box: what a reply to the thread's last message does (inbox.py reply_target → view.reply_ask)
  function replyHint(view, dots) {
    const ask = view?.reply_ask;
    if (!ask) return `以 me 身份回复${dots}（会唤醒收件人）`;
    if (ask.free_text) return `回复即回答 Agent 的提问${dots}`;
    return `回复「${(ask.options || []).join("」或「")}」即回答 Agent 的提问${dots}`;
  }

  function renderThread() {
    grid.classList.toggle("show-thread", Boolean(state.current || state.composing));
    if (state.composing) return;
    if (!state.current) {
      mount(threadPane, emptyState({ icon: "message-square", title: "选择一个线程", text: "左侧列表里的邮件和提问会显示在这里", compact: true }));
      return;
    }
    const view = state.view;
    if (!view) { mount(threadPane, skeletonRows(3)); return; }
    const asks = new Map((view.asks || []).map((ask) => [ask.message_id, ask]));
    const messages = view.messages || [];
    const last = messages[messages.length - 1];
    const openAsk = (view.asks || []).some((a) => a.state === "open");
    const subject = (messages.find((m) => m.subject) || {}).subject || "（无主题）";
    const draft = el("textarea", { class: "textarea", rows: 2, "aria-label": "回复", disabled: state.viewer !== "me",
      // a reply that answers the asker's one open question says so (inbox.py reply_ask, design §8.12)
      placeholder: state.viewer !== "me" ? "只读：切回 me 才能回复" : replyHint(view, "…") });
    const send = el("button", { class: "btn btn-primary btn-icon", type: "button", "aria-label": "发送", disabled: state.viewer !== "me" || !last,
      html: iconHTML("send", { size: 16 }), onclick: async () => {
        if (!draft.value.trim() || !last) return;
        send.disabled = true;
        try {
          const sent = await call("POST", "/send", { reply_to: last.id, body: draft.value });
          draft.value = "";
          archivedToast(sent?.answered_ask ? answeredText(sent) : "已回复", sent);
        } catch { /* toasted */ }
        send.disabled = false;
        await refresh();
      } });
    mount(threadPane,
      el("div", { class: "message", style: { paddingBottom: "12px" } },
        el("div", { class: "row" },
          el("button", { class: "btn btn-ghost btn-sm only-sm", type: "button", onclick: () => { state.current = null; state.view = null; onOpen?.(null); renderThread(); renderList(); } },
            icon("arrow-left", { size: 14 }), "返回"),
          el("h2", { class: "grow truncate", style: { fontSize: "16px" } }, subject), openAsk ? pill("needs_config", "待回答") : null,
          threadActions({ thread_id: state.current, subject, open_asks: openAsk ? 1 : 0, archived: view.archived, last_id: last?.id })),
        el("div", { class: "faint xs" }, `参与者：${(view.participants || []).join("、")}`)),
      el("div", { class: "thread-messages" }, messages.map((message) => messageNode(message, asks.get(message.id)))),
      el("div", { class: "composer" }, draft, send));
  }

  function compose() {
    const to = el("input", { class: "input", id: "compose-to", placeholder: "codex@pc-main、@all 或 @device:<设备>" });
    const subject = el("input", { class: "input", id: "compose-subject" });
    const body = el("textarea", { class: "textarea", id: "compose-body", rows: 6 });
    drawer({
      title: "写邮件", description: "以 me 身份发送；收件人会在下一次调用工具时看到提醒，空闲的会话会被唤醒。",
      body: el("div", { class: "form" },
        el("div", { class: "field" }, el("label", { for: "compose-to" }, "收件人"), to, el("span", { class: "hint" }, "多个收件人用逗号或空格分隔")),
        el("div", { class: "field" }, el("label", { for: "compose-subject" }, "主题 ", el("span", { class: "optional" }, "可选")), subject),
        el("div", { class: "field" }, el("label", { for: "compose-body" }, "正文"), body)),
      actions: [{ label: "取消" }, { label: "发送", variant: "primary", icon: "send", onClick: async () => {
        if (!to.value.trim() || !body.value.trim()) { toast("请填写收件人和正文", { type: "warn" }); return false; }
        try {
          const sent = await call("POST", "/send", { to: to.value.trim().split(/[,，\s]+/).filter(Boolean), subject: subject.value, body: body.value });
          toast("已发送");
          await refresh();
          if (sent.thread_id) open(sent.thread_id);
        } catch { return false; }
        return true;
      } }],
    });
  }

  async function refresh() {
    const generation = ++state.generation;
    try {
      const viewer = state.viewer === "me" ? "" : `?viewer=${enc(state.viewer)}`;
      const folder = state.folder === "archive" ? `${viewer ? "&" : "?"}folder=archive` : "";
      const data = await call("GET", `/threads${viewer}${folder}`);
      if (generation !== state.generation) return;
      state.threads = data.threads || [];
      state.archive = data.archive || null;   // absent: another mailbox, or a gateway from before 归档
      if (!state.archive) state.folder = "inbox";
      state.asks = data.open_asks || [];
      state.unread = data.unread || 0;
      state.error = null;
      state.loaded = true;
      if (!state.addresses.length) {
        call("GET", "/addresses").then((d) => { state.addresses = d.addresses || []; renderViewer(); }).catch(() => {});
      }
      if (state.current) {
        const view = await call("GET", `/threads/${enc(state.current)}${viewer}`);
        if (generation === state.generation) state.view = view;
      }
      onUnread?.(state.viewer === "me" ? state.unread : null, state.asks.length);
    } catch (error) {
      if (generation !== state.generation) return;
      state.loaded = true;
      state.error = error.message || String(error);
    }
    renderBar();
    renderList();
    renderThread();
  }

  function open(id) {
    state.current = id;
    state.view = null;
    state.composing = false;
    onOpen?.(id);
    renderList();
    renderThread();
    return refresh();
  }

  renderViewer();
  renderBar();
  renderList();
  renderThread();
  return { refresh, open, state, root: container, viewerSelect, composeButton, compose, setFolder, clearArchive };
}
