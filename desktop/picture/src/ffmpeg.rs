//! FFmpeg, from the libraries the program carries for its own side (PyAV's): decoding on the graphics card, or not.
//! They are loaded from the core's folder; only what is used here is described, and checked where it could change.
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use crate::kind::Codec;

pub type P = *mut c_void;

#[cfg(windows)]
mod library {
    use windows::core::{HSTRING, PCSTR};
    use windows::Win32::Foundation::HMODULE;
    use windows::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryExW, LOAD_WITH_ALTERED_SEARCH_PATH};
    pub const PREFIX: &str = "";
    pub struct Library(HMODULE);
    impl Library {
        /// Stays loaded. The libraries it needs are beside it.
        pub fn open(path: &std::path::Path) -> Result<Self, String> {
            unsafe { LoadLibraryExW(&HSTRING::from(path), None, LOAD_WITH_ALTERED_SEARCH_PATH) }.map(Self).map_err(|e| e.to_string())
        }
        pub fn get(&self, name: &std::ffi::CStr) -> Option<*const ()> { unsafe { GetProcAddress(self.0, PCSTR(name.as_ptr().cast())) }.map(|at| at as *const ()) }
    }
}
#[cfg(unix)]
mod library {
    use std::ffi::{c_char, c_int, c_void, CStr, CString};
    extern "C" {
        fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
        fn dlsym(library: *mut c_void, name: *const c_char) -> *mut c_void;
        fn dlerror() -> *const c_char;
    }
    const RTLD_NOW: c_int = 2;
    pub const PREFIX: &str = "lib";
    pub struct Library(*mut c_void);
    impl Library {
        pub fn open(path: &std::path::Path) -> Result<Self, String> {
            use std::os::unix::ffi::OsStrExt;
            let name = CString::new(path.as_os_str().as_bytes()).map_err(|e| e.to_string())?;
            let opened = unsafe { dlopen(name.as_ptr(), RTLD_NOW) };
            if opened.is_null() { return Err(unsafe { CStr::from_ptr(dlerror()) }.to_string_lossy().into_owned()); }
            Ok(Self(opened))
        }
        pub fn get(&self, name: &CStr) -> Option<*const ()> {
            let at = unsafe { dlsym(self.0, name.as_ptr()) };
            (!at.is_null()).then_some(at as *const ())
        }
    }
}
pub use library::Library;

macro_rules! api { ($($name:ident: fn($($t:ty),*) $(-> $r:ty)?;)*) => {
    #[allow(non_snake_case, dead_code)]  // FFmpeg's names; each system uses a part of them
    pub struct Api { $(pub $name: unsafe extern "C" fn($($t),*) $(-> $r)?,)* }
    impl Api { unsafe fn load(libraries: &[Library]) -> Result<Self, String> { Ok(Self { $($name: {
        let name = CString::new(stringify!($name)).unwrap();
        let at = libraries.iter().find_map(|library| library.get(&name)).ok_or(concat!("FFmpeg without ", stringify!($name)))?;
        std::mem::transmute::<*const (), unsafe extern "C" fn($($t),*) $(-> $r)?>(at)
    },)* }) } }
} }
api! {
    avcodec_find_decoder_by_name: fn(*const c_char) -> P;
    avcodec_alloc_context3: fn(P) -> P;
    avcodec_open2: fn(P, P, P) -> c_int;
    avcodec_send_packet: fn(P, P) -> c_int;
    avcodec_receive_frame: fn(P, P) -> c_int;
    avcodec_free_context: fn(*mut P);
    av_packet_alloc: fn() -> P;
    av_packet_free: fn(*mut P);
    av_packet_unref: fn(P);
    av_new_packet: fn(P, c_int) -> c_int;
    av_frame_alloc: fn() -> P;
    av_frame_free: fn(*mut P);
    av_frame_move_ref: fn(P, P);
    av_frame_unref: fn(P);
    av_hwframe_transfer_data: fn(P, P, c_int) -> c_int;
    av_opt_set: fn(P, *const c_char, *const c_char, c_int) -> c_int;
    av_opt_find: fn(P, *const c_char, *const c_char, c_int, c_int) -> P;
    av_hwdevice_find_type_by_name: fn(*const c_char) -> c_int;
    av_hwdevice_ctx_create: fn(*mut P, c_int, *const c_char, P, c_int) -> c_int;
    av_buffer_ref: fn(P) -> P;
    av_buffer_unref: fn(*mut P);
    av_get_pix_fmt_name: fn(c_int) -> *const c_char;
    av_log_set_level: fn(c_int);
    sws_getCachedContext: fn(P, c_int, c_int, c_int, c_int, c_int, c_int, c_int, P, P, *const f64) -> P;
    sws_getCoefficients: fn(c_int) -> *const c_int;
    sws_setColorspaceDetails: fn(P, *const c_int, c_int, *const c_int, c_int, c_int, c_int, c_int) -> c_int;
    sws_scale: fn(P, *const *const u8, *const c_int, c_int, c_int, *const *mut u8, *const c_int) -> c_int;
    sws_freeContext: fn(P);
}

