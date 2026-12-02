use std::env;
use std::fs::{self, OpenOptions};
use std::io::{Cursor, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{atomic::{AtomicBool, Ordering}, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
use serde_json::{json, Value};
use tauri::{menu::{Menu, MenuItem}, tray::{TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, Url};
use crate::console_window::{self, ConsoleWindowState, Target};
use crate::{autostart, updates, verbs};

#[cfg(test)]
const DEFAULT_URL: &str = "http://127.0.0.1:8399";
const PAYLOAD: &[u8] = include_bytes!(env!("ANX_RUNTIME_ARCHIVE_PATH"));
/// Configuration file names, preferred first (same rule as agent_nexus/paths.py).
pub(crate) const CONFIG_NAMES: [&str; 2] = ["agent-nexus.json", "mcp-manager.json"];
/// The manager's state file, then where a legacy (mcpm) runtime keeps it.
const STATE_FILES: [&str; 2] = [".anx/run/anx-manager.state", ".mcp-manager/run/mcpm-manager.state"];
const STARTUP_LOG: &str = ".anx/logs/startup.log";
/// Portable layouts: the client folder next to the executable.
const SIBLING_ROOTS: [&str; 2] = ["agent-nexus-client", "mcpmanager-client"];
/// Tauri `identifier`; the shell's own data folder under %LOCALAPPDATA% is named after it.
const IDENTIFIER: &str = "io.github.muxigame.agentnexus";
/// Versioned runtimes (section 9.5): `<root>/runtime/<version>-<hash8>/`, the one
/// in use named by `runtime/current`, the one before it by `runtime/previous`.
const RUNTIME_DIR: &str = "runtime";
const COMPLETE_MARKER: &str = ".anx-runtime-complete";
/// `runtime/.untrusted` (and `tools/.untrusted`), one name per line: entries `--setup-system` found in
/// use when it first took the folder over (system.rs `secure_runtime_dirs`) and could not move away.
/// A standard user may have written them: never used (no runtime directory, `current` or `previous`
/// is one of them), removed once nothing holds them any more. For the system root the list is not
/// this file but an HKLM value (system.rs `machine_untrusted`): only administrators can write it, and
/// no handle a user opened on a file in the folder before the lock-down reaches it.
pub(crate) const UNTRUSTED_LIST: &str = ".untrusted";
/// Other names for this runtime when `<tag>` itself is untrusted or cannot be cleared (a repair
/// install while something still runs from the old copy of the same version): `<tag>-r2`...
const RUNTIME_DIR_TRIES: usize = 5;
/// Written by `--prepare-runtime` once every Python environment of a runtime is built.
const ENV_READY_MARKER: &str = ".anx-env-ready";
const PYTHON_VERSION: &str = "3.12";
const PRIVATE_ENROLLMENT: &str = ".private/enrollment.json";
/// The bundled uv inside a runtime (scripts/build_release.py names it per platform).
#[cfg(target_os = "windows")]
pub(crate) const UV_BIN: &str = "tools/uv.exe";
#[cfg(not(target_os = "windows"))]
pub(crate) const UV_BIN: &str = "tools/uv";
/// The interpreter of a project's `.venv`.
#[cfg(target_os = "windows")]
const VENV_PYTHON: &str = ".venv/Scripts/python.exe";
#[cfg(not(target_os = "windows"))]
const VENV_PYTHON: &str = ".venv/bin/python";
#[cfg(target_os = "windows")]
const PATH_SEPARATOR: &str = ";";
#[cfg(not(target_os = "windows"))]
const PATH_SEPARATOR: &str = ":";
/// `--root <path>` of this process.
static ROOT_ARG: OnceLock<PathBuf> = OnceLock::new();

/// `ANX_<name>`, else the legacy `MCPM_<name>` (empty values count as unset).
fn env_compat(name: &str) -> Option<std::ffi::OsString> {
    [format!("ANX_{name}"), format!("MCPM_{name}")].iter()
        .filter_map(|key| env::var_os(key)).find(|value| !value.is_empty())
}

pub(crate) fn has_config(directory: &Path) -> bool {
    CONFIG_NAMES.iter().any(|name| directory.join(name).is_file())
}

fn config_path(root: &Path) -> PathBuf {
    CONFIG_NAMES.iter().map(|name| root.join(name)).find(|path| path.is_file())
        .unwrap_or_else(|| root.join(CONFIG_NAMES[0]))
}
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Default)]
pub(crate) struct StartupState {
    starting: AtomicBool,
    pub(crate) quit: AtomicBool,
    connected: AtomicBool,
    monitoring: AtomicBool,
    /// Console fragment to show once the manager answers (an `agentnexus://` link).
    pending_fragment: Mutex<Option<String>>,
    root: Mutex<Option<PathBuf>>,
    target: Mutex<String>,
    bootstrap_pid: Mutex<Option<u32>>,
    restarts: Mutex<Vec<Instant>>,
    /// When the window opens, and on which page (see [`StartupView`]).
    view: Mutex<StartupView>,
}

/// The window opens only once it is known what it shows (docs/design.md §9.8): a core that already
/// answers opens straight into the console, with no startup page in between; the startup page is
/// for a core that is not answering yet (`probed`) or a start that failed. `wanted`: the owner asked
/// for the window (opened the app, tray "打开") while that was not known yet. Login starts
/// (`--autostart`) never want it.
#[derive(Debug, Default)]
struct StartupView { wanted: bool, probed: bool }

impl StartupView {
    /// The owner asks for the window: true when the startup page opens now (this start is already
    /// known to be slow), else it opens with the first page that is known.
    fn want(&mut self) -> bool {
        if self.probed { return true; }
        self.wanted = true;
        false
    }
    /// A progress update (`error`: the start failed): true when the startup page opens now.
    fn progress(&mut self, error: bool) -> bool {
        if error { self.probed = true; }
        self.probed && std::mem::take(&mut self.wanted)
    }
    /// The core answered: true when the window opens now, on the console; false when it is
    /// already open (it moves to the console) or nobody asked for it (a login start).
    fn ready(&mut self) -> bool {
        self.probed = false;
        std::mem::take(&mut self.wanted)
    }
}

/// Seconds after which a start that is still not answering shows its full progress view (steps, log
/// tail) even when nothing looks wrong: for a diagnosis, not as a loading screen.
const SLOW_START_S: u64 = 15;

/// Whether the startup page shows its full view (steps, elapsed time, log tail) instead of the loading
/// view (the animated app icon, the name and one "正在启动" line): only the slow or abnormal path -- the runtime being unpacked (stage 1), Python
/// dependencies being installed (`building`, stage 3), an error, or a start slower than
/// [`SLOW_START_S`]. A normal start from the environment the installer prepared shows none of it.
fn startup_detail(stage: usize, error: bool, elapsed: u64, building: bool) -> bool {
    error || building || stage == 1 || stage == 3 || elapsed >= SLOW_START_S
}

/// How a start uses the runtime's Python environment.
#[derive(Clone, Copy, Debug, PartialEq)]
enum CoreEnv {
    /// Built by `--prepare-runtime` for this very runtime (`.anx-env-ready` names it): its
    /// interpreter runs the core directly, without the import check (one Python start saved).
    Prepared,
    /// The `.venv` passed the import check.
    Checked,
    /// No usable `.venv`: `uv run` builds it first (the slow path, shown in full).
    Build,
}

/// The `.venv` of a versioned runtime that `--prepare-runtime` finished: `.anx-env-ready` holds the
/// runtime's own tag (its folder name `runtime/<version>-<hash8>`, or `<tag>-r2`... when that name was
/// taken) and the interpreter is there.
fn env_prepared(project: &Path) -> bool {
    let Some(name) = project.file_name().and_then(|name| name.to_str()) else { return false; };
    let Ok(text) = fs::read_to_string(project.join(ENV_READY_MARKER)) else { return false; };
    let tag = text.trim();
    let ours = !tag.is_empty() && (name == tag || name.strip_prefix(tag).is_some_and(|rest| rest.starts_with("-r")));
    ours && project.join(VENV_PYTHON).is_file()
}

/// A manager that stopped answering is resurrected only when its process is
/// really gone and nobody asked it to exit. The manager records both facts in
/// `.anx/run/anx-manager.state` (see agent_nexus/lifecycle.py; a legacy mcpm
/// runtime writes `.mcp-manager/run/mcpm-manager.state`).
const RESTART_LIMIT: usize = 5;
const RESTART_WINDOW: Duration = Duration::from_secs(600);

#[derive(Debug, PartialEq)]
enum ManagerFate { Requested, Alive, Died(String) }

pub(crate) fn read_state(root: &Path) -> Value {
    STATE_FILES.iter().find_map(|name| fs::read_to_string(root.join(name)).ok())
        .and_then(|text| serde_json::from_str(&text).ok()).unwrap_or(Value::Null)
}

fn manager_fate(root: &Path) -> ManagerFate {
    let state = read_state(root);
    if state.get("state").and_then(Value::as_str) == Some("exited")
        && state.get("requested").and_then(Value::as_bool) == Some(true) {
        return ManagerFate::Requested;
    }
    let pid = state.get("pid").and_then(Value::as_u64);
    if let Some(pid) = pid { if process_alive(pid as u32) { return ManagerFate::Alive; } }
    let reason = state.get("reason").and_then(Value::as_str).unwrap_or("no exit was recorded: killed or crashed");
    ManagerFate::Died(format!("pid {} {}", pid.map(|p| p.to_string()).unwrap_or_else(|| "?".into()), reason))
}

pub(crate) fn process_alive(pid: u32) -> bool {
    #[cfg(target_os = "windows")]
    {
        let mut check = Command::new("tasklist");
        check.args(["/FI", &format!("PID eq {pid}"), "/FO", "CSV", "/NH"]);
        quiet(&mut check);
        check.output().map(|out| String::from_utf8_lossy(&out.stdout).contains(&format!("\"{pid}\""))).unwrap_or(false)
    }
    #[cfg(target_os = "linux")]
    { Path::new(&format!("/proc/{pid}")).exists() }
    #[cfg(all(unix, not(target_os = "linux")))]
    {
        // `kill -0` checks the pid without signalling it (macOS has no /proc).
        Command::new("kill").args(["-0", &pid.to_string()]).stdout(Stdio::null()).stderr(Stdio::null())
            .status().map(|status| status.success()).unwrap_or(false)
    }
}

/// End a process and everything it started (the manager and its plugins).
pub(crate) fn kill_tree(pid: u32) {
    #[cfg(target_os = "windows")]
    {
        let mut stop = Command::new("taskkill");
        stop.args(["/F", "/T", "/PID", &pid.to_string()]);
        quiet(&mut stop);
        let _ = stop.output();
    }
    #[cfg(not(target_os = "windows"))]
    {
        // Children first (they would be re-parented to launchd once the parent is gone).
        let _ = Command::new("pkill").args(["-KILL", "-P", &pid.to_string()]).stdout(Stdio::null()).stderr(Stdio::null()).status();
        let _ = Command::new("kill").args(["-KILL", &pid.to_string()]).stdout(Stdio::null()).stderr(Stdio::null()).status();
    }
}

fn restart_allowed(app: &AppHandle) -> bool {
    let state = app.state::<StartupState>();
    let mut restarts = state.restarts.lock().unwrap();
    restarts.retain(|at| at.elapsed() < RESTART_WINDOW);
    if restarts.len() >= RESTART_LIMIT { return false; }
    restarts.push(Instant::now());
    true
}

pub(crate) fn note_startup_log(root: &Path, line: &str) {
    let _ = fs::create_dir_all(root.join(STARTUP_LOG).parent().unwrap());
    if let Ok(mut log) = OpenOptions::new().create(true).append(true).open(root.join(STARTUP_LOG)) {
        let _ = writeln!(log, "[desktop {}] {line}", utc_stamp());
    }
}

/// Now as `YYYY-MM-DDTHH:MM:SSZ` (UTC; no date crate for one log prefix).
pub(crate) fn utc_stamp() -> String {
    let secs = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    stamp_of(secs)
}

fn stamp_of(secs: u64) -> String {
    // Civil date from days since 1970-01-01 (Howard Hinnant's days_from_civil, inverted).
    let (days, rest) = ((secs / 86_400) as i64, secs % 86_400);
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + if month <= 2 { 1 } else { 0 };
    format!("{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z", rest / 3_600, rest / 60 % 60, rest % 60)
}

/// A new startup log, the last two kept (`startup.log.1`, `.2`): the run before the last one is
/// often the one that explains a failure (an update restarts the core more than once).
fn rotate_startup_log(log: &Path) -> Result<(), String> {
    fs::create_dir_all(log.parent().unwrap()).map_err(|e| e.to_string())?;
    if log.is_file() {
        let (first, second) = (log.with_extension("log.1"), log.with_extension("log.2"));
        if first.is_file() { let _ = fs::rename(&first, &second); }
        let _ = fs::rename(log, &first);
    }
    fs::write(log, "").map_err(|e| e.to_string())
}

fn local_url(url: &Url) -> bool {
    url.scheme() == "http" && matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"))
}

pub(crate) fn http(url: &Url, method: &str, path: &str) -> Option<(u16, Value)> {
    http_with(url, method, path, 2)
}

/// [`http`] with a longer read timeout (`read_s` seconds): for requests whose answer takes a while.
pub(crate) fn http_with(url: &Url, method: &str, path: &str, read_s: u64) -> Option<(u16, Value)> {
    request(url, method, path, Duration::from_millis(500), read_s)
}

/// A loopback connect that is accepted takes well under a millisecond; one that is refused fails at
/// once on Linux and macOS, but Windows retries the SYN and only gives up at the connect timeout. A
/// ping therefore waits at most this long for a port nobody listens on yet (a starting core), so the
/// startup loops really poll every [`POLL`] plus this, not every 0.7 s.
const PING_CONNECT: Duration = Duration::from_millis(150);

fn request(url: &Url, method: &str, path: &str, connect: Duration, read_s: u64) -> Option<(u16, Value)> {
    if !local_url(url) { return None; }
    let host = url.host_str()?;
    let port = url.port_or_known_default()?;
    for address in (host, port).to_socket_addrs().ok()? {
        let Ok(mut stream) = TcpStream::connect_timeout(&address, connect) else { continue; };
        let _ = stream.set_read_timeout(Some(Duration::from_secs(read_s)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
        // X-ANX for agent-nexus, X-MCPM for a legacy manager on the same root.
        let request = format!("{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nX-ANX: 1\r\nX-MCPM: 1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
        if stream.write_all(request.as_bytes()).is_err() { continue; }
        let mut bytes = Vec::new();
        let _ = stream.take(1024 * 1024).read_to_end(&mut bytes);
        let text = String::from_utf8_lossy(&bytes);
        let (head, body) = text.split_once("\r\n\r\n")?;
        let status = head.lines().next()?.split_whitespace().nth(1)?.parse().ok()?;
        return Some((status, serde_json::from_str(body).unwrap_or(Value::Null)));
    }
    None
}

/// Something accepts connections on the (local) port of `url`.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn listening(url: &Url) -> bool {
    if !local_url(url) { return false; }
    let (Some(host), Some(port)) = (url.host_str(), url.port_or_known_default()) else { return false; };
    let Ok(addresses) = (host, port).to_socket_addrs() else { return false; };
    addresses.into_iter().any(|a| TcpStream::connect_timeout(&a, Duration::from_millis(500)).is_ok())
}

pub(crate) fn ping(url: &Url) -> Option<Value> {
    let (status, value) = request(url, "GET", "/api/ping", PING_CONNECT, 2)?;
    let manager = value.get("anx").is_some() || value.get("mcpm").is_some();
    if status == 200 && manager && value.get("root").is_some() { Some(value) } else { None }
}

fn root_from_starts(starts: &[PathBuf]) -> Option<PathBuf> {
    for start in starts {
        for directory in start.ancestors() {
            if has_config(directory) { return Some(directory.to_path_buf()); }
        }
        for name in SIBLING_ROOTS {
            let sibling = start.join(name);
            if has_config(&sibling) { return Some(sibling); }
        }
    }
    None
}

fn root_from_env(value: Option<std::ffi::OsString>) -> Option<PathBuf> {
    value.map(PathBuf::from).filter(|path| has_config(path))
}

fn find_root() -> Option<PathBuf> {
    if let Some(path) = ROOT_ARG.get() { return Some(path.clone()); }
    if let Some(path) = root_from_env(env_compat("ROOT")) { return Some(path); }
    let mut starts = Vec::new();
    if let Ok(exe) = env::current_exe() { if let Some(parent) = exe.parent() { starts.push(parent.to_path_buf()); } }
    if let Ok(cwd) = env::current_dir() { starts.push(cwd); }
    root_from_starts(&starts)
}

pub(crate) fn config(root: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(config_path(root)).map_err(|e| e.to_string())?;
    serde_json::from_str(text.trim_start_matches('\u{feff}')).map_err(|e| format!("配置文件格式错误：{e}"))
}

pub(crate) fn configured_url(root: &Path) -> Result<Url, String> {
    let data = config(root)?;
    let port = data.pointer("/manager/port").and_then(Value::as_u64).unwrap_or(8399);
    if !(1..=65535).contains(&port) { return Err("管理器端口必须在 1–65535 之间".into()); }
    format!("http://127.0.0.1:{port}").parse().map_err(|e| format!("控制台地址错误：{e}"))
}

/// The per-user base folder for application data: `%LOCALAPPDATA%` on Windows,
/// `~/Library/Application Support` on macOS, `$XDG_DATA_HOME` (`~/.local/share`) elsewhere.
pub(crate) fn user_data_base() -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    { env::var_os("LOCALAPPDATA").map(PathBuf::from) }
    #[cfg(target_os = "macos")]
    { env::var_os("HOME").map(|home| PathBuf::from(home).join("Library/Application Support")) }
    #[cfg(not(any(target_os = "windows", target_os = "macos")))]
    {
        env::var_os("XDG_DATA_HOME").map(PathBuf::from)
            .or_else(|| env::var_os("HOME").map(|home| PathBuf::from(home).join(".local/share")))
    }
}

/// `%LOCALAPPDATA%\AgentNexus` (macOS: `~/Library/Application Support/AgentNexus`). The legacy
/// `Roc\MCPManager\client` root is never used in place: it stays the rollback target (copying it
/// is `anx migrate`).
fn default_root() -> Result<PathBuf, String> {
    let local = env_compat("DATA_HOME").map(PathBuf::from).or_else(user_data_base)
        .ok_or("找不到当前用户的数据目录")?;
    Ok(local.join("AgentNexus"))
}

/// The root this shell serves: `--root`, else the usual discovery, else the system service's
/// root when installed for all users, else the per-user default.
pub(crate) fn resolve_root() -> Result<PathBuf, String> {
    find_root().map(Ok).unwrap_or_else(|| if crate::system::system_mode() { Ok(crate::system::system_root()) } else { default_root() })
}

/// `--root` for this process (the service and `--setup-system` serve the system root).
pub(crate) fn set_root(root: PathBuf) {
    let _ = ROOT_ARG.set(root);
}

/// `--setup-system`: unpack the runtime and build its environments in the system root.
pub(crate) fn prepare_for_service(_root: &Path) -> Result<(), String> {
    prepare_runtime()
}

/// The service: start the core (no tray: nobody sees session 0) from the system root.
///
/// `stopping` is the service's stop flag: a stop requested while the core is still starting (the
/// installer's `--setup-system` stops the service it is about to replace) is honoured between the
/// steps and while waiting for the core to answer, instead of after up to two minutes -- the caller
/// then stops the child it gets back. `Err` before the core was spawned.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
pub(crate) fn start_core(root: &Path, stopping: &dyn Fn() -> bool) -> Result<Child, String> {
    const STOPPING: &str = "the service is stopping";
    if stopping() { return Err(STOPPING.into()); }
    // A new log first: this start's notes (and errors) belong in it, not at the end of the last one.
    let log = root.join(STARTUP_LOG);
    rotate_startup_log(&log)?;
    note_startup_log(root, "service: starting the core");
    let project = match source_project(root) { Some(project) => project, None => install_runtime(root)? };
    note_startup_log(root, &format!("service: runtime {}", project.display()));
    if stopping() { return Err(STOPPING.into()); }
    let uv = ensure_uv(&project)?;
    if stopping() { return Err(STOPPING.into()); }
    let (mut child, mut env) = spawn_manager(root, &project, &uv, &log, true, true)?;
    note_startup_log(root, &format!("service: core started (pid {}, {env:?} environment)", child.id()));
    let started = Instant::now();
    if let Ok(url) = configured_url(root) {
        while started.elapsed() < Duration::from_secs(120) && !stopping() {
            if ping(&url).is_some() {
                prune_runtimes(root);
                // anx on PATH goes by `current`: not while that is a file someone else may still rewrite.
                if !untrusted_entries(&root.join(RUNTIME_DIR)).iter().any(|n| n == "current") { crate::cli_path::refresh(); }
                break;
            }
            if let Ok(Some(exit)) = child.try_wait() {
                // The prepared interpreter ended before answering: once more through the import check.
                if env != CoreEnv::Prepared { break; }  // the service notes the exit and restarts it
                note_startup_log(root, &format!("service: core ended before answering ({exit}); checking its environment"));
                (child, env) = respawn_checked(root, &project, &uv, &log, true)?;
            }
            thread::sleep(Duration::from_millis(250));
        }
    }
    Ok(child)
}

/// The service stops: ask the core to stop its plugins and exit (25 s), then end what is left. Only
/// a core whose port refuses connections (still starting: nothing listens yet) is ended after 1 s;
/// one that is listening but slow to answer (busy during an update) still gets the full time.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
pub(crate) fn stop_core(root: &Path, child: &mut Child) {
    let url = configured_url(root).ok();
    let answered = url.as_ref().and_then(|url| http_with(url, "POST", "/api/manager/shutdown", 5)).is_some();
    let listening = answered || url.as_ref().map(listening).unwrap_or(false);
    let deadline = Instant::now() + if listening { Duration::from_secs(25) } else { Duration::from_secs(1) };
    while Instant::now() < deadline {
        if let Ok(Some(_)) = child.try_wait() { return; }
        thread::sleep(Duration::from_millis(300));
    }
    #[cfg(target_os = "windows")]
    crate::service::kill_tree(child.id());
    #[cfg(not(target_os = "windows"))]
    kill_tree(child.id());
}

/// The shell's own data folder (Tauri's app local data dir), holding `active-root`.
fn shell_data_dir() -> Option<PathBuf> {
    user_data_base().map(|local| local.join(IDENTIFIER))
}

/// Remember which root this installation serves, for `--shutdown-manager` run by
/// the installer (which has no `--root` and must never guess from its cwd).
fn record_active_root(root: &Path) {
    if let Some(dir) = shell_data_dir() {
        let _ = fs::create_dir_all(&dir);
        let _ = fs::write(dir.join("active-root"), root.display().to_string());
    }
}

/// Root for `--shutdown-manager`: `--root`, the recorded active root, the
/// environment or the folders around the executable, else the default root. The
/// working directory is deliberately not searched.
pub(crate) fn shutdown_root() -> Result<PathBuf, String> {
    if let Some(path) = ROOT_ARG.get() { return Ok(path.clone()); }
    if let Some(text) = shell_data_dir().and_then(|dir| fs::read_to_string(dir.join("active-root")).ok()) {
        let path = PathBuf::from(text.trim());
        if path.is_dir() { return Ok(path); }
    }
    if let Some(path) = root_from_env(env_compat("ROOT")) { return Ok(path); }
    let exe_dir = env::current_exe().ok().and_then(|exe| exe.parent().map(Path::to_path_buf));
    if let Some(path) = exe_dir.and_then(|dir| root_from_starts(&[dir])) { return Ok(path); }
    default_root()
}

/// Whether this build carries the private enrollment profile (section 11.4).
pub(crate) fn private_edition() -> bool {
    zip::ZipArchive::new(Cursor::new(PAYLOAD)).map(|mut archive| archive.by_name(PRIVATE_ENROLLMENT).is_ok()).unwrap_or(false)
}

/// `<version>-<hash8>` of the embedded runtime.
fn runtime_tag() -> Result<String, String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(PAYLOAD)).map_err(|e| e.to_string())?;
    let crc = archive.by_name("SHA256.json").map_err(|e| e.to_string())?.crc32();
    Ok(format!("{}-{:08x}", env!("CARGO_PKG_VERSION"), crc ^ (PAYLOAD.len() as u32)))
}

