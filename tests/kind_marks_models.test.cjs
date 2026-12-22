"use strict";
// The CLI marks (ui/kind-icons.js, used by kindMark in ui/agent-admin.js and ui/chat.js) and the chat's model chip
// helpers (ui/chat.js, docs/agent-chat.md §16.7).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const UI = path.join(__dirname, "../agent_nexus/static/ui");
const load = (name) => import(pathToFileURL(path.join(UI, name)).href);

test("every CLI kind, API kinds and unknown kinds get a mark", async () => {
  const { kindGlyph, kindSvg, KIND_MARKS } = await load("kind-icons.js");
  for (const kind of ["claude", "codex", "dsh", "gemini", "api:x/y", "mycli", "", undefined]) {
    const glyph = kindGlyph(kind);
    assert.ok(glyph.body && glyph.body.length > 20, String(kind));
    const svg = kindSvg(kind, { size: 20 });
    assert.ok(svg.startsWith("<svg") && svg.includes('width="20"') && svg.includes('aria-hidden="true"'), String(kind));
    assert.ok(!/<script|\son\w+=/i.test(svg), String(kind));
  }
  for (const kind of ["claude", "codex", "dsh", "gemini"]) {
    assert.equal(kindGlyph(kind).key, kind);
    assert.ok(KIND_MARKS[kind].label);
  }
  assert.notEqual(kindGlyph("claude").body, kindGlyph("codex").body);
  assert.equal(kindGlyph("mycli").key, "custom");
  assert.equal(kindGlyph("api:deepseek/deepseek-chat").key, "api");
  assert.equal(kindGlyph("api:deepseek/deepseek-chat").vendor, "dsh");
  assert.equal(kindGlyph("api:google/gemini-2.5-pro").vendor, "gemini");
  assert.equal(kindGlyph("api:anthropic/claude-x").vendor, "anthropic");
  assert.equal(kindGlyph("api:openrouter/foo").vendor, "");
  assert.equal(kindGlyph("api:openai/gpt-5").vendor, "openai");
  // the real Codex mark (LobeHub icons): one even-odd path with the >_ cut out, not the old Lucide cloud glyph
  assert.match(kindGlyph("codex").body, /fill-rule="evenodd"/);
  assert.doesNotMatch(kindGlyph("codex").body, /stroke=/);
  assert.notEqual(kindGlyph("codex").body, kindGlyph("api:openai/gpt-5").body);
});

test("kindMark draws the mark everywhere a kind is shown; the brand marks are credited", () => {
  const admin = fs.readFileSync(path.join(UI, "agent-admin.js"), "utf8");
  assert.match(admin, /import \{ kindGlyph, kindSvg \} from "\.\/kind-icons\.js"/);
  assert.match(admin, /kindSvg\(kind, \{ size: px \}\)/);
  const chat = fs.readFileSync(path.join(UI, "chat.js"), "utf8");
  assert.match(chat, /kindMark as baseMark/);
  assert.match(chat, /function kindMark\(kind, opts = \{\}\) \{ return baseMark\(kind, opts\); \}/);
  assert.match(chat, /kindMark\(s.kind, \{ label: kindLabel\(s.kind, agentInfo\(s.kind\)\) \}\)/, "session rows carry the kind mark");
  assert.match(chat, /kindMark\(S\.kind, \{ size: "xs" \}\)/, "the Agent chip carries the mark");
  const css = fs.readFileSync(path.join(UI, "ui.css"), "utf8");
  for (const kind of ["claude", "codex", "dsh", "gemini", "custom", "api"]) assert.ok(css.includes(`.aa-mark[data-kind="${kind}"]`), kind);
  const tokens = fs.readFileSync(path.join(UI, "tokens.css"), "utf8");
  assert.equal((tokens.match(/--kind-claude:/g) || []).length, 3, "light and both dark blocks");
  const icons = fs.readFileSync(path.join(UI, "kind-icons.js"), "utf8");
  assert.match(icons, /Simple Icons v16\.37\.0/);
  assert.ok(fs.readFileSync(path.join(UI, "LICENSE-simple-icons.txt"), "utf8").includes("CC0 1.0 Universal"));
  const notices = fs.readFileSync(path.join(__dirname, "../THIRD_PARTY_NOTICES.md"), "utf8");
  assert.match(notices, /Simple Icons/);
  assert.match(icons, /@lobehub\/icons-static-svg v1\.107\.0/);
  assert.ok(fs.readFileSync(path.join(UI, "LICENSE-lobe-icons.txt"), "utf8").includes("Copyright (c) 2023 LobeHub"));
  assert.match(notices, /LobeHub icons/);
});

