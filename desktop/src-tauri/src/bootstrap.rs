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
pub(crate) const IDENTIFIER: &str = "io.github.muxigame.agentnexus";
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
const PRIVATE_ENROLLMENT: &str = ".private/enrollment.json";
/// The frozen core of a runtime (docs/design.md §9.5.1; scripts/freeze.py, scripts/build_release.py): a PyInstaller
/// onedir, `core/anx(.exe)` beside `core/_internal`. Nothing on the user's machine builds a Python environment.
#[cfg(target_os = "windows")]
pub(crate) const CORE_EXE: &str = "core/anx.exe";
#[cfg(not(target_os = "windows"))]
pub(crate) const CORE_EXE: &str = "core/anx";
/// uv inside a source project (a development checkout started by a debug build): `tools/uv(.exe)`, else PATH.
#[cfg(target_os = "windows")]
const UV_BIN: &str = "tools/uv.exe";
#[cfg(not(target_os = "windows"))]
const UV_BIN: &str = "tools/uv";
/// A runtime's first configuration for a new root (scripts/build_release.py); runtimes before the frozen layout
/// shipped it as `agent-nexus.json`, which made the runtime folder look like a root.
const DEFAULT_CONFIGS: [&str; 2] = ["default-config.json", "agent-nexus.json"];
/// macOS: the frozen runtime the app carries, relative to `Contents/MacOS/<exe>` (build_desktop.py puts it in the
/// bundle's resources; it is run in place, never copied into the data root, and an update replaces the whole app).
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
const BUNDLED_RUNTIME: &str = "../Resources/runtime";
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

/// Seconds after which a start that is still not answering says so in its status line (system mode).
const SLOW_START_S: u64 = 15;

/// Where the program a root runs comes from.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum Program {
    /// Frozen trees (`core/`, `builtins/`, `tools/`) in `dir`, started as `core/anx(.exe) --root <root> serve`.
    Frozen { dir: PathBuf, kind: Layout },
    /// A source project (a development checkout, or a portable client from before the frozen layout): `uv run`.
    Source(PathBuf),
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Layout {
    /// `<root>/runtime/<tag>/`, unpacked from the embedded runtime (Windows; the private single-file edition).
    Versioned,
    /// The runtime inside the macOS app bundle, run in place.
    Bundled,
    /// A portable client folder that is its own root (`agent-nexus-client/` beside the exe).
    Portable,
}

impl Program {
    /// The folder the core is started from, and the one whose `tools` go first on its PATH.
    fn dir(&self) -> &Path { match self { Program::Frozen { dir, .. } => dir, Program::Source(dir) => dir } }
    /// An installed program (autostart, `anx` on PATH), not a development checkout or a portable folder.
    fn installed(&self) -> bool { matches!(self, Program::Frozen { kind: Layout::Versioned | Layout::Bundled, .. }) }
    fn versioned(&self) -> bool { matches!(self, Program::Frozen { kind: Layout::Versioned, .. }) }
}