/// Unpack the embedded runtime into `dir`. Configuration files are skipped when
/// `keep_config` says the target already has the user's.
fn extract_into(dir: &Path, keep_config: bool) -> Result<(), String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(PAYLOAD)).map_err(|e| e.to_string())?;
    fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    for index in 0..archive.len() {
        let mut entry = archive.by_index(index).map_err(|e| e.to_string())?;
        let relative = entry.enclosed_name().ok_or("运行包包含无效文件路径")?.to_path_buf();
        let target = dir.join(relative);
        if entry.is_dir() { fs::create_dir_all(&target).map_err(|e| e.to_string())?; continue; }
        if CONFIG_NAMES.contains(&entry.name()) && (keep_config || target.exists()) { continue; }
        if let Some(parent) = target.parent() { fs::create_dir_all(parent).map_err(|e| e.to_string())?; }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            // A Unix runtime keeps file modes and symlinks (the bundled CPython and uv's cache
            // need both); scripts/build_release.py records them in the zip's external attributes.
            let mode = entry.unix_mode();
            if mode.map(|m| m & 0o170000 == 0o120000).unwrap_or(false) {
                let mut link = String::new();
                entry.read_to_string(&mut link).map_err(|e| e.to_string())?;
                let _ = fs::remove_file(&target);
                std::os::unix::fs::symlink(&link, &target).map_err(|e| e.to_string())?;
                continue;
            }
            let mut output = fs::File::create(&target).map_err(|e| e.to_string())?;
            std::io::copy(&mut entry, &mut output).map_err(|e| e.to_string())?;
            if let Some(mode) = mode.map(|m| m & 0o777).filter(|m| *m != 0) {
                fs::set_permissions(&target, fs::Permissions::from_mode(mode)).map_err(|e| e.to_string())?;
            }
        }
        #[cfg(not(unix))]
        {
            let mut output = fs::File::create(target).map_err(|e| e.to_string())?;
            std::io::copy(&mut entry, &mut output).map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

/// Flat extraction (`--bootstrap-only <dir>`): the runtime and its initial
/// configuration straight into `root`, an existing configuration kept.
fn extract_runtime(root: &Path) -> Result<(), String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(PAYLOAD)).map_err(|e| e.to_string())?;
    let version = format!("{}-{}", PAYLOAD.len(), archive.by_name("SHA256.json").map_err(|e| e.to_string())?.crc32());
    if fs::read_to_string(root.join(".bundled-version")).ok().as_deref() == Some(&version)
        && root.join(UV_BIN).is_file() && root.join("agent_nexus/cli.py").is_file() { return Ok(()); }
    extract_into(root, has_config(root))?;
    fs::write(root.join(".bundled-version"), version).map_err(|e| e.to_string())
}

