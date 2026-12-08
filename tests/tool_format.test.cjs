"use strict";
// How the chat names and formats a tool call (ui/tool-format.js, docs/agent-chat.md §4), and the session list's
// 待回答 counts (ui/chat.js askCounts, §3).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const load = () => import(pathToFileURL(path.join(STATIC, "ui/tool-format.js")).href);

test("MCP prefixes are stripped; the server and the raw name are kept", async () => {
  const { splitToolName, toolDisplay } = await load();
  assert.deepEqual(splitToolName("mcp__claude_ai_agent-nexus__exec_command"), { server: "claude_ai_agent-nexus", tool: "exec_command" });
  assert.deepEqual(splitToolName("mcp__agent-nexus__file_read"), { server: "agent-nexus", tool: "file_read" });
  assert.deepEqual(splitToolName("agent-nexus.file_write"), { server: "agent-nexus", tool: "file_write" });
  assert.deepEqual(splitToolName("unity/get_scene"), { server: "unity", tool: "get_scene" });
  assert.deepEqual(splitToolName("Bash"), { server: "", tool: "Bash" });
  const shown = toolDisplay({ name: "mcp__claude_ai_agent-nexus__exec_command", input: { cmd: "ls -la /tmp", workspace_id: "w1" } });
  assert.equal(shown.label, "执行命令");
  assert.equal(shown.title, "ls -la /tmp");
  assert.equal(shown.server, "claude_ai_agent-nexus");
  assert.equal(shown.raw, "mcp__claude_ai_agent-nexus__exec_command");
});

test("known tools get short Chinese labels; unknown ones keep their stripped name", async () => {
  const { toolDisplay } = await load();
  const label = (name, input) => toolDisplay({ name, input }).label;
  assert.equal(label("agent-nexus.file_write"), "写入");
  assert.equal(label("Read"), "读取");
  assert.equal(label("MultiEdit"), "编辑");
  assert.equal(label("shell"), "执行命令");
  assert.equal(label("web_search"), "网页搜索");
  assert.equal(label("todo_list"), "任务清单");
  assert.equal(label("mcp__agent-nexus__ask_user"), "提问");
  assert.equal(label("mcp__agent-nexus__mail_send"), "发邮件");
  assert.equal(label("execute"), "执行命令");          // an ACP tool kind
  assert.equal(label("run_command"), "执行命令");      // an API run's tool
  assert.equal(label("mcp__someserver__do_thing"), "do_thing");
  assert.equal(label("weird name with spaces"), "weird name with spaces");
  assert.equal(label(""), "工具");
});

test("tooluse shows the inner tool", async () => {
  const { toolDisplay } = await load();
  const shown = toolDisplay({ name: "mcp__claude_ai_Agent_Nexus__tooluse",
    input: { tool: "agent-nexus.file_read", arguments: { path: "/home/user/x/notes.md" } } });
  assert.equal(shown.label, "读取");
  assert.equal(shown.title, "notes.md");
  assert.equal(shown.file, "/home/user/x/notes.md");
  assert.equal(shown.raw, "mcp__claude_ai_Agent_Nexus__tooluse");
  assert.equal(shown.inner.raw, "agent-nexus.file_read");
  const plugin = toolDisplay({ name: "mcp__agent-nexus__tooluse", input: { tool: "desktop.screenshot", arguments: {} } });
  assert.equal(plugin.label, "screenshot");
  assert.match(plugin.server, /desktop/);
});

test("titles: the argument that matters", async () => {
  const { toolDisplay } = await load();
  const title = (name, input, extra = {}) => toolDisplay({ name, input, ...extra });
  const write = title("agent-nexus.file_write", { path: "C:\\Users\\user\\a\\b.txt", content: "x" });
  assert.equal(write.title, "b.txt");
  assert.equal(write.file, "C:\\Users\\user\\a\\b.txt");
  assert.equal(title("Bash", { command: "npm test", description: "run" }).title, "npm test");
  assert.equal(title("shell", { command: ["bash", "-lc", "make"] }).title, "bash -lc make");
  const grep = title("Grep", { pattern: "TODO", path: "/home/user/x/src" });
  assert.equal(grep.title, "TODO · src");
  assert.equal(grep.file, "");
  assert.equal(title("WebFetch", { url: "https://example.com/a" }).title, "https://example.com/a");
  assert.equal(title("mcp__agent-nexus__mail_send", { to: ["a@pc", "b@pc"], subject: "进度", body: "…" }).title, "a@pc, b@pc · 进度");
  assert.equal(title("mcp__agent-nexus__ask_user", { question: "用哪个方案？" }).title, "用哪个方案？");
  const dev = title("mcp__agent-nexus__use_device", { device_id: "nas", workdir: "/srv/x" });
  assert.equal(dev.title, "nas · /srv/x");
  assert.equal(dev.device, "nas");
  assert.equal(title("mcp__agent-nexus__file_copy", { src_device: "pc", src_path: "/a", dst_device: "nas", dst_path: "/b/" }).title, "pc:/a → nas:/b/");
  assert.equal(title("mcp__agent-nexus__exec_wait", { session_id: 12 }).title, "会话 12");
  assert.equal(title("mcp__agent-nexus__write_stdin", { session_id: 3, chars: "y\n" }).title, '会话 3 · "y\\n"');
  // falls back to the adapter's title (ACP), never repeating the tool name
  assert.equal(title("read", null, { title: "Read config.toml" }).title, "Read config.toml");
  assert.equal(title("mcp__x__thing", {}, { title: "mcp__x__thing" }).title, "");
});

