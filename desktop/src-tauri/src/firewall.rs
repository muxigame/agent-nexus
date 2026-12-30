//! Windows Firewall and the P2P tunnel agent (docs/design.md section 9.10).
//!
//! `muxi-p2p-agent.exe` listens for hole punching, so Windows Firewall asks about it the first time it
//! runs -- and its rules are per program path. Started from the versioned runtime
//! (`runtime\<tag>\tools\`), every update was a new program and the 防火墙 dialog came back each time
//! (behind other windows, where nobody answered it). So it runs from a path that never changes:
//!
//! * [`stable_dir`] `<root>\tools\p2p\`: the agent and `msquic.dll`, copied from the current runtime
//!   when their content changed (agent_nexus/p2p_firewall.py, at every core start; and by
//!   `--setup-system`). For all users that is `%ProgramData%\AgentNexus\tools\p2p`, inside `tools`,
//!   which only administrators can write (system.rs): the service runs the agent as SYSTEM.
//! * `--setup-system` (elevated) adds the inbound allow rule [`RULE_NAME`] for that program;
//!   `--remove-system` deletes it.
//!   It also deletes the rules older copies left ([`purge_stale`]).
//! * A core its user runs is not elevated: `--allow-firewall` / `--remove-firewall`, started through UAC
//!   (`runas`) when the owner clicks 允许 in 设置 › P2P 防火墙, add or delete the same rule for that
//!   core's path. Never started silently: only that click asks.
//! * The service puts its own rule back before each start of the agent (agent_nexus/p2p_firewall.py `ensure`).
//!
//! Rules are added and deleted by name *and* program: another user's per-user rule (same name, another
//! path) is left alone, and running either twice changes nothing (delete, then add). Allowing also
//! deletes the inbound *block* rules on that exact program (取消 in Windows' own dialog leaves one, and a
//! block wins over any allow: with one path for good, a single 取消 would otherwise block P2P for good);
//! removing deletes every inbound rule on it (ours and the ones Windows' dialog made), so nothing keeps
//! admitting whatever is later put at a path its user can write.
use std::fs;
use std::path::{Path, PathBuf};

/// The inbound rule's name (one per program path).
pub const RULE_NAME: &str = "Agent Nexus P2P";
pub const AGENT_EXE: &str = "muxi-p2p-agent.exe";
/// What runs from [`stable_dir`]: the agent and the QUIC library it loads from its own folder.
pub const FILES: [&str; 2] = [AGENT_EXE, "msquic.dll"];

/// `<root>\tools\p2p`: the agent's stable folder.
pub fn stable_dir(root: &Path) -> PathBuf { root.join("tools").join("p2p") }

/// The program the firewall rule names.
pub fn program(root: &Path) -> PathBuf { stable_dir(root).join(AGENT_EXE) }

/// The `tools` folder of the runtime `runtime\current` names (not one listed as untrusted), else the
/// root's own `tools` (portable layout); None when neither has the agent.
pub fn source_tools(root: &Path) -> Option<PathBuf> {
    let base = root.join("runtime");
    let tag = fs::read_to_string(base.join("current")).ok().map(|t| t.trim().to_string()).filter(|tag| {
        !tag.is_empty() && !tag.contains(['/', '\\']) && !tag.contains("..")
            && !crate::bootstrap::untrusted_entries(&base).iter().any(|name| name == tag || name == "current")
    });
    tag.map(|tag| base.join(tag).join("tools")).into_iter().chain(std::iter::once(root.join("tools")))
        .find(|tools| tools.join(AGENT_EXE).is_file())
}

/// Same size and the same bytes.
fn same_content(a: &Path, b: &Path) -> bool {
    match (fs::metadata(a), fs::metadata(b)) {
        (Ok(x), Ok(y)) if x.len() == y.len() => fs::read(a).ok().zip(fs::read(b).ok()).is_some_and(|(x, y)| x == y),
        _ => false,
    }
}

