//! The windows of remote tabs (agent_nexus/static/ui/tab-window.js, docs/design.md §22.12) and what happens *between*
//! them: a tab dragged out of one becomes a window under the pointer, a tab held over another window's bar opens a
//! place there, and joins it when the button is let go.
//!
//! A page can only draw inside its own window and cannot see the others, so none of this is the page's: it says that
//! a tab left its bar ([`Ask`] `tear`, or `lift` for a window's only tab, which moves the window itself). From then on
//! [`follow`] owns the drag. It reads the pointer and the button from the system, moves a real window, and compares
//! the pointer with every window's bar -- each page reports where its own is (`sync`). The pages only hear about it:
//! `over` / `leave` (open or close a place), `adopt` (the tab is yours; a running terminal is taken over by its
//! session id, agent_nexus/term_sessions.py). The window the tab came in is closed once the new one `adopted` it.
//! A remote desktop's picture goes with its tab (picture.rs).
//!
//! One blank window is kept ready while there are others (`spare`): making a WebView takes a few hundred
//! milliseconds, too long for something that must already be under the pointer. On Windows it is shown but cloaked:
//! a hidden window's page draws nothing until it is shown, and its first moments would be empty.
//!
//! Who may call the command: these windows' pages, on the console's current origin only (a runtime capability for
//! the labels `view-*`, plus [`may_ask`]). A tab's description is data to this file: it goes from page to page.
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::ipc::CapabilityBuilder;
use tauri::webview::{Color, NewWindowResponse};
use tauri::{AppHandle, LogicalPosition, LogicalSize, Manager, PhysicalPosition, PhysicalSize, Position, Url, Webview,
    WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};

use crate::picture;
use crate::console_window::{console_pattern, console_target, profile, same_origin, state_of, LABEL, POPUP_CLOSE_SCRIPT, POPUP_CLOSE_URL};

/// The pages' command and the permission the ACL manifest (build.rs) generates for it.
pub const COMMAND: &str = "tab_window";
pub const PERMISSION: &str = "allow-tab-window";
const PREFIX: &str = "view-";
/// The bar and the terminal's background (ui.css .tabwin): no white frame before the page is there. The page itself
/// is transparent where it draws nothing, for the pictures behind it; the window ignores the 0.
const BACKGROUND: Color = Color(0x0e, 0x11, 0x16, if cfg!(windows) { 0 } else { 0xff });
const SIZE: LogicalSize<f64> = LogicalSize::new(1100.0, 740.0);
const SPARE_AFTER: Duration = Duration::from_millis(1200);
const TICK: Duration = Duration::from_millis(7);
/// A window that took a tab says so within this time, else the tab's own window comes back.
const ADOPT_TIMEOUT: Duration = Duration::from_secs(6);
/// While a tab is held over a bar it may wander this far off it (CSS px) before the place closes again.
const LINGER: f64 = 14.0;

// ---------------------------------------------------------------- geometry
// One unit for the pointer and the windows on every screen: points on macOS (a screen's own scale does not matter
// there), physical pixels elsewhere. ``unit`` is how many of them a CSS pixel of the page is.

#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Point { x: f64, y: f64 }

#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Rect { x: f64, y: f64, width: f64, height: f64 }

impl Rect {
    fn contains(&self, p: Point, margin: f64) -> bool {
        p.x >= self.x - margin && p.x < self.x + self.width + margin && p.y >= self.y - margin && p.y < self.y + self.height + margin
    }
}

/// Where a page says its bar is, in its own CSS pixels, and the links its tabs answer to.
#[derive(Clone, Debug, Default, PartialEq)]
struct Bar { rect: Rect, tab: Point, dpr: f64, keys: Vec<String> }

impl Bar {
    fn parse(payload: &Value) -> Option<Self> {
        let number = |v: &Value| v.as_f64().filter(|n| n.is_finite() && n.abs() < 100_000.0);
        let (bar, tab) = (&payload["bar"], &payload["tab"]);
        Some(Self {
            rect: Rect { x: number(&bar["x"])?, y: number(&bar["y"])?, width: number(&bar["width"])?, height: number(&bar["height"])? },
            tab: Point { x: number(&tab["x"])?, y: number(&tab["y"])? },
            dpr: number(&payload["dpr"]).filter(|n| (0.2..=16.0).contains(n)).unwrap_or(1.0),
            keys: payload["keys"].as_array().map(|keys| keys.iter().filter_map(|k| k.as_str().map(str::to_owned)).take(200).collect()).unwrap_or_default(),
        })
    }
}

/// A window's content area and the size of its CSS pixels, read once per drag (only the dragged one moves).
#[derive(Clone, Copy, Debug, PartialEq)]
struct Frame { origin: Point, unit: f64 }

impl Frame {
    fn to_screen(self, rect: Rect) -> Rect {
        Rect { x: self.origin.x + rect.x * self.unit, y: self.origin.y + rect.y * self.unit, width: rect.width * self.unit, height: rect.height * self.unit }
    }
    fn to_page(self, p: Point) -> f64 { (p.x - self.origin.x) / self.unit }
}

fn frame_of(window: &WebviewWindow, dpr: f64) -> Option<Frame> {
    let origin = window.inner_position().ok()?;
    let scale = if cfg!(target_os = "macos") { window.scale_factor().ok()? } else { 1.0 };
    Some(Frame { origin: Point { x: f64::from(origin.x) / scale, y: f64::from(origin.y) / scale }, unit: unit(window, dpr) })
}

/// How many of the window's units a CSS pixel of its page is, by what the page says its pixel ratio is.
pub fn unit(window: &WebviewWindow, dpr: f64) -> f64 { if cfg!(target_os = "macos") { dpr / window.scale_factor().unwrap_or(1.0) } else { dpr } }

/// The bar under the pointer: the one it is already over keeps it a little longer; among several, the front window's.
fn bar_under(p: Point, bars: &[(String, Rect, f64)], held: Option<&str>, front: impl Fn(&str) -> bool) -> Option<String> {
    if let Some((label, ..)) = bars.iter().find(|(label, rect, unit)| Some(label.as_str()) == held && rect.contains(p, LINGER * unit)) {
        return Some(label.clone());
    }
    bars.iter().find(|(label, rect, _)| rect.contains(p, 0.0) && front(label)).map(|(label, ..)| label.clone())
}

// ---------------------------------------------------------------- state