test("exec results show their output with exit code / time / shell chips", async () => {
  const { formatToolOutput } = await load();
  const out = formatToolOutput('{"wall_time_seconds":2.43,"output":"hello\\nworld\\n","exit_code":0,"shell":"bash"}');
  assert.equal(out.text, "hello\nworld\n");
  assert.equal(out.exitCode, 0);
  assert.deepEqual(out.meta, ["退出码 0", "2.4 s", "bash"]);
  const running = formatToolOutput({ output: "partial", session_id: 7, wall_time_seconds: 10 });
  assert.equal(running.exitCode, null);
  assert.deepEqual(running.meta, ["仍在运行 · 会话 7", "10 s"]);
  // MCP content text that is itself JSON
  const wrapped = formatToolOutput(JSON.stringify([{ type: "text", text: '{"output":"ok","exit_code":2}' }]));
  assert.equal(wrapped.text, "ok");
  assert.equal(wrapped.exitCode, 2);
  // the gateway's exec_text header
  const head = formatToolOutput("[exit 1 · 2.4s · pc-a · bash]\nboom");
  assert.equal(head.text, "boom");
  assert.equal(head.exitCode, 1);
  assert.deepEqual(head.meta, ["退出码 1", "2.4 s", "pc-a", "bash"]);
  assert.equal(formatToolOutput("[exit 0 · 0.1s · pc-a]\n(no output)").text, "");
  // Codex's shell event carries exit_code beside plain output
  const codex = formatToolOutput("built", { exitCode: 0 });
  assert.equal(codex.text, "built");
  assert.deepEqual(codex.meta, ["退出码 0"]);
});

test("other JSON is pretty-printed; truncated JSON and plain text stay as they are", async () => {
  const { formatToolOutput } = await load();
  const pretty = formatToolOutput('{"devices":[{"id":"pc"}],"n":1}');
  assert.equal(pretty.text, '{\n  "devices": [\n    {\n      "id": "pc"\n    }\n  ],\n  "n": 1\n}');
  assert.equal(pretty.json, true);
  const cut = '{"output":"abc","exit_code":0,"note":"[output trunc';
  assert.equal(formatToolOutput(cut).text, cut);
  assert.deepEqual(formatToolOutput(cut).meta, []);
  assert.equal(formatToolOutput("just text\n  kept").text, "just text\n  kept");
  assert.equal(formatToolOutput('say "\\n" here').text, 'say "\\n" here');   // nothing unescaped
  assert.equal(formatToolOutput("").text, "");
});

test("input: the command and long text as blocks, the rest as key: value lines", async () => {
  const { formatToolInput } = await load();
  const exec = formatToolInput({ cmd: "ls", workdir: "/home/user/x", workspace_id: "w1", yield_time_ms: 1000 });
  assert.deepEqual(exec.blocks, [{ label: "命令", text: "ls", code: true }]);
  assert.deepEqual(exec.fields, [["workdir", "/home/user/x"], ["yield_time_ms", "1000"]]);   // workspace_id: routing only
  assert.match(exec.text, /"workspace_id": "w1"/);                                           // still in the raw JSON
  const write = formatToolInput({ path: "/home/user/x/a.py", content: "print(1)\nprint(2)\n" });
  assert.deepEqual(write.fields, [["path", "/home/user/x/a.py"]]);
  assert.deepEqual(write.blocks, [{ label: "内容", text: "print(1)\nprint(2)\n", code: true }]);
  const use = formatToolInput({ tool: "unity.get_scene", arguments: { depth: 2 } });
  assert.deepEqual(use.fields, [["tool", "unity.get_scene"], ["depth", "2"]]);
  assert.deepEqual(formatToolInput(null), { blocks: [], fields: [], text: "" });
  assert.deepEqual(formatToolInput("raw text").blocks, [{ label: "", text: "raw text", code: true }]);
});