/// Put `from` at `to` through `<to>.new` and a rename; a `to` in use (a running agent, a loaded DLL:
/// those can be renamed, not overwritten) is renamed to `<to>.old` first -- or `<to>.<pid>.old` while
/// an earlier `.old` is itself still in use.
fn replace(from: &Path, to: &Path) -> Result<(), String> {
    let name = to.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let staged = to.with_file_name(format!("{name}.new"));
    let mut old = to.with_file_name(format!("{name}.old"));
    let _ = fs::remove_file(&staged);
    fs::copy(from, &staged).map_err(|e| format!("{}: {e}", from.display()))?;
    if fs::rename(&staged, to).is_ok() { return Ok(()); }
    if fs::remove_file(&old).is_err() && old.exists() {
        old = to.with_file_name(format!("{name}.{}.old", std::process::id()));
        let _ = fs::remove_file(&old);
    }
    if to.exists() { let _ = fs::rename(to, &old); }
    let result = fs::rename(&staged, to).map_err(|e| format!("{}: {e}", to.display()));
    if result.is_err() { let _ = fs::remove_file(&staged); }
    let _ = fs::remove_file(&old);
    result
}

/// [`FILES`] from `from` into `to` where the content differs (`to` is created); the names copied.
pub fn copy_into(from: &Path, to: &Path) -> Result<Vec<String>, String> {
    fs::create_dir_all(to).map_err(|e| format!("{}: {e}", to.display()))?;
    let mut copied = Vec::new();
    for name in FILES {
        let (source, target) = (from.join(name), to.join(name));
        if !source.is_file() || same_content(&source, &target) { continue; }
        replace(&source, &target)?;
        copied.push(name.to_string());
    }
    Ok(copied)
}

fn rule_args(verb: &str, program: &str) -> Vec<String> {
    ["advfirewall", "firewall", verb, "rule"].iter().map(|s| s.to_string())
        .chain([format!("name={RULE_NAME}"), format!("program={program}")]).collect()
}

/// `netsh` arguments that delete the rule of `program` (and only that program's).
pub fn delete_args(program: &str) -> Vec<String> { rule_args("delete", program) }

/// `netsh` arguments that add it: inbound, allowed, any protocol (QUIC/UDP and TCP), every profile. No
/// edge traversal (`edge=no`): hole punching needs none, and `deferuser` would ask the user again.
pub fn add_args(program: &str) -> Vec<String> {
    let mut args = rule_args("add", program);
    args.extend(["dir=in", "action=allow", "enable=yes", "profile=any", "edge=no"].map(String::from));
    args.push("description=Agent Nexus 远程终端 / 桌面的 P2P 直连（muxi-p2p-agent）".into());
    args
}

/// `program args`, quietly: `Ok((exit 0, output))`, `Err` when it could not be started at all.
fn output(program: &str, args: &[String]) -> Result<(bool, String), String> {
    let mut command = std::process::Command::new(program);
    command.args(args);
    crate::bootstrap::quiet(&mut command);
    let out = command.output().map_err(|error| format!("{program}：{error}"))?;
    Ok((out.status.success(), format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr)).trim().to_string()))
}

fn netsh(args: &[String]) -> Result<(bool, String), String> { output("netsh", args) }

/// The allow rule for `program`, exactly once (whatever was there under that name for it goes first),
/// and no inbound block rule left on it ([`purge`], best effort: the names it deleted).
pub fn allow(program: &Path) -> Result<Vec<String>, String> {
    let path = program.display().to_string();
    netsh(&delete_args(&path))?;  // none yet: "No rules match", fine
    match netsh(&add_args(&path))? {
        (true, _) => {}
        (false, out) => return Err(format!("netsh add rule：{out}")),
    }
    Ok(purge(program, true).unwrap_or_default())
}

/// Delete the rule of `program` (none is fine) and every other inbound rule on it ([`purge`], best
/// effort: the names it deleted). `Err` also when netsh could not be run at all.
pub fn remove(program: &Path) -> Result<Vec<String>, String> {
    let path = program.display().to_string();
    let (ok, out) = netsh(&delete_args(&path))?;
    if !ok {
        // netsh also exits 1 for "No rules match the specified criteria." (localized): failed only when
        // the rule is still there
        let (_, rules) = netsh(&show_args())?;
        if mentions(&rules, &path) { return Err(format!("netsh delete rule：{out}")); }
    }
    Ok(purge(program, false).unwrap_or_default())
}