/// A development checkout or portable client package that runs from the root
/// itself. A root that only holds an earlier flat extraction (`.bundled-version`)
/// moves to the versioned layout.
fn source_project(root: &Path) -> Option<PathBuf> {
    if root.join(".bundled-version").is_file() { return None; }
    project(root).ok()
}

/// The untrusted entries of `dir` ([`UNTRUSTED_LIST`]; plain names only: nothing with a path in it).
pub(crate) fn untrusted_entries(dir: &Path) -> Vec<String> {
    let names = crate::system::machine_untrusted(dir).unwrap_or_else(|| fs::read_to_string(dir.join(UNTRUSTED_LIST))
        .map(|text| text.lines().map(String::from).collect()).unwrap_or_default());
    names.iter().map(|name| name.trim())
        .filter(|name| !name.is_empty() && *name != "." && *name != ".." && !name.contains(['/', '\\']))
        .map(String::from).collect()
}

/// Replace the list (removed when `names` is empty).
pub(crate) fn write_untrusted(dir: &Path, names: &[String]) -> std::io::Result<()> {
    if let Some(result) = crate::system::set_machine_untrusted(dir, names) { return result; }
    let path = dir.join(UNTRUSTED_LIST);
    if names.is_empty() {
        return match fs::remove_file(&path) { Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e), _ => Ok(()) };
    }
    fs::write(path, names.join("\n") + "\n")
}

/// Directory names this runtime may live in, in order: `<tag>`, then `<tag>-r2`...
fn runtime_dir_names(tag: &str) -> Vec<String> {
    std::iter::once(tag.to_string()).chain((2..=RUNTIME_DIR_TRIES).map(|n| format!("{tag}-r{n}"))).collect()
}

/// Unpack into `staging`, mark it complete and rename it to `dir`. Ok(false), nothing unpacked, when
/// a left-over `staging` or an incomplete `dir` cannot be removed (in use): never unpacked over or
/// renamed onto, what is in it is not ours.
fn place_runtime(tag: &str, dir: &Path, staging: &Path) -> Result<bool, String> {
    let _ = fs::remove_dir_all(staging);
    if fs::symlink_metadata(staging).is_ok() { return Ok(false); }
    if fs::symlink_metadata(dir).is_ok() && fs::remove_dir_all(dir).is_err() {
        say(&format!("无法替换不完整的运行环境 {}，换一个目录", dir.display()));
        return Ok(false);
    }
    extract_into(staging, false)?;
    fs::write(staging.join(COMPLETE_MARKER), tag).map_err(|e| e.to_string())?;
    fs::rename(staging, dir).map_err(|e| e.to_string())?;
    Ok(true)
}

/// The complete, trusted directory this runtime already has, if any: the one `current` names when it
/// is one of [`runtime_dir_names`], else the first complete one. Reused before anything is placed, so
/// a runtime that went to `<tag>-r2` (its `<tag>` was untrusted) stays there once [`prune_runtimes`]
/// has removed that untrusted `<tag>`: unpacking it into `<tag>` again would leave its prepared
/// `.venv` behind and make `uv` build a new one on the next start.
fn installed_runtime(base: &Path, tag: &str, untrusted: &[String]) -> Option<String> {
    let names = runtime_dir_names(tag);
    let complete = |name: &String| !untrusted.contains(name) && base.join(name).join(COMPLETE_MARKER).is_file();
    let current = fs::read_to_string(base.join("current")).ok().map(|t| t.trim().to_string());
    current.filter(|name| names.contains(name) && complete(name)).or_else(|| names.into_iter().find(|name| complete(name)))
}

/// One installation at a time per process: the window's housekeeping after a core that already
/// answered and a restart by the watchdog may both get here.
static INSTALLING: Mutex<()> = Mutex::new(());

/// Versioned extraction (section 9.5): unpack to `runtime/<tag>.tmp/`, rename it
/// into place, then point `runtime/current` at it. The root keeps only the
/// configuration and data; the bundled `agent-nexus.json` is copied there when
/// the root has no configuration yet. Entries in `runtime/.untrusted` are never
/// reused: this runtime then goes to `<tag>-r2/` (and so on). A complete directory
/// of this runtime is reused as it is ([`installed_runtime`]).
fn install_runtime(root: &Path) -> Result<PathBuf, String> {
    let _installing = INSTALLING.lock().unwrap_or_else(|e| e.into_inner());
    let tag = runtime_tag()?;
    let base = root.join(RUNTIME_DIR);
    let untrusted = untrusted_entries(&base);
    let mut placed = installed_runtime(&base, &tag, &untrusted).map(|name| { let dir = base.join(&name); (name, dir) });
    if placed.is_none() {
        for name in runtime_dir_names(&tag) {
            let staging = format!("{name}.tmp");
            if untrusted.contains(&name) || untrusted.contains(&staging) { continue; }
            let dir = base.join(&name);
            if place_runtime(&tag, &dir, &base.join(&staging))? {
                placed = Some((name, dir));
                break;
            }
        }
    }
    let (name, dir) = placed.ok_or_else(|| format!("{} 里的旧运行环境正被占用，无法释放新的运行环境；请关闭正在使用它的程序后重试",
                                                   base.display()))?;
    if !has_config(root) {
        let bundled = dir.join(CONFIG_NAMES[0]);
        if bundled.is_file() { fs::copy(&bundled, root.join(CONFIG_NAMES[0])).map_err(|e| e.to_string())?; }
    }
    // A listed pointer was held open by someone when the folder was taken over: what it says is not
    // ours, and it is replaced by a new file (renamed over it) the moment that is possible.
    let listed = |pointer: &str| untrusted.iter().any(|n| n == pointer);
    let mut cleared = Vec::new();
    let current = fs::read_to_string(base.join("current")).ok().map(|t| t.trim().to_string()).filter(|_| !listed("current"));
    if current.as_deref() != Some(name.as_str()) {
        if let Some(previous) = current.filter(|p| !p.is_empty() && !untrusted.contains(p) && base.join(p).is_dir()) {
            match write_pointer(&base, "previous", &previous) {
                Ok(()) => cleared.push("previous"),
                Err(e) if !listed("previous") => return Err(format!("runtime/previous：{e}")),
                Err(_) => {}
            }
        }
        match write_pointer(&base, "current", &name) {
            Ok(()) => cleared.push("current"),
            // Still held: this start runs from `dir` all the same (start_core does not go by `current`).
            Err(e) if listed("current") => note_startup_log(root, &format!("runtime/current is still in use, not replaced: {e}")),
            Err(e) => return Err(format!("runtime/current：{e}")),
        }
    }
    if listed("previous") && !cleared.contains(&"previous") && fs::remove_file(base.join("previous")).is_ok() { cleared.push("previous"); }
    if cleared.iter().any(|pointer| listed(pointer)) {
        let left: Vec<String> = untrusted.iter().filter(|n| !cleared.contains(&n.as_str())).cloned().collect();
        write_untrusted(&base, &left).map_err(|e| e.to_string())?;
    }
    Ok(dir)
}

/// Replace `base/<pointer>` with `value` through a new file renamed over it (never written in place:
/// a handle someone still has on the old file then reaches only that old file).
fn write_pointer(base: &Path, pointer: &str, value: &str) -> std::io::Result<()> {
    for n in 0..20 {
        let temp = base.join(format!("{pointer}.{}-{n}.new", std::process::id()));
        let mut file = match OpenOptions::new().write(true).create_new(true).open(&temp) {
            Ok(file) => file,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        };
        let result = file.write_all(value.as_bytes()).and_then(|_| { drop(file); fs::rename(&temp, base.join(pointer)) });
        if result.is_err() { let _ = fs::remove_file(&temp); }
        return result;
    }
    Err(std::io::Error::new(std::io::ErrorKind::AlreadyExists, format!("{pointer}.*.new")))
}

/// The embedded runtime is already unpacked (install_runtime then only points `current` at it).
fn runtime_installed(root: &Path) -> bool {
    let base = root.join(RUNTIME_DIR);
    runtime_tag().map(|tag| installed_runtime(&base, &tag, &untrusted_entries(&base)).is_some()).unwrap_or(false)
}

/// After the new runtime answered once: keep `current` and `previous`, remove the
/// rest (and staging leftovers, and untrusted entries that are free now). Locked
/// files simply stay for the next start. Nothing while `current` itself is listed
/// (still held since the takeover, see [`install_runtime`]): what it names is not
/// ours, so neither is what it would keep -- the runtime in use could go.
fn prune_runtimes(root: &Path) {
    let base = root.join(RUNTIME_DIR);
    let untrusted = untrusted_entries(&base);
    if untrusted.iter().any(|n| n == "current") { return; }
    let keep: Vec<String> = ["current", "previous"].iter()
        .filter_map(|name| fs::read_to_string(base.join(name)).ok()).map(|t| t.trim().to_string())
        .filter(|name| !untrusted.contains(name)).collect();
    let Ok(entries) = fs::read_dir(&base) else { return; };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if entry.path().is_dir() && !keep.contains(&name) { let _ = fs::remove_dir_all(entry.path()); }
        else if untrusted.contains(&name) { let _ = fs::remove_file(entry.path()); }
    }
    if untrusted.is_empty() { return; }
    let left: Vec<String> = untrusted.iter().filter(|name| fs::symlink_metadata(base.join(name)).is_ok()).cloned().collect();
    if left != untrusted { let _ = write_untrusted(&base, &left); }
}

fn ensure_uv(root: &Path) -> Result<PathBuf, String> {
    let executable = root.join(UV_BIN);
    if !executable.is_file() {
        fs::create_dir_all(root.join("tools")).map_err(|e| e.to_string())?;
        let mut archive = zip::ZipArchive::new(Cursor::new(PAYLOAD)).map_err(|e| e.to_string())?;
        let mut entry = archive.by_name(UV_BIN).map_err(|e| e.to_string())?;
        std::io::copy(&mut entry, &mut fs::File::create(&executable).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&executable, fs::Permissions::from_mode(0o755)).map_err(|e| e.to_string())?;
        }
    }
    Ok(executable)
}

