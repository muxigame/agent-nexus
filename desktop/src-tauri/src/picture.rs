//! The remote desktops' pictures in the remote windows (docs/design.md §22.14): drawn by the system behind the page
//! (../picture), which is transparent there. The page says which session's pictures to take and where they go
//! (static/local/desktop-native.js), in one-way messages; it hears the counters as ``anx:picture`` events.
//!
//! A picture has the id its page gave it and belongs to one window. It goes with its tab: the tab's description has
//! the id (tab-layout.js cleanSpec), and [`go`] puts the picture into the tab's new window before that window's page
//! knows of it, so there is no moment without one. ``copy``: the tab was one of several monitors of a connection
//! that stays; the new window gets the picture as it is now under the new id.
use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};

use anx_picture::{Picture, Place, Rect, Window};
use serde_json::{json, Value};
use tauri::{AppHandle, Manager, Webview, WebviewWindow};

use crate::tab_windows;

pub const COMMAND: &str = "remote_picture";
pub const PERMISSION: &str = "allow-remote-picture";

/// ``told``: the number of the last message about its place. Two can overtake each other on their way.
struct Entry { picture: Arc<Picture>, window: Arc<Mutex<String>>, told: u64 }

#[derive(Default)]
pub struct Pictures { entries: Mutex<HashMap<String, Entry>>, handles: Mutex<HashMap<String, Window>> }

fn locked<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> { lock.lock().unwrap_or_else(|e| e.into_inner()) }
fn entries(app: &AppHandle) -> MutexGuard<'_, HashMap<String, Entry>> { locked(&app.state::<Pictures>().inner().entries) }

/// What this computer decodes and how: {"h264": "hardware", "av1": "software", …}, and "full" for full colour (4:4:4).
/// Asked once, early (bootstrap.rs): it takes the graphics driver a moment.
pub fn decodes(ffmpeg: impl FnOnce() -> Option<std::path::PathBuf>) -> &'static Value {
    static DECODES: OnceLock<Value> = OnceLock::new();
    DECODES.get_or_init(|| {
        let folder = ffmpeg();
        set_folder(folder.as_deref());
        let mut all = json!({ "full": !cfg!(target_os = "macos") });
        for (codec, how) in anx_picture::decodes() { all[codec.name()] = json!(how); }
        all
    })
}

#[cfg(target_os = "macos")]
fn set_folder(_: Option<&Path>) {}
#[cfg(not(target_os = "macos"))]
fn set_folder(folder: Option<&Path>) { if let Some(folder) = folder { anx_picture::set_folder(folder); } }

#[cfg(target_os = "macos")]
fn handle(window: &WebviewWindow) -> Option<Window> { window.ns_window().ok().map(|w| w as Window) }
#[cfg(windows)]
fn handle(window: &WebviewWindow) -> Option<Window> { window.hwnd().ok().map(|w| w.0 as Window) }

/// A new window: what the system calls it. Its page shows what is behind it (Windows: tab_windows.rs BACKGROUND).
pub fn known(app: &AppHandle, window: &WebviewWindow) {
    let Some(handle) = handle(window) else { return };
    locked(&app.state::<Pictures>().inner().handles).insert(window.label().into(), handle);
    #[cfg(target_os = "macos")]
    anx_picture::see_through(handle);
}

/// A window is closed, or its page began anew (``but``: the tab it waits for): its pictures end.
pub fn end(app: &AppHandle, label: &str, but: Option<&str>) {
    let mut entries = entries(app);
    let over: Vec<String> = entries.iter().filter(|(id, entry)| *locked(&entry.window) == label && Some(id.as_str()) != but).map(|(id, _)| id.clone()).collect();
    drop_later(over.iter().filter_map(|id| entries.remove(id)).collect());
}

pub fn closed(app: &AppHandle, label: &str) {
    end(app, label, None);
    if let Some(handle) = locked(&app.state::<Pictures>().inner().handles).remove(label) { anx_picture::forget(handle); }
}

/// A picture's end waits for its drawing thread, which the main thread need not do.
fn drop_later(over: Vec<Entry>) { if !over.is_empty() { std::thread::spawn(move || drop(over)); } }

fn tell(app: &AppHandle, window: &Mutex<String>, id: &str, rest: &str) {
    let label = locked(window).clone();
    if let Some(window) = app.get_webview_window(&label) {
        let _ = window.eval(format!("window.dispatchEvent(new CustomEvent('anx:picture',{{detail:Object.assign({{id:{}}},{rest})}}));", json!(id)));
    }
}

/// The id in a tab's description or a message.
fn id_of(value: &Value) -> Option<&str> { value.as_str().filter(|id| (16..=64).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_alphanumeric())) }

fn reporter(app: &AppHandle, window: &Arc<Mutex<String>>, id: &str) -> impl Fn(String) + Send + 'static {
    let (app, window, id) = (app.clone(), window.clone(), id.to_owned());
    move |counters| tell(&app, &window, &id, &counters)
}

/// The picture ``id`` of this window; made when there is none. None: another window's.
fn of(app: &AppHandle, label: &str, id: &str) -> Result<Option<Arc<Picture>>, String> {
    let mut entries = entries(app);
    if let Some(entry) = entries.get(id) { return Ok((*locked(&entry.window) == label).then(|| entry.picture.clone())); }
    let window = Arc::new(Mutex::new(label.to_owned()));
    let picture = Arc::new(Picture::new(reporter(app, &window, id))?);
    entries.insert(id.into(), Entry { picture: picture.clone(), window, told: 0 });
    Ok(Some(picture))
}

