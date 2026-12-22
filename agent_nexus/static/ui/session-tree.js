// Forks nested under the session they came from, in the chat's session list (docs/agent-chat.md §3).
// Pure helpers (no DOM): chat.js renders the rows; tests/session_tree.test.cjs tests them from node.
//
// A session is {kind, id, forked_from?, detached?, pinned?, archived?, hidden?, updated_at}. forked_from names a
// session of the same kind: Codex's session_meta.forked_from_id, Claude Code's forkedFrom.sessionId, or the
// console's own metadata for a fork made with 分叉继续. detached (移出到顶层) is the owner's choice, stored in that
// metadata on the device, so it is the same on every device and for every viewer.

/** The deepest indent; deeper forks keep it (their aria-level still says the real depth). */
export const MAX_INDENT = 3;

export const sessionKey = (s) => s.sidebarHost === undefined ? `${s.kind}:${s.id}`
  : JSON.stringify([s.sidebarHost, s.kind, s.id]);
const parentKey = (s) => (s.forked_from ? sessionKey({ ...s, id: s.forked_from }) : "");
const seconds = (value) => {
  if (typeof value === "number") return value > 1e12 ? value / 1000 : value;
  const parsed = Date.parse(value || "");
  return Number.isFinite(parsed) ? parsed / 1000 : 0;
};

/**
 * Build the fork tree of the sessions one list group shows (already filtered by CLI, search and archive state).
 * A session nests under its parent when it has forked_from, the parent is in `list`, it is not detached and not
 * pinned (`root(s)`, default: s.pinned). Forks of forks nest too; a cycle is broken at the session seen first.
 * Returns {roots, nodes}: node = {s, key, parent: node|null, children: node[], latest}; roots and children are
 * sorted newest first, a root by the newest activity in its whole subtree (an active fork lifts its parent).
 */
export function forkTree(list, { root = (s) => !!s.pinned, time = seconds } = {}) {
  const nodes = new Map();
  for (const s of list || []) if (s && !nodes.has(sessionKey(s))) nodes.set(sessionKey(s), { s, key: sessionKey(s), parent: null, children: [], latest: time(s.updated_at) });
  for (const node of nodes.values()) {
    const { s } = node;
    const up = nodes.get(parentKey(s));
    if (!up || up === node || s.detached || root(s)) continue;
    // never close a loop (a→b→a in damaged metadata): the parent's own chain must not reach this session
    let walk = up, loop = false;
    for (let guard = 0; walk && guard < nodes.size; guard += 1, walk = walk.parent) if (walk === node) { loop = true; break; }
    if (loop) continue;
    node.parent = up;
    up.children.push(node);
  }
  const settle = (node) => {
    for (const child of node.children) node.latest = Math.max(node.latest, settle(child));
    node.children.sort((a, b) => time(b.s.updated_at) - time(a.s.updated_at));
    return node.latest;
  };
  const roots = [...nodes.values()].filter((node) => !node.parent);
  for (const node of roots) settle(node);
  roots.sort((a, b) => b.latest - a.latest);
  return { roots, nodes };
}

/** Number of forks under a node, all levels. */
export function forkCount(node) {
  return node.children.reduce((sum, child) => sum + 1 + forkCount(child), 0);
}

/**
 * The rows of some roots in list order: [{s, key, node, depth, level, forks, collapsed, forced}]. depth is the
 * indent (0..MAX_INDENT), level the real depth + 1 (aria-level), forks the number of forks under it, all levels
 * (the 「N 个分叉」 line: what a fold hides). A collapsed parent (collapsed[key]) hides its forks, unless `expandAll`
 * (a search) or the open session (`openKey`) is one of them: its ancestors always open. `forced` says why a
 * parent is held open whatever its stored state ("search" | "open"; null otherwise), so its toggle can't fold it.
 */
