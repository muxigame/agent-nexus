// How the chat shows a tool call (docs/agent-chat.md §4): a short, localized name instead of
// "mcp__claude_ai_agent-nexus__exec_command", the argument that matters (the command, the file, the pattern...) as its
// title, and readable input / output in the expanded body. Pure helpers (no DOM): chat.js renders them,
// tests/tool_format.test.cjs tests them from node. Nothing is lost: `raw` keeps the full name for the tooltip.
//
//   toolDisplay(ev)                 -> {label, tool, server, raw, title, detail, file, device, inner}
//   formatToolOutput(output, {name}) -> {text, exitCode, meta: [chips], lang, json, badChip}
//   formatToolInput(input, {name})   -> {blocks: [{label, text, code}], fields: [[key, value]], text}

/** Short Chinese verbs; keys are lower-case tool names with any MCP server prefix stripped. */
export const TOOL_LABELS = {
  // Agent Nexus
  exec_command: "执行命令", exec_wait: "等待命令", write_stdin: "输入", exec_kill: "结束命令", exec_list: "命令列表",
  file_read: "读取", file_write: "写入", edit_file: "编辑", patch_file: "编辑", file_list: "列目录", file_glob: "查找文件",
  file_grep: "搜索", file_stat: "文件信息", file_copy: "复制", file_copy_status: "复制进度", view_image: "查看图片",
  device_list: "设备列表", use_device: "选择设备", use_workspace: "选择工作区", device_info: "设备信息", screenshot: "截图",
  mail_send: "发邮件", mail_inbox: "收件箱", mail_read: "读邮件", mail_wait: "等邮件", mail_who: "在线会话",
  ask_user: "提问", toolsearch: "查找工具", mcplist: "MCP 列表",
  // Claude Code / Codex built-ins
  bash: "执行命令", shell: "执行命令", local_shell: "执行命令", bashoutput: "命令输出", killshell: "结束命令", killbash: "结束命令",
  read: "读取", write: "写入", edit: "编辑", multiedit: "编辑", notebookedit: "编辑笔记本", apply_patch: "编辑",
  grep: "搜索", glob: "查找文件", ls: "列目录", webfetch: "抓取网页", websearch: "网页搜索", web_search: "网页搜索",
  task: "子代理", agent: "子代理", todowrite: "任务清单", todo_list: "任务清单", update_plan: "计划", plan: "计划",
  exitplanmode: "结束计划", askuserquestion: "提问", skill: "技能", slashcommand: "命令",
  // API runs (docs/agent-chat.md §16.4)
  read_file: "读取", write_file: "写入", list_dir: "列目录", run_command: "执行命令",
  // ACP tool kinds
  execute: "执行命令", delete: "删除", move: "移动", search: "搜索", think: "思考", fetch: "抓取网页", switch_mode: "切换模式",
};

const str = (v) => (typeof v === "string" ? v : "");
const oneLine = (text, max = 200) => {
  const line = String(text || "").replace(/\s+/g, " ").trim();
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
};
const isObj = (v) => !!v && typeof v === "object" && !Array.isArray(v);
const cmdText = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string").join(" ") : str(v));

/** "a/b/c.txt" -> "c.txt" (either separator; a trailing separator is kept off). */
export function baseName(path) {
  const clean = String(path || "").replace(/[\\/]+$/, "");
  const cut = Math.max(clean.lastIndexOf("/"), clean.lastIndexOf("\\"));
  return (cut >= 0 ? clean.slice(cut + 1) : clean) || String(path || "");
}

/**
 * The tool and its server from a raw name: "mcp__<server>__<tool>" (the server may hold "_" and "-",
 * e.g. claude_ai_agent-nexus), "<server>.<tool>" (Codex mcp_tool_call), "<server>/<tool>".
 */
