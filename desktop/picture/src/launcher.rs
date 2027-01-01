//! What the Ubuntu launcher calls, with ctypes (packaging/ubuntu/remote_windows.py Library): this crate as a library
//! of C functions. A picture is named by its pointer, and by the launcher's own number for it in what it hears.
use std::ffi::{c_char, c_int, CStr, CString};
use std::sync::OnceLock;

use crate::{screen, Picture, Place, Rect, Window};

struct Heard { report: extern "C" fn(u64, *const c_char), ended: extern "C" fn(u64, u64) }
static HEARD: OnceLock<Heard> = OnceLock::new();

fn reporter(number: u64) -> impl Fn(String) + Send + 'static {
    move |counters| if let (Some(heard), Ok(text)) = (HEARD.get(), CString::new(counters)) { (heard.report)(number, text.as_ptr()); }
}

fn made(picture: Result<Picture, String>) -> *mut Picture {
    picture.map_or_else(|error| { eprintln!("remote picture: {error}"); std::ptr::null_mut() }, |picture| Box::into_raw(Box::new(picture)))
}

/// Once, first: where FFmpeg is, and the functions called from any thread -- ``wake(window)``: draw it again;
/// ``report(picture, counters)``; ``ended(picture, session)``.
/// # Safety
/// ``folder`` is a C string; the functions stay.
#[no_mangle]
pub unsafe extern "C" fn anx_start(folder: *const c_char, wake: extern "C" fn(Window), report: extern "C" fn(u64, *const c_char), ended: extern "C" fn(u64, u64)) {
    use std::os::unix::ffi::OsStrExt;
    crate::set_folder(std::ffi::OsStr::from_bytes(CStr::from_ptr(folder).to_bytes()).as_ref());
    let _ = screen::WAKE.set(wake);
    let _ = HEARD.set(Heard { report, ended });
}

/// {"h264": "hardware", …}. It takes the graphics driver a moment, the first time.
#[no_mangle]
pub extern "C" fn anx_decodes() -> *const c_char {
    static SAID: OnceLock<CString> = OnceLock::new();
    SAID.get_or_init(|| {
        let all: Vec<_> = crate::decodes().into_iter().map(|(codec, how)| format!("\"{}\":\"{how}\"", codec.name())).collect();
        CString::new(format!("{{\"full\":true,{}}}", all.join(","))).unwrap()
    }).as_ptr()
}

#[no_mangle]
pub extern "C" fn anx_new(number: u64) -> *mut Picture { made(Picture::new(reporter(number))) }

/// # Safety
/// ``picture`` is one of `anx_new` or `anx_split`, and not used again.
#[no_mangle]
pub unsafe extern "C" fn anx_end(picture: *mut Picture) { drop(Box::from_raw(picture)); }

/// # Safety
/// As the others: ``picture`` has not ended, ``path`` is a C string.
#[no_mangle]
pub unsafe extern "C" fn anx_take(picture: &Picture, number: u64, session: u64, port: u16, path: *const c_char) {
    picture.take(session, port, &CStr::from_ptr(path).to_string_lossy(), move || if let Some(heard) = HEARD.get() { (heard.ended)(number, session); });
}

#[no_mangle]
pub extern "C" fn anx_leave(picture: &Picture) { picture.leave(); }

/// ``whole`` and ``shown``: x, y, width, height in the window's pixels.
#[no_mangle]
pub extern "C" fn anx_show(picture: &Picture, window: Window, whole: &[f64; 4], shown: &[f64; 4]) {
    let rect = |[x, y, width, height]: [f64; 4]| Rect { x, y, width, height };
    picture.show(Place::new(rect(*whole), rect(*shown)).map(|place| (window, place)));
}

#[no_mangle]
pub extern "C" fn anx_hide(picture: &Picture) { picture.show(None); }

#[no_mangle]
pub extern "C" fn anx_move(picture: &Picture, window: Window) { picture.move_to(window); }

#[no_mangle]
pub extern "C" fn anx_split(picture: &Picture, from: Window, window: Window, number: u64) -> *mut Picture { made(picture.split(from, window, reporter(number))) }

/// Draw the window in its GL context, which is current. False: this OpenGL cannot.
#[no_mangle]
pub extern "C" fn anx_draw(window: Window, width: c_int, height: c_int) -> bool {
    screen::draw(window, width, height).map_err(|error| eprintln!("remote picture: {error}")).is_ok()
}

/// The window's GL context ends; it is current.
#[no_mangle]
pub extern "C" fn anx_undraw(window: Window) { screen::undraw(window); }

/// The window is closed.
#[no_mangle]
pub extern "C" fn anx_forget(window: Window) { screen::forget(window); }
