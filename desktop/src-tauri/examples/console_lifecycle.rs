//! Isolated native verification. This example never imports bootstrap, starts a
//! manager, installs the single-instance plugin, or controls another process.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
#[path = "../src/console_window.rs"]
mod console_window;
#[path = "../src/tab_windows.rs"]
#[allow(dead_code)]
mod tab_windows;
#[path = "../src/picture.rs"]
mod picture;
#[path = "support/look.rs"]
mod look;

use std::{env, fs, path::PathBuf, sync::{Arc, atomic::{AtomicU64, Ordering}}, thread, time::{Duration, Instant}};
use serde_json::{json, Value};
use tauri::{Manager, RunEvent, Url, WindowEvent};
use console_window::{ConsoleWindowState, Target, LABEL};

fn write_status(path: &PathBuf, value: &Value) {
    let temporary = path.with_extension("tmp");
    if fs::write(&temporary, serde_json::to_vec(value).unwrap()).is_ok() {
        let _ = fs::rename(temporary, path);
    }
}

/// How far below the window's top the middle of macOS's own buttons is (points); null elsewhere.
#[cfg(target_os = "macos")]
fn lights(app: &tauri::AppHandle, window: &tauri::WebviewWindow) -> Value {
    let (own, (answer, answered)) = (window.clone(), std::sync::mpsc::channel());
    let _ = app.run_on_main_thread(move || {
        let middle = own.ns_window().ok().and_then(|w| unsafe { w.cast::<objc2_app_kit::NSWindow>().as_ref() }).and_then(|w| {
            let button = w.standardWindowButton(objc2_app_kit::NSWindowButton::CloseButton)?;
            let at = button.convertRect_toView(button.bounds(), None);
            Some(w.frame().size.height - at.origin.y - at.size.height / 2.0)
        });
        let _ = answer.send(json!(middle));
    });
    answered.recv_timeout(Duration::from_millis(500)).unwrap_or(Value::Null)
}
#[cfg(not(target_os = "macos"))]
fn lights(_: &tauri::AppHandle, _: &tauri::WebviewWindow) -> Value { Value::Null }

/// The colours of a window at ``points`` (fractions of it), on the main thread; null when it cannot be read.
fn colours(app: &tauri::AppHandle, window: &tauri::WebviewWindow, points: &Value) -> Value {
    let points: Vec<(f64, f64)> = points.as_array().into_iter().flatten().filter_map(|p| Some((p[0].as_f64()?, p[1].as_f64()?))).collect();
    let (own, (answer, answered)) = (window.clone(), std::sync::mpsc::channel());
    let _ = app.run_on_main_thread(move || {
        #[cfg(target_os = "macos")]
        let handle = own.ns_window().ok();
        #[cfg(windows)]
        let handle = own.hwnd().ok().map(|w| w.0);
        let _ = answer.send(handle.and_then(look::look).map(|look| points.iter().map(|(x, y)| look.at(*x, *y)).collect::<Vec<_>>()));
    });
    json!(answered.recv_timeout(Duration::from_secs(2)).ok().flatten())
}

#[cfg(target_os = "macos")]
fn unseen() -> bool { env::var_os("ANX_FIXTURE_UNSEEN").is_some_and(|value| !value.is_empty()) }

/// Shown, and not only kept ready out of sight (tab_windows.rs stock).
fn visible(window: &tauri::WebviewWindow) -> bool {
    #[cfg(windows)]
    if window.hwnd().is_ok_and(|w| look::cloaked(w.0)) { return false; }
    window.is_visible().unwrap_or(false)
}