test("askCounts counts open asks per mailbox address", async () => {
  const { askCounts } = await import(pathToFileURL(path.join(STATIC, "ui/chat.js")).href);
  const counts = askCounts([{ from_address: "a@pc", state: "open" }, { from_address: "a@pc" }, { asker: "b@nas", state: "open" },
    { from_address: "c@pc", state: "answered" }, null]);
  assert.deepEqual([...counts], [["a@pc", 2], ["b@nas", 1]]);
  assert.equal(askCounts(undefined).size, 0);
  // sessions and runs carry the display address (name@<hostname>), asks the raw one (name@<agent_id>): both count,
  // each ask once per form
  const both = askCounts([{ from_address: "claude@dev_3f9a", from: "claude@pc-a", state: "open" },
    { from_address: "claude@dev_3f9a", from: "claude@pc-a" }, { from_address: "x@pc", from: "x@pc" }]);
  assert.equal(both.get("claude@pc-a"), 2);
  assert.equal(both.get("claude@dev_3f9a"), 2);
  assert.equal(both.get("x@pc"), 1);
  // the gateway's per-asker counts (GET /api/inbox/asks?group=from)
  const grouped = askCounts([{ from_address: "claude@dev_3f9a", from: "claude@pc-a", open: 73 }, { from_address: "y@pc", from: "y@pc", open: 0 }]);
  assert.deepEqual([...grouped], [["claude@dev_3f9a", 73], ["claude@pc-a", 73]]);
});

test("formatToolOutput keeps the gateway header's notes and marks only the failing chip", async () => {
  const { formatToolOutput } = await load();
  const cut = formatToolOutput("[exit 0 · 2.4s · pc-a · bash] (truncated from ~9000 tokens)\nhello");
  assert.deepEqual(cut.meta, ["退出码 0", "2.4 s", "pc-a", "bash", "已截断（约 9000 tokens）"]);
  assert.equal(cut.text, "hello");
  assert.equal(cut.badChip, -1);
  const noted = formatToolOutput("[exit 2 · 1s · bash] (truncated from ~500 tokens) (stdin closed)\nx");
  assert.deepEqual(noted.meta.slice(-2), ["已截断（约 500 tokens）", "(stdin closed)"]);
  assert.equal(noted.badChip, 0);
  assert.equal(formatToolOutput("[error · pc-a] device offline").badChip, 0);
  // a failed exec without an exit code: the shell chip is not the failure
  assert.equal(formatToolOutput(JSON.stringify({ output: "", error: "boom", shell: "bash" })).badChip, -1);
  assert.equal(formatToolOutput(JSON.stringify({ output: "x", exit_code: 1, shell: "bash" })).badChip, 0);
  assert.equal(formatToolOutput("[running · session 3 · bash] exec_wait(session_id=3) to continue\n").badChip, -1);
  // Codex's own exit_code goes first: the chip indexes follow
  assert.equal(formatToolOutput("plain", { exitCode: 1 }).badChip, 0);
});

test("formatToolOutput shows JSON with integers beyond 2^53 as written", async () => {
  const { formatToolOutput } = await load();
  const big = formatToolOutput('{"id": 12345678901234567890}');
  assert.equal(big.text, '{"id": 12345678901234567890}');
  assert.equal(big.json, false);
  assert.equal(formatToolOutput('{"id": 12345, "t": 1.5e3}').json, true);
});

test("formatToolInput labels `input` as a patch only for apply_patch", async () => {
  const { formatToolInput } = await load();
  const patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch\n";
  assert.equal(formatToolInput({ input: patch }, { name: "apply_patch" }).blocks[0].label, "补丁");
  const other = formatToolInput({ input: "x".repeat(80) }, { name: "some_tool" });
  assert.equal(other.blocks[0].label, "input");
});

test("the chat renders tool rows and the approval card through tool-format.js", () => {
  const chat = fs.readFileSync(path.join(STATIC, "ui/chat.js"), "utf8");
  assert.ok(chat.includes('from "./tool-format.js"'));
  assert.ok(/function toolNode\(ev\) \{\s*const shown = toolDisplay\(ev\)/.test(chat));
  assert.ok(chat.includes("function approvalName(ev)"));
  assert.ok(chat.includes("/api/inbox/asks?state=open&group=from"));
  assert.ok(chat.includes("Agent 正在等你回答") && chat.includes("回答后会以邮件发给 Agent，并接着这个对话开始新的一轮"));
});