test("the model chip: shown only when the device says the CLI can choose one", async () => {
  const { modelChoosable, modelLabel, modelMenuItems, MODEL_RE } = await load("chat.js");
  assert.equal(modelChoosable({ models: { flag: true } }, "claude"), true);
  assert.equal(modelChoosable({ models: { flag: false, protocol: true } }, "dsh"), true);
  assert.equal(modelChoosable({ models: { flag: false, protocol: false } }, "mycli"), false);
  assert.equal(modelChoosable({}, "claude"), false, "an older device: no chip");
  assert.equal(modelChoosable({ models: { flag: true } }, "api:deepseek/x"), false, "an API kind is its model");
  assert.equal(modelLabel(""), "默认模型");
  assert.equal(modelLabel("", { default: "gpt-6.1-sol" }), "默认模型（gpt-6.1-sol）");
  assert.equal(modelLabel("opus", { models: [{ id: "opus", label: "Opus" }] }), "Opus");
  assert.equal(modelLabel("my-model"), "my-model");
  const items = modelMenuItems({ models: [{ id: "opus", label: "Opus", desc: "更强" }], default: "sonnet" }, "custom-1", { cli: "Claude", last: "haiku" });
  assert.deepEqual(items.map((i) => i.id), ["", "opus", "custom-1", "haiku"]);
  assert.equal(items[0].desc, "使用 Claude 自己的设置（sonnet）");
  assert.equal(items.find((i) => i.checked).id, "custom-1");
  // the alias is not repeated under its capitalised label; the session's last model is marked where it is listed
  const listed = modelMenuItems({ models: [{ id: "sonnet", label: "Sonnet", desc: "日常编码" }, { id: "opus", label: "Opus" }] }, "sonnet", { last: "opus" });
  assert.equal(listed.find((i) => i.id === "sonnet").desc, "日常编码");
  assert.equal(listed.find((i) => i.id === "opus").desc, "这个会话上次用的");
  assert.equal(listed.length, 3, "no separate entry for a listed last model");
  for (const ok of ["opus", "gpt-5.6-sol", "gemini-2.5-pro", "sonnet[1m]", "deepseek/deepseek-v4", "a@b+c=d"]) assert.ok(MODEL_RE.test(ok), ok);
  for (const bad of ["-m", "a b", "x\"y", "%PATH%", "a!b", "", "x".repeat(101)]) assert.ok(!MODEL_RE.test(bad), bad);
});