#[derive(Default)]
struct Inner {
    next: u64,
    bars: HashMap<String, Bar>,
    /// the windows' labels, the one used last at the end
    order: Vec<String>,
    /// tabs for windows whose page has not asked yet (`ready`)
    pending: HashMap<String, Value>,
    /// windows whose page is up and has no tab
    idle: HashSet<String>,
    spare: Option<String>,
    dragging: bool,
    /// the window a tab was dropped from, until the other one has it
    leaving: Option<String>,
}

pub struct TabWindows {
    inner: Mutex<Inner>,
    build: Mutex<()>,
    authorized: Mutex<HashSet<String>>,
    /// what a page of the console without a bar of its own gets (window_shell.rs FALLBACK_BAR)
    fallback: &'static str,
    /// where FFmpeg's libraries are, for the pictures
    ffmpeg: fn(&AppHandle) -> Option<PathBuf>,
}

impl TabWindows {
    pub fn new(fallback: &'static str, ffmpeg: fn(&AppHandle) -> Option<PathBuf>) -> Self {
        Self { inner: Mutex::default(), build: Mutex::new(()), authorized: Mutex::default(), fallback, ffmpeg }
    }
}

fn inner(app: &AppHandle) -> std::sync::MutexGuard<'_, Inner> {
    app.state::<TabWindows>().inner().inner.lock().unwrap_or_else(|e| e.into_inner())
}

fn tell(window: &WebviewWindow, detail: Value) {
    let _ = window.eval(format!("window.dispatchEvent(new CustomEvent('anx:tabs',{{detail:{detail}}}));"));
}

// ---------------------------------------------------------------- addresses

/// What a viewer's address asks for (viewer-window.js viewerRoute, tab-layout.js specFromRoute): the tab, null for a
/// window that is given one; None when it is not a viewer's.
pub fn viewer_tab(url: &Url) -> Option<Value> {
    if url.as_str().len() > 4096 { return None; }
    let (route, query) = url.fragment()?.split_once('?')?;
    let query: HashMap<String, String> = Url::parse(&format!("q:?{query}")).ok()?.query_pairs().into_owned().collect();
    let get = |key: &str| query.get(key).map(String::as_str).unwrap_or("");
    if route == "/viewer" { return (get("viewer") == "1").then_some(Value::Null); }
    let (kind, device) = route.strip_prefix('/')?.split_once('/')?;
    if !matches!(kind, "terminal" | "desktop" | "server") || device.is_empty() || device.contains('/') { return None; }
    let solo = kind == "desktop" && get("solo") == "1";
    if get("viewer") != "1" && !solo { return None; }
    let device = percent_decode(device)?;
    let screen = get("screen").parse::<u8>().ok().filter(|n| *n < 100);
    let mut tab = json!({"kind": kind, "device": device, "gateway": get("gateway"), "shell": get("shell"), "run": get("run")});
    if let Some(screen) = screen { tab["screen"] = json!(screen); tab["only"] = json!(solo); }
    Some(tab)
}

fn percent_decode(text: &str) -> Option<String> {
    let mut out = Vec::with_capacity(text.len());
    let mut bytes = text.bytes();
    while let Some(b) = bytes.next() {
        if b != b'%' { out.push(b); continue; }
        let hex = [bytes.next()?, bytes.next()?];
        out.push(u8::from_str_radix(std::str::from_utf8(&hex).ok()?, 16).ok()?);
    }
    String::from_utf8(out).ok()
}

/// The link a tab answers to (tab-layout.js tabKey): opening it again goes to the window that has it.
fn tab_key(tab: &Value) -> String {
    let screen = if tab["only"] == json!(true) { tab["screen"].clone() } else { Value::Null };
    let gateway = if tab["device"].as_str().is_some_and(|d| d.starts_with("peer.")) { "" } else { tab["gateway"].as_str().unwrap_or("") };
    json!([tab["kind"], tab["device"], gateway, screen]).to_string()
}

fn blank_address(console: &Url) -> Url {
    let mut url = console.clone();
    url.set_path("/");
    url.set_query(None);
    url.set_fragment(Some("/viewer?viewer=1"));
    url
}

// ---------------------------------------------------------------- windows

/// ``window.__ANX_VIEWER_CAPTION__``: the page draws the window's bar (winbar.js mountViewerCaption) and has a way to
/// talk about tabs (tab-host.js nativeHost).
/// ``window.__ANX_PICTURE__``: this app draws the remote desktops' pictures (desktop-native.js).
fn script(fallback: &str, decodes: &Value) -> String {
    let platform = if cfg!(target_os = "windows") { "windows" } else if cfg!(target_os = "macos") { "macos" } else { "linux" };
    format!(r#"(function () {{
  if (window.top !== window) return;
  var ask = function (action, payload) {{
    var ipc = window.__TAURI_INTERNALS__;
    if (!ipc || typeof ipc.invoke !== "function") return Promise.reject(new Error("no ipc"));
    var body = Object.assign({{ dpr: window.devicePixelRatio || 1 }}, payload || {{}});
    return ipc.invoke("{COMMAND}", {{ action: String(action), payload: body }});
  }};
  var info = {{ platform: "{platform}", controls: {controls}, call: function (action) {{ return ask(action); }}, tabs: ask }};
  Object.defineProperty(window, "__ANX_VIEWER_CAPTION__", {{ value: Object.freeze(info) }});
  var tell = function (message) {{
    window.__TAURI_INTERNALS__.invoke("{picture}", {{ message: Object.assign({{ dpr: window.devicePixelRatio || 1 }}, message) }})
      .catch(function (error) {{ console.warn("remote picture:", error); }});
  }};
  Object.defineProperty(window, "__ANX_PICTURE__", {{ value: Object.freeze({{ decodes: {decodes}, tell: tell }}) }});
{fallback}
}})();"#, controls = !cfg!(target_os = "macos"), picture = picture::COMMAND)
}

/// Let these windows' pages -- the console at its exact origin, in windows labelled ``view-*`` -- use the command.
fn authorize(app: &AppHandle, console: &Url) -> bool {
    let Some(pattern) = console_pattern(console) else { return false };
    let state = app.state::<TabWindows>();
    let mut done = state.authorized.lock().unwrap_or_else(|e| e.into_inner());
    if done.contains(&pattern) { return true; }
    let name: String = pattern.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '-' }).collect();
    let capability = CapabilityBuilder::new(format!("remote-tabs-{name}")).remote(pattern.clone()).local(false)
        .window(format!("{PREFIX}*")).permission(PERMISSION).permission(picture::PERMISSION);
    match app.add_capability(capability) {
        Ok(()) => { done.insert(pattern); true }
        Err(error) => { eprintln!("Cannot authorize the remote windows: {error}"); false }
    }
}

