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
//! * Per user the installer is not elevated: `--allow-firewall` / `--remove-firewall`, started through
//!   UAC (`runas`) when the owner clicks 允许 P2P 通过防火墙 in 设置, add or delete the same rule for the
//!   per-user path. Never started silently: only that click asks.
//!
//! Rules are added and deleted by name *and* program: another user's per-user rule (same name, another
//! path) is left alone, and running either twice changes nothing (delete, then add).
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
/// those can be renamed, not overwritten) is renamed to `<to>.old` first.
fn replace(from: &Path, to: &Path) -> Result<(), String> {
    let name = to.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let staged = to.with_file_name(format!("{name}.new"));
    let old = to.with_file_name(format!("{name}.old"));
    let _ = fs::remove_file(&staged);
    fs::copy(from, &staged).map_err(|e| format!("{}: {e}", from.display()))?;
    if fs::rename(&staged, to).is_ok() { return Ok(()); }
    let _ = fs::remove_file(&old);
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

/// `netsh` arguments that add it: inbound, allowed, any protocol (QUIC/UDP and TCP), every profile.
pub fn add_args(program: &str) -> Vec<String> {
    let mut args = rule_args("add", program);
    args.extend(["dir=in", "action=allow", "enable=yes", "profile=any", "edge=deferuser"].map(String::from));
    args.push("description=Agent Nexus 远程终端 / 桌面的 P2P 直连（muxi-p2p-agent）".into());
    args
}

fn netsh(args: &[String]) -> (bool, String) {
    let mut command = std::process::Command::new("netsh");
    command.args(args);
    crate::bootstrap::quiet(&mut command);
    match command.output() {
        Ok(out) => (out.status.success(), format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr)).trim().to_string()),
        Err(error) => (false, error.to_string()),
    }
}

/// The allow rule for `program`, exactly once (whatever was there under that name for it goes first).
pub fn allow(program: &Path) -> Result<(), String> {
    let program = program.display().to_string();
    let _ = netsh(&delete_args(&program));  // none yet: "No rules match", fine
    match netsh(&add_args(&program)) {
        (true, _) => Ok(()),
        (false, out) => Err(format!("netsh add rule：{out}")),
    }
}

/// Delete the rule of `program` (none is fine).
pub fn remove(program: &Path) -> Result<(), String> {
    let path = program.display().to_string();
    let (ok, out) = netsh(&delete_args(&path));
    if ok { return Ok(()); }
    // netsh also exits 1 for "No rules match the specified criteria." (localized): failed only when the
    // rule is still there
    let (named, rules) = netsh(&show_args());
    if named && mentions(&rules, &path) { Err(format!("netsh delete rule：{out}")) } else { Ok(()) }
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

/// `--allow-firewall` / `--remove-firewall` (elevated through UAC by the core for the per-user install;
/// an administrator may also run them by hand): the rule for `<root>\tools\p2p`. The copy itself is the
/// core's (as the owner, not elevated); a missing file still gets its rule. Exit code 0 when done.
pub fn verb(root: &Path, add: bool) -> i32 {
    let program = program(root);
    let result = if add { allow(&program) } else { remove(&program) };
    match result {
        Ok(()) => { println!("{} {RULE_NAME}: {}", if add { "added" } else { "removed" }, program.display()); 0 }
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
        let program = r"C:\Users\李 雷\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe";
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
        // one argument each: Command quotes those with spaces, netsh reads key=value
        assert!(add.iter().all(|a| !a.starts_with('"')));
        assert_eq!(show_args(), ["advfirewall", "firewall", "show", "rule", "name=Agent Nexus P2P", "verbose"]);
        assert!(mentions("Program:  C:\\USERS\\A\\APPDATA\\LOCAL\\AGENTNEXUS\\TOOLS\\P2P\\MUXI-P2P-AGENT.EXE",
                         r"C:\Users\a\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe"));
        assert!(!mentions("No rules match the specified criteria.", program));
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
