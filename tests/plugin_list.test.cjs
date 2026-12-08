"use strict";
// 本机 · 插件: the 插件库's plugins this device lacks are listed as 未安装 (ui/plugin-list.js, design §6.12).
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/ui/plugin-list.js")).href);

const pkg = (name, version, extra = {}) => ({ name, version, title: name, latest: true, installed: false, supported: true, ...extra });

test("a library plugin that is neither installed nor registered gets a 未安装 row", async () => {
  const { listedPlugins } = await load();
  const plugins = [{ name: "device", installed: true, status: "running" },
    { name: "ones", title: "ONES", installed: false, status: "not_installed" }];
  const rows = listedPlugins(plugins, [pkg("ones", "0.2.0"), pkg("jubian-go", "0.1.1", { title: "聚变云", description: "聚变云业务平台" })]);
  assert.deepEqual(rows.map((r) => r.name), ["device", "ones", "jubian-go"]);
  const added = rows[2];
  assert.equal(added.title, "聚变云");
  assert.equal(added.description, "聚变云业务平台");
  assert.equal(added.installed, false);
  assert.equal(added.status, "not_installed");
  assert.equal(added.library_only, true, "no configuration entry to remove");
  assert.equal(rows[1].library_only, undefined, "a registered plugin keeps its own row");
});

test("only the newest version, only once, only where it runs, and never what is installed", async () => {
  const { listedPlugins } = await load();
  const rows = listedPlugins([], [
    pkg("payment", "0.1.0"),
    pkg("payment", "0.0.9", { latest: false }),
    pkg("wechat", "0.1.0", { supported: false, platforms: ["win32"] }),
    pkg("unity", "10.2.0", { installed: true }),
    pkg("chrome-devtools", "0.2.0"),
  ]);
  assert.deepEqual(rows.map((r) => r.name), ["chrome-devtools", "payment"]);
});

test("no 插件库 (not joined, unreachable, still loading): the list is the plugins themselves", async () => {
  const { listedPlugins } = await load();
  const plugins = [{ name: "device", installed: true }];
  for (const packages of [undefined, null, []]) assert.deepEqual(listedPlugins(plugins, packages), plugins);
  assert.deepEqual(listedPlugins(undefined, [pkg("ones", "0.2.0")]).map((r) => r.name), ["ones"]);
});