/// A window for tabs, hidden. Never on the main thread or in a WebView's callback: WebView2 creation deadlocks there.
fn build(app: &AppHandle, size: LogicalSize<f64>) -> Result<WebviewWindow, String> {
    let state = app.state::<TabWindows>();
    let _one = state.build.lock().unwrap_or_else(|e| e.into_inner());
    let console = console_target(app).ok_or("the console is not there yet")?;
    if !authorize(app, &console) { return Err("not a local console".into()); }
    let label = { let mut inner = inner(app); inner.next += 1; format!("{PREFIX}{}", inner.next) };
    let url = blank_address(&console);
    let (origin, closer, own) = (url.clone(), app.clone(), label.clone());
    let (opener, opener_origin, parent) = (app.clone(), url.clone(), label.clone());
    let mut builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(url))
        .title("Agent Nexus").visible(false).background_color(BACKGROUND).disable_drag_drop_handler()
        .inner_size(size.width.clamp(420.0, 4000.0), size.height.clamp(280.0, 3000.0)).min_inner_size(420.0, 280.0)
        .initialization_script(POPUP_CLOSE_SCRIPT).initialization_script(script(state.fallback, picture::decodes(|| (state.ffmpeg)(app))))
        .on_new_window(move |next, features| {
            if same_origin(&next, &opener_origin) && viewer_tab(&next).is_some() {
                let (app, size, parent) = (opener.clone(), features.size(), parent.clone());
                thread::spawn(move || open(&app, &next, size, &parent));
            }
            NewWindowResponse::Deny
        })
        // the page's window.close() (console_window.rs POPUP_CLOSE_SCRIPT), off the navigation callback
        .on_navigation(move |next| {
            if next.as_str() == POPUP_CLOSE_URL {
                close(&closer, &own);
                return false;
            }
            next.as_str() == "about:blank" || same_origin(next, &origin)
        })
        .on_document_title_changed(|window, title| { let _ = window.set_title(&title); });
    #[cfg(target_os = "macos")]
    {
        builder = builder.title_bar_style(tauri::TitleBarStyle::Overlay).hidden_title(true);
    }
    #[cfg(not(target_os = "macos"))]
    { builder = builder.decorations(false).shadow(true); }
    if let Some(profile) = profile(app) { builder = builder.data_directory(profile); }
    let window = builder.build().map_err(|error| error.to_string())?;
    #[cfg(target_os = "macos")]
    crate::console_window::centre_lights(&window);
    picture::known(app, &window);
    inner(app).order.insert(0, label.clone());  // behind the others until it is used
    let (events, own) = (app.clone(), label);
    window.on_window_event(move |event| match event {
        WindowEvent::Resized(_) | WindowEvent::Focused(_) => {
            if matches!(event, WindowEvent::Focused(true)) {
                let mut inner = inner(&events);
                inner.order.retain(|label| label != &own);
                inner.order.push(own.clone());
            }
            if let Some(window) = events.get_webview_window(&own) {
                sync_state(&window);
                if matches!(event, WindowEvent::Resized(_)) {
                    #[cfg(target_os = "macos")]
                    crate::console_window::centre_lights(&window);
                    free_top_edge(&window);
                }
            }
        }
        WindowEvent::Destroyed => { picture::closed(&events, &own); gone(&events, &own); }
        _ => {}
    });
    Ok(window)
}

fn sync_state(window: &WebviewWindow) {
    let _ = window.eval(format!("window.__ANX_WINDOW__={};window.dispatchEvent(new CustomEvent('anx:window',{{detail:window.__ANX_WINDOW__}}));", state_of(window)));
}

fn close(app: &AppHandle, label: &str) {
    let (handle, label) = (app.clone(), label.to_owned());
    let _ = app.run_on_main_thread(move || {
        if let Some(window) = handle.get_webview_window(&label) { let _ = window.destroy(); }
    });
}

/// A window is closed: forget it, and close the spare one with the last of them.
fn gone(app: &AppHandle, label: &str) {
    let spare = {
        let mut inner = inner(app);
        inner.bars.remove(label);
        inner.order.retain(|other| other != label);
        inner.pending.remove(label);
        inner.idle.remove(label);
        if inner.spare.as_deref() == Some(label) { inner.spare = None; }
        let left = app.webview_windows().keys().any(|other| other.starts_with(PREFIX) && other != label && Some(other) != inner.spare.as_ref());
        if left || inner.dragging { None } else { inner.spare.take() }
    };
    if let Some(spare) = spare { close(app, &spare); }
}

/// The spare window, or a new one, with ``tab`` in it; still out of sight ([`reveal`]).
fn window_with(app: &AppHandle, tab: &mut Value, size: LogicalSize<f64>) -> Result<WebviewWindow, String> {
    let ready = {
        let mut inner = inner(app);
        match inner.spare.take() {
            Some(label) if inner.idle.remove(&label) => Some(label),
            other => { inner.spare = other; None }
        }
    };
    if let Some(window) = ready.and_then(|label| app.get_webview_window(&label)) {
        let _ = window.set_size(size);
        picture::go(app, tab, &window, true);
        tell(&window, json!({"type": "adopt", "tab": tab}));
        return Ok(window);
    }
    let window = build(app, size)?;
    picture::go(app, tab, &window, true);
    let label = window.label().to_owned();
    let mut inner = inner(app);
    if inner.idle.remove(&label) {  // its page was up before this line
        drop(inner);
        tell(&window, json!({"type": "adopt", "tab": tab}));
    } else { inner.pending.insert(label, tab.clone()); }
    Ok(window)
}

fn reveal(window: &WebviewWindow) {
    let _ = window.show();
    #[cfg(windows)]
    {
        let _ = window.set_skip_taskbar(false);
        pointer::cloak(window, false);
    }
}

/// Windows: a frameless window has a strip of its own over the page's top edge to be resized by. In full screen there
/// is nothing to resize, and the strip would keep the pointer from the page just where it calls the bar back.
fn free_top_edge(window: &WebviewWindow) {
    if !cfg!(windows) { return; }
    if let (Ok(full), Ok(resizable)) = (window.is_fullscreen(), window.is_resizable()) {
        if full == resizable { let _ = window.set_resizable(!full); }
    }
}

