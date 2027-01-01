//! What one of the fixture's own windows looks like, as the system composes it (the page and the picture behind it), and
//! on macOS a place for the windows where nobody sees them. Never the screen, never another program's window.
use std::ffi::c_void;

/// The window's pixels, rows of BGRA.
pub struct Look { pub width: usize, pub height: usize, pub stride: usize, pub pixels: Vec<u8> }

impl Look {
    /// The colour at a place given in fractions of the window, and how opaque it is.
    pub fn at(&self, x: f64, y: f64) -> [u8; 4] {
        let (x, y) = (((self.width as f64 * x) as usize).min(self.width - 1), ((self.height as f64 * y) as usize).min(self.height - 1));
        let p = &self.pixels[y * self.stride + x * 4..];
        [p[2], p[1], p[0], p[3]]
    }
}

#[cfg(target_os = "macos")]
mod system {
    use super::{c_void, Look};
    use objc2_app_kit::{NSApplication, NSApplicationActivationPolicy, NSWindow};
    use objc2_foundation::{MainThreadMarker, NSObjectProtocol, NSPoint, NSRect, NSSize};

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGImageGetWidth(image: *const c_void) -> usize;
        fn CGImageGetHeight(image: *const c_void) -> usize;
        fn CGImageRelease(image: *const c_void);
        fn CGColorSpaceCreateWithName(name: *const c_void) -> *const c_void;
        fn CGColorSpaceRelease(space: *const c_void);
        fn CGBitmapContextCreate(data: *mut c_void, width: usize, height: usize, bits: usize, stride: usize, space: *const c_void, info: u32) -> *mut c_void;
        fn CGContextDrawImage(context: *mut c_void, rect: NSRect, image: *const c_void);
        fn CGContextRelease(context: *mut c_void);
        static kCGColorSpaceSRGB: *const c_void;
        fn CGWindowLevelForKey(key: i32) -> i32;
    }
    extern "C" { fn dlsym(handle: *mut c_void, name: *const std::ffi::c_char) -> *mut c_void; }
    const DEFAULT: *mut c_void = -2isize as *mut c_void;
    const DESKTOP_WINDOW: i32 = 2;
    const INCLUDING_WINDOW: u32 = 1 << 3;
    const BEST_RESOLUTION: u32 = 1 << 3;
    const IGNORE_FRAMING: u32 = 1;
    const BGRA: u32 = 2 | 2 << 12;

    /// Under the desktop's own picture: composed as any window, seen by nobody. On the main thread.
    pub fn hide(window: *mut c_void) {
        unsafe {
            let Some(window) = window.cast::<NSWindow>().as_ref() else { return };
            window.setLevel(CGWindowLevelForKey(DESKTOP_WINDOW) as isize - 1);
            // the page would stop drawing where it is covered
            let Some(content) = window.contentView() else { return };
            for view in content.subviews().iter() {
                if view.respondsToSelector(objc2::sel!(_setWindowOcclusionDetectionEnabled:)) { let _: () = objc2::msg_send![&*view, _setWindowOcclusionDetectionEnabled: false]; }
            }
        }
    }

    /// The app takes neither the keyboard nor a place in the Dock.
    pub fn quiet() {
        if let Some(main) = MainThreadMarker::new() { NSApplication::sharedApplication(main).setActivationPolicy(NSApplicationActivationPolicy::Prohibited); }
    }

    pub fn look(window: *mut c_void) -> Option<Look> {
        type Create = unsafe extern "C" fn(NSRect, u32, u32, u32) -> *const c_void;
        unsafe {
            // not in the SDK any more, still in the system; a program's own windows need no permission
            let create = dlsym(DEFAULT, c"CGWindowListCreateImage".as_ptr());
            if create.is_null() { return None; }
            let create: Create = std::mem::transmute(create);
            let number = window.cast::<NSWindow>().as_ref()?.windowNumber() as u32;
            let null = NSRect::new(NSPoint::new(f64::INFINITY, f64::INFINITY), NSSize::new(0.0, 0.0));
            let image = create(null, INCLUDING_WINDOW, number, BEST_RESOLUTION | IGNORE_FRAMING);
            if image.is_null() { return None; }
            // it has the display's colours: back to sRGB
            let (width, height) = (CGImageGetWidth(image), CGImageGetHeight(image));
            let mut pixels = vec![0u8; width * height * 4];
            let space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
            let context = CGBitmapContextCreate(pixels.as_mut_ptr().cast(), width, height, 8, width * 4, space, BGRA);
            CGContextDrawImage(context, NSRect::new(NSPoint::new(0.0, 0.0), NSSize::new(width as f64, height as f64)), image);
            CGContextRelease(context);
            CGColorSpaceRelease(space);
            CGImageRelease(image);
            (width > 0 && height > 0).then_some(Look { width, height, stride: width * 4, pixels })
        }
    }
}

