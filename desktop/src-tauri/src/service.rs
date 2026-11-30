//! `agent-nexus.exe --service`: the Windows service `AgentNexus` (system.rs). It runs the Python
//! core from `%ProgramData%\AgentNexus` as LocalSystem, restarts it when it ends on its own, and
//! stops it cleanly (`POST /api/manager/shutdown`, then the process tree) when the service stops.
#![cfg(target_os = "windows")]

use std::ffi::OsString;
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;
use std::thread;
use std::time::{Duration, Instant};

use windows_service::service::{ServiceControl, ServiceControlAccept, ServiceExitCode, ServiceState, ServiceStatus,
                               ServiceType};
use windows_service::service_control_handler::{self, ServiceControlHandlerResult, ServiceStatusHandle};
use windows_service::{define_windows_service, service_dispatcher};

use crate::bootstrap;
use crate::system::{system_root, SERVICE};

define_windows_service!(ffi_service_main, service_main);

/// Set by the control handler (Stop / Shutdown) and read everywhere the service waits: while the core
/// starts (bootstrap::start_core), while it runs, and in the pause before a restart. A flag, not a
/// queued message: a stop is acted on within a second whatever the service is doing, so it can never
/// sit unread through a start and stop the service later, after whoever asked has given up waiting
/// and started it again (each start of the service is a new process with a fresh flag).
static STOPPING: AtomicBool = AtomicBool::new(false);
static STATUS: OnceLock<ServiceStatusHandle> = OnceLock::new();

pub fn run() -> Result<(), String> {
    service_dispatcher::start(SERVICE, ffi_service_main).map_err(|e| format!("service dispatcher: {e}"))
}

fn service_main(_arguments: Vec<OsString>) {
    let root = system_root();
    // Nothing noted before serve(): start_core rotates the startup log and notes the start in the new one.
    if let Err(error) = serve() {
        bootstrap::note_startup_log(&root, &format!("service ended: {error}"));
    }
}

fn status(state: ServiceState, accept: ServiceControlAccept, wait: Duration) -> ServiceStatus {
    ServiceStatus { service_type: ServiceType::OWN_PROCESS, current_state: state, controls_accepted: accept,
                    exit_code: ServiceExitCode::Win32(0), checkpoint: 0, wait_hint: wait, process_id: None }
}

fn stopping() -> bool { STOPPING.load(Ordering::SeqCst) }

fn report_stop_pending() {
    if let Some(handle) = STATUS.get() {
        let _ = handle.set_service_status(status(ServiceState::StopPending, ServiceControlAccept::empty(),
                                                 Duration::from_secs(30)));
    }
}

/// Sleep up to `total`, waking early for a stop request; true when one came.
fn pause(total: Duration) -> bool {
    let until = Instant::now() + total;
    while Instant::now() < until {
        if stopping() { return true; }
        thread::sleep(Duration::from_millis(250));
    }
    stopping()
}

fn serve() -> Result<(), String> {
    let handler = service_control_handler::register(SERVICE, move |control| match control {
        ServiceControl::Stop | ServiceControl::Shutdown => {
            STOPPING.store(true, Ordering::SeqCst);
            report_stop_pending();  // `sc query` shows STOP_PENDING at once, not RUNNING
            ServiceControlHandlerResult::NoError
        }
        ServiceControl::Interrogate => ServiceControlHandlerResult::NoError,
        _ => ServiceControlHandlerResult::NotImplemented,
    }).map_err(|e| e.to_string())?;
    let _ = STATUS.set(handler);
    // RUNNING before the core is up (that can take minutes after an update): Stop is accepted
    // throughout, which START_PENDING would refuse (error 1061).
    handler.set_service_status(status(ServiceState::Running, ServiceControlAccept::STOP | ServiceControlAccept::SHUTDOWN,
                                      Duration::default())).map_err(|e| e.to_string())?;
    let root = system_root();
    let _ = std::fs::create_dir_all(&root);
    bootstrap::set_root(root.clone());
    let mut restarts: Vec<Instant> = Vec::new();
    while !stopping() {
        let mut child = match bootstrap::start_core(&root, &stopping) {
            Ok(child) => Some(child),
            Err(error) => { bootstrap::note_startup_log(&root, &format!("the service could not start the core: {error}")); None }
        };
        // Wait for a stop request or the core ending.
        let stopped = loop {
            if stopping() { break true; }
            match child.as_mut().map(|c| c.try_wait()) {
                Some(Ok(Some(exit))) => { bootstrap::note_startup_log(&root, &format!("core ended ({exit})")); break false; }
                Some(Ok(None)) => thread::sleep(Duration::from_millis(500)),
                _ => break false,
            }
        };
        if stopped {
            report_stop_pending();
            bootstrap::note_startup_log(&root, "service: stop requested; stopping the core");
            if let Some(child) = child.as_mut() { bootstrap::stop_core(&root, child); }
            break;
        }
        // An update stops the service itself; anything else ending the core is restarted, with a brake.
        restarts.retain(|t| t.elapsed() < Duration::from_secs(600));
        restarts.push(Instant::now());
        let wait = if restarts.len() > 5 { Duration::from_secs(60) } else { Duration::from_secs(3) };
        if pause(wait) { break; }
    }
    bootstrap::note_startup_log(&root, "service: stopped");
    handler.set_service_status(status(ServiceState::Stopped, ServiceControlAccept::empty(), Duration::default()))
        .map_err(|e| e.to_string())?;
    Ok(())
}

/// The process tree of the core, by pid (Python's own children included).
pub fn kill_tree(pid: u32) {
    let mut stop = Command::new("taskkill");
    stop.args(["/F", "/T", "/PID", &pid.to_string()]);
    bootstrap::quiet(&mut stop);
    let _ = stop.output();
    thread::sleep(Duration::from_millis(200));
}
