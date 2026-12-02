"use strict";
// The 设置 page's and the Overview's line for an automatic update waiting for the device to be idle
// (ui/update-state.js, agent_nexus/auto_update.py, docs/design.md §9.4 "忙时推迟").
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const load = () => import(pathToFileURL(path.join(UI, "update-state.js")).href);

const NOW = 1_800_000_000_000; // ms
const at = (seconds) => NOW / 1000 + seconds;

test("nothing waiting: no line, the button keeps 更新到 vX", async () => {
  const { deferralText, isDeferred } = await load();
  for (const update of [undefined, {}, { available: true, version: "0.8.42" }, { deferral: { deferred: false, busy: ["Agent 对话进行中"] } }]) {
    assert.equal(deferralText(update, NOW), "");
    assert.equal(isDeferred(update), false);
  }
});

test("busy: names what it waits for", async () => {
  const { deferralText, isDeferred } = await load();
  const update = { available: true, version: "0.8.42", deferral: { deferred: true, version: "0.8.42",
    busy: ["Agent 对话进行中", "远程终端已连接"], since: at(-600), deadline: at(86400 - 600) } };
  assert.equal(isDeferred(update), true);
  assert.equal(deferralText(update, NOW), "有新版本 v0.8.42，等对话/远程会话结束后自动安装（Agent 对话进行中、远程终端已连接）");
});

test("idle: counts down the two idle minutes", async () => {
  const { deferralText } = await load();
  const update = { version: "0.8.42", deferral: { deferred: true, version: "0.8.42", busy: [], since: at(-600),
    deadline: at(86000), install_at: at(61) } };
  assert.equal(deferralText(update, NOW), "有新版本 v0.8.42，设备空闲，约 2 分钟后自动安装");
  assert.equal(deferralText({ ...update, deferral: { ...update.deferral, install_at: undefined } }, NOW),
    "有新版本 v0.8.42，等设备空闲后自动安装");
});

test("after the longest wait: installs within minutes even while busy", async () => {
  const { deferralText } = await load();
  const update = { deferral: { deferred: true, version: "0.8.42", busy: ["远程桌面已连接"], since: at(-86500),
    deadline: at(-100), install_at: at(200) } };
  assert.equal(deferralText(update, NOW), "有新版本 v0.8.42，已等待 24 小时，将在 4 分钟内自动安装");
});

test("the automatic round running the installer: says so", async () => {
  const { deferralText } = await load();
  const update = { deferral: { deferred: true, version: "0.8.42", busy: [], installing: true, since: at(-600),
    deadline: at(86000) } };
  assert.equal(deferralText(update, NOW), "有新版本 v0.8.42，正在自动安装");
});
