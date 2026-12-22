//! The window bar's side of the shell (docs/design.md §9.9). The console window has no native title bar
//! (Windows / Linux: undecorated; macOS: an overlay title bar that keeps the traffic lights): the page draws its
//! own bar (agent_nexus/static/ui/winbar.js) and asks the shell for the window actions through one command,
//! [`window_shell`]. On macOS the page's bar is only a drag strip with the navigation buttons; the menus are in
//! the system menu bar (app_menu.rs), which runs the same actions through [`perform`] and the page's commands
//! through the page's own API, and the page reports what that menu shows with `menu_state`.
//!
//! Who may call it: the app declares an ACL manifest for its commands (build.rs), so no page reaches the
//! command without a capability. `capabilities/startup.json` grants it to the bundled startup page (local); the
//! console, served by the core at http://127.0.0.1:<port>, is a remote origin to Tauri and gets a capability
//! added at runtime for exactly that origin ([`allow_console`]), in this window only. Any other origin -- a
//! link the window followed, another loopback port -- has no capability: Tauri rejects its call before it
//! reaches this file. The actions themselves are window chrome plus opening the data / log directory and the
//! project page, and quitting, which the tray already offers; nothing here takes a path or a URL from the page.
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;

use serde_json::{json, Value};
use tauri::ipc::CapabilityBuilder;
use tauri::{AppHandle, Manager, Url, Webview, WebviewWindow};

use crate::console_window::LABEL;

/// The one command the page may invoke, and the permission the ACL manifest generates for it.
pub const COMMAND: &str = "window_shell";
pub const PERMISSION: &str = "allow-window-shell";
pub const HOMEPAGE: &str = "https://github.com/muxigame/agent-nexus";
const ZOOM_RANGE: (f64, f64) = (0.5, 2.0);

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    State,
    Minimize,
    ToggleMaximize,
    Close,
    StartDragging,
    ToggleFullscreen,
    Zoom(f64),
    OpenDataDir,
    OpenLogDir,
    OpenHomepage,
    Quit,
    /// What a native menu shows (winbar.js `menuStateCode`, 0..=47): the 外观 / 风格 checks, 后退 / 前进 enabled.
    MenuState(u8),
}

impl Action {
    /// The page's words (winbar.js WINDOW_ACTIONS); anything else is refused.
    pub fn parse(action: &str, value: Option<f64>) -> Result<Self, String> {
        Ok(match action {
            "state" => Self::State,
            "minimize" => Self::Minimize,
            "toggle_maximize" => Self::ToggleMaximize,
            "close" => Self::Close,
            "start_dragging" => Self::StartDragging,
            "toggle_fullscreen" => Self::ToggleFullscreen,
            "zoom" => {
                let value = value.filter(|v| v.is_finite()).ok_or("zoom needs a number")?;
                Self::Zoom(value.clamp(ZOOM_RANGE.0, ZOOM_RANGE.1))
            }
            "open_data_dir" => Self::OpenDataDir,
            "open_log_dir" => Self::OpenLogDir,
            "open_homepage" => Self::OpenHomepage,
            "quit" => Self::Quit,
            "menu_state" => {
                let value = value.filter(|v| v.fract() == 0.0 && (0.0..=47.0).contains(v)).ok_or("menu_state needs 0..=47")?;
                Self::MenuState(value as u8)
            }
            other => return Err(format!("unknown window action {other:?}")),
        })
    }
}

/// Remote capabilities already added, by URL pattern (adding one twice would only duplicate it). Tauri cannot
/// remove a capability: one for an address the console no longer has (a port changed in the configuration, a
/// URL given on the command line) stays, so [`window_shell`] also checks that the calling page is the console
/// the window is meant to show now ([`may_call`]).
#[derive(Default)]
pub struct ConsoleAcl(Mutex<HashSet<String>>);

/// The remote-capability URL pattern for the console at `url`: its exact scheme, host and port, any path.
/// Only the loopback HTTP console qualifies (the same rule as bootstrap.rs `local_url`, without IPv6, whose
/// bracketed host a URL pattern cannot express).
pub fn console_pattern(url: &Url) -> Option<String> {
    if url.scheme() != "http" { return None; }
    let host = url.host_str().filter(|host| matches!(*host, "127.0.0.1" | "localhost"))?;
    let port = url.port_or_known_default()?;
    Some(format!("http://{host}:{port}/*"))
}

/// Let the console at `url` (and only it) call [`window_shell`] in the console window. The startup page gets only the window command.
pub fn allow_console(app: &AppHandle, url: &Url) {
    let _ = allow_window(app, url, LABEL);
}