/// Point uv at the Python and package cache an offline package carries in
/// `tools` (runtime layout) so it never goes online for them. True when the
/// cache is there, i.e. uv may run with `UV_OFFLINE`.
fn bundled_uv_env(command: &mut Command, tools: &Path) -> bool {
    if tools.join("python").is_dir() {
        command.env("UV_PYTHON_INSTALL_DIR", tools.join("python")).env("UV_PYTHON_PREFERENCE", "managed");
    }
    let cache = tools.join("uv-cache");
    if cache.is_dir() { command.env("UV_CACHE_DIR", &cache); }
    cache.is_dir()
}

/// The install selection of a `uv run ...` service command (flags that also
/// choose what `uv sync` installs), or None when it is not `uv run`. Same rule
/// as `sync_flags` in scripts/offline_runtime.py, which fills the cache.
fn sync_flags(command: &[String]) -> Option<Vec<String>> {
    let program = Path::new(command.first()?).file_stem()?.to_str()?;
    if program != "uv" || command.get(1).map(String::as_str) != Some("run") { return None; }
    let mut flags = Vec::new();
    let mut rest = command[2..].iter().peekable();
    while let Some(flag) = rest.next_if(|value| value.starts_with("--")) {
        match flag.as_str() {
            "--extra" | "--group" | "--only-group" | "--no-group" => {
                if let Some(value) = rest.next() { flags.push(flag.clone()); flags.push(value.clone()); }
            }
            "--no-dev" | "--all-extras" | "--all-groups" | "--no-default-groups" => flags.push(flag.clone()),
            "--python" | "--project" | "--directory" | "--with" | "--package" => { rest.next(); }
            _ => {}
        }
    }
    Some(flags)
}

/// What a shipped runtime's sync adds to a service's own selection: no development groups (the
/// bundled cache holds none: scripts/offline_runtime.py `no_dev`) and the bytecode compiled at install,
/// so the first start after an install or update does not compile every module on import (on Linux
/// the core then answers in 1.7 s instead of 4.4 s, the device plugin in 2.4 s instead of 5.2 s).
fn shipped_sync(flags: &[String]) -> Vec<String> {
    let mut all = flags.to_vec();
    if !all.iter().any(|flag| flag == "--no-dev") { all.push("--no-dev".into()); }
    all.push("--compile-bytecode".into());
    all
}

/// (label, project, sync flags) of every Python environment a runtime needs:
/// the manager itself, then each builtin plugin that starts with `uv run`.
fn runtime_projects(dir: &Path) -> Vec<(String, PathBuf, Vec<String>)> {
    let mut found = vec![("agent-nexus".to_string(), dir.to_path_buf(), Vec::new())];
    let mut specs: Vec<PathBuf> = fs::read_dir(dir.join("builtins")).map(|entries| entries.flatten()
        .map(|entry| entry.path().join("mcp-service.json")).filter(|path| path.is_file()).collect())
        .unwrap_or_default();
    specs.sort();
    for spec in specs {
        let Ok(text) = fs::read_to_string(&spec) else { continue; };
        let Ok(service) = serde_json::from_str::<Value>(text.trim_start_matches('\u{feff}')) else { continue; };
        let command: Vec<String> = service.get("command").and_then(Value::as_array)
            .map(|items| items.iter().filter_map(|item| item.as_str().map(String::from)).collect()).unwrap_or_default();
        let Some(flags) = sync_flags(&command) else { continue; };
        let Some(base) = spec.parent() else { continue; };
        let project = base.join(service.get("cwd").and_then(Value::as_str).unwrap_or("."));
        if project.join("pyproject.toml").is_file() && project.join("uv.lock").is_file() {
            let label = base.file_name().map(|name| name.to_string_lossy().to_string()).unwrap_or_default();
            found.push((label, project, flags));
        }
    }
    found
}

