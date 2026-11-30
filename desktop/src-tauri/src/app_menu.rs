//! macOS: the console window's menus live in the system menu bar (docs/design.md §9.9). The Windows window draws
//! the same commands as an in-app menu bar (agent_nexus/static/ui/winbar.js `MENUS`); here they follow the Mac's
//! own layout (Apple HIG, "The menu bar"): the app menu "Agent Nexus" (关于 / 检查更新 / 服务 / 隐藏 / 退出), 文件, an
//! 编辑 menu of the system's own items (so ⌘Z ⌘X ⌘C ⌘V ⌘A work natively in every text field), 视图, 窗口 and 帮助.
//! tests/test_winbar_ui.cjs checks that [`MENUS`] holds every command of winbar.js with the same label and
//! macOS accelerator.
//!
//! A click grants nothing new: a command either is one of the fixed window actions ([`Action`],
//! window_shell.rs) run by the shell, or is a command id evaluated into the console page
//! (`window.__ANX_RUN__("new-chat")`, the page's own API; never anything the page chose). The page tells the
//! menu what to show (外观 / 风格 checks, 后退 / 前进 enabled) with the `menu_state` action ([`sync`]).
//!
//! This file compiles on every platform (so it is type-checked here), but the menu is only installed on macOS
//! (bootstrap.rs); Windows keeps its in-app bar and the Tauri window on Linux likewise.
#![cfg_attr(not(target_os = "macos"), allow(dead_code))]

use std::sync::Mutex;

