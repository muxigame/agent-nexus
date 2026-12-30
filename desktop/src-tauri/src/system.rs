//! System mode (what the installer sets up): the core is the Windows service `AgentNexus` (LocalSystem),
//! its root is `%ProgramData%\AgentNexus`, and this window is a per-user viewer of it -- the same
//! split as the Ubuntu package (packaging/ubuntu/ubuntu_launcher.py, agent-nexus.service).
//!
//! * `--setup-system` (the installer, elevated, after an install or update): move a
//!   per-user root here once, unpack the runtime, register and (re)start the service.
//!   It also puts the P2P tunnel agent at its stable path and allows it through Windows Firewall
//!   ([`setup_p2p`], firewall.rs).
//! * `--remove-system` (the uninstaller): stop and delete the service (and that firewall rule); the data stays.
//! * `--service`: what the service control manager runs (service.rs).
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::bootstrap::{has_config, http, ping, quiet, CONFIG_NAMES, IDENTIFIER};

pub const SERVICE: &str = "AgentNexus";
const MARKER: &str = ".system";
/// `<root>/runtime.untrusted-<pid>`: where the untrusted content of `runtime` (`tools`) is moved to be deleted.
const ASIDE: &str = ".untrusted-";
/// `--setup-system`'s own record under the system root: the installer runs it silently (`/S`, or as
/// SYSTEM from the update task), where nobody sees its output.
const SETUP_LOG: &str = r".anx\logs\setup-system.log";
/// What moves from a per-user root (the runtime itself is unpacked fresh).
const MIGRATED: [&str; 6] = ["agent-nexus.json", "mcp-manager.json", "secrets", "plugins", "plugin-data", ".anx"];

/// `%ProgramData%\AgentNexus`.
pub fn system_root() -> PathBuf {
    let base = env::var_os("ProgramData").map(PathBuf::from).unwrap_or_else(|| PathBuf::from(r"C:\ProgramData"));
    base.join("AgentNexus")
}

/// The service is registered (`HKLM\SYSTEM\CurrentControlSet\Services\AgentNexus`).
pub fn service_installed() -> bool {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey(format!(r"SYSTEM\CurrentControlSet\Services\{SERVICE}")).is_ok()
    }
    #[cfg(not(target_os = "windows"))]
    { false }
}

/// Installed for all users and set up: this window only views the service's core.
pub fn system_mode() -> bool {
    system_root().join(MARKER).is_file() && service_installed()
}

fn run(program: &str, args: &[&str]) -> (bool, String) {
    let mut command = Command::new(program);
    command.args(args);
    quiet(&mut command);
    match command.output() {
        Ok(out) => (out.status.success(), format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr))),
        Err(error) => (false, error.to_string()),
    }
}

/// Setup-log lines not yet written (`.0`: the log is trusted and appended to directly).
static SETUP_LINES: std::sync::Mutex<(bool, Vec<String>)> = std::sync::Mutex::new((false, Vec::new()));

/// Progress for the installer's details list (stdout) and, with a timestamp, the setup log. Held in
/// memory until [`trust_setup_log`]: the log lives under ProgramData, where any standard user may
/// pre-create `AgentNexus\.anx\logs` (as a junction to a privileged folder, or with a planted file)
/// before `.anx` is locked down -- setup runs elevated and must not write through that.
fn say(line: &str) {
    println!("{line}");
    let stamped = format!("{} {line}", crate::bootstrap::utc_stamp());
    let mut lines = SETUP_LINES.lock().unwrap_or_else(|e| e.into_inner());
    if lines.0 { append_setup_log(&[stamped]); } else if lines.1.len() < 2_000 { lines.1.push(stamped); }
}

/// `.anx` is owner-only now (protected in this run, or by an earlier one: `protected_before()`):
/// write what [`say`] held back and append from now on -- unless something on the way to the log is a
/// reparse point (a junction or symlink planted before the lock-down), then it stays stdout only.
fn trust_setup_log(root: &Path) {
    let log = root.join(SETUP_LOG);
    let mut lines = SETUP_LINES.lock().unwrap_or_else(|e| e.into_inner());
    if lines.0 { return; }
    if let Some(parent) = log.parent() { let _ = fs::create_dir_all(parent); }
    let logs = log.parent().unwrap_or(root);
    if [root, &root.join(".anx"), logs].iter().any(|p| reparse_point(p)) {
        println!("not writing {}: a reparse point is on its path", log.display());
        lines.1.clear();
        return;
    }
    lines.0 = true;
    let held = std::mem::take(&mut lines.1);
    append_setup_log(&held);
}

fn append_setup_log(lines: &[String]) {
    let log = system_root().join(SETUP_LOG);
    let old = log.with_extension("log.1");
    if reparse_point(&log) || reparse_point(&old) { return; }
    // Kept short: one install or update adds a few dozen lines; past 1 MB the older half goes.
    if fs::metadata(&log).map(|m| m.len() > 1 << 20).unwrap_or(false) { let _ = fs::rename(&log, &old); }
    if let Ok(mut file) = fs::OpenOptions::new().create(true).append(true).open(&log) {
        use std::io::Write;
        for line in lines { let _ = writeln!(file, "{line}"); }
    }
}

/// A junction, symlink or other reparse point (not followed: `symlink_metadata`). Missing: false.
fn reparse_point(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else { return false; };
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 { return true; }
    }
    meta.file_type().is_symlink()
}

/// The configured root of every user on this machine who has one.
fn user_roots() -> Vec<PathBuf> {
    let users = env::var_os("SystemDrive").map(|d| PathBuf::from(format!("{}\\Users", d.to_string_lossy())))
        .unwrap_or_else(|| PathBuf::from(r"C:\Users"));
    let Ok(entries) = fs::read_dir(users) else { return Vec::new(); };
    entries.flatten().filter_map(|user| root_in_use(&user.path().join("AppData").join("Local"))).collect()
}

/// The root a user's core runs from: the one their window recorded (`--root`: the first installations kept their
/// data anywhere), else `AgentNexus` in `local`, which such a user may have left there long ago. A record of the
/// service's root is this window's own; one on another computer is not followed (this may run as SYSTEM).
fn root_in_use(local: &Path) -> Option<PathBuf> {
    let recorded = fs::read_to_string(local.join(IDENTIFIER).join("active-root")).ok().map(|text| text.trim().to_string())
        .filter(|text| !text.starts_with(r"\\") && Path::new(text).is_absolute()).map(PathBuf::from)
        .filter(|root| *root != system_root());
    recorded.into_iter().chain([local.join("AgentNexus")]).find(|root| has_config(root))
}

/// Whether the core of `root` has a gateway's token (the file its configuration names).
fn joined(root: &Path) -> bool {
    let named = crate::bootstrap::config(root).ok()
        .and_then(|config| config.pointer("/cloud/token_secret").and_then(Value::as_str).map(str::to_string));
    root.join("secrets").join(named.as_deref().unwrap_or("cloud/device-token")).is_file()
}

/// When a core last ran from `root`: its newest log (the one `--setup-system` itself writes aside) or configuration.
fn last_used(root: &Path) -> std::time::SystemTime {
    let logs = fs::read_dir(root.join(r".anx").join("logs")).into_iter().flatten().flatten()
        .filter(|entry| !SETUP_LOG.ends_with(&*entry.file_name().to_string_lossy())).map(|entry| entry.path());
    CONFIG_NAMES.iter().map(|name| root.join(name)).chain(logs)
        .filter_map(|path| fs::metadata(path).and_then(|m| m.modified()).ok()).max().unwrap_or(std::time::UNIX_EPOCH)
}

