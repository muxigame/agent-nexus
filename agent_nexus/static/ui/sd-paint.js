// A small painter for code: comments, strings, numbers, words. One scan per language family, no grammar.
const words = (text) => new Set(text.split(" "));
const C = "break case catch class const continue default delete do else enum export extends false finally for from function if implements import in instanceof interface let new null of private protected public return static super switch this throw true try type typeof undefined var void while with yield async await struct int char long float double bool string func go defer chan map package range select fn impl mut pub trait use where match mod crate self Self unsafe final abstract override";
const LANGS = {
  python: { line: "#", triple: true, words: words("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda match case nonlocal not or pass raise return try while with yield self") },
  shell: { line: "#", words: words("if then else elif fi for while until do done case esac in function return exit export local set unset source echo cd sudo trap shift read exec eval true false") },
  yaml: { line: "#", key: /^(\s*-?\s*)([\w./$ "'-]+?)(?=:(\s|$))/, words: words("true false null yes no on off") },
  ini: { line: "[#;]", key: /^(\s*)([\w.-]+)(?=\s*=)/, section: /^\s*\[.*\]\s*$/, words: words("true false yes no on off") },
  nginx: { line: "#", key: /^(\s*)([a-z_]+)(?=[\s;{])/, words: words("server location upstream http events if return on off default_server ssl") },
  json: { key: /^(\s*)("(?:[^"\\]|\\.)*")(?=\s*:)/, words: words("true false null") },
  sql: { line: "--", block: true, fold: true, words: words("select from where and or not insert into values update set delete create table index view drop alter add join left right inner outer on group by order having limit offset as distinct union all null primary key default references begin commit rollback grant to database user like in is between exists case when then else end") },
  code: { line: "//", block: true, back: true, words: words(C) },
  css: { block: true, key: /^(\s*)([\w-]+)(?=\s*:)/, words: words("important media import supports keyframes") },
  html: { html: true }, markdown: { markdown: true }, diff: { diff: true },
};
const BY_END = { py: "python", pyw: "python", sh: "shell", bash: "shell", zsh: "shell", bashrc: "shell", profile: "shell", env: "shell", yml: "yaml", yaml: "yaml", ini: "ini", conf: "ini", cfg: "ini", toml: "ini", service: "ini", timer: "ini", socket: "ini", properties: "ini", json: "json", jsonl: "json", sql: "sql", js: "code", mjs: "code", cjs: "code", ts: "code", tsx: "code", jsx: "code", c: "code", h: "code", cpp: "code", hpp: "code", go: "code", rs: "code", java: "code", kt: "code", php: "code", cs: "code", swift: "code", css: "css", scss: "css", less: "css", html: "html", htm: "html", xml: "html", svg: "html", vue: "html", md: "markdown", diff: "diff", patch: "diff" };

export function language(path, text = "") {
  const name = path.split("/").pop().toLowerCase();
  if (path.includes("/nginx/") || name === "nginx.conf") return "nginx";
  if (name === "dockerfile" || name === "makefile" || name === "crontab") return "shell";
  const known = BY_END[name.split(".").pop()];
  if (known) return known;
  const first = text.slice(0, 80).split("\n")[0];
  return /^#!.*python/.test(first) ? "python" : /^#!.*(sh|bash)\b/.test(first) ? "shell" : /^#!.*node/.test(first) ? "code" : "";
}

const safe = (text) => text.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
const span = (kind, text) => `<span class="p-${kind}">${safe(text)}</span>`;
const made = new Map();

/** HTML of ``text`` in colours; "" as the language: only escaped. */
export function paint(text, name) {
  const lang = LANGS[name];
  if (!lang) return safe(text);
  if (lang.diff) return text.split("\n").map((l) => (/^(\+\+\+|---|diff |index )/.test(l) ? span("note", l) : l[0] === "+" ? span("add", l) : l[0] === "-" ? span("del", l) : l.startsWith("@@") ? span("key", l) : safe(l))).join("\n");
  if (lang.markdown) return text.split("\n").map((l) => (/^#{1,6} /.test(l) ? span("key", l) : /^\s*([-*+]|\d+\.) /.test(l) ? l.replace(/^(\s*(?:[-*+]|\d+\.))(.*)$/, (_, a, b) => span("word", a) + safe(b)) : l.startsWith(">") ? span("note", l) : safe(l))).join("\n");
  if (lang.html) return text.split(/(<!--[\s\S]*?(?:-->|$)|<\/?[A-Za-z][^>]*>?)/).map((part, i) => (!(i % 2) ? safe(part) : part.startsWith("<!--") ? span("note", part) : part.split(/("[^"]*"|'[^']*')/).map((p, j) => (j % 2 ? span("text", p) : span("word", p))).join(""))).join("");
  let scan = made.get(name);
  if (!scan) {
    const parts = [];
    if (lang.triple) parts.push('"""[\\s\\S]*?(?:"""|$)|\'\'\'[\\s\\S]*?(?:\'\'\'|$)');
    if (lang.back) parts.push("`(?:[^`\\\\]|\\\\[\\s\\S])*(?:`|$)");
    parts.push('"(?:[^"\\\\\\n]|\\\\.)*"?', name === "shell" ? "'[^']*'?" : "'(?:[^'\\\\\\n]|\\\\.)*'?");
    const notes = [];
    if (lang.block) notes.push("/\\*[\\s\\S]*?(?:\\*/|$)");
    if (lang.line) notes.push(name === "shell" || name === "yaml" ? `(?<![\\S])${lang.line}[^\\n]*` : `${lang.line}[^\\n]*`);
    scan = new RegExp(`(${notes.join("|") || "(?!)"})|(${parts.join("|")})|(\\$\\{?\\w+\\}?|@[\\w.]+)|(\\b\\d[\\w.]*\\b)|([A-Za-z_][\\w]*)`, "g");
    made.set(name, scan);
  }
  const body = (chunk) => {
    let out = "", last = 0;
    for (const m of chunk.matchAll(scan)) {
      out += safe(chunk.slice(last, m.index));
      last = m.index + m[0].length;
      out += m[1] !== undefined ? span("note", m[0]) : m[2] !== undefined ? span("text", m[0]) : m[3] !== undefined ? span("var", m[0]) : m[4] !== undefined ? span("num", m[0])
        : lang.words.has(lang.fold ? m[0].toLowerCase() : m[0]) ? span("word", m[0]) : chunk[last] === "(" && name !== "sql" ? span("call", m[0]) : safe(m[0]);
    }
    return out + safe(chunk.slice(last));
  };
  if (!lang.key) return body(text);
  return text.split("\n").map((line) => {
    if (lang.section?.test(line)) return span("key", line);
    const m = lang.key.exec(line);
    return m && !/^\s*[#;]/.test(line) ? safe(m[1]) + span("key", m[2]) + body(line.slice(m[0].length)) : body(line);
  }).join("\n");
}