fn main() {
    let args: Vec<String> = env::args().collect();
    assert_eq!(args.len(), 5, "expected fixture URL, isolated profile, control file, status file");
    let url: Url = args[1].parse().expect("fixture URL");
    assert_eq!(url.scheme(), "http");
    assert_eq!(url.host_str(), Some("127.0.0.1"));
    let profile = PathBuf::from(&args[2]);
    let control = PathBuf::from(&args[3]);
    let status = PathBuf::from(&args[4]);
    let mut context = tauri::generate_context!();
    context.config_mut().identifier = format!("io.github.muxigame.agentnexus.traytest.p{}", std::process::id());
    let close_requests = Arc::new(AtomicU64::new(0));
    let destroyed = Arc::new(AtomicU64::new(0));
    let close_in_worker = close_requests.clone();
    let destroyed_in_worker = destroyed.clone();
    let app = tauri::Builder::default().manage(ConsoleWindowState::isolated(profile).with_viewer(tab_windows::open))
        .manage(tab_windows::TabWindows::new("", |_| env::var_os("ANX_FFMPEG").map(PathBuf::from)))
        .manage(picture::Pictures::default()).invoke_handler(tauri::generate_handler![tab_windows::tab_window, picture::remote_picture])
        .plugin(tauri::plugin::Builder::<_, ()>::new("unseen").on_webview_ready(|webview| {
            #[cfg(target_os = "macos")]
            if unseen() { if let Ok(window) = webview.window().ns_window() { look::hide(window); } }
            let _ = webview;
        }).build())
        .setup(move |app| {
            #[cfg(target_os = "macos")]
            if unseen() { look::quiet(); }
            let app = app.handle().clone();
            console_window::open(&app, Target::Console(url.clone()));
            thread::spawn(move || {
                let started = Instant::now();
                let mut last_id = 0;
                let mut error = String::new();
                let mut seen = Value::Null;
                loop {
                    if started.elapsed() > Duration::from_secs(240) { app.exit(2); return; }
                    if let Ok(command) = fs::read(&control).ok().and_then(|data| serde_json::from_slice::<Value>(&data).ok()).ok_or(()) {
                        let id = command["id"].as_u64().unwrap_or(0);
                        if id > last_id {
                            last_id = id;
                            let action = command["action"].as_str().unwrap_or("");
                            let window = if let Some(label) = command["label"].as_str() {
                                app.get_webview_window(label)
                            } else if let Some(target) = command["fragment"].as_str() {
                                app.webview_windows().into_values().find(|w| w.url().ok().and_then(|u|
                                    u.fragment().map(|s| s == target)).unwrap_or(false))
                            } else { app.get_webview_window(LABEL) };
                            let result: tauri::Result<()> = match action {
                                "open" => {
                                    let target = command["url"].as_str().and_then(|value| value.parse::<Url>().ok()).unwrap_or_else(|| url.clone());
                                    if target.scheme() != "http" || target.host_str() != Some("127.0.0.1") {
                                        error = "only isolated loopback fixture URLs are allowed".into();
                                    } else {
                                        for _ in 0..command["repeat"].as_u64().unwrap_or(1).min(50) {
                                            console_window::open(&app, Target::Console(target.clone()));
                                        }
                                    }
                                    Ok(())
                                }
                                "close" => window.as_ref().map(|window| window.close()).unwrap_or(Ok(())),
                                "hide" => window.as_ref().map(|window| {
                                    let result = window.hide();
                                    console_window::sync_visibility(window);
                                    result
                                }).unwrap_or(Ok(())),
                                "minimize" => window.as_ref().map(|window| window.minimize()).unwrap_or(Ok(())),
                                "maximize" => window.as_ref().map(|window| window.maximize()).unwrap_or(Ok(())),
                                "unmaximize" => window.as_ref().map(|window| window.unmaximize()).unwrap_or(Ok(())),
                                "resize" => window.as_ref().map(|window| window.set_size(tauri::LogicalSize::new(920.0, 640.0))).unwrap_or(Ok(())),
                                "eval" => window.as_ref().map(|window| window.eval(command["script"].as_str().unwrap_or(""))).unwrap_or(Ok(())),
                                "navigate-ready" => {
                                    let target = command["url"].as_str().and_then(|value| value.parse().ok()).unwrap_or_else(|| url.clone());
                                    console_window::navigate_if_open(&app, target);
                                    Ok(())
                                }
                                "place" => window.as_ref().map(|window| {
                                    window.set_size(tauri::LogicalSize::new(620.0, 300.0))?;
                                    window.set_position(tauri::LogicalPosition::new(command["x"].as_f64().unwrap_or(0.0), command["y"].as_f64().unwrap_or(0.0)))?;
                                    window.set_focus()
                                }).unwrap_or(Ok(())),
                                // the pointer the tab windows follow, in their own units (tab_windows.rs PLAYED)
                                "pointer" => {
                                    *tab_windows::PLAYED.lock().unwrap() = command["x"].as_f64().zip(command["y"].as_f64())
                                        .map(|(x, y)| (x, y, command["down"].as_bool().unwrap_or(false)));
                                    Ok(())
                                }
                                "look" => { seen = window.as_ref().map(|window| colours(&app, window, &command["points"])).unwrap_or_default(); Ok(()) }
                                "exit" => { app.exit(0); return; }
                                _ => { error = format!("unknown test command: {action}"); Ok(()) }
                            };
                            if let Err(problem) = result { error = problem.to_string(); }
                        }
                    }
                    let window = app.get_webview_window(LABEL);
                    let details = window.as_ref().map(|window| {
                        let size = window.inner_size().ok();
                        let scale = window.scale_factor().ok().unwrap_or(1.0);
                        let logical = size.map(|value| value.to_logical::<f64>(scale));
                        json!({"url":window.url().ok().map(|value|value.to_string()),
                            "visible":window.is_visible().ok(), "minimized":window.is_minimized().ok(),
                            "maximized":window.is_maximized().ok(),
                            "width":logical.map(|value|value.width), "height":logical.map(|value|value.height)})
                    });
                    write_status(&status, &json!({"pid":std::process::id(),"last_command":last_id,
                        "windows":app.webview_windows().len(),"window":details,"error":error,"look":seen,
                        "tab_windows":app.webview_windows().iter().filter(|(label, _)| label.starts_with("view-")).map(|(label, w)| {
                            let (at, size, scale) = (w.inner_position().unwrap_or_default(), w.inner_size().unwrap_or_default(), w.scale_factor().unwrap_or(1.0));
                            json!({"label":label,"visible":visible(w),"title":w.title().ok(),"focused":w.is_focused().ok(),
                                "lights":lights(&app, w), "x":at.x,"y":at.y,"width":size.width,"height":size.height,"scale":scale})
                        }).collect::<Vec<_>>(),
                        "close_requests":close_in_worker.load(Ordering::SeqCst),
                        "destroyed":destroyed_in_worker.load(Ordering::SeqCst)}));
                    thread::sleep(Duration::from_millis(25));
                }
            });
            Ok(())
        }).build(context).expect("isolated Tauri fixture");
    app.run(move |app, event| {
        match &event {
            RunEvent::WindowEvent { label, event: WindowEvent::CloseRequested { .. }, .. } if label == LABEL => {
                close_requests.fetch_add(1, Ordering::SeqCst);
            }
            RunEvent::WindowEvent { label, event: WindowEvent::Destroyed, .. } if label == LABEL => {
                destroyed.fetch_add(1, Ordering::SeqCst);
            }
            _ => {}
        }
        console_window::handle_event(app, &event, false);
    });
}
