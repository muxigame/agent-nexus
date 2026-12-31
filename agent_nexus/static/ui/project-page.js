// The 项目 page (docs/projects.md §12), shared by both consoles.
//
//   import { projectsPage, watchProjectMentions } from "/ui/project-page.js";
//   "/projects/:id?": (route) => projectsPage(context("项目", { wide: true }), route, { api: agentApi, projects: projectsApi, local }),
//
// One instance per console lives at module level (like chat-page.js): leaving the page only takes its DOM out of
// the document, so the timeline's long poll goes on (it pauses after the window was hidden for 10 minutes).
// Routes: #/projects · #/projects/<id> · ?tab=chat|docs|settings · ?doc=<slug> · ?msg=<id>.
//
// Documents are shown only in an iframe with sandbox="allow-popups allow-popups-to-escape-sandbox" loading the
// gateway's …/view page (its own CSP sandbox header): never allow-scripts or allow-same-origin, never srcdoc / blob:.

import { el, mount, icon, toast, modal as uiModal, drawer as uiDrawer, confirmDialog, copy, relTime, emptyState, skeletonRows, leave } from "./ui.js";
import { renderMarkdown, isApiKind, verifiedCliModels } from "./chat.js";
import { chatHref } from "./chat-page.js";
import { kindMark, kindShort, kindLabel, callOp, normalizeAgents, shortPath } from "./agent-admin.js";
import { mountSideResize } from "./side-resize.js";
import * as M from "./project-model.js";

let fieldSeq = 0;
/** Ties each `.field`'s label to its control (`for` + id; inbox.js does it by hand), so names don't rest on placeholders. */
function linkFieldLabels(root) {
  if (!root?.querySelectorAll) return root;
  for (const field of root.querySelectorAll(".field")) {
    const label = field.querySelector(":scope > label:not([for])");
    const control = field.querySelector("input:not([type=hidden]), textarea, select");
    if (!label || !control) continue;
    if (!control.id) control.id = `proj-field-${++fieldSeq}`;
    label.htmlFor = control.id;
  }
  return root;
}
const modal = (options) => uiModal({ ...options, body: linkFieldLabels(options.body) });
const drawer = (options) => uiDrawer({ ...options, body: linkFieldLabels(options.body) });

export const PAUSE_HIDDEN_MS = 10 * 60 * 1000;
const POLL_WAIT_S = 20;
const PAGE = 50;
const DETAIL_EVERY_MS = 20000;
const DEVICES_FOR_MS = 30000;
const IFRAME_SANDBOX = "allow-popups allow-popups-to-escape-sandbox";
const PERM_TEXT = { ask: "需要审批", edits: "自动改文件" };

const instances = new Map();
let mentionsRefresh = null;

/** #/projects: the page fills the content area like the 对话 page. */
export function projectsPage(ctx, route = {}, { api, projects, local = false } = {}) {
  const want = M.projectWant(route.params?.id, route.query);
  const key = local ? "local" : `cloud:${location.origin}`;
  let entry = instances.get(key);
  if (!entry) {
    entry = mountProjects({ api, projects, local, want });
    instances.set(key, entry);
  } else entry.apply(want);
  ctx.page.classList.add("page-proj");
  mount(ctx.page, entry.host);
  entry.attached();
  ctx.onLeave(() => {
    ctx.page.classList.remove("page-proj");
    entry.detached();
    entry.host.remove();
  });
  return entry;
}

/**
 * The nav badge (Agents' @主人 not read yet, §12.1) and a toast for a new one while the 项目 page is not shown.
 * Returns refresh(); the console calls it every 30 s while visible.
 */
export function watchProjectMentions({ shell, projects }) {
  let latest = undefined, busy = false;
  async function refresh() {
    if (busy) return;
    busy = true;
    try {
      const answer = await projects.mentions();
      if (answer?.error) { shell.setBadge("/projects", 0); return; }
      shell.setBadge("/projects", Number(answer.unread_mentions) || 0);
      const last = answer.latest || null;
      const onPage = location.hash.startsWith("#/projects") && !document.hidden;
      if (latest !== undefined && last && last.message_id !== latest && Number(answer.unread_mentions) > 0 && !onPage) {
        toast(`@${last.from} 在项目 ${last.project || ""} 里找你`, {
          type: "info", timeout: 8000,
          action: { label: "查看", onClick: () => { location.hash = M.projectHref({ id: last.project_id, msg: last.message_id }); } },
        });
      }
      latest = last ? last.message_id : null;
    } finally { busy = false; }
  }
  mentionsRefresh = refresh;
  return refresh;
}

// ---------------------------------------------------------------- the component