use serde_json::Value;
use tauri::menu::{AboutMetadata, CheckMenuItem, IsMenuItem, Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::{AppHandle, Manager, WebviewWindow, Wry};

use crate::console_window::{console_target, same_origin, LABEL};
use crate::window_shell::{perform, Action, HOMEPAGE};

/// Menu item ids carry this prefix (the tray's own items are "open" and "quit"; menu events reach every listener).
pub const PREFIX: &str = "anx-menu:";
/// The page's command API (winbar.js `PAGE_API`).
pub const PAGE_API: &str = "__ANX_RUN__";

/// The system's own menu items (their actions and accelerators are AppKit's).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Native { About, Services, Hide, HideOthers, ShowAll, Undo, Redo, Cut, Copy, Paste, SelectAll, Minimize, Zoom, BringAllToFront }

pub enum Entry {
    /// A command of winbar.js: id, label, macOS accelerator.
    Cmd(&'static str, &'static str, Option<&'static str>),
    /// One choice of 外观 / 风格 (`theme:dark`): id, label; checked from the page's `menu_state`.
    Check(&'static str, &'static str),
    Native(Native, &'static str),
    Sep,
    Sub(&'static str, &'static [Entry]),
}
use Entry::{Check, Cmd, Sep, Sub};

/// The menu bar, left to right. The app menu's title is replaced by macOS with the application's name.
pub const MENUS: &[(&str, &[Entry])] = &[
    ("Agent Nexus", &[
        Entry::Native(Native::About, "关于 Agent Nexus"),
        Cmd("check-update", "检查更新", None),
        Sep,
        Entry::Native(Native::Services, "服务"),
        Sep,
        Entry::Native(Native::Hide, "隐藏 Agent Nexus"),
        Entry::Native(Native::HideOthers, "隐藏其他"),
        Entry::Native(Native::ShowAll, "全部显示"),
        Sep,
        Cmd("quit", "退出 Agent Nexus", Some("CmdOrCtrl+Q")),
    ]),
    ("文件", &[
        Cmd("new-chat", "新对话", Some("CmdOrCtrl+N")),
        Cmd("new-terminal", "新终端", None),
        Sep,
        Cmd("open-data-dir", "打开数据目录", None),
        Sep,
        Cmd("close-window", "关闭窗口", Some("CmdOrCtrl+W")),
    ]),
    ("编辑", &[
        Entry::Native(Native::Undo, "撤销"),
        Entry::Native(Native::Redo, "重做"),
        Sep,
        Entry::Native(Native::Cut, "剪切"),
        Entry::Native(Native::Copy, "复制"),
        Entry::Native(Native::Paste, "粘贴"),
        Entry::Native(Native::SelectAll, "全选"),
        Sep,
        Cmd("find", "查找", Some("CmdOrCtrl+F")),
    ]),
    ("视图", &[
        Cmd("toggle-sidebar", "显示/隐藏侧边栏", Some("Ctrl+CmdOrCtrl+S")),
        Sep,
        Cmd("back", "后退", Some("CmdOrCtrl+[")),
        Cmd("forward", "前进", Some("CmdOrCtrl+]")),
        Cmd("reload", "重新加载", Some("CmdOrCtrl+R")),
        Sep,
        Cmd("zoom-in", "放大", Some("CmdOrCtrl+=")),
        Cmd("zoom-out", "缩小", Some("CmdOrCtrl+-")),
        Cmd("zoom-reset", "实际大小", Some("CmdOrCtrl+0")),
        Sep,
        Sub("外观", &[Check("theme:system", "跟随系统"), Check("theme:light", "浅色"), Check("theme:dark", "深色")]),
        Sub("风格", &[Check("style:auto", "自动"), Check("style:mica", "云母"), Check("style:pure", "纯净"), Check("style:adwaita", "Ubuntu")]),
        Sep,
        Cmd("fullscreen", "全屏", Some("Ctrl+CmdOrCtrl+F")),
    ]),
    ("窗口", &[
        Entry::Native(Native::Minimize, "最小化"),
        Entry::Native(Native::Zoom, "缩放"),
        Sep,
        Entry::Native(Native::BringAllToFront, "前置全部窗口"),
    ]),
    ("帮助", &[
        Cmd("open-log-dir", "打开日志目录", None),
        Cmd("copy-diagnostics", "复制诊断信息", None),
        Sep,
        Cmd("homepage", "项目主页", None),
    ]),
];

/// Where a menu command goes.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Dispatch {
    /// One of the shell's fixed window actions.
    Shell(Action),
    /// A command of the console page (winbar.js `run`), by its id.
    Page(&'static str),
    /// 退出: the page asks first (it says what stops); with no console showing, the shell quits.
    Quit,
}

fn find(entries: &'static [Entry], id: &str) -> Option<&'static str> {
    entries.iter().find_map(|entry| match entry {
        Cmd(own, ..) | Check(own, _) if *own == id => Some(*own),
        Sub(_, items) => find(items, id),
        _ => None,
    })
}

/// The command behind a menu item id (without [`PREFIX`]); None for anything not in [`MENUS`].
pub fn dispatch(id: &str) -> Option<Dispatch> {
    let id = MENUS.iter().find_map(|(_, entries)| find(entries, id))?;
    Some(match id {
        "open-data-dir" => Dispatch::Shell(Action::OpenDataDir),
        "open-log-dir" => Dispatch::Shell(Action::OpenLogDir),
        "homepage" => Dispatch::Shell(Action::OpenHomepage),
        "close-window" => Dispatch::Shell(Action::Close),
        "fullscreen" => Dispatch::Shell(Action::ToggleFullscreen),
        "quit" => Dispatch::Quit,
        page => Dispatch::Page(page),
    })
}

/// The script that runs page command `id` (a constant from [`MENUS`], quoted as a JSON string).
pub fn page_script(id: &str) -> String {
    let id = Value::String(id.to_string());
    format!("window.{PAGE_API} && window.{PAGE_API}({id});")
}

/// What `menu_state` says (winbar.js `menuStateCode`): (theme, style, can go back, can go forward).
pub fn decode_state(code: u8) -> Option<(&'static str, &'static str, bool, bool)> {
    const THEMES: [&str; 3] = ["system", "light", "dark"];
    const STYLES: [&str; 4] = ["auto", "mica", "pure", "adwaita"];
    if code > 47 { return None; }
    let code = code as usize;
    Some((THEMES[code % 3], STYLES[(code / 3) % 4], (code / 12) % 2 == 1, code >= 24))
}

/// The items whose state follows the page.
pub struct Live {
    checks: Vec<(&'static str, CheckMenuItem<Wry>)>,
    back: Option<MenuItem<Wry>>,
    forward: Option<MenuItem<Wry>>,
}

#[derive(Default)]
pub struct MenuState {
    live: Mutex<Option<Live>>,
    /// A page command chosen while no console was showing (⌘N with the window closed to the tray): it runs once
    /// the console reports in ([`page_ready`]).
    pending: Mutex<Option<&'static str>>,
}

fn native(app: &AppHandle, kind: Native, label: &str) -> tauri::Result<PredefinedMenuItem<Wry>> {
    let text = Some(label);
    match kind {
        Native::About => PredefinedMenuItem::about(app, text, Some(AboutMetadata {
            name: Some("Agent Nexus".into()),
            version: Some(env!("CARGO_PKG_VERSION").into()),
            // AppKit's about panel shows name, version and credits only (muda: website / comments are not on macOS)
            credits: Some(format!("在你自己的设备之间连接 Agent、终端和工具。\n{HOMEPAGE}")),
            ..Default::default()
        })),
        Native::Services => PredefinedMenuItem::services(app, text),
        Native::Hide => PredefinedMenuItem::hide(app, text),
        Native::HideOthers => PredefinedMenuItem::hide_others(app, text),
        Native::ShowAll => PredefinedMenuItem::show_all(app, text),
        Native::Undo => PredefinedMenuItem::undo(app, text),
        Native::Redo => PredefinedMenuItem::redo(app, text),
        Native::Cut => PredefinedMenuItem::cut(app, text),
        Native::Copy => PredefinedMenuItem::copy(app, text),
        Native::Paste => PredefinedMenuItem::paste(app, text),
        Native::SelectAll => PredefinedMenuItem::select_all(app, text),
        Native::Minimize => PredefinedMenuItem::minimize(app, text),
        Native::Zoom => PredefinedMenuItem::maximize(app, text),
        Native::BringAllToFront => PredefinedMenuItem::bring_all_to_front(app, text),
    }
}

fn items(app: &AppHandle, entries: &'static [Entry], live: &mut Live) -> tauri::Result<Vec<Box<dyn IsMenuItem<Wry>>>> {
    let mut out: Vec<Box<dyn IsMenuItem<Wry>>> = Vec::new();
    for entry in entries {
        match entry {
            Cmd(id, label, accel) => {
                let item = MenuItem::with_id(app, format!("{PREFIX}{id}"), label, true, *accel)?;
                match *id { "back" => live.back = Some(item.clone()), "forward" => live.forward = Some(item.clone()), _ => {} }
                out.push(Box::new(item));
            }
            Check(id, label) => {
                let item = CheckMenuItem::with_id(app, format!("{PREFIX}{id}"), label, true, false, None::<&str>)?;
                live.checks.push((id, item.clone()));
                out.push(Box::new(item));
            }
            Entry::Native(kind, label) => out.push(Box::new(native(app, *kind, label)?)),
            Sep => out.push(Box::new(PredefinedMenuItem::separator(app)?)),
            Sub(label, children) => {
                let children = items(app, children, live)?;
                let refs: Vec<&dyn IsMenuItem<Wry>> = children.iter().map(|item| item.as_ref()).collect();
                out.push(Box::new(Submenu::with_items(app, *label, true, &refs)?));
            }
        }
    }
    Ok(out)
}

/// The menu bar (bootstrap.rs installs it on macOS with `Builder::menu`).
pub fn build(app: &AppHandle) -> tauri::Result<Menu<Wry>> {
    let mut live = Live { checks: Vec::new(), back: None, forward: None };
    let menu = Menu::new(app)?;
    for (title, entries) in MENUS {
        let children = items(app, entries, &mut live)?;
        let refs: Vec<&dyn IsMenuItem<Wry>> = children.iter().map(|item| item.as_ref()).collect();
        let submenu = Submenu::with_items(app, *title, true, &refs)?;
        #[cfg(target_os = "macos")]
        {
            if *title == "窗口" { let _ = submenu.set_as_windows_menu_for_nsapp(); }
            if *title == "帮助" { let _ = submenu.set_as_help_menu_for_nsapp(); }
        }
        menu.append(&submenu)?;
    }
    app.manage(MenuState::default());
    *app.state::<MenuState>().live.lock().unwrap() = Some(live);
    // until the console says otherwise: 跟随系统 · 自动, nothing to go back to
    sync(app, 0);
    Ok(menu)
}

/// The page's `menu_state`: tick 外观 / 风格, enable 后退 / 前进. Nothing without the menu (Windows, Linux).
pub fn sync(app: &AppHandle, code: u8) {
    let Some((theme, style, back, forward)) = decode_state(code) else { return; };
    let Some(state) = app.try_state::<MenuState>() else { return; };
    let guard = state.live.lock().unwrap();
    let Some(live) = guard.as_ref() else { return; };
    let (theme, style) = (format!("theme:{theme}"), format!("style:{style}"));
    for (id, item) in &live.checks { let _ = item.set_checked(*id == theme || *id == style); }
    if let Some(item) = &live.back { let _ = item.set_enabled(back); }
    if let Some(item) = &live.forward { let _ = item.set_enabled(forward); }
}

/// A 外观 / 风格 item toggles its own check when clicked; tick its group right away (the page confirms).
fn select(app: &AppHandle, id: &str) {
    let Some(state) = app.try_state::<MenuState>() else { return; };
    let guard = state.live.lock().unwrap();
    let Some(live) = guard.as_ref() else { return; };
    let Some((group, _)) = id.split_once(':') else { return; };
    for (own, item) in &live.checks {
        if own.starts_with(group) && own.as_bytes().get(group.len()) == Some(&b':') { let _ = item.set_checked(*own == id); }
    }
}

/// The console reported in (`menu_state`, sent when its page starts): run the command chosen while it was not there.
pub fn page_ready(app: &AppHandle, window: Option<&WebviewWindow>) {
    let Some(state) = app.try_state::<MenuState>() else { return; };
    let Some(window) = window else { return; };
    let Some(command) = state.pending.lock().unwrap().take() else { return; };
    if command.contains(':') { select(app, command); }
    let _ = window.eval(page_script(command));
}

/// A click in the menu bar (bootstrap.rs `on_menu_event`).
pub fn on_event(app: &AppHandle, id: &str) {
    let Some(dispatch) = id.strip_prefix(PREFIX).and_then(dispatch) else { return; };
    let window = app.get_webview_window(LABEL);
    // page commands go only to the console the window is meant to show (not the startup page, not another origin)
    let console = window.as_ref().filter(|window| {
        let (Ok(url), Some(console)) = (window.url(), console_target(app)) else { return false; };
        same_origin(&url, &console)
    });
    match dispatch {
        Dispatch::Shell(action) => { let _ = perform(app, window.as_ref(), action); }
        Dispatch::Page(command) => match console {
            Some(window) => {
                // a hidden or minimised console comes forward: the command is for what the user is about to see
                if !window.is_visible().unwrap_or(true) { let _ = window.show(); }
                if window.is_minimized().unwrap_or(false) { let _ = window.unminimize(); }
                if command.contains(':') { select(app, command); }
                let _ = window.eval(page_script(command));
            }
            // no console (closed to the tray, or the startup page): open the window as the tray does; the command
            // waits for the console's first menu_state. The checks move only when the page applies the choice.
            None => {
                if let Some(state) = app.try_state::<MenuState>() { *state.pending.lock().unwrap() = Some(command); }
                crate::bootstrap::open_console(app);
            }
        },
        Dispatch::Quit => match console {
            Some(window) => { let _ = window.eval(page_script("quit")); }
            None => crate::bootstrap::quit(app),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn commands(entries: &'static [Entry], out: &mut Vec<&'static str>) {
        for entry in entries {
            match entry {
                Cmd(id, ..) | Check(id, _) => out.push(*id),
                Sub(_, items) => commands(items, out),
                _ => {}
            }
        }
    }

    #[test]
    fn every_menu_command_goes_to_a_fixed_action_or_a_page_command() {
        let mut ids = Vec::new();
        for (_, entries) in MENUS { commands(entries, &mut ids); }
        let mut unique = ids.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(unique.len(), ids.len(), "an id twice");
        for id in &ids { assert!(dispatch(id).is_some(), "{id}"); }
        assert_eq!(dispatch("open-data-dir"), Some(Dispatch::Shell(Action::OpenDataDir)));
        assert_eq!(dispatch("fullscreen"), Some(Dispatch::Shell(Action::ToggleFullscreen)));
        assert_eq!(dispatch("quit"), Some(Dispatch::Quit));
        assert_eq!(dispatch("new-chat"), Some(Dispatch::Page("new-chat")));
        assert_eq!(dispatch("theme:dark"), Some(Dispatch::Page("theme:dark")));
        for bad in ["", "eval", "new-chat;alert(1)", "theme:", "anx-menu:new-chat"] { assert!(dispatch(bad).is_none(), "{bad}"); }
        assert_eq!(page_script("new-chat"), r#"window.__ANX_RUN__ && window.__ANX_RUN__("new-chat");"#);
        assert!(include_str!("../../../agent_nexus/static/ui/winbar.js").contains(r#"export const PAGE_API = "__ANX_RUN__";"#));
    }

    #[test]
    fn the_menu_bar_follows_the_mac_layout() {
        let titles: Vec<&str> = MENUS.iter().map(|(title, _)| *title).collect();
        assert_eq!(titles, ["Agent Nexus", "文件", "编辑", "视图", "窗口", "帮助"]);
        // the system's own edit items, so ⌘Z ⌘X ⌘C ⌘V ⌘A work in every field
        let edit: Vec<Native> = MENUS[2].1.iter().filter_map(|e| if let Entry::Native(kind, _) = e { Some(*kind) } else { None }).collect();
        assert_eq!(edit, [Native::Undo, Native::Redo, Native::Cut, Native::Copy, Native::Paste, Native::SelectAll]);
        // accelerators in the form the menu parser takes (an unparsable one would be dropped silently)
        let pattern = |accel: &str| {
            let rest = accel.strip_prefix("Ctrl+").unwrap_or(accel).strip_prefix("CmdOrCtrl+");
            rest.is_some_and(|key| key.len() == 1 && (key.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit()) || "[]=-".contains(key)))
        };
        fn accels(entries: &'static [Entry], out: &mut Vec<&'static str>) {
            for entry in entries { match entry { Cmd(_, _, Some(accel)) => out.push(accel), Sub(_, items) => accels(items, out), _ => {} } }
        }
        let mut all = Vec::new();
        for (_, entries) in MENUS { accels(entries, &mut all); }
        assert!(all.len() >= 12);
        for accel in all { assert!(pattern(accel), "{accel}"); }
    }

    #[test]
    fn menu_state_decodes_like_the_page_encodes() {
        assert_eq!(decode_state(0), Some(("system", "auto", false, false)));
        // dark + adwaita + back: 2 + 3*3 + 12
        assert_eq!(decode_state(23), Some(("dark", "adwaita", true, false)));
        assert_eq!(decode_state(47), Some(("dark", "adwaita", true, true)));
        assert_eq!(decode_state(25), Some(("light", "auto", false, true)));
        assert_eq!(decode_state(48), None);
    }
}
