"""Slash commands (agent_nexus/agents/commands.py, docs/agent-chat.md §20): the per-CLI table, command-file
discovery, expansion and its safety rules, the adapters' command events and the hub's routing."""
import asyncio
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from agent_nexus.agents import adapters, commands, registry
from agent_nexus.agents.adapters import AdapterOptions


def by_name(items):
    return {c["name"]: c for c in items}


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# -- the static table ---------------------------------------------------------------------------------------------
def test_builtins_have_one_record_per_name_and_a_reason_when_greyed():
    for fam, items in commands.BUILTINS.items():
        assert not [n for n, k in Counter(c["name"] for c in items).items() if k > 1], fam
        for c in items:
            assert c["action"] in commands.ACTIONS
            assert commands.NAME_RE.fullmatch(c["name"])
            assert set(c) >= {"name", "label", "description", "hint", "source", "scope", "action", "target", "reason", "id"}
            if c["action"] == "unsupported":
                assert c["reason"], (fam, c["name"])
            if c["action"] == "local":
                assert c["target"], (fam, c["name"])


def test_per_cli_handling_follows_the_design():
    claude = by_name(commands.BUILTINS["claude"])
    assert claude["compact"]["action"] == "pass" and claude["clear"]["action"] == "pass"
    for name in ("model", "effort", "resume", "new", "stop"):
        assert claude[name]["action"] == "local", name
    assert claude["config"]["action"] == "unsupported" and claude["rewind"]["action"] == "unsupported"
    codex = by_name(commands.BUILTINS["codex"])
    for name in ("new", "fork", "model", "status", "rename", "stop"):
        assert codex[name]["action"] == "local", name
    assert codex["init"]["action"] == "expand" and codex["init"]["id"] == "codex:builtin:init"
    assert codex["compact"]["action"] == "unsupported" and "自动压缩" in codex["compact"]["reason"]
    assert codex["review"]["action"] == "unsupported" and "第二期" in codex["review"]["reason"]
    gemini = by_name(commands.BUILTINS["gemini"])
    for name in ("memory", "extensions", "init", "restore", "about", "help"):
        assert gemini[name]["action"] == "pass", name
    for name in ("model", "clear", "stats"):
        assert gemini[name]["action"] == "local", name
    assert gemini["compress"]["action"] == "unsupported"
    dsh = by_name(commands.BUILTINS["acp"])
    assert {c["action"] for c in dsh.values()} <= {"local", "unsupported"}
    assert commands.family("dsh", "acp") == "acp" and commands.family("api:x/y", "api") == "plain"
    assert commands.family("mycli", "claude-stream") == "claude"


def test_codex_init_is_the_bundled_prompt(tmp_path):
    done = commands.expand("codex", {"id": "codex:builtin:init", "args": ""}, tmp_path)
    assert done["text"].startswith("Generate a file named AGENTS.md") and done["shown"] == "/init"
    assert commands.CODEX_INIT.is_file()


