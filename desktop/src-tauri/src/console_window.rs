//! The console is disposable UI. Closing it must never stop the manager.
use std::net::{TcpStream, ToSocketAddrs};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use serde_json::{json, Value};
use tauri::{AppHandle, LogicalSize, Manager, PhysicalPosition, RunEvent, Theme, Url,
    WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};
use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::window::Color;

pub const LABEL: &str = "main";

#[derive(Clone, Debug, PartialEq)]
pub enum Target {
    Startup,
    Console(Url),
}

impl Target {
    fn webview_url(&self) -> WebviewUrl {
        match self {
            Self::Startup => WebviewUrl::App("index.html".into()),
            Self::Console(url) => WebviewUrl::External(url.clone()),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
enum Phase {
    #[default]
    Absent,
    Creating,
    Open,
    Closing,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum OpenAction {
    Create(u64),
    Focus,
    Wait,
}

#[derive(Clone, Debug)]
struct Geometry {
    size: LogicalSize<f64>,
    position: Option<PhysicalPosition<i32>>,
    maximized: bool,
}

impl Default for Geometry {
    fn default() -> Self {
        Self { size: LogicalSize::new(1100.0, 760.0), position: None, maximized: false }
    }
}

struct Lifecycle {
    phase: Phase,
    generation: u64,
    target: Target,
    reopen: bool,
    geometry: Geometry,
    startup: Value,
}

impl Default for Lifecycle {
    fn default() -> Self {
        Self { phase: Phase::Absent, generation: 0, target: Target::Startup,
            reopen: false, geometry: Geometry::default(), startup: Value::Null }
    }
}

impl Lifecycle {
    fn request_open(&mut self, target: Target) -> OpenAction {
        self.target = target;
        match self.phase {
            Phase::Absent => {
                self.generation += 1;
                self.phase = Phase::Creating;
                OpenAction::Create(self.generation)
            }
            Phase::Open => OpenAction::Focus,
            Phase::Creating => OpenAction::Wait,
            Phase::Closing => { self.reopen = true; OpenAction::Wait }
        }
    }

    fn created(&mut self, generation: u64) -> bool {
        if self.phase != Phase::Creating || self.generation != generation { return false; }
        self.phase = Phase::Open;
        true
    }

    fn destroyed(&mut self) -> Option<Target> {
        self.phase = Phase::Absent;
        if std::mem::take(&mut self.reopen) { Some(self.target.clone()) } else { None }
    }

    fn close_failed(&mut self) -> bool {
        self.phase = Phase::Open;
        std::mem::take(&mut self.reopen)
    }
}

/// The in-app window bar (window_shell.rs, docs/design.md §9.9): the window has no native title bar, the page
/// draws one and calls the shell through a command. `script` tells the page it is in the desktop app, `allow`
/// grants the console origin that command, `sync` pushes the window state to the bar, `external` opens a link
/// the window will not follow in the default browser. The isolated lifecycle example has none and keeps the
/// native title bar.
#[derive(Clone)]
pub struct Chrome {
    pub script: String,
    pub allow: fn(&AppHandle, &Url),
    pub sync: fn(&WebviewWindow),
    pub external: fn(&Url),
}

/// Opens a remote terminal's or desktop's address in a window of tabs (tab_windows.rs `open`): the address, the size
/// the page asked for, the window it was asked from. False: not such an address.
pub type Viewer = fn(&AppHandle, &Url, Option<LogicalSize<f64>>, &str) -> bool;

#[derive(Default)]
pub struct ConsoleWindowState {
    inner: Mutex<Lifecycle>,
    profile: Option<PathBuf>,
    chrome: Option<Chrome>,
    viewer: Option<Viewer>,
    /// The console failed to load (the core was gone) and the window went back to the startup page; the
    /// next answer from the core brings it back ([`recover`]).
    fell_back: AtomicBool,
}

/// The bundled startup page (`WebviewUrl::App`): tauri://localhost, http://tauri.localhost on Windows.
pub fn is_startup_url(url: &Url) -> bool {
    url.scheme() == "tauri" || (matches!(url.scheme(), "http" | "https") && url.host_str() == Some("tauri.localhost"))
}

fn startup_url() -> Url {
    let url = if cfg!(target_os = "windows") { "http://tauri.localhost/index.html" } else { "tauri://localhost/index.html" };
    url.parse().expect("the startup page's URL")
}

pub fn same_origin(a: &Url, b: &Url) -> bool {
    a.scheme() == b.scheme() && a.host_str() == b.host_str() && a.port_or_known_default() == b.port_or_known_default()
}

/// The console the window is meant to show now (the core's current address), once bootstrap knows it.
pub fn console_target(app: &AppHandle) -> Option<Url> {
    match &app.state::<ConsoleWindowState>().inner.lock().unwrap().target {
        Target::Console(url) => Some(url.clone()),
        Target::Startup => None,
    }
}

/// What the window without a native title bar may show (docs/design.md §9.9): the startup page and the current
/// console, which both draw the window's bar. Anything else would leave it with no way to move or close it.
pub fn may_show(url: &Url, console: Option<&Url>) -> bool {
    is_startup_url(url) || url.as_str() == "about:blank" || console.is_some_and(|console| same_origin(url, console))
}

/// What a `window.open` from the console window does (a device's 终端 / 远程桌面 in a window of tabs, tab_windows.rs).
/// WebKit (macOS) opens nothing for a page without a handler and WebView2 a bare popup outside the app's control, so
/// the console window decides here.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Popup {
    /// a page of the current console: a window of its own (a native title bar, no window-bar bridge)
    Window,
    /// a web link: the default browser
    Browser,
    /// anything else: nothing
    Ignore,
}

pub fn popup_kind(url: &Url, console: Option<&Url>) -> Popup {
    if console.is_some_and(|console| same_origin(url, console)) { return Popup::Window; }
    if matches!(url.scheme(), "http" | "https") { Popup::Browser } else { Popup::Ignore }
}

static POPUPS: AtomicU64 = AtomicU64::new(1);

/// The navigation a popup's `window.close()` becomes (POPUP_CLOSE_SCRIPT): never loaded, it closes the window.
pub const POPUP_CLOSE_URL: &str = "about:blank#anx-close-window";
pub const POPUP_CLOSE_SCRIPT: &str = "window.__ANX_NATIVE_POPUPS__ = true; window.close = function () { location.href = 'about:blank#anx-close-window'; };";

/// The remote-capability URL pattern for the console at `url`: its exact scheme, host and port, any path.
/// Only the loopback HTTP console qualifies (the same rule as bootstrap.rs `local_url`, without IPv6, whose
/// bracketed host a URL pattern cannot express).
pub fn console_pattern(url: &Url) -> Option<String> {
    if url.scheme() != "http" { return None; }
    let host = url.host_str().filter(|host| matches!(*host, "127.0.0.1" | "localhost"))?;
    let port = url.port_or_known_default()?;
    Some(format!("http://{host}:{port}/*"))
}

/// The window's state for a bar the page draws (the maximise / restore glyph, the dimmed inactive bar).
pub fn state_of(window: &WebviewWindow) -> Value {
    json!({
        "maximized": window.is_maximized().unwrap_or(false),
        "fullscreen": window.is_fullscreen().unwrap_or(false),
        "focused": window.is_focused().unwrap_or(true),
    })
}

/// macOS: centre the system's own window buttons in the 40-point bar the page draws (--winbar-h, .tw-bar). An empty
/// toolbar in the compact unified style makes AppKit's title bar exactly that high and AppKit keeps the buttons in its
/// middle through every resize. (An offset for the buttons, `traffic_light_position`, is wrong by a few points on some
/// macOS version whatever it is, and gone after a resize.) Clicks still reach the page under it. Full screen has no
/// buttons to place, and would show the toolbar as a strip of its own.
#[cfg(target_os = "macos")]
pub fn centre_lights(window: &WebviewWindow) {
    use objc2_app_kit::{NSTitlebarSeparatorStyle, NSToolbar, NSWindow, NSWindowToolbarStyle};
    let own = window.clone();
    let _ = window.run_on_main_thread(move || {
        let Some(main) = objc2_foundation::MainThreadMarker::new() else { return };
        let Some(window) = own.ns_window().ok().and_then(|w| unsafe { w.cast::<NSWindow>().as_ref() }) else { return };
        let bar = window.toolbar().unwrap_or_else(|| {
            let bar = NSToolbar::new(main);
            window.setToolbar(Some(&bar));
            window.setToolbarStyle(NSWindowToolbarStyle::UnifiedCompact);
            window.setTitlebarSeparatorStyle(NSTitlebarSeparatorStyle::None);
            bar
        });
        let wanted = !own.is_fullscreen().unwrap_or(false);
        if bar.isVisible() != wanted { bar.setVisible(wanted); }
    });
}

/// The WebView profile every window of this app shares; None: the app's own.
pub fn profile(app: &AppHandle) -> Option<PathBuf> { app.state::<ConsoleWindowState>().profile.clone() }

/// Another page of the console in a window of its own, `size` as the page asked (window.open's features). It follows
/// only that console; its pages have no window bar here (no bridge), so the window keeps the native title bar.
fn open_popup(app: AppHandle, url: Url, size: Option<LogicalSize<f64>>) {
    let label = format!("popup-{}", POPUPS.fetch_add(1, Ordering::SeqCst));
    let size = size.filter(|s| s.width >= 320.0 && s.height >= 240.0).unwrap_or(LogicalSize::new(1100.0, 700.0));
    let console = url.clone();
    let (closer, own) = (app.clone(), label.clone());
    let mut builder = WebviewWindowBuilder::new(&app, label, WebviewUrl::External(url))
        .title("Agent Nexus").disable_drag_drop_handler()
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .inner_size(size.width.min(4000.0), size.height.min(3000.0))
        .min_inner_size(400.0, 300.0)
        // the WebView ignores window.close() in a window it did not open: the page's close goes to POPUP_CLOSE_URL,
        // which closes the window here (off the navigation callback: destroying the WebView in it can deadlock)
        .initialization_script(POPUP_CLOSE_SCRIPT)
        .on_navigation(move |next| {
            if next.as_str() == POPUP_CLOSE_URL {
                let (app, label) = (closer.clone(), own.clone());
                let _ = closer.run_on_main_thread(move || {
                    if let Some(window) = app.get_webview_window(&label) { let _ = window.destroy(); }
                });
                return false;
            }
            next.as_str() == "about:blank" || same_origin(next, &console)
        })
        .on_document_title_changed(|window, title| { let _ = window.set_title(&title); });
    if let Some(profile) = profile(&app) { builder = builder.data_directory(profile); }
    if let Err(error) = builder.build() { eprintln!("无法打开新窗口：{error}"); }
}

impl ConsoleWindowState {
    /// The application's window: drawn without a native title bar, with the page's own bar.
    #[allow(dead_code)]
    pub fn with_chrome(chrome: Chrome) -> Self {
        Self { chrome: Some(chrome), ..Self::default() }
    }


    /// A separate WebView profile for the standalone lifecycle verification example.
    #[allow(dead_code)]
    pub fn isolated(profile: PathBuf) -> Self {
        Self { profile: Some(profile), ..Self::default() }
    }

    /// Remote terminals and desktops open in windows of tabs.
    pub fn with_viewer(self, viewer: Viewer) -> Self { Self { viewer: Some(viewer), ..self } }
}

#[allow(dead_code)]  // not in the isolated lifecycle example
pub fn startup_payload(app: &AppHandle, payload: Value) {
    app.state::<ConsoleWindowState>().inner.lock().unwrap().startup = payload.clone();
    if let Some(window) = app.get_webview_window(LABEL) {
        let _ = window.eval(format!("window.updateStartup && window.updateStartup({payload});"));
    }
}

/// Bootstrap may finish before the first WebView exists, or after the user
/// closed it. Update the pending destination without opening/focusing a window.
pub fn navigate_if_open(app: &AppHandle, target: Url) {
    allow_target(app, &Target::Console(target.clone()));
    let is_open = {
        let state = app.state::<ConsoleWindowState>();
        let mut current = state.inner.lock().unwrap();
        current.target = Target::Console(target.clone());
        current.phase == Phase::Open
    };
    if is_open { display_current(app, false); }
}

/// WebView2 does not reliably change document.hidden when its native parent
/// is hidden or minimized. Keep the page's read-only subscriptions in sync.
pub fn sync_visibility(window: &WebviewWindow) {
    if let (Ok(visible), Ok(minimized)) = (window.is_visible(), window.is_minimized()) {
        let active = visible && !minimized;
        let _ = window.eval(format!(
            "window.__mcpmNativeVisible={active};window.dispatchEvent(new Event('mcpmvisibilitychange'));"
        ));
    }
}

fn display_current(app: &AppHandle, focus: bool) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let target = {
            let state = handle.state::<ConsoleWindowState>();
            let current = state.inner.lock().unwrap();
            if current.phase != Phase::Open { return; }
            current.target.clone()
        };
        if let Some(window) = handle.get_webview_window(LABEL) {
            if let Target::Console(url) = target {
                let now = window.url().ok();
                if now.as_ref() != Some(&url) {
                    // From the startup page the console replaces it in the history: 后退 never returns to a
                    // startup page nothing updates any more (docs/design.md §9.9).
                    let chrome = handle.state::<ConsoleWindowState>().chrome.is_some();
                    if chrome && now.as_ref().is_some_and(is_startup_url) {
                        replace_startup(&handle, &window, url);
                    } else {
                        let _ = window.navigate(url);
                    }
                }
            }
            if focus {
                let _ = window.unminimize();
                let _ = window.show();
                let _ = window.set_focus();
            }
            sync_visibility(&window);
        }
    });
}

