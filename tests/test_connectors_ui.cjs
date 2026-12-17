"use strict";
// The console's connectors page (docs/ui-spec.md §3.4): static checks. The page itself is
// driven end to end by the Playwright smoke (scripts/console_screens.py).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const read = (rel) => fs.readFileSync(path.join(STATIC, rel), "utf8");

test("the connectors route is a real page, not the placeholder", () => {
  const app = read("console/app.js");
  assert.match(app, /import \{ connectorsPage \} from "\/console\/connectors\.js"/);
  assert.match(app, /"\/connectors": \(route\) => connectorsPage\(/);
});

test("the connectors page only uses local modules and write-only secret fields", () => {
  const page = read("console/connectors.js") + read("ui/gateway-connectors.js");
  for (const match of page.matchAll(/from "([^"]+)"/g)) assert.ok(match[1].startsWith("/ui/"), match[1]);
  assert.ok(!/https?:\/\/(?!mcp\.cloudflare\.com|docs\.mcp\.cloudflare\.com|openapi-mcp\.cn-hangzhou\.aliyuncs\.com|mcp\.example\.com)[a-z]/i.test(page.replace(/"https:\/\/<[^"]*"/g, "")));
  for (const id of ["c-token", "c-client-secret"]) assert.match(page, new RegExp(`id: "${id}", type: "password"`));
  assert.match(page, /"Header 值", placeholder|type: "password", "aria-label": "Header 值"/);
  for (const word of ["添加连接器", "探测", "测试连接", "保存并连接", "登录", "退出登录", "即将推出", "已设置，留空保持不变"]) assert.ok(page.includes(word), word);
  for (const endpoint of ["/probe", "/api/connectors", "/login", "/test", "/logout"]) assert.ok(page.includes(endpoint), endpoint);
});

test("the status vocabulary covers every connector state", () => {
  const ui = read("ui/ui.js");
  for (const state of ["ok", "needs_login", "error", "testing", "disabled", "connecting"]) assert.ok(ui.includes(` ${state}: [`), state);
});

const { pathToFileURL } = require("node:url");
const catalog = () => import(pathToFileURL(path.join(STATIC, "ui/connector-catalog.js")).href);

test("both consoles only offer one connector nav link; old plugin routes map to the matching view", () => {
  for (const app of ["local", "console"]) {
    const text = read(`${app}/app.js`);
    assert.equal(text.match(/path: "\/connectors"/g)?.length, 1);
    assert.doesNotMatch(text, /path: "\/plugins"/);
    assert.match(text, /"\/plugins\/:\w+\?": .*?router.go\("\/connectors/);
    assert.match(text, /query\.size \? "\?" \+ query/);
  }
  assert.ok(read("local/app.js").includes('"/connectors/plugin/:name"'));
  assert.ok(read("console/app.js").includes('"/connectors/devices/:device?"'));
  assert.ok(read("console/pages.js").includes("connectorTabs(true)"));
});

test("browse by purpose and method without matching secrets, names or scopes as service identities", async () => {
  const { catalogGroups, connectorInfo } = await catalog();
  const entries = [
    connectorInfo({ name: "device", source: { type: "builtin" } }, "package"),
    connectorInfo({ name: "ones", source: { type: "hub" } }, "package"),
    connectorInfo({ name: "same", title: "GitHub", transport: "stdio", command: ["npx", "-y", "@modelcontextprotocol/server-github", "private-arg"] }, "local"),
    connectorInfo({ name: "same", title: "GitHub", transport: "http", url: "https://api.githubcopilot.com/mcp/" }, "gateway"),
    connectorInfo({ name: "another", title: "GitHub", url: "https://api.githubcopilot.com.evil.test/hidden?private-key" }, "gateway"),
    connectorInfo({ name: "same", title: "GitHub", url: "http://localhost:12345/mcp" }, "local"),
  ];
  assert.deepEqual(entries.map((e) => e.method), ["内置", "MCP", "CLI", "API", "API", "MCP"]);
  const groups = catalogGroups(entries);
  assert.deepEqual(groups.map(([purpose]) => purpose), ["设备与文件", "协作与沟通", "开发与运维"]);
  const cards = groups[2][1];
  assert.equal(cards.length, 3);
  assert.deepEqual(cards[0].map((e) => e.scope), ["本机", "网关"]);
  assert.equal(cards[1][0].service, null);
  assert.equal(cards[2][0].service, null);
  assert.equal(catalogGroups(entries, "private").length, 0);
  assert.equal(catalogGroups(entries, "hidden").length, 0);
  assert.equal(catalogGroups(entries, "cli")[0][1][0][0].method, "CLI");
  assert.equal(catalogGroups(entries, "协作")[0][1][0][0].item.name, "ones");
});
