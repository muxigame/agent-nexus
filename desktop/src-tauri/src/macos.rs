//! macOS privacy permissions of the remote desktop (docs/design.md §22.1): 屏幕录制 (the core captures the
//! screen) and 辅助功能 (it posts mouse and key events). macOS records both for the app -- the core runs as
//! this app's child, so the entry in 系统设置 → 隐私与安全性 reads "Agent Nexus" -- and only the owner, at
//! the Mac, can switch them on. What this file does is ask: the status, macOS's own request dialogs, and
//! opening the two panes.
//!
//! Who calls it:
//! - the core, through the argv verb `--mac-permissions=<op>` (verbs.rs; forwarded to the running shell by
//!   the single-instance plugin): the first refused remote session in an app version asks once
//!   (agent_nexus/vnc_mac.py `request_once`), and `POST /api/desktop/permissions` runs the console's button;
//! - the console in the app window, through the [`macos_permissions`] command, allowed exactly like
//!   window_shell.rs: an ACL manifest entry (build.rs), granted at runtime to the loopback console origin only
//!   ([`crate::window_shell::allow_console`]) and checked again against the console's current address.
//!
//! The system calls are plain `extern "C"` declarations of CoreGraphics / ApplicationServices / CoreFoundation
//! (no crate), compiled on macOS only; elsewhere every operation answers `{"supported": false}`.
// Off macOS only the parsing and the command's checks run (and the tests use the rest with a fake).
#![cfg_attr(not(target_os = "macos"), allow(dead_code))]
use serde_json::{json, Value};
use tauri::{AppHandle, Webview};

/// The command, and the permission the ACL manifest generates for it.
pub const COMMAND: &str = "macos_permissions";
pub const PERMISSION: &str = "allow-macos-permissions";
/// The 系统设置 panes (agent_nexus/vnc_mac.py PANES).
pub const SCREEN_PANE: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
pub const ACCESSIBILITY_PANE: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Op {
    Status,
    /// Ask for whichever of the two is missing.
    Request,
    RequestScreen,
    RequestAccessibility,
    OpenScreen,
    OpenAccessibility,
}

impl Op {
    /// The words of the verb and the command (vnc_mac.py REQUEST_VERBS, web.py's actions); anything else is refused.
    pub fn parse(op: &str) -> Result<Self, String> {
        Ok(match op {
            "status" => Self::Status,
            "request" => Self::Request,
            "request_screen" => Self::RequestScreen,
            "request_accessibility" => Self::RequestAccessibility,
            "open_screen" => Self::OpenScreen,
            "open_accessibility" => Self::OpenAccessibility,
            other => return Err(format!("unknown macOS permission operation {other:?}")),
        })
    }

    fn wants_screen(self) -> bool { matches!(self, Self::Request | Self::RequestScreen) }
    fn wants_accessibility(self) -> bool { matches!(self, Self::Request | Self::RequestAccessibility) }
    fn pane(self) -> Option<&'static str> {
        match self {
            Self::OpenScreen => Some(SCREEN_PANE),
            Self::OpenAccessibility => Some(ACCESSIBILITY_PANE),
            _ => None,
        }
    }
}

/// The system's side: answers and requests (the real frameworks on macOS; a fake in tests).
pub trait Tcc {
    fn screen(&self) -> Option<bool>;
    fn accessibility(&self) -> Option<bool>;
    fn request_screen(&self);
    fn request_accessibility(&self);
    fn open(&self, pane: &str) -> bool;
}

/// Run `op` against `tcc`: a request only asks for a permission that is missing (macOS shows its screen
/// recording dialog once per app anyway; the 辅助功能 one would show again each time). Answers the state.
pub fn run(tcc: &dyn Tcc, op: Op) -> Value {
    if op.wants_screen() && tcc.screen() == Some(false) { tcc.request_screen(); }
    if op.wants_accessibility() && tcc.accessibility() == Some(false) { tcc.request_accessibility(); }
    let opened = op.pane().map(|pane| tcc.open(pane));
    let mut state = json!({ "supported": true, "screen": tcc.screen(), "accessibility": tcc.accessibility() });
    if let Some(opened) = opened { state["opened"] = json!(opened); }
    state
}

