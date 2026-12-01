"""The model catalog, 思考强度 and the choice of a CLI's binary (docs/agent-chat.md §16.7)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from agent_nexus import agent_cli
from agent_nexus.agents import adapters, installs, mcp_probe, model_catalog, registry
from agent_nexus.agents.adapters import AdapterOptions
from agent_nexus.agents.runner import RunError, _effort

DEFS = registry.builtin_definitions()
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX scripts stand in for the CLIs")


# ---------------------------------------------------------------------------------------- choosing the binary

def fake_cli(path, version, log=None):
    """A ``codex`` that answers ``--version`` (and logs every start to ``log``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    record = f'echo "$@" >> "{log}"\n' if log else ""
    path.write_text(f'#!/bin/sh\n{record}echo "codex-cli {version}"\n')
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def installs_box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "starts.log"
    npm = fake_cli(tmp_path / "npm-bin" / "codex", "0.164.0", log)
    app = fake_cli(tmp_path / "Codex.app" / "Contents" / "Resources" / "codex", "0.171.0-alpha.13.2", log)
    local = fake_cli(home / ".local" / "bin" / "codex", "0.170.0", log)
    monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [(local, "native"), (app, "app")] if name == "codex" else [])
    registry.invalidate()
    env = {"HOME": str(home), "PATH": str(tmp_path / "npm-bin")}
    yield {"env": env, "npm": npm, "app": app, "local": local, "log": log}
    registry.invalidate()


def test_version_order_puts_a_prerelease_before_its_release():
    key = registry.version_key
    assert key("0.171.0-alpha.13.2") > key("0.164.0") and key("0.172.0") > key("0.171.0-alpha.13.2")
    assert key("0.171.0") > key("0.171.0-alpha.13.2") > key("0.171.0-alpha.2")
    assert key("1.10.0") > key("1.9.9") and key("v2.1") == key("2.1.0") and key(None) == ()
    # pre-release identifiers per semver: alpha < beta < rc < release, numbers compared as numbers
    order = ["0.171.0-alpha.2", "0.171.0-alpha.13", "0.171.0-alpha.13.2", "0.171.0-beta.1", "0.171.0-rc.1",
             "0.171.0-rc.10", "0.171.0"]
    shuffled = [order[i] for i in (6, 3, 0, 5, 2, 4, 1)]
    assert sorted(shuffled, key=key) == order


@posix
def test_the_newest_install_is_used_and_each_one_is_asked_once(installs_box):
    d = DEFS["codex"]
    detail = registry.locate_detail(d, installs_box["env"])
    assert detail["path"] == installs_box["app"] and detail["version"] == "0.171.0-alpha.13.2"
    assert detail["chosen"] == "newest" and detail["source"] == "app"
    assert {c["version"] for c in detail["candidates"]} == {"0.164.0", "0.170.0", "0.171.0-alpha.13.2"}
    assert detail["candidates"][0]["path"] == installs_box["npm"]  # the PATH's first
    starts = installs_box["log"].read_text().count("--version")
    assert starts == 3
    # cached per file: the next locate starts nothing
    assert registry.locate(d, installs_box["env"]) == installs_box["app"]
    assert installs_box["log"].read_text().count("--version") == 3
    # the file changes (an upgrade): asked again
    time.sleep(0.01)
    fake_cli(Path(installs_box["npm"]), "0.172.0", installs_box["log"])
    assert registry.locate(d, installs_box["env"]) == installs_box["npm"]
    assert installs_box["log"].read_text().count("--version") == 4
    # a CLI that does not compare its installs takes the first one, without asking any
    first = registry.locate_detail(registry.replace(d, newest_binary=False), installs_box["env"])
    assert first["path"] == installs_box["npm"] and first["chosen"] == "first" and first["candidates"] == []


@posix
def test_an_explicit_path_wins_over_the_automatic_choice(installs_box):
    d = registry.definitions({"agents": {"custom": {"codex": {"path": installs_box["local"]}}}})["codex"]
    detail = registry.locate_detail(d, installs_box["env"])
    assert detail["path"] == installs_box["local"] and detail["chosen"] == "explicit" and detail["source"] == "config"
    assert "--version" not in (installs_box["log"].read_text() if installs_box["log"].exists() else "")
    probed = registry.probe(d, installs_box["env"], fresh=True)
    assert probed["version"] == "0.170.0" and probed["binary"]["chosen"] == "explicit"
    console = registry.replace(DEFS["codex"], path=installs_box["npm"], path_source="console")
    assert registry.locate_detail(console, installs_box["env"])["source"] == "console"
    # newest_binary from agents.custom: off for codex too
    off = registry.definitions({"agents": {"custom": {"codex": {"newest_binary": False}}}})["codex"]
    assert registry.locate(off, installs_box["env"]) == installs_box["npm"]