function mountProjects({ api, projects, local, want: firstWant }) {
  const S = {
    list: null, listError: null, listCode: null, persistent: true,
    pid: null, detail: null, detailError: null,
    tab: "chat", doc: null, msg: null,
    messages: [], hasMore: false, tick: 0, loaded: false, loadingOlder: false,
    devices: null, devicesAt: 0, infos: new Map(),
    reply: null, attachments: [], drafts: new Map(),
    docData: null, docError: null,
    attached: false, hiddenSince: document.hidden ? Date.now() : 0,
    pollGen: 0, sideOpen: false, archivedOpen: false, query: "",
  };
  const store = sideStore(local);
  S.sideClosed = !!store.read().sideClosed;

  // ------------------------------------------------------------ static frame
  const listBox = el("div", { class: "proj-list", role: "list" });
  const search = el("input", { class: "input", type: "search", placeholder: "搜索项目", "aria-label": "搜索项目",
    oninput: () => { S.query = search.value.trim(); renderList(); } });
  const side = el("aside", { class: "proj-side", "aria-label": "项目列表" },
    el("div", { class: "proj-side-head" }, el("h2", {}, "项目"),
      el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: () => newProjectDialog() }, icon("plus", { size: 14 }), "新项目"),
      el("button", { class: "btn btn-ghost btn-icon btn-sm proj-side-collapse", type: "button", "aria-label": "收起项目列表", title: "收起项目列表",
        onclick: () => setSideClosed(true) }, icon("panel-left", { size: 16 })),
      el("button", { class: "btn btn-ghost btn-icon btn-sm proj-side-close", type: "button", "aria-label": "关闭项目列表",
        onclick: () => toggleSide(false) }, icon("x", { size: 16 }))),
    el("div", { class: "proj-search" }, search),
    listBox);
  const scrim = el("div", { class: "proj-scrim", onclick: () => toggleSide(false) });
  const mainBox = el("section", { class: "proj-main", "aria-label": "项目" });
  const live = el("div", { class: "sr-only", "aria-live": "polite" });
  const root = el("div", { class: `proj ${S.sideClosed ? "side-collapsed" : ""}` }, side, scrim, mainBox, live);
  const host = el("div", { class: "proj-page" }, root);
  mountSideResize({ root, side, store, make: el });
  side.querySelector(".chat-side-resize")?.setAttribute("aria-label", "调整项目列表宽度");

  // parts of the open project, rebuilt by renderProject()
  let P = {};

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) S.hiddenSince = Date.now();
    else { S.hiddenSince = 0; wakeUp(); if (S.attached) { refreshList(); refreshDetail(); } }
  });
  window.addEventListener("anx:appearance", () => { if (P.frame) P.frame.src = viewSrc(); });
  matchMedia?.("(prefers-color-scheme: dark)")?.addEventListener?.("change", () => { if (P.frame) P.frame.src = viewSrc(); });

  let sleeping = null;
  const asleep = () => document.hidden && S.hiddenSince && Date.now() - S.hiddenSince > PAUSE_HIDDEN_MS;
  function wakeUp() { if (sleeping) { const resolve = sleeping; sleeping = null; resolve(); } }
  const nap = () => new Promise((resolve) => { sleeping = resolve; });
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const narrow = () => (root.getBoundingClientRect().width || window.innerWidth) < 720;

  // ------------------------------------------------------------ helpers
  const members = () => (S.detail?.members || []).filter((m) => m.state !== "left");
  const activeMembers = () => (S.detail?.members || []).filter((m) => m.state === "active");
  const archived = () => S.detail?.state === "archived";
  const paused = () => S.detail?.state === "paused";
  const memberById = (id) => (S.detail?.members || []).find((m) => m.id === id) || null;

  function setUrl({ push = false } = {}) {
    const href = M.projectHref({ id: S.pid, tab: S.tab, doc: S.tab === "docs" ? S.doc : null });
    if (location.hash === href) return;
    if (push) location.hash = href.slice(1);
    else history.replaceState(null, "", href);
  }

  function toggleSide(open) {
    S.sideOpen = open;
    root.classList.toggle("side-open", open);
  }
  function setSideClosed(closed) {
    S.sideClosed = closed;
    root.classList.toggle("side-collapsed", closed);
    store.write({ sideClosed: closed || undefined });
  }

  function announce(text) { live.textContent = ""; setTimeout(() => { live.textContent = text; }, 30); }

  function failText(answer, fallback) {
    if (!answer) return fallback;
    if (answer.code === "rate_limited" && answer.retry_after) return `${answer.error}（${Math.ceil(answer.retry_after / 60)} 分钟后再试）`;
    return answer.error || fallback;
  }
  function fail(answer, title) { toast(failText(answer, "操作失败"), { type: "bad", title: title || "" }); }

  /** The devices of the network as the project sees them: gid = the gateway's device id, call = the agent API's. */
  async function devices({ force = false } = {}) {
    if (!force && S.devices && Date.now() - S.devicesAt < DEVICES_FOR_MS) return S.devices;
    let list = [];
    try { list = (await api.devices()) || []; } catch { list = []; }
    S.devices = list.filter(d => !d.peerNetwork && !String(d.id).startsWith("peer.")).map((d) => ({ gid: d.self ? d.gid || (local ? null : d.id) : d.id, call: d.id, name: d.self ? d.name || "本机" : d.name || d.id,
      online: d.online !== false, self: !!d.self, hint: d.hint || "" })).filter((d) => d.gid);
    S.devicesAt = Date.now();
    return S.devices;
  }
  const deviceOf = (gid) => (S.devices || []).find((d) => d.gid === gid) || null;
  /** The agent API's device for a gateway device id (本机 in the local console is null). */
  const callDevice = (gid) => { const d = deviceOf(gid); return d ? d.call : gid; };
  function deviceLabel(gid, fallback = "") {
    const d = deviceOf(gid);
    if (d) return d.self ? `本机（${d.name}）` : d.name;
    return fallback || gid || "";
  }

  async function agentInfo(gid) {
    const cached = S.infos.get(gid);
    if (cached && Date.now() - cached.at < 60000) return cached.value;
    const value = await callOp(api, "agent_info", {}, callDevice(gid)).then((r) => ({ agents: normalizeAgents(r), policy: r?.policy || null }),
      (error) => ({ agents: [], policy: null, error: error.message || "读取失败" }));
    S.infos.set(gid, { at: Date.now(), value });
    return value;
  }

  function sessionLink(member) {
    if (!member?.session_id) return null;
    const d = deviceOf(member.device_id);
    return chatHref({ device: local && d?.self ? null : member.device_id, kind: member.kind, session: member.session_id }, { local });
  }

  function theme() {
    const set = document.documentElement.dataset.theme;
    if (set === "dark" || set === "light") return set;
    return matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light";
  }

  // ------------------------------------------------------------ the project list
  /** A list line from a detail answer (whose `members` is the member list, not the count). */
  function listRow(d) {
    const count = Array.isArray(d.members) ? d.members.filter((m) => m.state === "active").length : Number(d.members) || 0;
    return { id: d.id, name: d.name, description: d.description || "", state: d.state, paused_reason: d.paused_reason || null, members: count,
      unread: d.unread || 0, mentions: d.mentions || 0, full_access: !!(d.full_access ?? d.settings?.full_access), updated_at: d.updated_at };
  }
  async function refreshList() {
    const answer = await projects.list();
    if (answer?.error) {
      S.listError = answer.error; S.listCode = answer.code;
      if (["no_gateway", "http_404", "http_503"].includes(answer.code) || answer.status === 404) {
        S.list = null;
        renderList(); renderMain();
        return;
      }
      if (!S.list) { renderList(); renderMain(); }
      return;
    }
    const wasGone = !S.list;
    S.list = answer.projects || [];
    S.persistent = answer.persistent !== false;
    S.listError = null; S.listCode = null;
    renderList();
    if (wasGone) {
      if (!S.pid) pickDefault();
      else renderMain();
    } else if (S.pid && !S.list.some((p) => p.id === S.pid) && S.detail) {
      // deleted elsewhere
      selectProject(null);
    }
  }

  function pickDefault() {
    const first = (S.list || []).find((p) => p.state !== "archived");
    if (first && !narrow()) { selectProject(first.id); return; }
    renderMain();
    if (first && narrow()) toggleSide(true);
  }

  function renderList() {
    if (S.listCode && !S.list) {
      mount(listBox, el("div", { class: "proj-side-empty" }, S.listCode === "no_gateway" || S.listCode === "http_503" ? "项目需要连接云端" : S.listError || "读不到项目"));
      return;
    }
    if (!S.list) { mount(listBox, skeletonRows(3)); return; }
    const q = S.query.toLowerCase();
    const shown = S.list.filter((p) => !q || p.name.toLowerCase().includes(q) || (p.description || "").toLowerCase().includes(q));
    const open = shown.filter((p) => p.state !== "archived");
    const old = shown.filter((p) => p.state === "archived");
    const item = (p) => {
      const active = p.id === S.pid;
      const sub = [`${p.members} 成员`];
      if (p.state === "paused") sub.push("已暂停");
      return el("div", { class: `proj-item ${active ? "active" : ""} ${p.unread ? "unread" : ""}`, role: "listitem" },
        el("button", { class: "proj-item-main", type: "button", "aria-current": active ? "true" : null, onclick: () => { selectProject(p.id); toggleSide(false); } },
          el("span", { class: `proj-item-dot ${p.unread ? "on" : ""}`, title: p.unread ? `${p.unread} 条未读` : null }),
          el("span", { class: "proj-item-body" },
            el("span", { class: "proj-item-name truncate" }, p.name),
            el("span", { class: "proj-item-sub" }, el("span", { class: "truncate" }, sub.join(" · ")),
              p.mentions ? el("span", { class: "proj-item-at", title: `有 ${p.mentions} 条消息 @你` }, `@你 ${p.mentions}`) : null)),
          el("span", { class: "proj-item-time faint xs" }, relTime(p.updated_at))));
    };
    const empty = !S.list.length ? el("div", { class: "proj-side-empty" }, "还没有项目")
      : !shown.length ? el("div", { class: "proj-side-empty" }, "没有匹配的项目") : null;
    const details = old.length ? el("details", { class: "proj-archived", open: S.archivedOpen || !!q || old.some((p) => p.id === S.pid),
      ontoggle: (event) => { S.archivedOpen = event.currentTarget.open; } },
    el("summary", { class: "proj-group-label" }, icon("chevron-right", { size: 12 }), `已归档 ${old.length}`), old.map(item)) : null;
    mount(listBox, open.map(item), details, empty);
  }

  // ------------------------------------------------------------ choosing a project
  function selectProject(pid, { want = null } = {}) {
    if (pid === S.pid) { if (want) apply(want); return; }
    if (S.pid && P.input) S.drafts.set(S.pid, P.input.value);
    S.abort?.abort();
    S.abort = null;
    S.pid = pid;
    S.detail = null; S.detailError = null; S.messages = []; S.hasMore = false; S.tick = 0; S.loaded = false;
    S.reply = null; S.attachments = []; S.docData = null; S.docError = null;
    S.tab = want?.tab || "chat"; S.doc = want?.doc || null; S.msg = want?.msg || null;
    S.pollGen += 1;
    setUrl();
    renderList();
    renderMain();
    if (pid) loadProject(pid);
  }

  async function loadProject(pid) {
    await refreshDetail();
    if (S.pid !== pid || !S.detail) return;
    loadMessages(pid);
  }

  let detailBusy = null, detailTimer = 0, lastDetailAt = 0;
  async function refreshDetail() {
    const pid = S.pid;
    if (!pid) return;
    if (detailBusy) return detailBusy;
    detailBusy = (async () => {
      const answer = await projects.get(pid);
      if (pid !== S.pid) return;
      lastDetailAt = Date.now();
      if (answer?.error) {
        if (answer.status === 404 || answer.code === "not_found") {
          toast("这个项目已不存在", { type: "warn" });
          S.list = (S.list || []).filter((p) => p.id !== pid);
          selectProject(null);
          return;
        }
        if (!S.detail) { S.detailError = answer; renderMain(); }
        return;
      }
      const first = !S.detail;
      const changed = !first && signature(S.detail) !== signature(answer);
      S.detail = answer;
      S.detailError = null;
      // keep the list's line of this project current too
      if (S.list) {
        const row = S.list.find((p) => p.id === pid);
        if (row) Object.assign(row, listRow(answer));
        renderList();
      }
      if (first) renderMain(); else renderProjectParts({ changed });
      devices().then(() => { if (pid === S.pid) renderMembers(); });
    })().finally(() => { detailBusy = null; });
    return detailBusy;
  }
  /** A receipt or a member's state changed: read the project again soon (debounced; only while it is shown). */
  function detailSoon() {
    clearTimeout(detailTimer);
    detailTimer = setTimeout(() => { if (S.attached && !document.hidden) refreshDetail(); }, Date.now() - lastDetailAt > 3000 ? 400 : 2000);
  }

  // ------------------------------------------------------------ the timeline
  async function loadMessages(pid) {
    const gen = S.pollGen;
    const answer = await projects.messages(pid, { limit: PAGE, markRead: S.attached && !document.hidden });
    if (gen !== S.pollGen) return;
    if (answer?.error) {
      if (P.stream) mount(P.stream, el("div", { class: "proj-stream-error" }, icon("circle-alert", { size: 16 }), `读不到群聊：${answer.error}`,
        el("button", { class: "btn btn-sm", type: "button", onclick: () => loadMessages(pid) }, "重试")));
      return;
    }
    S.messages = answer.messages || [];
    S.hasMore = !!answer.has_more;
    S.tick = answer.tick || 0;
    S.loaded = true;
    renderStream({ toEnd: true });
    if (S.msg) locate(S.msg);
    mentionsRefresh?.();
    refreshList();
    poll(pid, gen);
  }

  async function poll(pid, gen) {
    let backoff = 2000;
    while (gen === S.pollGen && pid === S.pid) {
      if (asleep()) { await nap(); continue; }
      const controller = new AbortController();
      S.abort = controller;
      const answer = await projects.messages(pid, { after: M.newestId(S.messages) || undefined, wait: POLL_WAIT_S, tick: S.tick,
        limit: 200, markRead: S.attached && !document.hidden, signal: controller.signal });
      if (gen !== S.pollGen || pid !== S.pid) return;
      if (answer?.error) {
        if (answer.code === "aborted") return;
        if (answer.status === 404) { refreshDetail(); return; }
        await sleep(backoff);
        backoff = Math.min(backoff * 2, 30000);
        continue;
      }
      backoff = 2000;
      const fresh = (answer.messages || []).filter((m) => !S.messages.some((x) => x.id === m.id));
      const tickChanged = (answer.tick || 0) !== S.tick;
      S.tick = answer.tick || 0;
      if (answer.receipts) {
        for (const m of S.messages) {
          const r = answer.receipts[m.id];
          if (r && JSON.stringify(r.deliveries) !== JSON.stringify(m.deliveries)) { Object.assign(m, r); updateReceipt(m); }
          else if (r && r.forwardable !== m.forwardable) { Object.assign(m, r); updateReceipt(m); }
        }
      }
      if (fresh.length) {
        S.messages = M.mergeMessages(S.messages, fresh);
        appendMessages(fresh);
        const toMe = fresh.filter((m) => m.sender?.type === "member" && (m.to || []).some((t) => t.type === "owner"));
        if (toMe.length) announce(`${M.partyLabel(toMe.at(-1).sender)} 回复了你`);
        if (S.attached && !document.hidden) { mentionsRefresh?.(); }
        refreshList();
      }
      if (answer.state && S.detail && answer.state !== S.detail.state) refreshDetail();
      else if (fresh.length || tickChanged) detailSoon();
      if (!fresh.length && !tickChanged && !answer.receipts) await sleep(500);
    }
  }

  async function loadOlder() {
    if (S.loadingOlder || !S.hasMore || !S.messages.length) return false;
    S.loadingOlder = true;
    const pid = S.pid, gen = S.pollGen;
    const scroller = P.stream;
    const before = scroller ? scroller.scrollHeight - scroller.scrollTop : 0;
    try {
      const answer = await projects.messages(pid, { before: S.messages[0].id, limit: PAGE });
      if (gen !== S.pollGen) return false;
      if (answer?.error) { toast(answer.error, { type: "bad" }); return false; }
      S.messages = M.mergeMessages(answer.messages || [], S.messages);
      S.hasMore = !!answer.has_more;
      renderStream();
      if (scroller) scroller.scrollTop = scroller.scrollHeight - before;
      return true;
    } finally { S.loadingOlder = false; }
  }

  /** Scroll to a message (?msg=, a search hit, a reply's quote), loading older pages to find it. */
  async function locate(id) {
    if (!id) return;
    if (S.tab !== "chat") { S.tab = "chat"; setUrl(); renderTabs(); renderPanel(); }
    for (let i = 0; i < 30 && !S.messages.some((m) => m.id === id) && S.hasMore; i++) if (!(await loadOlder())) break;
    const node = P.stream?.querySelector(`[data-id="${CSS.escape(id)}"]`);
    S.msg = null;
    if (!node) { toast("这条消息已被清理或不在这个项目里", { type: "warn" }); return; }
    node.scrollIntoView({ block: "center", behavior: matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ? "auto" : "smooth" });
    node.classList.add("flash");
    setTimeout(() => node.classList.remove("flash"), 2400);
  }

  // ------------------------------------------------------------ main area
  function renderMain() {
    P = {};
    if (S.listCode && !S.list) {
      const noGateway = S.listCode === "no_gateway" || S.listCode === "http_503";
      mount(mainBox, el("div", { class: "proj-empty" }, emptyState({
        icon: "cloud-off",
        title: noGateway ? "项目需要中心化网关" : "项目暂时用不了",
        text: noGateway ? "独立组网可以使用对话和远程功能，但尚不支持项目调度。项目成员、消息、文档和记忆由所连接的中心化网关保管。"
          : S.listCode === "http_404" ? "这个网关没有开启项目功能（需要开启邮箱）。" : S.listError || "",
        action: noGateway && local ? { label: "连接中心化网关", icon: "cloud", href: "#/connections" } : { label: "重试", icon: "refresh-cw", onClick: () => refreshList() },
      })));
      root.classList.add("empty");
      return;
    }
    root.classList.remove("empty");
    if (!S.pid) {
      const none = S.list && !S.list.length;
      mount(mainBox, el("div", { class: "proj-head" }, sideToggle(), el("h1", { class: "proj-title" }, "项目")),
        el("div", { class: "proj-empty" }, S.list ? emptyState({
          icon: "folders",
          title: none ? "还没有项目" : "选择一个项目",
          text: none ? "项目把分布在不同设备上的目录、会话和文档放在一起：在群聊里 @成员，消息会作为新的一轮送进对方的会话。"
            : "从左边的列表打开一个项目，或者新建一个。",
          action: { label: "新建项目", icon: "plus", onClick: () => newProjectDialog() },
        }) : skeletonRows(3)));
      return;
    }
    if (!S.detail) {
      mount(mainBox, el("div", { class: "proj-head" }, sideToggle(), el("h1", { class: "proj-title" }, (S.list || []).find((p) => p.id === S.pid)?.name || "项目")),
        el("div", { class: "proj-empty" }, S.detailError ? emptyState({ icon: "circle-alert", title: "读不到这个项目", text: S.detailError.error,
          action: { label: "重试", icon: "refresh-cw", onClick: () => { S.detailError = null; renderMain(); refreshDetail().then(() => { if (S.detail && !S.loaded) loadMessages(S.pid); }); } } }) : skeletonRows(4)));
      return;
    }
    renderProject();
  }

  function sideToggle() {
    return el("button", { class: "btn btn-ghost btn-icon btn-sm proj-side-toggle", type: "button", "aria-label": "项目列表", title: "项目列表",
      onclick: () => { if (narrow()) toggleSide(true); else setSideClosed(false); } }, icon("panel-left", { size: 16 }));
  }

  function renderProject() {
    P.head = el("div", { class: "proj-head" });
    P.banners = el("div", { class: "proj-banners" });
    P.tabs = el("div", { class: "tabs proj-tabs", role: "tablist", "aria-label": "项目视图" });
    P.panel = el("div", { class: "proj-panel", role: "tabpanel" });
    mount(mainBox, P.head, P.banners, P.tabs, P.panel);
    renderHead(); renderBanners(); renderTabs(); renderPanel();
  }

  /** What the settings and the document list are drawn from: a change redraws them (a poll alone does not). */
  function signature(d) {
    return JSON.stringify([d?.name, d?.description, d?.prompt, d?.state, d?.settings, d?.dirs, d?.docs?.map((x) => [x.slug, x.rev, x.title]),
      d?.members?.map((m) => [m.id, m.name, m.prompt, m.state]), d?.memory?.secretary, d?.memory?.request]);
  }

  /** A fresh detail arrived: redraw what depends on it, keep the stream, the composer and anything being typed. */
  function renderProjectParts({ changed = true } = {}) {
    if (!P.head) { renderMain(); return; }
    renderHead(); renderBanners(); renderTabs();
    if (S.tab === "chat") {
      if (!members().length !== !!P.noMembers) { renderPanel(); return; }
      renderMembers(); renderComposerState(); renderChips();
    } else if (S.tab === "docs") {
      renderDocList();
      const doc = (S.detail.docs || []).find((d) => d.slug === S.doc);
      if (!doc || doc.rev !== P.docRev) renderDocView();
    } else if (S.tab === "settings") {
      const typing = P.panel?.contains(document.activeElement) && /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
      if (changed && !P.settingsDirty && !typing) renderSettings();
      else renderMembers();
    }
  }

  function statePills() {
    const d = S.detail;
    const out = [];
    if (d.state === "archived") out.push(el("span", { class: "pill plain" }, "已归档"));
    else if (d.state === "paused") out.push(el("span", { class: "pill warn", title: d.paused_reason === "storm" ? "Agent 之间消息过多，项目自动暂停" : "" }, d.paused_reason === "storm" ? "已自动暂停" : "已暂停"));
    out.push(d.settings?.full_access ? el("span", { class: "pill accent", title: "项目轮次使用完全信任，审批自动允许（设备不允许时需要审批）" }, "完全信任")
      : el("span", { class: "pill plain" }, PERM_TEXT[d.settings?.fallback_permission] || "需要审批"));
    return out;
  }

  function renderHead() {
    const d = S.detail;
    const toggle = !archived() ? (paused()
      ? el("button", { class: "btn btn-sm", type: "button", onclick: () => resumeDialog() }, icon("play", { size: 14 }), "恢复")
      : el("button", { class: "btn btn-sm btn-ghost proj-pause", type: "button", "aria-label": "暂停", title: "暂停", onclick: () => pauseProject() }, icon("pause", { size: 14 }), el("span", { class: "proj-btn-text" }, "暂停")))
      : el("button", { class: "btn btn-sm", type: "button", onclick: () => unarchive() }, icon("archive-restore", { size: 14 }), "恢复");
    const more = el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "项目操作", "aria-haspopup": "menu",
      onclick: (event) => popMenu(event.currentTarget, [
        { label: "搜索消息和文档", icon: "search", onClick: () => searchDrawer() },
        { label: "立即整理记忆", icon: "book-open", disabled: archived() || !d.memory?.secretary, hint: d.memory?.secretary ? "" : "还没有秘书", onClick: () => consolidate() },
        "sep",
        { label: "添加成员", icon: "users", disabled: archived(), onClick: () => addMemberMenu(event.currentTarget) },
        { label: "添加目录", icon: "folder-open", disabled: archived(), onClick: () => dirDialog() },
        { label: "设置", icon: "settings", onClick: () => switchTab("settings") },
      ], "项目操作") }, icon("ellipsis", { size: 16 }));
    mount(P.head, sideToggle(),
      el("div", { class: "proj-title-wrap" },
        el("h1", { class: "proj-title truncate", title: d.description ? `${d.name}\n${d.description}` : d.name }, d.name),
        el("span", { class: "proj-pills" }, statePills())),
      // the members column shows only on wide layouts; elsewhere this opens it as a drawer (status, 打开会话)
      el("button", { class: "btn btn-ghost btn-sm proj-members-btn", type: "button", "aria-label": `成员 ${activeMembers().length}`, title: "成员",
        onclick: () => membersDrawer() }, icon("users", { size: 15 }), el("span", { class: "proj-btn-text" }, String(activeMembers().length))),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "搜索", title: "搜索消息和文档", onclick: () => searchDrawer() }, icon("search", { size: 16 })),
      toggle, more);
  }

  function membersDrawer() {
    const list = members();
    drawer({ title: "成员", description: S.detail.name,
      body: list.length ? el("div", { class: "proj-member-list" }, list.map((m) => memberCard(m))) : el("p", { class: "faint small" }, "还没有成员") });
  }

  function renderBanners() {
    const d = S.detail;
    const out = [];
    if (d.persistent === false || S.persistent === false) out.push(banner("warn", "triangle-alert", "网关数据没有持久化：重启后项目会丢失"));
    if (d.state === "archived") out.push(banner("", "archive", "项目已归档：只能查看。恢复后才能发消息和修改。"));
    if (d.memory?.long && d.state !== "archived") out.push(banner("info", "book-open", "时间线已很长：选一个成员当秘书整理项目记忆", { label: "去设置", onClick: () => switchTab("settings", "memory") }));
    mount(P.banners, out);
    P.banners.hidden = !out.length;
  }

  function banner(tone, glyph, text, action = null) {
    return el("div", { class: `proj-banner ${tone}` }, icon(glyph, { size: 14 }), el("span", { class: "grow" }, text),
      action ? el("button", { class: "btn btn-sm btn-ghost", type: "button", onclick: action.onClick }, action.label) : null);
  }

  function renderTabs() {
    const counts = { docs: S.detail?.docs?.length || 0, settings: 0, chat: 0 };
    mount(P.tabs, M.TABS.map((tab) => el("button", { class: "tab", type: "button", role: "tab", id: `proj-tab-${tab}`, "aria-selected": String(S.tab === tab),
      tabindex: S.tab === tab ? "0" : "-1",
      onclick: () => switchTab(tab),
      onkeydown: (event) => {
        const index = M.TABS.indexOf(tab);
        const next = event.key === "ArrowRight" ? M.TABS[(index + 1) % 3] : event.key === "ArrowLeft" ? M.TABS[(index + 2) % 3] : null;
        if (next) { event.preventDefault(); switchTab(next); P.tabs.querySelector(`#proj-tab-${next}`)?.focus(); }
      } }, M.TAB_LABEL[tab], counts[tab] ? el("span", { class: "count" }, String(counts[tab])) : null)));
    P.panel?.setAttribute("aria-labelledby", `proj-tab-${S.tab}`);
  }

  function switchTab(tab, anchor = null) {
    if (S.tab !== tab) {
      if (S.tab === "chat" && P.input) S.drafts.set(S.pid, P.input.value);
      S.tab = tab;
      if (tab !== "docs") S.doc = narrow() ? null : S.doc;
      setUrl();
      renderTabs();
      renderPanel();
    }
    if (anchor) requestAnimationFrame(() => P.panel?.querySelector(`[data-anchor="${anchor}"]`)?.scrollIntoView({ block: "start" }));
  }

  function renderPanel() {
    if (!P.panel) return;
    P.panel.dataset.tab = S.tab;
    // parts of the tab that is going away must not be drawn into any more
    for (const key of ["stream", "jump", "members", "input", "send", "attach", "composer", "chips", "menu", "notice", "replyBox", "attsBox",
      "docs", "docList", "docView", "frame", "settingsMembers"]) P[key] = null;
    P.docRev = null;
    if (S.tab === "docs") renderDocs();
    else if (S.tab === "settings") renderSettings();
    else renderChat();
  }

  // ------------------------------------------------------------ 群聊
  function renderChat() {
    P.noMembers = !members().length;
    P.stream = el("div", { class: "proj-stream", role: "log", "aria-label": "群聊消息", tabindex: "0" });
    P.jump = el("button", { class: "btn btn-sm proj-jump", type: "button", hidden: true, onclick: () => scrollToEnd(true) }, icon("chevron-down", { size: 14 }), "有新消息");
    P.stream.addEventListener("scroll", () => {
      if (P.stream.scrollTop < 80 && S.hasMore) loadOlder();
      if (nearEnd()) P.jump.hidden = true;
    }, { passive: true });
    P.members = el("aside", { class: "proj-members", "aria-label": "成员" });
    const composer = buildComposer();
    mount(P.panel, el("div", { class: "proj-chat" },
      el("div", { class: "proj-chat-main" }, el("div", { class: "proj-stream-wrap" }, P.stream, P.jump), composer),
      P.members));
    renderMembers();
    if (S.loaded) renderStream({ toEnd: true });
    else mount(P.stream, el("div", { class: "proj-stream-loading" }, el("span", { class: "spinner" }), "读取群聊…"));
  }

  const nearEnd = () => !P.stream || P.stream.scrollHeight - P.stream.scrollTop - P.stream.clientHeight < 80;
  function scrollToEnd(force = false) {
    if (!P.stream) return;
    if (force || nearEnd()) { P.stream.scrollTop = P.stream.scrollHeight; P.jump.hidden = true; }
  }

  function renderStream({ toEnd = false } = {}) {
    if (!P.stream) return;
    const nodes = [];
    if (S.hasMore) nodes.push(el("button", { class: "btn btn-sm btn-ghost proj-older", type: "button", onclick: () => loadOlder() }, "更早的消息"));
    if (P.noMembers) nodes.push(noMembersState());
    else if (!S.messages.length) nodes.push(el("div", { class: "proj-stream-empty" }, icon("message-square", { size: 18 }),
      el("p", {}, "还没有消息。用 @名字 找成员，消息会作为新的一轮送进对方的会话；@所有人 发给每个成员。")));
    let lastDay = "";
    for (const m of S.messages) {
      const day = dayLabel(m.created_at);
      if (day !== lastDay) { nodes.push(el("div", { class: "proj-day" }, el("span", {}, day))); lastDay = day; }
      nodes.push(messageNode(m));
    }
    mount(P.stream, nodes);
    if (toEnd) requestAnimationFrame(() => scrollToEnd(true));
  }

  function appendMessages(list) {
    if (!P.stream) return;
    const stick = nearEnd();
    P.stream.querySelector(".proj-stream-empty")?.remove();
    for (const m of list) {
      const prev = S.messages[S.messages.indexOf(m) - 1];
      if (!prev || dayLabel(prev.created_at) !== dayLabel(m.created_at)) P.stream.append(el("div", { class: "proj-day" }, el("span", {}, dayLabel(m.created_at))));
      P.stream.append(messageNode(m));
    }
    if (stick || list.some((m) => m.sender?.type === "owner")) scrollToEnd(true);
    else P.jump.hidden = false;
  }

  function updateReceipt(m) {
    const node = P.stream?.querySelector(`[data-id="${CSS.escape(m.id)}"]`);
    if (!node) return;
    node.replaceWith(messageNode(m, { openReceipt: !!node.querySelector(".proj-receipt[aria-expanded=true]") }));
  }

  function noMembersState() {
    return el("div", { class: "proj-nomembers" }, emptyState({
      icon: "users", title: "还没有成员",
      text: "把现有会话加进项目，或者在项目目录里新建会话。成员之间可以互相 @，消息会真的作为一轮送进对方的会话。",
      action: archived() ? null : { label: "添加成员", icon: "plus", onClick: () => addMemberMenu(P.stream.querySelector(".proj-nomembers .btn-primary")) },
      secondary: archived() ? null : { label: "添加目录", icon: "folder-open", onClick: () => dirDialog() },
    }));
  }

  function dayLabel(at) {
    const date = new Date(Number(at) * 1000);
    const today = new Date();
    const yesterday = new Date(Date.now() - 86400000);
    if (date.toDateString() === today.toDateString()) return "今天";
    if (date.toDateString() === yesterday.toDateString()) return "昨天";
    return date.toLocaleDateString("zh-CN", { month: "long", day: "numeric", year: date.getFullYear() === today.getFullYear() ? undefined : "numeric" });
  }
  const clock = (at) => new Date(Number(at) * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  const fullTime = (at) => new Date(Number(at) * 1000).toLocaleString("zh-CN");

  function toText(list) {
    if (!list?.length) return "仅记在群聊";
    return list.map((p) => (p.type === "owner" ? "我" : M.partyLabel(p))).join("、");
  }

  function messageNode(m, { openReceipt = false } = {}) {
    if (m.kind === "system" || m.kind === "doc_change") return systemNode(m);
    const mine = m.sender?.type === "owner";
    const toOwner = (m.to || []).some((t) => t.type === "owner");
    const sender = m.sender?.type === "member" ? memberById(m.sender.id) : null;
    const body = String(m.body || "");
    const memo = m.kind === "memory_request";
    const long = !memo && body.length > M.FOLD_CHARS;
    // a memory request is the secretary's tool instructions (ids, function calls): a short line, the text folded away
    const content = memo
      ? el("div", { class: "proj-msg-body" }, el("p", {}, `请 ${toText(m.to)} 整理项目记忆`),
        el("details", { class: "proj-memo-detail faint small" }, el("summary", {}, "给 Agent 的完整说明"), el("p", { class: "mono xs" }, body)))
      : el("div", { class: `proj-msg-body ${long ? "folded" : ""}` }, renderMarkdown(body, { externalImages: false }));
    const unfold = long ? el("button", { class: "btn btn-ghost btn-sm proj-unfold", type: "button", "aria-expanded": "false",
      onclick: (event) => {
        const open = content.classList.toggle("folded") === false;
        event.currentTarget.setAttribute("aria-expanded", String(open));
        event.currentTarget.lastChild.textContent = open ? "收起" : "展开全文";
      } }, icon("chevron-down", { size: 14 }), el("span", {}, "展开全文")) : null;
    const quoted = m.reply_to ? S.messages.find((x) => x.id === m.reply_to) : null;
    const quote = m.reply_to ? el("button", { class: "proj-quote", type: "button", onclick: () => locate(m.reply_to) },
      icon("reply", { size: 12 }), el("span", { class: "truncate" }, quoted ? `${M.partyLabel(quoted.sender)}：${oneLine(quoted.body, 80)}` : "回复一条较早的消息")) : null;
    const menuButton = el("button", { class: "btn btn-ghost btn-icon btn-sm proj-msg-more", type: "button", "aria-label": "消息操作", "aria-haspopup": "menu",
      onclick: (event) => popMenu(event.currentTarget, [
        { label: "回复", icon: "reply", disabled: archived(), onClick: () => replyTo(m) },
        { label: "复制", icon: "copy", onClick: () => copy(body, { label: "已复制" }) },
        m.forwardable ? { label: "仍然送达", icon: "forward", disabled: archived(), onClick: () => forward(m) } : null,
        sender?.session_id ? { label: "在对话页打开发送者会话", icon: "message-square", onClick: () => { location.hash = sessionLink(sender).slice(1); } } : null,
      ].filter(Boolean), "消息操作") }, icon("ellipsis", { size: 15 }));
    const summary = M.deliverySummary(m.deliveries);
    const receiptList = el("ul", { class: "proj-receipt-list", hidden: !openReceipt },
      (m.recipients || []).map((r) => el("li", {}, el("span", { class: `dot ${r.state === "taken" ? "ok" : r.state === "skipped" ? "bad" : r.state === "held" ? "warn" : ""}` }),
        el("span", { class: "strong" }, `@${r.name}`), el("span", { class: "faint" }, M.deliveryStateText(r)))));
    const receipt = summary ? el("div", { class: "proj-receipt-wrap" },
      el("button", { class: `proj-receipt ${summary.tone}`, type: "button", "aria-expanded": String(openReceipt),
        onclick: (event) => { const open = receiptList.hidden; receiptList.hidden = !open; event.currentTarget.setAttribute("aria-expanded", String(open)); } },
      icon(summary.undelivered ? "triangle-alert" : summary.pending ? "clock" : "check", { size: 12 }), summary.text),
      receiptList) : null;
    const stopped = m.hop_stopped ? el("div", { class: "proj-hop" }, icon("triangle-alert", { size: 14 }),
      el("span", { class: "grow" }, "Agent 之间已连续转发 6 次，已停止送达"),
      m.forwardable && !archived() ? el("button", { class: "btn btn-sm", type: "button", onclick: () => forward(m) }, "仍然送达") : null) : null;
    const atts = (m.attachments || []).length ? el("div", { class: "proj-atts" }, m.attachments.map(attachmentChip)) : null;
    const who = mine ? "我" : m.kind === "memory_request" ? "系统" : M.partyLabel(m.sender);
    return el("article", { class: `proj-msg ${mine ? "mine" : ""} ${m.kind === "reply" ? "reply" : ""} ${toOwner && !mine ? "to-me" : ""} ${m.kind === "memory_request" ? "memo" : ""}`,
      dataset: { id: m.id }, "aria-label": `${who} ${clock(m.created_at)}` },
    el("div", { class: "proj-msg-head" },
      sender ? kindMark(sender.kind, { label: kindLabel(sender.kind) }) : mine ? el("span", { class: "proj-avatar me", "aria-hidden": "true" }, "我")
        : el("span", { class: "proj-avatar", "aria-hidden": "true" }, icon(m.kind === "memory_request" ? "book-open" : "bot", { size: 13 })),
      el("span", { class: "proj-msg-from" }, who),
      el("span", { class: "proj-msg-to truncate" }, "→ ", toText(m.to)),
      m.kind === "reply" ? el("span", { class: "proj-tag", title: "这一轮结束时 Agent 的最后回答，自动贴进群聊" }, "本轮回答") : null,
      m.kind === "memory_request" ? el("span", { class: "proj-tag" }, "整理记忆请求") : null,
      el("time", { class: "proj-msg-time", datetime: new Date(Number(m.created_at) * 1000).toISOString(), title: fullTime(m.created_at) }, clock(m.created_at)),
      menuButton),
    quote, content, unfold, atts, stopped, receipt);
  }

  function systemNode(m) {
    const author = m.sender?.type === "owner" ? "我" : m.sender?.type === "member" ? M.partyLabel(m.sender) : "";
    const isDoc = m.kind === "doc_change";
    const text = isDoc && author ? `${author} ${m.body}` : m.body;
    const docSlug = isDoc && m.doc && m.event !== "doc_deleted" ? m.doc : null;
    const diff = m.diff && (m.diff.added?.length || m.diff.removed?.length) ? m.diff : null;
    const diffBox = diff ? el("div", { class: "proj-diff" },
      (diff.removed || []).map((line) => el("div", { class: "del" }, el("span", { "aria-hidden": "true" }, "−"), el("span", { class: "sr-only" }, "删去："), line)),
      (diff.added || []).map((line) => el("div", { class: "add" }, el("span", { "aria-hidden": "true" }, "+"), el("span", { class: "sr-only" }, "加入："), line)),
      diff.more ? el("div", { class: "faint" }, `还有 ${diff.more} 行变化`) : null) : null;
    const node = el("div", { class: `proj-sys ${isDoc ? "doc" : ""}`, dataset: { id: m.id } },
      el("div", { class: "proj-sys-line" },
        icon(isDoc ? "file-text" : m.event === "paused" ? "pause" : m.event === "joined" ? "users" : "info", { size: 13 }),
        el("span", { class: "grow" }, text),
        docSlug ? el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openDoc(docSlug) }, "打开") : null,
        el("time", { class: "faint", title: fullTime(m.created_at) }, clock(m.created_at))));
    if (diffBox) {
      // the memory's changes show expanded (§9.2); other documents' revisions stay one line
      node.append(m.doc === M.MEMORY_SLUG ? diffBox : el("details", {}, el("summary", {}, "查看改动"), diffBox));
    }
    return node;
  }

  function attachmentChip(a) {
    const name = a.name || String(a.path || "").split(/[\\/]/).pop() || "文件";
    const where = `${deviceLabel(a.device_id)}:${a.path}`;
    const d = deviceOf(a.device_id);
    const url = api.fileDownloadUrl ? api.fileDownloadUrl(local && d?.self ? null : a.device_id, a.path) : null;
    const inner = [icon("file", { size: 13 }), el("span", { class: "truncate" }, name), a.size ? el("span", { class: "faint xs" }, `${Math.ceil(a.size / 1024)} KB`) : null];
    return url ? el("a", { class: "proj-att", href: url, download: name, title: `${where}（点击下载）`, rel: "noopener" }, inner)
      : el("span", { class: "proj-att", title: where }, inner, el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "复制路径", onclick: () => copy(a.path) }, icon("copy", { size: 12 })));
  }

  function oneLine(text, max) {
    const value = String(text || "").replace(/\s+/g, " ").trim();
    return value.length > max ? `${value.slice(0, max)}…` : value;
  }

  async function forward(m) {
    const answer = await projects.forward(S.pid, m.id);
    if (answer?.error) { fail(answer); return; }
    Object.assign(m, answer.message || {});
    updateReceipt(m);
    toast("已送达，按我发的消息处理", { timeout: 2400 });
  }

  // ------------------------------------------------------------ composer and @ menu
  function buildComposer() {
    P.notice = el("div", { class: "proj-composer-notice", hidden: true });
    P.replyBox = el("div", { class: "proj-replying", hidden: true });
    P.chips = el("div", { class: "proj-to", "aria-label": "收件人", role: "group" });
    P.attsBox = el("div", { class: "proj-atts proj-atts-draft", hidden: true });
    P.menuId = `proj-mention-${Math.random().toString(36).slice(2, 8)}`;
    P.menu = el("div", { class: "proj-mention", id: P.menuId, role: "listbox", "aria-label": "选择成员", hidden: true });
    P.input = el("textarea", { class: "proj-input", rows: "1", placeholder: "发消息，用 @名字 找成员", "aria-label": "消息",
      role: "combobox", "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": P.menuId, "aria-haspopup": "listbox" });
    P.send = el("button", { class: "btn btn-primary btn-icon btn-sm proj-send", type: "button", "aria-label": "发送", title: "发送（Enter）", onclick: () => sendMessage() }, icon("send", { size: 15 }));
    P.attach = el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "引用设备上的文件", title: "引用项目目录里的文件", onclick: () => attachDialog() }, icon("paperclip", { size: 15 }));
    P.composer = el("div", { class: "proj-composer" }, P.input, el("div", { class: "proj-composer-actions" }, P.attach, P.send));
    const wrap = el("div", { class: "proj-composer-wrap" }, P.notice, P.replyBox, P.chips, P.attsBox, P.menu, P.composer);
    P.input.value = S.drafts.get(S.pid) || "";
    P.input.addEventListener("input", () => { P.typed = true; autosize(); renderChips(); mentionUpdate(); });
    P.input.addEventListener("click", () => mentionUpdate());
    P.input.addEventListener("blur", () => setTimeout(() => mentionClose(), 120));
    P.input.addEventListener("keydown", onComposerKey);
    P.prefill = null;
    P.typed = !!P.input.value;   // a kept draft is the owner's
    renderComposerState();
    renderChips();
    requestAnimationFrame(autosize);
    return wrap;
  }

  // one active member (the secretary aside): the composer starts addressed to them (§6.1); the prefill follows the
  // member list (and the secretary) for as long as the owner has not typed
  function refreshPrefill() {
    if (!P.input) return;
    const only = archived() ? null : M.defaultRecipients(S.detail?.members, S.detail?.settings?.memory?.member_id);
    const want = only ? `@${only} ` : "";
    const untouched = P.input.value === (P.prefill || "") && !P.typed;
    if (!untouched || P.input.value === want) return;
    P.input.value = want;
    P.prefill = want || null;
    renderChips();
    autosize();
  }

  function autosize() {
    if (!P.input) return;
    P.input.style.height = "auto";
    P.input.style.height = `${Math.min(P.input.scrollHeight, 220)}px`;
  }

  function renderComposerState() {
    if (!P.input) return;
    refreshPrefill();
    P.input.disabled = archived();
    P.send.disabled = archived();
    P.attach.disabled = archived();
    P.composer.closest(".proj-composer-wrap").hidden = !members().length && !S.messages.length;
    let notice = null;
    if (archived()) notice = [icon("archive", { size: 14 }), el("span", { class: "grow" }, "项目已归档：只能查看")];
    else if (paused()) notice = [icon("pause", { size: 14 }), el("span", { class: "grow" }, "项目已暂停：消息只记录，不会送达",
      S.detail.held ? el("span", { class: "faint" }, ` · 暂停期间有 ${S.detail.held} 条未送达`) : null),
    el("button", { class: "btn btn-sm", type: "button", onclick: () => resumeDialog() }, "恢复")];
    P.notice.hidden = !notice;
    mount(P.notice, notice);
    P.notice.classList.toggle("warn", !!notice && paused());
  }

  function parsed() { return M.parseMentions(P.input?.value || "", activeMembers()); }

  function renderChips() {
    if (!P.chips) return;
    const result = parsed();
    const chips = [];
    if (result.all) {
      const n = activeMembers().length;
      chips.push(chip(`@所有人`, `将发给 ${n} 个成员`, () => removeAt("all")));
    }
    for (const name of result.all ? [] : result.names) {
      const m = activeMembers().find((x) => x.name.toLowerCase() === name.toLowerCase());
      chips.push(chip(`@${name}`, m ? `${kindShort(m.kind)} · ${m.device}${m.online === false ? " · 离线" : ""}` : "", () => removeAt(name)));
    }
    if (!chips.length) chips.push(el("span", { class: "proj-chip muted", title: "没有 @任何成员：这条消息只记在群聊里，不会送进任何会话" }, icon("message-square", { size: 12 }), "仅记在群聊"));
    mount(P.chips, el("span", { class: "proj-to-label faint" }, "发给"), chips);
  }

  function chip(label, title, onRemove) {
    return el("span", { class: "proj-chip", title }, label, title && label === "@所有人" ? el("span", { class: "faint" }, ` · ${title}`) : null,
      el("button", { class: "proj-chip-x", type: "button", "aria-label": `去掉 ${label}`, onclick: onRemove }, icon("x", { size: 11 })));
  }

  function removeAt(name) {
    P.input.value = M.removeMention(P.input.value, name);
    renderChips(); autosize(); P.input.focus();
  }

  // the @ menu (§12.5)
  let mention = null;
  function mentionItems(query) {
    const q = String(query || "").toLowerCase();
    const list = activeMembers().filter((m) => !q || m.name.toLowerCase().includes(q))
      .sort((a, b) => (b.name.toLowerCase().startsWith(q)) - (a.name.toLowerCase().startsWith(q)));
    const all = !q || "所有人".includes(q) || "all".startsWith(q) ? [{ all: true, name: "所有人" }] : [];
    return [...all, ...list];
  }
  function mentionUpdate() {
    if (!P.input || P.input.disabled) return;
    const state = M.mentionState(P.input.value, P.input.selectionStart);
    if (!state) { mentionClose(); return; }
    const items = mentionItems(state.query);
    if (!items.length) { mentionClose(); return; }
    const keep = mention && mention.state.start === state.start ? Math.min(mention.index, items.length - 1) : 0;
    mention = { state, items, index: keep };
    renderMention();
  }
  function renderMention() {
    const { items, index } = mention;
    mount(P.menu, items.map((item, i) => el("div", {
      class: `proj-mention-item ${i === index ? "active" : ""}`, role: "option", id: `${P.menuId}-${i}`, "aria-selected": String(i === index),
      onmousedown: (event) => { event.preventDefault(); pickMention(i); },
    },
    item.all ? el("span", { class: "proj-avatar" }, icon("users", { size: 13 })) : kindMark(item.kind),
    el("span", { class: "proj-mention-name" }, item.all ? "所有人" : item.name),
    el("span", { class: "proj-mention-sub truncate" }, item.all ? `发给 ${activeMembers().length} 个成员` : `${kindShort(item.kind)} · ${item.device}`),
    item.all ? null : el("span", { class: `dot ${item.online === false ? "" : "ok"}`, title: item.online === false ? "离线" : "在线" }))));
    P.menu.hidden = false;
    P.input.setAttribute("aria-expanded", "true");
    P.input.setAttribute("aria-activedescendant", `${P.menuId}-${index}`);
    P.menu.querySelector(".active")?.scrollIntoView({ block: "nearest" });
  }
  function mentionClose() {
    mention = null;
    if (!P.menu) return;
    P.menu.hidden = true;
    P.input?.setAttribute("aria-expanded", "false");
    P.input?.removeAttribute("aria-activedescendant");
  }
  function pickMention(i) {
    const item = mention?.items[i];
    if (!item) return;
    const { text, caret } = M.insertMention(P.input.value, mention.state, item.all ? "所有人" : item.name);
    P.input.value = text;
    P.input.setSelectionRange(caret, caret);
    mentionClose();
    renderChips(); autosize();
    P.input.focus();
  }

  function onComposerKey(event) {
    if (mention && !P.menu.hidden) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const n = mention.items.length;
        mention.index = (mention.index + (event.key === "ArrowDown" ? 1 : n - 1)) % n;
        renderMention();
        return;
      }
      if ((event.key === "Enter" || event.key === "Tab") && !event.isComposing) { event.preventDefault(); pickMention(mention.index); return; }
      if (event.key === "Escape") { event.preventDefault(); mentionClose(); return; }
    }
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      sendMessage();
    }
  }

  function replyTo(m) {
    if (S.tab !== "chat") switchTab("chat");
    S.reply = m;
    if (m.sender?.type === "member" && P.input && !M.parseMentions(P.input.value, activeMembers()).names.includes(m.sender.name)) {
      const member = memberById(m.sender.id);
      if (member && member.state === "active") P.input.value = `@${member.name} ${P.input.value.replace(/^\s+/, "")}`;
    }
    renderReply(); renderChips(); autosize();
    P.input?.focus();
  }
  function renderReply() {
    if (!P.replyBox) return;
    const m = S.reply;
    P.replyBox.hidden = !m;
    mount(P.replyBox, m ? [icon("reply", { size: 13 }), el("span", { class: "truncate grow" }, `回复 ${M.partyLabel(m.sender)}：${oneLine(m.body, 60)}`),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "取消回复", onclick: () => { S.reply = null; renderReply(); } }, icon("x", { size: 13 }))] : null);
  }

  function renderDraftAtts() {
    if (!P.attsBox) return;
    P.attsBox.hidden = !S.attachments.length;
    mount(P.attsBox, S.attachments.map((a, i) => el("span", { class: "proj-att", title: `${deviceLabel(a.device_id)}:${a.path}` }, icon("file", { size: 13 }),
      el("span", { class: "truncate" }, a.path.split(/[\\/]/).pop()),
      el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "去掉这个文件", onclick: () => { S.attachments.splice(i, 1); renderDraftAtts(); } }, icon("x", { size: 12 })))));
  }

  let sending = false;
  async function sendMessage() {
    if (sending || !P.input || archived()) return;
    const body = P.input.value.trim();
    if (!body) return;
    if (M.utf8Bytes(body) > M.MAX_BODY_BYTES) { toast("消息太长：最多 16 KB（中文约 5000 字）", { type: "warn" }); return; }
    const to = M.recipientsFor(parsed(), activeMembers());
    sending = true;
    P.send.disabled = true;
    const payload = { body, to };
    if (S.reply) payload.reply_to = S.reply.id;
    if (S.attachments.length) payload.attachments = S.attachments.map(({ device_id, path }) => ({ device_id, path }));
    const answer = await projects.send(S.pid, payload);
    sending = false;
    P.send.disabled = archived();
    if (answer?.error) { fail(answer, "没有发出"); return; }
    P.input.value = "";
    P.typed = false; P.prefill = null;
    S.drafts.set(S.pid, "");
    S.reply = null; S.attachments = [];
    renderReply(); renderDraftAtts(); renderChips(); autosize();
    if (answer.message && !S.messages.some((m) => m.id === answer.message.id)) {
      S.messages = M.mergeMessages(S.messages, [answer.message]);
      P.stream?.querySelector(".proj-stream-empty")?.remove();
      appendMessages([answer.message]);
    }
    if (paused()) toast("项目已暂停：消息已记录，恢复后可以送达", { type: "info" });
  }

  // ------------------------------------------------------------ members (§12.3)
  function renderMembers() {
    if (P.members) {
      const list = members();
      mount(P.members, el("div", { class: "proj-members-head" }, el("h2", {}, "成员", el("span", { class: "count faint" }, ` ${activeMembers().length}`)),
        archived() ? null : el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "添加成员", title: "添加成员",
          onclick: (event) => addMemberMenu(event.currentTarget) }, icon("plus", { size: 15 }))),
      list.length ? el("div", { class: "proj-member-list" }, list.map((m) => memberCard(m))) : el("p", { class: "faint small proj-members-none" }, "还没有成员"));
    }
    if (S.tab === "settings" && P.settingsMembers) mount(P.settingsMembers, memberRows());
  }

  function memberCard(m, { manage = false } = {}) {
    const access = M.memberAccessLabel(m);
    const status = M.memberStatus(m);
    const missing = m.state === "missing";
    const link = missing ? null : sessionLink(m);
    const retryable = m.state === "missing" || (m.access === "pending" && ["too_many_runs", "device_offline", "device_error", "prompt_library_unsupported",
      "prompt_library_unavailable", "prompt_preset_missing"].includes(m.access_reason));
    const accessTitle = access.detail && m.access === "ask" && m.access_reason === "permission_disabled"
      ? `「${m.device}」不允许远程完全信任（agents.allow_full_remote 关闭），项目轮次在这台设备上需要审批。` : access.detail;
    const waiting = m.status?.waiting;
    return el("div", { class: `proj-member ${m.state}`, dataset: { id: m.id } },
      el("div", { class: "proj-member-top" },
        kindMark(m.kind, { label: kindLabel(m.kind) }),
        el("span", { class: "proj-member-name truncate" }, m.name),
        el("span", { class: `dot ${m.online === false ? "" : "ok"}`, role: "img", "aria-label": m.online === false ? "离线" : "在线", title: m.online === false ? "设备离线" : "设备在线" })),
      el("div", { class: "proj-member-sub truncate" }, [kindShort(m.kind), m.model, m.device].filter(Boolean).join(" · ")),
      el("div", { class: "proj-member-tags" },
        el("span", { class: `pill ${access.tone} plain`, title: accessTitle || null }, access.label),
        access.detail ? el("span", { class: "faint xs proj-member-why truncate", title: accessTitle || null }, access.detail) : null),
      missing ? el("div", { class: "proj-member-status" }, "设备上已没有这个会话：重新创建会在同一个目录开一个新会话") : el("div", { class: `proj-member-status ${waiting ? "waiting" : ""}` }, status.join(" · ")),
      el("div", { class: "proj-member-actions" },
        link ? el("a", { class: "btn btn-ghost btn-sm", href: link }, waiting === "approval" ? "去审批" : waiting === "question" ? "去回答" : "打开会话", icon("arrow-up-right", { size: 13 })) : null,
        retryable && !archived() ? el("button", { class: "btn btn-sm", type: "button", onclick: (event) => retryMember(m, event.currentTarget) }, m.state === "missing" ? "重新创建" : "重试") : null,
        manage && !archived() ? el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => memberEditDialog(m) }, icon("pencil", { size: 13 }), "编辑") : null,
        manage ? el("button", { class: "btn btn-ghost btn-sm proj-danger", type: "button", onclick: () => removeMember(m) }, "移出") : null));
  }

  async function retryMember(m, button) {
    button.disabled = true;
    button.prepend(el("span", { class: "spinner" }));
    const answer = await projects.memberUpdate(S.pid, m.id, { retry: true });
    button.disabled = false;
    button.querySelector(".spinner")?.remove();
    if (answer?.error) { fail(answer, "没有成功"); return; }
    toast(m.state === "missing" ? "已重新创建" : "已重试", { timeout: 2000 });
    refreshDetail();
  }

  async function removeMember(m) {
    const ok = await confirmDialog({ title: `把 @${m.name} 移出项目？`, message: "会话本身不会删除，只是不再收到项目消息、不再以项目设置运行。", confirmLabel: "移出", danger: true });
    if (!ok) return;
    const answer = await projects.memberRemove(S.pid, m.id);
    if (answer?.error) { fail(answer); return; }
    toast(`已移出 @${m.name}`, { timeout: 2000 });
    refreshDetail();
  }

  async function memberEditDialog(m) {
    const taken = members().filter((x) => x.id !== m.id).map((x) => x.name);
    const name = el("input", { class: "input", value: m.name, maxlength: "32", "aria-describedby": "proj-me-name-hint" });
    const hint = el("span", { class: "hint", id: "proj-me-name-hint" }, "群聊里用 @名字 找它，也是会话的别名");
    const prompt = el("textarea", { class: "textarea", rows: "6", maxlength: "4000", placeholder: "这个成员在项目里负责什么" });
    prompt.value = m.prompt || "";
    const sources = await devices();
    const current = deviceOf(m.device_id) || { gid: m.device_id, online: false, name: m.device };
    const picker = runtimePicker(sources.length ? sources : [current], { fixed: m, device: m.device_id, kind: m.kind, model: m.model });
    name.addEventListener("input", () => { const problem = M.memberNameProblem(name.value, taken); hint.textContent = problem || "群聊里用 @名字 找它，也是会话的别名"; hint.classList.toggle("error-text", !!problem); name.setAttribute("aria-invalid", String(!!problem)); });
    modal({
      title: `编辑成员 @${m.name}`, size: "lg",
      body: el("div", { class: "stack lg" }, picker.node,
        el("p", { class: "hint" }, "现有成员保留运行设备、CLI/API 提供方和目录。更换执行位置须明确新建成员；已选 CLI 模型可在下一轮更改。"),
        el("div", { class: "field" }, el("label", {}, "名称"), name, hint),
        el("div", { class: "field" }, el("label", {}, "成员提示词", el("span", { class: "optional" }, "可选")), prompt,
          el("span", { class: "hint" }, "写进这个会话的系统提示词；改动在它下一轮生效"))),
      actions: [{ label: "取消" }, { label: "保存", variant: "primary", onClick: async () => {
        const problem = M.memberNameProblem(name.value, taken);
        if (problem) { name.focus(); return false; }
        const body = {};
        if (name.value.trim().replace(/^@/, "") !== m.name) body.name = name.value.trim();
        if (prompt.value !== (m.prompt || "")) body.prompt = prompt.value;
        const selected = picker.value();
        if (selected?.changedModel) body.model = selected.model;
        if (selected?.changedPreset) body.preset = selected.preset;
        if (!Object.keys(body).length) return true;
        const answer = await projects.memberUpdate(S.pid, m.id, body);
        if (answer?.error) { fail(answer); return false; }
        if (["model", "preset"].some(key => key in body && answer.member?.[key] !== body[key])) {
          toast("当前网关还不能保存成员模型或预设，请升级网关", { type: "warn" });
          refreshDetail(); return false;
        }
        toast("已保存", { timeout: 1600 });
        refreshDetail();
        return true;
      } }],
    });
  }

  function addMemberMenu(anchor) {
    if (archived()) return;
    popMenu(anchor || P.head, [
      { label: "现有会话", desc: "把某台设备上已有的会话加进项目", icon: "message-square", onClick: () => joinDialog() },
      { label: "新建会话", desc: "在项目目录里开一个新会话", icon: "plus", onClick: () => openDialog() },
    ], "添加成员");
  }

  /** A device <select> of the network: offline / unusable devices disabled, 需要审批 marked once agent_info says so. */
  function deviceSelect(list, { value = null, onChange } = {}) {
    const select = el("select", { class: "select" }, list.map((d) => el("option", { value: d.gid, disabled: !d.online, selected: d.gid === value },
      `${d.self ? `本机（${d.name}）` : d.name}${d.online ? "" : ` · ${d.hint || "离线"}`}`)));
    select.addEventListener("change", () => onChange?.(select.value));
    for (const d of list) {
      if (!d.online) continue;
      agentInfo(d.gid).then((info) => {
        if (info.policy?.full === false) {
          const option = [...select.options].find((o) => o.value === d.gid);
          if (option && !option.textContent.includes("需要审批")) option.textContent += ` · 需要审批（${info.policy.full_reason || "不允许远程完全信任"}）`;
        }
      });
    }
    return select;
  }

  async function joinDialog() {
    const list = await devices({ force: true });
    if (!list.some((d) => d.online)) { toast("现在没有在线、能运行 Agent 的设备", { type: "warn" }); return; }
    const taken = members().map((m) => m.name);
    const first = list.find((d) => d.online);
    let chosen = null, device = first.gid;
    const sessionsBox = el("div", { class: "proj-pick-list", role: "listbox", "aria-label": "会话" });
    const name = el("input", { class: "input", maxlength: "32", placeholder: "例如 后端" });
    const nameHint = el("span", { class: "hint" }, "项目里用 @名字 找它，界面只显示这个名字");
    const prompt = el("textarea", { class: "textarea", rows: "4", maxlength: "4000", placeholder: "这个成员在项目里负责什么（可选）" });
    const policyNote = el("p", { class: "small muted", hidden: true });
    const loadSessions = async () => {
      chosen = null;
      mount(sessionsBox, skeletonRows(3));
      const d = deviceOf(device);
      const [sessions, info] = await Promise.all([callOp(api, "agent_sessions", {}, d.call).then((r) => (Array.isArray(r) ? r : r.sessions || []), (e) => ({ error: e.message })), agentInfo(device)]);
      policyNote.hidden = info.policy?.full !== false;
      policyNote.textContent = info.policy?.full === false ? `「${d.name}」不允许远程完全信任，项目轮次在这台设备上需要审批（不会替你改这个设置）。` : "";
      if (sessions.error) { mount(sessionsBox, el("p", { class: "faint small" }, `读不到会话：${sessions.error}`)); return; }
      const shown = sessions.filter((s) => !s.hidden).sort((a, b) => (Number(b.updated_at) || 0) - (Number(a.updated_at) || 0)).slice(0, 200);
      if (!shown.length) { mount(sessionsBox, el("p", { class: "faint small" }, "这台设备上还没有会话。可以改用「新建会话」。")); return; }
      const groups = new Map();
      for (const s of shown) { if (!groups.has(s.kind)) groups.set(s.kind, []); groups.get(s.kind).push(s); }
      // a listbox of groups (one per agent); one tab stop, ↑↓ / Home / End move between the sessions
      mount(sessionsBox, [...groups.entries()].map(([kind, rows]) => el("div", { role: "group", "aria-label": kindLabel(kind) },
        el("div", { class: "proj-pick-group", "aria-hidden": "true" }, kindMark(kind), kindLabel(kind)),
        rows.map((s) => {
          const inProject = s.project && s.project.id;
          const title = s.alias || s.title || "（无标题）";
          return el("button", { class: "proj-pick", type: "button", role: "option", "aria-selected": "false", "aria-disabled": inProject ? "true" : null, disabled: !!inProject, tabindex: "-1",
            title: inProject ? `已在项目「${s.project.name}」里` : s.cwd || "",
            onclick: (event) => {
              chosen = s;
              for (const b of sessionsBox.querySelectorAll(".proj-pick")) b.setAttribute("aria-selected", String(b === event.currentTarget));
              if (!name.dataset.edited) name.value = M.memberNameFrom(s.alias || s.title, taken);
            } },
          el("span", { class: "proj-pick-title truncate" }, title),
          el("span", { class: "proj-pick-sub truncate" }, inProject ? `已在项目「${s.project.name}」里` : `${shortPath(s.cwd) || "—"} · ${relTime(s.updated_at)}`));
        }))));
      const firstPick = sessionsBox.querySelector(".proj-pick:not(:disabled)");
      if (firstPick) firstPick.tabIndex = 0;
    };
    sessionsBox.addEventListener("keydown", (event) => {
      const picks = [...sessionsBox.querySelectorAll(".proj-pick:not(:disabled)")];
      const at = picks.indexOf(document.activeElement);
      const next = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: picks.length - 1 }[event.key];
      if (next === undefined || !picks.length) return;
      event.preventDefault();
      const target = picks[Math.max(0, Math.min(picks.length - 1, next))];
      for (const b of picks) b.tabIndex = b === target ? 0 : -1;
      target.focus();
    });
    name.addEventListener("input", () => { name.dataset.edited = "1"; const problem = M.memberNameProblem(name.value, taken); nameHint.textContent = problem || "项目里用 @名字 找它，界面只显示这个名字"; nameHint.classList.toggle("error-text", !!problem); });
    const select = deviceSelect(list, { value: device, onChange: (v) => { device = v; loadSessions(); } });
    loadSessions();
    modal({
      title: "添加成员：现有会话", size: "lg",
      body: el("div", { class: "stack lg" },
        el("div", { class: "field" }, el("label", {}, "设备"), select, policyNote),
        el("div", { class: "field" }, el("label", {}, "会话"), sessionsBox),
        el("div", { class: "field" }, el("label", {}, "成员名称"), name, nameHint),
        el("div", { class: "field" }, el("label", {}, "成员提示词", el("span", { class: "optional" }, "可选")), prompt),
        el("p", { class: "proj-confirm-note small" }, icon("info", { size: 14 }), S.detail.settings?.full_access
          ? "加入后这个会话会按项目设置以完全信任运行；正在运行的这一轮结束后会重新启动它"
          : "加入后这个会话按项目设置运行；正在运行的这一轮结束后会重新启动它")),
      actions: [{ label: "取消" }, { label: "加入项目", variant: "primary", onClick: async () => {
        if (!chosen) { toast("先选一个会话", { type: "warn" }); return false; }
        const problem = M.memberNameProblem(name.value, taken);
        if (problem) { toast(problem, { type: "warn" }); name.focus(); return false; }
        const answer = await projects.memberAdd(S.pid, { device_id: device, kind: chosen.kind, session_id: chosen.id, name: name.value.trim().replace(/^@/, ""), prompt: prompt.value });
        if (answer?.error) {
          fail({ ...answer, error: answer.code === "in_other_project" && answer.project?.name ? `这个会话已经在项目「${answer.project.name}」里` : answer.code === "agents_remote_off" ? "这台设备关闭了远程使用 Agent，不能当项目成员" : answer.error }, "没有加入");
          return false;
        }
        afterMemberAdded(answer.member);
        return true;
      } }],
    });
  }

  function afterMemberAdded(member) {
    if (!member) { refreshDetail(); return; }
    const reason = member.access_reason;
    if (reason === "device_offline") toast(`已添加 @${member.name}：设备离线，上线后加入`, { type: "info" });
    else if (reason === "prompt_library_unsupported") toast(`已保存 @${member.name}，运行设备更新后才能使用所选网关预设`, { type: "warn" });
    else if (reason === "too_many_runs") toast(`已添加 @${member.name}：设备上的对话已满，稍后在成员卡片上点「重试」`, { type: "warn", timeout: 6000 });
    else toast(`已添加 @${member.name}`, { timeout: 2000 });
    refreshDetail();
  }

  // Same scope and catalogue rules as 对话: search does not treat static hints as model availability.
  function runtimePicker(list, { fixed, device, kind, model, onDevice = () => {} } = {}) {
    let seq = 0, searching = 0, ready = [];
    const field = (label, control) => el("label", { class: "field" }, el("span", { class: "field-label" }, label), control);
    const on = gid => list.some(d => d.gid === gid && d.online);
    const usable = row => row.installed && (!row.login || row.login === "ok");
    const apiReady = row => usable(row) && isApiKind(row.kind) &&
      (row.source === "gateway_model" || row.kind.startsWith("api:gw."));
    const view = el("select", { class: "select", "aria-label": "查找方式", disabled: !!fixed },
      el("option", { value: "model" }, "按模型"), el("option", { value: "device", selected: !!fixed }, "按设备找"));
    const type = el("select", { class: "select", "aria-label": "成员类型", disabled: !!fixed },
      el("option", { value: "cli" }, "CLI Agent"), el("option", { value: "api", selected: isApiKind(kind) }, "API 模型"));
    const host = el("select", { class: "select", "aria-label": "运行设备", disabled: !!fixed }, list.map(d =>
      el("option", { value: d.gid, selected: d.gid === device, disabled: !d.online && d.gid !== device }, d.name + (d.online ? "" : " · 离线"))));
    if (fixed && !list.some(d => d.gid === device)) host.append(el("option", { value: device, selected: true }, fixed.device + " · 不可用"));
    const engines = el("select", { class: "select", "aria-label": "CLI 或 API 模型", disabled: !!fixed });
    const variants = el("select", { class: "select", "aria-label": "CLI 账号模型" });
    const variantRow = field("CLI 账号模型", variants);
    const presets = el("select", { class: "select", "aria-label": "成员提示词预设" });
    const presetRow = field("网关提示词预设", presets);
    presetRow.hidden = true;
    api.promptLibrary?.("gateway", "read").then(view => {
      if (!view?.revision || !Array.isArray(view.presets)) return;
      const current = fixed?.preset || "default";
      mount(presets, view.presets.map(p => el("option", { value: p.id, selected: p.id === current }, p.name || p.id)));
      if (!view.presets.some(p => p.id === current)) {
        presets.append(el("option", { value: current, selected: true, disabled: true }, "旧预设不可用，请选择其他预设"));
      }
      presetRow.hidden = false;
    }).catch(() => {});
    const query = el("input", { class: "input", type: "search", "aria-label": "模型名称", placeholder: "输入模型名称" });
    const results = el("div", { class: "stack", role: "status" });
    const find = el("button", { class: "btn btn-sm", type: "button" }, "查找支持的设备");
    const search = el("div", { class: "stack" }, el("div", { class: "row wrap" }, query, find), results);
    const note = el("p", { class: "hint", role: "status" });
    const node = el("div", { class: "stack" },
      fixed ? null : el("div", { class: "proj-form-grid" }, field("查找方式", view), field("成员类型", type)),
      search, el("div", { class: "proj-form-grid" }, field("运行设备", host), field("CLI / API 模型", engines)), variantRow, presetRow, note);
    async function models(old = "") {
      const k = engines.value, h = host.value, token = ++seq;
      variantRow.hidden = type.value === "api";
      variants.disabled = true;
      mount(variants, el("option", { value: old }, old || "读取中…"));
      if (type.value === "api" || !k || !on(h)) return;
      let catalog = null;
      try { catalog = verifiedCliModels(await callOp(api, "agent_models", { kind: k }, callDevice(h))); } catch { /* preserve existing model */ }
      if (token !== seq) return;
      const choices = (catalog || []).slice(0, 150);
      mount(variants, el("option", { value: "" }, "CLI 默认模型"), choices.map(c =>
        el("option", { value: c.id }, c.label || c.id)));
      if (old && !choices.some(c => c.id === old)) variants.append(el("option", { value: old }, old + " · 保留原设置（暂未核验）"));
      variants.value = old;
      variants.disabled = !choices.length;
      note.textContent = !catalog ? "暂未核验该 CLI 账号的模型目录。可用 CLI 默认值，或保留已有设置。"
        : "项目只使用所选设备上这个 CLI 账号的模型。";
    }
    async function refresh(wanted = "", wantedModel = "") {
      const h = host.value, mode = type.value, token = ++seq;
      mount(engines, el("option", { value: "" }, "读取中…"));
      variants.disabled = true;
      ready = [];
      const info = on(h) ? await agentInfo(h) : {};
      if (token !== seq) return;
      onDevice(h, info);
      ready = (info.agents || []).filter(row => mode === "api" ? apiReady(row) : usable(row) && !isApiKind(row.kind));
      mount(engines, el("option", { value: "" }, ready.length ? "请选择" : "此设备没有已就绪的选项"), ready.map(row =>
        el("option", { value: row.kind }, mode === "api" ? (row.label || row.model || row.kind) + " · 网关提供" : kindLabel(row.kind, row))));
      if (fixed && wanted && !ready.some(r => r.kind === wanted)) engines.append(el("option", { value: wanted }, kindLabel(wanted) + " · 保留现有配置"));
      engines.value = wanted && [...engines.options].some(o => o.value === wanted) ? wanted : ready[0]?.kind || "";
      if (mode === "api") note.textContent = "API 由中心化网关提供；运行设备负责成员会话，和目录所在设备是两个选择。";
      await models(wantedModel);
    }
    find.onclick = async () => {
      const name = query.value.trim().toLowerCase();
      if (!name) { query.focus(); return; }
      const ticket = ++searching, mode = type.value, eligible = list.filter(d => d.online);
      const wanted = eligible.slice(0, 8), matches = [];
      const contains = (id, label) => (id + " " + (label || "")).toLowerCase().includes(name);
      find.disabled = true;
      mount(results, "查询在线设备的模型目录…");
      for (let i = 0; i < wanted.length && ticket === searching && node.isConnected; i += 3) {
        await Promise.all(wanted.slice(i, i + 3).map(async d => {
          const info = await agentInfo(d.gid);
          const rows = (info.agents || []).filter(r => mode === "api" ? apiReady(r) : usable(r) && !isApiKind(r.kind));
          for (const row of rows.slice(0, mode === "api" ? 80 : 3)) {
            if (ticket !== searching || !node.isConnected) return;
            if (mode === "api") {
              if (contains(row.model || row.kind, row.label)) matches.push({ d, row, model: "" });
              continue;
            }
            const values = await callOp(api, "agent_models", { kind: row.kind }, callDevice(d.gid)).catch(() => null);
            for (const m of (verifiedCliModels(values) || []).filter(m => contains(m.id, m.label)).slice(0, 8))
              matches.push({ d, row, model: m.id, label: m.label });
          }
        }));
      }
      if (ticket !== searching || !node.isConnected) return;
      find.disabled = false;
      mount(results, matches.length ? matches.slice(0, 24).map(x =>
        el("button", { type: "button", class: "btn btn-sm", onclick: () => {
          host.value = x.d.gid; refresh(x.row.kind, x.model);
        } }, [x.label || x.model || x.row.label || x.row.model, kindLabel(x.row.kind, x.row), x.d.name].filter(Boolean).join(" · ")))
        : el("p", { class: "hint" }, "已核验的在线设备没有找到该模型。只查询部分在线设备和已登录 CLI，可改用按设备找。"));
    };
    function show() { search.hidden = !!fixed || view.value !== "model"; }
    function clearSearch() { searching += 1; find.disabled = false; mount(results); }
    view.onchange = () => { clearSearch(); show(); };
    type.onchange = () => { clearSearch(); refresh(); };
    host.onchange = () => { clearSearch(); onDevice(host.value); refresh(); };
    engines.onchange = () => models();
    show();
    refresh(kind, model || "");
    return { node, value() {
      const selected = ready.some(r => r.kind === engines.value) && on(host.value);
      if (!fixed && (!selected || !engines.value)) return null;
      const v = variants.value;
      return { device: host.value, kind: engines.value, model: type.value === "api" ? null : v,
        changedModel: !!fixed && type.value === "cli" && !variants.disabled && v !== (model || ""),
        preset: presetRow.hidden ? "" : presets.value,
        changedPreset: !!fixed && !presetRow.hidden && presets.value !== (fixed.preset || "default") };
    } };
  }

  async function openDialog({ dirId = null } = {}) {
    const list = await devices({ force: true });
    if (!list.some((d) => d.online)) { toast("现在没有在线、能运行 Agent 的设备", { type: "warn" }); return; }
    const taken = members().map((m) => m.name);
    const dirs = S.detail.dirs || [];
    const preset = dirs.find((x) => x.id === dirId);
    let device = (preset && deviceOf(preset.device_id)?.online ? preset.device_id : null) || list.find((d) => d.online).gid;
    const dirBox = el("select", { class: "select", "aria-label": "工作目录所在设备 / 目录" });
    const custom = el("input", { class: "input mono", placeholder: "/path/to/work", hidden: true, "aria-label": "其他目录" });
    const name = el("input", { class: "input", maxlength: "32", placeholder: "例如 后端" });
    const nameHint = el("span", { class: "hint" }, "项目里用 @名字 找它");
    const prompt = el("textarea", { class: "textarea", rows: "4", maxlength: "4000", placeholder: "这个成员在项目里负责什么（可选）" });
    const policyNote = el("p", { class: "small muted", hidden: true });
    let pickedDir;
    const fillDirs = () => {
      const own = dirs.filter((x) => x.device_id === device);
      const other = dirs.filter((x) => x.device_id !== device);
      mount(dirBox,
        own.length ? el("optgroup", { label: "这台设备上的项目目录" }, own.map((x) => el("option", { value: x.id, selected: x.id === (preset?.id || own[0].id) }, `${x.path}${x.description ? ` — ${oneLine(x.description, 30)}` : ""}`))) : null,
        other.length ? el("optgroup", { label: "其他设备上的项目目录（经网关操作）" }, other.map((x) => el("option", { value: x.id, selected: x.id === preset?.id && preset.device_id !== device }, `${x.device}:${x.path}`))) : null,
        el("option", { value: "", selected: !own.length && !(preset && preset.device_id !== device) }, "其他目录…"));
      if (pickedDir !== undefined && [...dirBox.options].some(o => o.value === pickedDir)) dirBox.value = pickedDir;
      custom.hidden = dirBox.value !== "";
    };
    dirBox.addEventListener("change", () => { pickedDir = dirBox.value; custom.hidden = dirBox.value !== ""; });
    const picker = runtimePicker(list, { device, onDevice: (id, info) => {
      if (device !== id) {
        if (!dirBox.value) custom.value = ""; // a freeform path belongs to its originally selected device
        device = id; fillDirs();
      }
      policyNote.hidden = info?.policy?.full !== false;
      policyNote.textContent = info?.policy?.full === false ? `「${deviceLabel(device)}」不允许远程完全信任，项目轮次在这台设备上需要审批。` : "";
    } });
    name.addEventListener("input", () => { const problem = M.memberNameProblem(name.value, taken); nameHint.textContent = problem || "项目里用 @名字 找它"; nameHint.classList.toggle("error-text", !!problem); });
    fillDirs();
    modal({
      title: "添加成员：新建会话", size: "lg",
      body: el("div", { class: "stack lg" }, picker.node, policyNote,
        el("div", { class: "field" }, el("label", {}, "工作目录所在设备 / 目录"), dirBox, custom),
        el("div", { class: "field" }, el("label", {}, "成员名称"), name, nameHint),
        el("div", { class: "field" }, el("label", {}, "成员提示词", el("span", { class: "optional" }, "可选")), prompt),
        el("p", { class: "proj-confirm-note small" }, icon("info", { size: 14 }), "新会话先读一遍项目说明，回复「已就绪」后加入；它按项目设置运行。")),
      actions: [{ label: "取消" }, { label: "新建并加入", variant: "primary", onClick: async () => {
        const problem = M.memberNameProblem(name.value, taken);
        if (problem) { toast(problem, { type: "warn" }); name.focus(); return false; }
        const selected = picker.value();
        if (!selected) { toast("请选择此网关下已就绪的 CLI 或 API 模型", { type: "warn" }); return false; }
        const body = { device_id: selected.device, kind: selected.kind, name: name.value.trim().replace(/^@/, ""), prompt: prompt.value };
        if (dirBox.value) body.dir_id = dirBox.value;
        else if (custom.value.trim()) body.workdir = custom.value.trim();
        if (selected.model) body.model = selected.model;
        if (selected.preset && selected.preset !== "default") body.preset = selected.preset;
        const answer = await projects.memberAdd(S.pid, body);
        if (answer?.error) { fail(answer, "没有建成"); return false; }
        afterMemberAdded(answer.member);
        return true;
      } }],
    });
  }

  // ------------------------------------------------------------ directories
  async function dirDialog(item = null) {
    if (archived()) return;
    const list = await devices({ force: true });
    if (!item && !list.length) { toast("网关上还没有设备", { type: "warn" }); return; }
    let device = item?.device_id || (list.find((d) => d.online) || list[0]).gid;
    const path = el("input", { class: "input mono", placeholder: "/home/user/web", value: item?.path || "" });
    const description = el("textarea", { class: "textarea", rows: "3", maxlength: "1000", placeholder: "这里是什么，例如：前端代码（React）" });
    description.value = item?.description || "";
    const picks = el("div", { class: "proj-dir-picks" });
    const browse = async (where) => {
      const d = deviceOf(device);
      if (!d?.online) { mount(picks, el("p", { class: "faint small" }, "设备离线：直接填写路径")); return; }
      mount(picks, el("span", { class: "spinner" }));
      try {
        const answer = await callOp(api, "agent_dirs", where ? { path: where } : {}, d.call);
        // agent_dirs answers recent dirs as {path, kind, count, updated_at} (older devices: plain strings)
        const pathOf = (x) => (typeof x === "string" ? x : x?.path) || "";
        const rows = where ? (answer.dirs || []).map(pathOf).filter(Boolean)
          : [...new Set([...(answer.recent || []), ...(answer.workspaces || [])].map(pathOf).filter(Boolean))].slice(0, 12);
        mount(picks,
          where ? el("div", { class: "proj-dir-at mono small" }, el("button", { class: "btn btn-ghost btn-sm", type: "button", disabled: !answer.parent, onclick: () => browse(answer.parent) }, icon("arrow-left", { size: 13 }), "上一级"), el("span", { class: "truncate" }, where)) : el("div", { class: "faint xs" }, "最近用过的目录"),
          rows.length ? rows.map((p) => el("div", { class: "proj-dir-pick" },
            el("button", { class: "proj-dir-use truncate mono", type: "button", title: p, onclick: () => { path.value = p; } }, shortPath(p)),
            el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => browse(p) }, "浏览"))) : el("p", { class: "faint small" }, "没有子目录"),
          where ? null : el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => browse(answer.home || (answer.roots || [])[0]?.path || "/") }, icon("folder-open", { size: 13 }), "浏览"));
      } catch (error) {
        mount(picks, el("p", { class: "faint small" }, `读不到目录：${error.message}。直接填写路径也可以。`));
      }
    };
    const select = item ? el("input", { class: "input", value: item.device, disabled: true }) : deviceSelect(list, { value: device, onChange: (v) => { device = v; browse(); } });
    if (!item) browse();
    modal({
      title: item ? "编辑目录" : "添加目录", size: "lg",
      description: "目录说明“这个项目涉及这里”，是新建会话的候选工作目录；它不授予任何权限。",
      body: el("div", { class: "stack lg" },
        el("div", { class: "field" }, el("label", {}, "设备"), select),
        el("div", { class: "field" }, el("label", {}, "路径"), path, item ? null : picks),
        el("div", { class: "field" }, el("label", {}, "描述"), description, el("span", { class: "hint" }, "会写进成员的提示词（压成一行）"))),
      actions: [{ label: "取消" }, { label: item ? "保存" : "添加", variant: "primary", onClick: async () => {
        if (!path.value.trim()) { toast("填写路径", { type: "warn" }); return false; }
        const answer = item
          ? await projects.dirUpdate(S.pid, item.id, { path: path.value.trim(), description: description.value })
          : await projects.dirAdd(S.pid, { device_id: device, path: path.value.trim(), description: description.value });
        if (answer?.error) { fail(answer); return false; }
        toast(item ? "已保存" : "已添加", { timeout: 1600 });
        refreshDetail();
        return true;
      } }],
    });
  }

  async function removeDir(item) {
    const ok = await confirmDialog({ title: "从项目里去掉这个目录？", message: `${item.device}:${item.path}（设备上的文件不受影响）`, confirmLabel: "去掉", danger: true });
    if (!ok) return;
    const answer = await projects.dirRemove(S.pid, item.id);
    if (answer?.error) { fail(answer); return; }
    toast("已去掉", { timeout: 1600 });
    refreshDetail();
  }

  async function attachDialog() {
    const dirs = S.detail?.dirs || [];
    if (!dirs.length) { toast("先给项目添加目录：只能引用项目目录里的文件", { type: "warn" }); return; }
    await devices();
    let dir = dirs[0];
    const dirSelect = el("select", { class: "select" }, dirs.map((x) => el("option", { value: x.id }, `${x.device}:${x.path}`)));
    const file = el("input", { class: "input mono", placeholder: "相对路径，例如 docs/plan.md" });
    const listing = el("div", { class: "proj-dir-picks" });
    const show = async (where) => {
      const d = deviceOf(dir.device_id);
      if (!api.files || !d) { mount(listing, el("p", { class: "faint small" }, "直接填写文件路径")); return; }
      mount(listing, el("span", { class: "spinner" }));
      try {
        const answer = await api.files(d.gid, where);
        const entries = answer.entries || [];
        const rel = (p) => (p.startsWith(dir.path) ? p.slice(dir.path.length).replace(/^[\\/]/, "") : p);
        mount(listing, el("div", { class: "proj-dir-at mono small" },
          el("button", { class: "btn btn-ghost btn-sm", type: "button", disabled: where === dir.path || !answer.parent, onclick: () => show(answer.parent) }, icon("arrow-left", { size: 13 }), "上一级"),
          el("span", { class: "truncate" }, where)),
        entries.slice(0, 200).map((entry) => {
          const full = entry.path || `${where.replace(/[\\/]$/, "")}/${entry.name}`;
          return el("div", { class: "proj-dir-pick" }, el("button", { class: "proj-dir-use truncate mono", type: "button",
            onclick: () => { if (entry.type === "dir" || entry.is_dir) show(full); else file.value = rel(full); } },
          icon(entry.type === "dir" || entry.is_dir ? "folder-open" : "file", { size: 13 }), entry.name));
        }));
      } catch (error) { mount(listing, el("p", { class: "faint small" }, `读不到：${error.message}。直接填写路径也可以。`)); }
    };
    dirSelect.addEventListener("change", () => { dir = dirs.find((x) => x.id === dirSelect.value) || dirs[0]; show(dir.path); });
    show(dir.path);
    modal({
      title: "引用设备上的文件", size: "lg", description: "只发路径和大小，不搬字节；对方需要时自己读取。",
      body: el("div", { class: "stack lg" }, el("div", { class: "field" }, el("label", {}, "项目目录"), dirSelect),
        el("div", { class: "field" }, el("label", {}, "文件"), file, listing)),
      actions: [{ label: "取消" }, { label: "引用", variant: "primary", onClick: () => {
        const rel = file.value.trim();
        if (!rel) { toast("选一个文件", { type: "warn" }); return false; }
        const sep = dir.path.includes("\\") && !dir.path.includes("/") ? "\\" : "/";
        const full = /^([A-Za-z]:[\\/]|[\\/~])/.test(rel) ? rel : `${dir.path.replace(/[\\/]$/, "")}${sep}${rel}`;
        if (S.attachments.length >= 8) { toast("一条消息最多引用 8 个文件", { type: "warn" }); return false; }
        S.attachments.push({ device_id: dir.device_id, path: full });
        renderDraftAtts();
        return true;
      } }],
    });
  }

  // ------------------------------------------------------------ project actions
  async function pauseProject() {
    const answer = await projects.update(S.pid, { state: "paused" });
    if (answer?.error) { fail(answer); return; }
    S.detail = answer; renderProjectParts();
    toast("已暂停：消息照常记录，不会送达", { timeout: 2400 });
  }

  async function resumeDialog() {
    // the held count right now: a message sent while paused is held a moment later than the page knows
    const pid = S.pid;
    const fresh = await projects.get(pid).catch(() => null);
    if (pid !== S.pid) return;
    if (fresh && !fresh.error) { S.detail = fresh; renderProjectParts(); }
    const held = Number(S.detail?.held) || 0;
    const go = async (deliver) => {
      const answer = await projects.resume(S.pid, deliver);
      if (answer?.error) { fail(answer); return false; }
      S.detail = answer; renderProjectParts();
      toast(deliver && held ? "已恢复，暂停期间的消息正在送达" : "已恢复", { timeout: 2400 });
      return true;
    };
    if (!held) { go(true); return; }   // nothing held: delivering loses nothing that was held meanwhile
    modal({
      title: "恢复项目", size: "sm",
      body: el("p", { class: "muted" }, `暂停期间有 ${held} 条消息没有送达。恢复时要送达它们吗？`),
      actions: [{ label: "恢复，不送达", onClick: () => go(false) }, { label: "送达并恢复", variant: "primary", onClick: () => go(true) }],
    });
  }

  async function unarchive() {
    const answer = await projects.update(S.pid, { state: "active" });
    if (answer?.error) { fail(answer); return; }
    S.detail = answer; renderProjectParts(); renderPanel();
    toast("已恢复", { timeout: 1600 });
  }

  async function archiveProject() {
    const ok = await confirmDialog({ title: `归档「${S.detail.name}」？`, message: "归档后项目只读：未送达的消息不再送达，成员仍然留在项目里。之后可以恢复。", confirmLabel: "归档" });
    if (!ok) return;
    const answer = await projects.update(S.pid, { state: "archived" });
    if (answer?.error) { fail(answer); return; }
    S.detail = answer; renderProjectParts(); renderPanel(); refreshList();
    toast("已归档", { timeout: 1600 });
  }

  function deleteDialog() {
    const d = S.detail;
    const field = el("input", { class: "input", placeholder: d.name, "aria-label": "项目名称" });
    modal({
      title: `删除「${d.name}」？`, size: "sm",
      body: el("div", { class: "stack" }, el("p", { class: "muted" }, "项目的群聊、文档和记忆都会删除，无法恢复。成员会话本身不会删除，只是离开项目。"),
        el("div", { class: "field" }, el("label", {}, "输入项目名称确认"), field)),
      actions: [{ label: "取消" }, { label: "删除项目", variant: "danger solid", onClick: async () => {
        if (field.value.trim() !== d.name) { toast("名称不一致", { type: "warn" }); field.focus(); return false; }
        const answer = await projects.remove(d.id, d.name);
        if (answer?.error) { fail(answer); return false; }
        toast("已删除", { timeout: 1600 });
        S.list = (S.list || []).filter((p) => p.id !== d.id);
        selectProject(null);
        refreshList();
        return true;
      } }],
    });
  }

  async function consolidate() {
    const answer = await projects.consolidate(S.pid);
    if (answer?.error) { fail(answer); return; }
    toast(`已请 @${S.detail.memory?.secretary?.name || "秘书"} 整理项目记忆`, { timeout: 2400 });
    refreshDetail();
  }

  // ------------------------------------------------------------ new project (§12.4)
  async function newProjectDialog() {
    const name = el("input", { class: "input", maxlength: "64", placeholder: "例如 星图", autofocus: true });
    const description = el("textarea", { class: "textarea", rows: "2", maxlength: "2000", placeholder: "一两句话说明这个项目（可选）" });
    const prompt = el("textarea", { class: "textarea", rows: "3", maxlength: "8000", placeholder: "所有成员共享的说明，例如约定、目标（可选）" });
    const full = el("input", { type: "checkbox", checked: true });
    const secretary = el("input", { type: "checkbox", checked: true });
    const secDevice = el("select", { class: "select", "aria-label": "秘书运行在哪台设备上", disabled: true }, el("option", {}, "查找登录了 Claude 的设备…"));
    const secNote = el("span", { class: "hint" }, "");
    const body = el("div", { class: "stack lg" },
      el("div", { class: "field" }, el("label", {}, "名称"), name),
      el("div", { class: "field" }, el("label", {}, "描述", el("span", { class: "optional" }, "可选")), description),
      el("div", { class: "field" }, el("label", {}, "项目提示词", el("span", { class: "optional" }, "可选")), prompt),
      el("div", { class: "proj-option" }, el("label", { class: "check" }, full, "项目里的会话使用完全信任，审批自动允许"),
        el("p", { class: "hint" }, "Agent 可以不经确认地执行命令、修改文件，也能通过网关在你所有设备上执行命令。不允许远程完全信任的设备会以需要审批运行。")),
      el("div", { class: "proj-option" }, el("label", { class: "check" }, secretary, "自动整理项目记忆（新建一个“秘书”会话）"),
        el("div", { class: "row wrap" }, secDevice), secNote));
    secretary.addEventListener("change", () => { secDevice.disabled = !secretary.checked || !secDevice.options.length || !secDevice.value; });
    (async () => {
      const list = (await devices({ force: true })).filter((d) => d.online);
      const found = [];
      await Promise.all(list.map(async (d) => {
        const info = await agentInfo(d.gid);
        const claude = info.agents.find((a) => a.kind === "claude" && a.installed && (!a.login || a.login === "ok"));
        if (claude) found.push(d);
      }));
      found.sort((a, b) => list.indexOf(a) - list.indexOf(b));
      if (!found.length) {
        secretary.checked = false;
        mount(secDevice, el("option", { value: "" }, "没有可用的设备"));
        secDevice.disabled = true;
        secNote.textContent = "现在没有在线设备登录了 Claude Code：之后可以在设置里选一个成员当秘书。";
        return;
      }
      mount(secDevice, found.map((d) => el("option", { value: d.gid }, d.self ? `本机（${d.name}）· Claude` : `${d.name} · Claude`)));
      secDevice.disabled = !secretary.checked;
      secNote.textContent = "秘书是普通成员（名称「秘书」），时间线变长时整理项目记忆。";
    })();
    modal({
      title: "新建项目", size: "lg", body,
      actions: [{ label: "取消" }, { label: "创建", variant: "primary", onClick: async () => {
        if (!name.value.trim()) { toast("填写项目名称", { type: "warn" }); name.focus(); return false; }
        const payload = { name: name.value.trim(), description: description.value, prompt: prompt.value, settings: { full_access: full.checked } };
        if (secretary.checked && secDevice.value) payload.secretary = { device_id: secDevice.value, kind: "claude" };
        const answer = await projects.create(payload);
        if (answer?.error) { fail(answer, "没有创建"); return false; }
        if (answer.secretary?.error) toast(`项目已创建，但秘书没有建成：${answer.secretary.error}`, { type: "warn", timeout: 6000 });
        else toast("已创建", { timeout: 1600 });
        S.list = [...(S.list || []), listRow(answer)];
        selectProject(answer.id);
        refreshList();
        return true;
      } }],
    });
  }

  // ------------------------------------------------------------ 文档 (§10, §12.3)
  function renderDocs() {
    P.docList = el("div", { class: "proj-doc-list" });
    P.docView = el("div", { class: "proj-doc-view" });
    P.docs = el("div", { class: `proj-docs ${S.doc ? "doc-open" : ""}` }, P.docList, P.docView);
    mount(P.panel, P.docs);
    const docs = M.sortDocs(S.detail.docs);
    if (!S.doc && docs.length && !narrow()) S.doc = docs[0].slug;
    renderDocList();
    renderDocView();
  }

  function renderDocList() {
    if (!P.docList) return;
    const docs = M.sortDocs(S.detail.docs);
    const who = (ref) => (ref === "owner" ? "我" : ref?.startsWith("m:") ? `@${memberById(ref.slice(2))?.name || "?"}` : "");
    mount(P.docList, el("div", { class: "proj-doc-list-head" }, el("h2", {}, "文档"),
      archived() ? null : el("button", { class: "btn btn-sm", type: "button", onclick: () => newDocDialog() }, icon("plus", { size: 14 }), "新建")),
    el("div", { class: "proj-doc-items", role: "list" }, docs.map((doc) => el("button", {
      class: `proj-doc-item ${doc.slug === S.doc ? "active" : ""} ${doc.slug === M.MEMORY_SLUG ? "memory" : ""}`, type: "button", role: "listitem",
      "aria-current": doc.slug === S.doc ? "true" : null, onclick: () => openDoc(doc.slug),
    },
    icon(doc.slug === M.MEMORY_SLUG ? "book-open" : "file-text", { size: 15 }),
    el("span", { class: "proj-doc-item-body" },
      el("span", { class: "proj-doc-item-title truncate" }, doc.title),
      el("span", { class: "proj-doc-item-sub truncate" }, [doc.format === "md" ? "Markdown" : "Web 文档", who(doc.updated_by), relTime(doc.updated_at)].filter(Boolean).join(" · ")))))));
  }

  function openDoc(slug) {
    const switching = S.tab !== "docs";
    S.tab = "docs";
    S.doc = slug;
    S.docData = null; S.docError = null;
    if (narrow()) setUrl({ push: true });   // full screen on phones: the back key returns to the list
    else setUrl();
    if (switching || !P.docs) { renderTabs(); renderPanel(); return; }
    P.docs.classList.toggle("doc-open", !!slug);
    renderDocList(); renderDocView();
  }

  function viewSrc(extra = {}) {
    return projects.viewUrl(S.pid, S.doc, { theme: theme(), ...extra });
  }

  async function renderDocView() {
    if (!P.docView) return;
    P.frame = null;
    const doc = (S.detail.docs || []).find((d) => d.slug === S.doc);
    if (!doc) {
      mount(P.docView, el("div", { class: "proj-empty" }, emptyState({ icon: "file-text", title: S.doc ? "找不到这份文档" : "还没有选择文档",
        text: S.doc ? "它可能已被删除。" : "项目文档存在网关上，所有成员都能读写；Agent 用 project_doc_write 修改。", compact: true })));
      return;
    }
    const back = el("button", { class: "btn btn-ghost btn-icon btn-sm proj-doc-back", type: "button", "aria-label": "返回文档列表",
      onclick: () => { if (narrow() && history.length > 1 && location.hash.includes("doc=")) history.back(); else { S.doc = null; setUrl(); P.docs.classList.remove("doc-open"); renderDocList(); renderDocView(); } } }, icon("arrow-left", { size: 16 }));
    const askButton = archived() ? null : el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: () => askToEdit(doc) }, icon("at-sign", { size: 14 }), "让 @成员 修改…");
    const more = el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "文档操作", "aria-haspopup": "menu",
      onclick: (event) => popMenu(event.currentTarget, [
        { label: "编辑源码", icon: "pencil", disabled: archived(), onClick: () => editDoc(doc) },
        { label: "历史版本", icon: "history", onClick: () => historyDrawer(doc) },
        doc.format === "html" ? { label: "在新标签页打开", icon: "external-link", onClick: () => window.open(viewSrc(), "_blank", "noopener,noreferrer") } : null,
        doc.slug !== M.MEMORY_SLUG && !archived() ? "sep" : null,
        doc.slug !== M.MEMORY_SLUG && !archived() ? { label: "删除文档", icon: "trash", danger: true, onClick: () => deleteDoc(doc) } : null,
      ].filter(Boolean), "文档操作") }, icon("ellipsis", { size: 16 }));
    const body = el("div", { class: "proj-doc-body" });
    P.docRev = doc.rev;
    mount(P.docView, el("div", { class: "proj-doc-bar" }, back,
      el("div", { class: "proj-doc-titles" }, el("h2", { class: "truncate" }, doc.title),
        el("span", { class: "faint xs" }, `第 ${doc.rev} 版 · ${relTime(doc.updated_at)}`)),
      askButton, more), body);
    if (doc.format === "html") {
      // the sandboxed view (§10.3): no allow-scripts, no allow-same-origin; the gateway's CSP sandbox header too
      P.frame = el("iframe", { class: "proj-doc-frame", title: doc.title, sandbox: IFRAME_SANDBOX, referrerpolicy: "no-referrer", src: viewSrc(), loading: "lazy" });
      mount(body, P.frame);
      return;
    }
    mount(body, el("div", { class: "proj-doc-md-loading" }, el("span", { class: "spinner" }), "读取中…"));
    const slug = doc.slug, pid = S.pid;
    const answer = await projects.docGet(pid, slug);
    if (S.doc !== slug || S.pid !== pid || !body.isConnected) return;
    if (answer?.error) { mount(body, el("p", { class: "faint" }, `读不到：${answer.error}`)); return; }
    S.docData = answer;
    const text = String(answer.content || "");
    const cut = text.length > M.MD_PREVIEW_CHARS;
    const md = el("div", { class: "proj-doc-md" }, renderMarkdown(cut ? text.slice(0, M.MD_PREVIEW_CHARS) : text, { externalImages: false }));
    mount(body, md, cut ? el("button", { class: "btn btn-sm proj-doc-all", type: "button", onclick: (event) => { mount(md, renderMarkdown(text, { externalImages: false })); event.currentTarget.remove(); } }, "显示全部") : null);
  }

  function askToEdit(doc) {
    switchTab("chat");
    requestAnimationFrame(() => {
      if (!P.input) return;
      const lead = `@ 请修改文档「${doc.title}」（${doc.slug}）：`;
      P.input.value = lead + (P.input.value.trim() ? `\n${P.input.value}` : "");
      P.input.focus();
      P.input.setSelectionRange(1, 1);
      renderChips(); autosize(); mentionUpdate();
    });
  }

  async function deleteDoc(doc) {
    const ok = await confirmDialog({ title: `删除文档「${doc.title}」？`, message: "文档和它的历史版本都会删除。", confirmLabel: "删除", danger: true });
    if (!ok) return;
    const answer = await projects.docDelete(S.pid, doc.slug);
    if (answer?.error) { fail(answer); return; }
    toast("已删除", { timeout: 1600 });
    S.doc = null;
    await refreshDetail();
    renderPanel();
  }

  function newDocDialog() {
    const title = el("input", { class: "input", maxlength: "120", placeholder: "例如 接口约定", autofocus: true });
    const format = el("select", { class: "select" }, el("option", { value: "html" }, "Web 文档（给人看：表格、配色、图示）"), el("option", { value: "md" }, "Markdown（笔记、清单）"));
    const content = el("textarea", { class: "textarea mono", rows: "8", placeholder: "可以先空着，让成员来写" });
    modal({
      title: "新建文档", size: "lg",
      body: el("div", { class: "stack lg" }, el("div", { class: "field" }, el("label", {}, "标题"), title),
        el("div", { class: "field" }, el("label", {}, "格式"), format),
        el("div", { class: "field" }, el("label", {}, "内容", el("span", { class: "optional" }, "可选")), content,
          el("span", { class: "hint" }, "Web 文档会在网关上消毒：脚本、表单、外部资源都会去掉"))),
      actions: [{ label: "取消" }, { label: "创建", variant: "primary", onClick: async () => {
        if (!title.value.trim()) { toast("填写标题", { type: "warn" }); return false; }
        const answer = await projects.docCreate(S.pid, { title: title.value.trim(), format: format.value, content: content.value });
        if (answer?.error) { fail(answer); return false; }
        if (answer.warnings?.length) toast(`已创建；消毒时去掉了：${answer.warnings.slice(0, 3).join("；")}`, { type: "warn", timeout: 6000 });
        else toast("已创建", { timeout: 1600 });
        await refreshDetail();
        openDoc(answer.doc?.slug);
        return true;
      } }],
    });
  }

  /** 编辑源码 (§10.4): by section by default; a preview through a draft and the sandboxed /view. */
  async function editDoc(doc) {
    const answer = await projects.docGet(S.pid, doc.slug);
    if (answer?.error) { fail(answer); return; }
    let base = answer;
    const sections = M.docSections(base.sections);
    const pick = el("select", { class: "select", "aria-label": "编辑范围" },
      el("option", { value: "" }, "整篇"), sections.map((s) => el("option", { value: s.id }, `只改这一节：${s.title}`)));
    const area = el("textarea", { class: "textarea mono proj-src", spellcheck: "false", "aria-label": "源码" });
    const frame = el("iframe", { class: "proj-src-preview", title: "预览", sandbox: IFRAME_SANDBOX, referrerpolicy: "no-referrer" });
    const previewBox = el("div", { class: "proj-src-side" });
    const note = el("input", { class: "input", maxlength: "200", placeholder: "修改说明（可选）" });
    const conflictBox = el("div", { class: "proj-conflict", hidden: true });
    const sourceOf = (id) => {
      if (!id) return base.content || "";
      if (doc.format === "md") return M.mdSectionSource(base.content, docSections().findIndex((s) => s.id === id)) ?? "";
      const tpl = new DOMParser().parseFromString(`<body>${base.content || ""}</body>`, "text/html");   // inert: nothing runs or loads
      const node = [...tpl.body.children].find((n) => n.tagName === "SECTION" && n.id.toLowerCase() === id.toLowerCase());
      return node ? node.outerHTML : "";
    };
    const docSections = () => M.docSections(base.sections);
    let original = "";
    const load = () => { original = sourceOf(pick.value); area.value = original; };
    pick.addEventListener("change", () => {
      if (area.value !== original && !window.confirm("切换范围会丢掉没有保存的修改，继续吗？")) return;
      load();
    });
    load();
    let previewTimer = 0;
    const preview = async () => {
      clearTimeout(previewTimer);
      if (doc.format !== "html") { mount(previewBox, el("div", { class: "proj-doc-md" }, renderMarkdown(area.value, { externalImages: false }))); return; }
      const whole = pick.value ? spliceSection(base.content, pick.value, area.value) : area.value;
      const draft = await projects.docDraft(S.pid, doc.slug, whole);
      if (draft?.error) { mount(previewBox, el("p", { class: "faint small" }, `预览失败：${draft.error}`)); return; }
      frame.src = projects.viewUrl(S.pid, doc.slug, { draft: draft.draft_id, theme: theme() });
      mount(previewBox, frame, draft.warnings?.length ? el("p", { class: "proj-src-warn small" }, icon("triangle-alert", { size: 13 }), `保存时会去掉：${draft.warnings.slice(0, 4).join("；")}`) : null);
    };
    area.addEventListener("input", () => { clearTimeout(previewTimer); previewTimer = setTimeout(preview, 900); });
    preview();
    const save = async (baseRev) => {
      const body = { op: pick.value ? "replace_section" : "replace", content: area.value, base_rev: baseRev, note: note.value.trim() || undefined };
      if (pick.value) body.section = pick.value;
      const result = await projects.docPut(S.pid, doc.slug, body);
      if (result?.code === "conflict") { showConflict(result); return false; }
      if (result?.error) { fail(result); return false; }
      toast(result.unchanged ? "没有变化" : result.warnings?.length ? `已保存；去掉了：${result.warnings.slice(0, 3).join("；")}` : "已保存", { type: result.warnings?.length ? "warn" : "ok", timeout: result.warnings?.length ? 6000 : 1600 });
      await refreshDetail();
      if (S.tab === "docs" && S.doc === doc.slug) renderDocView();
      return true;
    };
    // a 409 keeps the owner's text (§10.4): merge onto the newest version, or look at both side by side
    const showConflict = (result) => {
      conflictBox.hidden = false;
      const theirs = result.section?.content ?? null;
      mount(conflictBox, el("div", { class: "row top" }, icon("triangle-alert", { size: 15 }),
        el("div", { class: "grow stack" },
          el("strong", {}, pick.value ? "这一节在你打开之后被别人改过" : "文档在你打开之后被改过"),
          el("span", { class: "small muted" }, `现在是第 ${result.rev} 版。你的修改还在编辑框里。`),
          el("div", { class: "row wrap" },
            el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: async () => {
              const latest = await projects.docGet(S.pid, doc.slug);
              if (latest?.error) { fail(latest); return; }
              base = latest;
              if (await save(latest.rev)) dialog.close();
            } }, pick.value ? "合并到最新版" : "用我的版本覆盖"),
            el("button", { class: "btn btn-sm", type: "button", onclick: async () => {
              const latest = await projects.docGet(S.pid, doc.slug);
              if (latest?.error) { fail(latest); return; }
              const now = pick.value ? (theirs ?? "") : latest.content;
              mount(conflictBox.querySelector(".proj-conflict-diff") || conflictBox.appendChild(el("div", { class: "proj-conflict-diff" })),
                el("div", {}, el("div", { class: "faint xs" }, "现在的版本"), el("pre", { class: "mono" }, now)),
                el("div", {}, el("div", { class: "faint xs" }, "你的版本"), el("pre", { class: "mono" }, area.value)));
            } }, "查看差异")))));
    };
    const dialog = modal({
      title: `编辑源码：${doc.title}`, size: "proj-xl",
      description: doc.format === "html" ? "Web 文档在保存时消毒；右边是沙箱里的预览。默认只改一节，冲突的可能更小。" : "Markdown，按 ## 标题分节。",
      body: el("div", { class: "stack" }, el("div", { class: "row wrap" }, pick, note), conflictBox,
        el("div", { class: "proj-src-grid" }, area, previewBox)),
      actions: [{ label: "取消" }, { label: "保存", variant: "primary", onClick: () => save(base.rev) }],
    });
  }

  /** The whole fragment with one top-level <section> replaced (for a draft preview of a section edit). */
  function spliceSection(content, id, html) {
    const tpl = new DOMParser().parseFromString(`<body>${content || ""}</body>`, "text/html");
    const node = [...tpl.body.children].find((n) => n.tagName === "SECTION" && n.id.toLowerCase() === id.toLowerCase());
    if (!node) return content;
    const wrap = new DOMParser().parseFromString(`<body>${html}</body>`, "text/html").body;
    const lone = wrap.children.length === 1 && wrap.firstElementChild.tagName === "SECTION" ? wrap.firstElementChild : null;
    if (lone) { lone.id = node.id; node.replaceWith(lone); } else node.innerHTML = wrap.innerHTML;
    return tpl.body.innerHTML;
  }

  async function historyDrawer(doc) {
    const listBoxH = el("div", { class: "proj-revs" }, skeletonRows(3));
    const frame = el("iframe", { class: "proj-rev-frame", title: "历史版本预览", sandbox: IFRAME_SANDBOX, referrerpolicy: "no-referrer", hidden: true });
    const mdBox = el("div", { class: "proj-doc-md", hidden: true });
    const panel = drawer({ title: `历史版本：${doc.title}`, size: "lg", body: el("div", { class: "stack lg" }, listBoxH, frame, mdBox) });
    const answer = await projects.docRevs(S.pid, doc.slug);
    if (answer?.error) { mount(listBoxH, el("p", { class: "faint" }, answer.error)); return; }
    const who = (ref) => (ref === "owner" ? "我" : ref?.startsWith("m:") ? `@${memberById(ref.slice(2))?.name || "已移出的成员"}` : ref || "");
    mount(listBoxH, (answer.revs || []).map((r) => el("div", { class: "proj-rev" },
      el("div", { class: "grow stack", style: { gap: "2px" } },
        el("span", { class: "strong" }, `第 ${r.rev} 版`, r.rev === doc.rev ? el("span", { class: "pill accent plain proj-rev-now" }, "当前") : null),
        el("span", { class: "faint xs" }, [who(r.author), relTime(r.created_at), r.note].filter(Boolean).join(" · "))),
      el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
        if (doc.format === "html") { frame.hidden = false; frame.src = projects.viewUrl(S.pid, doc.slug, { rev: r.rev, theme: theme() }); }
        else {
          const got = await projects.docGet(S.pid, doc.slug, r.rev);
          mdBox.hidden = false;
          mount(mdBox, got?.error ? el("p", {}, got.error) : renderMarkdown(String(got.content || "").slice(0, M.MD_PREVIEW_CHARS), { externalImages: false }));
        }
      } }, "查看"),
      r.rev !== doc.rev && !archived() ? el("button", { class: "btn btn-sm", type: "button", onclick: async () => {
        const ok = await confirmDialog({ title: `回滚到第 ${r.rev} 版？`, message: "回滚会生成一个新版本，之前的版本都还在。", confirmLabel: "回滚" });
        if (!ok) return;
        const result = await projects.docRevert(S.pid, doc.slug, r.rev);
        if (result?.error) { fail(result); return; }
        toast(`已回滚到第 ${r.rev} 版`, { timeout: 2000 });
        await refreshDetail();
        if (S.tab === "docs") renderDocView();
        panel.close();
      } }, "回滚") : null)));
  }

  // ------------------------------------------------------------ 搜索
  function searchDrawer() {
    const input = el("input", { class: "input", type: "search", placeholder: "搜索群聊消息和文档", "aria-label": "搜索", autofocus: true });
    const results = el("div", { class: "proj-hits", "aria-live": "polite" });
    let timer = 0, seq = 0;
    const run = async () => {
      const q = input.value.trim();
      const my = ++seq;
      if (!q) { mount(results); return; }
      mount(results, el("span", { class: "spinner" }));
      const answer = await projects.search(S.pid, q, 30);
      if (my !== seq) return;
      if (answer?.error) { mount(results, el("p", { class: "faint" }, answer.error)); return; }
      const hits = answer.hits || [];
      if (!hits.length) { mount(results, el("p", { class: "faint small" }, "没有找到")); return; }
      mount(results, hits.map((hit) => el("button", { class: "proj-hit", type: "button", onclick: () => {
        panel.close();
        if (hit.ref.startsWith("msg:")) locate(hit.ref.slice(4));
        else if (hit.doc) openDoc(hit.doc);
      } },
      el("span", { class: "proj-hit-head" }, icon(hit.ref.startsWith("msg:") ? "message-square" : "file-text", { size: 13 }),
        el("span", { class: "truncate" }, hit.title || "群聊消息"), el("span", { class: "faint xs" }, relTime(hit.at))),
      el("span", { class: "proj-hit-snippet" }, M.snippetParts(hit.snippet).map((part) => (part.hit ? el("mark", {}, part.text) : part.text))))),
      answer.search === "like" ? el("p", { class: "faint xs" }, "（网关不支持全文索引：只搜了最近的消息和全部文档）") : null);
    };
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 300); });
    const panel = drawer({ title: "搜索", description: S.detail.name, body: el("div", { class: "stack lg" }, input, results) });
  }

  // ------------------------------------------------------------ 设置 (§12.3)
  function renderSettings() {
    const d = S.detail;
    P.settingsDirty = false;
    P.settingsMembers = el("div", { class: "proj-member-rows" });
    const ro = archived();
    const section = (anchor, title, desc, ...children) => el("section", { class: "card proj-set", dataset: { anchor } },
      el("div", { class: "card-head" }, el("h2", {}, title), desc ? el("div", { class: "actions" }, desc) : null), el("div", { class: "card-body" }, children));

    // 成员
    const membersSection = section("members", "成员",
      ro ? null : el("button", { class: "btn btn-sm", type: "button", onclick: (event) => addMemberMenu(event.currentTarget) }, icon("plus", { size: 14 }), "添加成员"),
      P.settingsMembers);

    // 目录
    const byDevice = new Map();
    for (const x of d.dirs || []) { if (!byDevice.has(x.device)) byDevice.set(x.device, []); byDevice.get(x.device).push(x); }
    const dirsBody = (d.dirs || []).length ? [...byDevice.entries()].map(([device, rows]) => el("div", { class: "proj-dir-group" },
      el("div", { class: "proj-dir-device" }, icon("monitor", { size: 14 }), device),
      rows.map((x) => el("div", { class: "proj-dir" },
        el("div", { class: "grow stack", style: { gap: "4px" } },
          el("code", { class: "proj-dir-path truncate", title: x.path }, x.path),
          dirDescription(x, ro)),
        ro ? null : el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openDialog({ dirId: x.id }) }, "在此新建会话"),
        ro ? null : el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": `编辑 ${x.path}`, onclick: () => dirDialog(x) }, icon("pencil", { size: 14 })),
        ro ? null : el("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": `去掉 ${x.path}`, onclick: () => removeDir(x) }, icon("trash", { size: 14 }))))))
      : el("p", { class: "faint small" }, "还没有目录。目录是新建会话的候选工作目录，也是附件允许引用的范围；它不授予任何权限。");
    const dirsSection = section("dirs", "目录", ro ? null : el("button", { class: "btn btn-sm", type: "button", onclick: () => dirDialog() }, icon("plus", { size: 14 }), "添加目录"), dirsBody);

    // 项目
    const name = el("input", { class: "input", value: d.name, maxlength: "64", disabled: ro });
    const description = el("textarea", { class: "textarea", rows: "2", maxlength: "2000", disabled: ro });
    description.value = d.description || "";
    const prompt = el("textarea", { class: "textarea", rows: "5", maxlength: "8000", disabled: ro, placeholder: "所有成员共享的说明" });
    prompt.value = d.prompt || "";
    const full = el("input", { type: "checkbox", checked: !!d.settings?.full_access, disabled: ro });
    const fallback = el("select", { class: "select", disabled: ro }, el("option", { value: "ask", selected: d.settings?.fallback_permission !== "edits" }, "需要审批"),
      el("option", { value: "edits", selected: d.settings?.fallback_permission === "edits" }, "自动改文件"));
    const policies = el("div", { class: "proj-policies" });
    const dirty = () => { P.settingsDirty = true; saveBar.hidden = false; };
    for (const node of [name, description, prompt, full, fallback]) node.addEventListener(node.type === "checkbox" || node.tagName === "SELECT" ? "change" : "input", dirty);
    full.addEventListener("change", () => fillPolicies());
    const saveBar = el("div", { class: "row proj-savebar", hidden: true },
      el("button", { class: "btn btn-sm", type: "button", onclick: () => { P.settingsDirty = false; renderSettings(); } }, "放弃"),
      el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        const body = { name: name.value.trim(), description: description.value, prompt: prompt.value,
          settings: { full_access: full.checked, fallback_permission: fallback.value } };
        const answer = await projects.update(S.pid, body);
        button.disabled = false;
        if (answer?.error) { fail(answer); return; }
        S.detail = answer; P.settingsDirty = false;
        toast("已保存", { timeout: 1600 });
        renderProjectParts(); renderSettings(); refreshList();
      } }, "保存"));
    const fillPolicies = async () => {
      if (!full.checked) { mount(policies, el("p", { class: "faint small" }, "项目轮次按下面选的权限运行，审批照常等你。")); return; }
      const deviceIds = [...new Set(activeMembers().map((m) => m.device_id))];
      if (!deviceIds.length) { mount(policies); return; }
      await devices();
      mount(policies, el("div", { class: "faint xs" }, "成员设备的实际情况"), deviceIds.map((gid) => {
        const row = el("div", { class: "proj-policy" }, el("span", { class: "truncate grow" }, activeMembers().find((m) => m.device_id === gid)?.device || deviceLabel(gid)), el("span", { class: "spinner" }));
        const dev = deviceOf(gid);
        if (!dev?.online) { row.lastChild.replaceWith(el("span", { class: "faint xs" }, "离线，上线后按它的设置计算")); return row; }
        agentInfo(gid).then((info) => {
          row.lastChild.replaceWith(info.policy?.full === false
            ? el("span", { class: "pill warn plain", title: info.policy.full_reason || "" }, `需要审批 · ${info.policy.full_reason || "不允许远程完全信任"}`)
            : info.error ? el("span", { class: "faint xs" }, "读不到") : el("span", { class: "pill accent plain" }, "完全信任"));
        });
        return row;
      }), el("p", { class: "hint" }, "不会替你改设备设置：要让某台设备上的项目会话也完全信任，在那台设备上打开 agents.allow_full_remote。"));
    };
    fillPolicies();
    const projectSection = section("project", "项目", null,
      el("div", { class: "stack lg" },
        el("div", { class: "field" }, el("label", {}, "名称"), name),
        el("div", { class: "field" }, el("label", {}, "描述"), description),
        el("div", { class: "field" }, el("label", {}, "项目提示词"), prompt, el("span", { class: "hint" }, "写进每个成员的系统提示词")),
        el("div", { class: "proj-option" }, el("label", { class: "check" }, full, "项目里的会话使用完全信任，审批自动允许"),
          el("p", { class: "hint" }, "Agent 可以不经确认地执行命令、修改文件，也能通过网关在你所有设备上执行命令。不允许远程完全信任的设备会以需要审批运行。"),
          policies),
        el("div", { class: "field proj-fallback" }, el("label", {}, "不能完全信任时"), fallback),
        saveBar));

    // 项目记忆
    const memory = d.memory || {};
    const secretary = el("select", { class: "select", disabled: ro, "aria-label": "秘书" },
      el("option", { value: "" }, "没有秘书"), activeMembers().map((m) => el("option", { value: m.id, selected: memory.secretary?.id === m.id }, `@${m.name}`)));
    secretary.addEventListener("change", async () => {
      const answer = await projects.update(S.pid, { settings: { memory: { member_id: secretary.value || null } } });
      if (answer?.error) { fail(answer); return; }
      S.detail = answer;
      toast("已保存", { timeout: 1600 });
      renderProjectParts();
    });
    const memorySection = section("memory", "项目记忆", null, el("div", { class: "stack lg" },
      el("p", { class: "small muted" }, "项目记忆是一份 Markdown 文档：目标、决定、进行中、约定、待解决。它的开头会进入每个成员的简要背景。只有你和秘书能改它。"),
      el("div", { class: "row wrap" }, el("label", { class: "field-label" }, "秘书"), secretary,
        el("button", { class: "btn btn-sm", type: "button", disabled: ro || !memory.secretary, onclick: () => consolidate() }, icon("book-open", { size: 14 }), "立即整理"),
        el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openDoc(M.MEMORY_SLUG) }, "打开项目记忆")),
      el("p", { class: "faint xs" }, [
        memory.since ? `上次整理后有 ${memory.since.messages} 条消息` : "",
        memory.request ? `整理请求已发出（${relTime(memory.request.at)}）` : "",
      ].filter(Boolean).join(" · "))));

    // 暂停 / 归档 / 删除
    const dangerSection = section("state", "暂停、归档、删除", null, el("div", { class: "stack" },
      el("div", { class: "proj-state-row" }, el("div", { class: "grow" }, el("strong", {}, paused() ? "项目已暂停" : "暂停"), el("p", { class: "small muted" }, "消息照常记录，但不送进任何会话；正在进行的一轮不会被打断。")),
        ro ? null : paused() ? el("button", { class: "btn btn-sm", type: "button", onclick: () => resumeDialog() }, "恢复") : el("button", { class: "btn btn-sm", type: "button", onclick: () => pauseProject().then(renderSettings) }, "暂停")),
      el("div", { class: "proj-state-row" }, el("div", { class: "grow" }, el("strong", {}, ro ? "项目已归档" : "归档"), el("p", { class: "small muted" }, "项目变成只读，不再送达消息；之后可以恢复。")),
        ro ? el("button", { class: "btn btn-sm", type: "button", onclick: () => unarchive() }, "恢复") : el("button", { class: "btn btn-sm", type: "button", onclick: () => archiveProject() }, "归档")),
      el("div", { class: "proj-state-row" }, el("div", { class: "grow" }, el("strong", {}, "删除"), el("p", { class: "small muted" }, "删除群聊、文档和记忆；成员会话离开项目，但不会删除。")),
        el("button", { class: "btn btn-sm btn-danger", type: "button", onclick: () => deleteDialog() }, "删除项目"))));

    mount(P.panel, linkFieldLabels(el("div", { class: "proj-settings" }, membersSection, dirsSection, projectSection, memorySection, dangerSection)));
    mount(P.settingsMembers, memberRows());
  }

  function memberRows() {
    const list = members();
    return list.length ? list.map((m) => memberCard(m, { manage: true })) : el("p", { class: "faint small" }, "还没有成员。");
  }

  function dirDescription(x, ro) {
    if (ro) return el("span", { class: "small muted" }, x.description || "");
    const input = el("input", { class: "input proj-dir-desc", value: x.description || "", placeholder: "添加描述", maxlength: "1000", "aria-label": `${x.path} 的描述` });
    const save = async () => {
      if (input.value === (x.description || "")) return;
      const answer = await projects.dirUpdate(S.pid, x.id, { description: input.value });
      if (answer?.error) { fail(answer); input.value = x.description || ""; return; }
      x.description = input.value;
      toast("已保存", { timeout: 1200 });
    };
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); input.blur(); } if (event.key === "Escape") { input.value = x.description || ""; input.blur(); } });
    input.addEventListener("blur", save);
    return input;
  }

  // ------------------------------------------------------------ lifecycle
  function apply(want) {
    if (!want) return;
    if (want.id && want.id !== S.pid) { selectProject(want.id, { want }); return; }
    if (!want.id && S.pid && location.hash.replace(/\?.*/, "") === "#/projects") { setUrl(); return; }   // the nav item: stay on the open project
    if (want.id) {
      const docChanged = want.doc !== S.doc;
      const tabChanged = want.tab !== S.tab;
      S.tab = want.tab; S.doc = want.doc;
      if (P.panel && (tabChanged || (S.tab === "docs" && docChanged))) {
        if (tabChanged) { renderTabs(); renderPanel(); }
        else { P.docs?.classList.toggle("doc-open", !!S.doc); renderDocList(); renderDocView(); }
      }
      if (want.msg) locate(want.msg);
    }
  }

  let streamTop = null, listTimer = 0, detailTimerEvery = 0;
  function attached() {
    S.attached = true;
    if (P.stream && streamTop !== null) requestAnimationFrame(() => { if (P.stream) P.stream.scrollTop = streamTop; });
    clearInterval(listTimer); clearInterval(detailTimerEvery);
    listTimer = setInterval(() => { if (!document.hidden && S.attached) refreshList(); }, 30000);
    detailTimerEvery = setInterval(() => { if (!document.hidden && S.attached && S.pid) refreshDetail(); }, DETAIL_EVERY_MS);
    refreshList();
    if (S.pid && S.detail) refreshDetail();
  }
  function detached() {
    S.attached = false;
    streamTop = P.stream ? P.stream.scrollTop : null;
    clearInterval(listTimer); clearInterval(detailTimerEvery);
    if (P.input) S.drafts.set(S.pid, P.input.value);
    mentionClose();
  }

  // first paint
  renderList();
  renderMain();
  if (firstWant?.id) selectProject(firstWant.id, { want: firstWant });
  refreshList();

  return { host, apply, attached, detached, state: S, refresh: () => { refreshList(); refreshDetail(); } };
}