/// A frozen runtime folder is usable: its core program is there.
fn core_ready(dir: &Path) -> bool { dir.join(CORE_EXE).is_file() }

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
    let program = locate(root)?;
    note_startup_log(root, &format!("service: runtime {}", program.dir().display()));
    if stopping() { return Err(STOPPING.into()); }
    let mut child = spawn_manager(root, &program, &log, true)?;
    note_startup_log(root, &format!("service: core started (pid {})", child.id()));
    let started = Instant::now();
    if let Ok(url) = configured_url(root) {
        while started.elapsed() < Duration::from_secs(120) && !stopping() {
            if ping(&url).is_some() {
                if program.versioned() { prune_runtimes(root); }
                retire_legacy_layout(root, &program);
                // anx on PATH goes by `current`: not while that is a file someone else may still rewrite.
                if !untrusted_entries(&root.join(RUNTIME_DIR)).iter().any(|n| n == "current") { crate::cli_path::refresh(); }
                break;
            }
            // ended before answering: the service notes the exit and restarts it
            if let Ok(Some(_)) = child.try_wait() { break; }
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

/// A development checkout (or a portable client from before the frozen layout) that runs from the root itself,
/// started with uv. A root that only holds an earlier flat extraction (`.bundled-version`) moves to the frozen
/// layout. A release build ignores a source project once it carries a frozen runtime of its own: only a debug
/// build, or one without a frozen core, starts project source.
fn source_project(root: &Path) -> Option<PathBuf> {
    if root.join(".bundled-version").is_file() { return None; }
    let project = project(root).ok()?;
    if cfg!(debug_assertions) || !payload_has_core() { Some(project) } else { None }
}

/// The embedded runtime holds a frozen core (a test stub or a real build; the macOS app's payload is only the
/// manifest, its runtime is in the bundle).
fn payload_has_core() -> bool {
    zip::ZipArchive::new(Cursor::new(PAYLOAD)).map(|mut archive| archive.by_name(CORE_EXE).is_ok()).unwrap_or(false)
        || bundled_runtime().is_some()
}

/// For shutdown.rs: the macOS bundle's runtime, whose processes belong to this install.
#[cfg_attr(target_os = "windows", allow(dead_code))]
pub(crate) fn bundled_program_dir() -> Option<PathBuf> { bundled_runtime() }

/// The runtime in the macOS app bundle (`Contents/Resources/runtime`), when this exe is in one and it has a core.
fn bundled_runtime() -> Option<PathBuf> {
    #[cfg(target_os = "macos")]
    { env::current_exe().ok().and_then(|exe| bundled_runtime_of(&exe)) }
    #[cfg(not(target_os = "macos"))]
    { None }
}

#[cfg_attr(not(any(target_os = "macos", test)), allow(dead_code))]
fn bundled_runtime_of(exe: &Path) -> Option<PathBuf> {
    let dir = exe.parent()?.join(BUNDLED_RUNTIME);
    let dir = dir.canonicalize().unwrap_or(dir);
    core_ready(&dir).then_some(dir)
}

/// A portable client folder that is its own root (`core/anx` in it, beside its configuration).
fn portable_program(root: &Path) -> Option<PathBuf> {
    (has_config(root) && core_ready(root)).then(|| root.to_path_buf())
}

/// The program `root` runs: a development checkout, a portable folder, the macOS bundle's runtime, else the
/// embedded runtime unpacked to `runtime/<tag>` ([`install_runtime`]).
fn locate(root: &Path) -> Result<Program, String> {
    if let Some(project) = source_project(root) { return Ok(Program::Source(project)); }
    if let Some(dir) = portable_program(root) { return Ok(Program::Frozen { dir, kind: Layout::Portable }); }
    if let Some(dir) = bundled_runtime() {
        install_config(root, &dir)?;
        return Ok(Program::Frozen { dir, kind: Layout::Bundled });
    }
    Ok(Program::Frozen { dir: install_runtime(root)?, kind: Layout::Versioned })
}

/// The folder with FFmpeg's libraries in the program of this app's root, which the remote picture decodes with. Found,
/// never unpacked; None on macOS, whose system decodes.
pub(crate) fn ffmpeg_dir(app: &AppHandle) -> Option<PathBuf> {
    if cfg!(target_os = "macos") { return None; }
    let root = data_root(app).or_else(|| resolve_root().ok())?;
    let libraries = |dir: PathBuf| Some(dir.join("av.libs")).filter(|dir| dir.is_dir());
    if let Some(project) = source_project(&root) { return libraries(project.join(".venv/Lib/site-packages")); }
    let frozen = |dir: PathBuf| libraries(dir.join("core").join("_internal"));
    if let Some(dir) = portable_program(&root) { return frozen(dir); }
    let base = root.join(RUNTIME_DIR);
    let current = || fs::read_to_string(base.join("current")).ok().filter(|_| !untrusted_entries(&base).iter().any(|name| name == "current"));
    [runtime_tag().ok(), current()].into_iter().flatten().find_map(|tag| frozen(base.join(tag.trim())))
}

/// Whether `root` runs an installed program (not a development checkout or portable folder), without unpacking
/// anything.
fn installed_layout(root: &Path) -> bool { source_project(root).is_none() && portable_program(root).is_none() }

/// A new root gets the runtime's bundled configuration (never replacing the user's).
fn install_config(root: &Path, runtime: &Path) -> Result<(), String> {
    if has_config(root) { return Ok(()); }
    let Some(bundled) = DEFAULT_CONFIGS.iter().map(|name| runtime.join(name)).find(|path| path.is_file()) else { return Ok(()); };
    fs::create_dir_all(root).map_err(|e| e.to_string())?;
    fs::copy(&bundled, root.join(CONFIG_NAMES[0])).map(|_| ()).map_err(|e| e.to_string())
}

/// Program files the layouts before the frozen one left in a root, removed once the frozen core answered. An
/// explicit list: configuration, `secrets`, `plugins`, `plugin-data`, `.anx` and everything else stay. The
/// 0.2 flat layout's uv, CPython and package cache in the root's `tools` (`tools\p2p`, the firewall's stable
/// folder, stays); the macOS app runs its runtime from the bundle, so the runtimes once unpacked into
/// `runtime/` go too (Windows prunes old tags through [`prune_runtimes`], keeping `previous` for a rollback).
const LEGACY_ROOT_ITEMS: [&str; 5] = ["tools/python", "tools/uv-cache", "tools/uv", "tools/uv.exe", ".anx-env-ready"];

fn retire_legacy_layout(root: &Path, program: &Program) {
    retire_legacy_tools(root, program);
    if matches!(program, Program::Frozen { kind: Layout::Bundled, .. }) { retire_unpacked_runtimes(root); }
}

/// The [`LEGACY_ROOT_ITEMS`] part of [`retire_legacy_layout`]. Also run before the core starts ([`spawn_manager`]):
/// the frozen core never uses the root's `tools` (agent_nexus/logs.py, supervisor.resolve_executable), and with no
/// core or plugin running yet nothing holds them (a locked `python.exe` would survive a later removal while its
/// `Lib` went, and break the plugins whose `.venv` names it). No rollback needs them: an older version's runtime
/// carries its own tools, and its `ensure_uv` puts the root's uv back.
fn retire_legacy_tools(root: &Path, program: &Program) {
    // From source nothing was unpacked; a portable folder is its own root and ships its own tools/uv.
    if matches!(program, Program::Source(_) | Program::Frozen { kind: Layout::Portable, .. }) { return; }
    // A system root's `tools` is locked down and may list entries that are not ours to judge (system.rs).
    let tools_untrusted = !untrusted_entries(&root.join("tools")).is_empty();
    for item in LEGACY_ROOT_ITEMS {
        if tools_untrusted && item.starts_with("tools/") { continue; }
        let path = root.join(item);
        let Ok(meta) = fs::symlink_metadata(&path) else { continue; };
        let removed = if meta.is_dir() { fs::remove_dir_all(&path) } else { fs::remove_file(&path) };
        match removed {
            Ok(()) => note_startup_log(root, &format!("removed {item} (the layout before the frozen runtime)")),
            Err(error) => note_startup_log(root, &format!("could not remove {item}: {error}")),
        }
    }
}

/// macOS: `runtime/` held the unpacked runtimes (each with its `.venv`) before the app ran its own bundle. Only
/// what that layout wrote: complete or staging runtime folders, and the `current` / `previous` pointers.
fn retire_unpacked_runtimes(root: &Path) {
    let base = root.join(RUNTIME_DIR);
    let Ok(entries) = fs::read_dir(&base) else { return; };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        let path = entry.path();
        let runtime_dir = path.is_dir() && (path.join(COMPLETE_MARKER).is_file() || name.ends_with(".tmp")
            || name.split('-').next().is_some_and(|v| v.split('.').count() == 3 && v.split('.').all(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))));
        let pointer = path.is_file() && matches!(name.as_str(), "current" | "previous" | UNTRUSTED_LIST);
        let removed = if runtime_dir { fs::remove_dir_all(&path).is_ok() } else if pointer { fs::remove_file(&path).is_ok() } else { false };
        if removed { note_startup_log(root, &format!("removed runtime/{name} (the app now runs its runtime from its bundle)")); }
    }
    let _ = fs::remove_dir(&base);  // only when empty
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
/// has removed that untrusted `<tag>`: no second copy of the same version is unpacked.
fn installed_runtime(base: &Path, tag: &str, untrusted: &[String]) -> Option<String> {
    let names = runtime_dir_names(tag);
    let complete = |name: &String| !untrusted.contains(name) && base.join(name).join(COMPLETE_MARKER).is_file()
        && core_ready(&base.join(name));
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
    install_config(root, &dir)?;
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
    let mut keep: Vec<String> = Vec::new();
    for pointer in ["current", "previous"] {
        let Ok(text) = fs::read_to_string(base.join(pointer)) else { continue; };
        let name = text.trim().to_string();
        if untrusted.contains(&name) { continue; }
        // A `previous` from the layout before the frozen one (a `.venv` runtime, no core) is no rollback this app
        // could start: it goes now rather than one update later, and so does the pointer.
        if pointer == "previous" && !name.is_empty() && base.join(&name).is_dir() && !core_ready(&base.join(&name)) {
            if fs::remove_file(base.join(pointer)).is_ok() { note_startup_log(root, &format!("runtime/{name} is not a frozen runtime: not kept as previous")); }
            continue;
        }
        keep.push(name);
    }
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

fn say(line: &str) {
    // The installer shows this in its details list (nsExec::ExecToLog). Without a
    // console the handle is invalid and the write is simply dropped.
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

/// `--prepare-runtime`, run by the installer after it copied the files (section 9.7): unpack the embedded frozen
/// runtime and run its core's `self-check` (imports every part it needs, prints one JSON line), so a broken
/// unpack shows in the installer, not at the first start. Nothing is built or downloaded: no Python environment,
/// no `uv sync`. Startup unpacks whatever this left undone.
fn prepare_runtime() -> Result<(), String> {
    let root = shutdown_root()?;
    fs::create_dir_all(&root).map_err(|e| format!("无法创建数据目录 {}：{e}", root.display()))?;
    if let Some(project) = source_project(&root) {
        say(&format!("{} 是开发目录，不需要准备运行环境", project.display()));
        return Ok(());
    }
    if bundled_runtime().is_none() && portable_program(&root).is_none() {
        say(&format!("正在解压运行组件到 {}…", root.join(RUNTIME_DIR).display()));
    }
    let program = locate(&root)?;
    let output = self_check(program.dir())?;
    note_startup_log(&root, &format!("runtime {} checked by the installer: {output}", program.dir().display()));
    say("运行组件已就绪");
    Ok(())
}

/// `core/anx self-check` of a frozen runtime: Ok with its JSON line, Err with the reason.
fn self_check(dir: &Path) -> Result<String, String> {
    let core = dir.join(CORE_EXE);
    let mut command = Command::new(&core);
    command.arg("self-check").current_dir(dir).stdin(Stdio::null());
    quiet(&mut command);
    let output = command.output().map_err(|e| format!("无法运行 {}：{e}", core.display()))?;
    let text = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if output.status.success() { return Ok(text); }
    let detail = String::from_utf8_lossy(&output.stderr);
    let last: Vec<&str> = detail.lines().rev().take(12).collect();
    Err(format!("运行组件自检失败（{}）：{text}\n{}", output.status, last.into_iter().rev().collect::<Vec<_>>().join("\n")))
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

/// The core's command: the frozen `core/anx(.exe)`, or for a source project (development only) `uv run`.
fn core_command(program: &Program) -> Command {
    match program {
        Program::Frozen { dir, .. } => Command::new(dir.join(CORE_EXE)),
        Program::Source(project) => {
            let bundled = project.join(UV_BIN);
            let mut command = Command::new(if bundled.is_file() { bundled } else { PathBuf::from("uv") });
            // a legacy mcpm checkout keeps its own console script
            let script = if project.join("agent_nexus/cli.py").is_file() || !project.join("mcpm/cli.py").is_file() { "anx" } else { "mcpm" };
            command.arg("run").arg("--project").arg(project).arg(script);
            command
        }
    }
}

/// Start the core: `core/anx(.exe) --root <root> serve [--tray]` from the frozen runtime, on one path (no import
/// check, no environment to build). Output goes to the startup log.
fn spawn_manager(root: &Path, program: &Program, log: &Path, service: bool) -> Result<Child, String> {
    let mut command = manager_command(root, program, service)?;
    retire_legacy_tools(root, program);
    let output = OpenOptions::new().create(true).append(true).open(log).map_err(|e| e.to_string())?;
    command
        .stdin(Stdio::null()).stdout(Stdio::from(output.try_clone().map_err(|e| e.to_string())?)).stderr(Stdio::from(output));
    command.spawn().map_err(|e| format!("无法启动运行环境：{e}"))
}

/// [`spawn_manager`]'s command, without its output redirection.
fn manager_command(root: &Path, program: &Program, service: bool) -> Result<Command, String> {
    let mut command = core_command(program);
    if let Program::Frozen { dir, .. } = program {
        if !core_ready(dir) { return Err(format!("运行组件不完整：缺少 {}；请重新安装 Agent Nexus", dir.join(CORE_EXE).display())); }
    }
    command.arg("--root").arg(root).arg("serve");
    // macOS: the shell's own tray stands in for the manager's (pystray updates its menu from a
    // worker thread, which AppKit kills with a main-thread assertion), with the status dot.
    if !service && !cfg!(target_os = "macos") { command.arg("--tray"); }
    // The runtime's tools (uv for user-installed plugins, rg, the P2P agent) first on the core's PATH.
    let tools = program.dir().join("tools");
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
    quiet(&mut command);
    Ok(command)
}

fn tail(log: &Path) -> String {
    let text = fs::read(log).map(|value| String::from_utf8_lossy(&value).to_string()).unwrap_or_default();
    let lines: Vec<&str> = text.lines().rev().take(45).collect();
    lines.into_iter().rev().collect::<Vec<_>>().join("\n")
}

/// One startup-page update: the status line, the log tail (shown, folded, only on an error) and whether
/// the start failed. The page is the loading view only (docs/design.md §9.9); the window opens with it
/// only once this start is known not to answer at once ([`StartupView`]).
fn progress(app: &AppHandle, message: &str, logs: &str, error: bool) {
    console_window::startup_payload(app, json!({"message": message, "logs": logs, "error": error}));
    if app.state::<StartupState>().view.lock().unwrap().progress(error) { console_window::open(app, Target::Startup); }
}

/// The core did not answer the first ping: from here on the startup page is what the window shows,
/// and a window the owner asked for opens on it now, on its animated loading view from the first frame
/// (never a blank page; the window is painted the page's background before it loads), not only after
/// the runtime is unpacked, autostart set up and the core spawned.
fn probed(app: &AppHandle) {
    app.state::<StartupState>().view.lock().unwrap().probed = true;
    progress(app, "正在启动 Agent Nexus…", "", false);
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

/// The startup stage the log tail shows, which picks the status line. There is no dependency stage: the frozen core
/// installs nothing, so "Installing"/"Downloading" in its output (a plugin being installed) is not one.
fn log_stage(logs: &str) -> usize {
    if logs.contains("started (pid") || logs.contains("agent-nexus console:") || logs.contains("mcpm console:") { 4 } else { 2 }
}

/// A core that answers but is not this app's version (an older one still running after an update, a newer one
/// a different install started), or one that runs from source (`frozen` missing or false: the runtime of a
/// layout before the frozen one, still serving after the update): Some(what it is). /api/ping says its version
/// under "anx" (older cores: "mcpm"). A development checkout, and a core that does not say its version, are
/// taken as they are.
fn version_skew(info: &Value, installed: bool) -> Option<String> {
    if !installed { return None; }
    let running = info.get("anx").and_then(Value::as_str)
        .or_else(|| info.get("mcpm").and_then(Value::as_str))?;
    if running != env!("CARGO_PKG_VERSION") { return Some(running.to_string()); }
    let frozen = info.get("frozen").and_then(Value::as_bool).unwrap_or(false);
    (!frozen).then(|| format!("{running} (from source)"))
}

/// Stop a core of another version (see [`version_skew`]) so this app starts its own: the clean stop the updater
/// uses (shutdown.rs), with the time a busy core needs.
fn stop_stale_core(root: &Path, running: &str) {
    note_startup_log(root, &format!("the core answering is version {running}, this app is {}; restarting it", env!("CARGO_PKG_VERSION")));
    let code = crate::shutdown::run(root, Duration::from_secs(25));
    if code != 0 { note_startup_log(root, &format!("the old core did not stop cleanly ({code})")); }
}

/// The installed root's runtime (unpacked when needed), autostart, and the active-root record: the program
/// the core runs from. `show`: report the unpacking on the startup page (not when the console already shows a
/// core that answered).
fn prepare_root(app: &AppHandle, root: &Path, show: bool) -> Result<Program, String> {
    record_active_root(root);
    if show && source_project(root).is_none() && portable_program(root).is_none() && bundled_runtime().is_none()
        && !runtime_installed(root) {
        progress(app, "正在解压随程序携带的运行组件…", "", false);
    }
    let program = locate(root)?;
    // Autostart is set up for installed roots; a development checkout or a
    // portable client folder is left alone.
    if program.installed() {
        if let Err(error) = autostart::on_start(&autostart::exe(), root) {
            note_startup_log(root, &format!("autostart could not be set up: {error}"));
        }
    }
    Ok(program)
}

/// Once the core answered: old runtimes and the files of the layouts before the frozen one go, `anx` on PATH is
/// brought up to date (cli_path.rs).
fn after_answer(root: &Path, program: &Program) {
    if program.versioned() { prune_runtimes(root); }
    retire_legacy_layout(root, program);
    if program.installed() { crate::cli_path::refresh(); }
}

fn bootstrap(app: AppHandle, override_url: Option<Url>) {
    if app.state::<StartupState>().connected.load(Ordering::SeqCst) { return; }
    if app.state::<StartupState>().starting.swap(true, Ordering::SeqCst) { return; }
    app.state::<StartupState>().view.lock().unwrap().probed = false;
    thread::spawn(move || {
        let started = Instant::now();
        let result: Result<(), String> = (|| {
            progress(&app, "正在查找配置…", "", false);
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
            if answered.is_none() { probed(&app); }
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
                    if update_due(&mut last, false) { progress(&app, message, "", false); }
                    thread::sleep(POLL);
                }
            }
            let mut answered = answered;
            if let (Some(_), Some(info)) = (&target, &answered) {
                // An older core still answering after an update (or another version's) is replaced by this
                // app's own: the console would otherwise show the old version until the next restart.
                if let Some(running) = version_skew(info, installed_layout(&root)) {
                    stop_stale_core(&root, &running);
                    answered = None;
                    probed(&app);
                }
            }
            if let (Some(target), Some(info)) = (&target, answered) {
                // The console is up; unpacking a new version's runtime, autostart and PATH happen behind
                // it, in their own thread, so this start is over now: a core that dies meanwhile is
                // restarted by the watchdog (it would find `starting` still set and do nothing).
                ready(&app, target, info);
                let app = app.clone();
                // The core answering is this version's (version_skew), so the migration and pruning run here too.
                thread::spawn(move || match prepare_root(&app, &root, false) {
                    Ok(program) => after_answer(&root, &program),
                    Err(error) => note_startup_log(&root, &format!("after the console opened: {error}")),
                });
                return Ok(());
            }
            let program = prepare_root(&app, &root, true)?;
            // A first start has its configuration only now (install_runtime copies the bundled one).
            let target = match target { Some(target) => target, None => {
                let url = override_url.unwrap_or(configured_url(&root)?);
                *app.state::<StartupState>().target.lock().unwrap() = url.to_string();
                url
            } };
            if let Some(info) = ping(&target) {
                ready(&app, &target, info);
                if program.installed() { thread::spawn(crate::cli_path::refresh); }
                return Ok(());
            }
            let log = root.join(STARTUP_LOG);
            // The previous runs' output is the only record of how they ended.
            rotate_startup_log(&log)?;
            let state = app.state::<StartupState>();
            let mut process_slot = state.bootstrap_pid.lock().unwrap();
            if app.state::<StartupState>().quit.load(Ordering::SeqCst) { return Ok(()); }
            let mut child = spawn_manager(&root, &program, &log, false)?;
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
                    let (root, program) = (root.clone(), program.clone());
                    thread::spawn(move || after_answer(&root, &program));
                    return Ok(());
                }
                let logs = tail(&log);
                let stage = log_stage(&logs);
                let message = if stage == 4 { "正在启动 MCP 服务和控制台…" } else { "正在启动 Agent Nexus…" };
                if update_due(&mut last, stage != shown) {
                    progress(&app, message, &logs, false);
                    shown = stage;
                }
                if let Some(exit) = child.try_wait().map_err(|e| e.to_string())? {
                    *app.state::<StartupState>().bootstrap_pid.lock().unwrap() = None;
                    return Err(format!("启动进程已退出（{exit}）。请查看下方启动日志。\n{logs}"));
                }
                thread::sleep(POLL);
            }
        })();
        if let Err(error) = result {
            progress(&app, "启动失败", &error, true);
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
                        progress(&app, "Agent Nexus 反复意外退出，已停止自动重启",
                                 &format!("{why}\n详见 .anx/logs/anx.log 和 anx-faults.log"), true);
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
        // 设置 › P2P 防火墙 (a core its user runs starts this through UAC): the inbound rule for
        // <root>\tools\p2p\muxi-p2p-agent.exe (firewall.rs). Never forwarded to a running window.
        let code = match resolve_root() { Ok(root) => crate::firewall::verb(&root, add), Err(error) => { eprintln!("{error}"); 1 } };
        std::process::exit(code);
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
    let app = builder.manage(StartupState::default()).manage(ConsoleWindowState::with_chrome(crate::window_shell::chrome()).with_viewer(crate::tab_windows::open))
        .manage(crate::window_shell::ConsoleAcl::default())
        .manage(crate::tab_windows::TabWindows::new(crate::window_shell::FALLBACK_BAR, ffmpeg_dir))
        .manage(crate::picture::Pictures::default())
        .invoke_handler(tauri::generate_handler![crate::window_shell::window_shell, crate::tab_windows::tab_window, crate::picture::remote_picture])
        .plugin(tauri_plugin_single_instance::init(|app, args, _| launch(app, &args, false)))
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_autostart::init(tauri_plugin_autostart::MacosLauncher::LaunchAgent, Some(vec!["--autostart"])))
        .plugin(tauri_plugin_updater::Builder::new().build())
        .setup(move |app| {
            let args = env::args().collect::<Vec<_>>();
            if verbs::parse(&args).one_shot() { launch(app.handle(), &args, true); return Ok(()); }
            startup_tray(app.handle())?;
            let handle = app.handle().clone();
            thread::spawn(move || crate::picture::decodes(|| ffmpeg_dir(&handle)));
            // Installed for all users, the core updates the installation itself (linux_update.py).
            if !crate::system::system_mode() {
                if let Ok(root) = resolve_root() { updates::schedule(app.handle().clone(), root); }
            } else {
                crate::system::drop_setup_copy();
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
    fn a_new_root_gets_the_default_configuration_and_a_user_one_is_kept() {
        let root = env::temp_dir().join(format!("anx-bootstrap-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let runtime = root.join("rt");
        extract_into(&runtime, false).unwrap();
        assert!(core_ready(&runtime), "the embedded runtime is the frozen layout");
        assert!(!runtime.join("agent_nexus").exists() && !runtime.join("pyproject.toml").exists(), "no source");
        // A legacy-only root: the bundled configuration must not shadow it.
        fs::write(root.join("mcp-manager.json"), b"{\"cloud\":{\"enabled\":true}}").unwrap();
        fs::write(runtime.join(DEFAULT_CONFIGS[0]), b"{}").unwrap();
        install_config(&root, &runtime).unwrap();
        assert!(!root.join("agent-nexus.json").exists());
        assert!(config(&root).unwrap()["cloud"]["enabled"].as_bool().unwrap());
        let fresh = root.join("fresh");
        install_config(&fresh, &runtime).unwrap();
        assert_eq!(fs::read_to_string(fresh.join("agent-nexus.json")).unwrap(), "{}");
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
        assert!(core_ready(&dir) && dir.join(COMPLETE_MARKER).is_file());
        assert!(!root.join("core").exists(), "the root holds only configuration and data");
        assert_eq!(locate(&root).unwrap(), Program::Frozen { dir: dir.clone(), kind: Layout::Versioned });
        assert_eq!(fs::read_to_string(root.join("runtime/current")).unwrap(), tag);
        assert_eq!(fs::read_to_string(root.join("runtime/previous")).unwrap(), "0.1.9-old");
        assert_eq!(configured_url(&root).unwrap().port(), Some(8555));
        // Idempotent: a second start reuses the complete directory.
        assert_eq!(install_runtime(&root).unwrap(), dir);
        // A frozen previous is kept for a rollback.
        fs::create_dir_all(root.join("runtime/0.1.9-old/core")).unwrap();
        fs::write(root.join("runtime/0.1.9-old").join(CORE_EXE), "").unwrap();
        prune_runtimes(&root);
        assert!(dir.is_dir() && root.join("runtime/0.1.9-old").is_dir());
        assert!(!root.join("runtime/0.1.8-older").exists());
        // A previous from the layout before the frozen one (a .venv, no core) is not kept, nor its pointer.
        fs::remove_dir_all(root.join("runtime/0.1.9-old/core")).unwrap();
        fs::create_dir_all(root.join("runtime/0.1.9-old/.venv")).unwrap();
        prune_runtimes(&root);
        assert!(dir.is_dir() && !root.join("runtime/0.1.9-old").exists());
        assert!(!root.join("runtime/previous").exists());
        assert_eq!(fs::read_to_string(root.join("runtime/current")).unwrap(), tag);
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
        assert!(core_ready(&dir));
        assert_eq!(fs::read_to_string(base.join("current")).unwrap(), format!("{tag}-r2"));
        assert!(!base.join("previous").exists(), "an untrusted runtime never becomes previous");
        assert_eq!(install_runtime(&root).unwrap(), dir);
        // Free now: removed, and the list goes with them.
        prune_runtimes(&root);
        assert!(dir.is_dir() && !base.join(&tag).exists() && !base.join("0.1.9-old").exists());
        assert!(!base.join(UNTRUSTED_LIST).exists());
        // The next start keeps using `<tag>-r2`: `<tag>` is free and trusted now, but a second copy of the
        // same version is not unpacked.
        assert!(runtime_installed(&root));
        assert_eq!(install_runtime(&root).unwrap(), dir);
        assert!(!base.join(&tag).exists(), "nothing unpacked again");
        assert_eq!(fs::read_to_string(base.join("current")).unwrap(), format!("{tag}-r2"));
        // A runtime folder whose core is gone is not complete: unpacked again.
        fs::rename(dir.join(CORE_EXE), dir.join("core/moved")).unwrap();
        assert!(!runtime_installed(&root));
        fs::rename(dir.join("core/moved"), dir.join(CORE_EXE)).unwrap();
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
    fn the_core_is_the_frozen_program_started_on_one_path() {
        let root = env::temp_dir().join(format!("anx-spawn-{}", std::process::id()));
        let dir = root.join("runtime").join("0.9.0-abcd1234");
        let program = Program::Frozen { dir: dir.clone(), kind: Layout::Versioned };
        let missing = manager_command(&root, &program, false).unwrap_err();
        assert!(missing.contains(CORE_EXE), "{missing}");
        fs::create_dir_all(dir.join("core")).unwrap();
        fs::write(dir.join(CORE_EXE), "").unwrap();
        let command = manager_command(&root, &program, true).unwrap();
        assert_eq!(command.get_program(), dir.join(CORE_EXE).as_os_str());
        let args: Vec<String> = command.get_args().map(|a| a.to_string_lossy().to_string()).collect();
        assert_eq!(args, ["--root", &root.display().to_string(), "serve"], "the service: no tray, no uv, no python");
        let path = command.get_envs().find(|(key, _)| *key == "PATH").and_then(|(_, value)| value).unwrap();
        assert!(path.to_string_lossy().starts_with(&dir.join("tools").display().to_string()));
        let windowed: Vec<String> = manager_command(&root, &program, false).unwrap().get_args()
            .map(|a| a.to_string_lossy().to_string()).collect();
        assert_eq!(windowed.last().map(String::as_str), Some(if cfg!(target_os = "macos") { "serve" } else { "--tray" }));
        // a development checkout still starts from source, through uv
        let source: Vec<String> = core_command(&Program::Source(root.clone())).get_args()
            .map(|a| a.to_string_lossy().to_string()).collect();
        assert_eq!(source, ["run", "--project", &root.display().to_string(), "anx"]);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_portable_folder_and_the_mac_bundle_run_in_place() {
        let base = env::temp_dir().join(format!("anx-layouts-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        // a portable client: its own root, the frozen core inside it, nothing unpacked
        let portable = base.join("agent-nexus-client");
        fs::create_dir_all(portable.join("core")).unwrap();
        fs::write(portable.join(CORE_EXE), "").unwrap();
        assert_eq!(portable_program(&portable), None, "not a root without its configuration");
        fs::write(portable.join("agent-nexus.json"), "{}").unwrap();
        assert_eq!(locate(&portable).unwrap(), Program::Frozen { dir: portable.clone(), kind: Layout::Portable });
        assert!(!portable.join(RUNTIME_DIR).exists() && !installed_layout(&portable));
        // the macOS app: Contents/MacOS/agent-nexus beside Contents/Resources/runtime
        let contents = base.join("Agent Nexus.app/Contents");
        let exe = contents.join("MacOS/agent-nexus");
        fs::create_dir_all(exe.parent().unwrap()).unwrap();
        assert_eq!(bundled_runtime_of(&exe), None);
        fs::create_dir_all(contents.join("Resources/runtime/core")).unwrap();
        fs::write(contents.join("Resources/runtime").join(CORE_EXE), "").unwrap();
        assert_eq!(bundled_runtime_of(&exe), Some(contents.join("Resources/runtime").canonicalize().unwrap()));
        fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn only_the_old_layouts_program_files_are_removed() {
        let root = env::temp_dir().join(format!("anx-retire-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        for dir in ["tools/python/bin", "tools/uv-cache/wheels", "tools/p2p", "plugins/x/.venv", "plugin-data/x", "secrets",
                    ".anx/uv-python", "runtime/0.8.47-aaaa1111/.venv", "runtime/0.8.46-bbbb2222", "runtime/0.9.0-cccc.tmp",
                    "runtime/notes"] {
            fs::create_dir_all(root.join(dir)).unwrap();
        }
        for file in ["tools/uv", "tools/rg", "tools/p2p/muxi-p2p-agent", "agent-nexus.json", "secrets/token",
                     "runtime/current", "runtime/previous", "runtime/0.8.47-aaaa1111/.anx-runtime-complete", "runtime/keep.txt"] {
            fs::write(root.join(file), "x").unwrap();
        }
        let source = Program::Source(root.clone());
        retire_legacy_layout(&root, &source);
        assert!(root.join("tools/python").is_dir(), "a development checkout is left alone");
        let portable = Program::Frozen { dir: root.clone(), kind: Layout::Portable };
        retire_legacy_layout(&root, &portable);
        assert!(root.join("tools/uv").is_file(), "a portable folder keeps the uv it ships");
        let windows = Program::Frozen { dir: root.join("runtime/0.9.0"), kind: Layout::Versioned };
        retire_legacy_layout(&root, &windows);
        for gone in ["tools/python", "tools/uv-cache", "tools/uv"] { assert!(!root.join(gone).exists(), "{gone}"); }
        for kept in ["tools/rg", "tools/p2p/muxi-p2p-agent", "agent-nexus.json", "secrets/token", "plugins/x/.venv",
                     "plugin-data/x", ".anx/uv-python", "runtime/current", "runtime/0.8.46-bbbb2222"] {
            assert!(root.join(kept).exists(), "{kept} is kept");
        }
        // macOS, running from the bundle: the runtimes once unpacked into the root go too, nothing else there
        let mac = Program::Frozen { dir: root.join("bundle"), kind: Layout::Bundled };
        retire_legacy_layout(&root, &mac);
        for gone in ["runtime/0.8.47-aaaa1111", "runtime/0.8.46-bbbb2222", "runtime/0.9.0-cccc.tmp", "runtime/current", "runtime/previous"] {
            assert!(!root.join(gone).exists(), "{gone}");
        }
        assert!(root.join("runtime/notes").is_dir() && root.join("runtime/keep.txt").is_file(), "not ours: kept");
        assert!(root.join("agent-nexus.json").is_file() && root.join("secrets/token").is_file());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_installed_app_replaces_a_core_of_another_version() {
        let this = env!("CARGO_PKG_VERSION");
        assert_eq!(version_skew(&json!({"anx": this, "mcpm": this, "frozen": true}), true), None);
        assert_eq!(version_skew(&json!({"anx": "0.0.1", "mcpm": "0.0.1", "frozen": true}), true), Some("0.0.1".into()));
        assert_eq!(version_skew(&json!({"mcpm": "0.0.1"}), true), Some("0.0.1".into()), "an older core says mcpm only");
        assert_eq!(version_skew(&json!({"anx": this, "frozen": false}), true), Some(format!("{this} (from source)")),
            "the same version running from an old source runtime");
        assert_eq!(version_skew(&json!({"anx": this}), true), Some(format!("{this} (from source)")), "no frozen key: source");
        assert_eq!(version_skew(&json!({"anx": "0.0.1", "frozen": true}), false), None, "a development checkout");
        assert_eq!(version_skew(&json!({"pid": 1}), true), None, "a core that does not say");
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
    fn the_frozen_core_reports_no_dependency_stage() {
        let plugin = "Installing plugin wecom...\nDownloading wheel";
        assert_eq!(log_stage(plugin), 2, "the core's own output is not a dependency sync");
        assert_eq!(log_stage("agent-nexus console: http://127.0.0.1:1"), 4);
        assert_eq!(log_stage(""), 2);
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
    fn only_allows_loopback_console_urls() {
        assert!(local_url(&DEFAULT_URL.parse().unwrap()));
        assert!(!local_url(&"https://example.com".parse().unwrap()));
    }
}