@posix
def test_a_console_choice_that_is_gone_falls_back_to_the_newest(installs_box, tmp_path):
    # the desktop app's versioned Store folder disappears with an app update
    gone = fake_cli(tmp_path / "OpenAI.Codex_26.1120" / "codex", "0.171.0")
    console = registry.replace(DEFS["codex"], path=gone, path_source="console")
    assert registry.locate_detail(console, installs_box["env"])["chosen"] == "explicit"
    Path(gone).unlink()
    detail = registry.locate_detail(console, installs_box["env"])
    assert detail["path"] == installs_box["app"] and detail["chosen"] == "newest" and detail["choice_missing"] == gone
    probed = registry.probe(console, installs_box["env"], fresh=True)
    assert probed["installed"] and probed["binary"]["choice_missing"] == gone
    assert model_catalog.binary_view(detail)["choice_missing"] == gone
    # agents.custom's own path stays explicit (the owner's config): missing is missing
    configured = registry.replace(DEFS["codex"], path=gone, path_source="")
    assert registry.locate_detail(configured, installs_box["env"]) == {
        "path": None, "version": None, "source": "config", "chosen": "explicit", "candidates": []}


@posix
def test_an_install_the_run_as_user_cannot_run_is_not_chosen(installs_box, tmp_path, monkeypatch):
    broken = tmp_path / "broken" / "codex"
    broken.parent.mkdir()
    broken.write_text("#!/bin/sh\nexit 126\n")
    broken.chmod(0o755)
    original = agent_cli.candidates
    monkeypatch.setattr(agent_cli, "candidates", lambda name, env: [(str(broken), "app")] + original(name, env))
    detail = registry.locate_detail(DEFS["codex"], installs_box["env"])
    assert detail["path"] == installs_box["app"]
    assert next(c for c in detail["candidates"] if c["path"] == str(broken))["error"] == "无法运行"


@posix
def test_claude_effort_only_when_its_help_names_the_flag(tmp_path):
    claude = tmp_path / "claude"
    claude.write_text('#!/bin/sh\necho "  --effort <level>   Effort level for the current session"\n'
                      'echo "                     (low, medium, high, xhigh, max)"\n')
    claude.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": ""}
    registry.invalidate()
    assert registry.cli_efforts(DEFS["claude"], str(claude), env) == ["low", "medium", "high", "xhigh", "max"]
    old = tmp_path / "old-claude"
    old.write_text('#!/bin/sh\necho "  --model <model>  Model for the current session"\n')
    old.chmod(0o755)
    assert registry.cli_efforts(DEFS["claude"], str(old), env) is None
    assert registry.cli_efforts(DEFS["codex"], str(old), env) == []   # per model, from model/list
    assert registry.cli_efforts(DEFS["gemini"], str(old), env) is None
    # --effort without its own list: the next option's choices are not taken for levels
    plain = tmp_path / "plain-claude"
    plain.write_text('#!/bin/sh\necho "  --effort <level>   Effort level for the current session"\n'
                     'echo "  --output-format <format>  Output format (text, json, stream-json)"\n')
    plain.chmod(0o755)
    assert registry.cli_efforts(DEFS["claude"], str(plain), env) == list(DEFS["claude"].efforts)


# ---------------------------------------------------------------------------------------------- 思考强度 argv

@pytest.mark.parametrize("value", ["low", "xhigh", "max", "ultra", "minimal"])
def test_efforts_that_pass(value):
    assert registry.effort_ok(value) and _effort({"effort": value}) == value


@pytest.mark.parametrize("value", ["-c", "High", 'x"y', "a b", "x" * 33, 3])
def test_efforts_that_are_refused(value):
    with pytest.raises(RunError) as info:
        _effort({"effort": value})
    assert info.value.code == "bad_effort"


def test_codex_effort_is_a_config_override_on_exec_resume_and_fork():
    adapter = adapters.CodexExec(DEFS["codex"], AdapterOptions(binary="codex", workdir="/w", model="gpt-6.1-sol",
                                                               effort="xhigh"))
    first = adapter.argv("hi")
    at = first.index('model_reasoning_effort="xhigh"')
    assert first[at - 1] == "-c" and at < first.index("hi")
    adapter.session_id = "thread-1"
    resumed = adapter.argv("again")
    assert resumed.index('model_reasoning_effort="xhigh"') < resumed.index("resume")
    adapter.fork_next = True
    forked = adapter.argv("fork it")
    assert forked.index('model_reasoning_effort="xhigh"') < forked.index("fork")
    # back to the default: no override at all; a switch is announced at once (a process per turn)
    assert adapter.set_effort("", live=False) == [{"type": "effort", "effort": None}]
    assert not any("model_reasoning_effort" in a for a in adapter.argv("plain"))
    assert registry.command_argv(DEFS["codex"], "codex", values={"effort": "-x"}).count("-c") == 1  # never a bad one