/// The root to move: one that joined a gateway, else the one used last.
fn pick(roots: &[PathBuf]) -> Option<PathBuf> {
    let mut ranked = roots.to_vec();
    ranked.sort_by_key(|root| (joined(root), last_used(root)));
    ranked.pop()
}

/// Whether what a removed system installation left in `root` is out of date: the core `user` has run since is the
/// one the gateway knows. (The marker goes with the uninstall; an installed service's data always stays.)
fn superseded(root: &Path, user: &Path) -> bool {
    !root.join(MARKER).exists() && joined(user) && last_used(user) > last_used(root)
}

/// Move the data a removed system installation left out of the way (kept in `<root>\replaced-<seconds>`).
fn set_aside(root: &Path) -> Result<(), String> {
    let seconds = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    let aside = root.join(format!("replaced-{seconds}"));
    fs::create_dir_all(&aside).map_err(|e| format!("{}: {e}", aside.display()))?;
    protect(&aside);  // it takes the secrets
    for name in MIGRATED {
        if root.join(name).exists() { fs::rename(root.join(name), aside.join(name)).map_err(|e| format!("{name}: {e}"))?; }
    }
    say(&format!("the data of an earlier system installation is in {}", aside.display()));
    Ok(())
}

/// The installer a per-user installation kept to become this one (nsis/hooks.nsh). It starts this window last, so
/// it may still be running.
pub fn drop_setup_copy() {
    let Some(copy) = env::var_os("LOCALAPPDATA").map(|dir| PathBuf::from(dir).join(r"AgentNexus\system-setup.exe")) else { return; };
    if !copy.is_file() { return; }
    thread::spawn(move || for _ in 0..60 {
        if fs::remove_file(&copy).is_ok() { return; }
        thread::sleep(Duration::from_secs(2));
    });
}

/// Ask a per-user manager to stop (it would hold the port the service needs).
fn stop_user_manager(root: &Path) {
    let Ok(url) = crate::bootstrap::configured_url(root) else { return; };
    if let Some(info) = ping(&url) {
        let same = info.get("root").and_then(Value::as_str)
            .map(|r| Path::new(r).canonicalize().ok() == root.canonicalize().ok()).unwrap_or(false);
        if same {
            say(&format!("stopping the per-user manager of {}", root.display()));
            let _ = http(&url, "POST", "/api/manager/shutdown");
            let deadline = Instant::now() + Duration::from_secs(25);
            while Instant::now() < deadline && ping(&url).is_some() { thread::sleep(Duration::from_millis(500)); }
        }
    }
}

fn copy_tree(from: &Path, to: &Path, skip_logs: bool) -> std::io::Result<()> {
    if from.is_file() {
        if let Some(parent) = to.parent() { fs::create_dir_all(parent)?; }
        fs::copy(from, to)?;
        return Ok(());
    }
    fs::create_dir_all(to)?;
    for entry in fs::read_dir(from)?.flatten() {
        let name = entry.file_name();
        if skip_logs && name == "logs" { continue; }
        copy_tree(&entry.path(), &to.join(&name), false)?;
    }
    Ok(())
}

fn migrate(from: &Path, to: &Path) -> Result<(), String> {
    for name in MIGRATED {
        let source = from.join(name);
        if source.exists() {
            copy_tree(&source, &to.join(name), name == ".anx").map_err(|e| format!("{name}: {e}"))?;
        }
    }
    fs::write(to.join("migrated-from"), from.display().to_string()).map_err(|e| e.to_string())?;
    say(&format!("moved {} to {}", from.display(), to.display()));
    Ok(())
}

/// Owner-only, as mcpkit's protect(): SYSTEM and Administrators (the core runs as SYSTEM).
///
/// Only the folder gets its own list; everything in it is reset to inherit from it. (`/grant`
/// with `/T` would apply the folder's (OI)(CI) entries to each file, where they mean nothing, and
/// leave files that nobody -- SYSTEM included -- can open.)
fn protect(path: &Path) {
    if path.is_dir() { lock_down(path, &["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]); }
}

/// The folder (and everything below it) owned by Administrators, with exactly `grants` (inherited by
/// every child). Ownership first: an owner keeps an implicit WRITE_DAC, so a folder or file a standard
/// user created (squatted before the install, planted while it ran) could otherwise be opened again by
/// them. `/reset` before `/inheritance:r` drops explicit ACEs such an owner may have added.
fn lock_down(path: &Path, grants: &[&str]) {
    let target = path.display().to_string();
    let (ok, out) = run("takeown", &["/F", &target, "/R", "/A", "/D", "Y"]);
    if !ok { say(&format!("takeown {target}: {out}")); }
    let (ok, out) = run("icacls", &[&target, "/setowner", "*S-1-5-32-544", "/T", "/C", "/Q"]);
    if !ok { say(&format!("icacls {target} /setowner: {out}")); }
    let (ok, out) = run("icacls", &[&target, "/reset", "/Q"]);
    if !ok { say(&format!("icacls {target} /reset: {out}")); }
    let mut args = vec![target.as_str(), "/inheritance:r", "/grant:r"];
    args.extend_from_slice(grants);
    args.push("/Q");
    let (ok, out) = run("icacls", &args);
    if !ok { say(&format!("icacls {target}: {out}")); }
    let children = format!("{target}\\*");
    let (ok, out) = run("icacls", &[&children, "/reset", "/T", "/C", "/Q"]);
    if !ok { say(&format!("icacls {children} /reset: {out}")); }
}

/// Readable, not writable, by standard users: the runtime the service (LocalSystem) runs. ProgramData's
/// inherited ACL lets every user create files below it, so a planted `.pth`, `sitecustomize.py` or DLL in
/// the venv would run as SYSTEM (and as any administrator who runs `anx`).
fn protect_read_only(path: &Path) {
    if path.is_dir() { lock_down(path, &READ_ONLY_GRANTS); }
}

const READ_ONLY_GRANTS: [&str; 3] = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-32-545:(OI)(CI)RX"];

/// [`protect_read_only`] for the folder itself only: owner and the inheritable read-only grants, without
/// walking the tree. Once `runtime` / `tools` were locked down (the HKLM mark), everything created below
/// them later -- a new runtime extracted by the installer -- inherits the grants on creation, so the
/// recursive `takeown /R` + `icacls /T` over every runtime kept (tens of thousands of files) is not needed
/// again: it made each update take ~8 minutes more with the service down (seen live, 0.8.40).
fn protect_read_only_top(path: &Path) {
    if !path.is_dir() { return; }
    let target = path.display().to_string();
    let (ok, out) = run("icacls", &[&target, "/setowner", "*S-1-5-32-544", "/C", "/Q"]);
    if !ok { say(&format!("icacls {target} /setowner: {out}")); }
    let mut args = vec![target.as_str(), "/inheritance:r", "/grant:r"];
    args.extend_from_slice(&READ_ONLY_GRANTS);
    args.push("/Q");
    let (ok, out) = run("icacls", &args);
    if !ok { say(&format!("icacls {target}: {out}")); }
}

/// Recursive lock-down only the first time (no mark yet: whatever is below may have been written by
/// anyone); afterwards the folder itself is checked and new content inherits.
fn protect_runtime_dir(path: &Path, fresh: bool) {
    if fresh { protect_read_only(path) } else { protect_read_only_top(path) }
}

/// `HKLM\Software\AgentNexus` value: `runtime` and `tools` have been locked down (and emptied) once.
/// In HKLM, which only administrators can write: a marker file under the data root could be planted.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
const PROTECTED_KEY: &str = r"Software\AgentNexus";  // the key cli_path.rs also uses
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
const PROTECTED_VALUE: &str = "RuntimeProtected";

fn protected_before() -> bool {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey(PROTECTED_KEY)
            .and_then(|key| key.get_value::<u32, _>(PROTECTED_VALUE)).map(|v| v == 1).unwrap_or(false)
    }
    #[cfg(not(target_os = "windows"))]
    { false }
}

/// `HKLM\Software\AgentNexus` value: `<root>\tools\p2p` was made afresh by `--setup-system`, inside the
/// locked-down `tools` (agent_nexus/p2p_firewall.py starts the agent from there as SYSTEM only then).
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
const P2P_VALUE: &str = "P2PProtected";

fn set_p2p_protected(on: bool) {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        let machine = RegKey::predef(HKEY_LOCAL_MACHINE);
        if on {
            if let Ok((key, _)) = machine.create_subkey(PROTECTED_KEY) { let _ = key.set_value(P2P_VALUE, &1u32); }
        } else if let Ok(key) = machine.open_subkey_with_flags(PROTECTED_KEY, winreg::enums::KEY_SET_VALUE) {
            let _ = key.delete_value(P2P_VALUE);
        }
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = on; }
}

fn set_protected(on: bool) {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        let machine = RegKey::predef(HKEY_LOCAL_MACHINE);
        if on {
            if let Ok((key, _)) = machine.create_subkey(PROTECTED_KEY) { let _ = key.set_value(PROTECTED_VALUE, &1u32); }
        } else if let Ok(key) = machine.open_subkey_with_flags(PROTECTED_KEY, winreg::enums::KEY_SET_VALUE) {
            let _ = key.delete_value(PROTECTED_VALUE);
        }
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = on; }
}