/// Apply the exact-origin ACL to one literal window label.
pub fn allow_window(app: &AppHandle, url: &Url, label: &str) -> bool {
    let Some(pattern) = console_pattern(url) else { return false; };
    let state = app.state::<ConsoleAcl>();
    let mut added = state.0.lock().unwrap();
    let identifier = format!("local-{label}-{}", pattern.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '-' }).collect::<String>());
    if added.contains(&identifier) { return true; }
    let capability = CapabilityBuilder::new(identifier.clone()).remote(pattern).local(false).window(label).permission(PERMISSION);
    match app.add_capability(capability) {
        Ok(()) => { added.insert(identifier); true }
        Err(error) => { eprintln!("Cannot authorize window controls: {error}"); false }
    }
}

/// The page in the console window may use the bar's actions: the startup page, or the console at its current
/// address (`console`, console_window.rs `console_target`) -- not an earlier address that still has a capability.
pub fn may_call(page: &Url, console: Option<&Url>) -> bool {
    crate::console_window::is_startup_url(page) || console.is_some_and(|console| crate::console_window::same_origin(page, console))
}

fn platform() -> &'static str {
    if cfg!(target_os = "windows") { "windows" } else if cfg!(target_os = "macos") { "macos" } else { "linux" }
}

/// The initialization script of the console window: defines `window.__ANX_DESKTOP__` (the bridge winbar.js and
/// appearance.js look for) on the startup page and the loopback console only, in the top frame. It grants
/// nothing by itself -- the ACL decides -- it only tells the page it is inside the desktop app.
pub fn bridge_script(install: &str) -> String {
    let info = json!({
        "shell": "tauri", "platform": platform(), "controls": !cfg!(target_os = "macos"),
        "version": env!("CARGO_PKG_VERSION"), "install": install,
    });
    format!(r#"(function () {{
  if (window.top !== window) return;
  var l = window.location;
  var local = l.protocol === "tauri:" || l.hostname === "tauri.localhost";
  var loopback = l.protocol === "http:" && (l.hostname === "127.0.0.1" || l.hostname === "localhost");
  if (!local && !loopback) return;
  var info = {info};
  info.call = function (action, value) {{
    var ipc = window.__TAURI_INTERNALS__;
    if (!ipc || typeof ipc.invoke !== "function") return Promise.reject(new Error("no ipc"));
    return ipc.invoke("{COMMAND}", {{ action: String(action), value: typeof value === "number" ? value : null }});
  }};
  Object.defineProperty(window, "__ANX_DESKTOP__", {{ value: Object.freeze(info), writable: false, configurable: false }});
{FALLBACK_BAR}
}})();"#, FALLBACK_BAR = FALLBACK_BAR)
}

/// A page of the console's origin that has no bar of its own (an error the core answered with instead of the
/// console) still gets a thin strip that moves, reloads and closes the window, which has no native title bar.
/// It leaves as soon as the console's own bar (`.winbar`) or the startup page's (`#winbar`) is there.
/// (The Ubuntu launcher's window has a GTK header bar and needs none.)
pub const FALLBACK_BAR: &str = r#"  window.addEventListener("load", function () { setTimeout(function () {
    var has = function () { return document.querySelector(".winbar, #winbar"); };
    if (has() || !document.body) return;
    var act = function (action) { try { Promise.resolve(info.call(action)).catch(function () {}); } catch (e) {} };
    var strip = document.createElement("div");
    strip.id = "anx-fallback-bar";
    strip.setAttribute("style", "position:fixed;z-index:2147483647;top:0;left:0;right:0;height:32px;display:flex;justify-content:flex-end;background:rgba(127,127,127,.14);font:13px system-ui,sans-serif");
    var button = function (label, run) {
      var b = document.createElement("button");
      b.type = "button"; b.textContent = label; b.onclick = run;
      b.setAttribute("style", "border:0;background:none;color:inherit;padding:0 14px;cursor:default");
      strip.appendChild(b);
    };
    button("重新加载", function () { location.reload(); });
    if (info.controls) { button("最小化", function () { act("minimize"); }); button("关闭", function () { act("close"); }); }
    strip.addEventListener("mousedown", function (e) {
      if (e.button !== 0 || e.target !== strip) return;
      e.preventDefault(); act(e.detail === 2 ? "toggle_maximize" : "start_dragging");
    });
    document.body.appendChild(strip);
    new MutationObserver(function (_, observer) { if (has()) { strip.remove(); observer.disconnect(); } })
      .observe(document.body, { childList: true, subtree: true });
  }, 2500); });"#;