/// Make the next window ahead of time, once things are quiet.
fn stock(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || {
        thread::sleep(SPARE_AFTER);
        {
            let inner = inner(&app);
            let shown = app.webview_windows().keys().any(|label| label.starts_with(PREFIX) && Some(label) != inner.spare.as_ref());
            if inner.spare.is_some() || inner.dragging || !shown { return; }
        }
        if let Ok(window) = build(&app, SIZE) {
            #[cfg(windows)]
            { let _ = window.set_skip_taskbar(true); pointer::cloak(&window, true); }
            let label = window.label().to_owned();
            let extra = { let mut inner = inner(&app); if inner.spare.is_none() { inner.spare = Some(label.clone()); false } else { true } };
            if extra { close(&app, &label); }
        }
    });
}

/// Open a viewer's address (``window.open`` from the console or from one of these windows). True when it is one.
/// A tab that is open already is shown instead. ``parent``: the window it was asked from.
pub fn open(app: &AppHandle, url: &Url, size: Option<LogicalSize<f64>>, parent: &str) -> bool {
    let Some(tab) = viewer_tab(url) else { return false };
    if let Err(error) = show(app, &tab, size, parent) { eprintln!("无法打开新窗口：{error}"); }
    true
}

fn show(app: &AppHandle, tab: &Value, size: Option<LogicalSize<f64>>, parent: &str) -> Result<(), String> {
    let size = size.filter(|s| s.width >= 320.0 && s.height >= 240.0).unwrap_or(SIZE);
    if !tab.is_null() && tab["session"].is_null() {
        let key = tab_key(tab);
        let found = { let inner = inner(app); inner.order.iter().rev().chain(inner.bars.keys()).find(|label| inner.bars.get(*label).is_some_and(|bar| bar.keys.contains(&key))).cloned() };
        if let Some(window) = found.and_then(|label| app.get_webview_window(&label)) {
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
            tell(&window, json!({"type": "select", "key": key}));
            return Ok(());
        }
    }
    let window = window_with(app, &mut tab.clone(), size)?;
    place(app, &window, parent);
    reveal(&window);
    let _ = window.set_focus();
    stock(app);
    Ok(())
}

/// Place a new window on the screen it was asked from (including negative desktop coordinates). A console on the
/// primary screen stays visible: its windows go to a second screen when there is one.
fn place(app: &AppHandle, window: &WebviewWindow, parent: &str) {
    let Some(source) = app.get_webview_window(parent) else { return };
    let mut monitor = source.current_monitor().ok().flatten();
    if parent == LABEL {
        if let Some(current) = &monitor {
            if source.primary_monitor().ok().flatten().is_some_and(|p| p.position() == current.position()) {
                if let Some(other) = source.available_monitors().ok().and_then(|all| all.into_iter()
                    .filter(|m| m.position() != current.position()).min_by_key(|m| (m.position().x, m.position().y))) {
                    monitor = Some(other);
                }
            }
        }
    }
    let (Some(monitor), Ok(size)) = (monitor, window.outer_size()) else { return };
    let area = monitor.work_area();
    let pad = (24.0 * monitor.scale_factor()) as i32;
    let count = { let inner = inner(app); inner.bars.len().saturating_sub(usize::from(inner.spare.is_some())) };
    let offset = pad * (1 + (count.saturating_sub(1) % 5) as i32);
    let inset = |extent: u32, length: u32| offset.min(extent.saturating_sub(length) as i32).max(0);
    let _ = window.set_position(PhysicalPosition::new(area.position.x + inset(area.size.width, size.width), area.position.y + inset(area.size.height, size.height)));
    let room = |extent: u32| extent.saturating_sub(2 * pad as u32);
    if size.width > room(area.size.width) || size.height > room(area.size.height) {
        let _ = window.set_size(PhysicalSize::new(size.width.min(room(area.size.width)), size.height.min(room(area.size.height))));
    }
}

// ---------------------------------------------------------------- the pages' command

fn may_ask(label: &str, page: &Url, console: Option<&Url>) -> bool {
    label.starts_with(PREFIX) && console_pattern(page).is_some() && console.is_some_and(|url| same_origin(page, url)) && viewer_tab(page).is_some()
}

/// A tab a page describes: an object of the two kinds, bounded (its picture is most of it).
fn tab_of(payload: &Value) -> Result<Value, String> {
    let tab = &payload["tab"];
    let known = matches!(tab["kind"].as_str(), Some("terminal" | "desktop" | "server")) && tab["device"].as_str().is_some_and(|d| !d.is_empty());
    if !known || tab.to_string().len() > 600_000 { return Err("not a tab".into()); }
    Ok(tab.clone())
}

/// The remote window whose page asks, if it may.
pub fn asking(app: &AppHandle, webview: &Webview) -> Result<WebviewWindow, String> {
    let page = webview.url().map_err(|error| error.to_string())?;
    if !may_ask(webview.label(), &page, console_target(app).as_ref()) { return Err("not a remote window of this console".into()); }
    app.get_webview_window(webview.label()).ok_or("window unavailable".into())
}

#[tauri::command(async)]
pub fn tab_window(app: AppHandle, webview: Webview, action: String, payload: Value) -> Result<Value, String> {
    let window = asking(&app, &webview)?;
    let label = window.label().to_owned();
    let done = |result: tauri::Result<()>| result.map_err(|error| error.to_string());
    match action.as_str() {
        "state" => {}
        "minimize" => done(window.minimize())?,
        "toggle_maximize" => done(if window.is_maximized().unwrap_or(false) { window.unmaximize() } else { window.maximize() })?,
        "close" => { close(&app, &label); return Ok(Value::Null); }
        "start_dragging" => done(window.start_dragging())?,
        "sync" => {
            let bar = Bar::parse(&payload).ok_or("sync needs the bar's place")?;
            inner(&app).bars.insert(label, bar);
            return Ok(Value::Null);
        }
        "ready" => {
            let mut inner = inner(&app);
            let tab = inner.pending.remove(&label);
            if tab.is_none() { inner.idle.insert(label.clone()); }
            drop(inner);
            picture::end(&app, &label, tab.as_ref().and_then(|tab| tab["picture"].as_str()));
            return Ok(json!({ "tab": tab }));
        }
        "open" => { show_moved(&app, tab_of(&payload)?, &window)?; return Ok(Value::Null); }
        "tear" => { tear(&app, &window, tab_of(&payload)?, grab_of(&payload)?)?; return Ok(Value::Null); }
        "lift" => { lift(&app, window, tab_of(&payload)?, grab_of(&payload)?)?; return Ok(Value::Null); }
        "adopted" => {
            let mut inner = inner(&app);
            if inner.leaving.is_some() && inner.leaving.as_deref() == payload["from"].as_str() {
                let from = inner.leaving.take().unwrap();
                drop(inner);
                close(&app, &from);
            }
            return Ok(Value::Null);
        }
        other => return Err(format!("unknown remote window action {other:?}")),
    }
    Ok(state_of(&window))
}