/// `HKLM\Software\AgentNexus` value listing the untrusted entries of `<system root>\<name>` (REG_MULTI_SZ):
/// next to the mark, where only administrators can write -- a list file in the folder itself could be
/// one a standard user opened before the lock-down and rewrites through that handle.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn untrusted_value(dir: &Path) -> Option<String> {
    let name = dir.file_name()?.to_string_lossy().to_ascii_lowercase();
    let parent = dir.parent()?.display().to_string().trim_end_matches(['\\', '/']).to_ascii_lowercase();
    let system = system_root().display().to_string().trim_end_matches(['\\', '/']).to_ascii_lowercase();
    (parent == system && (name == "runtime" || name == "tools")).then(|| format!("Untrusted_{name}"))
}

/// The untrusted entries of a system-root `runtime` / `tools` folder ([`untrusted_value`]); None for any
/// other folder (and off Windows): bootstrap.rs then reads its `.untrusted` file.
pub(crate) fn machine_untrusted(dir: &Path) -> Option<Vec<String>> {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        let value = untrusted_value(dir)?;
        Some(RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey(PROTECTED_KEY)
            .and_then(|key| key.get_value::<Vec<String>, _>(&value)).unwrap_or_default())
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = dir; None }
}

/// Replace that list (the value removed when `names` is empty); None as in [`machine_untrusted`].
pub(crate) fn set_machine_untrusted(dir: &Path, names: &[String]) -> Option<std::io::Result<()>> {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::HKEY_LOCAL_MACHINE, RegKey};
        let value = untrusted_value(dir)?;
        let machine = RegKey::predef(HKEY_LOCAL_MACHINE);
        Some(if names.is_empty() {
            match machine.open_subkey_with_flags(PROTECTED_KEY, winreg::enums::KEY_SET_VALUE).and_then(|key| key.delete_value(&value)) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
                _ => Ok(()),
            }
        } else {
            machine.create_subkey(PROTECTED_KEY).and_then(|(key, _)| key.set_value(&value, &names.to_vec()))
        })
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = (dir, names); None }
}

/// A new, empty folder `<root>/<name>.untrusted-<pid>[-n]` to move untrusted entries into (created
/// here, never one that already exists: a standard user could have prepared that path).
fn new_aside(root: &Path, name: &str) -> Result<PathBuf, String> {
    let base = format!("{name}{ASIDE}{}", std::process::id());
    for n in 0..20 {
        let aside = root.join(if n == 0 { base.clone() } else { format!("{base}-{n}") });
        if fs::create_dir(&aside).is_ok() { return Ok(aside); }
    }
    Err(format!("无法在 {} 里创建临时目录", root.display()))
}

/// Move each child of `dir` (`names`, or all of them when None) into `aside` with `free`; the names
/// still in `dir` afterwards -- in use -- come back, sorted. Only moved, never deleted in place: a
/// half-deleted runtime a process still runs from helps nobody, and the entry is untrusted either way.
fn move_children(dir: &Path, names: Option<&[String]>, aside: &Path, free: &dyn Fn(&Path, &Path) -> bool) -> Vec<String> {
    let names: Vec<String> = match names {
        Some(names) => names.to_vec(),
        None => fs::read_dir(dir).map(|entries| entries.flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect())
            .unwrap_or_default(),
    };
    let mut stuck: Vec<String> = names.into_iter()
        .filter(|name| fs::symlink_metadata(dir.join(name)).is_ok() && !free(&dir.join(name), &aside.join(name)))
        .collect();
    stuck.sort();
    stuck.dedup();
    stuck
}

fn rename_into(from: &Path, to: &Path) -> bool { fs::rename(from, to).is_ok() }

/// Left-over `<name>.untrusted-*` folders of earlier setups (whatever could not be deleted then).
/// Reparse points are skipped: those were not made by us.
fn sweep_asides(root: &Path, name: &str) {
    let prefix = format!("{name}{ASIDE}");
    let Ok(entries) = fs::read_dir(root) else { return; };
    for entry in entries.flatten() {
        if entry.file_name().to_string_lossy().starts_with(&prefix) && !reparse_point(&entry.path()) {
            let _ = fs::remove_dir_all(entry.path());
        }
    }
}

/// `pid name` of the processes running from (or with a command line naming) `dir`: what holds it.
fn users_of(dir: &Path) -> String {
    #[cfg(target_os = "windows")]
    {
        let base = crate::firewall::ps_literal(&format!("{}\\", dir.display().to_string().trim_end_matches('\\')));
        let script = format!(concat!(
            "$ErrorActionPreference='SilentlyContinue';$d={base};",
            "Get-CimInstance Win32_Process | Where-Object {{ ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($d, [StringComparison]::OrdinalIgnoreCase)) -or ",
            "($_.CommandLine -and $_.CommandLine.IndexOf($d, [StringComparison]::OrdinalIgnoreCase) -ge 0) }} | ",
            "ForEach-Object {{ \"$($_.ProcessId) $($_.Name)\" }}"), base = base);
        let (_, out) = run("powershell", &["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", &script]);
        out.lines().map(str::trim).filter(|line| !line.is_empty()).collect::<Vec<_>>().join("、")
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = dir; String::new() }
}

/// `a（被 123 python.exe 占用）、b`: the stuck entries of `dir` for the log and the error.
fn describe_stuck(dir: &Path, stuck: &[String]) -> String {
    stuck.iter().map(|name| match users_of(&dir.join(name)) {
        users if users.is_empty() => name.clone(),
        users => format!("{name}（被 {users} 占用）"),
    }).collect::<Vec<_>>().join("、")
}

/// PowerShell that ends the session helpers (started by the core in each user's session) running from
/// `<root>\runtime\`, printing their pids: the frozen `core\anx.exe session-helper`, and
/// `python -m agent_nexus.session_helper` of a runtime from before the frozen layout (still running from the
/// old runtime when an update installs). Ours alone: the executable must be in the runtime and the command line
/// must name the helper, so nothing a user runs from the runtime (`anx exec`, a plugin) is touched. The new
/// core starts helpers again.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn session_helper_script(root: &Path) -> String {
    let base = crate::firewall::ps_literal(&format!("{}\\runtime\\", root.display().to_string().trim_end_matches(['\\', '/'])));
    format!(concat!(
        "$ErrorActionPreference='SilentlyContinue';$d={base};",
        "Get-CimInstance Win32_Process | Where-Object {{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith($d, [StringComparison]::OrdinalIgnoreCase) -and ",
        "$_.CommandLine -and ($_.CommandLine.IndexOf('agent_nexus.session_helper', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or ",
        "$_.CommandLine -match '\\\\core\\\\anx\\.exe\\x22?\\s+session-helper(\\s|$)') }} | ",
        "ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force; \"$($_.ProcessId)\" }}"), base = base)
}

