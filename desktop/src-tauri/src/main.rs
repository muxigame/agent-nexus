#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
mod app_menu;
mod autostart;
mod bootstrap;
mod cli_path;
mod console_window;
mod firewall;
mod macos;
mod picture;
mod shutdown;
#[cfg(target_os = "windows")]
mod service;
mod system;
mod tab_windows;
mod updates;
mod verbs;
mod window_shell;
fn main() { bootstrap::run(); }
