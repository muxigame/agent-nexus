// /api/projects… for the 项目 page (docs/projects.md §4.1, §12.2): the same routes in both consoles (the local
// console proxies them to the gateway through hub_call project_local).
//
//   import { projectApi } from "/ui/project-wire.js";
//   const projects = projectApi();
//   const { projects: list, error, code } = await projects.list();
//
// Every call answers the server's JSON, or {error, code, status, ...} for a refusal or a transport failure -- it
// never throws (like agent-wire.js post), so the page can show `no_gateway`, `conflict` (409 with the current rev),
// `rate_limited` and the rest in its own words.

import { fetchJSON } from "./ui.js";

const enc = encodeURIComponent;

/** fetchJSON without throwing: a refusal comes back as {error, code, status, ...the server's extra fields}. */
async function request(path, { method = "GET", body, signal } = {}) {
  try {
    return await fetchJSON(path, { method, body, quiet: true, signal, keepCache: method !== "GET" });
  } catch (error) {
    if (error?.name === "AbortError") return { error: "已取消", code: "aborted", status: 0 };
    const data = error?.data;
    if (data && typeof data === "object" && (data.error || data.code)) {
      return { ...data, error: String(data.error || data.code), code: data.code || `http_${error.status || 0}`, status: error.status || 0 };
    }
    return { error: error?.message || "请求失败", code: error?.status ? `http_${error.status}` : "network", status: error?.status || 0 };
  }
}

function query(params) {
  const q = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) if (value !== undefined && value !== null && value !== "") q.set(key, String(value));
  const text = q.toString();
  return text ? `?${text}` : "";
}

/** The page's transport for /api/projects (base: where the routes are mounted). */
export function projectApi(base = "/api/projects") {
  const p = (pid) => `${base}/${enc(pid)}`;
  const d = (pid, doc) => `${p(pid)}/docs/${enc(doc)}`;
  return {
    base,
    list: () => request(base),
    create: (body) => request(base, { method: "POST", body }),
    mentions: () => request(`${base}/mentions`),
    get: (pid) => request(p(pid)),
    update: (pid, body) => request(p(pid), { method: "PATCH", body }),
    /** Delete needs the project's name (or id) as confirmation, checked by the server too. */
    remove: (pid, confirm) => request(`${p(pid)}${query({ confirm })}`, { method: "DELETE" }),
    resume: (pid, deliverHeld) => request(`${p(pid)}/resume`, { method: "POST", body: { deliver_held: !!deliverHeld } }),

    dirAdd: (pid, body) => request(`${p(pid)}/dirs`, { method: "POST", body }),
    dirUpdate: (pid, did, body) => request(`${p(pid)}/dirs/${enc(did)}`, { method: "PATCH", body }),
    dirRemove: (pid, did) => request(`${p(pid)}/dirs/${enc(did)}`, { method: "DELETE" }),

    memberAdd: (pid, body) => request(`${p(pid)}/members`, { method: "POST", body }),
    memberUpdate: (pid, mid, body) => request(`${p(pid)}/members/${enc(mid)}`, { method: "PATCH", body }),
    memberRemove: (pid, mid) => request(`${p(pid)}/members/${enc(mid)}`, { method: "DELETE" }),

    /** The timeline: {before} pages back, {after, wait, tick} long-polls (wait ≤ 20 s; `signal` stops it). */
    messages: (pid, { before, after, limit, wait, tick, markRead = true, signal } = {}) =>
      request(`${p(pid)}/messages${query({ before, after, limit, wait, tick, mark_read: markRead ? undefined : 0 })}`, { signal }),
    send: (pid, body) => request(`${p(pid)}/messages`, { method: "POST", body }),
    forward: (pid, msg) => request(`${p(pid)}/messages/${enc(msg)}/forward`, { method: "POST", body: {} }),
    search: (pid, q, limit = 20) => request(`${p(pid)}/search${query({ q, limit })}`),
    consolidate: (pid) => request(`${p(pid)}/memory/consolidate`, { method: "POST", body: {} }),

    docs: (pid) => request(`${p(pid)}/docs`),
    docCreate: (pid, body) => request(`${p(pid)}/docs`, { method: "POST", body }),
    docGet: (pid, doc, rev) => request(`${d(pid, doc)}${query({ rev })}`),
    docPut: (pid, doc, body) => request(d(pid, doc), { method: "PUT", body }),
    docDelete: (pid, doc) => request(d(pid, doc), { method: "DELETE" }),
    docRevs: (pid, doc) => request(`${d(pid, doc)}/revs`),
    docRevert: (pid, doc, rev) => request(`${d(pid, doc)}/revert`, { method: "POST", body: { rev } }),
    docDraft: (pid, doc, content) => request(`${d(pid, doc)}/drafts`, { method: "POST", body: { content } }),
    /** The sandboxed page of a document (§10.3): loaded only into an iframe without allow-scripts / allow-same-origin. */
    viewUrl: (pid, doc, { rev, draft, theme = "light" } = {}) => `${d(pid, doc)}/view${query({ rev, draft, theme })}`,
  };
}