fn grab_of(payload: &Value) -> Result<Point, String> {
    let number = |v: &Value| v.as_f64().filter(|n| (0.0..=2000.0).contains(n));
    Ok(Point { x: number(&payload["grab"]["x"]).ok_or("no grab point")?, y: number(&payload["grab"]["y"]).ok_or("no grab point")? })
}

/// 移到新窗口, from a tab's menu.
fn show_moved(app: &AppHandle, mut tab: Value, source: &WebviewWindow) -> Result<(), String> {
    let window = window_with(app, &mut tab, logical_size(source))?;
    if let Ok(at) = source.outer_position() {
        let step = (32.0 * source.scale_factor().unwrap_or(1.0)) as i32;
        let _ = window.set_position(PhysicalPosition::new(at.x + step, at.y + step));
    }
    reveal(&window);
    let _ = window.set_focus();
    stock(app);
    Ok(())
}

fn logical_size(window: &WebviewWindow) -> LogicalSize<f64> {
    let scale = window.scale_factor().unwrap_or(1.0);
    window.inner_size().map(|size| size.to_logical(scale)).unwrap_or(SIZE)
}

// ---------------------------------------------------------------- the drag

/// The window that follows the pointer, and where the pointer holds it.
struct Floating {
    window: WebviewWindow,
    tab: Value,
    /// the pointer's place in the window's content, in units
    hold: Point,
    /// from the content's corner to the window's own (a hidden resize border)
    edge: Point,
}

fn begin(app: &AppHandle) -> Result<(), String> {
    let mut inner = inner(app);
    if inner.dragging { return Err("another tab is being dragged".into()); }
    if !pointer::supported() && played().is_none() { return Err("this system does not say where the pointer is".into()); }
    inner.dragging = true;
    Ok(())
}

/// A tab left its bar: put it in a window of its own under the pointer and move that.
fn tear(app: &AppHandle, source: &WebviewWindow, mut tab: Value, grab: Point) -> Result<(), String> {
    begin(app)?;
    let made = if source.is_maximized().unwrap_or(false) { Ok(SIZE) } else { Ok::<_, String>(logical_size(source)) }
        .and_then(|size| window_with(app, &mut tab, size))
        .and_then(|window| floating(app, window, tab, grab, bar_of(app, source.label())));
    match made {
        Ok(floating) => {
            floating.move_to(position().unwrap_or_default());
            reveal(&floating.window);
            let app = app.clone();
            thread::spawn(move || follow(&app, floating));
            Ok(())
        }
        Err(error) => { inner(app).dragging = false; Err(error) }
    }
}

/// The only tab of its window is dragged: the window goes with it.
fn lift(app: &AppHandle, window: WebviewWindow, tab: Value, grab: Point) -> Result<(), String> {
    begin(app)?;
    if window.is_maximized().unwrap_or(false) { let _ = window.unmaximize(); }
    let bar = bar_of(app, window.label());
    match floating(app, window, tab, grab, bar) {
        Ok(floating) => {
            let app = app.clone();
            thread::spawn(move || follow(&app, floating));
            Ok(())
        }
        Err(error) => { inner(app).dragging = false; Err(error) }
    }
}

fn bar_of(app: &AppHandle, label: &str) -> Option<Bar> { inner(app).bars.get(label).cloned() }

fn floating(app: &AppHandle, window: WebviewWindow, tab: Value, grab: Point, like: Option<Bar>) -> Result<Floating, String> {
    // where its only tab is: its own page's word, else the page it came from has the same bar
    let bar = bar_of(app, window.label()).or(like).unwrap_or(Bar { tab: Point { x: 8.0, y: 6.0 }, dpr: window.scale_factor().unwrap_or(1.0), ..Bar::default() });
    let frame = frame_of(&window, bar.dpr).ok_or("the window has no place")?;
    let outer = window.outer_position().map_err(|error| error.to_string())?;
    let scale = if cfg!(target_os = "macos") { window.scale_factor().unwrap_or(1.0) } else { 1.0 };
    Ok(Floating { window, tab, hold: Point { x: (bar.tab.x + grab.x) * frame.unit, y: (bar.tab.y + grab.y) * frame.unit },
        edge: Point { x: frame.origin.x - f64::from(outer.x) / scale, y: frame.origin.y - f64::from(outer.y) / scale } })
}

impl Floating {
    fn move_to(&self, p: Point) {
        let (x, y) = (p.x - self.hold.x - self.edge.x, p.y - self.hold.y - self.edge.y);
        let position: Position = if cfg!(target_os = "macos") { LogicalPosition::new(x, y).into() } else { PhysicalPosition::new(x.round() as i32, y.round() as i32).into() };
        let _ = self.window.set_position(position);
    }
    /// Out of sight (or back) while the tab shows in another window's bar. Not hidden: showing it again would take
    /// the keyboard. macOS keeps a window's edge on the screen wherever it is put, so it turns transparent there.
    fn stow(&self, away: bool) {
        #[cfg(target_os = "macos")]
        pointer::set_alpha(&self.window, if away { 0.0 } else { 1.0 });
        #[cfg(not(target_os = "macos"))]
        if away { let _ = self.window.set_position(PhysicalPosition::new(-30_000, -30_000)); }  // move_to() brings it back
    }
}

/// The pointer as the native test plays it (examples/console_lifecycle.rs): its place and whether the button is down.
/// The app itself never sets it.
pub static PLAYED: Mutex<Option<(f64, f64, bool)>> = Mutex::new(None);