#[cfg(windows)]
mod system {
    use super::{c_void, Look};
    type Handle = *mut c_void;
    #[repr(C)] #[derive(Default)] struct Edges { left: i32, top: i32, right: i32, bottom: i32 }
    #[repr(C)] struct Header { size: u32, width: i32, height: i32, planes: u16, bits: u16, rest: [u32; 6] }
    #[link(name = "user32")]
    extern "system" {
        fn GetClientRect(window: Handle, rect: *mut Edges) -> i32;
        fn GetDC(window: Handle) -> Handle;
        fn ReleaseDC(window: Handle, context: Handle) -> i32;
        fn PrintWindow(window: Handle, context: Handle, flags: u32) -> i32;
    }
    #[link(name = "gdi32")]
    extern "system" {
        fn CreateCompatibleDC(context: Handle) -> Handle;
        fn CreateDIBSection(context: Handle, header: *const Header, usage: u32, bits: *mut *mut c_void, section: Handle, offset: u32) -> Handle;
        fn SelectObject(context: Handle, object: Handle) -> Handle;
        fn DeleteObject(object: Handle) -> i32;
        fn DeleteDC(context: Handle) -> i32;
    }
    #[link(name = "dwmapi")]
    extern "system" { fn DwmGetWindowAttribute(window: Handle, attribute: u32, value: *mut c_void, size: u32) -> i32; }
    const CLIENT_ONLY_AND_COMPOSED: u32 = 1 | 2;  // PW_CLIENTONLY | PW_RENDERFULLCONTENT
    const DWMWA_CLOAKED: u32 = 14;

    pub fn cloaked(window: Handle) -> bool {
        let mut cloaked = 0u32;
        unsafe { DwmGetWindowAttribute(window, DWMWA_CLOAKED, (&mut cloaked as *mut u32).cast(), 4); }
        cloaked != 0
    }

    pub fn look(window: Handle) -> Option<Look> {
        unsafe {
            let mut edges = Edges::default();
            GetClientRect(window, &mut edges);
            let (width, height) = (edges.right, edges.bottom);
            if width <= 0 || height <= 0 { return None; }
            let header = Header { size: 40, width, height: -height, planes: 1, bits: 32, rest: [0; 6] };
            let screen = GetDC(std::ptr::null_mut());
            let context = CreateCompatibleDC(screen);
            let mut bits = std::ptr::null_mut();
            let bitmap = CreateDIBSection(context, &header, 0, &mut bits, std::ptr::null_mut(), 0);
            let old = SelectObject(context, bitmap);
            let done = PrintWindow(window, context, CLIENT_ONLY_AND_COMPOSED) != 0 && !bits.is_null();
            let look = done.then(|| Look { width: width as usize, height: height as usize, stride: width as usize * 4,
                pixels: std::slice::from_raw_parts(bits.cast::<u8>(), (width * height * 4) as usize).to_vec() });
            SelectObject(context, old);
            DeleteObject(bitmap);
            DeleteDC(context);
            ReleaseDC(std::ptr::null_mut(), screen);
            look
        }
    }
}

pub use system::*;