export function splitToolName(raw) {
  const name = String(raw || "").trim();
  if (name.startsWith("mcp__")) {
    const rest = name.slice(5);
    const cut = rest.lastIndexOf("__");
    if (cut > 0 && cut < rest.length - 2) return { server: rest.slice(0, cut), tool: rest.slice(cut + 2) };
    return { server: "", tool: rest || name };
  }
  const m = /^([A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*)[./]([A-Za-z0-9_-]+)$/.exec(name);
  if (m) return { server: m[1], tool: m[2] };
  return { server: "", tool: name };
}

/** The short label of a (stripped) tool name; unknown tools keep their name. */
export function toolLabel(tool) {
  const key = String(tool || "").toLowerCase();
  return TOOL_LABELS[key] || String(tool || "");
}

function sessionRef(args) {
  const id = args.session_id ?? args.sessionId ?? args.shell_id ?? args.bash_id;
  return id === undefined || id === null || id === "" ? "" : `会话 ${String(id).slice(0, 12)}`;
}

/** The title for a known tool's arguments: {title, file, detail, device} (empty title = none). */
function titleOf(key, args) {
  const out = { title: "", file: "", detail: "", device: "" };
  if (!isObj(args)) return out;
  const cmd = cmdText(args.cmd) || cmdText(args.command);
  const path = [args.file_path, args.notebook_path, args.path].find((p) => typeof p === "string" && p.trim()) || "";
  switch (key) {
    case "exec_wait": case "exec_kill": case "bashoutput": case "killshell": case "killbash":
      out.title = sessionRef(args) || cmd;
      return out;
    case "write_stdin": {
      const ref = sessionRef(args);
      const chars = str(args.chars);
      out.title = [ref, chars ? JSON.stringify(chars.length > 40 ? `${chars.slice(0, 40)}…` : chars) : ""].filter(Boolean).join(" · ");
      return out;
    }
    case "grep": case "glob": case "file_grep": case "file_glob": case "search": {
      const pattern = str(args.pattern) || str(args.query) || str(args.glob);
      out.title = [pattern, path ? baseName(path) : ""].filter(Boolean).join(" · ");
      out.detail = path;
      return out;
    }
    case "mail_send": {
      const to = Array.isArray(args.to) ? args.to.join(", ") : str(args.to);
      out.title = [to, str(args.subject)].filter(Boolean).join(" · ");
      return out;
    }
    case "mail_read": case "mail_wait":
      out.title = str(args.message_id) || str(args.thread_id);
      return out;
    case "ask_user": case "askuserquestion": {
      const first = Array.isArray(args.questions) ? args.questions[0] : null;
      out.title = str(args.question) || str(args.title) || str(first?.question);
      return out;
    }
    case "use_device":
      out.device = str(args.device_id);
      out.title = [out.device, args.workdir && args.workdir !== "default" ? str(args.workdir) : ""].filter(Boolean).join(" · ");
      return out;
    case "file_copy": {
      const side = (d, p) => [str(d), str(p)].filter(Boolean).join(":");
      const src = side(args.src_device, args.src_path), dst = side(args.dst_device, args.dst_path);
      out.title = src || dst ? `${src} → ${dst}` : "";
      return out;
    }
    case "file_copy_status":
      out.title = str(args.job_id);
      return out;
    case "task": case "agent":
      out.title = str(args.description) || str(args.prompt);
      return out;
    case "skill":
      out.title = str(args.skill) || str(args.command);
      return out;
    case "toolsearch": case "websearch": case "web_search":
      out.title = str(args.query);
      return out;
    case "webfetch": case "fetch":
      out.title = str(args.url);
      return out;
    default:
      break;
  }
  if (cmd) { out.title = cmd; return out; }
  if (path) { out.title = baseName(path); out.file = path; out.detail = path; return out; }
  for (const k of ["pattern", "url", "query", "question", "description", "prompt", "title"]) {
    if (str(args[k]).trim()) { out.title = str(args[k]); return out; }
  }
  return out;
}

/** How the chat names a tool event ({name, title, input}). */
export function toolDisplay(ev) {
  const raw = String(ev?.name || "");
  let { server, tool } = splitToolName(raw);
  let args = isObj(ev?.input) ? ev.input : null;
  let inner = null;
  // tooluse(tool, arguments) runs another tool: show that one
  if (tool.toLowerCase() === "tooluse" && args && typeof args.tool === "string" && args.tool) {
    const split = splitToolName(args.tool);
    inner = { raw: args.tool, server: split.server, tool: split.tool };
    tool = split.tool;
    server = split.server ? `${server ? `${server} · ` : ""}${split.server}` : server;
    args = isObj(args.arguments) ? args.arguments : {};
  }
  const key = tool.toLowerCase();
  const label = toolLabel(tool) || "工具";
  const t = titleOf(key, args);
  let title = t.title;
  // ev.title is the adapter's own one-liner (adapters.tool_title): the fallback, and ACP's only title
  if (!title) title = str(ev?.title) && ev.title !== raw && ev.title !== tool ? ev.title : "";
  return {
    label, tool, server, raw: raw || label, inner,
    title: oneLine(title), detail: t.detail || (t.file ? t.file : (title.length > 200 ? title : "")),
    file: t.file, device: t.device,
  };
}

// ---------------------------------------------------------------- output

function seconds(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "";
  return n >= 100 ? `${Math.round(n)} s` : `${Number(n.toFixed(1))} s`;
}

function tryJSON(text) {
  const t = String(text || "").trim();
  if (!t || !/^[[{]/.test(t)) return undefined;
  try { return JSON.parse(t); } catch { return undefined; }
}

/** An MCP result's content list [{type:"text", text}] -> its text, else null. */
function contentText(value) {
  const list = Array.isArray(value) ? value : isObj(value) && Array.isArray(value.content) ? value.content : null;
  if (!list || !list.length || !list.every((c) => isObj(c) && typeof c.type === "string")) return null;
  const texts = list.filter((c) => c.type === "text" && typeof c.text === "string").map((c) => c.text);
  return texts.length ? texts.join("\n") : null;
}

const isExec = (v) => isObj(v) && typeof v.output === "string"
  && ["exit_code", "wall_time_seconds", "shell", "session_id"].some((k) => k in v);

function execResult(v) {
  const meta = [];
  const exitCode = Number.isInteger(v.exit_code) ? v.exit_code : null;
  if (exitCode !== null) meta.push(`退出码 ${exitCode}`);
  else if (v.session_id !== undefined && v.session_id !== null) meta.push(`仍在运行 · 会话 ${v.session_id}`);
  const wall = seconds(v.wall_time_seconds);
  if (wall) meta.push(wall);
  if (typeof v.shell === "string" && v.shell) meta.push(v.shell);
  const badChip = exitCode !== null && exitCode !== 0 ? 0 : -1;
  if (typeof v.error === "string" && v.error && !v.output) return { text: v.error, exitCode, meta, lang: "", json: false, badChip };
  if (v.original_token_count) meta.push(`已截断（约 ${v.original_token_count} tokens）`);
  return { text: v.output, exitCode, meta, lang: "", json: false, badChip };
}

// An integer literal JSON.parse would round (beyond 2^53): such output is shown as is, not re-serialized.
const BIG_INT = /(^|[^\d.eE+-])-?\d{16,}(?![\d.eE])/;

// The gateway's exec_text header: "[exit 0 · 2.4s · pc-a · bash]\n<output>" / "[running · session 3 · ...] ...".
const EXEC_HEAD = /^\[(exit (-?\d+)|running · session (\S+)|error · [^\]]*)((?: · [^\]·]+)*)\]([^\n]*)(?:\n|$)/;

/**
 * Tool output as the chat shows it: an exec result's own text with chips, pretty JSON, or the text as is.
 * `badChip` is the index of the chip that says it failed (a non-zero 退出码, 出错), else -1.
 */
export function formatToolOutput(output, { name = "", exitCode = null } = {}) {
  void name;
  const raw = output === null || output === undefined ? "" : typeof output === "string" ? output : JSON.stringify(output, null, 2);
  let value = tryJSON(raw);
  let source = raw;
  const inner = value !== undefined ? contentText(value) : null;
  if (inner !== null) {
    const again = tryJSON(inner);
    value = again !== undefined ? again : undefined;
    source = inner;
    if (value === undefined) return withCode({ text: inner, exitCode: null, meta: [], lang: "", json: false, badChip: -1 }, exitCode);
  }
  if (value !== undefined) {
    if (isExec(value)) return withCode(execResult(value), exitCode);
    // pretty-printing would round an integer beyond 2^53: keep the text exactly as the tool returned it
    if (BIG_INT.test(source)) return withCode({ text: source, exitCode: null, meta: [], lang: "", json: false, badChip: -1 }, exitCode);
    return withCode({ text: JSON.stringify(value, null, 2), exitCode: null, meta: [], lang: "json", json: true, badChip: -1 }, exitCode);
  }
  const head = EXEC_HEAD.exec(raw);
  if (head) {
    const meta = [];
    let code = null;
    const error = head[1].startsWith("error");
    if (head[2] !== undefined) { code = Number(head[2]); meta.push(`退出码 ${code}`); }
    else if (head[3] !== undefined) meta.push(`仍在运行 · 会话 ${head[3]}`);
    else meta.push("出错", ...head[1].split(" · ").slice(1));
    for (const part of head[4].split(" · ").map((p) => p.trim()).filter(Boolean)) {
      const s = /^(\d+(?:\.\d+)?)s$/.exec(part);
      meta.push(s ? seconds(s[1]) : part);
    }
    const rest = raw.slice(head[0].length);
    const tail = head[5].trim();
    const finished = !error && head[3] === undefined;
    // a finished command's notes after the bracket (gateway exec_text: " (truncated from ~N tokens)", " (<note>)")
    // become chips; an error / a running command says its message (or the exec_wait hint) there: body text
    if (finished && tail) {
      const t = /^\(truncated from ~?([\d,]+) tokens\)\s*/.exec(tail);
      if (t) meta.push(`已截断（约 ${t[1]} tokens）`);
      const note = (t ? tail.slice(t[0].length) : tail).trim();
      if (note) meta.push(note);   // kept as written
    }
    const text = [finished ? "" : tail, rest === "(no output)" ? "" : rest].filter(Boolean).join("\n");
    const badChip = error || (code !== null && code !== 0) ? 0 : -1;
    return withCode({ text, exitCode: code, meta: meta.filter(Boolean), lang: "", json: false, badChip }, exitCode);
  }
  return withCode({ text: raw, exitCode: null, meta: [], lang: "", json: false, badChip: -1 }, exitCode);
}

function withCode(result, exitCode) {
  if (result.exitCode === null && Number.isInteger(exitCode)) {
    result.exitCode = exitCode;
    result.meta = [`退出码 ${exitCode}`, ...result.meta];
    result.badChip = exitCode !== 0 ? 0 : result.badChip >= 0 ? result.badChip + 1 : -1;
  }
  return result;
}

// ---------------------------------------------------------------- input

// Arguments that only route the call: not worth a line in the readable view (the raw JSON keeps them).
const QUIET_KEYS = new Set(["workspace_id"]);
// Long text arguments shown as their own block, under this label.
const BLOCK_KEYS = {
  cmd: "命令", command: "命令", content: "内容", old_string: "原文", new_string: "改为", patch: "补丁",
  body: "正文", prompt: "提示", context: "说明", new_source: "内容", chars: "输入",
};
// Codex apply_patch sends its patch as `input`; any other tool's `input` keeps its own name as the label.
const PATCH_TOOLS = new Set(["apply_patch", "applypatch"]);
const blockLabel = (key, tool) => (key === "input" ? (PATCH_TOOLS.has(tool) ? "补丁" : "input") : BLOCK_KEYS[key]);

function fieldText(value) {
  if (value === null || value === undefined) return String(value);
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value) && value.every((x) => typeof x === "string" || typeof x === "number")) return value.join(", ");
  try { return JSON.stringify(value); } catch { return String(value); }
}