fn played() -> Option<(f64, f64, bool)> { *PLAYED.lock().unwrap_or_else(|e| e.into_inner()) }
fn position() -> Option<Point> { played().map(|(x, y, _)| Point { x, y }).or_else(pointer::position) }
fn pressed() -> bool { played().map_or_else(pointer::pressed, |(.., down)| down) }

/// Move the window with the pointer until the button is let go; then it stays, or its tab joins the window whose bar
/// is under the pointer.
fn follow(app: &AppHandle, mut floating: Floating) {
    let own = floating.window.label().to_owned();
    let mut bars: Vec<(String, Rect, f64)> = Vec::new();
    let mut frames: HashMap<String, Frame> = HashMap::new();
    let others: Vec<(String, Bar)> = {
        let inner = inner(app);
        inner.order.iter().rev().filter(|label| **label != own && inner.spare.as_ref() != Some(*label))
            .filter_map(|label| inner.bars.get(label).filter(|bar| !bar.keys.is_empty()).map(|bar| (label.clone(), bar.clone()))).collect()
    };
    for (label, bar) in others {
        let Some(window) = app.get_webview_window(&label) else { continue };
        if window.is_minimized().unwrap_or(false) || !window.is_visible().unwrap_or(true) { continue; }
        let Some(frame) = frame_of(&window, bar.dpr) else { continue };
        bars.push((label.clone(), frame.to_screen(bar.rect), frame.unit));
        frames.insert(label, frame);
    }
    let mut over: Option<String> = None;
    let mut last = None;
    while pressed() {
        thread::sleep(TICK);
        let Some(p) = position() else { continue };
        if last == Some(p) { continue; }
        last = Some(p);
        let hit = bar_under(p, &bars, over.as_deref(), |label| pointer::in_front(app, label, &floating.window, p));
        if over != hit {
            if let Some(window) = over.as_ref().and_then(|label| app.get_webview_window(label)) { tell(&window, json!({"type": "leave"})); }
        }
        match &hit {
            Some(label) => {
                if let Some(window) = app.get_webview_window(label) {
                    let mut tab = floating.tab.clone();
                    if let Some(tab) = tab.as_object_mut() { tab.remove("poster"); }  // sent on every move
                    tell(&window, json!({"type": "over", "tab": tab, "x": frames[label].to_page(p)}));
                }
                if over.is_none() { floating.stow(true); }
            }
            None => {
                floating.move_to(p);
                if over.is_some() { floating.stow(false); }
            }
        }
        over = hit;
    }
    let p = position().or(last).unwrap_or_default();
    match over.as_ref().and_then(|label| app.get_webview_window(label).map(|window| (label, window))) {
        None => {
            floating.move_to(p);
            let _ = floating.window.set_focus();
        }
        Some((label, target)) => {
            inner(app).leaving = Some(own.clone());
            picture::go(app, &mut floating.tab, &target, false);
            tell(&target, json!({"type": "adopt", "tab": floating.tab, "x": frames[label].to_page(p), "from": own}));
            let _ = target.set_focus();
            let until = Instant::now() + ADOPT_TIMEOUT;
            while Instant::now() < until && inner(app).leaving.as_deref() == Some(&own) { thread::sleep(Duration::from_millis(40)); }
            if inner(app).leaving.take_if(|label| *label == own).is_some() {  // no answer: the tab keeps its window
                picture::go(app, &mut floating.tab, &floating.window, true);
                floating.move_to(p);
                floating.stow(false);
                let _ = floating.window.set_focus();
            }
        }
    }
    inner(app).dragging = false;
    stock(app);
}

/// The pointer and the windows under it, from the system.
#[cfg(target_os = "windows")]
mod pointer {
    use super::Point;
    use std::ffi::c_void;
    use tauri::{AppHandle, Manager, WebviewWindow};

    type Hwnd = *mut c_void;
    #[repr(C)] #[derive(Default)] struct Xy { x: i32, y: i32 }
    #[repr(C)] #[derive(Default)] struct Edges { left: i32, top: i32, right: i32, bottom: i32 }
    #[link(name = "user32")]
    extern "system" {
        fn GetCursorPos(point: *mut Xy) -> i32;
        fn GetAsyncKeyState(key: i32) -> i16;
        fn GetSystemMetrics(index: i32) -> i32;
        fn GetTopWindow(parent: Hwnd) -> Hwnd;
        fn GetWindow(window: Hwnd, command: u32) -> Hwnd;
        fn IsWindowVisible(window: Hwnd) -> i32;
        fn IsIconic(window: Hwnd) -> i32;
        fn GetWindowRect(window: Hwnd, rect: *mut Edges) -> i32;
        fn GetWindowLongW(window: Hwnd, index: i32) -> i32;
    }
    #[link(name = "dwmapi")]
    extern "system" {
        fn DwmGetWindowAttribute(window: Hwnd, attribute: u32, value: *mut c_void, size: u32) -> i32;
        fn DwmSetWindowAttribute(window: Hwnd, attribute: u32, value: *const c_void, size: u32) -> i32;
    }
    #[link(name = "user32")]
    extern "system" { fn ShowWindow(window: Hwnd, how: i32) -> i32; }
    const DWMWA_CLOAK: u32 = 13;
    const SW_SHOWNA: i32 = 8;
    const SM_SWAPBUTTON: i32 = 23;
    const GW_HWNDNEXT: u32 = 2;
    const GWL_EXSTYLE: i32 = -20;
    const WS_EX_TRANSPARENT: i32 = 0x20;
    const DWMWA_CLOAKED: u32 = 14;

    pub fn supported() -> bool { true }

    /// Shown (its page draws) but out of sight, without taking the keyboard; or in sight again.
    pub fn cloak(window: &WebviewWindow, on: bool) {
        let Ok(handle) = window.hwnd().map(|h| h.0 as Hwnd) else { return };
        let value = i32::from(on);
        unsafe {
            DwmSetWindowAttribute(handle, DWMWA_CLOAK, (&value as *const i32).cast(), 4);
            if on { ShowWindow(handle, SW_SHOWNA); }
        }
    }

    pub fn position() -> Option<Point> {
        let mut p = Xy::default();
        (unsafe { GetCursorPos(&mut p) } != 0).then_some(Point { x: f64::from(p.x), y: f64::from(p.y) })
    }

    /// The button that drags: the physical one GetAsyncKeyState knows, also when the two are swapped.
    pub fn pressed() -> bool {
        let button = if unsafe { GetSystemMetrics(SM_SWAPBUTTON) } != 0 { 2 } else { 1 };
        unsafe { GetAsyncKeyState(button) as u16 & 0x8000 != 0 }
    }