/// The startup page's own background (`--bg` in desktop/dist/index.html, light and dark): the window and
/// WebView are painted with it before the page has loaded, so the loading view never starts on a white
/// (or, in dark mode, glaring) blank frame (docs/design.md §9.8).
const STARTUP_BACKGROUND: [(Theme, [u8; 3]); 2] = [(Theme::Light, [0xf5, 0xf7, 0xfb]), (Theme::Dark, [0x0d, 0x11, 0x17])];

fn startup_background(theme: Theme) -> Color {
    let [r, g, b] = STARTUP_BACKGROUND.iter().find(|(t, _)| *t == theme).map_or(STARTUP_BACKGROUND[0].1, |(_, c)| *c);
    Color(r, g, b, 255)
}

fn restore_geometry(window: &WebviewWindow, geometry: &Geometry) {
    let _ = window.set_size(geometry.size);
    if let Some(position) = geometry.position {
        let visible = window.available_monitors().map(|monitors| monitors.iter().any(|monitor| {
            let origin = monitor.position();
            let size = monitor.size();
            i64::from(position.x) >= i64::from(origin.x)
                && i64::from(position.y) >= i64::from(origin.y)
                && i64::from(position.x) < i64::from(origin.x) + i64::from(size.width)
                && i64::from(position.y) < i64::from(origin.y) + i64::from(size.height)
        })).unwrap_or(false);
        if visible { let _ = window.set_position(position); }
        else { let _ = window.center(); }
    }
    if geometry.maximized { let _ = window.maximize(); }
}