/**
 * Tool input as the chat shows it: the command / content as code blocks, other arguments as "key: value" lines.
 * `text` is the pretty JSON fallback (also what "原始参数" shows).
 */
export function formatToolInput(input, { name = "" } = {}) {
  const tool = String(name || "").toLowerCase();
  if (input === null || input === undefined || input === "") return { blocks: [], fields: [], text: "" };
  if (typeof input === "string") {
    const parsed = tryJSON(input);
    if (!isObj(parsed)) return { blocks: [{ label: "", text: input, code: true }], fields: [], text: input };
    input = parsed;
  }
  let text;
  try { text = JSON.stringify(input, null, 2); } catch { text = String(input); }
  if (!isObj(input)) return { blocks: [{ label: "", text, code: true }], fields: [], text };
  let args = input;
  const fields = [];
  if (typeof args.tool === "string" && isObj(args.arguments)) {   // tooluse: the inner tool's arguments
    fields.push(["tool", args.tool]);
    args = args.arguments;
  }
  const blocks = [];
  for (const [key, value] of Object.entries(args)) {
    if (QUIET_KEYS.has(key) || value === undefined) continue;
    const textValue = key === "cmd" || key === "command" ? cmdText(value) || fieldText(value) : fieldText(value);
    const label = blockLabel(key, tool);
    if (label && typeof value !== "boolean" && typeof value !== "number" && (textValue.includes("\n") || textValue.length > 60 || key === "cmd" || key === "command")) {
      blocks.push({ label, text: textValue, code: true });
    } else if (typeof value === "string" && value.includes("\n")) {
      blocks.push({ label: key, text: value, code: true });
    } else {
      fields.push([key, textValue]);
    }
  }
  return { blocks, fields, text };
}