/// The folder with the libraries; the app says it once (`set_folder`).
static FOLDER: Mutex<Option<PathBuf>> = Mutex::new(None);
pub fn set_folder(folder: &Path) { *FOLDER.lock().unwrap_or_else(|e| e.into_inner()) = Some(folder.to_owned()); }

pub fn api() -> Result<&'static Api, String> {
    static API: OnceLock<Result<Api, String>> = OnceLock::new();
    API.get_or_init(|| {
        let folder = FOLDER.lock().unwrap_or_else(|e| e.into_inner()).clone().ok_or("no folder with FFmpeg")?;
        let names: Vec<PathBuf> = std::fs::read_dir(&folder).map_err(|e| format!("{}: {e}", folder.display()))?.flatten().map(|f| f.path()).collect();
        let open = |stem: &str| {
            let start = format!("{}{stem}-", library::PREFIX);
            let file = names.iter().find(|p| p.file_name().is_some_and(|n| n.to_string_lossy().starts_with(&start))).ok_or(format!("no {stem} in {}", folder.display()))?;
            Library::open(file)
        };
        let api = unsafe { Api::load(&[open("avutil")?, open("swscale")?, open("avcodec")?])? };
        const ERRORS: c_int = 16;
        unsafe { (api.av_log_set_level)(ERRORS) };
        Ok(api)
    }).as_ref().map_err(Clone::clone)
}

/// FFmpeg's own hold on a graphics card.
pub struct Device(P);
impl Device {
    pub fn new(api: &'static Api, kind: &CStr) -> Option<Self> {
        let mut made = std::ptr::null_mut();
        let done = unsafe { (api.av_hwdevice_ctx_create)(&mut made, (api.av_hwdevice_find_type_by_name)(kind.as_ptr()), std::ptr::null(), std::ptr::null_mut(), 0) };
        (done >= 0).then_some(Self(made))
    }
    /// AVBufferRef.data -> AVHWDeviceContext.hwctx -> its first field (AVD3D11VADeviceContext.device)
    #[cfg(windows)]
    pub unsafe fn first(&self) -> P { *(*(*self.0.cast::<P>().add(1)).cast::<P>().add(2)).cast::<P>() }
}
impl Drop for Device { fn drop(&mut self) { if let Ok(api) = api() { unsafe { (api.av_buffer_unref)(&mut self.0) } } } }