/// The console window's hooks into this file (console_window.rs [`Chrome`]).
pub fn chrome() -> crate::console_window::Chrome {
    let install = if crate::system::system_mode() { "system" } else { "user" };
    crate::console_window::Chrome { script: bridge_script(install), allow: allow_console,
        viewer: |app, url, label| {
            if cfg!(target_os = "windows") && crate::console_window::desktop_caption_label(url).as_deref() == Some(label)
                && allow_window(app, url, label) { Some(viewer_caption_script()) } else { None }
        },
        sync: sync_state, external: |url| { let _ = open_external(url.as_str()); } }
}

/// The window's state for the bar (the maximise / restore glyph, the dimmed inactive bar).
pub fn state_of(window: &WebviewWindow) -> Value {
    json!({
        "maximized": window.is_maximized().unwrap_or(false),
        "fullscreen": window.is_fullscreen().unwrap_or(false),
        "focused": window.is_focused().unwrap_or(true),
    })
}

pub fn sync_state(window: &WebviewWindow) {
    let state = state_of(window);
    let _ = window.eval(format!(
        "window.__ANX_WINDOW__={state};window.dispatchEvent(new CustomEvent('anx:window',{{detail:window.__ANX_WINDOW__}}));"
    ));
}

fn open_external(target: &str) -> std::io::Result<()> {
    #[cfg(target_os = "windows")]
    let mut command = if target.starts_with("https://") {
        let mut command = Command::new("rundll32.exe");
        command.args(["url.dll,FileProtocolHandler", target]);
        command
    } else {
        let mut command = Command::new("explorer.exe");
        command.arg(target);
        command
    };
    #[cfg(target_os = "macos")]
    let mut command = { let mut command = Command::new("open"); command.arg(target); command };
    #[cfg(not(any(target_os = "windows", target_os = "macos")))]
    let mut command = { let mut command = Command::new("xdg-open"); command.arg(target); command };
    let mut child = command.spawn()?;
    std::thread::spawn(move || { let _ = child.wait(); });
    Ok(())
}

/// The data directory's log folder (the core writes `.anx/logs/anx.log`); the data directory while it has none.
pub fn log_dir(root: &Path) -> PathBuf {
    let logs = root.join(".anx").join("logs");
    if logs.is_dir() { logs } else { root.to_path_buf() }
}

fn open_dir(path: Option<PathBuf>) -> Result<(), String> {
    let path = path.ok_or("还不知道数据目录")?;
    open_external(&path.to_string_lossy()).map_err(|error| format!("无法打开 {}：{error}", path.display()))
}

fn viewer_may_call(label: &str, page: &Url, console: Option<&Url>, action: Action) -> bool {
    matches!(action, Action::State | Action::Minimize | Action::ToggleMaximize | Action::Close | Action::StartDragging)
        && console_pattern(page).is_some()
        && console.is_some_and(|url| crate::console_window::same_origin(page, url))
        && crate::console_window::desktop_caption_label(page).as_deref() == Some(label)
}

/// An independent viewer gets an own-window caption, not the console bridge or menus.
pub fn viewer_caption_script() -> String {
    format!(r#"(function () {{
  if (window.top !== window) return;
  var info = {{ controls: true, call: function (action) {{
    return window.__TAURI_INTERNALS__.invoke("{COMMAND}", {{ action: String(action), value: null }});
  }} }};
  Object.defineProperty(window, "__ANX_VIEWER_CAPTION__", {{ value: Object.freeze(info) }});
  {FALLBACK_BAR}
}})();"#)
}

#[tauri::command]
pub fn window_shell(app: AppHandle, webview: Webview, action: String, value: Option<f64>) -> Result<Value, String> {
    let label = webview.label();
    let page = webview.url().map_err(|error| error.to_string())?;
    let console = crate::console_window::console_target(&app);
    let action = Action::parse(&action, value)?;
    if label == LABEL {
        if !may_call(&page, console.as_ref()) { return Err("not the current console".into()); }
    } else if !viewer_may_call(label, &page, console.as_ref(), action) {
        return Err("not an authorized viewer action".into());
    }
    let window = app.get_webview_window(label).ok_or("window unavailable")?;
    perform(&app, Some(&window), action)?;
    // quit and menu_state are fire-and-forget (menu_state comes only from macOS / GTK, which ignore the answer)
    if matches!(action, Action::Quit | Action::MenuState(_)) { return Ok(Value::Null); }
    Ok(state_of(&window))
}