fn create_window(app: AppHandle, generation: u64) {
    // Build outside Tauri event callbacks: WebView2 creation can otherwise
    // deadlock on Windows. A close event can precede removal from Tauri's map.
    for _ in 0..200 {
        if app.get_webview_window(LABEL).is_none() { break; }
        thread::sleep(Duration::from_millis(10));
    }
    let (target, geometry, profile, chrome) = {
        let state = app.state::<ConsoleWindowState>();
        let current = state.inner.lock().unwrap();
        if current.phase != Phase::Creating || current.generation != generation { return; }
        (current.target.clone(), current.geometry.clone(), state.profile.clone(), state.chrome.clone())
    };
    let mut builder = WebviewWindowBuilder::new(&app, LABEL, target.webview_url())
        .title(if profile.is_some() { "Agent Nexus · 隔离验证" } else { "Agent Nexus" })
        .inner_size(geometry.size.width, geometry.size.height)
        .min_inner_size(720.0, 520.0).visible(false)
        // Tauri's own handler takes every drag on Windows: files dropped on a page, and what a page itself drags
        .disable_drag_drop_handler()
        .on_page_load(|window, load| {
            sync_visibility(&window);
            sync_chrome(&window);
            if load.event() == PageLoadEvent::Finished { check_console_load(&window, load.url()); }
            let payload = window.app_handle().state::<ConsoleWindowState>()
                .inner.lock().unwrap().startup.clone();
            if !payload.is_null() {
                let _ = window.eval(format!("window.updateStartup && window.updateStartup({payload});"));
            }
        });
    {
        // window.open (the 远程桌面's 在新窗口打开): built on a thread of its own -- WebView2 creation inside a
        // WebView callback can deadlock on Windows -- and the page's own popup refused.
        let handle = app.clone();
        let external = chrome.as_ref().map(|chrome| chrome.external);
        let viewer = app.state::<ConsoleWindowState>().viewer;
        builder = builder.on_new_window(move |url, features| {
            match popup_kind(&url, console_target(&handle).as_ref()) {
                Popup::Window => {
                    let (app, size) = (handle.clone(), features.size());
                    thread::spawn(move || {
                        if !viewer.is_some_and(|open| open(&app, &url, size, LABEL)) { open_popup(app, url, size); }
                    });
                }
                Popup::Browser => if let Some(external) = external { external(&url); },
                Popup::Ignore => {}
            }
            NewWindowResponse::Deny
        });
    }
    if let Some(profile) = profile { builder = builder.data_directory(profile); }
    if let Some(chrome) = chrome {
        // Only the startup page and the console (they draw the bar); a link elsewhere opens in the browser.
        let handle = app.clone();
        let external = chrome.external;
        builder = builder.on_navigation(move |url| {
            if may_show(url, console_target(&handle).as_ref()) { return true; }
            if matches!(url.scheme(), "http" | "https") { external(url); }
            false
        });
        builder = builder.initialization_script(chrome.script);
        // No native title bar: the page's bar has the window buttons (docs/design.md §9.9). Windows keeps the
        // resize border and the shadow (and Windows 11's rounded corners) of an undecorated window with a shadow.
        #[cfg(not(target_os = "macos"))]
        { builder = builder.decorations(false).shadow(true); }
        // macOS keeps its traffic lights over the page (its slim drag strip leaves room for them) and loses only the
        // title; the menus are in the system menu bar (app_menu.rs).
        #[cfg(target_os = "macos")]
        {
            builder = builder.title_bar_style(tauri::TitleBarStyle::Overlay).hidden_title(true);
        }
    }
    match builder.build() {
        Ok(window) => {
            #[cfg(target_os = "macos")]
            if app.state::<ConsoleWindowState>().chrome.is_some() { centre_lights(&window); }
            let created = {
                let state = app.state::<ConsoleWindowState>();
                let mut current = state.inner.lock().unwrap();
                current.created(generation)
            };
            if created {
                if target == Target::Startup {
                    // Still hidden: the system theme is known now, and the page paints over this colour.
                    let theme = window.theme().unwrap_or(Theme::Light);
                    let _ = window.set_background_color(Some(startup_background(theme)));
                }
                restore_geometry(&window, &geometry);
                // Bootstrap completion or a second tray click may have changed
                // the target while the WebView was being created.
                display_current(&app, true);
            } else {
                let _ = window.destroy();
            }
        }
        Err(error) => {
            let state = app.state::<ConsoleWindowState>();
            let mut current = state.inner.lock().unwrap();
            if current.generation == generation && current.phase == Phase::Creating {
                current.phase = Phase::Absent;
            }
            eprintln!("无法打开 MCP 管理窗口：{error}");
        }
    }
}