/// A decoded picture: an AVFrame, whose first fields have been the same for many versions.
pub struct Frame(P);
impl Frame {
    fn new(api: &Api) -> Self { Self(unsafe { (api.av_frame_alloc)() }) }
    fn number(&self, at: usize) -> c_int { unsafe { *self.0.cast::<u8>().add(at).cast::<c_int>() } }
    pub fn size(&self) -> (u32, u32) { (self.number(104) as u32, self.number(108) as u32) }
    fn format(&self) -> c_int { self.number(116) }
    pub fn format_name(&self) -> &'static str {
        let name = api().map_or(std::ptr::null(), |api| unsafe { (api.av_get_pix_fmt_name)(self.format()) });
        if name.is_null() { "" } else { unsafe { CStr::from_ptr(name) }.to_str().unwrap_or("") }
    }
    pub fn plane(&self, index: usize) -> P { unsafe { *self.0.cast::<P>().add(index) } }
    pub fn pitch(&self, index: usize) -> c_int { self.number(64 + 4 * index) }
}
unsafe impl Send for Frame {}
unsafe impl Sync for Frame {}  // nothing changes a picture once it is there
impl Drop for Frame { fn drop(&mut self) { if let Ok(api) = api() { unsafe { (api.av_frame_free)(&mut self.0) } } } }

pub struct Decoder { api: &'static Api, context: P, packet: P, frame: Frame, next: Frame, hardware: bool }

impl Decoder {
    pub fn new(codec: Codec, device: Option<&Device>) -> Result<Self, String> {
        let api = api()?;
        // FFmpeg's own AV1 decoder only knows the graphics card
        let name = match codec { Codec::H264 => c"h264", Codec::Hevc => c"hevc", Codec::Av1 if device.is_some() => c"av1", Codec::Av1 => c"libdav1d" };
        unsafe {
            let found = (api.avcodec_find_decoder_by_name)(name.as_ptr());
            if found.is_null() { return Err(format!("FFmpeg without {name:?}")); }
            let context = (api.avcodec_alloc_context3)(found);
            let it = Self { api, context, packet: (api.av_packet_alloc)(), frame: Frame::new(api), next: Frame::new(api), hardware: device.is_some() };
            for (key, value) in [(c"flags", c"low_delay"), (c"threads", if device.is_some() { c"1" } else { c"4" }), (c"thread_type", c"slice")] {
                (api.av_opt_set)(context, key.as_ptr(), value.as_ptr(), 0);
            }
            if let Some(device) = device {
                // AVCodecContext.hw_device_ctx is the pointer before hwaccel_flags, whose place its options know
                let option = (api.av_opt_find)(context, c"hwaccel_flags".as_ptr(), std::ptr::null(), 0, 0);
                if option.is_null() { return Err("another FFmpeg: no hwaccel_flags".into()); }
                let offset = *option.cast::<u8>().add(16).cast::<c_int>() as usize;
                let place = context.cast::<u8>().add(offset - 8).cast::<P>();
                if offset % 8 != 0 || !(*place).is_null() { return Err(format!("another FFmpeg: hwaccel_flags at {offset}")); }
                *place = (api.av_buffer_ref)(device.0);
            }
            let opened = (api.avcodec_open2)(context, found, std::ptr::null_mut());
            if opened < 0 { return Err(format!("{name:?} does not open ({opened})")); }
            Ok(it)
        }
    }

    /// Whether there is a new picture; the one before stays when there is none.
    pub fn decode(&mut self, data: &[u8]) -> Result<bool, String> {
        unsafe {
            if (self.api.av_new_packet)(self.packet, data.len() as c_int) < 0 { return Err("no memory for a picture".into()); }
            // AVPacket: buf, pts, dts, data
            std::ptr::copy_nonoverlapping(data.as_ptr(), *self.packet.cast::<*mut u8>().add(3), data.len());
            let sent = (self.api.avcodec_send_packet)(self.context, self.packet);
            (self.api.av_packet_unref)(self.packet);
            if sent < 0 { return Err(format!("a picture was refused ({sent})")); }
            let mut new = false;
            while (self.api.avcodec_receive_frame)(self.context, self.next.0) >= 0 {
                (self.api.av_frame_unref)(self.frame.0);
                (self.api.av_frame_move_ref)(self.frame.0, self.next.0);
                new = true;
            }
            Ok(new)
        }
    }

