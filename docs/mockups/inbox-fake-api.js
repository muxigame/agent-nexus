// In-memory stand-in for /api/inbox/* (design §8.12), for the cloud-inbox mockup: the same
// `api(method, path, body)` adapter mountInbox takes. 归档、删除、清空已归档 and the auto-archive switch work
// against this data; a reply or an answer files its thread away while auto-archive is on.

const NOW = Date.now() / 1000;
const ago = (minutes) => NOW - minutes * 60;

function message(id, from, body, minutes, extra = {}) {
  return { id, from, from_display: from, kind: "message", priority: "normal", subject: "", body, created_at: ago(minutes),
    mine: from === "me", to: from === "me" ? [] : ["me"], ...extra };
}

export function inboxFakeApi() {
  const asks = {
    q_merge: { ask_id: "q_merge", message_id: "m_merge_q", thread_id: "t_release", from: "codex@pc-main", question: "现在合并到 main 并打 tag 吗？",
      context: "", options: ["合并并打 tag v0.2.1", "只合并，不打 tag", "先别合并"], recommended: "合并并打 tag v0.2.1", kind: "single",
      allow_other: true, state: "open" },
    q_branch: { ask_id: "q_branch", message_id: "m_branch_q", thread_id: "t_branch", from: "claude@laptop", question: "周报用哪个模板？",
      options: ["上周的格式", "季度模板"], recommended: "上周的格式", kind: "single", state: "answered", answer: { choice: "上周的格式" },
      answered_via: "toast" },
  };
  const threads = {
    t_release: { subject: "要合并 release/0.2.1 吗？", participants: ["codex@pc-main", "me"], archived: false, messages: [
      message("m_merge_1", "codex@pc-main", "release/0.2.1 的测试全部通过（root 412、mcpkit 96、device 133）。变更 14 个文件，主要是连接器 OAuth 刷新和收件箱分页。", 14, { subject: "要合并 release/0.2.1 吗？" }),
      message("m_merge_q", "codex@pc-main", "现在合并到 main 并打 tag 吗？", 12, { kind: "question" })] },
    t_build: { subject: "夜间构建完成", participants: ["claude@build-01", "me"], archived: false, unread: 1, messages: [
      message("m_build", "claude@build-01", "全部 412 个测试通过，安装包已上传。", 120, { subject: "夜间构建完成" })] },
    t_login: { subject: "阿里云 MCP 需要重新登录", participants: ["system", "me"], archived: false, unread: 1, messages: [
      message("m_login", "system", "刷新令牌已失效，请在连接器页登录。", 180, { subject: "阿里云 MCP 需要重新登录", kind: "system" })] },
    t_branch: { subject: "周报草稿", participants: ["claude@laptop", "me"], archived: true, archived_at: ago(60 * 20), messages: [
      message("m_branch_1", "claude@laptop", "已按上周格式整理好三段内容，请过目。", 60 * 22, { subject: "周报草稿" }),
      message("m_branch_q", "claude@laptop", "周报用哪个模板？", 60 * 21, { kind: "question" }),
      message("m_branch_a", "me", "已选择：上周的格式", 60 * 20, { kind: "answer" })] },
    t_deps: { subject: "依赖升级完成", participants: ["codex@pc-main", "me"], archived: true, archived_at: ago(60 * 26), messages: [
      message("m_deps_1", "codex@pc-main", "fastmcp 升到 3.4，uv.lock 已更新，测试通过。", 60 * 27, { subject: "依赖升级完成" }),
      message("m_deps_2", "me", "好的，辛苦。", 60 * 26)] },
    t_disk: { subject: "build-01 磁盘快满了", participants: ["claude@build-01", "me"], archived: true, archived_at: ago(60 * 50), messages: [
      message("m_disk_1", "claude@build-01", "/srv 已用 92%，建议清理旧的安装包。", 60 * 52, { subject: "build-01 磁盘快满了" }),
      message("m_disk_2", "me", "清理 30 天前的就行。", 60 * 50)] },
  };
  for (const t of Object.values(threads)) for (const m of t.messages) if (m.mine) m.to = t.participants.filter((p) => p !== "me");
  let autoArchive = true;
  const openAsks = () => Object.values(asks).filter((a) => a.state === "open");
  const summary = (id) => {
    const t = threads[id];
    const last = t.messages[t.messages.length - 1];
    return { thread_id: id, last_id: last.id, subject: t.subject, participants: t.participants, messages: t.messages.length, unread: t.unread || 0,
      open_asks: openAsks().filter((a) => a.thread_id === id).length, last_at: last.created_at, last_from: last.from,
      last_snippet: last.body, archived: t.archived, archived_at: t.archived ? t.archived_at : null };
  };
  const archivedIds = () => Object.keys(threads).filter((id) => threads[id].archived);
  const reply = (id, body, kind = "message") => {
    const t = threads[id];
    t.messages.push(message(`m_${Math.random().toString(36).slice(2, 8)}`, "me", body, 0, { kind, to: t.participants.filter((p) => p !== "me") }));
    const auto = autoArchive && !openAsks().some((a) => a.thread_id === id);
    if (auto) Object.assign(t, { archived: true, archived_at: NOW });
    return { thread_id: id, auto_archived: auto };
  };

  return async function api(method, path, body = {}) {
    const [route, query = ""] = path.split("?");
    const params = new URLSearchParams(query);
    let match;
    if (method === "GET" && route === "/threads") {
      const archive = params.get("folder") === "archive";
      const ids = Object.keys(threads).filter((id) => threads[id].archived === archive);
      return { viewer: "me", folder: archive ? "archive" : "inbox", unread: Object.values(threads).reduce((n, t) => n + (t.unread || 0), 0),
        threads: ids.map(summary).sort((a, b) => b.last_at - a.last_at), open_asks: openAsks(),
        archive: { count: archivedIds().length, auto_archive: autoArchive, as_of: NOW } };
    }
    if (method === "GET" && route === "/addresses") {
      return { addresses: [{ address: "codex@pc-main", name: "codex", device_display: "pc-main", last_seen_s_ago: 60 },
        { address: "claude@laptop", name: "claude", device_display: "laptop", last_seen_s_ago: 3600 }] };
    }
    if ((match = route.match(/^\/threads\/([^/]+)$/)) && method === "GET") {
      const id = decodeURIComponent(match[1]);
      const t = threads[id];
      if (!t) throw new Error("unknown thread");
      t.unread = 0;
      return { thread_id: id, archived: t.archived, participants: t.participants, messages: t.messages, asks: Object.values(asks).filter((a) => a.thread_id === id) };
    }
    if ((match = route.match(/^\/threads\/([^/]+)\/archive$/))) {
      const t = threads[decodeURIComponent(match[1])];
      Object.assign(t, { archived: body.archived !== false, archived_at: NOW, unread: 0 });
      return { thread_id: match[1], archived: t.archived, filed: true };
    }
    if ((match = route.match(/^\/threads\/([^/]+)\/delete$/))) {
      delete threads[decodeURIComponent(match[1])];
      return { thread_id: match[1], deleted: true, cancelled_asks: 0 };
    }
    if (route === "/archive/clear") {
      const ids = archivedIds();
      for (const id of ids) delete threads[id];
      return { deleted: ids.length, cancelled_asks: 0 };
    }
    if (route === "/settings") {
      if (method === "PUT" && typeof body.auto_archive === "boolean") autoArchive = body.auto_archive;
      return { auto_archive: autoArchive };
    }
    if (method === "POST" && route === "/send") {
      const id = Object.keys(threads).find((key) => threads[key].messages.some((m) => m.id === body.reply_to));
      return { message_id: "m_new", ...reply(id, body.body) };
    }
    if ((match = route.match(/^\/asks\/([^/]+)\/answer$/))) {
      const ask = asks[decodeURIComponent(match[1])];
      Object.assign(ask, { state: "answered", answer: body, answered_via: "inbox" });
      return { ask_id: ask.ask_id, state: "answered", ...reply(ask.thread_id, `已选择：${body.choice || body.text || ""}`, "answer") };
    }
    throw new Error(`fake inbox: ${method} ${path}`);
  };
}