fn replace_startup(app: &AppHandle, window: &WebviewWindow, url: Url) {
    let replace = format!("location.replace({});", Value::String(url.to_string()));
    if window.eval(replace).is_err() { let _ = window.navigate(url); return; }
    // A script that did not run (the page between documents) must not leave the window on the startup page.
    let app = app.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(3));
        let handle = app.clone();
        let _ = app.run_on_main_thread(move || {
            let Some(window) = handle.get_webview_window(LABEL) else { return; };
            let still = window.url().ok().is_some_and(|now| is_startup_url(&now));
            if still && console_target(&handle).as_ref() == Some(&url) { let _ = window.navigate(url); }
        });
    });
}

/// Is anything listening at the console's address? (A refused connection is the core being gone.)
fn core_listens(url: &Url) -> bool {
    let (Some(host), Some(port)) = (url.host_str(), url.port_or_known_default()) else { return true; };
    let Ok(addresses) = (host, port).to_socket_addrs() else { return true; };
    addresses.into_iter().any(|address| TcpStream::connect_timeout(&address, Duration::from_millis(800)).is_ok())
}

/// A console load that found no core (it died, or restarts for an update) ends on the webview's own error page,
/// which has no window bar: the window goes back to the startup page, and returns once the core answers.
fn check_console_load(window: &WebviewWindow, url: &Url) {
    let app = window.app_handle().clone();
    if app.state::<ConsoleWindowState>().chrome.is_none() || is_startup_url(url) { return; }
    let Some(console) = console_target(&app).filter(|console| same_origin(url, console)) else { return; };
    thread::spawn(move || {
        if core_listens(&console) { return; }
        let handle = app.clone();
        let _ = app.run_on_main_thread(move || {
            let Some(window) = handle.get_webview_window(LABEL) else { return; };
            if !window.url().ok().is_some_and(|now| same_origin(&now, &console)) { return; }
            let state = handle.state::<ConsoleWindowState>();
            {
                let mut inner = state.inner.lock().unwrap();
                let message = json!("正在重新连接 Agent Nexus 核心服务…");
                match &mut inner.startup {
                    Value::Object(payload) => {
                        payload.insert("message".into(), message);
                        payload.insert("error".into(), json!(false));
                    }
                    other => *other = json!({"message": message, "logs": "", "error": false}),
                }
            }
            state.fell_back.store(true, Ordering::SeqCst);
            let _ = window.navigate(startup_url());
        });
    });
}