/// Run one window action (the page's command, or the macOS menu bar's, app_menu.rs). Without a window only the
/// directory, homepage and quit actions do anything.
pub fn perform(app: &AppHandle, window: Option<&WebviewWindow>, action: Action) -> Result<(), String> {
    let result = |r: tauri::Result<()>| r.map_err(|error| error.to_string());
    match (action, window) {
        (Action::OpenDataDir, _) => return open_dir(crate::bootstrap::data_root(app)),
        (Action::OpenLogDir, _) => return open_dir(crate::bootstrap::data_root(app).map(|root| log_dir(&root))),
        (Action::OpenHomepage, _) => return open_external(HOMEPAGE).map_err(|error| error.to_string()),
        (Action::Quit, _) => { crate::bootstrap::quit(app); return Ok(()); }
        (Action::MenuState(code), _) => {
            crate::app_menu::sync(app, code);
            crate::app_menu::page_ready(app, window);
            return Ok(());
        }
        (_, None) => return Ok(()),
        (Action::State, Some(_)) => {}
        (Action::Minimize, Some(window)) => result(window.minimize())?,
        (Action::ToggleMaximize, Some(window)) => {
            if window.is_fullscreen().unwrap_or(false) { result(window.set_fullscreen(false))?; }
            else if window.is_maximized().unwrap_or(false) { result(window.unmaximize())?; }
            else { result(window.maximize())?; }
        }
        (Action::Close, Some(window)) => result(window.close())?,
        (Action::StartDragging, Some(window)) => result(window.start_dragging())?,
        (Action::ToggleFullscreen, Some(window)) => result(window.set_fullscreen(!window.is_fullscreen().unwrap_or(false)))?,
        (Action::Zoom(scale), Some(window)) => result(window.set_zoom(scale))?,
    }
    // Maximise and fullscreen finish later; their Resized event syncs the bar again (console_window.rs).
    if let Some(window) = window { sync_state(window); }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tauri::utils::acl::RemoteUrlPattern;

    fn url(text: &str) -> Url { text.parse().unwrap() }

    #[test]
    fn viewer_only_actuates_its_own_caption_at_the_current_console() {
        let main = url("http://127.0.0.1:8399/");
        let page = url("http://127.0.0.1:8399/#/desktop/pc?screen=1&solo=1");
        let label = crate::console_window::desktop_caption_label(&page).unwrap();
        for action in [Action::State, Action::Minimize, Action::ToggleMaximize, Action::Close, Action::StartDragging] {
            assert!(viewer_may_call(&label, &page, Some(&main), action));
            assert!(!viewer_may_call("popup-1", &page, Some(&main), action));
            assert!(!viewer_may_call(&label, &page, None, action));
            let other = url("http://127.0.0.1:8399/#/desktop/pc?screen=2&solo=1");
            assert!(!viewer_may_call(&label, &other, Some(&main), action));
            let wrong_origin = url("http://localhost:8399/");
            assert!(!viewer_may_call(&label, &page, Some(&wrong_origin), action));
        }
        for action in [Action::Quit, Action::OpenDataDir, Action::OpenLogDir, Action::OpenHomepage,
            Action::ToggleFullscreen, Action::Zoom(1.0), Action::MenuState(0)] {
            assert!(!viewer_may_call(&label, &page, Some(&main), action));
        }
    }

    #[test]
    fn only_the_loopback_console_gets_a_pattern_and_it_matches_only_that_origin() {
        let pattern = console_pattern(&url("http://127.0.0.1:8399/#/settings")).unwrap();
        assert_eq!(pattern, "http://127.0.0.1:8399/*");
        let compiled: RemoteUrlPattern = pattern.parse().unwrap();
        for ok in ["http://127.0.0.1:8399/", "http://127.0.0.1:8399/#/chat?new=1", "http://127.0.0.1:8399/cloud?invite=x"] {
            assert!(compiled.test(&url(ok)), "{ok}");
        }
        for bad in ["http://127.0.0.1:8400/", "https://127.0.0.1:8399/", "http://localhost:8399/", "http://127.0.0.2:8399/",
                    "http://evil.example:8399/", "http://127.0.0.1.evil.example:8399/", "tauri://localhost/index.html"] {
            assert!(!compiled.test(&url(bad)), "{bad}");
        }
        assert_eq!(console_pattern(&url("http://localhost:9000/")).as_deref(), Some("http://localhost:9000/*"));
        for refused in ["https://127.0.0.1:8399/", "http://192.168.1.2:8399/", "http://[::1]:8399/", "http://example.com/", "tauri://localhost/"] {
            assert!(console_pattern(&url(refused)).is_none(), "{refused}");
        }
    }

    #[test]
    fn only_the_startup_page_and_the_current_console_may_act_on_the_window() {
        let console = url("http://127.0.0.1:8399/#/chat");
        for ok in ["tauri://localhost/index.html", "http://tauri.localhost/index.html", "http://127.0.0.1:8399/", "http://127.0.0.1:8399/cloud?x=1"] {
            assert!(may_call(&url(ok), Some(&console)), "{ok}");
        }
        // an earlier address keeps its capability (Tauri cannot drop one); the command refuses it
        for bad in ["http://127.0.0.1:8400/", "http://localhost:8399/", "https://127.0.0.1:8399/", "http://evil.example/", "about:blank"] {
            assert!(!may_call(&url(bad), Some(&console)), "{bad}");
        }
        assert!(!may_call(&url("http://127.0.0.1:8399/"), None), "no console yet: only the startup page");
        assert!(may_call(&url("tauri://localhost/index.html"), None));
        // the window follows only these two (and a blank page); everything else opens in the browser
        use crate::console_window::may_show;
        assert!(may_show(&url("http://127.0.0.1:8399/#/x"), Some(&console)) && may_show(&url("about:blank"), Some(&console)));
        for bad in ["https://github.com/muxigame/agent-nexus", "http://127.0.0.1:9000/", "file:///etc/passwd"] {
            assert!(!may_show(&url(bad), Some(&console)), "{bad}");
        }
    }

    #[test]
    fn the_startup_page_capability_is_local_and_grants_only_the_window_command() {
        let file: Value = serde_json::from_str(include_str!("../capabilities/startup.json")).unwrap();
        assert_eq!(file["windows"], json!([LABEL]));
        assert!(file.get("remote").is_none(), "no remote origin in the static capability");
        assert_ne!(file["local"], json!(false));
        assert_eq!(file["permissions"], json!([PERMISSION]));
    }

    #[test]
    fn every_action_the_page_sends_is_known_and_nothing_else_is() {
        let page = include_str!("../../../agent_nexus/static/ui/winbar.js");
        let start = page.find("export const WINDOW_ACTIONS = [").unwrap();
        let list = &page[start..start + page[start..].find("];").unwrap()];
        let actions: Vec<&str> = list.split('"').skip(1).step_by(2).collect();
        assert_eq!(actions.len(), 12);
        for action in actions { assert!(Action::parse(action, Some(1.0)).is_ok(), "{action}"); }
        assert!(Action::parse("eval", None).is_err());
        assert!(Action::parse("open", None).is_err());
        assert!(Action::parse("zoom", None).is_err());
        assert_eq!(Action::parse("zoom", Some(9.0)).unwrap(), Action::Zoom(2.0));
        assert_eq!(Action::parse("zoom", Some(0.1)).unwrap(), Action::Zoom(0.5));
        assert!(Action::parse("zoom", Some(f64::NAN)).is_err());
        assert_eq!(Action::parse("menu_state", Some(23.0)).unwrap(), Action::MenuState(23));
        for bad in [None, Some(48.0), Some(-1.0), Some(1.5), Some(f64::NAN)] { assert!(Action::parse("menu_state", bad).is_err(), "{bad:?}"); }
    }

    #[test]
    fn the_bridge_is_defined_only_for_the_startup_page_and_the_loopback_console() {
        let script = bridge_script("user");
        assert!(script.contains(r#"ipc.invoke("window_shell""#));
        assert!(!script.contains("info.permissions"), "the console asks for macOS permissions over HTTP");
        assert!(script.contains("window.top !== window"));
        assert!(script.contains(r#"l.hostname === "127.0.0.1" || l.hostname === "localhost""#));
        assert!(script.contains(r#"l.protocol === "tauri:" || l.hostname === "tauri.localhost""#));
        assert!(script.contains(&format!(r#""platform":"{}""#, platform())));
        assert!(script.contains(r#""install":"user""#));
        assert!(script.contains(&format!(r#""controls":{}"#, !cfg!(target_os = "macos"))));
        assert!(script.contains(r#"document.querySelector(".winbar, #winbar")"#) && script.contains("anx-fallback-bar"));
        // the Ubuntu launcher's window has a native header bar: no fallback strip there
        let launcher = include_str!("../../../packaging/ubuntu/ubuntu_launcher.py");
        assert!(!launcher.contains("anx-fallback-bar"));
    }

    #[test]
    fn logs_open_in_the_log_folder_once_it_exists() {
        let root = std::env::temp_dir().join(format!("anx-winbar-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        assert_eq!(log_dir(&root), root);
        std::fs::create_dir_all(root.join(".anx/logs")).unwrap();
        assert_eq!(log_dir(&root), root.join(".anx").join("logs"));
        let _ = std::fs::remove_dir_all(&root);
    }
}