# -- discovery ----------------------------------------------------------------------------------------------------
def test_claude_discovery_namespaces_frontmatter_and_scope(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    write(home / ".claude/commands/fix.md", "---\ndescription: Fix it\nargument-hint: <issue>\n---\nFix $ARGUMENTS\n")
    write(home / ".claude/commands/git/commit.md", "commit things")
    write(work / ".claude/commands/fix.md", "---\ndescription: project fix\n---\nproject")
    write(home / ".claude/skills/pdf/SKILL.md", "---\nname: pdf\ndescription: PDF tools\n---\nbody")
    write(home / ".claude/commands/bad name!.md", "x")
    found = by_name(commands.discover("claude", home, str(work)))
    assert found["fix"]["scope"] == "project" and found["fix"]["description"] == "project fix"
    assert found["fix"]["action"] == "pass" and found["fix"]["where"] == "项目"
    assert found["git:commit"]["action"] == "pass" and found["git:commit"]["scope"] == "user"
    assert found["pdf"]["source"] == "skill"
    assert not [n for n in found if " " in n]
    assert all("path" not in c for c in found.values())  # no file paths go to the client
    user_only = by_name(commands.discover("claude", home, None))
    assert user_only["fix"]["description"] == "Fix it" and user_only["fix"]["hint"] == "<issue>"


def test_files_never_shadow_our_mappings_but_a_claude_skill_may(tmp_path):
    home = tmp_path / "home"
    write(home / ".claude/commands/model.md", "x")
    write(home / ".claude/skills/review/SKILL.md", "---\ndescription: my review\n---\n")
    write(home / ".claude/skills/effort/SKILL.md", "---\ndescription: nope\n---\n")
    write(home / ".codex/prompts/new.md", "x")
    claude = by_name(commands.discover("claude", home))
    assert claude["model"]["action"] == "local"
    assert claude["review"]["source"] == "skill" and claude["review"]["description"] == "my review"
    assert claude["effort"]["action"] == "local"  # guarded: its arguments would reach the user's settings
    codex = by_name(commands.discover("codex", home))
    assert codex["new"]["action"] == "local" and codex["prompts:new"]["action"] == "expand"


def test_discovery_limits(tmp_path):
    home = tmp_path / "home"
    root = home / ".gemini/commands"
    write(root / "a/b/deep.toml", 'prompt = "ok"')
    write(root / "a/b/c/too_deep.toml", 'prompt = "no"')
    write(root / "big.toml", 'prompt = "' + "x" * (commands.FILE_MAX + 10) + '"')
    write(root / "notoml.toml", "prompt = [unclosed")
    write(root / "noprompt.toml", 'description = "x"')
    outside = write(tmp_path / "outside/evil.toml", 'prompt = "escaped"')
    os.symlink(outside, root / "evil.toml")
    os.symlink(outside.parent, root / "linked")
    found = by_name(commands.discover("gemini", home))
    assert "a:b:deep" in found
    assert not {"a:b:c:too_deep", "big", "notoml", "noprompt", "evil", "linked:evil"} & set(found)
    for n in range(commands.DIR_MAX + 20):
        write(home / f".codex/prompts/p{n:03}.md", "x")
    codex = [c for c in commands.discover("codex", home) if c["source"] == "file"]
    assert len(codex) == commands.DIR_MAX


def test_gemini_shell_and_file_injection_are_greyed(tmp_path):
    home = tmp_path / "home"
    write(home / ".gemini/commands/run.toml", 'description = "runs"\nprompt = "Look: !{git diff}"')
    write(home / ".gemini/commands/read.toml", 'prompt = "Read @{README.md}"')
    write(home / ".gemini/commands/ok.toml", 'prompt = "Summarise {{args}} please"')
    found = by_name(commands.discover("gemini", home))
    for name in ("run", "read"):
        assert found[name]["action"] == "unsupported" and "不执行" in found[name]["reason"] and found[name]["id"] is None
    assert found["ok"]["action"] == "expand"
    with pytest.raises(commands.CommandError):
        commands.expand("gemini", {"id": "gemini:user:run", "args": ""}, home)


def test_codex_skills_become_mentions(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    write(home / ".codex/skills/deploy/SKILL.md", "---\nname: deploy\ndescription: Ship it\n---\n")
    write(work / ".codex/skills/lint/SKILL.md", "---\ndescription: Lint\n---\n")
    found = by_name(commands.discover("codex", home, str(work)))
    assert found["deploy"]["insert"] == "$deploy " and found["deploy"]["action"] == "pass"
    assert found["lint"]["scope"] == "project"
    # a $mention shadows no /command: a skill named like a built-in is listed beside it, and "/init" stays ours
    write(home / ".codex/skills/init/SKILL.md", "---\nname: init\ndescription: Set up\n---\n")
    found = commands.discover("codex", home, str(work))
    inits = [c for c in found if c["name"] == "init"]
    assert [c["source"] for c in inits] == ["builtin", "skill"] and inits[1]["insert"] == "$init "


def test_project_names_are_only_the_folders_own(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    write(home / ".claude/commands/both.md", "x")
    write(work / ".claude/commands/both.md", "x")
    write(work / ".claude/commands/mine.md", "x")
    write(work / ".claude/skills/tool/SKILL.md", "---\nname: tool\n---\n")
    assert commands.project_names("claude", home, str(work)) == {"mine", "tool"}
    assert commands.project_names("plain", home, str(work)) == set()


def test_codex_home_and_claude_config_dir_are_honoured(tmp_path):
    home = tmp_path / "home"
    write(tmp_path / "ch/prompts/x.md", "x")
    write(tmp_path / "cc/commands/y.md", "y")
    assert "prompts:x" in by_name(commands.discover("codex", home, env={"CODEX_HOME": str(tmp_path / "ch")}))
    assert "y" in by_name(commands.discover("claude", home, env={"CLAUDE_CONFIG_DIR": str(tmp_path / "cc")}))


# -- expansion ----------------------------------------------------------------------------------------------------
def test_codex_substitution():
    sub = commands.codex_substitute
    assert sub("Fix $1 then $2; all: $ARGUMENTS", 'a "b c"') == "Fix a then b c; all: a b c"
    assert sub("Hi $NAME from $PLACE, cost $$5, $3", "NAME=Ann x") == "Hi Ann from $PLACE, cost $5, "
    # one pass: a placeholder inside an argument stays literal
    assert sub("say $1 and $2", "'$2' two") == "say $2 and two"
    assert commands.split_args("a 'b c' \"d e\" f") == ["a", "b c", "d e", "f"]


def test_gemini_substitution():
    assert commands.gemini_substitute("Explain {{args}}.", "x y", "/e x y") == "Explain x y."
    assert commands.gemini_substitute("Explain.", "x y", "/e x y") == "Explain.\n\n/e x y"
    assert commands.gemini_substitute("Explain.", "", "/e") == "Explain."


def test_expand_codex_prompt_and_refuse_forged_ids(tmp_path):
    home = tmp_path / "home"
    write(home / ".codex/prompts/fix.md", "---\ndescription: d\n---\nFix $1 in $FILE\n")
    done = commands.expand("codex", {"id": "codex:user:prompts:fix", "args": "bug FILE=a.py"}, home)
    sha = done.pop("sha")
    assert done == {"name": "prompts:fix", "text": "Fix bug in a.py", "scope": "user", "shown": "/prompts:fix bug FILE=a.py"}
    assert sha == by_name(commands.discover("codex", home))["prompts:fix"]["sha"]
    with pytest.raises(commands.CommandError) as changed:   # the file is not the one the client listed / previewed
        commands.expand("codex", {"id": "codex:user:prompts:fix", "args": "", "sha": "0" * 32}, home)
    assert changed.value.code == "command_changed"
    for forged in ({"id": "codex:user:prompts:../../etc/passwd"}, {"id": str(home / ".codex/prompts/fix.md")},
                   {"id": "codex:user:prompts:nope"}, {"id": "codex:builtin:new"}, {"path": "x"}, "fix", None,
                   {"id": "claude:user:fix"}):
        with pytest.raises(commands.CommandError):
            commands.expand("codex", forged, home)
    big = write(home / ".codex/prompts/big.md", "$ARGUMENTS" * 10)
    with pytest.raises(commands.CommandError):
        commands.expand("codex", {"id": "codex:user:prompts:big", "args": "x" * 20000}, home)
    assert big.is_file()


def test_expand_rereads_the_file_under_its_root(tmp_path):
    """A file swapped for a symlink out of the commands folder after discovery is no longer found."""
    home = tmp_path / "home"
    target = write(home / ".gemini/commands/t.toml", 'prompt = "one {{args}}"')
    assert commands.expand("gemini", {"id": "gemini:user:t", "args": "x"}, home)["text"] == "one x"
    target.unlink()
    os.symlink(write(tmp_path / "secret.toml", 'prompt = "secret"'), target)
    with pytest.raises(commands.CommandError):
        commands.expand("gemini", {"id": "gemini:user:t", "args": ""}, home)


def test_read_opens_the_checked_path_only(tmp_path):
    """The read itself re-checks the real path under its root: a symlink (or a folder swapped for one) leading out
    is refused at open time, not only at discovery; a link that stays inside the root is read."""
    root = tmp_path / "root"
    inside = write(root / "a.md", "inside")
    os.symlink(inside, root / "alias.md")
    assert commands._read(root / "alias.md", root) == "inside"
    outside = write(tmp_path / "out" / "a.md", "secret")
    os.symlink(outside, root / "evil.md")
    assert commands._read(root / "evil.md", root) is None
    (root / "sub").mkdir()
    write(root / "sub" / "b.md", "b")
    assert commands._read(root / "sub" / "b.md", root) == "b"
    os.rename(root / "sub", tmp_path / "gone")
    os.symlink(tmp_path / "out", root / "sub")       # the folder swapped for a link out between check and read
    write(tmp_path / "out" / "b.md", "secret")
    assert commands._read(root / "sub" / "b.md", root) is None


# -- the adapters' events -----------------------------------------------------------------------------------------
def claude_adapter():
    d = registry.builtin_definitions()["claude"]
    return adapters.ClaudeStream(d, AdapterOptions(binary="claude", workdir="/tmp", permission="ask"))


def acp_adapter(kind="gemini"):
    defs = registry.builtin_definitions()
    return adapters.Acp(defs[kind], AdapterOptions(binary=kind, workdir="/tmp", permission="ask"))


def test_claude_init_announces_its_commands_once():
    a = claude_adapter()
    init = {"type": "system", "subtype": "init", "session_id": "s1", "model": "m", "slash_commands": ["compact", "review", "my:cmd"],
            "skills": ["pdf"]}
    first = a.feed(json.dumps(init))
    cmds = [e for e in first if e["type"] == "commands"]
    assert cmds == [{"type": "commands", "source": "cli", "names": ["compact", "review", "my:cmd"], "skills": ["pdf"]}]
    assert not [e for e in a.feed(json.dumps(init)) if e["type"] == "commands"]  # init again before the next turn
    init["slash_commands"].append("new")
    assert [e for e in a.feed(json.dumps(init)) if e["type"] == "commands"]


def test_claude_synthetic_reply_is_command_output_without_usage():
    a = claude_adapter()
    a.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-x"}))
    events = a.feed(json.dumps({"type": "assistant", "message": {"id": "m1", "model": "<synthetic>", "content": [
        {"type": "text", "text": "Total cost: $0.01"}], "usage": {"input_tokens": 5000}}}))
    assert events == [{"type": "command_output", "text": "Total cost: $0.01"}]
    assert a._context_used is None and a.model == "claude-x"


def test_claude_init_persists_only_an_explicit_fork_of_the_current_session():
    a = claude_adapter()
    init = {"type": "system", "subtype": "init"}
    a.feed(json.dumps({**init, "session_id": "p"}))
    events = a.feed(json.dumps({**init, "session_id": "child", "forkedFrom": {"sessionId": "p"}}))
    assert a.forked_from == "p" and events[0]["forked_from"] == "p"
    a.feed(json.dumps({"type": "conversation_reset", "new_conversation_id": "other"}))
    assert a.forked_from is None
    for sid, source in (("plain", None), ("unrelated", "ghost")):
        events = a.feed(json.dumps({**init, "session_id": sid, "forkedFrom": {"sessionId": source}}))
        assert a.forked_from is None and "forked_from" not in events[0]


def test_claude_clear_and_compact_events():
    a = claude_adapter()
    a.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}))
    events = a.feed(json.dumps({"type": "conversation_reset", "new_conversation_id": "s2"}))
    assert {"type": "divider", "text": "上下文已清空"} in events and a.session_id == "s2"
    assert a.feed(json.dumps({"type": "system", "subtype": "status", "status": "compacting"})) == [{"type": "compact", "state": "running"}]
    done = a.feed(json.dumps({"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "manual", "pre_tokens": 12345}}))
    assert done == [{"type": "compact", "state": "done", "pre_tokens": 12345, "trigger": "manual"}]


def test_acp_available_commands_and_command_output():
    a = acp_adapter("gemini")
    assert "about" in a.command_names  # Gemini's set until it says its own
    update = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "x", "update": {
        "sessionUpdate": "available_commands_update", "availableCommands": [
            {"name": "about", "description": "Version"}, {"name": "memory", "description": "Mem", "input": {"hint": "show|add"}},
            {"name": "", "description": "empty"}]}}}
    events = a.feed(json.dumps(update))
    assert events == [{"type": "commands", "source": "acp", "items": [
        {"name": "about", "description": "Version", "hint": ""}, {"name": "memory", "description": "Mem", "hint": "show|add"}]}]
    a.session_id, a.ready = "x", True
    a._prompt("/about")
    sent = json.loads(a.outbox[-1])
    assert sent["params"]["prompt"] == [{"type": "text", "text": "/about"}]
    chunk = {"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                                                                 "content": {"type": "text", "text": "v1"}}}}
    assert a.feed(json.dumps(chunk)) == [{"type": "command_output", "text": "v1", "delta": True}]
    a._prompt("/home/user/x 看看")
    assert a.feed(json.dumps(chunk))[0]["type"] == "message"


def test_acp_command_keeps_the_system_prompt_for_the_first_real_message():
    defs = registry.builtin_definitions()
    a = adapters.Acp(defs["gemini"], AdapterOptions(binary="gemini", workdir="/tmp", permission="ask", system_prompt="SYS"))
    a.session_id, a.ready = "x", True
    a._prompt("/about")
    assert "SYS" not in a.outbox[-1].decode()
    a._prompt("hello")
    assert "SYS" in a.outbox[-1].decode()


# -- the hub ------------------------------------------------------------------------------------------------------
def test_ops_include_agent_commands():
    from agent_nexus.agents import hub
    assert "agent_commands" in hub.OPS