/// PowerShell that ends the tunnel agents running from `<root>\tools\p2p\` (left by the stopped core),
/// printing their pids: they would hold the folder [`setup_p2p`] replaces.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn p2p_agents_script(root: &Path) -> String {
    let base = crate::firewall::ps_literal(&format!("{}\\tools\\p2p\\", root.display().to_string().trim_end_matches(['\\', '/'])));
    format!(concat!(
        "$ErrorActionPreference='SilentlyContinue';$d={base};",
        "Get-CimInstance Win32_Process | Where-Object {{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith($d, [StringComparison]::OrdinalIgnoreCase) }} | ",
        "ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force; \"$($_.ProcessId)\" }}"), base = base)
}

/// The P2P tunnel agent at a path that survives updates (firewall.rs), allowed through Windows Firewall.
/// `<root>\tools\p2p` is made afresh each time, inside `tools` (Administrators only, see
/// [`secure_runtime_dirs`]: only called once that is done), so nothing a standard user could have put or
/// kept open there is ever started as SYSTEM: the old folder is moved aside whole (its agents ended
/// first), a new one created and filled from the current runtime. Only then is [`P2P_VALUE`] set; until
/// it is, the core starts the agent from the runtime as before. The rule is added either way.
fn setup_p2p(root: &Path) {
    set_p2p_protected(false);
    let program = crate::firewall::program(root);
    match crate::firewall::allow(&program) {
        Ok(purged) => {
            say(&format!("firewall: inbound rule \"{}\" allows {}", crate::firewall::RULE_NAME, program.display()));
            if !purged.is_empty() { say(&format!("firewall: deleted the block rules on it: {}", purged.join(", "))); }
        }
        Err(error) => say(&format!("firewall: {error}")),
    }
    match fresh_p2p_dir(root) {
        Ok(copied) => {
            set_p2p_protected(true);
            say(&format!("p2p agent at {} ({})", program.display(), if copied.is_empty() { "not in this runtime".into() } else { copied.join(", ") }));
        }
        Err(error) => say(&format!("p2p agent stays in the runtime folder: {error}")),
    }
}

fn fresh_p2p_dir(root: &Path) -> Result<Vec<String>, String> {
    let tools = root.join("tools");
    let dir = crate::firewall::stable_dir(root);
    if crate::bootstrap::untrusted_entries(&tools).iter().any(|name| name.eq_ignore_ascii_case("p2p")) {
        return Err(format!("{} 仍被标为不可信", dir.display()));
    }
    if reparse_point(&tools) { return Err(format!("{} 是重解析点", tools.display())); }
    #[cfg(target_os = "windows")]
    {
        let (_, out) = run("powershell", &["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", &p2p_agents_script(root)]);
        let pids: Vec<&str> = out.lines().map(str::trim).filter(|line| !line.is_empty()).collect();
        if !pids.is_empty() { say(&format!("ended the p2p agents {}", pids.join(", "))); }
    }
    sweep_asides(&tools, "p2p");
    if fs::symlink_metadata(&dir).is_ok() {
        let aside = new_aside(&tools, "p2p")?;
        let _ = fs::remove_dir(&aside);  // a name made for it: a rename never replaces
        if !rename_into(&dir, &aside) { return Err(format!("{} 正被占用：{}", dir.display(), users_of(&dir))); }
        let _ = fs::remove_dir_all(&aside);
    }
    fs::create_dir(&dir).map_err(|e| format!("无法创建 {}：{e}", dir.display()))?;
    match crate::firewall::source_tools(root) {
        Some(source) => crate::firewall::copy_into(&source, &dir),
        None => Ok(Vec::new()),
    }
}

/// The stopped service's session helpers would keep the old runtime in use (the takeover below could
/// not move it, the prune not remove it).
fn stop_session_helpers(root: &Path) {
    #[cfg(target_os = "windows")]
    {
        let (_, out) = run("powershell", &["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", &session_helper_script(root)]);
        let pids: Vec<&str> = out.lines().map(str::trim).filter(|line| !line.is_empty()).collect();
        if !pids.is_empty() { say(&format!("ended the session helpers {}", pids.join(", "))); }
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = root; }
}

/// The pointers `runtime/current` and `runtime/previous`: what they say is used (anx on PATH, the next
/// `previous`), so one still held open by someone else -- who may rewrite it through that handle after
/// the lock-down, which does not revoke open handles -- fails the takeover (listed all the same).
const POINTERS: [&str; 2] = ["current", "previous"];

/// The children of `dir`, sorted (none when it cannot be read).
fn children(dir: &Path) -> Vec<String> {
    let mut names: Vec<String> = fs::read_dir(dir)
        .map(|entries| entries.flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect()).unwrap_or_default();
    names.sort();
    names
}

/// The first takeover of `<root>/<name>` (`fresh`) or, later, the retry of its listed entries, with
/// `free` moving an entry away. Never fails because something is in use: every untrusted entry that
/// stays is listed (`untrusted_entries`) before this returns. Err `(why, listed)`: the takeover is not
/// done (the mark must not be set); `listed` false when something untrusted may be left unlisted --
/// nothing in the folder may then be used (the runtime is not prepared from it).
fn take_over(root: &Path, name: &str, fresh: bool, free: &dyn Fn(&Path, &Path) -> bool) -> Result<(), (String, bool)> {
    use crate::bootstrap::{untrusted_entries, write_untrusted};
    let dir = root.join(name);
    sweep_asides(root, name);
    let mut problem = None;
    if fresh {
        let mut stuck = Vec::new();
        if fs::symlink_metadata(&dir).is_ok() {
            // The folder at once (into a name made for it: a rename never replaces), else child by child.
            let whole = new_aside(root, name).ok().filter(|whole| fs::remove_dir(whole).is_ok());
            if whole.as_ref().is_some_and(|whole| free(&dir, whole)) {
                let _ = fs::remove_dir_all(whole.unwrap());
            } else {
                stuck = match new_aside(root, name) {
                    Ok(aside) => { let stuck = move_children(&dir, None, &aside, free); let _ = fs::remove_dir_all(&aside); stuck }
                    // No folder to move them into (a user may have squatted every name): all of them stay, listed.
                    Err(error) => { say(&format!("{error}：{} 里的内容全部标为不可信", dir.display())); children(&dir) }
                };
            }
        }
        // Replaces a list of an earlier, unfinished takeover (removed when nothing is stuck).
        let what = describe_stuck(&dir, &stuck);
        if let Err(e) = write_untrusted(&dir, &stuck) {
            if !stuck.is_empty() {
                return Err((format!("无法记录 {} 里正在使用的 {what}（请关闭正在使用它们的程序后重试）：{e}", dir.display()), false));
            }
        }
        let pointers: Vec<&str> = stuck.iter().map(String::as_str).filter(|n| POINTERS.contains(n)).collect();
        if !pointers.is_empty() {
            problem = Some(format!("{} 里的 {} 正被占用，无法收回（请关闭正在使用它的程序后重新安装）；正在使用的：{what}",
                                   dir.display(), pointers.join("、")));
        } else if !stuck.is_empty() {
            say(&format!("{} 里这些正在使用，无法移走：{what}。已收回其权限并标为不可信，不会再使用，空闲后清理", dir.display()));
        }
    } else {
        // Untrusted entries of the first takeover that were still in use then.
        let listed = untrusted_entries(&dir);
        if !listed.is_empty() {
            match new_aside(root, name) {
                Ok(aside) => {
                    let stuck = move_children(&dir, Some(&listed), &aside, free);
                    let _ = fs::remove_dir_all(&aside);
                    if stuck != listed {
                        if let Err(e) = write_untrusted(&dir, &stuck) { say(&format!("{} 的不可信列表：{e}", dir.display())); }
                    }
                    if !stuck.is_empty() { say(&format!("{} 里不可信的旧内容仍在使用：{}", dir.display(), describe_stuck(&dir, &stuck))); }
                }
                // The list stays as it is: they are still never used, the next setup tries again.
                Err(error) => say(&format!("{error}：{} 里不可信的旧内容留到下次清理", dir.display())),
            }
        }
    }
    if let Err(e) = fs::create_dir_all(&dir) { return Err((format!("无法创建 {}：{e}", dir.display()), true)); }
    problem.map_or(Ok(()), |why| Err((why, true)))
}

