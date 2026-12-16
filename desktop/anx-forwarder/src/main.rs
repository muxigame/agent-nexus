//! `anx.exe` on PATH for Windows (docs/design.md §9.7): a small native forwarder, not a copy of the frozen core.
//!
//! A frozen `anx.exe` does not start without the `_internal` folder beside it, and the core lives in a versioned
//! runtime (`<root>\runtime\<tag>\core\anx.exe`) that an update replaces. This program sits in `<install dir>\bin`
//! (and in a chat run's private `.bin`, agent_nexus/agents/anx_shim.py) and on every run:
//!
//! 1. reads `anx.root` beside itself: line 1 the data root, optionally line 2 the core program to run as it is
//!    (the per-run shim names the core of the client that wrote it); else `ANX_ROOT`, else `%LOCALAPPDATA%\AgentNexus`;
//! 2. resolves `<root>\runtime\current` to `<root>\runtime\<tag>\core\anx.exe` (a tag with a path in it is refused);
//! 3. starts it with `--root <root>` and the caller's arguments, inheriting stdin, stdout and stderr, puts the core
//!    (only the core: what it starts silently breaks away) in a job object that kills it when this process goes
//!    away (a closed console window, a killed parent), and exits with the core's exit code. Ctrl-C reaches both:
//!    this process ignores it and waits, the core handles it.
//!
//! A real exe (not a `.cmd`): cmd.exe would re-parse `& | ^ %` in the arguments and ask "Terminate batch job
//! (Y/N)?" on Ctrl-C, which breaks `anx term` and `anx exec`. No dependencies, so it stays tiny.
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Beside the exe: line 1 the root, optional line 2 the core program.
const ROOT_FILE: &str = "anx.root";
const MISSING: &str = "anx: 找不到 Agent Nexus 运行环境，请先打开 Agent Nexus（或重新安装）";

#[cfg(windows)]
const CORE_EXE: &str = "anx.exe";
#[cfg(not(windows))]
const CORE_EXE: &str = "anx";

#[derive(Debug, PartialEq)]
struct Target { root: PathBuf, program: PathBuf }

/// The root and (optional) program `anx.root` names.
fn read_root_file(dir: &Path) -> Option<(PathBuf, Option<PathBuf>)> {
    let text = std::fs::read_to_string(dir.join(ROOT_FILE)).ok()?;
    let mut lines = text.trim_start_matches('\u{feff}').lines().map(str::trim).filter(|line| !line.is_empty());
    let root = PathBuf::from(lines.next()?);
    Some((root, lines.next().map(PathBuf::from)))
}

/// `<root>\runtime\<current>\core\anx.exe`, or None when `current` is missing, odd or names nothing there.
fn runtime_core(root: &Path) -> Option<PathBuf> {
    let base = root.join("runtime");
    let tag = std::fs::read_to_string(base.join("current")).ok()?;
    let tag = tag.trim();
    if tag.is_empty() || tag.contains(['/', '\\', ':']) || tag.contains("..") { return None; }
    let program = base.join(tag).join("core").join(CORE_EXE);
    program.is_file().then_some(program)
}

fn default_root() -> Option<PathBuf> {
    let from_env = |name: &str| std::env::var_os(name).filter(|value| !value.is_empty()).map(PathBuf::from);
    from_env("ANX_ROOT").or_else(|| from_env("LOCALAPPDATA").map(|local| local.join("AgentNexus")))
}

/// What to run, from the folder this exe is in. A program named in `anx.root` wins while it exists; otherwise
/// the root's current runtime.
fn resolve(dir: &Path) -> Result<Target, String> {
    let (root, program) = match read_root_file(dir) {
        Some(found) => found,
        None => (default_root().ok_or(MISSING)?, None),
    };
    if let Some(program) = program.filter(|program| program.is_file()) {
        return Ok(Target { root, program });
    }
    let program = runtime_core(&root).ok_or(MISSING)?;
    Ok(Target { root, program })
}

fn command(target: &Target, args: impl IntoIterator<Item = OsString>) -> Command {
    let mut command = Command::new(&target.program);
    command.arg("--root").arg(&target.root).args(args);
    command
}

#[cfg(windows)]
mod job {
    //! A job object for the core alone, that kills it when its last handle closes (this process ending). Silent
    //! breakaway: every process the core starts is outside it, so a console window or browser `anx open` starts,
    //! or the window a terminal's `anx serve` opens, outlives this forwarder; the core's plugins are in the core's
    //! own kill-on-close job (agent_nexus/winjob.py) and end with the core. Breakaway allowed as well: the core
    //! starts some programs with CREATE_BREAKAWAY_FROM_JOB, which fails in a job that does not allow it.
    use std::ffi::c_void;

    type Handle = *mut c_void;

    #[repr(C)]
    #[derive(Default)]
    struct BasicLimit {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: u32,
        scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCounters { counts: [u64; 6] }