fn say(line: &str) {
    // The installer shows this in its details list (nsExec::ExecToLog). Without a
    // console the handle is invalid and the write is simply dropped.
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

/// `--prepare-runtime`, run by the installer after it copied the files (section
/// 9.7): unpack the embedded runtime and build every Python environment now, from
/// the bundled interpreter and package cache, so opening Agent Nexus after an
/// install or update starts at once. Startup still repairs anything left over.
fn prepare_runtime() -> Result<(), String> {
    let root = shutdown_root()?;
    fs::create_dir_all(&root).map_err(|e| format!("无法创建数据目录 {}：{e}", root.display()))?;
    if source_project(&root).is_some() {
        say(&format!("{} 是开发目录，不需要准备运行环境", root.display()));
        return Ok(());
    }
    say(&format!("正在释放运行环境到 {}…", root.join(RUNTIME_DIR).display()));
    let dir = install_runtime(&root)?;
    let tag = runtime_tag()?;
    if fs::read_to_string(dir.join(ENV_READY_MARKER)).ok().as_deref() == Some(tag.as_str()) {
        say("运行环境已就绪");
        return Ok(());
    }
    let uv = ensure_uv(&dir)?;
    let tools = dir.join("tools");
    for (label, project, flags) in runtime_projects(&dir) {
        say(&format!("正在安装 {label} 的 Python 依赖…"));
        let mut command = Command::new(&uv);
        command.args(["sync", "--frozen", "--python", PYTHON_VERSION, "--project"]).arg(&project).args(shipped_sync(&flags))
            .current_dir(&project).env_remove("VIRTUAL_ENV").env_remove("UV_PROJECT_ENVIRONMENT")
            .stdin(Stdio::null());
        if bundled_uv_env(&mut command, &tools) { command.env("UV_OFFLINE", "1"); }
        quiet(&mut command);
        let output = command.output().map_err(|e| format!("无法运行 uv：{e}"))?;
        if !output.status.success() {
            let detail = String::from_utf8_lossy(&output.stderr);
            let last: Vec<&str> = detail.lines().rev().take(12).collect();
            return Err(format!("{label} 的依赖安装失败（{}）：\n{}", output.status,
                               last.into_iter().rev().collect::<Vec<_>>().join("\n")));
        }
    }
    fs::write(dir.join(ENV_READY_MARKER), &tag).map_err(|e| e.to_string())?;
    note_startup_log(&root, &format!("runtime {tag} prepared by the installer"));
    say("运行环境已就绪");
    Ok(())
}

pub(crate) fn quiet(command: &mut Command) {
    #[cfg(target_os = "windows")]
    command.creation_flags(CREATE_NO_WINDOW);
    #[cfg(not(target_os = "windows"))]
    let _ = command;
}

fn project(root: &Path) -> Result<PathBuf, String> {
    ["", "agent-nexus", "mcp-manager"].iter().map(|sub| if sub.is_empty() { root.to_path_buf() } else { root.join(sub) })
        .find(|dir| dir.join("pyproject.toml").is_file())
        .ok_or_else(|| "找不到 client 程序文件；请使用重新构建的完整 exe 或 client 包".into())
}

/// Module and console script of the runtime in `project`: agent-nexus, or a
/// legacy mcpm runtime found in a development root.
fn entry_point(project: &Path) -> (&'static str, &'static str) {
    if project.join("agent_nexus/cli.py").is_file() || !project.join("mcpm/cli.py").is_file() { ("agent_nexus.cli", "anx") }
    else { ("mcpm.cli", "mcpm") }
}

/// Start the core from `project`. A start never syncs dependencies when the environment is usable:
/// with `trust` and an environment `--prepare-runtime` built for this runtime ([`env_prepared`]) its
/// interpreter starts at once; otherwise one Python start checks that the `.venv` imports the core
/// (0.5-2 s), and only a missing or broken one goes through `uv run` (which builds it: the "Creating
/// virtual environment ... Installed N packages" of a start the installer did not prepare).
fn spawn_manager(root: &Path, project: &Path, uv: &Path, log: &Path, service: bool, trust: bool)
    -> Result<(Child, CoreEnv), String> {
    let project = project.to_path_buf();
    let (module, script) = entry_point(&project);
    let python = project.join(VENV_PYTHON);
    let env = if trust && env_prepared(&project) { CoreEnv::Prepared } else {
        let mut check = Command::new(&python);
        check.args(["-c", &format!("import {module}, mcpkit, pystray, uvicorn")]).current_dir(&project)
            .env("ANX_ROOT", root).env("MCPM_ROOT", root);
        quiet(&mut check);
        let usable = python.is_file() && check.output().map(|result| result.status.success()).unwrap_or(false);
        if usable { CoreEnv::Checked } else { CoreEnv::Build }
    };
    let mut command = if env != CoreEnv::Build {
        let mut value = Command::new(python);
        value.args(["-m", module]);
        value
    } else {
        note_startup_log(root, &format!("{} has no usable Python environment; uv builds it now", project.display()));
        let mut value = Command::new(uv);
        value.arg("run").args(fallback_run_flags(root, &project));
        value.arg("--project").arg(&project).arg(script);
        value
    };
    command.arg("--root").arg(root).arg("serve");
    // macOS: the shell's own tray stands in for the manager's (pystray updates its menu from a
    // worker thread, which AppKit kills with a main-thread assertion), with the status dot.
    if !service && !cfg!(target_os = "macos") { command.arg("--tray"); }
    let output = OpenOptions::new().create(true).append(true).open(log).map_err(|e| e.to_string())?;
    // An offline package ships its Python and package cache; uv must not go online for them.
    // They live in the runtime (versioned layout) or the root (portable layout): [`runtime_tools`].
    let tools = runtime_tools(root, &project);
    bundled_uv_env(&mut command, &tools);
    // Both spellings: a legacy runtime only reads MCPM_*; agent-nexus prefers ANX_*.
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    command.current_dir(root).env("ANX_ROOT", root).env("MCPM_ROOT", root).env("PYTHONUNBUFFERED", "1").env("PYTHONUTF8", "1")
        .env("PATH", format!("{}{PATH_SEPARATOR}{}", tools.display(), env::var("PATH").unwrap_or_default()));
    if service {
        // The system service: no window of its own; the core updates the installation itself.
        command.env("ANX_SYSTEM_SERVICE", "1").env("ANX_GUI_EXE", &exe);
    } else {
        command.env("ANX_DESKTOP_APP", &exe).env("MCPM_DESKTOP_APP", &exe);
    }
    command
        .stdin(Stdio::null()).stdout(Stdio::from(output.try_clone().map_err(|e| e.to_string())?)).stderr(Stdio::from(output));
    quiet(&mut command);
    command.spawn().map(|child| (child, env)).map_err(|e| format!("无法启动运行环境：{e}"))
}

/// The flags of the `uv run` that builds the core's environment when no usable one is there. A
/// versioned runtime installs exactly its lock as --prepare-runtime does (no dev groups, bytecode
/// compiled while it builds), and so does a package that ships the offline cache; a development
/// checkout may still re-lock and keeps its dev groups.
fn fallback_run_flags(root: &Path, project: &Path) -> Vec<String> {
    let mut flags = vec!["--python".to_string(), PYTHON_VERSION.to_string()];
    let versioned = project.join(COMPLETE_MARKER).is_file();
    if versioned { flags.push("--frozen".into()); }
    if versioned || shipped_cache(root, project) { flags.extend(shipped_sync(&[])); }
    flags
}

/// The `tools` folder (bundled CPython, uv cache) a core started from `project` uses: the runtime's
/// own (versioned layout) or the root's (portable layout), the latter only while nothing in it is
/// untrusted (system.rs `secure_runtime_dirs`).
fn runtime_tools(root: &Path, project: &Path) -> PathBuf {
    let fallback = root.join("tools");
    if project.join("tools").is_dir() || !untrusted_entries(&fallback).is_empty() { project.join("tools") } else { fallback }
}

/// Whether the core started from `project` comes with the offline package cache, i.e. is a shipped
/// package whose cache only holds the no-dev selection.
fn shipped_cache(root: &Path, project: &Path) -> bool {
    runtime_tools(root, project).join("uv-cache").is_dir()
}

/// The prepared interpreter ended before the core answered: start it once more through the import
/// check. When that check fails too, `.anx-env-ready` is dropped, so later starts check again and the
/// next `--prepare-runtime` rebuilds the environment instead of trusting it.
fn respawn_checked(root: &Path, project: &Path, uv: &Path, log: &Path, service: bool) -> Result<(Child, CoreEnv), String> {
    let (child, env) = spawn_manager(root, project, uv, log, service, false)?;
    if env == CoreEnv::Build { let _ = fs::remove_file(project.join(ENV_READY_MARKER)); }
    Ok((child, env))
}

fn tail(log: &Path) -> String {
    let text = fs::read(log).map(|value| String::from_utf8_lossy(&value).to_string()).unwrap_or_default();
    let lines: Vec<&str> = text.lines().rev().take(45).collect();
    lines.into_iter().rev().collect::<Vec<_>>().join("\n")
}

/// One startup-page update (`building`: a Python environment is being built). The page shows it in
/// its loading or full view ([`startup_detail`]); the window opens with it only once this start is
/// known not to answer at once ([`StartupView`]).
fn progress(app: &AppHandle, stage: usize, message: &str, root: Option<&Path>, logs: &str, error: bool, elapsed: u64,
            building: bool) {
    let payload = json!({"stage":stage,"message":message,"root":root.map(|p|p.display().to_string()),
        "logs":logs,"error":error,"elapsed":elapsed,"detail":startup_detail(stage, error, elapsed, building)});
    console_window::startup_payload(app, payload);
    if app.state::<StartupState>().view.lock().unwrap().progress(error) { console_window::open(app, Target::Startup); }
}

/// The core did not answer the first ping: from here on the startup page is what the window shows,
/// and a window the owner asked for opens on it now, on its animated loading view from the first frame
/// (never a blank page; the window is painted the page's background before it loads), not only after
/// the runtime is unpacked, autostart set up and the core spawned.
fn probed(app: &AppHandle, root: &Path) {
    app.state::<StartupState>().view.lock().unwrap().probed = true;
    progress(app, 0, "正在启动 Agent Nexus…", Some(root), "", false, 0, false);
}

/// How often a starting core is pinged: it is shown the moment it answers, not up to a second later.
const POLL: Duration = Duration::from_millis(200);
/// The startup page is updated about once a second (by the clock: a refused ping on Windows takes
/// [`PING_CONNECT`] on top of [`POLL`]), and whenever the stage changes.
const PAGE_UPDATE: Duration = Duration::from_secs(1);

/// Whether the startup page is due an update (`changed`: the stage changed); records it when it is.
fn update_due(last: &mut Option<Instant>, changed: bool) -> bool {
    let due = changed || last.is_none_or(|at| at.elapsed() >= PAGE_UPDATE);
    if due { *last = Some(Instant::now()); }
    due
}

/// The startup stage the log tail shows (`building`: uv is building the environment). Only a uv
/// build reports stage 3 (installing): a prepared or checked environment runs the core without uv, so
/// "Installing"/"Downloading" in its own output (a plugin being installed) is not a dependency sync.
fn log_stage(logs: &str, building: bool) -> usize {
    if logs.contains("started (pid") || logs.contains("agent-nexus console:") || logs.contains("mcpm console:") { 4 }
    else if building && ["Installing", "Installed", "Building", "Downloading"].iter().any(|word| logs.contains(word)) { 3 }
    else { 2 }
}

/// The installed root's runtime (unpacked when needed), autostart, and the active-root record: the
/// project the core runs from and whether it is a versioned runtime. `show`: report the unpacking on
/// the startup page (not when the console already shows a core that answered).
fn prepare_root(app: &AppHandle, root: &Path, started: Instant, show: bool) -> Result<(PathBuf, bool), String> {
    record_active_root(root);
    let (project, versioned) = match source_project(root) {
        Some(project) => (project, false),
        None => {
            if show && !runtime_installed(root) {
                progress(app, 1, "正在释放随程序携带的运行环境…", Some(root), "", false, started.elapsed().as_secs(), false);
            }
            (install_runtime(root)?, true)
        }
    };
    // Autostart is set up for installed roots; a development checkout or a
    // portable client folder is left alone.
    if versioned {
        if let Err(error) = autostart::on_start(&autostart::exe(), root) {
            note_startup_log(root, &format!("autostart could not be set up: {error}"));
        }
    }
    Ok((project, versioned))
}

fn bootstrap(app: AppHandle, override_url: Option<Url>) {
    if app.state::<StartupState>().connected.load(Ordering::SeqCst) { return; }
    if app.state::<StartupState>().starting.swap(true, Ordering::SeqCst) { return; }
    app.state::<StartupState>().view.lock().unwrap().probed = false;
    thread::spawn(move || {
        let started = Instant::now();
        let result: Result<(), String> = (|| {
            progress(&app, 0, "正在查找配置…", None, "", false, 0, false);
            let root = resolve_root()?;
            fs::create_dir_all(&root).map_err(|e| format!("无法创建数据目录 {}：{e}", root.display()))?;
            *app.state::<StartupState>().root.lock().unwrap() = Some(root.clone());
            // A core that already answers (the service's, or one this user's shell started before) is
            // shown at once: no startup page, nothing unpacked or checked before it.
            let mut target = None;
            if has_config(&root) || crate::system::system_mode() {
                let url = override_url.clone().map_or_else(|| configured_url(&root), Ok)?;
                *app.state::<StartupState>().target.lock().unwrap() = url.to_string();
                target = Some(url);
            }
            let answered = target.as_ref().and_then(ping);
            if answered.is_none() { probed(&app, &root); }
            if crate::system::system_mode() {
                // Installed for all users: the core is the Windows service; this window only shows it.
                let target = target.expect("system mode always has a target");
                if let Some(info) = answered { ready(&app, &target, info); return Ok(()); }
                let mut last = None;
                loop {
                    if app.state::<StartupState>().quit.load(Ordering::SeqCst) { return Ok(()); }
                    if let Some(info) = ping(&target) { ready(&app, &target, info); return Ok(()); }
                    let waited = started.elapsed().as_secs();
                    if waited > 90 {
                        return Err("Agent Nexus 核心服务没有响应。请在“服务”里启动 Agent Nexus，或重新安装。".into());
                    }
                    let message = if waited >= SLOW_START_S { "正在等待 Agent Nexus 核心服务（服务可能正在准备运行环境）…" }
                        else { "正在连接 Agent Nexus 核心服务…" };
                    if update_due(&mut last, false) { progress(&app, 4, message, Some(&root), "", false, waited, false); }
                    thread::sleep(POLL);
                }
            }
            if let (Some(target), Some(info)) = (&target, answered) {
                // The console is up; unpacking a new version's runtime, autostart and PATH happen behind
                // it, in their own thread, so this start is over now: a core that dies meanwhile is
                // restarted by the watchdog (it would find `starting` still set and do nothing).
                ready(&app, target, info);
                let app = app.clone();
                thread::spawn(move || match prepare_root(&app, &root, started, false) {
                    Ok((_, versioned)) => if versioned { crate::cli_path::refresh(); },  // anx on PATH (cli_path.rs)
                    Err(error) => note_startup_log(&root, &format!("after the console opened: {error}")),
                });
                return Ok(());
            }
            let (project, versioned) = prepare_root(&app, &root, started, true)?;
            // A first start has its configuration only now (install_runtime copies the bundled one).
            let target = match target { Some(target) => target, None => {
                let url = override_url.unwrap_or(configured_url(&root)?);
                *app.state::<StartupState>().target.lock().unwrap() = url.to_string();
                url
            } };
            if let Some(info) = ping(&target) {
                ready(&app, &target, info);
                if versioned { thread::spawn(crate::cli_path::refresh); }
                return Ok(());
            }
            let uv = ensure_uv(&project)?;
            let log = root.join(STARTUP_LOG);
            // The previous runs' output is the only record of how they ended.
            rotate_startup_log(&log)?;
            let state = app.state::<StartupState>();
            let mut process_slot = state.bootstrap_pid.lock().unwrap();
            if app.state::<StartupState>().quit.load(Ordering::SeqCst) { return Ok(()); }
            let (mut child, mut env) = spawn_manager(&root, &project, &uv, &log, false, true)?;
            *process_slot = Some(child.id());
            drop(process_slot);
            let (mut last, mut shown) = (None, usize::MAX);
            loop {
                if app.state::<StartupState>().quit.load(Ordering::SeqCst) {
                    kill_tree(child.id()); return Ok(());
                }
                if let Some(info) = ping(&target) {
                    ready(&app, &target, info);
                    *app.state::<StartupState>().bootstrap_pid.lock().unwrap() = None;
                    if versioned { prune_runtimes(&root); thread::spawn(crate::cli_path::refresh); }
                    return Ok(());
                }
                let logs = tail(&log);
                let building = env == CoreEnv::Build;
                let stage = log_stage(&logs, building);
                let message = match stage {
                    4 => "正在启动 MCP 服务和控制台…", 3 => "正在安装所需依赖…",
                    _ if building => "正在准备 Python 运行环境…", _ => "正在启动 Agent Nexus…",
                };
                if update_due(&mut last, stage != shown) {
                    progress(&app, stage, message, Some(&root), &logs, false, started.elapsed().as_secs(), building);
                    shown = stage;
                }
                if let Some(exit) = child.try_wait().map_err(|e| e.to_string())? {
                    if env == CoreEnv::Prepared {
                        // The prepared interpreter ended before answering: once more through the import check.
                        note_startup_log(&root, &format!("core ended before answering ({exit}); checking its environment"));
                        let mut process_slot = state.bootstrap_pid.lock().unwrap();
                        if app.state::<StartupState>().quit.load(Ordering::SeqCst) { return Ok(()); }
                        (child, env) = respawn_checked(&root, &project, &uv, &log, false)?;
                        *process_slot = Some(child.id());
                        continue;
                    }
                    *app.state::<StartupState>().bootstrap_pid.lock().unwrap() = None;
                    return Err(format!("启动进程已退出（{exit}）。请查看下方启动日志。\n{logs}"));
                }
                thread::sleep(POLL);
            }
        })();
        if let Err(error) = result {
            let root = app.state::<StartupState>().root.lock().unwrap().clone();
            progress(&app, 0, "启动失败", root.as_deref(), &error, true, started.elapsed().as_secs(), false);
        }
        app.state::<StartupState>().starting.store(false, Ordering::SeqCst);
    });
}

// -- the tray's status dot when the core is the system service ----------------------------
// (Per user, the core's own pystray tray draws it: agent_nexus/tray.py. The service's core runs
// in session 0 where nobody sees a tray, so this window draws the same dot from the console API.)

const DOT_OK: [u8; 3] = [34, 197, 94];
const DOT_WARN: [u8; 3] = [245, 158, 11];
const DOT_BAD: [u8; 3] = [239, 68, 68];
const DOT_OFFLINE: [u8; 3] = [148, 163, 184];
const BADGE_UPDATE: [u8; 3] = [249, 115, 22];
const PROBLEMS: [&str; 4] = ["crashed", "conflict", "invalid", "unhealthy"];

/// (dot colour, update available, tooltip) from the core's console API.
fn system_status(target: &Url) -> ([u8; 3], bool, String) {
    let cloud = http(target, "GET", "/api/cloud").map(|(_, v)| v).unwrap_or(Value::Null);
    let connected = cloud.get("state").and_then(Value::as_str) == Some("connected");
    let services = http(target, "GET", "/api/services").map(|(_, v)| v).unwrap_or(Value::Null);
    let mut broken = Vec::new();
    let mut warn = false;
    for service in services.get("services").and_then(Value::as_array).cloned().unwrap_or_default() {
        let status = service.get("status").and_then(Value::as_str).unwrap_or("");
        let observed = service.get("kind").and_then(Value::as_str) == Some("observe");
        if PROBLEMS.contains(&status) {
            if observed { warn = true; } else {
                broken.push(service.get("name").and_then(Value::as_str).unwrap_or("?").to_string());
            }
        } else if status == "starting" { warn = true; }
    }
    let update = http(target, "GET", "/api/app/update").map(|(_, v)| v).unwrap_or(Value::Null);
    let available = update.get("available").and_then(Value::as_bool).unwrap_or(false);
    let colour = if !broken.is_empty() { DOT_BAD } else if warn { DOT_WARN } else if connected { DOT_OK } else { DOT_OFFLINE };
    let mut tip = format!("Agent Nexus — {}", if connected { "已连接网关" } else { "未连接网关" });
    if !broken.is_empty() { tip.push_str(&format!("；异常：{}", broken.join("、"))); }
    if available {
        if let Some(version) = update.get("version").and_then(Value::as_str) { tip.push_str(&format!("；可更新到 v{version}")); }
    }
    (colour, available, tip)
}

/// ``base`` with the status dot (bottom-right) and, with an update, an orange badge (top-left).
fn status_icon(base: &tauri::image::Image<'_>, colour: [u8; 3], update: bool) -> tauri::image::Image<'static> {
    let (width, height) = (base.width() as i32, base.height() as i32);
    let mut rgba = base.rgba().to_vec();
    let size = width.min(height);
    let radius = ((size as f32 * 0.2).round() as i32).min((size - 8) / 4).max(2);
    let ring = (size / 24).max(1);
    let mut disc = |cx: i32, cy: i32, r: i32, rgb: [u8; 3]| {
        for y in (cy - r).max(0)..=(cy + r).min(height - 1) {
            for x in (cx - r).max(0)..=(cx + r).min(width - 1) {
                if (x - cx) * (x - cx) + (y - cy) * (y - cy) <= r * r {
                    let index = ((y * width + x) * 4) as usize;
                    rgba[index..index + 4].copy_from_slice(&[rgb[0], rgb[1], rgb[2], 255]);
                }
            }
        }
    };
    let c = size - radius - 2;
    disc(c, c, radius + ring, [255, 255, 255]);
    disc(c, c, radius, colour);
    if update {
        let a = radius + 2;
        disc(a, a, radius + ring, [255, 255, 255]);
        disc(a, a, radius, BADGE_UPDATE);
    }
    tauri::image::Image::new_owned(rgba, width as u32, height as u32)
}

fn show_system_status(app: &AppHandle, target: &Url, last: &mut Option<([u8; 3], bool, String)>) {
    let status = system_status(target);
    if last.as_ref() == Some(&status) { return; }
    *last = Some(status.clone());
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let (Some(tray), Some(base)) = (handle.tray_by_id("startup-tray"), handle.default_window_icon()) else { return; };
        let _ = tray.set_icon(Some(status_icon(base, status.0, status.1)));
        let _ = tray.set_tooltip(Some(status.2.as_str()));
    });
}

