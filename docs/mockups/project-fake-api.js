// In-memory stand-ins for the 项目 page (docs/projects.md §4.1, §12): createFakeProjects() has the methods of
// ui/project-wire.js projectApi() (same answers, {error, code, status} for refusals, a real long poll on messages),
// createFakeAgents() the subset of the agent API the page uses (devices, agent_info, agent_sessions, agent_dirs,
// files). Members "answer": a message to @someone is taken after a moment and a reply comes back to the group.
//
// state: "empty" (no projects), "chat" (default), "docs", "settings", "ask-member" (@后端 waits for an answer),
// "paused" (paused by the storm guard, messages held), "no-gateway" (the local console is not on a gateway).

const NOW = Date.now() / 1000;
const HOME = "/Users/lin";
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const clone = (value) => JSON.parse(JSON.stringify(value));
const refuse = (error, code, status = 400, extra = {}) => ({ error, code, status, ...extra });

let seq = 1000;
// ids sort by time like the gateway's ULIDs
const newId = (prefix, at = Date.now() / 1000) => `${prefix}${Math.floor(at * 1000).toString(36).padStart(10, "0")}${(seq++).toString(36)}`;

// ---------------------------------------------------------------- the network
export const DEVICES = [
  { id: "dev-mbp", gid: "dev-mbp", name: "林的 MacBook Pro", online: true, self: true },
  { id: "dev-win", name: "工作电脑", online: true },
  { id: "dev-lab", name: "研发部共享 GPU 训练服务器（机房 B 区 3 号机柜）", online: true },
  { id: "dev-nas", name: "家里的 NAS", online: false, hint: "离线" },
];
const POLICY = {
  "dev-mbp": { full: true },
  "dev-win": { full: false, full_reason: "这台设备的设置不允许远程完全信任" },
  "dev-lab": { full: true },
};
const SESSIONS = {
  "dev-mbp": [
    { id: "c-7f3a", kind: "claude", title: "星图前端：首页改版", cwd: `${HOME}/code/stargraph/web`, updated_at: NOW - 600,
      project: { id: "p-star", name: "星图", member_id: "m-fe", member_name: "前端" } },
    { id: "c-91bd", kind: "claude", title: "整理项目记忆", cwd: `${HOME}/code/stargraph`, updated_at: NOW - 3600,
      project: { id: "p-star", name: "星图", member_id: "m-sec", member_name: "秘书" } },
    { id: "c-2e10", kind: "claude", title: "修复登录页样式", cwd: `${HOME}/code/stargraph/web`, updated_at: NOW - 7200 },
    { id: "c-55aa", kind: "claude", title: "写周报", cwd: HOME, updated_at: NOW - 86400 * 2 },
    { id: "x-0c4e", kind: "codex", title: "重构 API 客户端", cwd: `${HOME}/code/stargraph/web/src/api`, updated_at: NOW - 86400 },
  ],
  "dev-win": [
    { id: "x-77gw", kind: "codex", title: "星图后端：订单接口", cwd: "D:\\repos\\stargraph-api", updated_at: NOW - 900,
      project: { id: "p-star", name: "星图", member_id: "m-be", member_name: "后端" } },
    { id: "x-81aa", kind: "codex", title: "数据库迁移脚本", cwd: "D:\\repos\\stargraph-api", updated_at: NOW - 86400 * 3 },
  ],
  "dev-lab": [
    { id: "c-lab1", kind: "claude", title: "评测脚本", cwd: "/data/train/eval", updated_at: NOW - 86400 * 5 },
  ],
};
const DIRS = {
  "dev-mbp": { home: HOME, recent: [`${HOME}/code/stargraph/web`, `${HOME}/code/stargraph`, `${HOME}/notes`], workspaces: [{ name: "stargraph", path: `${HOME}/code/stargraph` }] },
  "dev-win": { home: "D:\\work", recent: ["D:\\repos\\stargraph-api", "D:\\repos\\infra"], workspaces: [] },
  "dev-lab": { home: "/data", recent: ["/data/train/eval"], workspaces: [] },
};
const TREE = {
  [`${HOME}/code/stargraph`]: ["web", "docs", "README.md", "package.json"],
  [`${HOME}/code/stargraph/web`]: ["src", "public", "index.html", "vite.config.ts"],
  [`${HOME}/code/stargraph/docs`]: ["plan.md", "api.md", "screenshots"],
  "D:\\repos\\stargraph-api": ["src", "migrations", "openapi.yaml"],
};

/** The agent API subset the 项目 page uses (call(op, params, device), devices(), files(device, path)). */
export function createFakeAgents() {
  return {
    async devices() { await wait(60); return clone(DEVICES); },
    async call(op, params = {}, device = null) {
      await wait(120);
      const id = device || "dev-mbp";
      const dev = DEVICES.find((d) => d.id === id);
      if (!dev?.online) return { error: "设备离线", code: "offline" };
      if (op === "agent_info") {
        return { agents: [
          { kind: "claude", label: "Claude Code", installed: true, login: "ok", version: "2.1.3" },
          { kind: "codex", label: "Codex", installed: true, login: id === "dev-lab" ? "missing" : "ok", version: "0.172.0" },
        ], policy: POLICY[id] || { full: true } };
      }
      if (op === "agent_sessions") return { sessions: clone(SESSIONS[id] || []) };
      if (op === "agent_dirs") {
        const base = DIRS[id] || { home: "/", recent: [], workspaces: [] };
        if (!params.path) return clone(base);
        const sep = params.path.includes("\\") ? "\\" : "/";
        const kids = (TREE[params.path] || ["src", "docs"]).filter((n) => !n.includes("."));
        const parent = params.path.split(/[\\/]/).slice(0, -1).join(sep) || null;
        return { path: params.path, parent, dirs: kids.map((n) => ({ name: n, path: `${params.path}${sep}${n}` })) };
      }
      return { error: `fake: ${op} is not implemented`, code: "unsupported" };
    },
    async files(device, path) {
      await wait(100);
      const sep = String(path).includes("\\") ? "\\" : "/";
      const names = TREE[path] || ["README.md", "notes.txt"];
      return { path, parent: path.split(/[\\/]/).slice(0, -1).join(sep) || null,
        entries: names.map((name) => ({ name, path: `${path}${sep}${name}`, type: name.includes(".") ? "file" : "dir" })) };
    },
    fileDownloadUrl: () => null,
    externalImages: false,
  };
}