    /// Nothing covers ``label``'s window at ``p``, but for the one being dragged.
    pub fn in_front(app: &AppHandle, label: &str, dragged: &WebviewWindow, p: Point) -> bool {
        let handle = |window: &WebviewWindow| window.hwnd().map(|h| h.0 as Hwnd).unwrap_or(std::ptr::null_mut());
        let Some(target) = app.get_webview_window(label).map(|w| handle(&w)) else { return false };
        let dragged = handle(dragged);
        let (x, y) = (p.x as i32, p.y as i32);
        unsafe {
            let mut window = GetTopWindow(std::ptr::null_mut());
            while !window.is_null() {
                if window == target { return true; }
                let mut edges = Edges::default();
                let mut cloaked = 0u32;
                if window != dragged && IsWindowVisible(window) != 0 && IsIconic(window) == 0
                    && GetWindowLongW(window, GWL_EXSTYLE) & WS_EX_TRANSPARENT == 0
                    && GetWindowRect(window, &mut edges) != 0 && x >= edges.left && x < edges.right && y >= edges.top && y < edges.bottom {
                    DwmGetWindowAttribute(window, DWMWA_CLOAKED, (&mut cloaked as *mut u32).cast(), 4);
                    if cloaked == 0 { return false; }
                }
                window = GetWindow(window, GW_HWNDNEXT);
            }
        }
        false
    }
}

#[cfg(target_os = "macos")]
mod pointer {
    use super::Point;
    use std::ffi::c_void;
    use std::sync::mpsc;
    use std::time::Duration;
    use objc2_app_kit::NSWindow;
    use objc2_foundation::{MainThreadMarker, NSPoint, NSRect};
    use tauri::{AppHandle, Manager, WebviewWindow};

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGEventCreate(source: *const c_void) -> *mut c_void;
        fn CGEventGetLocation(event: *mut c_void) -> NSPoint;
        fn CGEventSourceButtonState(state: i32, button: u32) -> bool;
        fn CGMainDisplayID() -> u32;
        fn CGDisplayBounds(display: u32) -> NSRect;
    }
    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" { fn CFRelease(value: *const c_void); }
    const COMBINED_SESSION: i32 = 0;

    pub fn supported() -> bool { true }

    /// Points from the top left of the primary screen, as tao's window positions are.
    pub fn position() -> Option<Point> {
        unsafe {
            let event = CGEventCreate(std::ptr::null());
            if event.is_null() { return None; }
            let p = CGEventGetLocation(event);
            CFRelease(event);
            Some(Point { x: p.x, y: p.y })
        }
    }

    pub fn pressed() -> bool { unsafe { CGEventSourceButtonState(COMBINED_SESSION, 0) } }

    /// The AppKit window behind a Tauri one; on the main thread, while it is open.
    fn native(window: &WebviewWindow) -> Option<&NSWindow> { unsafe { window.ns_window().ok()?.cast::<NSWindow>().as_ref() } }

    pub fn set_alpha(window: &WebviewWindow, alpha: f64) {
        let own = window.clone();
        let _ = window.run_on_main_thread(move || if let Some(window) = native(&own) { window.setAlphaValue(alpha); });
    }

    /// Nothing covers ``label``'s window at ``p``, but for the one being dragged. AppKit answers on the main thread only.
    pub fn in_front(app: &AppHandle, label: &str, dragged: &WebviewWindow, p: Point) -> bool {
        let (Some(target), dragged) = (app.get_webview_window(label), dragged.clone()) else { return false };
        let (answer, answered) = mpsc::channel();
        let _ = app.run_on_main_thread(move || {
            let Some(main) = MainThreadMarker::new() else { return };
            // screen coordinates go up from the bottom of the primary screen here
            let point = NSPoint::new(p.x, unsafe { CGDisplayBounds(CGMainDisplayID()) }.size.height - p.y);
            let number = |window: &WebviewWindow| native(window).map(|w| w.windowNumber());
            // the native test's windows lie under the desktop: from there down
            let from = native(&dragged).filter(|w| w.level() < 0).map_or(0, |w| w.windowNumber());
            let mut top = NSWindow::windowNumberAtPoint_belowWindowWithWindowNumber(point, from, main);
            if Some(top) == number(&dragged) { top = NSWindow::windowNumberAtPoint_belowWindowWithWindowNumber(point, top, main); }
            let _ = answer.send(Some(top) == number(&target));
        });
        answered.recv_timeout(Duration::from_millis(100)).unwrap_or(false)
    }
}

/// This shell is not built for Linux; the Ubuntu launcher has these windows in packaging/ubuntu/remote_windows.py.
#[cfg(not(any(target_os = "windows", target_os = "macos")))]
mod pointer {
    use super::Point;
    use tauri::{AppHandle, WebviewWindow};
    pub fn supported() -> bool { false }
    pub fn position() -> Option<Point> { None }
    pub fn pressed() -> bool { false }
    pub fn in_front(_app: &AppHandle, _label: &str, _dragged: &WebviewWindow, _p: Point) -> bool { true }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(text: &str) -> Url { format!("http://127.0.0.1:8399/{text}").parse().unwrap() }

    #[test]
    fn an_address_asks_for_a_tab_or_for_a_window_that_waits_for_one() {
        assert_eq!(viewer_tab(&url("#/viewer?viewer=1")), Some(Value::Null));
        assert_eq!(viewer_tab(&blank_address(&url("#/devices?x=1"))), Some(Value::Null));
        let tab = viewer_tab(&url("#/terminal/pc%201?viewer=1&gateway=g&run=codex")).unwrap();
        assert_eq!((tab["kind"].as_str(), tab["device"].as_str(), tab["gateway"].as_str(), tab["run"].as_str()), (Some("terminal"), Some("pc 1"), Some("g"), Some("codex")));
        let solo = viewer_tab(&url("#/desktop/pc?screen=2&solo=1")).unwrap();
        assert_eq!((solo["screen"].as_u64(), solo["only"].as_bool()), (Some(2), Some(true)));
        for other in ["", "#/devices", "#/terminal/pc", "#/settings?viewer=1", "#/terminal/?viewer=1", "#/terminal/a/b?viewer=1", "#/viewer?viewer=0", "#/terminal/pc?solo=1"] {
            assert_eq!(viewer_tab(&url(other)), None, "{other}");
        }
    }