test("the chat sends the model with the run and remembers it per CLI", () => {
  const chat = fs.readFileSync(path.join(UI, "chat.js"), "utf8");
  assert.match(chat, /model: model \|\| undefined,/, "agent_run_open carries the model");
  assert.match(chat, /sendParams\.model = model/, "agent_run_send carries a changed model");
  assert.match(chat, /store\.write\(\{ modelByRunner: S\.modelByRunner \}\)/);
  assert.match(chat, /function modelKey\(kind\) \{ return `\$\{S\.device \?\? ""\}:\$\{kind\}`; \}/, "model lists are per device");
  assert.doesNotMatch(chat, /S\.lastModel = ev\.model/, "an ACP start-of-session report is not the session's last model");
  assert.match(chat, /call\("agent_models", \{ kind/);
  assert.match(chat, /case "model": \{/);
  const fake = fs.readFileSync(path.join(__dirname, "../docs/mockups/agent-fake-api.js"), "utf8");
  assert.match(fake, /agent_models: /);
  assert.match(fake, /kind: "drive"/, "the mockup's Windows device lists its drives");
});

test("思考强度: the chosen model's levels, Chinese names with the raw value, 默认 says what it is", async () => {
  const { effortChoices, effortMenuItems, effortLabel, EFFORT_LABELS } = await load("chat.js");
  const codex = { effort: true, efforts: [], default: "", default_effort: "", models: [
    { id: "gpt-6.1-terra", default: true, default_effort: "medium", efforts: [{ id: "low", desc: "快" }, { id: "medium" }, { id: "xhigh" }] },
    { id: "gpt-6-luna", efforts: ["low", "max", "ultra"] }, { id: "gpt-6-plain" }] };
  // no model chosen: the CLI's default model (isDefault) decides
  assert.deepEqual(effortChoices(codex, "").efforts.map((e) => e.id), ["low", "medium", "xhigh"]);
  assert.equal(effortChoices(codex, "").def, "medium");
  assert.deepEqual(effortChoices(codex, "gpt-6-luna").efforts.map((e) => e.id), ["low", "max", "ultra"], "string form");
  assert.deepEqual(effortChoices(codex, "gpt-6-plain").efforts, [], "a model without levels: no chip");
  assert.deepEqual(effortChoices(codex, "typed-by-hand").efforts, [], "a model Codex does not list: no levels to offer");
  assert.equal(effortChoices({ ...codex, default_effort: "high" }, "gpt-6-luna").def, "high", "config.toml wins");
  // Claude: the CLI's own levels whatever the model; an older device / a CLI without effort: nothing
  const claude = { effort: true, efforts: [{ id: "low" }, { id: "high" }, { id: "max" }], models: [{ id: "opus", label: "Opus" }] };
  assert.deepEqual(effortChoices(claude, "my-claude-model").efforts.map((e) => e.id), ["low", "high", "max"]);
  assert.deepEqual(effortChoices({ models: codex.models }, "").efforts, [], "no effort flag from the device");
  assert.deepEqual(effortChoices(undefined, "").efforts, []);
  // a list borrowed from a newer Codex (this version's could not be read): only the levels every version takes
  assert.deepEqual(effortChoices({ ...codex, catalog_version: "0.171.0", catalog_newer: true }, "gpt-6-luna").efforts.map((e) => e.id), ["low"]);
  assert.deepEqual(effortChoices({ ...codex, catalog_version: "0.160.0" }, "gpt-6-luna").efforts.map((e) => e.id), ["low", "max", "ultra"]);
  const items = effortMenuItems(effortChoices(codex, ""), "xhigh");
  assert.deepEqual(items.map((i) => [i.id, i.label]), [["", "默认（中）"], ["low", "低"], ["medium", "中"], ["xhigh", "超高"]]);
  assert.equal(items.find((i) => i.checked).id, "xhigh");
  assert.equal(items[1].desc, "low · 快", "the raw value stays visible");
  assert.equal(items[3].title, "xhigh");
  assert.equal(effortMenuItems(effortChoices(codex, ""), "ultra").find((i) => i.checked).id, "", "a level the model lacks is 默认");
  assert.equal(effortLabel("max"), "极高");
  assert.equal(effortLabel("turbo"), "turbo");
  for (const v of ["low", "medium", "high", "xhigh", "max", "ultra"]) assert.ok(EFFORT_LABELS[v], v);
});

test("the model list: a failed answer never empties a good one; hidden models only count for checks", async () => {
  const { mergeModelList, modelListed, modelMenuItems } = await load("chat.js");
  const good = { models: [{ id: "gpt-6.1-sol" }], source: "cli", cli_version: "0.164.0" };
  const kept = mergeModelList(good, { models: [], source: "hints", note: "app-server 没有回答" });
  assert.deepEqual(kept.models, good.models);
  assert.equal(kept.source, "cli");
  assert.equal(kept.stale, true);
  assert.equal(kept.note, "app-server 没有回答");
  assert.deepEqual(mergeModelList(good, { models: [{ id: "x" }], source: "saved" }).models, [{ id: "x" }]);
  assert.deepEqual(mergeModelList(undefined, { models: [] }).models, []);
  const list = { models: [{ id: "gpt-6.1-sol" }, { id: "gpt-reserve", hidden: true }] };
  assert.ok(modelListed(list, "GPT-6.1-SOL") && modelListed(list, "gpt-reserve") && !modelListed(list, "gpt-6.2-sol"));
  assert.deepEqual(modelMenuItems(list, "").map((i) => i.id), ["", "gpt-6.1-sol"], "hidden models stay out of the menu");
  assert.ok(modelMenuItems(list, "gpt-reserve").some((i) => i.id === "gpt-reserve" && i.checked), "unless chosen");
});

test("the chat checks a model the CLI does not list before sending, and sends the 思考强度 like the model", () => {
  const chat = fs.readFileSync(path.join(UI, "chat.js"), "utf8");
  assert.match(chat, /if \(!\(await modelCheckBeforeSend\(\)\)\) \{ if \(queued\) requeue\(queued\); return; \}/);
  assert.match(chat, /call\("agent_model_check", \{ kind, model \}\)/);
  assert.match(chat, /effort: effort \|\| undefined,/, "agent_run_open carries the effort");
  assert.match(chat, /sendParams\.effort = effort/, "agent_run_send carries a changed effort");
  assert.match(chat, /store\.write\(\{ effortBy: S\.effortBy \}\)/, "remembered per device and kind");
  // viewing a session / attaching to a run sets only that session's level, never the device's remembered one
  assert.equal((chat.match(/setEffort\([^)]*\{ quiet: true, session: true \}\)/g) || []).length, 2);
  assert.doesNotMatch(chat, /setEffort\([^)]*\{ quiet: true \}\)/);
  assert.match(chat, /runModel: null, runEffort: null, runPermission: null, sessionEffort: null/, "reset with the run's model");
  // 改用 another Codex while a run is open: that run is closed so the send resumes the session on the new binary
  assert.match(chat, /call\("agent_run_close", \{ rid \}\)/);
  assert.match(chat, /list\.partial \|\| modelListed\(list, model\)/, "a partial list proves nothing");
  assert.match(chat, /call\("agent_install", \{ kind, method: "npm", update: true \}\)/, "the upgrade runs only from its button");
  assert.match(chat, /ev\.action === "model_check"/);
  assert.match(chat, /case "effort": \{/);
  const admin = fs.readFileSync(path.join(UI, "agent-admin.js"), "utf8");
  assert.match(admin, /callOp\(api, "agent_binary_use", \{ kind, path \}, device\)/);
  assert.match(admin, /\bbrain: '/);
});

test("the Agent page says which install of a CLI runs", async () => {
  const { binaryNote } = await load("agent-admin.js");
  assert.equal(binaryNote(null), "");
  assert.equal(binaryNote({ chosen: "newest", source: "app", candidates: [{}, {}] }), "桌面版自带 · 找到 2 个，用版本最新的");
  assert.equal(binaryNote({ chosen: "newest", source: "npm", candidates: [{}] }), "npm");
  assert.equal(binaryNote({ chosen: "explicit", source: "config", candidates: [] }), "配置文件指定");
  assert.equal(binaryNote({ chosen: "explicit", source: "console", candidates: [] }), "手动选择");
  assert.match(binaryNote({ chosen: "newest", source: "npm", candidates: [{}], choice_missing: "/gone/codex" }), /手动选择的 \/gone\/codex 已不存在，暂用自动选择/);
});