// ---------------------------------------------------------------- small shared pieces

function sideStore(local) {
  const key = `anx-projects:${local ? "local" : `cloud:${location.origin}`}`;
  return {
    read() { try { return JSON.parse(localStorage.getItem(key) || "{}") || {}; } catch { return {}; } },
    write(patch) {
      try {
        const next = { ...this.read(), ...patch };
        for (const [k, v] of Object.entries(next)) if (v === undefined) delete next[k];
        localStorage.setItem(key, JSON.stringify(next));
      } catch { /* storage may be unavailable */ }
    },
  };
}

/** A small popup menu at `anchor`: items {label, icon, desc, hint, danger, disabled, onClick} / "sep". */
function popMenu(anchor, items, label = "") {
  document.querySelector(".proj-pop")?.remove();
  let pop;
  const close = () => {
    leave(pop);
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", onKey, true);
    anchor?.setAttribute?.("aria-expanded", "false");
  };
  const outside = (event) => { if (pop && !pop.contains(event.target) && !anchor?.contains?.(event.target)) close(); };
  const onKey = (event) => {
    if (event.key === "Escape") { event.preventDefault(); close(); anchor?.focus?.(); }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const buttons = [...pop.querySelectorAll("button:not(:disabled)")];
      const index = buttons.indexOf(document.activeElement);
      buttons[(index + (event.key === "ArrowDown" ? 1 : buttons.length - 1) + buttons.length) % buttons.length]?.focus();
    }
  };
  pop = el("div", { class: "menu proj-pop", role: "menu", "aria-label": label || null }, items.map((item) => {
    if (item === "sep") return el("div", { class: "menu-sep", role: "separator" });
    return el("button", { class: `menu-item ${item.danger ? "danger" : ""} ${item.desc ? "two-line" : ""}`, type: "button", role: "menuitem", disabled: !!item.disabled,
      onclick: () => { close(); item.onClick?.(); } },
    item.icon ? icon(item.icon, { size: 15 }) : null,
    el("span", { class: "proj-pop-text" }, el("span", { class: "truncate" }, item.label), item.desc ? el("span", { class: "proj-pop-desc" }, item.desc) : null),
    item.hint ? el("span", { class: "proj-pop-hint faint xs" }, item.hint) : null);
  }));
  document.body.append(pop);
  const rect = anchor?.getBoundingClientRect?.() || { left: 16, right: 16, top: 16, bottom: 16 };
  pop.style.position = "fixed";
  const width = pop.offsetWidth, height = pop.offsetHeight;
  const left = Math.max(8, Math.min(window.innerWidth - width - 8, rect.right - width));
  const below = rect.bottom + 4 + height <= window.innerHeight - 8;
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(below ? rect.bottom + 4 : Math.max(8, rect.top - height - 4))}px`;
  anchor?.setAttribute?.("aria-expanded", "true");
  document.addEventListener("pointerdown", outside, true);
  document.addEventListener("keydown", onKey, true);
  pop.querySelector("button:not(:disabled)")?.focus();
  return { close };
}