export function flattenTree(roots, { collapsed = {}, openKey = "", expandAll = false } = {}) {
  const rows = [];
  const holdsOpen = (node) => node.key === openKey || node.children.some(holdsOpen);
  const walk = (node, level) => {
    const forks = forkCount(node);
    const forced = !forks ? null : expandAll ? "search" : node.children.some(holdsOpen) ? "open" : null;
    const shut = forks > 0 && !forced && !!collapsed[node.key];
    rows.push({ s: node.s, key: node.key, node, depth: Math.min(level, MAX_INDENT), level: level + 1, forks, collapsed: shut, forced });
    if (!shut) for (const child of node.children) walk(child, level + 1);
  };
  for (const node of roots) walk(node, 0);
  return rows;
}

/**
 * The 「分叉自 …」 line of a fork that is not nested under its parent (null for any other row): pinned or
 * detached ones name the parent; a fork whose parent is not in its group says why.
 * `all`: every session the device listed (Map key → session), `shown`: the keys of the group's rows' tree.
 */
export function forkHint(s, node, { all, shown, title = (x) => x.alias || x.title || "（无标题）" } = {}) {
  if (!s?.forked_from || node?.parent) return null;
  const parent = all?.get(parentKey(s)) || null;
  if (!parent) return { text: "分叉自 …（原会话已删除或不在列表里）", parent: null, missing: true };
  const name = title(parent);
  if (parent.hidden) return { text: `分叉自 ${name}（原会话已从列表移除）`, parent, missing: true };
  if (shown?.has(parentKey(s))) return { text: `分叉自 ${name}`, parent, missing: false };
  if (parent.archived && !s.archived) return { text: `分叉自 ${name}（原会话已归档）`, parent, missing: true };
  if (!parent.archived && s.archived) return { text: `分叉自 ${name}`, parent, missing: true };
  return { text: `分叉自 ${name}（原会话不在筛选里）`, parent, missing: true };
}

/**
 * The list's sections from the visible sessions: {pinned, recent, archived}, each the rows of flattenTree.
 * Pinned and recent sessions share one tree, so a pinned parent keeps its forks under it in 置顶 and a pinned
 * fork stays in 置顶 with its 「分叉自」 line; archived ones form their own tree (archiving a parent leaves its
 * forks in 最近, at the top level, with a hint).
 */
export function sessionSections(visible, { all, collapsed = {}, openKey = "", expandAll = false, title } = {}) {
  const index = all instanceof Map ? all : new Map((all || visible).map((s) => [sessionKey(s), s]));
  const live = forkTree(visible.filter((s) => !s.archived));
  const gone = forkTree(visible.filter((s) => s.archived));
  const hinted = (rows, tree) => rows.map((row) => ({ ...row, hint: forkHint(row.s, row.node, { all: index, shown: tree.nodes, title }) }));
  const opts = { collapsed, openKey, expandAll };
  return {
    pinned: hinted(flattenTree(live.roots.filter((n) => n.s.pinned), opts), live),
    recent: hinted(flattenTree(live.roots.filter((n) => !n.s.pinned), opts), live),
    archived: hinted(flattenTree(gone.roots, opts), gone),
  };
}

/** The 右键 menu's fork items for a session: [{action, label, disabled?, title?}] (§3). */
export function forkMenuItems(s, { nested, all }) {
  if (!s?.forked_from) return [];
  const parent = all?.get(parentKey(s)) || null;
  const items = [];
  if (nested) items.push({ action: "detach", label: "移出到顶层" });
  else if (s.detached) {
    const why = !parent || parent.hidden ? "原会话不在列表里"
      : parent.archived && !s.archived ? "原会话已归档"
      : !parent.archived && s.archived ? "这个分叉已归档"
      : s.pinned ? "置顶的会话显示在置顶里" : null;
    items.push(why ? { action: "attach", label: "放回原会话", disabled: true, title: why } : { action: "attach", label: "放回原会话" });
  }
  if (parent && !parent.hidden) items.push({ action: "parent", label: "打开原会话" });
  return items;
}