/// A PowerShell single-quoted literal: `'` and the four quotes PowerShell also reads as one
/// (U+2018..U+201B) doubled, so no path ends the string early.
pub fn ps_literal(text: &str) -> String {
    let mut quoted = String::with_capacity(text.len() + 2);
    quoted.push('\'');
    for c in text.chars() {
        if matches!(c, '\'' | '\u{2018}' | '\u{2019}' | '\u{201A}' | '\u{201B}') { quoted.push(c); }
        quoted.push(c);
    }
    quoted.push('\'');
    quoted
}

/// PowerShell deleting the inbound rules whose program is exactly `program` (any case) -- only the
/// block rules when `block_only` -- each by its own instance (not by name: Windows' rules share the
/// program's file name with those for other paths), printing the names deleted.
pub fn purge_script(program: &str, block_only: bool) -> String {
    format!(concat!(
        "$ErrorActionPreference='SilentlyContinue';[Console]::OutputEncoding=[Text.Encoding]::UTF8;$p={};",
        "Get-NetFirewallApplicationFilter | Where-Object {{ $_.Program -and [string]::Equals($_.Program, $p, [StringComparison]::OrdinalIgnoreCase) }} | ",
        "Get-NetFirewallRule | Where-Object {{ $_.Direction -eq 'Inbound'{} }} | ",
        "ForEach-Object {{ $n=$_.DisplayName; $_ | Remove-NetFirewallRule; $n }}"),
        ps_literal(program), if block_only { " -and $_.Action -eq 'Block'" } else { "" })
}

/// What a PowerShell script printed.
fn powershell(script: &str) -> Result<String, String> {
    let args = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script].map(String::from);
    output("powershell", &args).map(|(_, out)| out)
}

/// Run [`purge_script`] (elevated callers only); the names of the rules deleted.
pub fn purge(program: &Path, block_only: bool) -> Result<Vec<String>, String> {
    let out = powershell(&purge_script(&program.display().to_string(), block_only))?;
    Ok(out.lines().map(str::trim).filter(|line| !line.is_empty()).map(String::from).collect())
}

/// PowerShell deleting the inbound rules that older copies of the agent left behind, printing how many:
/// those of per-user installs and of `root`'s versioned runtimes (each update used to be a new program to
/// Windows, with a pair of rules of its own), and of copies in a temp folder that are gone. Never the current one's,
/// nor those of a muxi-p2p-agent some other product runs. The registry value names are the rules' own ids.
pub fn stale_script(root: &Path) -> String {
    format!(concat!(
        "$ErrorActionPreference='SilentlyContinue';$root={};$keep={};",
        "$k=Get-Item 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\SharedAccess\\Parameters\\FirewallPolicy\\FirewallRules';",
        "$old=@($k.GetValueNames() | Where-Object {{ $v=[string]$k.GetValue($_); ",
        "if ($v -match '\\|Dir=In\\|' -and $v -match '\\|App=([^|]*\\\\muxi-p2p-agent\\.exe)\\|') {{ ",
        "$p=[Environment]::ExpandEnvironmentVariables($Matches[1]); ",
        "-not [string]::Equals($p, $keep, [StringComparison]::OrdinalIgnoreCase) -and (",
        "$p -match '\\\\AppData\\\\Local\\\\AgentNexus\\\\' -or $p.StartsWith($root, [StringComparison]::OrdinalIgnoreCase) -or ",
        "($p -match '\\\\Temp\\\\' -and -not (Test-Path -LiteralPath $p))) }} else {{ $false }} }});",
        "if ($old.Count) {{ Remove-NetFirewallRule -Name $old }};$old.Count"),
        ps_literal(&format!("{}\\", root.display().to_string().trim_end_matches(['\\', '/']))),
        ps_literal(&program(root).display().to_string()))
}