fn with_fragment(target: &Url, fragment: Option<String>) -> Url {
    match fragment {
        Some(fragment) => target.join(&fragment).unwrap_or_else(|_| target.clone()),
        None => target.clone(),
    }
}

fn ready(app: &AppHandle, target: &Url, info: Value) {
    app.state::<StartupState>().connected.store(true, Ordering::SeqCst);
    let fragment = app.state::<StartupState>().pending_fragment.lock().unwrap().take();
    // Asked for while starting: the window opens now, on the console (never the startup page first).
    if app.state::<StartupState>().view.lock().unwrap().ready() {
        console_window::open(app, Target::Console(with_fragment(target, fragment)));
    } else {
        console_window::navigate_if_open(app, with_fragment(target, fragment));
    }
    if app.state::<StartupState>().monitoring.swap(true, Ordering::SeqCst) { return; }
    let app = app.clone(); let target = target.clone();
    thread::spawn(move || {
        let mut misses = 0; let mut current = info;
        let (mut tick, mut shown) = (0u32, None);
        // The dot is drawn here when the core has no tray of its own: the system service, and macOS.
        let system = crate::system::system_mode() || cfg!(target_os = "macos");
        loop {
            if app.state::<StartupState>().quit.load(Ordering::SeqCst) { return; }
            if current.get("tray_visible").and_then(Value::as_bool) == Some(true) { hide_startup_tray(&app); }
            if system && tick % 3 == 0 { show_system_status(&app, &target, &mut shown); }
            tick = tick.wrapping_add(1);
            thread::sleep(Duration::from_secs(1));
            if let Some(info) = ping(&target) {
                current = info; misses = 0;
                console_window::recover(&app);  // a window that fell back to the startup page (console_window.rs)
                continue;
            }
            if system && shown.as_ref().map(|s| s.0) != Some(DOT_OFFLINE) {
                show_system_status(&app, &target, &mut shown);  // the core is restarting (an update)
            }
            misses += 1;
            if misses < 4 { continue; }
            misses = 0;
            let Some(root) = app.state::<StartupState>().root.lock().unwrap().clone() else { app.exit(0); return; };
            // The service restarts its own core (updates included); the window just waits for it.
            if crate::system::system_mode() { continue; }
            match manager_fate(&root) {
                // A stalled manager is still the manager; starting a second one
                // would only fight it for its ports.
                ManagerFate::Alive => continue,
                ManagerFate::Requested => { app.exit(0); return; }
                ManagerFate::Died(why) => {
                    if !restart_allowed(&app) {
                        note_startup_log(&root, &format!("manager ended again ({why}); stopped restarting after {RESTART_LIMIT} restarts in 10 minutes"));
                        console_window::open(&app, Target::Startup);
                        progress(&app, 0, "Agent Nexus 反复意外退出，已停止自动重启", Some(&root),
                                 &format!("{why}\n详见 .anx/logs/anx.log 和 anx-faults.log"), true, 0, false);
                        app.state::<StartupState>().monitoring.store(false, Ordering::SeqCst);
                        app.state::<StartupState>().connected.store(false, Ordering::SeqCst);
                        return;
                    }
                    note_startup_log(&root, &format!("manager ended unexpectedly ({why}); restarting it"));
                    let state = app.state::<StartupState>();
                    state.connected.store(false, Ordering::SeqCst);
                    state.monitoring.store(false, Ordering::SeqCst);
                    show_startup_tray(&app);
                    bootstrap(app.clone(), None);
                    return;
                }
            }
        }
    });
}

/// Open (or bring forward) the console window, as the tray's 打开 does (the macOS menu bar, app_menu.rs).
pub fn open_console(app: &AppHandle) { launch(app, &[], false); }

/// One argv, from this process (`primary`) or forwarded by the single-instance
/// plugin from a second `agent-nexus.exe` (section 9.2).
fn launch(app: &AppHandle, args: &[String], primary: bool) {
    let verbs = verbs::parse(args);
    if let Some(op) = &verbs.mac_permissions {
        // The core asks for the remote desktop's macOS permissions (macos.rs): from this app, so the dialog and
        // the 系统设置 entry are Agent Nexus'. A first instance that only ran this ends right after.
        match crate::macos::Op::parse(op) {
            Ok(op) => { crate::macos::perform(op); }
            Err(error) => eprintln!("--mac-permissions: {error}"),
        }
        if primary { app.exit(0); }
        return;
    }
    if verbs.one_shot() {
        let root = match resolve_root() { Ok(root) => root, Err(_) => { if primary { app.exit(1); } return; } };
        if let Some(on) = verbs.set_autostart {
            if let Err(error) = autostart::set(on, &autostart::exe(), &root) {
                note_startup_log(&root, &format!("--set-autostart failed: {error}"));
            }
            if primary && !verbs.check_update && !verbs.apply_update { app.exit(0); }
        }
        if verbs.apply_update { updates::apply(app.clone(), root, primary); }
        else if verbs.check_update { updates::check_now(app.clone(), root, primary); }
        return;
    }
    if verbs.autostart {
        // Login start: tray only. A forwarded --autostart has nothing left to do.
        if primary { bootstrap(app.clone(), None); }
        return;
    }
    let fragment = verbs.deep_link.as_deref().and_then(verbs::deep_link_fragment);
    let override_url = args.iter().skip(1).filter_map(|value| value.parse::<Url>().ok()).find(local_url);
    if app.state::<StartupState>().connected.load(Ordering::SeqCst) {
        let configured = app.state::<StartupState>().target.lock().unwrap().parse::<Url>().ok();
        if let Some(target) = override_url.or(configured) {
            console_window::open(app, Target::Console(with_fragment(&target, fragment)));
        }
        return;
    }
    if fragment.is_some() { *app.state::<StartupState>().pending_fragment.lock().unwrap() = fragment; }
    // The window opens once bootstrap knows what it shows (StartupView): the console when the core
    // already answers, the startup page only when it does not yet. This start already known slow
    // (a login start still bringing the core up): the startup page at once.
    if app.state::<StartupState>().view.lock().unwrap().want() { console_window::open(app, Target::Startup); }
    // A fast bootstrap may complete between the first connected check and asking for the window.
    if app.state::<StartupState>().connected.load(Ordering::SeqCst) {
        app.state::<StartupState>().view.lock().unwrap().wanted = false;
        let configured = app.state::<StartupState>().target.lock().unwrap().parse::<Url>().ok();
        if let Some(target) = override_url.or(configured) {
            let pending = app.state::<StartupState>().pending_fragment.lock().unwrap().take();
            console_window::open(app, Target::Console(with_fragment(&target, pending)));
        }
        return;
    }
    bootstrap(app.clone(), override_url);
}

/// The updater stops the manager on purpose; the watchdog must neither restart
/// it nor end the shell meanwhile.
pub(crate) fn suspend_watchdog(app: &AppHandle) {
    app.state::<StartupState>().quit.store(true, Ordering::SeqCst);
}

/// An update failed after the clean stop: bring the manager back.
pub(crate) fn resume_watchdog(app: &AppHandle) {
    let state = app.state::<StartupState>();
    state.quit.store(false, Ordering::SeqCst);
    state.connected.store(false, Ordering::SeqCst);
    state.monitoring.store(false, Ordering::SeqCst);
    show_startup_tray(app);
    bootstrap(app.clone(), None);
}

/// The data directory (the root bootstrap found, or would find): 文件 → 打开数据目录, 帮助 → 打开日志目录.
pub(crate) fn data_root(app: &AppHandle) -> Option<PathBuf> {
    app.state::<StartupState>().root.lock().unwrap().clone().or_else(|| resolve_root().ok())
}

/// The tray's quit, also 文件 → 退出 Agent Nexus in the window bar (window_shell.rs).
pub(crate) fn quit(app: &AppHandle) {
    app.state::<StartupState>().quit.store(true, Ordering::SeqCst);
    if crate::system::system_mode() { app.exit(0); return; }  // the window only; the service keeps the core
    let text = app.state::<StartupState>().target.lock().unwrap().clone();
    if let Ok(url) = text.parse::<Url>() { let _ = http(&url, "POST", "/api/manager/shutdown"); }
    if !app.state::<StartupState>().connected.load(Ordering::SeqCst) {
        if let Some(pid) = *app.state::<StartupState>().bootstrap_pid.lock().unwrap() { kill_tree(pid); }
    }
    app.exit(0);
}

/// Tray icons belong to the thread that created them. Dropping one elsewhere
/// deletes the icon but cannot destroy its hidden window, and that orphaned
/// window re-adds the icon when Explorer rebuilds the taskbar (an Explorer
/// restart, or a remote desktop reconnect at another resolution): the second
/// icon beside the manager's own. Both changes therefore run on the main thread.
fn hide_startup_tray(app: &AppHandle) {
    if app.tray_by_id("startup-tray").is_none() { return; }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || { drop(handle.remove_tray_by_id("startup-tray")); });
}

fn show_startup_tray(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if handle.tray_by_id("startup-tray").is_none() { let _ = startup_tray(&handle); }
    });
}

fn startup_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "打开 Agent Nexus / 重试启动", true, None::<&str>)?;
    let label = if crate::system::system_mode() { "退出界面（核心服务继续运行）" } else { "退出管理器并停止所有服务" };
    let exit = MenuItem::with_id(app, "quit", label, true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &exit])?;
    TrayIconBuilder::with_id("startup-tray").icon(app.default_window_icon().unwrap().clone())
        .tooltip("Agent Nexus — 正在准备启动").menu(&menu).show_menu_on_left_click(cfg!(target_os = "macos"))
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open" => launch(app, &[], false), "quit" => quit(app), _ => () })
        .on_tray_icon_event(|tray, event| { if let TrayIconEvent::DoubleClick { .. } = event { launch(tray.app_handle(), &[], false); } })
        .build(app)?;
    Ok(())
}