/// [`run`] on this machine; `{"supported": false}` where there is no such thing (not macOS).
pub fn perform(op: Op) -> Value {
    #[cfg(target_os = "macos")]
    { run(&system::System, op) }
    #[cfg(not(target_os = "macos"))]
    { let _ = op; json!({ "supported": false }) }
}

/// The console's 授予屏幕录制/辅助功能权限 button in the app window (`window.__ANX_DESKTOP__.permissions(op)`).
/// The same checks as window_shell.rs: only the console window, only the startup page or the current console.
#[tauri::command]
pub fn macos_permissions(app: AppHandle, webview: Webview, op: String) -> Result<Value, String> {
    use crate::console_window::LABEL;
    if webview.label() != LABEL { return Err("not the console window".into()); }
    let page = webview.url().map_err(|error| error.to_string())?;
    if !crate::window_shell::may_call(&page, crate::console_window::console_target(&app).as_ref()) {
        return Err("not the current console".into());
    }
    Ok(perform(Op::parse(&op)?))
}

#[cfg(target_os = "macos")]
mod system {
    use std::ffi::c_void;
    use std::process::Command;

    /// CFDictionaryKeyCallBacks (CFDictionary.h): a version and five callbacks (retain, release,
    /// copyDescription, equal, hash); only the system's own table is passed, by address.
    #[repr(C)]
    #[allow(dead_code)]
    pub struct CFDictionaryKeyCallBacks { version: isize, callbacks: [*const c_void; 5] }
    /// CFDictionaryValueCallBacks: a version and four callbacks (retain, release, copyDescription, equal).
    #[repr(C)]
    #[allow(dead_code)]
    pub struct CFDictionaryValueCallBacks { version: isize, callbacks: [*const c_void; 4] }

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGPreflightScreenCaptureAccess() -> u8;
        fn CGRequestScreenCaptureAccess() -> u8;
    }
    #[link(name = "ApplicationServices", kind = "framework")]
    extern "C" {
        fn AXIsProcessTrusted() -> u8;
        fn AXIsProcessTrustedWithOptions(options: *const c_void) -> u8;
        static kAXTrustedCheckOptionPrompt: *const c_void;
    }
    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        static kCFBooleanTrue: *const c_void;
        static kCFTypeDictionaryKeyCallBacks: CFDictionaryKeyCallBacks;
        static kCFTypeDictionaryValueCallBacks: CFDictionaryValueCallBacks;
        fn CFDictionaryCreate(allocator: *const c_void, keys: *const *const c_void, values: *const *const c_void,
                              count: isize, key_callbacks: *const CFDictionaryKeyCallBacks,
                              value_callbacks: *const CFDictionaryValueCallBacks) -> *const c_void;
        fn CFRelease(object: *const c_void);
    }

    pub struct System;

    impl super::Tcc for System {
        fn screen(&self) -> Option<bool> { Some(unsafe { CGPreflightScreenCaptureAccess() } != 0) }
        fn accessibility(&self) -> Option<bool> { Some(unsafe { AXIsProcessTrusted() } != 0) }
        fn request_screen(&self) { unsafe { CGRequestScreenCaptureAccess(); } }
        fn request_accessibility(&self) {
            // AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: true}): macOS's 辅助功能 dialog
            unsafe {
                let keys = [kAXTrustedCheckOptionPrompt];
                let values = [kCFBooleanTrue];
                let options = CFDictionaryCreate(std::ptr::null(), keys.as_ptr(), values.as_ptr(), 1,
                                                 &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
                AXIsProcessTrustedWithOptions(options);
                if !options.is_null() { CFRelease(options); }
            }
        }
        fn open(&self, pane: &str) -> bool {
            match Command::new("open").arg(pane).spawn() {
                Ok(mut child) => { std::thread::spawn(move || { let _ = child.wait(); }); true }
                Err(_) => false,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    #[derive(Default)]
    struct Fake { screen: Option<bool>, accessibility: Option<bool>, calls: RefCell<Vec<String>> }

    impl Tcc for Fake {
        fn screen(&self) -> Option<bool> { self.screen }
        fn accessibility(&self) -> Option<bool> { self.accessibility }
        fn request_screen(&self) { self.calls.borrow_mut().push("request_screen".into()); }
        fn request_accessibility(&self) { self.calls.borrow_mut().push("request_accessibility".into()); }
        fn open(&self, pane: &str) -> bool { self.calls.borrow_mut().push(pane.into()); true }
    }

    #[test]
    fn every_operation_the_core_and_the_console_send_is_known_and_nothing_else_is() {
        let core = include_str!("../../../agent_nexus/vnc_mac.py");
        for op in ["request_screen", "request_accessibility", "request"] {
            assert!(core.contains(&format!("\"{op}\"")), "{op}");
        }
        for op in ["status", "request", "request_screen", "request_accessibility", "open_screen", "open_accessibility"] {
            assert!(Op::parse(op).is_ok(), "{op}");
        }
        for bad in ["", "open", "grant", "request_all", "Request"] { assert!(Op::parse(bad).is_err(), "{bad}"); }
        // the core opens the same panes
        assert!(core.contains(SCREEN_PANE) && core.contains(ACCESSIBILITY_PANE));
    }

    #[test]
    fn a_request_asks_only_for_what_is_missing_and_answers_the_state() {
        let fake = Fake { screen: Some(false), accessibility: Some(true), ..Default::default() };
        let state = run(&fake, Op::Request);
        assert_eq!(*fake.calls.borrow(), vec!["request_screen".to_string()]);
        assert_eq!(state, json!({"supported": true, "screen": false, "accessibility": true}));
        let fake = Fake { screen: Some(true), accessibility: Some(false), ..Default::default() };
        run(&fake, Op::RequestScreen);
        assert!(fake.calls.borrow().is_empty(), "granted already: no dialog");
        run(&fake, Op::RequestAccessibility);
        assert_eq!(*fake.calls.borrow(), vec!["request_accessibility".to_string()]);
        let unknown = Fake::default();
        assert_eq!(run(&unknown, Op::Request)["screen"], Value::Null);
        assert!(unknown.calls.borrow().is_empty(), "no answer: nothing asked");
        assert!(run(&unknown, Op::Status).get("opened").is_none());
    }

    #[test]
    fn the_panes_open_the_privacy_lists() {
        let fake = Fake::default();
        assert_eq!(run(&fake, Op::OpenScreen)["opened"], json!(true));
        assert_eq!(run(&fake, Op::OpenAccessibility)["opened"], json!(true));
        assert_eq!(*fake.calls.borrow(), vec![SCREEN_PANE.to_string(), ACCESSIBILITY_PANE.to_string()]);
        assert!(SCREEN_PANE.ends_with("Privacy_ScreenCapture") && ACCESSIBILITY_PANE.ends_with("Privacy_Accessibility"));
    }

    #[test]
    fn elsewhere_nothing_is_supported() {
        if cfg!(target_os = "macos") { return; }
        assert_eq!(perform(Op::Request), json!({"supported": false}));
    }

    #[test]
    fn the_bundle_says_why_it_records_the_screen() {
        // (the TCC prompts themselves carry system text; nothing sends Apple Events, so no such key)
        let plist = include_str!("../Info.plist");
        assert!(plist.contains("<key>NSScreenCaptureUsageDescription</key>"));
        assert!(!plist.contains("<key>NSAppleEventsUsageDescription</key>"));
        assert!(plist.contains("Agent Nexus"));
    }
}