// ---------------------------------------------------------------- the projects
const MEMORY_MD = `# 项目记忆

## 目标
- 6 月 30 日前上线新版首页和订单流程。

## 约定
- 接口文档以 \`docs/api.md\` 为准，改接口先改文档。
- 前端只调 \`/v2\` 接口；旧接口月底下线。

## 已决定
- 支付走网关的回调，不再轮询（6 月 3 日）。
- 首页首屏不放轮播。

## 进行中
- @后端：订单列表分页（cursor）。
- @前端：首页改版，等分页接口。
`;

const DESIGN_HTML = `<h1>首页改版方案</h1>
<section id="goal"><h2>目标</h2><p>首屏 1 秒内可交互；把“开始使用”放在第一屏。</p></section>
<section id="layout"><h2>布局</h2><p>左侧导航收进抽屉，桌面宽度下常驻。卡片网格两列，手机一列。</p>
<table><tr><th>区块</th><th>负责人</th><th>状态</th></tr><tr><td>导航</td><td>@前端</td><td>完成</td></tr><tr><td>订单卡片</td><td>@前端</td><td>等接口</td></tr><tr><td>分页接口</td><td>@后端</td><td>进行中</td></tr></table></section>
<section id="api"><h2>接口</h2><p><code>GET /v2/orders?cursor=…&amp;limit=20</code>，按创建时间倒序。</p></section>`;

const PLAN_MD = `# 迭代计划

## 第一周
- 首页骨架、导航抽屉

## 第二周
- 订单列表（分页）
- 支付回调

## 风险
- 支付网关的沙箱环境不稳定
`;