/// Run [`stale_script`] (elevated callers only); how many rules went.
pub fn purge_stale(root: &Path) -> Result<u32, String> {
    let out = powershell(&stale_script(root))?;
    out.trim().parse().map_err(|_| out)
}

/// `netsh` arguments that list the rules named [`RULE_NAME`] with their programs.
pub fn show_args() -> Vec<String> {
    ["advfirewall", "firewall", "show", "rule"].iter().map(|s| s.to_string())
        .chain([format!("name={RULE_NAME}"), "verbose".to_string()]).collect()
}

/// `netsh ... show rule` output names `program` (any case).
pub fn mentions(output: &str, program: &str) -> bool {
    output.to_lowercase().contains(&program.to_lowercase())
}

/// `--allow-firewall` / `--remove-firewall` (elevated through UAC by a core its user runs;
/// an administrator may also run them by hand): the rule for `<root>\tools\p2p`. The copy itself is the
/// core's (as the owner, not elevated); a missing file still gets its rule. Exit code 0 when done.
pub fn verb(root: &Path, add: bool) -> i32 {
    let program = program(root);
    let result = if add { allow(&program) } else { remove(&program) };
    match result {
        Ok(purged) => {
            println!("{} {RULE_NAME}: {}", if add { "added" } else { "removed" }, program.display());
            if !purged.is_empty() { println!("also deleted: {}", purged.join(", ")); }
            0
        }
        Err(error) => { eprintln!("{error}"); 1 }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_stable_path_is_under_the_roots_tools() {
        let root = Path::new("/data/AgentNexus");
        assert_eq!(program(root), root.join("tools").join("p2p").join("muxi-p2p-agent.exe"));
    }

    #[test]
    fn rule_commands_name_the_rule_and_the_program() {
        let program = r"C:\Users\user\李 雷\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe";
        let delete = delete_args(program);
        assert_eq!(delete[..4], ["advfirewall", "firewall", "delete", "rule"]);
        assert!(delete.contains(&"name=Agent Nexus P2P".to_string()));
        assert!(delete.contains(&format!("program={program}")), "only this program's rule goes");
        let add = add_args(program);
        assert_eq!(add[..4], ["advfirewall", "firewall", "add", "rule"]);
        for arg in ["name=Agent Nexus P2P", "dir=in", "action=allow", "enable=yes", "profile=any"] {
            assert!(add.contains(&arg.to_string()), "{arg}");
        }
        assert!(add.contains(&format!("program={program}")));
        assert!(!add.iter().any(|a| a.starts_with("protocol=")), "any protocol: QUIC over UDP and TCP");
        assert!(add.contains(&"edge=no".to_string()) && !add.iter().any(|a| a == "edge=deferuser"), "never asks the user");
        // one argument each: Command quotes those with spaces, netsh reads key=value
        assert!(add.iter().all(|a| !a.starts_with('"')));
        assert_eq!(show_args(), ["advfirewall", "firewall", "show", "rule", "name=Agent Nexus P2P", "verbose"]);
        assert!(mentions("Program:  C:\\USERS\\USER\\APPDATA\\LOCAL\\AGENTNEXUS\\TOOLS\\P2P\\MUXI-P2P-AGENT.EXE",
                         r"C:\Users\user\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe"));
        assert!(!mentions("No rules match the specified criteria.", program));
    }

    #[test]
    fn powershell_literals_double_every_single_quote() {
        assert_eq!(ps_literal(r"C:\Users\user\O'Neil\x"), r"'C:\Users\user\O''Neil\x'");
        assert_eq!(ps_literal("a\u{2019}b\u{2018}c\u{201A}d\u{201B}e"), "'a\u{2019}\u{2019}b\u{2018}\u{2018}c\u{201A}\u{201A}d\u{201B}\u{201B}e'");
        let program = r"C:\Users\user\李’s\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe";
        let block = purge_script(program, true);
        assert!(block.contains(&format!("$p={};", ps_literal(program))));
        assert!(block.contains("$_.Direction -eq 'Inbound' -and $_.Action -eq 'Block'"), "allowing deletes only block rules");
        assert!(block.contains("Remove-NetFirewallRule"), "{block}");
        assert!(!block.contains("-DisplayName"), "never by name: Windows' rules for other paths share it");
        let all = purge_script(program, false);
        assert!(all.contains("$_.Direction -eq 'Inbound' }") && !all.contains("'Block'"), "removing deletes every inbound rule on it");
    }

    #[test]
    fn the_rules_of_older_copies_are_found_by_path() {
        let script = stale_script(Path::new(r"C:\ProgramData\AgentNexus"));
        assert!(script.contains(r"$root='C:\ProgramData\AgentNexus\';"), "{script}");
        assert!(script.contains(r"-match '\|App=([^|]*\\muxi-p2p-agent\.exe)\|'"), "{script}");
        assert!(script.contains(r"-match '\\AppData\\Local\\AgentNexus\\'"), "{script}");
        assert!(script.contains("-not [string]::Equals($p, $keep") && script.contains("Remove-NetFirewallRule -Name $old"));
        assert!(!script.contains("{{") && !script.contains("}}"));
    }

    #[test]
    fn an_old_copy_still_in_use_is_put_aside_under_another_name() {
        let base = std::env::temp_dir().join(format!("anx-fw-aside-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(base.join("muxi-p2p-agent.exe.old/held")).unwrap();  // cannot be deleted: "in use"
        fs::write(base.join("source"), b"v2").unwrap();
        fs::create_dir_all(base.join("muxi-p2p-agent.exe")).unwrap();  // the target itself cannot be replaced in place
        fs::write(base.join("muxi-p2p-agent.exe/running"), b"v1").unwrap();
        replace(&base.join("source"), &base.join(AGENT_EXE)).unwrap();
        assert_eq!(fs::read(base.join(AGENT_EXE)).unwrap(), b"v2");
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn copies_only_what_changed_and_replaces_through_a_staged_file() {
        let base = std::env::temp_dir().join(format!("anx-fw-copy-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let (from, to) = (base.join("runtime/0.8.41-a/tools"), base.join("tools/p2p"));
        fs::create_dir_all(&from).unwrap();
        fs::write(from.join(AGENT_EXE), b"agent v1").unwrap();
        fs::write(from.join("msquic.dll"), b"quic").unwrap();
        fs::write(from.join("uv.exe"), b"not ours").unwrap();
        assert_eq!(copy_into(&from, &to).unwrap(), vec![AGENT_EXE.to_string(), "msquic.dll".to_string()]);
        assert!(!to.join("uv.exe").exists(), "only the agent and its library");
        assert!(copy_into(&from, &to).unwrap().is_empty(), "unchanged: nothing copied");
        fs::write(from.join(AGENT_EXE), b"agent v2").unwrap();
        assert_eq!(copy_into(&from, &to).unwrap(), vec![AGENT_EXE.to_string()]);
        assert_eq!(fs::read(to.join(AGENT_EXE)).unwrap(), b"agent v2");
        let left: Vec<String> = fs::read_dir(&to).unwrap().flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect();
        assert_eq!(left.len(), 2, "no .new / .old left behind: {left:?}");
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn the_source_is_the_current_trusted_runtime() {
        let root = std::env::temp_dir().join(format!("anx-fw-source-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        assert_eq!(source_tools(&root), None);
        fs::create_dir_all(root.join("runtime/0.8.41-a/tools")).unwrap();
        fs::write(root.join("runtime/0.8.41-a/tools").join(AGENT_EXE), b"x").unwrap();
        fs::write(root.join("runtime/current"), "0.8.41-a\n").unwrap();
        assert_eq!(source_tools(&root), Some(root.join("runtime/0.8.41-a/tools")));
        fs::write(root.join("runtime/current"), "../elsewhere").unwrap();
        assert_eq!(source_tools(&root), None, "a pointer out of the runtime folder is ignored");
        fs::create_dir_all(root.join("tools")).unwrap();
        fs::write(root.join("tools").join(AGENT_EXE), b"x").unwrap();
        assert_eq!(source_tools(&root), Some(root.join("tools")), "portable layout");
        let _ = fs::remove_dir_all(&root);
    }
}