pub fn run() {
    let args: Vec<String> = env::args().collect();
    // System mode verbs (system.rs, service.rs): never forwarded to a running window.
    #[cfg(target_os = "windows")]
    if args.iter().any(|value| value == "--service") {
        if let Err(error) = crate::service::run() { eprintln!("{error}"); std::process::exit(1); }
        return;
    }
    if args.iter().any(|value| value == "--setup-system") {
        let code = match crate::system::setup() { Ok(()) => 0, Err(error) => { say(&format!("--setup-system: {error}")); 1 } };
        std::process::exit(code);
    }
    if args.iter().any(|value| value == "--remove-system") {
        crate::system::remove();
        std::process::exit(0);
    }
    if args.iter().any(|value| value == "--stop-service") {
        crate::system::stop_service();
        std::process::exit(0);
    }
    if args.iter().any(|value| value == "--prepare-runtime") {
        if let Some(root) = verbs::parse(&args).root {
            let root = if root.is_absolute() { root } else { env::current_dir().map(|cwd| cwd.join(&root)).unwrap_or(root) };
            let _ = ROOT_ARG.set(root);
        }
        let code = match prepare_runtime() {
            Ok(()) => 0,
            Err(error) => { say(&format!("运行环境未能全部准备好，首次打开时会自动补全：{error}")); 1 }
        };
        std::process::exit(code);
    }
    if let Some(index) = args.iter().position(|value| value == "--bootstrap-only") {
        let result = args.get(index + 1).ok_or_else(|| "missing output directory".to_string()).and_then(|path| extract_runtime(Path::new(path)));
        if result.is_err() { std::process::exit(1); } return;
    }
    let parsed = verbs::parse(&args);
    if let Some(root) = &parsed.root {
        let root = if root.is_absolute() { root.clone() } else { env::current_dir().map(|cwd| cwd.join(root)).unwrap_or_else(|_| root.clone()) };
        let _ = ROOT_ARG.set(root);
    }
    if args.iter().any(|value| value == "--install-cli") {
        // The installer, after the runtime is prepared (both install modes, and after every update): `anx` for
        // the owner's own terminals in <install dir>\bin, appended to PATH (cli_path.rs). Never fails the install.
        std::process::exit(if crate::cli_path::install() == 0 { 0 } else { 2 });
    }
    if let Some(add) = args.iter().find_map(|value| match value.as_str() {
        "--allow-firewall" => Some(true), "--remove-firewall" => Some(false), _ => None }) {
        // 设置 › 允许 P2P 通过防火墙 (per-user install; the core starts this through UAC): the inbound rule for
        // <root>\tools\p2p\muxi-p2p-agent.exe (firewall.rs). Never forwarded to a running window.
        let code = match resolve_root() { Ok(root) => crate::firewall::verb(&root, add), Err(error) => { eprintln!("{error}"); 1 } };
        std::process::exit(code);
    }
    if args.iter().any(|value| value == "--has-firewall-rule") {
        // The per-user uninstaller: exit 0 when some inbound rule names <root>\tools\p2p\muxi-p2p-agent.exe, so
        // it offers --remove-firewall (UAC) only then. Read only.
        std::process::exit(match resolve_root() { Ok(root) if crate::firewall::has_rule(&root) => 0, _ => 1 });
    }
    if args.iter().any(|value| value == "--remove-cli") {
        crate::cli_path::remove();
        std::process::exit(0);
    }
    if args.iter().any(|value| value == "--unlink-mcp") {
        // The uninstaller, before the service / manager stops: the running core removes the agent-nexus entries
        // it wrote into the CLIs' own config, as each CLI's user (docs/design.md "本机 MCP"). Never fails the
        // uninstall: a core that is not running leaves the entries (`anx mcp unlink --all` removes them later).
        if let Ok(root) = shutdown_root() {
            if let Ok(url) = configured_url(&root) {
                if ping(&url).is_some() {
                    let answered = http_with(&url, "POST", "/api/mcp/local/unlink", 120).map(|(status, _)| status);
                    say(&format!("unlink-mcp: HTTP {}", answered.map(|s| s.to_string()).unwrap_or_else(|| "-".into())));
                }
            }
        }
        std::process::exit(0);
    }
    if parsed.shutdown_manager {
        // Runs in this process, never forwarded: the installer waits for it.
        let code = match shutdown_root() {
            Ok(root) => crate::shutdown::run(&root, Duration::from_secs(parsed.timeout_s)),
            Err(error) => { eprintln!("shutdown-manager: {error}"); 0 }
        };
        std::process::exit(code);
    }
    // Plugin order (section 9.1): single instance first, so a second process
    // forwards its argv before any other plugin acts on it.
    let builder = tauri::Builder::default();
    // macOS: the console's menus in the system menu bar (app_menu.rs, docs/design.md §9.9). Windows and Linux draw
    // them in the page and keep no native menu.
    #[cfg(target_os = "macos")]
    let builder = builder.menu(crate::app_menu::build)
        .on_menu_event(|app, event| crate::app_menu::on_event(app, event.id().as_ref()));
    let app = builder.manage(StartupState::default()).manage(ConsoleWindowState::with_chrome(crate::window_shell::chrome()))
        .manage(crate::window_shell::ConsoleAcl::default())
        .invoke_handler(tauri::generate_handler![crate::window_shell::window_shell, crate::macos::macos_permissions])
        .plugin(tauri_plugin_single_instance::init(|app, args, _| launch(app, &args, false)))
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_autostart::init(tauri_plugin_autostart::MacosLauncher::LaunchAgent, Some(vec!["--autostart"])))
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .setup(move |app| {
            let args = env::args().collect::<Vec<_>>();
            if verbs::parse(&args).one_shot() { launch(app.handle(), &args, true); return Ok(()); }
            startup_tray(app.handle())?;
            // Installed for all users, the core updates the installation itself (linux_update.py).
            if !crate::system::system_mode() {
                if let Ok(root) = resolve_root() { updates::schedule(app.handle().clone(), root); }
            }
            launch(app.handle(), &args, true);
            Ok(())
        })
        .build(tauri::generate_context!()).expect("无法创建 Agent Nexus 桌面窗口");
    app.run(|app, event| {
        console_window::handle_event(app, &event, app.state::<StartupState>().quit.load(Ordering::SeqCst));
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_stamps_are_civil_dates() {
        assert_eq!(stamp_of(0), "1970-01-01T00:00:00Z");
        assert_eq!(stamp_of(951_782_400), "2000-02-29T00:00:00Z");
        assert_eq!(stamp_of(1_796_041_845), "2026-11-30T12:30:45Z");
    }

    #[test]
    fn the_startup_log_keeps_two_older_runs() {
        let base = env::temp_dir().join(format!("anx-rotate-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let log = base.join("logs").join("startup.log");
        for run in ["one", "two", "three"] {
            rotate_startup_log(&log).unwrap();
            fs::write(&log, run).unwrap();
        }
        rotate_startup_log(&log).unwrap();
        assert_eq!(fs::read_to_string(&log).unwrap(), "");
        assert_eq!(fs::read_to_string(log.with_extension("log.1")).unwrap(), "three");
        assert_eq!(fs::read_to_string(log.with_extension("log.2")).unwrap(), "two");
        assert!(!base.join("logs").join("startup.log.3").exists());
        let _ = fs::remove_dir_all(base);
    }

    fn state_root(name: &str, state: Option<Value>) -> PathBuf {
        let root = env::temp_dir().join(format!("anx-fate-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join(".anx/run")).unwrap();
        if let Some(state) = state {
            fs::write(root.join(STATE_FILES[0]), state.to_string()).unwrap();
        }
        root
    }

    #[test]
    fn a_legacy_runtime_state_file_is_still_read() {
        let root = env::temp_dir().join(format!("anx-fate-legacy-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join(".mcp-manager/run")).unwrap();
        fs::write(root.join(STATE_FILES[1]), json!({"pid": 1, "state": "exited", "requested": true}).to_string()).unwrap();
        assert_eq!(manager_fate(&root), ManagerFate::Requested);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn find_root_accepts_both_config_names() {
        let base = env::temp_dir().join(format!("anx-find-root-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let new_root = base.join("new"); let old_root = base.join("old"); let both = base.join("both");
        for dir in [&new_root, &old_root, &both] { fs::create_dir_all(dir.join("deep/er")).unwrap(); }
        fs::write(new_root.join("agent-nexus.json"), r#"{"manager":{"port":8501}}"#).unwrap();
        fs::write(old_root.join("mcp-manager.json"), r#"{"manager":{"port":8502}}"#).unwrap();
        fs::write(both.join("agent-nexus.json"), r#"{"manager":{"port":8503}}"#).unwrap();
        fs::write(both.join("mcp-manager.json"), r#"{"manager":{"port":8504}}"#).unwrap();
        assert_eq!(root_from_starts(&[new_root.join("deep/er")]), Some(new_root.clone()));
        assert_eq!(root_from_starts(&[old_root.join("deep/er")]), Some(old_root.clone()));
        assert_eq!(root_from_env(Some(old_root.clone().into_os_string())), Some(old_root.clone()));
        assert_eq!(root_from_env(Some(base.join("missing").into_os_string())), None);
        // agent-nexus.json wins when both exist; the legacy file is only a fallback.
        assert_eq!(configured_url(&both).unwrap(), "http://127.0.0.1:8503".parse::<Url>().unwrap());
        assert_eq!(configured_url(&old_root).unwrap(), "http://127.0.0.1:8502".parse::<Url>().unwrap());
        let sibling = base.join("portable"); fs::create_dir_all(sibling.join("agent-nexus-client")).unwrap();
        fs::write(sibling.join("agent-nexus-client/agent-nexus.json"), "{}").unwrap();
        assert_eq!(root_from_starts(&[sibling.clone()]), Some(sibling.join("agent-nexus-client")));
        fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn env_compat_prefers_the_new_name() {
        // Unique names so parallel tests never race on a shared variable.
        let suffix = format!("COMPAT_TEST_{}", std::process::id());
        env::set_var(format!("MCPM_{suffix}"), "old");
        assert_eq!(env_compat(&suffix).unwrap(), "old");
        env::set_var(format!("ANX_{suffix}"), "new");
        assert_eq!(env_compat(&suffix).unwrap(), "new");
        env::set_var(format!("ANX_{suffix}"), "");
        assert_eq!(env_compat(&suffix).unwrap(), "old");
        env::remove_var(format!("ANX_{suffix}"));
        env::remove_var(format!("MCPM_{suffix}"));
        assert!(env_compat(&suffix).is_none());
    }

    #[test]
    fn a_requested_exit_is_never_resurrected() {
        let root = state_root("requested", Some(json!({"pid": 1, "state": "exited", "requested": true, "reason": "tray menu"})));
        assert_eq!(manager_fate(&root), ManagerFate::Requested);
    }

    #[test]
    fn a_live_but_silent_manager_is_left_alone() {
        let root = state_root("alive", Some(json!({"pid": std::process::id(), "state": "running"})));
        assert_eq!(manager_fate(&root), ManagerFate::Alive);
    }

    #[test]
    fn a_vanished_manager_is_restarted() {
        let root = state_root("died", Some(json!({"pid": 4_000_000_000u64, "state": "running"})));
        assert!(matches!(manager_fate(&root), ManagerFate::Died(why) if why.contains("killed or crashed")));
        let missing = state_root("missing", None);
        assert!(matches!(manager_fate(&missing), ManagerFate::Died(_)));
    }
    #[test]
    fn standalone_runtime_is_complete_and_preserves_connection_config() {
        let root = env::temp_dir().join(format!("anx-bootstrap-{}", std::process::id()));
        fs::create_dir_all(&root).unwrap();
        // A legacy-only root: the bundled agent-nexus.json must not shadow it.
        fs::write(root.join("mcp-manager.json"), b"{\"cloud\":{\"enabled\":true}}").unwrap();
        extract_runtime(&root).unwrap();
        assert!(root.join(UV_BIN).is_file());
        assert!(root.join("builtins/device/src/server.py").is_file());
        assert!(root.join("agent_nexus/cli.py").is_file());
        assert!(root.join("mcpm/cli.py").is_file());
        assert!(!root.join("agent-nexus.json").exists());
        assert!(config(&root).unwrap()["cloud"]["enabled"].as_bool().unwrap());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn runtime_is_versioned_and_pruned_to_current_and_previous() {
        let root = env::temp_dir().join(format!("anx-versioned-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("runtime/0.1.9-old")).unwrap();
        fs::create_dir_all(root.join("runtime/0.1.8-older")).unwrap();
        fs::write(root.join("runtime/current"), "0.1.9-old").unwrap();
        // A user configuration is never replaced by the bundled one.
        fs::write(root.join("agent-nexus.json"), r#"{"manager":{"port":8555}}"#).unwrap();
        assert!(source_project(&root).is_none());
        let dir = install_runtime(&root).unwrap();
        let tag = runtime_tag().unwrap();
        assert_eq!(dir, root.join("runtime").join(&tag));
        assert!(tag.starts_with(env!("CARGO_PKG_VERSION")));
        assert!(dir.join("agent_nexus/cli.py").is_file() && dir.join(UV_BIN).is_file());
        assert!(!root.join("agent_nexus").exists(), "the root holds only configuration and data");
        assert_eq!(fs::read_to_string(root.join("runtime/current")).unwrap(), tag);
        assert_eq!(fs::read_to_string(root.join("runtime/previous")).unwrap(), "0.1.9-old");
        assert_eq!(configured_url(&root).unwrap().port(), Some(8555));
        // Idempotent: a second start reuses the complete directory.
        assert_eq!(install_runtime(&root).unwrap(), dir);
        prune_runtimes(&root);
        assert!(dir.is_dir() && root.join("runtime/0.1.9-old").is_dir());
        assert!(!root.join("runtime/0.1.8-older").exists());
        fs::remove_dir_all(&root).unwrap();
        // A fresh root gets the bundled configuration.
        install_runtime(&root).unwrap();
        assert!(root.join("agent-nexus.json").is_file());
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn untrusted_runtime_entries_are_never_reused_and_pruned_once_free() {
        let root = env::temp_dir().join(format!("anx-untrusted-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let tag = runtime_tag().unwrap();
        // The first takeover could not move these (in use): a complete-looking copy of this very
        // version and the old runtime `current` named. Neither may be used or become `previous`.
        let base = root.join("runtime");
        fs::create_dir_all(base.join(&tag)).unwrap();
        fs::write(base.join(&tag).join(COMPLETE_MARKER), &tag).unwrap();
        fs::create_dir_all(base.join("0.1.9-old")).unwrap();
        fs::write(base.join("current"), "0.1.9-old").unwrap();
        write_untrusted(&base, &[tag.clone(), "0.1.9-old".into(), "../evil".into()]).unwrap();
        assert_eq!(untrusted_entries(&base), vec![tag.clone(), "0.1.9-old".to_string()], "no paths in the list");
        let dir = install_runtime(&root).unwrap();
        assert_eq!(dir, base.join(format!("{tag}-r2")));
        assert!(dir.join("agent_nexus/cli.py").is_file());
        assert_eq!(fs::read_to_string(base.join("current")).unwrap(), format!("{tag}-r2"));
        assert!(!base.join("previous").exists(), "an untrusted runtime never becomes previous");
        assert_eq!(install_runtime(&root).unwrap(), dir);
        // Free now: removed, and the list goes with them.
        prune_runtimes(&root);
        assert!(dir.is_dir() && !base.join(&tag).exists() && !base.join("0.1.9-old").exists());
        assert!(!base.join(UNTRUSTED_LIST).exists());
        // The next start keeps using `<tag>-r2` (and its prepared `.venv`): `<tag>` is free and
        // trusted now, but unpacking the runtime there again would make uv build a new environment.
        fs::write(dir.join(ENV_READY_MARKER), format!("{tag}-r2")).unwrap();
        assert!(runtime_installed(&root));
        assert_eq!(install_runtime(&root).unwrap(), dir);
        assert!(!base.join(&tag).exists(), "nothing unpacked again");
        assert_eq!(fs::read_to_string(base.join("current")).unwrap(), format!("{tag}-r2"));
        assert!(dir.join(ENV_READY_MARKER).is_file());
        // `current` itself was held open at the takeover (listed): what it says is ignored, nothing is
        // pruned by it, and it is replaced by a new file (not written through) once that works.
        fs::write(base.join("current"), "0.1.9-planted").unwrap();
        fs::create_dir_all(base.join("0.1.9-planted")).unwrap();
        write_untrusted(&base, &["current".into(), "previous".into()]).unwrap();
        fs::write(base.join("previous"), "0.1.9-planted").unwrap();
        prune_runtimes(&root);
        assert!(dir.is_dir() && base.join("0.1.9-planted").is_dir(), "nothing pruned while `current` is listed");
        assert_eq!(install_runtime(&root).unwrap(), dir);
        assert_eq!(fs::read_to_string(base.join("current")).unwrap(), format!("{tag}-r2"));
        assert!(!base.join("previous").exists(), "a listed previous goes, never one a listed current named");
        assert!(untrusted_entries(&base).is_empty());
        prune_runtimes(&root);
        assert!(dir.is_dir() && !base.join("0.1.9-planted").exists() && base.join("current").is_file());
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn sync_flags_follow_the_service_command() {
        let command = |items: &[&str]| items.iter().map(|item| item.to_string()).collect::<Vec<_>>();
        assert_eq!(sync_flags(&command(&["uv", "run", "python", "-m", "src.server"])), Some(vec![]));
        assert_eq!(sync_flags(&command(&["C:/tools/uv.exe", "run", "--extra", "gpu", "--no-dev", "--python", "3.12", "x"])),
                   Some(command(&["--extra", "gpu", "--no-dev"])));
        assert_eq!(sync_flags(&command(&["node", "server.js"])), None);
        assert_eq!(sync_flags(&command(&["uv"])), None);
    }

    #[test]
    fn shipped_syncs_skip_dev_groups_and_compile_bytecode() {
        let command = |items: &[&str]| items.iter().map(|item| item.to_string()).collect::<Vec<_>>();
        assert_eq!(shipped_sync(&[]), command(&["--no-dev", "--compile-bytecode"]));
        assert_eq!(shipped_sync(&command(&["--extra", "gpu", "--no-dev"])),
                   command(&["--extra", "gpu", "--no-dev", "--compile-bytecode"]), "--no-dev is never given twice");
        let root = env::temp_dir().join(format!("anx-shipped-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let project = root.join("runtime/0.1.0-abcdef12");
        fs::create_dir_all(project.join("tools")).unwrap();
        assert!(!shipped_cache(&root, &project), "no offline cache: a development-style sync");
        fs::create_dir_all(project.join("tools/uv-cache")).unwrap();
        assert!(shipped_cache(&root, &project));
        assert_eq!(runtime_tools(&root, &root), root.join("tools"), "the portable layout uses the root's tools");
        let python = ["--python", PYTHON_VERSION];
        assert_eq!(fallback_run_flags(&root, &project), command(&[&python[..], &["--no-dev", "--compile-bytecode"]].concat()),
                   "the portable layout's offline cache: no dev groups");
        fs::write(project.join(COMPLETE_MARKER), "").unwrap();
        assert_eq!(fallback_run_flags(&root, &project),
                   command(&[&python[..], &["--frozen", "--no-dev", "--compile-bytecode"]].concat()));
        let checkout = root.join("checkout");
        fs::create_dir_all(&checkout).unwrap();
        assert_eq!(fallback_run_flags(&checkout, &checkout), command(&python), "a development checkout keeps its dev groups");
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn runtime_projects_are_the_manager_and_uv_run_builtins() {
        let dir = env::temp_dir().join(format!("anx-projects-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        for (name, command, locked) in [("device", r#"["uv","run","python","-m","src.server"]"#, true),
                                        ("node", r#"["node","index.js"]"#, true),
                                        ("unlocked", r#"["uv","run","x"]"#, false)] {
            let base = dir.join("builtins").join(name);
            fs::create_dir_all(&base).unwrap();
            fs::write(base.join("mcp-service.json"), format!("\u{feff}{{\"command\": {command}}}")).unwrap();
            fs::write(base.join("pyproject.toml"), "").unwrap();
            if locked { fs::write(base.join("uv.lock"), "").unwrap(); }
        }
        let found = runtime_projects(&dir);
        let labels: Vec<&str> = found.iter().map(|(label, _, _)| label.as_str()).collect();
        assert_eq!(labels, ["agent-nexus", "device"]);
        assert_eq!(found[1].1, dir.join("builtins/device").join("."));
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn discovers_sibling_and_bom_config_with_default_port() {
        let root = env::temp_dir().join(format!("anx-discovery-{}", std::process::id()));
        let client = root.join("mcpmanager-client"); fs::create_dir_all(&client).unwrap();
        fs::write(client.join("mcp-manager.json"), "\u{feff}{}").unwrap();
        assert_eq!(root_from_starts(&[root.clone()]), Some(client.clone()));
        assert_eq!(configured_url(&client).unwrap(), DEFAULT_URL.parse::<Url>().unwrap());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn a_core_that_answers_opens_the_console_without_the_startup_page() {
        // The owner opens the app; the first ping answers: the console is the first page.
        let mut view = StartupView::default();
        assert!(!view.want());
        assert!(!view.progress(false), "nothing is shown before the first ping");
        assert!(view.ready());
        assert!(!view.wanted && !view.probed);
        // A login start (nobody asked) that answers opens nothing.
        let mut view = StartupView::default();
        assert!(!view.progress(false));
        assert!(!view.ready());
    }

    #[test]
    fn the_startup_page_opens_only_once_the_core_is_known_not_to_answer() {
        let mut view = StartupView::default();
        assert!(!view.want());
        view.probed = true;  // the first ping failed
        assert!(view.progress(false), "opens with the next update");
        assert!(!view.progress(false), "and only once");
        assert!(!view.ready(), "already open: it moves to the console");
        // Asked for while a login start is already bringing the core up: at once.
        let mut view = StartupView { wanted: false, probed: true };
        assert!(view.want());
        assert!(!view.wanted);
        // A start that fails before the first ping (no configuration) still shows its error.
        let mut view = StartupView::default();
        view.want();
        assert!(view.progress(true));
    }

    #[test]
    fn only_the_slow_or_abnormal_start_shows_the_full_progress_view() {
        assert!(!startup_detail(2, false, 3, false), "a prepared environment starting normally");
        assert!(!startup_detail(4, false, 8, false));
        assert!(startup_detail(1, false, 0, false), "the runtime is being unpacked");
        assert!(startup_detail(3, false, 0, false), "dependencies are being installed");
        assert!(startup_detail(2, false, 0, true), "uv builds the environment");
        assert!(startup_detail(0, true, 0, false), "an error");
        assert!(startup_detail(4, false, SLOW_START_S, false), "a start slower than usual");
    }

    #[test]
    fn only_a_uv_build_reports_installing_dependencies() {
        let plugin = "Installing plugin wecom...\nDownloading wheel";
        assert_eq!(log_stage(plugin, false), 2, "a prepared core's own output is not a dependency sync");
        assert!(!startup_detail(log_stage(plugin, false), false, 3, false));
        assert_eq!(log_stage("Installed 90 packages in 4s", true), 3);
        assert_eq!(log_stage("Installed 90 packages\nagent-nexus console: http://127.0.0.1:1", true), 4);
        assert_eq!(log_stage("", true), 2);
    }

    #[test]
    fn the_startup_page_is_updated_by_the_clock_and_on_a_new_stage() {
        let mut last = None;
        assert!(update_due(&mut last, false), "the first update is always due");
        assert!(!update_due(&mut last, false), "not again within a second, however often it polls");
        assert!(update_due(&mut last, true), "a new stage is shown at once");
        last = Instant::now().checked_sub(PAGE_UPDATE);
        assert!(update_due(&mut last, false));
    }

    #[test]
    fn only_an_environment_prepared_for_this_runtime_skips_the_check() {
        let dir = env::temp_dir().join(format!("anx-prepared-{}", std::process::id())).join("0.8.37-0011aabb");
        fs::create_dir_all(dir.join(VENV_PYTHON).parent().unwrap()).unwrap();
        assert!(!env_prepared(&dir), "no marker");
        fs::write(dir.join(ENV_READY_MARKER), "0.8.36-99887766").unwrap();
        fs::write(dir.join(VENV_PYTHON), "").unwrap();
        assert!(!env_prepared(&dir), "a marker of another runtime");
        fs::write(dir.join(ENV_READY_MARKER), "0.8.37-0011aabb").unwrap();
        assert!(env_prepared(&dir));
        let again = dir.with_file_name("0.8.37-0011aabb-r2");  // the tag's own name was taken
        fs::create_dir_all(again.join(VENV_PYTHON).parent().unwrap()).unwrap();
        fs::write(again.join(VENV_PYTHON), "").unwrap();
        fs::write(again.join(ENV_READY_MARKER), "0.8.37-0011aabb\n").unwrap();
        assert!(env_prepared(&again));
        fs::remove_file(dir.join(VENV_PYTHON)).unwrap();
        assert!(!env_prepared(&dir), "the interpreter is gone");
        fs::remove_dir_all(dir.parent().unwrap()).unwrap();
    }

    #[test]
    fn only_allows_loopback_console_urls() {
        assert!(local_url(&DEFAULT_URL.parse().unwrap()));
        assert!(!local_url(&"https://example.com".parse().unwrap()));
    }
}