def test_claude_effort_flag_and_a_live_process_says_when_it_applies():
    adapter = adapters.ClaudeStream(DEFS["claude"], AdapterOptions(binary="claude", workdir="/w", effort="high"))
    argv = adapter.argv()
    assert argv[argv.index("--effort") + 1] == "high"
    events = adapter.set_effort("max", live=True)
    assert events[0] == {"type": "effort", "effort": "max"} and events[1]["level"] == "notice"
    assert "重新启动" in events[1]["text"] and adapter.argv()[adapter.argv().index("--effort") + 1] == "max"
    gemini = adapters.make(DEFS["gemini"], AdapterOptions(binary="gemini", workdir="/w"))
    assert gemini.set_effort("high")[0]["level"] == "notice"
    assert DEFS["claude"].models()["effort"] and not DEFS["gemini"].models()["effort"]


def test_an_npm_update_installs_latest():
    plan = installs.Installs(DEFS, platform="linux").plan
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(registry, "find_tool", lambda name, env: f"/usr/bin/{name}")
        updated = plan("codex", {}, method="npm", update=True)
        fresh = plan("codex", {}, method="npm")
    assert "@openai/codex@latest" in updated["argv"] and updated["display"] == "npm install -g @openai/codex@latest"
    assert "@openai/codex" in fresh["argv"] and "@openai/codex@latest" not in fresh["argv"]


# ------------------------------------------------------------------------------------------- the catalog itself

FAKE_APP_SERVER = r'''
import json, sys
PAGES = {None: ([{"model": "gpt-6.1-terra", "displayName": "GPT-6.1 Terra", "description": "默认", "isDefault": True,
                  "hidden": False, "defaultReasoningEffort": "medium",
                  "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "快"},
                                                {"reasoningEffort": "medium"}, {"reasoningEffort": "xhigh"}]}], "p2"),
         "p2": ([{"model": "gpt-6-luna", "displayName": "GPT-6 Luna", "supportedReasoningEfforts": ["low", "max", "ultra"]},
                 {"model": "gpt-reserve", "hidden": True, "supportedReasoningEfforts": []}], "p3"),
         "p3": ([{"model": "gpt-6.1-terra"}, {"model": "-bad"}, "junk"], None)}
asked = []
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        out = {"id": msg["id"], "result": {}}
    else:
        cursor = msg["params"].get("cursor")
        asked.append(cursor)
        assert msg["params"]["includeHidden"] is True
        data, nxt = PAGES[cursor]
        out = {"id": msg["id"], "result": {"data": data, "nextCursor": nxt}}
    print(json.dumps(out), flush=True)
'''


@posix
def test_model_list_follows_next_cursor_in_one_app_server_and_keeps_efforts(tmp_path):
    script = tmp_path / "codex"
    script.write_text(f"#!{sys.executable}\n" + FAKE_APP_SERVER)
    script.chmod(0o755)
    found = mcp_probe.codex_models(str(script), {"HOME": str(tmp_path), "PATH": ""}, None, timeout=10)
    models = found["models"]
    assert [m["id"] for m in models] == ["gpt-6.1-terra", "gpt-6-luna", "gpt-reserve"]
    terra, luna, reserve = models
    assert terra["default"] and terra["default_effort"] == "medium" and terra["label"] == "GPT-6.1 Terra"
    assert terra["efforts"] == [{"id": "low", "desc": "快"}, {"id": "medium"}, {"id": "xhigh"}]
    assert luna["efforts"] == [{"id": "low"}, {"id": "max"}, {"id": "ultra"}] and "default_effort" not in luna
    assert reserve["hidden"] is True


@posix
def test_a_model_list_cut_short_is_marked_partial(tmp_path):
    script = tmp_path / "codex"
    # the second page is never answered: the app-server exits after the first one
    script.write_text(f"#!{sys.executable}\n" + FAKE_APP_SERVER.replace("    print(json.dumps(out), flush=True)",
                                                                     "    if cursor == 'p2': sys.exit(0)\n"
                                                                     "    print(json.dumps(out), flush=True)")
                      .replace("    if msg[\"method\"] == \"initialize\":", "    cursor = None\n"
                               "    if msg[\"method\"] == \"initialize\":"))
    script.chmod(0o755)
    found = mcp_probe.codex_models(str(script), {"HOME": str(tmp_path), "PATH": ""}, None, timeout=10)
    assert [m["id"] for m in found["models"]] == ["gpt-6.1-terra"] and found["partial"] is True