/// Before anything is extracted into them: `runtime` and `tools` (prepended to PATH as a fallback) exist,
/// owned by Administrators, readable but not writable by standard users. The first time (a fresh install,
/// an upgrade from a version without this, or the data root re-created after an uninstall) whatever is
/// already in them is untrusted -- a standard user could have written it. The whole tree is taken over
/// first (owner Administrators, no user-writable ACE left anywhere in it), then moved away: the folder
/// at once, or else child by child ([`take_over`]). A child something still holds (the old runtime a
/// user's `anx exec` or plugin runs from) stays and is listed as untrusted -- in HKLM next to the mark
/// (bootstrap.rs `untrusted_entries`), where a handle a user opened before the lock-down cannot reach --
/// and the runtime never reuses it (`install_runtime` / `prune_runtimes`, which removes it once free;
/// later setups retry too). The install goes on: what is in use is named in the log. Err: the mark is
/// not set (the next setup takes over again), `.1` as in [`take_over`].
fn secure_runtime_dirs(root: &Path) -> Result<(), (String, bool)> {
    let fresh = !protected_before();
    let (mut errors, mut listed) = (Vec::new(), true);
    for name in ["runtime", "tools"] {
        let dir = root.join(name);
        // Take it over first: a squatted folder may deny even its own removal to others.
        if fresh && fs::symlink_metadata(&dir).is_ok() { lock_down(&dir, &["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]); }
        if let Err((why, all_listed)) = take_over(root, name, fresh, &rename_into) {
            errors.push(why);
            listed &= all_listed;
        }
        protect_runtime_dir(&dir, fresh);
    }
    if !errors.is_empty() { return Err((errors.join("；"), listed)); }
    set_protected(true);
    Ok(())
}

/// accounts.default: plugins and terminals run as whoever is at the screen (kept when set).
fn default_account(root: &Path) {
    let path = CONFIG_NAMES.iter().map(|n| root.join(n)).find(|p| p.is_file()).unwrap_or_else(|| root.join(CONFIG_NAMES[0]));
    let Ok(text) = fs::read_to_string(&path) else { return; };
    let Ok(mut data) = serde_json::from_str::<Value>(text.trim_start_matches('\u{feff}')) else { return; };
    let Some(object) = data.as_object_mut() else { return; };
    let accounts = object.entry("accounts").or_insert_with(|| Value::Object(Default::default()));
    if let Some(map) = accounts.as_object_mut() {
        if map.get("default").and_then(Value::as_str).is_some() { return; }
        map.insert("default".into(), Value::String("active".into()));
    }
    if let Ok(text) = serde_json::to_string_pretty(&data) { let _ = fs::write(&path, text + "\n"); }
}

fn register_service(exe: &Path) -> Result<(), String> {
    let bin = format!("\"{}\" --service", exe.display());
    let (exists, _) = run("sc.exe", &["query", SERVICE]);
    let (ok, out) = if exists {
        run("sc.exe", &["config", SERVICE, "binPath=", &bin, "start=", "auto", "obj=", "LocalSystem"])
    } else {
        run("sc.exe", &["create", SERVICE, "binPath=", &bin, "start=", "auto", "obj=", "LocalSystem",
                        "DisplayName=", "Agent Nexus"])
    };
    if !ok { return Err(format!("sc {}：{out}", if exists { "config" } else { "create" })); }
    run("sc.exe", &["description", SERVICE, "Agent Nexus 核心：网关连接、自动更新、P2P 远程、MCP 插件"]);
    failure_actions(true);
    Ok(())
}

/// The service control manager restarts the service when its process dies (not after a clean stop).
/// Off while stop_service ends a service that would not stop: the SCM would start it again 5 s later,
/// in the middle of the setup that stopped it.
fn failure_actions(on: bool) {
    let actions = if on { "restart/5000/restart/5000/restart/30000" } else { "" };
    let (ok, out) = run("sc.exe", &["failure", SERVICE, "reset=", if on { "86400" } else { "0" }, "actions=", actions]);
    if !ok { say(&format!("sc failure：{out}")); }
}

fn query() -> String { run("sc.exe", &["query", SERVICE]).1 }

fn wait_service(state: &str, seconds: u64) -> bool {
    let deadline = Instant::now() + Duration::from_secs(seconds);
    while Instant::now() < deadline {
        if query().contains(state) { return true; }
        thread::sleep(Duration::from_millis(500));
    }
    false
}

/// `PID : 1234` of `sc queryex` (0 when the service has no process).
fn service_pid(queryex: &str) -> Option<u32> {
    queryex.lines().find(|line| line.trim_start().starts_with("PID"))
        .and_then(|line| line.split(':').nth(1)).and_then(|value| value.trim().parse().ok()).filter(|pid| *pid != 0)
}

/// Stop the service and make sure it is STOPPED before going on: asked twice, then its process
/// (`sc queryex`) is ended -- the files and runtime it holds are about to be replaced. False only when
/// even that did not stop it.
pub fn stop_service() -> bool {
    if !service_installed() { return true; }
    for attempt in 1..=2 {
        if query().contains("STOPPED") { return true; }
        let (ok, out) = run("sc.exe", &["stop", SERVICE]);
        // 1062: not started (it may be STOPPED by now); 1061: cannot take a control right now (pending).
        if !ok && !out.contains("1062") && !out.contains("1061") { say(&format!("sc stop（第 {attempt} 次）：{}", out.trim())); }
        if wait_service("STOPPED", 45) { say("service stopped"); return true; }
        say(&format!("the service did not stop within 45 s (attempt {attempt})"));
    }
    let (_, out) = run("sc.exe", &["queryex", SERVICE]);
    let Some(pid) = service_pid(&out) else { return wait_service("STOPPED", 10); };
    say(&format!("ending the service process {pid} (and the core it started)"));
    failure_actions(false);
    let mut kill = Command::new("taskkill");
    kill.args(["/F", "/T", "/PID", &pid.to_string()]);
    quiet(&mut kill);
    let _ = kill.output();
    let stopped = wait_service("STOPPED", 15);
    failure_actions(true);
    if !stopped { say("the service is still not stopped"); }
    stopped
}

/// Start the service and see it stay up: RUNNING, and still running a little later (a service that
/// ends right away is started again, three tries in all).
fn start_service() -> Result<(), String> {
    let mut last = String::new();
    for attempt in 1..=3 {
        let (ok, out) = run("sc.exe", &["start", SERVICE]);
        if !ok && !out.contains("1056") {  // 1056: already running (or still stopping: waited for below)
            last = format!("sc start：{}", out.trim());
            say(&format!("{last}（第 {attempt} 次）"));
            thread::sleep(Duration::from_secs(3));
            continue;
        }
        if wait_service("RUNNING", 60) {
            thread::sleep(Duration::from_secs(10));
            let state = query();
            if state.contains("RUNNING") { return Ok(()); }
            last = format!("服务启动后又停止了：{}", state.trim());
        } else {
            last = format!("服务 60 秒内没有进入 RUNNING：{}", query().trim());
        }
        say(&format!("{last}（第 {attempt} 次）"));
        wait_service("STOPPED", 30);
    }
    Err(last)
}

/// The window at logon, for every user (tray only; it shows the service's console).
fn logon_entry(exe: &Path, on: bool) {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::{HKEY_LOCAL_MACHINE, KEY_SET_VALUE}, RegKey};
        if let Ok(key) = RegKey::predef(HKEY_LOCAL_MACHINE)
            .open_subkey_with_flags(r"Software\Microsoft\Windows\CurrentVersion\Run", KEY_SET_VALUE) {
            if on { let _ = key.set_value("Agent Nexus", &format!("\"{}\" --autostart", exe.display())); }
            else { let _ = key.delete_value("Agent Nexus"); }
        }
    }
    #[cfg(not(target_os = "windows"))]
    { let _ = (exe, on); }
}

/// A per-user installation's login entry (`HKCU\...\Run`, pointing into `AppData\Local`) would start
/// that copy too; the all-users entry starts the window for everyone now.
fn retire_user_logon_entries() {
    #[cfg(target_os = "windows")]
    {
        use winreg::{enums::{HKEY_USERS, KEY_READ, KEY_SET_VALUE}, RegKey};
        let users = RegKey::predef(HKEY_USERS);
        for sid in users.enum_keys().flatten() {
            let path = format!(r"{sid}\Software\Microsoft\Windows\CurrentVersion\Run");
            let Ok(key) = users.open_subkey_with_flags(&path, KEY_READ | KEY_SET_VALUE) else { continue; };
            if let Ok(value) = key.get_value::<String, _>("Agent Nexus") {
                if value.to_ascii_lowercase().contains(r"\appdata\local\") {
                    let _ = key.delete_value("Agent Nexus");
                    say(&format!("removed the per-user login entry of {sid}"));
                }
            }
        }
    }
}

/// The installing user's own per-user copy (`%LOCALAPPDATA%`): uninstall it, data kept. Left in
/// place, its shortcuts would start that copy and its updater would run the installer as that user.
/// (Run by the core as SYSTEM for an update, there is no such entry: nothing to do.)
fn retire_user_install() {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        use winreg::{enums::HKEY_CURRENT_USER, RegKey};
        let Ok(key) = RegKey::predef(HKEY_CURRENT_USER)
            .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Agent Nexus") else { return; };
        let Ok(command) = key.get_value::<String, _>("UninstallString") else { return; };
        let theirs = PathBuf::from(command.trim().trim_matches('"').split("\" ").next().unwrap_or("").trim_matches('"'));
        let Some(dir) = theirs.parent() else { return; };
        if !dir.display().to_string().to_ascii_lowercase().contains(r"\appdata\local\") || !theirs.is_file() { return; }
        let Some(own) = env::current_exe().ok().and_then(|exe| exe.parent().map(Path::to_path_buf)) else { return; };
        if own == dir { return; }
        say(&format!("removing the per-user installation in {}", dir.display()));
        // This version's uninstaller, told to work there: theirs may be of an older version, which ends every
        // agent-nexus.exe of the user, this process included. `_?=` also makes it run in place, so this waits
        // for it: a moment later the service answers where the per-user core did, and would be asked to remove
        // its entries from the CLIs and to stop. NSIS wants that argument last and without quotes. The data
        // root stays.
        let mut command = Command::new(own.join("uninstall.exe"));
        command.raw_arg(format!("/S _?={}", dir.display()));
        quiet(&mut command);
        if let Err(error) = command.status() { say(&format!("the per-user installation stays: {error}")); }
        let _ = fs::remove_dir(dir);
    }
}

/// `--setup-system`: run elevated by the all-users installer (also after each update).
///
/// Once the service has been stopped it is always started again, whatever failed in between (the
/// error is recorded and returned after the start): a failed step must not leave the machine with no
/// core at all, which nobody notices until the owner opens the services console.
pub fn setup() -> Result<(), String> {
    let root = system_root();
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    say(&format!("--setup-system {} (pid {})", exe.display(), std::process::id()));
    // An earlier setup locked `.anx` down (the uninstaller clears the mark): the log can be written now.
    if protected_before() { trust_setup_log(&root); }
    if !stop_service() {
        // Still running: replacing its runtime underneath it is worse than keeping the old setup.
        return Err(format!("无法停止服务 {SERVICE}，没有更改设置；请稍后以管理员身份重新运行 agent-nexus.exe --setup-system"));
    }
    let result = configure(&root, &exe);
    if let Err(error) = &result { say(&format!("setup failed: {error}")); }
    if !service_installed() { return result; }  // a first setup that failed before registering it
    let started = start_service();
    match (&result, &started) {
        (Ok(()), Ok(())) => say(&format!("system service {SERVICE} is running (root {})", root.display())),
        (_, Err(error)) => say(&format!("the service did not start: {error}")),
        (Err(_), Ok(())) => say(&format!("system service {SERVICE} was started again (root {})", root.display())),
    }
    result.and(started)
}

/// The steps between stopping and starting the service.
fn configure(root: &Path, exe: &Path) -> Result<(), String> {
    let root = root.to_path_buf();
    fs::create_dir_all(&root).map_err(|e| format!("无法创建 {}：{e}", root.display()))?;
    let users = user_roots();
    for user_root in &users { stop_user_manager(user_root); }
    if let Some(from) = pick(&users) {
        if has_config(&root) && superseded(&root, &from) { set_aside(&root)?; }
        if !has_config(&root) { migrate(&from, &root)?; }
    }
    crate::bootstrap::set_root(root.clone());
    // Owner-only before anything else is written into them (the setup log included); files created
    // later inherit it. Before secure_runtime_dirs: its registry mark then also vouches for `.anx`.
    let _ = fs::create_dir_all(root.join(".anx"));  // created by us, then locked: logs below inherit it
    protect(&root.join("secrets"));
    protect(&root.join(".anx"));
    trust_setup_log(&root);
    // Our own session helpers hold the old runtime: ended (the new core starts them again).
    stop_session_helpers(&root);
    // Locked down before the runtime is extracted into it (a file planted meanwhile would run as SYSTEM).
    // A failure is reported at the end: the runtime is still prepared (untrusted entries are listed and
    // avoided), otherwise the service would build it on its first start, for minutes -- but not when
    // something untrusted may be left unlisted in them (the list could not be written).
    let fresh = !protected_before();
    let secured = secure_runtime_dirs(&root);
    if let Err((error, _)) = &secured { say(&format!("securing the runtime folders: {error}")); }
    let secured = match secured {
        Err((error, false)) => { say("not preparing the runtime: the service builds it on its first start"); Err(error) }
        secured => {
            let secured = secured.map_err(|(error, _)| error);
            crate::bootstrap::prepare_for_service(&root).map_err(|e| match &secured { Err(s) => format!("{s}；{e}"), Ok(()) => e })?;
            secured
        }
    };
    default_account(&root);
    // What extraction created: inherited the grants of `runtime` already; walked again only on the first
    // takeover (see protect_runtime_dir).
    protect_runtime_dir(&root.join("runtime"), fresh);
    // Only inside a `tools` taken over completely (the mark): see setup_p2p.
    if protected_before() { setup_p2p(&root); } else { set_p2p_protected(false); }
    fs::write(root.join(MARKER), "1\n").map_err(|e| e.to_string())?;
    register_service(exe)?;
    logon_entry(exe, true);
    retire_user_logon_entries();
    retire_user_install();
    retire_old_firewall_rules(&root);
    secured
}

/// The inbound rules of the per-user installs and of older copies of the tunnel agent (firewall.rs): those
/// paths stay writable by their user, so a rule left on one would admit whatever is put there later. Only
/// the rules go -- deleting files in a user's folder as SYSTEM could be redirected by a junction.
fn retire_old_firewall_rules(root: &Path) {
    match crate::firewall::purge_stale(root) {
        Ok(0) => {}
        Ok(count) => say(&format!("firewall: deleted {count} rules of older copies of the p2p agent")),
        Err(error) => say(&format!("firewall: the rules of older copies stay ({error})")),
    }
}

/// `--remove-system`: the uninstaller removes the service; the data stays in %ProgramData%.
pub fn remove() {
    let _ = stop_service();
    run("sc.exe", &["delete", SERVICE]);
    if let Ok(exe) = env::current_exe() { logon_entry(&exe, false); }
    let _ = fs::remove_file(system_root().join(MARKER));
    match crate::firewall::remove(&crate::firewall::program(&system_root())) {
        Ok(purged) => say(&format!("firewall: removed the rule \"{}\"{}", crate::firewall::RULE_NAME,
            if purged.is_empty() { String::new() } else { format!(" and {}", purged.join(", ")) })),
        Err(error) => say(&format!("firewall: {error}")),
    }
    set_p2p_protected(false);
    // The data root may be deleted after this and re-created by anyone: the next install trusts nothing in it.
    set_protected(false);
    let root = system_root();
    for name in ["runtime", "tools"] { let _ = set_machine_untrusted(&root.join(name), &[]); }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_symlink_on_the_setup_log_path_is_a_reparse_point() {
        let dir = std::env::temp_dir().join(format!("anx-reparse-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("real")).unwrap();
        assert!(!reparse_point(&dir.join("real")));
        assert!(!reparse_point(&dir.join("missing")));
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(dir.join("real"), dir.join("link")).unwrap();
            assert!(reparse_point(&dir.join("link")));
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn the_recorded_root_is_the_users_not_the_usual_folder_left_behind() {
        let base = env::temp_dir().join(format!("anx-in-use-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let (local, elsewhere) = (base.join("local"), base.join("Desktop").join("client"));
        let usual = local.join("AgentNexus");
        for root in [&usual, &elsewhere] { fs::create_dir_all(root.join("secrets").join("cloud")).unwrap(); }
        assert_eq!(root_in_use(&local), None);
        fs::write(usual.join(CONFIG_NAMES[0]), "{}").unwrap();
        fs::write(usual.join("secrets").join("cloud").join("device-token"), "x").unwrap();
        assert_eq!(root_in_use(&local), Some(usual.clone()));
        assert!(joined(&usual));
        let record = local.join(IDENTIFIER).join("active-root");
        fs::create_dir_all(record.parent().unwrap()).unwrap();
        fs::write(&record, format!("{}\n", elsewhere.display())).unwrap();
        assert_eq!(root_in_use(&local), Some(usual.clone()), "nothing is configured there");
        fs::write(elsewhere.join(CONFIG_NAMES[1]), r#"{"cloud": {"token_secret": "cloud/agent-token"}}"#).unwrap();
        assert_eq!(root_in_use(&local), Some(elsewhere.clone()));
        assert!(!joined(&elsewhere));
        fs::write(elsewhere.join("secrets").join("cloud").join("agent-token"), "x").unwrap();
        assert!(joined(&elsewhere));
        for not_followed in [system_root().display().to_string(), r"\\server\share".to_string(), "client".to_string()] {
            fs::write(&record, not_followed).unwrap();
            assert_eq!(root_in_use(&local), Some(usual.clone()));
        }
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn data_of_a_removed_system_installation_gives_way_to_the_core_used_since() {
        let base = env::temp_dir().join(format!("anx-superseded-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let (system, user) = (base.join("system"), base.join("user"));
        for root in [&system, &user] {
            fs::create_dir_all(root.join(".anx").join("logs")).unwrap();
            fs::write(root.join(CONFIG_NAMES[0]), "{}").unwrap();
        }
        thread::sleep(Duration::from_millis(20));
        fs::write(user.join(".anx").join("logs").join("anx.log"), "x").unwrap();
        thread::sleep(Duration::from_millis(20));
        fs::write(system.join(".anx").join("logs").join("setup-system.log"), "this very setup").unwrap();
        assert!(!superseded(&system, &user), "it never joined a gateway");
        fs::create_dir_all(user.join("secrets").join("cloud")).unwrap();
        fs::write(user.join("secrets").join("cloud").join("device-token"), "x").unwrap();
        assert!(superseded(&system, &user));
        fs::write(system.join(MARKER), "1").unwrap();
        assert!(!superseded(&system, &user), "installed: its data stays");
        fs::remove_file(system.join(MARKER)).unwrap();
        set_aside(&system).unwrap();
        assert!(!has_config(&system));
        let aside = fs::read_dir(&system).unwrap().flatten().find(|e| e.file_name().to_string_lossy().starts_with("replaced-")).unwrap();
        assert!(aside.path().join(CONFIG_NAMES[0]).is_file() && aside.path().join(".anx").is_dir());
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn children_in_use_stay_listed_and_the_rest_moves_aside() {
        let base = env::temp_dir().join(format!("anx-takeover-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let (dir, aside) = (base.join("runtime"), base.join("runtime.untrusted-1"));
        for name in ["0.8.36-aaaa", "0.8.35-bbbb"] { fs::create_dir_all(dir.join(name).join(".venv")).unwrap(); }
        fs::write(dir.join("current"), "0.8.36-aaaa").unwrap();
        fs::write(dir.join(".untrusted"), "current\n").unwrap();  // planted: just another child
        fs::create_dir_all(&aside).unwrap();
        // 0.8.36-aaaa is in use (a session helper or `anx exec` runs its python): it cannot move.
        let busy = |from: &Path, to: &Path| from.file_name() != Some("0.8.36-aaaa".as_ref()) && rename_into(from, to);
        assert_eq!(move_children(&dir, None, &aside, &busy), vec!["0.8.36-aaaa".to_string()]);
        assert!(dir.join("0.8.36-aaaa/.venv").is_dir(), "never deleted in place");
        assert!(aside.join("0.8.35-bbbb").is_dir() && aside.join("current").is_file() && aside.join(".untrusted").is_file());
        // A later setup retries only the listed ones; gone names drop out.
        let listed = vec!["0.8.36-aaaa".to_string(), "gone".to_string()];
        assert!(move_children(&dir, Some(&listed), &aside, &rename_into).is_empty());
        assert!(aside.join("0.8.36-aaaa").is_dir() && fs::read_dir(&dir).unwrap().next().is_none());
        // Left-over asides are swept, the folder itself is not.
        sweep_asides(&base, "runtime");
        assert!(!aside.exists() && dir.is_dir());
        let fresh = new_aside(&base, "tools").unwrap();
        assert!(fresh.is_dir() && fresh.file_name().unwrap().to_string_lossy().starts_with("tools.untrusted-"));
        assert_ne!(new_aside(&base, "tools").unwrap(), fresh, "never an existing folder");
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn a_takeover_lists_whatever_stays_and_fails_only_on_held_pointers() {
        use crate::bootstrap::untrusted_entries;
        let base = env::temp_dir().join(format!("anx-take-over-{}", std::process::id()));
        let plant = |pointer: bool| {
            let _ = fs::remove_dir_all(&base);
            let dir = base.join("runtime");
            for name in ["0.8.36-aaaa", "0.8.35-bbbb"] { fs::create_dir_all(dir.join(name)).unwrap(); }
            if pointer { fs::write(dir.join("current"), "0.8.36-aaaa").unwrap(); }
            dir
        };
        // The folder itself never moves (something in it is in use); `held` children do not either.
        let busy = |held: &'static [&'static str]| move |from: &Path, to: &Path| from.file_name() != Some("runtime".as_ref())
            && !held.iter().any(|h| from.file_name() == Some(h.as_ref())) && rename_into(from, to);
        // An old runtime in use: listed, the takeover is done.
        let dir = plant(true);
        assert_eq!(take_over(&base, "runtime", true, &busy(&["0.8.36-aaaa"])), Ok(()));
        assert_eq!(untrusted_entries(&dir), vec!["0.8.36-aaaa".to_string()]);
        assert!(!dir.join("current").exists() && !dir.join("0.8.35-bbbb").exists());
        // A later setup retries the list and drops what moved.
        assert_eq!(take_over(&base, "runtime", false, &rename_into), Ok(()));
        assert!(untrusted_entries(&dir).is_empty() && fs::read_dir(&dir).unwrap().next().is_none());
        // `current` held open: listed too, but the takeover is not done (the mark stays unset).
        let dir = plant(true);
        let (why, listed) = take_over(&base, "runtime", true, &busy(&["0.8.36-aaaa", "current"])).unwrap_err();
        assert!(listed && why.contains("current"), "{why}");
        assert_eq!(untrusted_entries(&dir), vec!["0.8.36-aaaa".to_string(), "current".to_string()]);
        // No aside folder can be made (a user squatted every name, here with symlinks the sweep skips):
        // everything stays, and all of it is listed.
        #[cfg(unix)]
        {
            let dir = plant(false);
            let name = format!("runtime{ASIDE}{}", std::process::id());
            for n in 0..20 {
                let squat = base.join(if n == 0 { name.clone() } else { format!("{name}-{n}") });
                std::os::unix::fs::symlink(base.join("elsewhere"), squat).unwrap();
            }
            assert_eq!(take_over(&base, "runtime", true, &rename_into), Ok(()));
            assert_eq!(untrusted_entries(&dir), vec!["0.8.35-bbbb".to_string(), "0.8.36-aaaa".to_string()]);
            // The retry cannot move them either: the list stays, setup goes on.
            assert_eq!(take_over(&base, "runtime", false, &rename_into), Ok(()));
            assert_eq!(untrusted_entries(&dir).len(), 2);
        }
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn only_our_session_helpers_in_the_runtime_are_ended() {
        let script = session_helper_script(Path::new(r"C:\ProgramData\Agent'Nexus\"));
        assert!(script.contains(r"$d='C:\ProgramData\Agent''Nexus\runtime\'"));
        assert!(script.contains("'agent_nexus.session_helper'") && script.contains("-and $_.CommandLine"));
        // the frozen helper: `...\runtime\<tag>\core\anx.exe session-helper`, quoted or not
        assert!(script.contains(r#"$_.CommandLine -match '\\core\\anx\.exe\x22?\s+session-helper(\s|$)'"#), "{script}");
        assert!(script.contains("Stop-Process -Id $_.ProcessId -Force"));
    }

    #[test]
    fn only_tunnel_agents_in_the_stable_folder_are_ended() {
        let script = p2p_agents_script(Path::new(r"C:\ProgramData\Agent'Nexus\"));
        assert!(script.contains(r"$d='C:\ProgramData\Agent''Nexus\tools\p2p\'"));
        assert!(script.contains("ExecutablePath.StartsWith($d"));
        assert!(script.contains("Stop-Process -Id $_.ProcessId -Force"));
    }

    #[test]
    fn the_p2p_folder_is_made_afresh_from_the_current_runtime() {
        let root = env::temp_dir().join(format!("anx-p2p-fresh-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let dir = crate::firewall::stable_dir(&root);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("version.dll"), "planted").unwrap();
        fs::write(dir.join("muxi-p2p-agent.exe"), "old").unwrap();
        let tools = root.join("runtime/0.8.42-a/tools");
        fs::create_dir_all(&tools).unwrap();
        fs::write(tools.join("muxi-p2p-agent.exe"), "new").unwrap();
        fs::write(tools.join("msquic.dll"), "quic").unwrap();
        fs::write(root.join("runtime/current"), "0.8.42-a").unwrap();
        assert_eq!(fresh_p2p_dir(&root).unwrap(), vec!["muxi-p2p-agent.exe".to_string(), "msquic.dll".to_string()]);
        assert!(!dir.join("version.dll").exists(), "nothing that was there before stays");
        assert_eq!(fs::read_to_string(dir.join("muxi-p2p-agent.exe")).unwrap(), "new");
        let names: Vec<String> = fs::read_dir(root.join("tools")).unwrap().flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect();
        assert_eq!(names, vec!["p2p".to_string()], "the old folder is gone, not left aside");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn the_service_pid_comes_from_sc_queryex() {
        let running = "SERVICE_NAME: AgentNexus\r\n        TYPE               : 10  WIN32_OWN_PROCESS\r\n        \
                       STATE              : 4  RUNNING\r\n        PID                : 4321\r\n        FLAGS              :\r\n";
        assert_eq!(service_pid(running), Some(4321));
        assert_eq!(service_pid("        STATE              : 1  STOPPED\n        PID                : 0\n"), None);
        assert_eq!(service_pid("[SC] EnumQueryServicesStatus:OpenService FAILED 1060"), None);
    }

    #[test]
    fn pick_prefers_a_joined_root() {
        let base = env::temp_dir().join(format!("anx-pick-{}", std::process::id()));
        let (a, b) = (base.join("a"), base.join("b"));
        for root in [&a, &b] { fs::create_dir_all(root).unwrap(); fs::write(root.join("agent-nexus.json"), "{}").unwrap(); }
        fs::create_dir_all(b.join("secrets").join("cloud")).unwrap();
        fs::write(b.join("secrets").join("cloud").join("device-token"), "x").unwrap();
        thread::sleep(Duration::from_millis(20));
        fs::write(a.join("agent-nexus.json"), "{ }").unwrap(); // a is newer, b joined
        assert_eq!(pick(&[a.clone(), b.clone()]), Some(b.clone()));
        assert_eq!(pick(&[]), None);
        let _ = fs::remove_dir_all(base);
    }

    #[cfg(target_os = "windows")]  // Windows paths: system mode is Windows only
    #[test]
    fn migrate_skips_logs_and_the_default_account_is_active() {
        let base = env::temp_dir().join(format!("anx-migrate-{}", std::process::id()));
        let (from, to) = (base.join("from"), base.join("to"));
        fs::create_dir_all(from.join(r".anx\logs")).unwrap();
        fs::write(from.join(r".anx\logs\anx.log"), "old").unwrap();
        fs::write(from.join(r".anx\lock.json"), "{}").unwrap();
        fs::create_dir_all(from.join("runtime")).unwrap();
        fs::write(from.join("agent-nexus.json"), r#"{"cloud": {"enabled": true}}"#).unwrap();
        fs::create_dir_all(&to).unwrap();
        migrate(&from, &to).unwrap();
        assert!(to.join(r".anx\lock.json").is_file());
        assert!(!to.join(r".anx\logs").exists());
        assert!(!to.join("runtime").exists());
        default_account(&to);
        let data: Value = serde_json::from_str(&fs::read_to_string(to.join("agent-nexus.json")).unwrap()).unwrap();
        assert_eq!(data["accounts"]["default"], "active");
        assert_eq!(data["cloud"]["enabled"], true);
        let _ = fs::remove_dir_all(base);
    }
}