function sectionsOf(content, format) {
  if (format === "md") {
    const out = [];
    let fence = false;
    for (const line of content.split("\n")) {
      if (/^```/.test(line)) fence = !fence;
      const m = !fence && /^##\s+(.+)$/.exec(line);
      if (m) out.push({ id: m[1].trim().toLowerCase().replace(/\s+/g, "-"), title: m[1].trim(), hash: String(line.length) });
    }
    return out;
  }
  return [...content.matchAll(/<section id="([^"]+)"><h2>([^<]+)<\/h2>/g)].map((m) => ({ id: m[1], title: m[2], hash: m[1] }));
}

function member(id, name, kind, device, session, extra = {}) {
  const dev = DEVICES.find((d) => d.id === device);
  return { id, name, prompt: "", device_id: device, device: dev?.name || device, kind, session_id: session, rid: null,
    workdir: "", dir_id: null, access: POLICY[device]?.full === false ? "ask" : "full",
    access_reason: POLICY[device]?.full === false ? "permission_disabled" : "", state: "active",
    online: dev?.online !== false, status: { turn: false, queued: 0 }, added_at: NOW - 86400 * 3, ...extra };
}

function seed(state) {
  const projects = new Map();
  if (state === "empty") return projects;
  const star = {
    id: "p-star", name: "星图", description: "新版首页和订单流程", prompt: "我们在做星图的新版首页和订单流程。改接口先改 docs/api.md。",
    state: state === "paused" ? "paused" : "active", paused_reason: state === "paused" ? "storm" : null,
    settings: { full_access: true, fallback_permission: "ask", memory: { member_id: "m-sec", every_messages: 80, every_chars: 40000 } },
    rev: 12, created_at: NOW - 86400 * 6, updated_at: NOW - 300, owner_seen: null,
    dirs: [
      { id: "d-web", device_id: "dev-mbp", device: "林的 MacBook Pro", path: `${HOME}/code/stargraph/web`, description: "前端代码（React + Vite）" },
      { id: "d-docs", device_id: "dev-mbp", device: "林的 MacBook Pro", path: `${HOME}/code/stargraph/docs`, description: "设计和接口文档" },
      { id: "d-api", device_id: "dev-win", device: "工作电脑", path: "D:\\repos\\stargraph-api", description: "后端服务（Go）" },
    ],
    members: [
      member("m-fe", "前端", "claude", "dev-mbp", "c-7f3a", { dir_id: "d-web", workdir: `${HOME}/code/stargraph/web`, prompt: "负责 web/ 目录下的前端。" }),
      member("m-be", "后端", "codex", "dev-win", "x-77gw", { dir_id: "d-api", workdir: "D:\\repos\\stargraph-api", prompt: "负责订单和支付接口。",
        status: state === "ask-member" ? { turn: true, queued: 0, waiting: "question" } : { turn: false, queued: state === "paused" ? 2 : 0 } }),
      member("m-sec", "秘书", "claude", "dev-mbp", "c-91bd", { prompt: "整理项目记忆。" }),
      member("m-old", "测试", "claude", "dev-lab", "c-gone", { state: "missing", access: "full" }),
    ],
    docs: new Map(),
    messages: [],
  };
  const addDoc = (slug, title, format, content, by, at) => {
    star.docs.set(slug, { id: `doc-${slug}`, slug, title, format, rev: 1, updated_by: by, updated_at: at, created_at: at,
      revs: [{ rev: 1, content, author: by, note: "创建", created_at: at }], memory_upto: null });
  };
  addDoc("memory", "项目记忆", "md", MEMORY_MD, "m:m-sec", NOW - 5400);
  addDoc("homepage", "首页改版方案", "html", DESIGN_HTML, "m:m-fe", NOW - 7000);
  addDoc("plan", "迭代计划", "md", PLAN_MD, "owner", NOW - 86400 * 2);
  // a second revision of the design, with a diff in the timeline
  const design = star.docs.get("homepage");
  design.revs.push({ rev: 2, content: DESIGN_HTML.replace("两列", "两列（宽屏三列）"), author: "m:m-fe", note: "布局：宽屏三列", created_at: NOW - 2000 });
  design.rev = 2; design.updated_at = NOW - 2000;

  const msg = (at, kind, sender, to, body, extra = {}) => {
    const m = { id: newId("m", at), kind, sender, to, body, reply_to: null, hop: 0, created_at: at, attachments: [], rows: [], ...extra };
    star.messages.push(m);
    return m;
  };
  const owner = "owner", fe = "m:m-fe", be = "m:m-be", sec = "m:m-sec";
  msg(NOW - 86400 - 4000, "system", "system", [], "项目已创建，@前端、@后端、@秘书 已加入", { event: "joined" });
  msg(NOW - 86400 - 3000, "message", owner, ["all"], "大家好：这周的目标是首页改版和订单分页。接口以 docs/api.md 为准，有分歧在这里说。",
    { rows: [["m-fe", "taken"], ["m-be", "taken"], ["m-sec", "taken"]] });
  const ask = msg(NOW - 3600, "message", owner, [fe, be], "@前端 @后端 订单列表的分页用 cursor 还是 page？今天定下来。",
    { rows: [["m-fe", "taken"], ["m-be", "taken"]] });
  msg(NOW - 3500, "reply", be, [owner], "建议用 **cursor**：\n\n- 新订单插入时不会跳页\n- 数据库按 `(created_at, id)` 建索引就够\n\n接口草案我写进了 docs/api.md 的「订单」一节。",
    { reply_to: ask.id });
  msg(NOW - 3400, "message", fe, [be], "@后端 cursor 可以。返回里请带上 `next_cursor`，没有下一页时为 null。", { hop: 1, rows: [["m-be", "taken"]] });
  msg(NOW - 3300, "message", be, [fe], "@前端 好，`next_cursor` 加上了。", { hop: 2, rows: [["m-fe", "taken"]] });
  msg(NOW - 2000, "doc_change", fe, [], "修改了「首页改版方案」的「布局」一节", { event: "doc_written", doc: "homepage", rev: 2, sections: ["layout"],
    diff: { removed: ["左侧导航收进抽屉，桌面宽度下常驻。卡片网格两列，手机一列。"], added: ["左侧导航收进抽屉，桌面宽度下常驻。卡片网格两列（宽屏三列），手机一列。"], more: 0 } });
  const long = ["我把首页的加载过程过了一遍，记录如下：", ""];
  for (let i = 1; i <= 14; i++) long.push(`${i}. 第 ${i} 个请求：\`/v2/home/block-${i}\`，平均 ${80 + i * 7} ms，${i % 3 ? "可以并行" : "依赖上一个"}。`);
  long.push("", "结论：把第 3、6、9、12 个改成并行，首屏能快 300 ms 左右。");
  msg(NOW - 1700, "reply", fe, [owner], long.join("\n"));
  msg(NOW - 1500, "message", be, [fe], "@前端 列表接口还要不要返回总数？", { hop: 6, rows: [["m-fe", "skipped", "hop_limit"]] });
  msg(NOW - 1200, "memory_request", "system", [sec], "请整理项目记忆：读取上次整理之后的消息，更新 memory，控制在 12000 字以内，保留决定和约定，删去已完成的细节。",
    { rows: [["m-sec", "taken"]] });
  msg(NOW - 1100, "doc_change", sec, [], "更新了「项目记忆」", { event: "doc_written", doc: "memory", rev: 1,
    diff: { removed: ["- 分页方式待定"], added: ["- 订单列表分页用 cursor，返回 next_cursor（6 月 5 日）。"], more: 0 } });
  if (state === "ask-member") {
    msg(NOW - 240, "message", be, [owner], "@主人 迁移脚本会删掉 `orders_old` 表（约 12 万行），需要先备份吗？我在等你回答。", { hop: 1 });
  } else {
    msg(NOW - 240, "message", be, [owner], "@主人 分页接口已经部署到测试环境，可以联调了。", { hop: 1 });
  }
  if (state === "paused") {
    msg(NOW - 120, "system", "system", [], "项目已暂停：Agent 之间一小时内发起了 60 轮对话", { event: "paused" });
    msg(NOW - 60, "message", owner, [be], "@后端 先别动数据库。", { rows: [["m-be", "held"]] });
  } else {
    msg(NOW - 90, "message", owner, [fe, be], "@前端 @后端 下午三点联调。", { rows: [["m-fe", "taken"], ["m-be", "queued"]],
      attachments: [{ device_id: "dev-mbp", path: `${HOME}/code/stargraph/docs/api.md`, name: "api.md", size: 18234 }] });
  }
  star.owner_seen = star.messages[star.messages.length - 3].id;
  projects.set(star.id, star);

  projects.set("p-blog", {
    id: "p-blog", name: "技术博客", description: "每周一篇，Agent 起草，我来改", prompt: "", state: "active", paused_reason: null,
    settings: { full_access: false, fallback_permission: "edits", memory: { member_id: null, every_messages: 80, every_chars: 40000 } },
    rev: 3, created_at: NOW - 86400 * 20, updated_at: NOW - 86400 * 2, owner_seen: null,
    dirs: [{ id: "d-blog", device_id: "dev-mbp", device: "林的 MacBook Pro", path: `${HOME}/notes/blog`, description: "" }],
    members: [member("m-w", "写手", "claude", "dev-mbp", "c-55aa", { access: "edits", access_reason: "" })],
    docs: new Map([["memory", { id: "doc-memory-b", slug: "memory", title: "项目记忆", format: "md", rev: 1, updated_by: "owner", updated_at: NOW - 86400 * 20, created_at: NOW - 86400 * 20,
      revs: [{ rev: 1, content: "# 项目记忆\n\n## 目标\n\n## 约定\n", author: "owner", note: "模板", created_at: NOW - 86400 * 20 }] }]]),
    messages: [],
  });
  projects.set("p-old", {
    id: "p-old", name: "去年的迁移", description: "", prompt: "", state: "archived", paused_reason: null,
    settings: { full_access: true, fallback_permission: "ask", memory: { member_id: null, every_messages: 80, every_chars: 40000 } },
    rev: 40, created_at: NOW - 86400 * 300, updated_at: NOW - 86400 * 200, owner_seen: null, dirs: [], members: [], docs: new Map(), messages: [],
  });
  return projects;
}

/** The fake /api/projects. */
export function createFakeProjects({ state = "chat", base = "/api/projects" } = {}) {
  const store = seed(state);
  const listeners = new Set();
  const changed = () => { for (const fn of [...listeners]) fn(); };
  const persistent = state !== "paused";

  const names = (p) => Object.fromEntries(p.members.map((m) => [m.id, m.name]));
  const party = (ref, p) => (ref === "owner" ? { type: "owner" } : ref === "system" ? { type: "system" } : ref === "all" ? { type: "all" }
    : { type: "member", id: ref.slice(2), name: names(p)[ref.slice(2)] || "?" });
  const view = (m, p) => {
    const recipients = (m.rows || []).map(([member_id, st, reason]) => ({ member_id, name: names(p)[member_id] || "?", state: st, reason: reason || null }));
    const counts = { taken: 0, queued: 0, held: 0, skipped: 0, total: recipients.length };
    for (const r of recipients) counts[["queued", "notified", "leased"].includes(r.state) ? "queued" : r.state] += 1;
    const out = { id: m.id, kind: m.kind, sender: party(m.sender, p), to: m.to.map((t) => party(t, p)), body: m.body, reply_to: m.reply_to, hop: m.hop,
      created_at: m.created_at, attachments: m.attachments || [], deliveries: counts, recipients,
      hop_stopped: recipients.some((r) => r.reason === "hop_limit"),
      forwardable: recipients.some((r) => r.state === "held" || (r.state === "skipped" && !["self", "left", "missing"].includes(r.reason))) };
    for (const key of ["event", "doc", "rev", "sections", "diff", "upto", "forwarded"]) if (m[key] !== undefined) out[key] = m[key];
    return out;
  };
  const unread = (p) => {
    const fresh = p.messages.filter((m) => (!p.owner_seen || m.id > p.owner_seen) && m.sender !== "owner");
    return { unread: fresh.length, mentions: fresh.filter((m) => m.to.includes("owner")).length };
  };
  const docView = (d) => ({ id: d.id, slug: d.slug, title: d.title, format: d.format, rev: d.rev,
    size: new Blob([d.revs[d.revs.length - 1].content]).size, updated_by: d.updated_by, updated_at: d.updated_at, created_at: d.created_at });
  const summary = (p) => ({ id: p.id, name: p.name, description: p.description, state: p.state, paused_reason: p.paused_reason,
    members: p.members.filter((m) => m.state === "active").length, ...unread(p), full_access: !!p.settings.full_access, updated_at: p.updated_at, created_at: p.created_at });
  const memoryView = (p) => {
    const sec = p.members.find((m) => m.id === p.settings.memory.member_id && m.state === "active");
    const doc = p.docs.get("memory");
    const open = p.messages.filter((m) => m.kind === "memory_request").pop();
    const since = p.messages.filter((m) => m.kind === "message" || m.kind === "reply").slice(-6);
    return { doc: "memory", rev: doc?.rev || 0, size: doc ? docView(doc).size : 0, upto: null,
      since: { messages: since.length, chars: since.reduce((n, m) => n + m.body.length, 0) }, due: false,
      secretary: sec ? { id: sec.id, name: sec.name } : null, request: open ? { message_id: open.id, at: open.created_at, upto: null } : null, long: false };
  };
  const detail = (p) => ({ ...summary(p), prompt: p.prompt, settings: clone(p.settings), rev: p.rev, bytes: 48213, persistent,
    held: p.messages.reduce((n, m) => n + (m.rows || []).filter((r) => r[1] === "held").length, 0),
    dirs: clone(p.dirs), members: clone(p.members), docs: [...p.docs.values()].map(docView), memory: memoryView(p) });
  const find = (pid) => store.get(pid) || null;
  const touch = (p) => { p.rev += 1; p.updated_at = Date.now() / 1000; changed(); };
  const nameTaken = (p, name, except) => p.members.some((m) => m.state !== "left" && m.id !== except && m.name === name);

  function post(p, sender, to, body, extra = {}) {
    const m = { id: newId("m"), kind: "message", sender, to, body, reply_to: null, hop: 0, created_at: Date.now() / 1000, attachments: [], rows: [], ...extra };
    p.messages.push(m);
    p.updated_at = m.created_at;
    changed();
    return m;
  }

  // a member answers a message addressed to it: taken after a moment, a reply a few seconds later
  function simulate(p, m) {
    for (const row of m.rows) {
      if (row[1] !== "queued") continue;
      const who = p.members.find((x) => x.id === row[0]);
      if (!who) continue;
      who.status = { ...who.status, queued: (who.status.queued || 0) + 1 };
      setTimeout(() => {
        row[1] = "taken";
        who.status = { ...who.status, queued: Math.max(0, (who.status.queued || 1) - 1), turn: true };
        changed();
      }, 1200);
      setTimeout(() => {
        who.status = { ...who.status, turn: false };
        const text = who.name === "后端" ? "收到。接口这边没问题，联调时直接找我。" : who.name === "前端" ? "好的，我这边准备好了，页面在 `web/src/pages/Home.tsx`。" : "收到。";
        post(p, `m:${who.id}`, ["owner"], text, { kind: "reply", reply_to: m.id });
      }, 3600 + Math.random() * 1500);
    }
  }

  async function longPoll(p, after, waitS, signal) {
    const fresh = () => p.messages.filter((m) => m.id > after);
    if (fresh().length || !waitS) return;
    await new Promise((resolve) => {
      const done = () => { clearTimeout(timer); listeners.delete(done); signal?.removeEventListener?.("abort", done); resolve(); };
      const timer = setTimeout(done, Math.min(20, Number(waitS) || 0) * 1000);
      listeners.add(done);
      signal?.addEventListener?.("abort", done);
    });
  }

  const enc = encodeURIComponent;
  const api = {
    base,
    async list() {
      await wait(80);
      if (state === "no-gateway") return refuse("这台电脑还没有加入网关：项目存放在网关上", "no_gateway", 503);
      return { projects: [...store.values()].map(summary).sort((a, b) => b.updated_at - a.updated_at), persistent, storage: { bytes: 48213, limit: 1 << 30 } };
    },
    async create(body) {
      await wait(200);
      const name = String(body?.name || "").trim();
      if (!name) return refuse("name is required", "bad_request");
      if ([...store.values()].some((p) => p.name === name)) return refuse(`已经有名为「${name}」的项目`, "name_taken", 409);
      const at = Date.now() / 1000;
      const p = { id: newId("p"), name, description: body.description || "", prompt: body.prompt || "", state: "active", paused_reason: null,
        settings: { full_access: body.settings?.full_access !== false, fallback_permission: body.settings?.fallback_permission || "ask",
          memory: { member_id: null, every_messages: 80, every_chars: 40000 } },
        rev: 1, created_at: at, updated_at: at, owner_seen: null, dirs: [], members: [], docs: new Map(), messages: [] };
      p.docs.set("memory", { id: `doc-memory-${p.id}`, slug: "memory", title: "项目记忆", format: "md", rev: 1, updated_by: "owner", updated_at: at, created_at: at,
        revs: [{ rev: 1, content: "# 项目记忆\n\n## 目标\n\n## 约定\n\n## 已决定\n\n## 进行中\n", author: "owner", note: "模板", created_at: at }] });
      store.set(p.id, p);
      let secretary;
      if (body.secretary) {
        const added = await api.memberAdd(p.id, { ...body.secretary, name: "秘书", prompt: "整理项目记忆。" });
        secretary = added.error ? { error: added.error, code: added.code } : added.member;
        if (!added.error) p.settings.memory.member_id = added.member.id;
      }
      changed();
      return { ...detail(p), ...(secretary ? { secretary } : {}) };
    },
    async mentions() {
      await wait(60);
      if (state === "no-gateway") return refuse("这台电脑还没有加入网关", "no_gateway", 503);
      let total = 0, latest = null;
      for (const p of store.values()) {
        if (p.state === "archived") continue;
        total += unread(p).mentions;
        const newest = p.messages.filter((m) => m.to.includes("owner") && (!p.owner_seen || m.id > p.owner_seen)).pop();
        if (newest && (!latest || newest.id > latest[1].id)) latest = [p, newest];
      }
      return latest ? { unread_mentions: total, latest: { project_id: latest[0].id, project: latest[0].name, message_id: latest[1].id,
        from: names(latest[0])[latest[1].sender.slice(2)] || "?", preview: latest[1].body.slice(0, 120), at: latest[1].created_at } } : { unread_mentions: total };
    },
    async get(pid) { await wait(100); const p = find(pid); return p ? detail(p) : refuse("没有这个项目", "not_found", 404); },
    async update(pid, body) {
      await wait(150);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      if (body.name !== undefined) {
        if ([...store.values()].some((x) => x.name === body.name && x.id !== pid)) return refuse(`已经有名为「${body.name}」的项目`, "name_taken", 409);
        p.name = String(body.name).trim();
      }
      for (const key of ["description", "prompt"]) if (body[key] !== undefined) p[key] = body[key];
      if (body.settings) {
        const s = body.settings;
        if (s.full_access !== undefined) p.settings.full_access = !!s.full_access;
        if (s.fallback_permission) p.settings.fallback_permission = s.fallback_permission;
        if (s.memory) Object.assign(p.settings.memory, s.memory);
        for (const m of p.members) if (m.state === "active") m.access = p.settings.full_access && POLICY[m.device_id]?.full !== false ? "full" : p.settings.fallback_permission;
      }
      if (body.state && body.state !== p.state) {
        const before = p.state;
        p.state = body.state;
        p.paused_reason = body.state === "paused" ? "owner" : null;
        post(p, "system", [], body.state === "paused" ? "项目已暂停" : body.state === "archived" ? "项目已归档" : before === "archived" ? "项目已取消归档" : "项目已恢复",
          { kind: "system", event: body.state === "paused" ? "paused" : body.state });
      }
      touch(p);
      return detail(p);
    },
    async remove(pid, confirm) {
      await wait(150);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      if (confirm !== p.name && confirm !== p.id) return refuse("确认名称不对", "confirm_required");
      store.delete(pid);
      changed();
      return { deleted: pid };
    },
    async resume(pid, deliverHeld) {
      await wait(150);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      p.state = "active"; p.paused_reason = null;
      let delivered = 0;
      for (const m of p.messages) for (const row of m.rows || []) {
        if (row[1] !== "held") continue;
        if (deliverHeld) { row[1] = "queued"; delivered += 1; simulate(p, m); } else { row[1] = "skipped"; row[2] = "dropped"; }
      }
      for (const m of p.members) m.status = { ...m.status, queued: 0 };
      post(p, "system", [], deliverHeld ? `项目已恢复，暂停期间的 ${delivered} 条消息已送出` : "项目已恢复", { kind: "system", event: "resumed" });
      touch(p);
      return { ...detail(p), delivered };
    },

    async dirAdd(pid, body) {
      await wait(150);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      if (!body.path) return refuse("path is required", "bad_request");
      if (p.dirs.some((d) => d.device_id === body.device_id && d.path === body.path)) return refuse("这个目录已经在项目里", "dir_exists", 409);
      const dir = { id: newId("d"), device_id: body.device_id, device: DEVICES.find((d) => (d.gid || d.id) === body.device_id)?.name || body.device_id, path: body.path, description: body.description || "" };
      p.dirs.push(dir);
      touch(p);
      return { dir: clone(dir), project: detail(p) };
    },
    async dirUpdate(pid, did, body) {
      await wait(120);
      const p = find(pid);
      const dir = p?.dirs.find((d) => d.id === did);
      if (!dir) return refuse("没有这个目录", "not_found", 404);
      if (body.description !== undefined) dir.description = body.description;
      if (body.path) dir.path = body.path;
      touch(p);
      return { dir: clone(dir) };
    },
    async dirRemove(pid, did) {
      await wait(120);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      if (p.members.some((m) => m.state === "active" && m.dir_id === did)) return refuse("还有成员在这个目录里工作：先移出它们", "dir_in_use", 409);
      p.dirs = p.dirs.filter((d) => d.id !== did);
      touch(p);
      return { deleted: did };
    },

    async memberAdd(pid, body) {
      await wait(400);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      const name = String(body.name || "").trim();
      if (!name) return refuse("name is required", "bad_request");
      if (nameTaken(p, name)) return refuse(`已经有成员叫 ${name}`, "name_taken", 409);
      if (body.session_id) {
        for (const x of store.values()) if (x.members.some((m) => m.state === "active" && m.session_id === body.session_id)) return refuse(`这个会话已经在项目「${x.name}」里`, "session_in_project", 409);
      }
      const m = member(newId("m-"), name, body.kind, body.device_id, body.session_id || `new-${seq++}`, { prompt: body.prompt || "", dir_id: body.dir_id || null, workdir: body.workdir || "" });
      if (!p.settings.full_access) m.access = p.settings.fallback_permission;
      p.members.push(m);
      post(p, "system", [], `@${name} 加入了项目`, { kind: "system", event: "joined" });
      touch(p);
      return { member: clone(m) };
    },
    async memberUpdate(pid, mid, body) {
      await wait(200);
      const p = find(pid);
      const m = p?.members.find((x) => x.id === mid);
      if (!m) return refuse("没有这个成员", "not_found", 404);
      if (body.name !== undefined) {
        if (nameTaken(p, body.name, mid)) return refuse(`已经有成员叫 ${body.name}`, "name_taken", 409);
        m.name = body.name;
      }
      if (body.prompt !== undefined) m.prompt = body.prompt;
      if (body.retry) { m.state = "active"; m.session_id = `new-${seq++}`; m.access = "full"; }
      touch(p);
      return { member: clone(m) };
    },
    async memberRemove(pid, mid) {
      await wait(200);
      const p = find(pid);
      const m = p?.members.find((x) => x.id === mid);
      if (!m) return refuse("没有这个成员", "not_found", 404);
      m.state = "left";
      if (p.settings.memory.member_id === mid) p.settings.memory.member_id = null;
      post(p, "system", [], `@${m.name} 已移出项目`, { kind: "system", event: "left" });
      touch(p);
      return { member: clone(m) };
    },

    async messages(pid, { before, after, limit = 50, wait: waitS, tick, markRead = true, signal } = {}) {
      const p = find(pid);
      if (!p) { await wait(80); return refuse("没有这个项目", "not_found", 404); }
      if (after) await longPoll(p, after, waitS, signal);
      else await wait(150);
      if (signal?.aborted) return { error: "已取消", code: "aborted", status: 0 };
      let list = p.messages;
      if (before) list = list.filter((m) => m.id < before);
      if (after) list = list.filter((m) => m.id > after);
      const hasMore = !after && list.length > limit;
      list = after ? list.slice(0, limit) : list.slice(-limit);
      const result = { messages: list.map((m) => view(m, p)), has_more: hasMore, tick: (Number(tick) || 0) + 1, state: p.state };
      if (after) {
        const recent = p.messages.slice(-30);
        result.receipts = Object.fromEntries(recent.map((m) => { const v = view(m, p); return [m.id, { deliveries: v.deliveries, recipients: v.recipients, forwardable: v.forwardable }]; }));
      }
      if (!before && markRead && p.messages.length) p.owner_seen = p.messages[p.messages.length - 1].id;
      result.owner_seen = p.owner_seen;
      return result;
    },
    async send(pid, body) {
      await wait(150);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      if (p.state === "archived") return refuse("项目已归档：只能查看", "archived", 409);
      const text = String(body.body || "");
      if (!text.trim()) return refuse("消息是空的", "bad_request");
      const active = p.members.filter((m) => m.state === "active");
      const targets = (body.to || []).includes("all") ? active : active.filter((m) => (body.to || []).includes(`m:${m.id}`));
      const rowState = p.state === "paused" ? "held" : "queued";
      const m = post(p, "owner", body.to || [], text, { reply_to: body.reply_to || null, attachments: body.attachments || [],
        rows: targets.map((t) => [t.id, t.online === false ? "queued" : rowState]) });
      p.owner_seen = m.id;
      if (rowState === "queued") simulate(p, m);
      return { message: view(m, p) };
    },
    async forward(pid, msg) {
      await wait(150);
      const p = find(pid);
      const m = p?.messages.find((x) => x.id === msg);
      if (!m) return refuse("没有这条消息", "not_found", 404);
      let n = 0;
      for (const row of m.rows || []) if (row[1] === "held" || (row[1] === "skipped" && !["self", "left", "missing"].includes(row[2]))) { row[1] = "queued"; row[2] = null; n += 1; }
      if (!n) return refuse("这条消息没有未送达的成员", "nothing_to_forward", 409);
      m.forwarded = { at: Date.now() / 1000 };
      simulate(p, m);
      changed();
      return { message: view(m, p) };
    },
    async search(pid, q, limit = 20) {
      await wait(200);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      const needle = String(q || "").trim().toLowerCase();
      if (!needle) return { hits: [], search: "fts" };
      const mark = (text) => {
        const i = text.toLowerCase().indexOf(needle);
        const start = Math.max(0, i - 24);
        const part = text.slice(start, i + needle.length + 40).replace(/\s+/g, " ");
        const j = part.toLowerCase().indexOf(needle);
        return `${start ? "…" : ""}${part.slice(0, j)}[${part.slice(j, j + needle.length)}]${part.slice(j + needle.length)}…`;
      };
      const hits = [];
      for (const m of [...p.messages].reverse()) if (m.body.toLowerCase().includes(needle)) hits.push({ ref: `msg:${m.id}`, title: m.sender === "owner" ? "我" : `@${names(p)[m.sender.slice(2)] || "系统"}`, snippet: mark(m.body), at: m.created_at });
      for (const d of p.docs.values()) {
        const content = d.revs[d.revs.length - 1].content.replace(/<[^>]+>/g, " ");
        if (content.toLowerCase().includes(needle) || d.title.toLowerCase().includes(needle)) hits.push({ ref: `doc:${d.id}`, title: d.title, snippet: mark(content.includes(needle) ? content : d.title), at: d.updated_at, doc: d.slug, section: null });
      }
      return { hits: hits.slice(0, limit), search: "fts" };
    },
    async consolidate(pid) {
      await wait(200);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      const sec = p.members.find((m) => m.id === p.settings.memory.member_id && m.state === "active");
      if (!sec) return refuse("还没有负责整理项目记忆的成员：在设置里选一个", "no_secretary", 409);
      const m = post(p, "system", [`m:${sec.id}`], "请整理项目记忆：读取上次整理之后的消息，更新 memory。", { kind: "memory_request", rows: [[sec.id, "queued"]] });
      simulate(p, m);
      return { message_id: m.id, memory: memoryView(p) };
    },

    async docs(pid) { await wait(80); const p = find(pid); return p ? { docs: [...p.docs.values()].map(docView) } : refuse("没有这个项目", "not_found", 404); },
    async docCreate(pid, body) {
      await wait(200);
      const p = find(pid);
      if (!p) return refuse("没有这个项目", "not_found", 404);
      const title = String(body.title || "").trim();
      if (!title) return refuse("title is required", "bad_request");
      let slug = body.slug || title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "doc";
      for (let n = 2; p.docs.has(slug) || slug === "memory"; n++) slug = `${slug.replace(/-\d+$/, "")}-${n}`;
      const at = Date.now() / 1000;
      const format = body.format === "md" ? "md" : "html";
      const content = body.content || "";
      p.docs.set(slug, { id: `doc-${slug}-${seq++}`, slug, title, format, rev: 1, updated_by: "owner", updated_at: at, created_at: at, revs: [{ rev: 1, content, author: "owner", note: "创建", created_at: at }] });
      post(p, "owner", [], `新建了文档「${title}」`, { kind: "doc_change", event: "doc_created", doc: slug, rev: 1 });
      touch(p);
      return { doc: docView(p.docs.get(slug)), rev: 1, sections: sectionsOf(content, format), warnings: [] };
    },
    async docGet(pid, doc, rev) {
      await wait(120);
      const d = find(pid)?.docs.get(doc);
      if (!d) return refuse("没有这个文档", "not_found", 404);
      const row = rev ? d.revs.find((r) => r.rev === Number(rev)) : d.revs[d.revs.length - 1];
      if (!row) return refuse("这个版本已被清理", "not_found", 404);
      return { doc: docView(d), rev: row.rev, content: row.content, sections: sectionsOf(row.content, d.format), author: row.author, note: row.note, created_at: row.created_at };
    },
    async docPut(pid, doc, body) {
      await wait(200);
      const p = find(pid);
      const d = p?.docs.get(doc);
      if (!d) return refuse("没有这个文档", "not_found", 404);
      const current = d.revs[d.revs.length - 1].content;
      let content = String(body.content ?? "");
      if (body.base_rev !== undefined && Number(body.base_rev) !== d.rev) {
        if (!body.section) return refuse("文档在你读取之后被改过", "conflict", 409, { rev: d.rev, sections: sectionsOf(current, d.format) });
      }
      if (body.section) {
        if (d.format === "html") {
          const inner = content.replace(/^\s*<section id="[^"]*">([\s\S]*)<\/section>\s*$/, "$1");
          const re = new RegExp(`<section id="${body.section}">[\\s\\S]*?</section>`);
          if (!re.test(current)) return refuse("没有这一节", "no_section", 404);
          content = current.replace(re, `<section id="${body.section}">${inner}</section>`);
        } else {
          const parts = current.split(/(?=^## )/m);
          const index = parts.findIndex((x) => x.startsWith("## ") && x.slice(3).split("\n")[0].trim().toLowerCase().replace(/\s+/g, "-") === body.section);
          if (index < 0) return refuse("没有这一节", "no_section", 404);
          parts[index] = content.endsWith("\n") ? content : `${content}\n`;
          content = parts.join("");
        }
      }
      if (body.title) d.title = body.title;
      const at = Date.now() / 1000;
      d.rev += 1; d.updated_at = at; d.updated_by = "owner";
      d.revs.push({ rev: d.rev, content, author: "owner", note: body.note || null, created_at: at });
      const oldLines = new Set(current.split("\n")), newLines = new Set(content.split("\n"));
      post(p, "owner", [], body.section ? `修改了「${d.title}」的一节` : `修改了「${d.title}」`, { kind: "doc_change", event: "doc_written", doc: d.slug, rev: d.rev,
        diff: { removed: [...oldLines].filter((l) => l.trim() && !newLines.has(l)).slice(0, 5), added: [...newLines].filter((l) => l.trim() && !oldLines.has(l)).slice(0, 5), more: 0 } });
      touch(p);
      return { doc: docView(d), rev: d.rev, sections: sectionsOf(content, d.format), warnings: /<script/i.test(content) ? ["去掉了 1 个 <script>"] : [] };
    },
    async docDelete(pid, doc) {
      await wait(150);
      const p = find(pid);
      const d = p?.docs.get(doc);
      if (!d) return refuse("没有这个文档", "not_found", 404);
      if (doc === "memory") return refuse("项目记忆不能删除", "forbidden", 403);
      p.docs.delete(doc);
      post(p, "owner", [], `删除了文档「${d.title}」`, { kind: "doc_change", event: "doc_deleted", doc });
      touch(p);
      return { deleted: doc };
    },
    async docRevs(pid, doc) {
      await wait(120);
      const d = find(pid)?.docs.get(doc);
      if (!d) return refuse("没有这个文档", "not_found", 404);
      return { doc: docView(d), revs: [...d.revs].reverse().map((r) => ({ rev: r.rev, author: r.author, note: r.note, created_at: r.created_at, size: new Blob([r.content]).size })) };
    },
    async docRevert(pid, doc, rev) {
      const d = find(pid)?.docs.get(doc);
      const row = d?.revs.find((r) => r.rev === Number(rev));
      if (!row) return refuse("这个版本已被清理", "not_found", 404);
      return api.docPut(pid, doc, { op: "replace", content: row.content, base_rev: d.rev, note: `回滚到第 ${rev} 版` });
    },
    async docDraft(pid, doc, content) {
      await wait(120);
      const id = `dr_${seq++}`;
      drafts.set(id, { content: String(content || "").replace(/<script[\s\S]*?<\/script>/gi, ""), doc });
      return { draft_id: id, warnings: /<script/i.test(content) ? ["去掉了 1 个 <script>"] : [], expires_in: 600 };
    },
    /** The real server answers a sandboxed text/html page; here a data: URL of the same wrapped document. */
    viewUrl(pid, doc, { rev, draft, theme = "light" } = {}) {
      const p = find(pid);
      const d = p?.docs.get(doc);
      let content = "", title = d?.title || "预览";
      if (draft && drafts.has(draft)) content = drafts.get(draft).content;
      else if (d) content = (rev ? d.revs.find((r) => r.rev === Number(rev)) : d.revs[d.revs.length - 1])?.content || "";
      return `data:text/html;charset=utf-8,${enc(wrapDocument(content, title, theme))}`;
    },
  };
  const drafts = new Map();
  return api;
}

function wrapDocument(content, title, theme) {
  const dark = theme === "dark";
  const css = `:root{color-scheme:${dark ? "dark" : "light"}}body{margin:0;padding:24px 28px 48px;max-width:860px;font:15px/1.65 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;` +
    `background:${dark ? "#1f1f1f" : "#ffffff"};color:${dark ? "#e8e8e8" : "#1f1f1f"}}h1{font-size:1.6em;margin:.2em 0 .6em}h2{font-size:1.2em;margin:1.4em 0 .4em}` +
    `table{border-collapse:collapse;margin:.6em 0}td,th{border:1px solid ${dark ? "#444" : "#ddd"};padding:6px 10px;text-align:left}code{font-family:ui-monospace,monospace;font-size:.92em;` +
    `background:${dark ? "#2c2c2c" : "#f3f3f3"};padding:1px 4px;border-radius:4px}a{color:${dark ? "#8ab4ff" : "#2357d9"}}`;
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>${title.replace(/[<&]/g, "")}</title><style>${css}</style></head><body>${content}</body></html>`;
}