def test_models_cache_json_keeps_efforts_and_drops_hidden_models(tmp_path):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-6-sol", "display_name": "GPT-6 Sol", "default_reasoning_level": "high",
         "supported_reasoning_levels": [{"effort": "low", "description": "d"}, {"effort": "high"}]},
        {"slug": "codex-auto-review", "visibility": "hide"}]}))
    listed = mcp_probe.codex_models_cache(tmp_path, {})
    assert listed == [{"id": "gpt-6-sol", "label": "GPT-6 Sol", "desc": "", "default_effort": "high",
                       "efforts": [{"id": "low", "desc": "d"}, {"id": "high"}]}]


def test_catalog_keeps_the_newest_versions_and_answers_the_latest(tmp_path):
    catalog = model_catalog.Catalog(tmp_path)
    for n in range(6):
        catalog.put("u", "codex", f"0.16{n}.0", [{"id": f"m{n}"}])
        time.sleep(0.002)
    data = json.loads((tmp_path / ".anx" / "model-catalog.json").read_text())
    assert sorted(data["u|codex"]) == ["0.162.0", "0.163.0", "0.164.0", "0.165.0"]
    assert catalog.get("u", "codex", "0.165.0")["models"] == [{"id": "m5"}]
    assert catalog.get("u", "codex", "0.160.0") is None and catalog.get("other", "codex", "0.165.0") is None
    assert catalog.latest("u", "codex")[0] == "0.165.0"
    # borrowed for another version: the highest one not newer than the version in use
    assert catalog.latest("u", "codex", "0.164.5")[0] == "0.164.0"
    assert catalog.latest("u", "codex", "0.100.0")[0] == "0.165.0"   # only newer ones: the last checked
    catalog.put("u", "codex", None, [{"id": "x"}])
    assert catalog.get("u", "codex", None)["models"] == [{"id": "x"}]
    assert model_catalog.has_model([{"id": "GPT-6.2-Sol"}], "gpt-6.2-sol")
    assert not model_catalog.has_model([], "gpt-6.2-sol")


# --------------------------------------------------------------------------------------- the error, in Chinese

REFUSED = ('{"type":"error","status":400,"error":{"type":"invalid_request_error","message":"The \'gpt-6.2-sol\' model is '
           'not supported when using Codex with a ChatGPT account.","code":"model_not_found",'
           '"subreason":"model_not_in_accessible_catalog"}}')
METADATA = ("Model metadata for `gpt-6.2-sol` not found. Defaulting to fallback metadata; this can degrade performance "
            "and cause issues.")


def test_codex_refusing_the_model_is_explained_with_the_version_in_use():
    found = model_catalog.codex_model_error(REFUSED, "gpt-6.2-sol", "0.164.0")
    assert found["code"] == "model_unsupported" and found["model"] == "gpt-6.2-sol" and "level" not in found
    assert found["text"].startswith("当前 Codex 0.164.0 不支持 gpt-6.2-sol")
    # the metadata warning alone stays as Codex wrote it (custom providers get it for models that work)
    assert model_catalog.codex_model_error(METADATA, None, "0.164.0") is None
    both = model_catalog.codex_model_error(METADATA + " model_not_in_accessible_catalog", None, "0.164.0")
    assert both["model"] == "gpt-6.2-sol"
    # a bare model_not_found (a custom provider's typo) is not this
    assert model_catalog.codex_model_error('{"code":"model_not_found","message":"no such model"}', "m", None) is None
    assert model_catalog.codex_model_error("ignoring 1 unrecognized configuration setting", "m", None) is None
    assert model_catalog.unsupported_text("Codex", None, "x").startswith("当前 Codex 不支持 x")


def test_codex_adapter_maps_the_warning_and_the_refused_turn():
    adapter = adapters.CodexExec(DEFS["codex"], AdapterOptions(binary="codex", workdir="/w", model="gpt-6.2-sol",
                                                               cli_version="0.164.0"))
    adapter.argv("hi")
    adapter.feed('{"type": "turn.started"}')
    held = adapter.feed(json.dumps({"type": "error", "message": METADATA}))
    assert held == []  # held one line (a failure with the same text would replace it)
    events = adapter.feed(json.dumps({"type": "error", "message": REFUSED}))
    assert events[0] == {"type": "error", "level": "warn", "text": METADATA}
    events = adapter.feed(json.dumps({"type": "turn.failed", "error": {"message": REFUSED}}))
    errors = [e for e in events if e["type"] == "error"]
    assert len(errors) == 1 and errors[0]["code"] == "model_unsupported" and errors[0]["action"] == "model_check"
    assert errors[0]["text"].startswith("当前 Codex 0.164.0 不支持 gpt-6.2-sol") and "model_not_in_accessible_catalog" in errors[0]["detail"]
    assert events[-1] == {"type": "status", "state": "failed", "session_id": None}