    pub fn hardware(&self) -> bool { self.hardware && self.on_card() }
    #[cfg(windows)]
    pub fn frame(&self) -> &Frame { &self.frame }
    /// The picture is in the graphics card's memory. (A card that does not know a stream leaves it to the processor.)
    pub fn on_card(&self) -> bool { matches!(self.frame.format_name(), "d3d11" | "cuda") }
    /// The picture in the computer's memory, once; it lives on without the decoder.
    #[cfg(target_os = "linux")]
    pub fn take(&mut self) -> Result<Option<Frame>, String> {
        if self.frame.plane(0).is_null() { return Ok(None); }
        let mut taken = Frame::new(self.api);
        if self.on_card() {
            let done = unsafe { (self.api.av_hwframe_transfer_data)(taken.0, self.frame.0, 0) };
            if done < 0 { return Err(format!("the picture stays on the card ({done})")); }
            unsafe { (self.api.av_frame_unref)(self.frame.0) };
        } else { std::mem::swap(&mut taken, &mut self.frame); }
        Ok(Some(taken))
    }
}
impl Drop for Decoder {
    fn drop(&mut self) { unsafe { (self.api.av_packet_free)(&mut self.packet); (self.api.avcodec_free_context)(&mut self.context); } }
}

/// A part of a picture in memory to BGRA at the size it is shown (Windows, without the graphics card's own conversion).
#[cfg(windows)]
#[derive(Default)]
pub struct Scaler { context: Option<P>, like: [c_int; 5], pub data: Vec<u8> }
#[cfg(windows)]
impl Scaler {
    /// ``part``: left, top, right, bottom in the picture, on even pixels.
    pub fn scale(&mut self, decoder: &Decoder, [left, top, right, bottom]: [i32; 4], size: (u32, u32)) -> Result<(), String> {
        const BGRA: c_int = 28;
        const BILINEAR: c_int = 2;
        const BT709: c_int = 1;
        let (api, frame, name) = (decoder.api, &decoder.frame, decoder.frame.format_name());
        let half = match name { "yuv420p" => 1, "yuv444p" => 0, other => return Err(format!("no pictures in {other}")) };
        let like = [frame.format(), right - left, bottom - top, size.0 as c_int, size.1 as c_int];
        unsafe {
            let context = (api.sws_getCachedContext)(self.context.unwrap_or(std::ptr::null_mut()), like[1], like[2], like[0], like[3], like[4], BGRA, BILINEAR,
                std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null());
            self.context = (!context.is_null()).then_some(context);
            if context.is_null() { return Err(format!("{name} is not converted")); }
            if self.like != like {
                let colours = (api.sws_getCoefficients)(BT709);
                (api.sws_setColorspaceDetails)(context, colours, 0, colours, 1, 0, 1 << 16, 1 << 16);
                self.like = like;
            }
            self.data.resize(size.0 as usize * size.1 as usize * 4, 0);
            let pitches = [frame.pitch(0), frame.pitch(1), frame.pitch(2), 0];
            let plane = |index: usize, half: i32| frame.plane(index).cast::<u8>().cast_const().offset(((top >> half) * pitches[index] + (left >> half)) as isize);
            let from = [plane(0, 0), plane(1, half), plane(2, half), std::ptr::null()];
            let (to, pitch) = ([self.data.as_mut_ptr(), std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut()], [like[3] * 4, 0, 0, 0]);
            (api.sws_scale)(context, from.as_ptr(), pitches.as_ptr(), 0, like[2], to.as_ptr(), pitch.as_ptr());
        }
        Ok(())
    }
}
#[cfg(windows)]
impl Drop for Scaler { fn drop(&mut self) { if let (Ok(api), Some(context)) = (api(), self.context) { unsafe { (api.sws_freeContext)(context) } } } }
