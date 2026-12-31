// Git: a working copy's changes, history and branches.
import { attempt, blank, button, el, follow, form, mount, segmented, table, toast, tool, trouble, when } from "/ui/sd-kit.js";
import { paint } from "/ui/sd-paint.js";

const STATE = { M: "修改", A: "新增", D: "删除", R: "改名", U: "冲突", "?": "新文件" };
const RECENT = "anx.sd.repos";

export function open(win, args, shell) {
  const { desk } = shell;
  let path = args.path || "", data = null, page = "changes", list = null;
  const key = `${RECENT}.${shell.device}`, recent = () => { try { return JSON.parse(localStorage.getItem(key)) || []; } catch { return []; } };
  const holder = el("div", { class: "sd-hold" }), diff = el("pre", { class: "sd-diff" });
  mount(win.body, holder);
  win.onClose(() => list?.dispose());
  win.state = () => ({ path });
  function home() {
    path = ""; win.title("Git"); win.tools([], [button("克隆仓库", "download", clone), button("打开仓库", "folder", ask, "btn-primary")]);
    const some = recent();
    mount(holder, some.length ? el("div", { class: "sd-pane" }, el("section", { class: "sd-group" }, el("h3", {}, "最近打开"), el("div", { class: "sd-rows" }, some.map((p) => el("div", { class: "sd-row" }, el("div", { class: "sd-row-text" }, el("b", {}, p.split("/").pop()), el("span", {}, p)), button("打开", "", () => load(p))))))) : blank("folder", "打开一个 Git 仓库", "", button("打开仓库", "folder", ask, "btn-primary")));
  }
  async function ask() { const v = await form(win, { title: "打开仓库", fields: [{ name: "path", label: "文件夹", mono: true, required: true, value: `${shell.facts.home}/` }], ok: "打开" }); if (v) load(v.path.trim()); }
  async function clone() { const v = await form(win, { title: "克隆仓库", wide: true, fields: [{ name: "url", label: "地址", mono: true, required: true, placeholder: "https://example.com/me/app.git" }, { name: "path", label: "放在哪个文件夹里", mono: true, required: true, value: shell.facts.home }, { name: "name", label: "文件夹名", placeholder: "留空用仓库的名字" }], ok: "克隆" }); if (!v) return; const name = v.name || v.url.replace(/\/+$/, "").split(/[/:]/).pop().replace(/\.git$/, ""); await attempt(async () => { const job = await follow(win, desk, await desk.call("git.act", { action: "clone", path: v.path, url: v.url.trim(), name })); if (job?.state === "done") load(`${v.path.replace(/\/$/, "")}/${name}`); }); }
  async function load(next = path) {
    if (!data || next !== path) mount(holder, el("div", { class: "sd-loading" }, el("span", { class: "spinner" })));
    try { data = await desk.call("git.show", { path: next }); path = data.path; localStorage.setItem(key, JSON.stringify([path, ...recent().filter((p) => p !== path)].slice(0, 12))); draw(); } catch (error) { data = null; win.tools([button("返回", "chevron-left", home)], []); mount(holder, trouble(error, error.code === "not_git" ? home : () => load(next))); }
  }
  const act = async (action, body = {}, done = "") => { await attempt(async () => { const job = await follow(win, desk, await desk.call("git.act", { path, action, ...body }), { done }); if (!job && done) toast(done); }); load(); };
  function draw() {
    win.title(path.split("/").pop(), data.branch);
    const branch = el("select", { class: "select", "aria-label": "分支", onchange: () => act("checkout", { branch: branch.value }, `已切换到 ${branch.value}`) }, [...new Set([data.branch, ...data.branches])].map((b) => el("option", { value: b, selected: b === data.branch }, b)));
    win.tools([tool("返回", "chevron-left", home), branch, segmented([["changes", `改动${data.files.length ? ` ${data.files.length}` : ""}`], ["log", "历史"]], page, (v) => { page = v; draw(); })],
      [button(data.behind ? `拉取 ${data.behind}` : "拉取", "download", () => act("pull", {}, "已拉取")), button(data.ahead ? `推送 ${data.ahead}` : "推送", "upload", () => act("push", {}, "已推送")), page === "changes" && data.files.length ? button("提交", "check", commit, "btn-primary") : null, tool("刷新", "refresh-cw", () => load())].filter(Boolean));
    list?.dispose();
    list = page === "changes" ? table({ columns: [{ key: "state", label: "", width: "64px", render: (f) => STATE[f.state.replace(".", "")[0]] || f.state }, { key: "path", label: "文件", render: (f) => f.path }], id: (f) => f.path, empty: "没有改动", onSelect: ([f]) => f && show({ file: f.path }), onOpen: (f) => shell.openFile(`${path}/${f.path}`), menu: ([f]) => (f ? [{ label: "用编辑器打开", icon: "pencil", run: () => shell.openFile(`${path}/${f.path}`) }] : []) })
      : table({ columns: [{ key: "text", label: "说明", render: (c) => [...(c.refs ? c.refs.split(", ").map((r) => el("span", { class: "sd-ref" }, r.replace("HEAD -> ", ""))) : []), document.createTextNode(c.text)] }, { key: "by", label: "作者", width: "100px", from: 460, render: (c) => c.by }, { key: "at", label: "时间", width: "130px", from: 380, render: (c) => when(c.at) }], id: (c) => c.id + c.at, empty: "还没有提交", onSelect: ([c]) => c && show({ commit: c.id }) });
    diff.textContent = page === "changes" ? "选择一个文件查看改动" : "选择一个提交查看内容";
    mount(holder, el("div", { class: "sd-pair" }, list.el, diff));
    list.set(page === "changes" ? data.files : data.commits);
  }
  async function show(what) { diff.textContent = "…"; try { const { text } = await desk.call("git.diff", { path, ...what }); diff.innerHTML = text ? paint(text, "diff") : "没有文字改动（新文件或二进制文件）"; } catch (error) { diff.textContent = error.message; } }
  async function commit() { const v = await form(win, { title: `提交 ${data.files.length} 个文件的改动`, fields: [{ name: "message", label: "说明", type: "textarea", required: true }], ok: "提交" }); if (v) act("commit", { message: v.message }, "已提交"); }
  if (path) load(path); else home();
}