/// A tab goes to another window. ``shown``: that window has no other picture, so it is there at once; otherwise its
/// page says where it goes. On the main thread, where the pages' messages come.
pub fn go(app: &AppHandle, tab: &mut Value, to: &WebviewWindow, shown: bool) {
    let Some(id) = id_of(&tab["picture"]).map(str::to_owned) else { return };
    let copy = tab.as_object_mut().and_then(|tab| tab.remove("copy"));
    let (own, target, (answer, answered)) = (app.clone(), to.clone(), std::sync::mpsc::channel());
    let _ = app.run_on_main_thread(move || {
        let Some(at) = handle(&target) else { return };
        let label = target.label().to_owned();
        if let Some(from) = copy.as_ref().and_then(id_of) {
            let source = entries(&own).get(from).map(|entry| (entry.picture.clone(), locked(&entry.window).clone()));
            let Some((source, old)) = source else { return };
            let Some(old) = locked(&own.state::<Pictures>().inner().handles).get(&old).copied() else { return };
            let window = Arc::new(Mutex::new(label));
            match source.split(old, at, reporter(&own, &window, &id)) {
                Ok(picture) => { entries(&own).insert(id, Entry { picture: Arc::new(picture), window, told: 0 }); }
                Err(error) => eprintln!("remote picture: {error}"),
            }
        } else if let Some(entry) = entries(&own).get_mut(&id) {
            entry.told = 0;  // the next page counts its own messages
            *locked(&entry.window) = label;
            if shown { entry.picture.move_to(at); }
        }
        let _ = answer.send(());
    });
    let _ = answered.recv_timeout(std::time::Duration::from_secs(2));
}

/// One message of a remote window's page. On the main thread, one after the other.
#[tauri::command]
pub fn remote_picture(app: AppHandle, webview: Webview, message: Value) -> Result<(), String> {
    let window = tab_windows::asking(&app, &webview)?;
    let id = id_of(&message["id"]).ok_or("no picture")?;
    let what = message["do"].as_str().unwrap_or("");
    if what == "close" {
        let mut entries = entries(&app);
        if entries.get(id).is_some_and(|entry| *locked(&entry.window) == window.label()) { drop_later(entries.remove(id).into_iter().collect()); }
        return Ok(());
    }
    let Some(picture) = of(&app, window.label(), id)? else { return Ok(()) };
    match what {
        "take" => {
            let (port, sid, session) = (message["port"].as_u64().and_then(|n| u16::try_from(n).ok()), id_of(&message["sid"]), message["session"].as_u64());
            let (Some(port), Some(sid), Some(session @ 1..)) = (port, sid, session) else { return Err("take needs a port, a sid and a session".into()) };
            // the remote desktop process's socket, or the console's own for a device of an independent network
            let path = if message["peer"] == json!(true) { "/api/remote/desktop/video" } else { "/desktop/video" };
            let owner = entries(&app).get(id).map(|entry| entry.window.clone());
            let (told, own) = (app.clone(), id.to_owned());
            picture.take(session, port, &format!("{path}?sid={sid}"), move || if let Some(owner) = owner { tell(&told, &owner, &own, &format!("{{session:{session},ended:true}}")); });
        }
        "leave" => picture.leave(),
        "show" | "hide" => {
            let n = message["n"].as_u64().unwrap_or(0);
            if let Some(entry) = entries(&app).get_mut(id) { if n <= entry.told { return Ok(()); } entry.told = n; }
            picture.show(place_of(&message, tab_windows::unit(&window, message["dpr"].as_f64().unwrap_or(1.0))).and_then(|place| Some((handle(&window)?, place))));
        }
        other => return Err(format!("unknown picture message {other:?}")),
    }
    Ok(())
}

/// Where a message says the picture is, ``unit`` of the window's pixels to one of the page's.
fn place_of(message: &Value, unit: f64) -> Option<Place> {
    let rect = |value: &Value| {
        let number = |key: &str| value[key].as_f64().map(|n| n * unit);
        Some(Rect { x: number("x")?, y: number("y")?, width: number("width")?, height: number("height")? })
    };
    Place::new(rect(&message["whole"])?, rect(&message["shown"])?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_is_scaled_to_the_windows_pixels() {
        let message = json!({"whole": {"x": 0, "y": 40, "width": 800, "height": 450}, "shown": {"x": 0, "y": 40, "width": 800, "height": 300}});
        let place = place_of(&message, 1.5).unwrap();
        assert_eq!((place.whole.width, place.shown.y, place.shown.height), (1200.0, 60.0, 450.0));
        assert!(place_of(&json!({"do": "hide"}), 1.0).is_none() && place_of(&json!({"whole": {"x": 1}}), 1.0).is_none());
    }

    #[test]
    fn an_id_is_letters_and_digits() {
        assert_eq!(id_of(&json!("abcdefgh12345678")), Some("abcdefgh12345678"));
        for bad in [json!("short"), json!("abcdefgh/1234567"), json!("a".repeat(65)), json!(5), Value::Null] { assert!(id_of(&bad).is_none()); }
    }

    #[test]
    fn every_message_of_the_page_is_known_here() {
        let page = include_str!("../../../agent_nexus/static/local/desktop-native.js");
        let source = include_str!("picture.rs");
        let words: Vec<_> = page.split("do: \"").skip(1).map(|rest| rest.split('"').next().unwrap()).collect();
        assert!(words.len() >= 5);
        for word in words { assert!(source.contains(&format!("\"{word}\"")), "{word}"); }
    }
}