    #[repr(C)]
    #[derive(Default)]
    struct ExtendedLimit {
        basic: BasicLimit,
        io: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: i32 = 9;
    const JOB_OBJECT_LIMIT_BREAKAWAY_OK: u32 = 0x0000_0800;
    const JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK: u32 = 0x0000_1000;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(attributes: *mut c_void, name: *const u16) -> Handle;
        fn SetInformationJobObject(job: Handle, class: i32, info: *const c_void, length: u32) -> i32;
        fn AssignProcessToJobObject(job: Handle, process: Handle) -> i32;
        fn SetConsoleCtrlHandler(handler: Option<unsafe extern "system" fn(u32) -> i32>, add: i32) -> i32;
    }

    /// Ctrl-C / Ctrl-Break: handled (ignored) here; the core in the same console gets it too and decides. A
    /// handler routine, not `SetConsoleCtrlHandler(NULL, TRUE)`: that would be inherited and the core could
    /// not be interrupted any more.
    unsafe extern "system" fn ignore(_event: u32) -> i32 { 1 }

    /// Ctrl-C and Ctrl-Break are the core's to handle; this process only waits for it.
    pub fn ignore_ctrl() {
        unsafe { SetConsoleCtrlHandler(Some(ignore), 1); }
    }

    /// Put the started core (`process`, its handle) in a kill-on-close job. Best effort: where the job cannot be
    /// made or the core not assigned, it simply runs without it. The job's handle is not inheritable and is never
    /// closed: it closes when this process ends, which is the point.
    pub fn hold(process: Handle) {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null_mut(), std::ptr::null());
            if job.is_null() { return; }
            let mut info = ExtendedLimit::default();
            info.basic.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
                | JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK;
            let size = std::mem::size_of::<ExtendedLimit>() as u32;
            if SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, &info as *const _ as *const c_void, size) != 0 {
                AssignProcessToJobObject(job, process);
            }
        }
    }
}

fn main() {
    let dir = std::env::current_exe().ok().and_then(|exe| exe.parent().map(Path::to_path_buf)).unwrap_or_default();
    let target = match resolve(&dir) {
        Ok(target) => target,
        Err(error) => { eprintln!("{error}"); std::process::exit(127); }
    };
    #[cfg(windows)]
    job::ignore_ctrl();
    let mut child = match command(&target, std::env::args_os().skip(1)).spawn() {
        Ok(child) => child,
        Err(error) => { eprintln!("anx: 无法启动 {}：{error}", target.program.display()); std::process::exit(126); }
    };
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        job::hold(child.as_raw_handle() as _);
    }
    match child.wait() {
        Ok(status) => std::process::exit(status.code().unwrap_or(1)),
        Err(error) => { eprintln!("anx: {error}"); std::process::exit(1); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("anx-forwarder-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn runtime(root: &Path, tag: &str) -> PathBuf {
        let program = root.join("runtime").join(tag).join("core").join(CORE_EXE);
        fs::create_dir_all(program.parent().unwrap()).unwrap();
        fs::write(&program, "").unwrap();
        program
    }

    #[test]
    fn the_root_file_names_the_root_and_current_picks_the_runtime() {
        let base = scratch("current");
        let (bin, root) = (base.join("bin"), base.join("Agent Nexus"));
        fs::create_dir_all(&bin).unwrap();
        fs::write(bin.join(ROOT_FILE), format!("\u{feff}{}\r\n", root.display())).unwrap();
        assert_eq!(resolve(&bin).unwrap_err(), MISSING, "no runtime yet");
        let old = runtime(&root, "0.9.0-aaaa");
        let new = runtime(&root, "0.9.1-bbbb");
        fs::write(root.join("runtime/current"), "0.9.0-aaaa\n").unwrap();
        assert_eq!(resolve(&bin).unwrap(), Target { root: root.clone(), program: old });
        fs::write(root.join("runtime/current"), "0.9.1-bbbb").unwrap();
        assert_eq!(resolve(&bin).unwrap().program, new);
        for bad in ["../0.9.1-bbbb", "..", "", "C:evil", "a\\b"] {
            fs::write(root.join("runtime/current"), bad).unwrap();
            assert!(resolve(&bin).is_err(), "{bad:?} is refused");
        }
        let args = command(&Target { root: root.clone(), program: PathBuf::from("core") }, ["exec".into(), "a & b".into()]);
        let seen: Vec<_> = args.get_args().map(|a| a.to_string_lossy().to_string()).collect();
        assert_eq!(seen, ["--root", &root.display().to_string(), "exec", "a & b"]);
        fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_named_program_wins_while_it_exists() {
        let base = scratch("named");
        let root = base.join("root");
        let current = runtime(&root, "1.0.0-cccc");
        fs::write(root.join("runtime/current"), "1.0.0-cccc").unwrap();
        let own = base.join("app/core").join(CORE_EXE);
        fs::write(base.join(ROOT_FILE), format!("{}\n{}\n", root.display(), own.display())).unwrap();
        assert_eq!(resolve(&base).unwrap().program, current, "named program missing: the current runtime");
        fs::create_dir_all(own.parent().unwrap()).unwrap();
        fs::write(&own, "").unwrap();
        assert_eq!(resolve(&base).unwrap(), Target { root, program: own });
        fs::remove_dir_all(base).unwrap();
    }
}