    #[test]
    fn a_link_finds_the_tab_it_opened_and_no_other() {
        let key = |text: &str| tab_key(&viewer_tab(&url(text)).unwrap());
        // tab-layout.js tabKey, character for character
        assert_eq!(key("#/desktop/pc?viewer=1&gateway=g"), r#"["desktop","pc","g",null]"#);
        assert_eq!(key("#/desktop/pc?screen=1&solo=1&gateway=g"), r#"["desktop","pc","g",1]"#);
        assert_eq!(key("#/server/pc?viewer=1&gateway=g"), r#"["server","pc","g",null]"#);
        assert_eq!(key("#/terminal/pc?viewer=1&run=codex"), key("#/terminal/pc?viewer=1"));
        assert_eq!(key("#/terminal/peer.a?viewer=1&gateway=g"), r#"["terminal","peer.a","",null]"#);
        let keys: HashSet<_> = ["#/terminal/a?viewer=1&gateway=1", "#/desktop/a?viewer=1&gateway=1", "#/terminal/b?viewer=1&gateway=1", "#/terminal/a?viewer=1&gateway=2",
            "#/desktop/a?screen=1&solo=1&gateway=1", "#/desktop/a?screen=2&solo=1&gateway=1"].iter().map(|text| key(text)).collect();
        assert_eq!(keys.len(), 6);
    }

    #[test]
    fn only_a_remote_window_of_the_current_console_may_ask() {
        let (page, console) = (url("#/viewer?viewer=1"), url("#/devices"));
        assert!(may_ask("view-3", &page, Some(&console)));
        assert!(!may_ask("main", &page, Some(&console)));
        assert!(!may_ask("popup-1", &page, Some(&console)));
        assert!(!may_ask("view-3", &page, None));
        assert!(!may_ask("view-3", &url("#/devices"), Some(&console)), "a window that left its page");
        assert!(!may_ask("view-3", &"http://127.0.0.1:9999/#/viewer?viewer=1".parse().unwrap(), Some(&console)));
        assert!(!may_ask("view-3", &"https://example.com/#/viewer?viewer=1".parse().unwrap(), Some(&"https://example.com/".parse().unwrap())));
    }

    #[test]
    fn what_a_page_reports_is_checked() {
        let good = json!({"bar": {"x": 0, "y": 0, "width": 900.5, "height": 42}, "tab": {"x": 8, "y": 6}, "dpr": 1.5, "keys": ["a", 1, "b"]});
        let bar = Bar::parse(&good).unwrap();
        assert_eq!((bar.rect.width, bar.dpr, bar.keys), (900.5, 1.5, vec!["a".to_string(), "b".to_string()]));
        assert!(Bar::parse(&json!({"bar": {"x": 0, "y": 0, "width": "900", "height": 42}, "tab": {"x": 8, "y": 6}})).is_none());
        assert_eq!(Bar::parse(&json!({"bar": {"x": 0, "y": 0, "width": 9, "height": 4}, "tab": {"x": 8, "y": 6}, "dpr": 900})).unwrap().dpr, 1.0);
        assert!(tab_of(&json!({"tab": {"kind": "terminal", "device": "pc"}})).is_ok());
        for bad in [json!({}), json!({"tab": {"kind": "files", "device": "pc"}}), json!({"tab": {"kind": "terminal", "device": ""}}), json!({"tab": {"kind": "desktop", "device": "pc", "poster": "x".repeat(700_000)}})] {
            assert!(tab_of(&bad).is_err());
        }
        assert!(grab_of(&json!({"grab": {"x": 10, "y": 5}})).is_ok() && grab_of(&json!({"grab": {"x": -1, "y": 5}})).is_err());
    }

    #[test]
    fn the_pointer_finds_the_bar_in_front_and_lets_go_of_it_late() {
        let bars = vec![("view-2".to_string(), Rect { x: 100.0, y: 100.0, width: 500.0, height: 40.0 }, 1.0),
            ("view-1".to_string(), Rect { x: 400.0, y: 100.0, width: 500.0, height: 40.0 }, 1.0)];
        let at = |x: f64, y: f64, held: Option<&str>| bar_under(Point { x, y }, &bars, held, |label| label != "covered");
        assert_eq!(at(450.0, 120.0, None).as_deref(), Some("view-2"), "the window used last comes first");
        assert_eq!(at(700.0, 120.0, None).as_deref(), Some("view-1"));
        assert_eq!(at(700.0, 150.0, None), None);
        assert_eq!(at(700.0, 150.0, Some("view-1")).as_deref(), Some("view-1"), "a tab held there stays a little below the bar");
        assert_eq!(at(700.0, 160.0, Some("view-1")), None);
        assert_eq!(at(450.0, 120.0, Some("view-1")).as_deref(), Some("view-1"));
        assert_eq!(bar_under(Point { x: 450.0, y: 120.0 }, &bars, None, |label| label != "view-2").as_deref(), Some("view-1"), "a covered window is not under the pointer");
    }

    #[test]
    fn a_page_and_the_screen_agree_on_scaled_displays() {
        let frame = Frame { origin: Point { x: -1920.0, y: 60.0 }, unit: 1.5 };
        assert_eq!(frame.to_screen(Rect { x: 10.0, y: 0.0, width: 100.0, height: 42.0 }), Rect { x: -1905.0, y: 60.0, width: 150.0, height: 63.0 });
        assert_eq!(frame.to_page(Point { x: -1905.0, y: 70.0 }), 10.0);
    }

    #[test]
    fn the_page_script_draws_the_bar_and_names_the_command() {
        let script = script("/*fallback*/", &json!({"av1": "hardware"}));
        assert!(script.contains(r#"decodes: {"av1":"hardware"}"#) && script.contains(r#"invoke("remote_picture""#));
        assert!(script.contains(r#"ipc.invoke("tab_window""#) && script.contains("__ANX_VIEWER_CAPTION__") && script.contains("/*fallback*/"));
        assert!(script.contains(&format!("controls: {}", !cfg!(target_os = "macos"))));
        // every word the pages send is an action here
        let page = include_str!("../../../agent_nexus/static/ui/tab-host.js");
        let source = include_str!("tab_windows.rs");
        for action in page.split("ask(\"").skip(1).map(|rest| rest.split('"').next().unwrap()) {
            assert!(source.contains(&format!("\"{action}\" =>")), "{action}");
        }
    }
}