/// The core answers again (bootstrap.rs's monitor): a window that fell back to the startup page returns to the console.
#[allow(dead_code)]  // not in the isolated lifecycle example
pub fn recover(app: &AppHandle) {
    if app.state::<ConsoleWindowState>().fell_back.swap(false, Ordering::SeqCst) { display_current(app, false); }
}

/// The console origin may use the window bar's command before the window shows it.
fn allow_target(app: &AppHandle, target: &Target) {
    let chrome = app.state::<ConsoleWindowState>().chrome.clone();
    if let (Some(chrome), Target::Console(url)) = (chrome, target) { (chrome.allow)(app, url); }
}

fn sync_chrome(window: &WebviewWindow) {
    let sync = window.app_handle().state::<ConsoleWindowState>().chrome.as_ref().map(|chrome| chrome.sync);
    if let Some(sync) = sync { sync(window); }
}

pub fn open(app: &AppHandle, target: Target) {
    allow_target(app, &target);
    let action = app.state::<ConsoleWindowState>().inner.lock().unwrap().request_open(target.clone());
    match action {
        OpenAction::Create(generation) => {
            let app = app.clone();
            thread::spawn(move || create_window(app, generation));
        }
        OpenAction::Focus => {
            if app.get_webview_window(LABEL).is_some() { display_current(app, true); }
            else {
                // Recover from an externally destroyed window without starting
                // another backend or retaining an unusable window handle.
                let state = app.state::<ConsoleWindowState>();
                let mut current = state.inner.lock().unwrap();
                if current.phase == Phase::Open { current.phase = Phase::Absent; }
                drop(current);
                open(app, target);
            }
        }
        OpenAction::Wait => {}
    }
}