// ---------------------------------------------------------------- images, files and view settings (§4, §11)
// Pure helpers for what tool results and file messages show: chat.js and inbox.js build the DOM from them.

/** Raster images only (never svg: a data: svg may carry script-like content and is never rendered). */
export const SAFE_IMAGE_MIME = /^image\/(?:png|jpeg|gif|webp|bmp|avif)$/;
/** At most this many images per tool call, each base64 string at most this long (the events contract). */
export const TOOL_IMAGES_MAX = 4;
export const TOOL_IMAGE_B64_MAX = 1_500_000;
/** A file message's image is previewed inline up to this size; larger (or not an image): a file card. */
export const FILE_PREVIEW_MAX = 20 * 1024 * 1024;
const B64 = /^[A-Za-z0-9+/]+={0,2}$/;

export function safeImageMime(mime) {
  return typeof mime === "string" && SAFE_IMAGE_MIME.test(mime.trim().toLowerCase());
}

/** Bytes for people: "512 B", "3.4 KB", "12 MB" (one decimal under 10). */
export function fileSize(n) {
  const value0 = Number(n);
  if (!Number.isFinite(value0) || value0 < 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = value0, index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${index === 0 || value >= 10 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
}

/**
 * The line shown instead of an image that was not carried: "图片过大，未显示（3.2 MB）". `reason` (from the stub):
 * "type" → 格式不支持, "invalid" → 数据无效, "history" → 较早的图片未保留; "size" or none → 图片过大.
 */
export function omittedImageText(bytes, reason) {
  const n = Number(bytes);
  const known = Number.isFinite(n) && n > 0;
  const mb = n / (1024 * 1024);
  const size = known ? `（${mb >= 10 ? Math.round(mb) : Math.max(0.1, Math.round(mb * 10) / 10).toFixed(1)} MB）` : "";
  if (reason === "type") return "图片未显示（格式不支持）";
  if (reason === "invalid") return "图片未显示（数据无效）";
  if (reason === "history") return `较早的图片，历史中未保留${size}`;
  return `图片过大，未显示${size}`;
}

/**
 * A tool event's `images` as what can be shown: [{src, mime}] for a valid raster image (a data: URL built here),
 * [{omitted: true, text, bytes}] for a stub; anything else (svg, a bad mime, data that is not base64, over the
 * cap) is dropped. At most TOOL_IMAGES_MAX.
 */
export function toolImages(images) {
  const out = [];
  for (const image of Array.isArray(images) ? images : []) {
    if (out.length >= TOOL_IMAGES_MAX) break;
    if (!isObj(image)) continue;
    const mime = str(image.mime).trim().toLowerCase();
    if (image.omitted) { out.push({ omitted: true, mime, bytes: Number(image.bytes) || 0, text: omittedImageText(image.bytes, str(image.reason)) }); continue; }
    let data = str(image.data).replace(/\s+/g, "").replace(/-/g, "+").replace(/_/g, "/");
    if (!data.includes("=") && data.length % 4) data += "=".repeat(4 - (data.length % 4));
    if (!safeImageMime(mime) || !data || data.length > TOOL_IMAGE_B64_MAX || !B64.test(data)) continue;
    out.push({ mime, src: `data:${mime};base64,${data}` });
  }
  return out;
}

/** The file a mailbox message of kind "file" refers to (the first usable attachment), or null. */
export function fileAttachment(message) {
  const list = Array.isArray(message?.attachments) ? message.attachments : [];
  for (const a of list) {
    if (!isObj(a) || (a.type && a.type !== "file")) continue;
    const path = str(a.path), device = str(a.device_id);
    if (!path || !device) continue;
    const size = a.size === null || a.size === undefined || a.size === "" ? NaN : Number(a.size);   // null: unknown
    return { device, path, name: str(a.name) || baseName(path), size: Number.isFinite(size) && size >= 0 ? size : null, mime: str(a.mime).toLowerCase() };
  }
  return null;
}

/** "image" when a file message's file is previewed inline (a raster image up to FILE_PREVIEW_MAX), else "card". */
export function filePreviewKind(att) {
  if (!att || !safeImageMime(att.mime)) return "card";
  return att.size !== null && att.size !== undefined && att.size > FILE_PREVIEW_MAX ? "card" : "image";
}

/** The chat window's view settings (⋯ menu, stored per viewer): both on unless turned off. */
export const VIEW_DEFAULTS = Object.freeze({ showImages: true, richText: true });
export function viewPrefs(stored) {
  const st = isObj(stored) ? stored : {};
  return { showImages: st.showImages !== false, richText: st.richText !== false };
}