fn remember_geometry(app: &AppHandle) {
    let Some(window) = app.get_webview_window(LABEL) else { return; };
    if window.is_minimized().unwrap_or(false) { return; }
    let maximized = window.is_maximized().unwrap_or(false);
    let normal = if !maximized {
        window.inner_size().ok().zip(window.scale_factor().ok())
            .filter(|(size, scale)| size.width > 0 && size.height > 0 && *scale > 0.0)
            .map(|(size, scale)| (size.to_logical::<f64>(scale), window.outer_position().ok()))
    } else { None };
    let state = app.state::<ConsoleWindowState>();
    let mut current = state.inner.lock().unwrap();
    if current.phase != Phase::Open { return; }
    current.geometry.maximized = maximized;
    if let Some((size, position)) = normal {
        current.geometry.size = size;
        current.geometry.position = position;
    }
}

pub fn keep_running(exit_code: Option<i32>, quitting: bool) -> bool {
    exit_code.is_none() && !quitting
}

/// Shared by the production application and the isolated native lifecycle test.
pub fn handle_event(app: &AppHandle, event: &RunEvent, quitting: bool) {
    match event {
        RunEvent::WindowEvent { label, event: WindowEvent::CloseRequested { api, .. }, .. }
            if label == LABEL && !quitting => {
                api.prevent_close();
                remember_geometry(app);
                app.state::<ConsoleWindowState>().inner.lock().unwrap().phase = Phase::Closing;
                if let Some(window) = app.get_webview_window(LABEL) {
                    // Destroy the WebView/controller; hide() retains its heap,
                    // DOM, network subscriptions and browser subprocesses.
                    if let Err(error) = window.destroy() {
                        let reopen = app.state::<ConsoleWindowState>().inner.lock().unwrap().close_failed();
                        if reopen { display_current(app, true); }
                        eprintln!("无法释放 MCP 管理窗口：{error}");
                    }
                } else {
                    let pending = app.state::<ConsoleWindowState>().inner.lock().unwrap().destroyed();
                    if let Some(target) = pending { open(app, target); }
                }
            }
        RunEvent::WindowEvent { label, event: WindowEvent::Destroyed, .. } if label == LABEL => {
            let pending = app.state::<ConsoleWindowState>().inner.lock().unwrap().destroyed();
            if !quitting { if let Some(target) = pending { open(app, target); } }
        }
        RunEvent::WindowEvent { label, event: WindowEvent::Resized(_), .. } if label == LABEL => {
            remember_geometry(app);
            if let Some(window) = app.get_webview_window(LABEL) {
                sync_visibility(&window);
                sync_chrome(&window);
                #[cfg(target_os = "macos")]
                if app.state::<ConsoleWindowState>().chrome.is_some() { centre_lights(&window); }
            }
        }
        RunEvent::WindowEvent { label, event: WindowEvent::Focused(_), .. } if label == LABEL => {
            if let Some(window) = app.get_webview_window(LABEL) { sync_chrome(&window); }
        }
        RunEvent::WindowEvent { label, event: WindowEvent::Moved(_), .. }
            if label == LABEL => remember_geometry(app),
        RunEvent::ExitRequested { code, api, .. } if keep_running(*code, quitting) => api.prevent_exit(),
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn console(tab: &str) -> Target {
        Target::Console(format!("http://127.0.0.1:8399/#tab={tab}").parse().unwrap())
    }

    #[test]
    fn window_open_gives_the_console_a_window_and_a_link_the_browser() {
        let console: Url = "http://localhost:8765/".parse().unwrap();
        let page: Url = "http://localhost:8765/#/desktop/pc?screen=1&solo=1".parse().unwrap();
        assert_eq!(popup_kind(&page, Some(&console)), Popup::Window);
        assert_eq!(popup_kind(&"http://localhost:9999/".parse().unwrap(), Some(&console)), Popup::Browser);
        assert_eq!(popup_kind(&"https://example.com/".parse().unwrap(), Some(&console)), Popup::Browser);
        assert_eq!(popup_kind(&page, None), Popup::Browser, "no console known yet");
        assert_eq!(popup_kind(&"file:///tmp/x".parse().unwrap(), Some(&console)), Popup::Ignore);
    }

    #[test]
    fn repeated_open_builds_one_window_and_keeps_latest_target() {
        let mut state = Lifecycle::default();
        assert_eq!(state.request_open(Target::Startup), OpenAction::Create(1));
        for index in 0..20 {
            assert_eq!(state.request_open(console(&index.to_string())), OpenAction::Wait);
        }
        assert!(state.created(1));
        assert_eq!(state.target, console("19"));
        assert_eq!(state.request_open(console("wechat")), OpenAction::Focus);
    }

    #[test]
    fn opening_while_closing_waits_for_destroyed_and_preserves_latest_link() {
        let mut state = Lifecycle::default();
        state.request_open(console("ones"));
        state.created(1);
        state.phase = Phase::Closing;
        assert_eq!(state.request_open(console("wechat")), OpenAction::Wait);
        assert_eq!(state.request_open(console("workspace")), OpenAction::Wait);
        let target = state.destroyed().unwrap();
        assert_eq!(target, console("workspace"));
        assert_eq!(state.request_open(target), OpenAction::Create(2));
        assert!(!state.created(1));
        assert!(state.created(2));
    }

    #[test]
    fn close_without_reopen_retains_geometry_but_no_window() {
        let mut state = Lifecycle::default();
        state.request_open(console("ones"));
        state.created(1);
        state.geometry.size = LogicalSize::new(900.0, 600.0);
        state.phase = Phase::Closing;
        assert!(state.destroyed().is_none());
        assert_eq!(state.phase, Phase::Absent);
        assert_eq!(state.geometry.size.width, 900.0);
    }

    #[test]
    fn the_window_behind_the_startup_page_is_painted_with_the_page_background() {
        let page = include_str!("../../dist/index.html");
        let hex = |c: Color| format!("--bg:#{:02x}{:02x}{:02x}", c.0, c.1, c.2);
        let dark = page.find("prefers-color-scheme:dark").unwrap();
        let (light_at, dark_at) = (page.find(&hex(startup_background(Theme::Light))), page.rfind(&hex(startup_background(Theme::Dark))));
        assert!(light_at.is_some_and(|at| at < dark), "light --bg of index.html");
        assert!(dark_at.is_some_and(|at| at > dark), "dark --bg of index.html");
        assert_eq!(startup_background(Theme::Light).3, 255, "opaque: WebView2 ignores other alphas");
    }

    #[test]
    fn a_popups_close_is_the_navigation_that_closes_it() {
        assert!(POPUP_CLOSE_SCRIPT.contains(&format!("'{POPUP_CLOSE_URL}'")));
        assert!(Url::parse(POPUP_CLOSE_URL).is_ok());
        assert_eq!(popup_kind(&Url::parse(POPUP_CLOSE_URL).unwrap(), None), Popup::Ignore);
    }

    #[test]
    fn only_implicit_last_window_exit_is_prevented() {
        assert!(keep_running(None, false));
        assert!(!keep_running(Some(0), false));
        assert!(!keep_running(Some(1), false));
        assert!(!keep_running(None, true));
    }

    #[test]
    fn failed_close_consumes_pending_reopen_instead_of_reopening_a_later_close() {
        let mut state = Lifecycle::default();
        state.request_open(console("ones"));
        state.created(1);
        state.phase = Phase::Closing;
        state.request_open(console("wechat"));
        assert!(state.close_failed());
        assert!(!state.reopen);
        state.phase = Phase::Closing;
        assert!(state.destroyed().is_none());
    }
}
