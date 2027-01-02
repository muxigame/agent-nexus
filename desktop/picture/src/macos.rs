//! macOS: VideoToolbox decodes, and a layer in a view under the page's shows the picture.
use std::ffi::{c_int, c_void};
use std::mem::ManuallyDrop;
use std::ptr::{null, null_mut};
use std::sync::{Arc, Mutex};

use objc2::rc::Retained;
use objc2::runtime::AnyObject;
use objc2::{class, msg_send, Encode, Encoding};

use crate::kind::{units, Codec};
use crate::{Place, Rect};

/// An NSWindow, as long as it is open.
pub type Window = isize;

type Ref = *const c_void;
type Done<T = ()> = Result<T, String>;

#[repr(C)] #[derive(Clone, Copy)] struct Time { value: i64, scale: i32, flags: u32, epoch: i64 }
#[repr(C)] struct Timing { duration: Time, shown: Time, decoded: Time }
#[repr(C)] struct Callback { run: extern "C" fn(*mut c_void, *mut c_void, i32, u32, Ref, Time, Time), context: *mut c_void }
#[repr(C)] #[derive(Clone, Copy)] struct CGRect { x: f64, y: f64, width: f64, height: f64 }
unsafe impl Encode for CGRect {
    const ENCODING: Encoding = Encoding::Struct("CGRect", &[Encoding::Struct("CGPoint", &[f64::ENCODING, f64::ENCODING]), Encoding::Struct("CGSize", &[f64::ENCODING, f64::ENCODING])]);
}

#[link(name = "CoreFoundation", kind = "framework")]
extern "C" {
    static kCFBooleanTrue: Ref;
    static kCFTypeDictionaryKeyCallBacks: c_void;
    static kCFTypeDictionaryValueCallBacks: c_void;
    fn CFRelease(it: Ref);
    fn CFRetain(it: Ref) -> Ref;
    fn CFDictionaryCreate(allocator: Ref, keys: *const Ref, values: *const Ref, count: isize, keys_how: *const c_void, values_how: *const c_void) -> Ref;
    fn CFDictionarySetValue(dictionary: Ref, key: Ref, value: Ref);
    fn CFArrayGetValueAtIndex(array: Ref, index: isize) -> Ref;
    fn CFDataCreate(allocator: Ref, data: *const u8, length: isize) -> Ref;
    fn CFNumberCreate(allocator: Ref, kind: isize, value: *const c_void) -> Ref;
    fn CFStringCreateWithCString(allocator: Ref, text: *const std::ffi::c_char, encoding: u32) -> Ref;
}
#[link(name = "CoreMedia", kind = "framework")]
extern "C" {
    static kCMTimeInvalid: Time;
    static kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms: Ref;
    static kCMSampleAttachmentKey_DisplayImmediately: Ref;
    fn CMVideoFormatDescriptionCreate(allocator: Ref, codec: u32, width: i32, height: i32, extensions: Ref, out: *mut Ref) -> i32;
    fn CMVideoFormatDescriptionCreateFromH264ParameterSets(allocator: Ref, count: usize, sets: *const *const u8, sizes: *const usize, header: c_int, out: *mut Ref) -> i32;
    fn CMVideoFormatDescriptionCreateFromHEVCParameterSets(allocator: Ref, count: usize, sets: *const *const u8, sizes: *const usize, header: c_int, extensions: Ref, out: *mut Ref) -> i32;
    fn CMVideoFormatDescriptionCreateForImageBuffer(allocator: Ref, image: Ref, out: *mut Ref) -> i32;
    fn CMBlockBufferCreateWithMemoryBlock(allocator: Ref, block: *const c_void, length: usize, free: Ref, source: Ref, offset: usize, size: usize, flags: u32, out: *mut Ref) -> i32;
    fn CMSampleBufferCreateReady(allocator: Ref, data: Ref, format: Ref, samples: isize, timings: isize, timing: *const Timing, sizes: isize, size: *const usize, out: *mut Ref) -> i32;
    fn CMSampleBufferCreateReadyWithImageBuffer(allocator: Ref, image: Ref, format: Ref, timing: *const Timing, out: *mut Ref) -> i32;
    fn CMSampleBufferGetSampleAttachmentsArray(sample: Ref, create: u8) -> Ref;
}
#[link(name = "CoreVideo", kind = "framework")]
extern "C" {
    static kCVPixelBufferPixelFormatTypeKey: Ref;
    static kCVPixelBufferIOSurfacePropertiesKey: Ref;
    static kCVImageBufferTransferFunctionKey: Ref;
    static kCVImageBufferTransferFunction_sRGB: Ref;
    static kCVImageBufferCGColorSpaceKey: Ref;
    fn CVBufferSetAttachment(buffer: Ref, key: Ref, value: Ref, mode: u32);
    fn CVBufferRemoveAttachment(buffer: Ref, key: Ref);
}
const PROPAGATE: u32 = 1;
#[link(name = "VideoToolbox", kind = "framework")]
extern "C" {
    static kVTDecompressionPropertyKey_RealTime: Ref;
    static kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder: Ref;
    fn VTDecompressionSessionCreate(allocator: Ref, format: Ref, decoder: Ref, pictures: Ref, callback: *const Callback, out: *mut Ref) -> i32;
    fn VTDecompressionSessionDecodeFrame(session: Ref, sample: Ref, flags: u32, context: *mut c_void, info: *mut u32) -> i32;
    fn VTDecompressionSessionCanAcceptFormatDescription(session: Ref, format: Ref) -> u8;
    fn VTDecompressionSessionInvalidate(session: Ref);
    fn VTSessionSetProperty(session: Ref, key: Ref, value: Ref) -> i32;
    fn VTSessionCopyProperty(session: Ref, key: Ref, allocator: Ref, value: *mut Ref) -> i32;
    fn VTIsHardwareDecodeSupported(codec: u32) -> u8;
}
#[link(name = "AVFoundation", kind = "framework")]
extern "C" { static AVLayerVideoGravityResize: Ref; }
#[link(name = "QuartzCore", kind = "framework")]
#[link(name = "AppKit", kind = "framework")]
extern "C" {}
extern "C" {
    static _dispatch_main_q: c_void;
    fn dispatch_sync_f(queue: *const c_void, context: *mut c_void, run: extern "C" fn(*mut c_void));
    fn pthread_main_np() -> c_int;
}

/// A Core Foundation object of our own.
struct Own(Ref);
impl Own {
    /// What a "Create" function gave back.
    fn made(make: impl FnOnce(*mut Ref) -> i32, what: &str) -> Done<Self> {
        let mut it = null();
        let status = make(&mut it);
        if status != 0 || it.is_null() { return Err(format!("{what}: {status}")); }
        Ok(Self(it))
    }
    fn dictionary(pairs: &[(Ref, Ref)]) -> Self {
        let (keys, values): (Vec<Ref>, Vec<Ref>) = pairs.iter().copied().unzip();
        Self(unsafe { CFDictionaryCreate(null(), keys.as_ptr(), values.as_ptr(), pairs.len() as isize, &raw const kCFTypeDictionaryKeyCallBacks, &raw const kCFTypeDictionaryValueCallBacks) })
    }
}
impl Drop for Own { fn drop(&mut self) { if !self.0.is_null() { unsafe { CFRelease(self.0) } } } }

/// Run it on the main thread, which alone may touch views, and wait for it.
fn on_main<T>(run: impl FnOnce() -> T) -> T {
    extern "C" fn call<T, F: FnOnce() -> T>(context: *mut c_void) {
        let pair = unsafe { &mut *context.cast::<(Option<F>, Option<T>)>() };
        pair.1 = pair.0.take().map(|run| run());
    }
    if unsafe { pthread_main_np() } != 0 { return run(); }
    fn sync<T, F: FnOnce() -> T>(run: F) -> T {
        let mut pair = (Some(run), None);
        unsafe { dispatch_sync_f(&raw const _dispatch_main_q, (&raw mut pair).cast(), call::<T, F>) };
        pair.1.unwrap()
    }
    sync(run)
}

// ---------------------------------------------------------------- the window

/// A view that shows the part of the picture that is to be seen, with the layer of the whole picture in it.
pub struct Layer { view: OnMain, clip: OnMain, picture: OnMain, at: Mutex<Option<Window>> }
/// A view or layer, whose last reference may only go on the main thread.
type OnMain = ManuallyDrop<Retained<AnyObject>>;
unsafe impl Send for Layer {}
unsafe impl Sync for Layer {}

pub fn forget(_window: Window) {}

/// The page is transparent where it draws nothing; the window behind it has the background.
pub fn see_through(window: Window) {
    on_main(|| unsafe {
        let Some(window) = (window as *const AnyObject).as_ref() else { return };
        let content: Option<Retained<AnyObject>> = msg_send![window, contentView];
        let views: Option<Retained<AnyObject>> = content.and_then(|content| msg_send![&content, subviews]);
        let Some(views) = views else { return };
        let count: usize = msg_send![&views, count];
        for n in 0..count {
            let view: Retained<AnyObject> = msg_send![&views, objectAtIndex: n];
            let page: bool = msg_send![&view, isKindOfClass: class!(WKWebView)];
            if !page { continue; }
            // what every app with a transparent page sets; WebKit has no public name for it
            let (no, key): (Retained<AnyObject>, Retained<AnyObject>) = (msg_send![class!(NSNumber), numberWithBool: false], msg_send![class!(NSString), stringWithUTF8String: c"drawsBackground".as_ptr()]);
            let _: () = msg_send![&view, setValue: &*no, forKey: &*key];
        }
    });
}

/// Layers change at once, not over a quarter of a second.
unsafe fn at_once(run: impl FnOnce()) {
    let _: () = msg_send![class!(CATransaction), begin];
    let _: () = msg_send![class!(CATransaction), setDisableActions: true];
    run();
    let _: () = msg_send![class!(CATransaction), commit];
}

impl Layer {
    pub fn new() -> Done<Self> {
        on_main(|| unsafe {
            let view: Option<Retained<AnyObject>> = msg_send![class!(NSView), new];
            let clip: Option<Retained<AnyObject>> = msg_send![class!(CALayer), new];
            let picture: Option<Retained<AnyObject>> = msg_send![class!(AVSampleBufferDisplayLayer), new];
            let (Some(view), Some(clip), Some(picture)) = (view, clip, picture) else { return Err("no layer".into()) };
            let _: () = msg_send![&picture, setVideoGravity: AVLayerVideoGravityResize.cast::<AnyObject>()];
            let _: () = msg_send![&clip, setMasksToBounds: true];
            let _: () = msg_send![&clip, addSublayer: &*picture];
            let _: () = msg_send![&view, setLayer: &*clip];  // before wantsLayer: the layer is ours
            let _: () = msg_send![&view, setWantsLayer: true];
            Ok(Self { view: OnMain::new(view), clip: OnMain::new(clip), picture: OnMain::new(picture), at: Mutex::new(None) })
        })
    }

    pub fn put(&self, window: Window, place: &Place) {
        let Place { whole, shown } = *place;
        on_main(|| unsafe {
            let Some(window_) = (window as *const AnyObject).as_ref() else { return };
            let content: Option<Retained<AnyObject>> = msg_send![window_, contentView];
            let Some(content) = content else { return };
            let bounds: CGRect = msg_send![&content, bounds];
            let flipped: bool = msg_send![&content, isFlipped];
            let y = if flipped { shown.y } else { bounds.height - shown.y - shown.height };
            at_once(|| {
                let _: () = msg_send![&*self.view, setFrame: CGRect { x: shown.x, y, width: shown.width, height: shown.height }];
                // keeps its distance from the top while the window is resized, until the page says where it goes
                let keep: usize = if flipped { 32 } else { 8 };
                let _: () = msg_send![&*self.view, setAutoresizingMask: keep];
                let _: () = msg_send![&*self.picture, setFrame: inside(whole, shown)];
                let mut at = self.at.lock().unwrap_or_else(|e| e.into_inner());
                if at.replace(window) != Some(window) {
                    const BELOW: isize = -1;
                    let _: () = msg_send![&content, addSubview: &**self.view, positioned: BELOW, relativeTo: null::<AnyObject>()];
                }
            });
        });
    }

    pub fn hide(&self) {
        on_main(|| unsafe {
            if self.at.lock().unwrap_or_else(|e| e.into_inner()).take().is_some() { let _: () = msg_send![&*self.view, removeFromSuperview]; }
        });
    }
}

/// The whole picture in the part that is shown; a layer's y goes up.
fn inside(whole: Rect, shown: Rect) -> CGRect {
    CGRect { x: whole.x - shown.x, y: shown.y + shown.height - whole.y - whole.height, width: whole.width, height: whole.height }
}

impl Drop for Layer {
    fn drop(&mut self) {
        on_main(|| unsafe { for one in [&mut self.view, &mut self.clip, &mut self.picture] { ManuallyDrop::drop(one); } });
    }
}

// ---------------------------------------------------------------- drawing

pub struct Painter { layer: Arc<Layer>, format: Option<(Own, (u32, u32))>, empty: bool }

impl Painter {
    pub fn new(layer: &Arc<Layer>) -> Done<Self> { Ok(Self { layer: layer.clone(), format: None, empty: true }) }

    /// Draw there from now on; the other layer keeps the last picture.
    pub fn onto(&mut self, layer: &Arc<Layer>) { (self.layer, self.empty) = (layer.clone(), true); }

    /// The layer shows the picture at the next refresh, whatever it still had. Its place is the view's (`Layer::put`).
    pub fn draw(&mut self, decoder: &mut Decoder, _place: &Place) -> Done {
        let Some(image) = decoder.picture.image.as_ref() else { return Ok(()) };
        if std::mem::replace(&mut decoder.shown, true) && !std::mem::take(&mut self.empty) { return Ok(()); }
        unsafe {
            // a screen's own values, not a film's, which macOS would show lighter
            CVBufferRemoveAttachment(image.0, kCVImageBufferCGColorSpaceKey);  // the decoder's, which would count for more
            CVBufferSetAttachment(image.0, kCVImageBufferTransferFunctionKey, kCVImageBufferTransferFunction_sRGB, PROPAGATE);
            if self.format.as_ref().is_none_or(|(_, of)| *of != decoder.made) {
                self.format = Some((Own::made(|out| CMVideoFormatDescriptionCreateForImageBuffer(null(), image.0, out), "picture's format")?, decoder.made));
            }
            let timing = Timing { duration: kCMTimeInvalid, shown: kCMTimeInvalid, decoded: kCMTimeInvalid };
            let sample = Own::made(|out| CMSampleBufferCreateReadyWithImageBuffer(null(), image.0, self.format.as_ref().unwrap().0.0, &timing, out), "picture")?;
            let notes = CFArrayGetValueAtIndex(CMSampleBufferGetSampleAttachmentsArray(sample.0, 1), 0);
            CFDictionarySetValue(notes, kCMSampleAttachmentKey_DisplayImmediately, kCFBooleanTrue);
            const FAILED: isize = 2;
            let status: isize = msg_send![&*self.layer.picture, status];
            if status == FAILED { let _: () = msg_send![&*self.layer.picture, flush]; }
            let _: () = msg_send![&*self.layer.picture, enqueueSampleBuffer: sample.0.cast::<AnyObject>()];
        }
        Ok(())
    }
}

// ---------------------------------------------------------------- decoding

const fn four(name: &[u8; 4]) -> u32 { u32::from_be_bytes(*name) }

fn code(codec: Codec) -> u32 { match codec { Codec::H264 => four(b"avc1"), Codec::Hevc => four(b"hvc1"), Codec::Av1 => four(b"av01") } }

/// How each codec is decoded here. AV1 only by the graphics processor: the system has no other decoder for it. A virtual
/// machine's system says it has one where there is none, so a picture is tried.
pub fn decodes() -> Vec<(Codec, &'static str)> {
    let card = |codec| unsafe { VTIsHardwareDecodeSupported(code(codec)) } != 0;
    let av1 = || crate::clips::ALL.iter().find(|(name, _)| *name == Codec::Av1.name())
        .is_some_and(|(_, clip)| Decoder::of(Codec::Av1).decode(crate::clips::pictures(clip)[0]).is_ok_and(|new| new));
    Codec::ALL.iter().filter_map(|codec| match card(*codec) {
        yes if *codec == Codec::Av1 => (yes && av1()).then_some((*codec, "hardware")),
        yes => Some((*codec, if yes { "hardware" } else { "software" })),
    }).collect()
}

/// What the decoder's callback leaves.
#[derive(Default)]
struct Out { image: Option<Own>, status: i32 }

extern "C" fn decoded(context: *mut c_void, _: *mut c_void, status: i32, _: u32, image: Ref, _: Time, _: Time) {
    let out = unsafe { &mut *context.cast::<Out>() };
    out.status = status;
    if status == 0 && !image.is_null() { out.image = Some(Own(unsafe { CFRetain(image) })); }
}

pub struct Decoder {
    codec: Codec,
    /// the stream's parameter sets, its format and the session for it
    sets: Vec<Vec<u8>>,
    format: Option<Own>,
    session: Option<Own>,
    hardware: bool,
    next: Box<Out>,
    picture: Out,
    /// the picture's size, and whether the layer has it
    made: (u32, u32),
    shown: bool,
}

impl Decoder {
    pub fn new(_painter: &Painter, codec: Codec, _card: bool) -> Done<Self> { Ok(Self::of(codec)) }

    fn of(codec: Codec) -> Self {
        Self { codec, sets: vec![], format: None, session: None, hardware: false, next: Box::default(), picture: Out::default(), made: (0, 0), shown: true }
    }

    pub fn hardware(&self) -> bool { self.hardware }

    /// VideoToolbox has the parameter sets apart from the picture, and lengths for start codes.
    pub fn decode(&mut self, data: &[u8]) -> Done<bool> {
        let (sets, body) = if self.codec == Codec::Av1 { av1_parts(data) } else { self.parts(data) };
        if !sets.is_empty() && sets != self.sets { self.open(sets)?; }
        let (Some(format), Some(session)) = (&self.format, &self.session) else { return Ok(false) };
        if body.is_empty() { return Ok(false); }
        unsafe {
            extern "C" { static kCFAllocatorNull: Ref; }
            let block = Own::made(|out| CMBlockBufferCreateWithMemoryBlock(null(), body.as_ptr().cast(), body.len(), kCFAllocatorNull, null(), 0, body.len(), 0, out), "picture's data")?;
            let size = body.len();
            let sample = Own::made(|out| CMSampleBufferCreateReady(null(), block.0, format.0, 1, 0, null(), 1, &size, out), "sample")?;
            *self.next = Out::default();
            // without flags it returns when the picture is there, each in its turn
            let status = VTDecompressionSessionDecodeFrame(session.0, sample.0, 0, null_mut(), null_mut());
            if status != 0 || self.next.status != 0 { return Err(format!("a picture was refused ({status}, {})", self.next.status)); }
        }
        let new = self.next.image.is_some();
        if new { self.picture = std::mem::take(&mut *self.next); self.shown = false; }
        Ok(new)
    }

    fn parts(&self, data: &[u8]) -> (Vec<Vec<u8>>, Vec<u8>) {
        let (mut sets, mut body) = (vec![], Vec::with_capacity(data.len() + 16));
        for unit in units(data) {
            let (set, aside) = match self.codec { Codec::H264 => (matches!(unit[0] & 31, 7 | 8), unit[0] & 31 == 9), _ => (matches!(unit[0] >> 1, 32..=34), unit[0] >> 1 == 35) };
            if set { sets.push(unit.to_vec()); } else if !aside {
                body.extend((unit.len() as u32).to_be_bytes());
                body.extend(unit);
            }
        }
        (sets, body)
    }

    fn open(&mut self, sets: Vec<Vec<u8>>) -> Done {
        let (pointers, sizes): (Vec<*const u8>, Vec<usize>) = sets.iter().map(|set| (set.as_ptr(), set.len())).unzip();
        unsafe {
            let format = Own::made(|out| match self.codec {
                Codec::H264 => CMVideoFormatDescriptionCreateFromH264ParameterSets(null(), sets.len(), pointers.as_ptr(), sizes.as_ptr(), 4, out),
                Codec::Hevc => CMVideoFormatDescriptionCreateFromHEVCParameterSets(null(), sets.len(), pointers.as_ptr(), sizes.as_ptr(), 4, null(), out),
                Codec::Av1 => {
                    let Some((config, (width, height))) = av1_config(&sets[0]) else { return -1 };
                    let name = Own(CFStringCreateWithCString(null(), c"av1C".as_ptr(), 0x0800_0100));
                    let data = Own(CFDataCreate(null(), config.as_ptr(), config.len() as isize));
                    let atoms = Own::dictionary(&[(name.0, data.0)]);
                    let more = Own::dictionary(&[(kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms, atoms.0)]);
                    CMVideoFormatDescriptionCreate(null(), code(Codec::Av1), width, height, more.0, out)
                }
            }, "stream's format")?;
            if !self.session.as_ref().is_some_and(|session| VTDecompressionSessionCanAcceptFormatDescription(session.0, format.0) != 0) {
                self.close();
                let nv12 = four(b"420v");
                const SINT32: isize = 3;
                let kind = Own(CFNumberCreate(null(), SINT32, (&raw const nv12).cast()));
                let empty = Own::dictionary(&[]);
                let pictures = Own::dictionary(&[(kCVPixelBufferPixelFormatTypeKey, kind.0), (kCVPixelBufferIOSurfacePropertiesKey, empty.0)]);
                let callback = Callback { run: decoded, context: (&raw mut *self.next).cast() };
                let session = Own::made(|out| VTDecompressionSessionCreate(null(), format.0, null(), pictures.0, &callback, out), "decoder")?;
                VTSessionSetProperty(session.0, kVTDecompressionPropertyKey_RealTime, kCFBooleanTrue);
                let mut card = null();
                VTSessionCopyProperty(session.0, kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder, null(), &mut card);
                self.hardware = card == kCFBooleanTrue;
                let _released = Own(card);
                self.session = Some(session);
            }
            self.format = Some(format);
            self.made.0 = self.made.0.wrapping_add(1);  // another format: the layer hears of it too
            self.sets = sets;
        }
        Ok(())
    }

    fn close(&mut self) { if let Some(session) = self.session.take() { unsafe { VTDecompressionSessionInvalidate(session.0) } } }
}
impl Drop for Decoder { fn drop(&mut self) { self.close(); } }

// ---------------------------------------------------------------- AV1's parts

/// The sequence header (with its OBU header and size), and the picture without the temporal delimiter.
fn av1_parts(data: &[u8]) -> (Vec<Vec<u8>>, Vec<u8>) {
    const SEQUENCE: u8 = 1;
    const DELIMITER: u8 = 2;
    let (mut sets, mut body, mut at) = (vec![], Vec::with_capacity(data.len()), 0);
    while at < data.len() {
        let (head, kind) = (data[at], data[at] >> 3 & 15);
        let mut next = at + 1 + usize::from(head >> 2 & 1);
        let mut size = 0usize;
        if head & 2 == 0 { size = data.len().saturating_sub(next); } else {
            for i in 0..8 {
                let Some(byte) = data.get(next) else { return (sets, body) };
                next += 1;
                size |= usize::from(byte & 0x7f) << (7 * i);
                if byte & 0x80 == 0 { break; }
            }
        }
        let end = next.saturating_add(size).min(data.len());
        if kind == SEQUENCE { sets.push(data[at..end].to_vec()); }
        if kind != DELIMITER { body.extend(&data[at..end]); }
        at = end.max(at + 1);
    }
    sets.truncate(1);
    (sets, body)
}

/// The av1C box (AV1 in ISO-BMFF, 2.3.3) for a sequence header, and the pictures' size. For the streams graphics cards
/// write: main profile, 8 bits, 4:2:0.
fn av1_config(obu: &[u8]) -> Option<(Vec<u8>, (i32, i32))> {
    struct Bits<'a>(&'a [u8], usize);
    impl Bits<'_> {
        fn take(&mut self, count: usize) -> Option<u32> {
            (0..count).try_fold(0, |value, _| { let bit = self.0.get(self.1 / 8)? >> (7 - self.1 % 8) & 1; self.1 += 1; Some(value << 1 | u32::from(bit)) })
        }
        fn uvlc(&mut self) -> Option<()> { let mut zeros = 0; while self.take(1)? == 0 { zeros += 1; if zeros > 31 { return None; } } self.take(zeros).map(|_| ()) }
    }
    let size = obu.get(1 + usize::from(obu.first()? >> 2 & 1)..)?.iter().position(|byte| byte & 0x80 == 0)? + 1;
    let mut bits = Bits(&obu[1 + usize::from(obu[0] >> 2 & 1) + size..], 0);
    let profile = bits.take(3)?;
    bits.take(1)?;  // still_picture
    let (level, tier);
    if bits.take(1)? == 1 { (level, tier) = (bits.take(5)?, 0); } else {
        let mut model = None;
        if bits.take(1)? == 1 {
            bits.take(32)?; bits.take(32)?;
            if bits.take(1)? == 1 { bits.uvlc()?; }
            if bits.take(1)? == 1 { model = Some(bits.take(5)? as usize + 1); bits.take(32)?; bits.take(10)?; }
        }
        let delay = bits.take(1)? == 1;
        let mut first = None;
        for _ in 0..=bits.take(5)? {
            bits.take(12)?;
            let level = bits.take(5)?;
            let tier = if level > 7 { bits.take(1)? } else { 0 };
            if let Some(length) = model { if bits.take(1)? == 1 { bits.take(length)?; bits.take(length)?; bits.take(1)?; } }
            if delay && bits.take(1)? == 1 { bits.take(4)?; }
            first.get_or_insert((level, tier));
        }
        (level, tier) = first?;
    }
    let (w, h) = (bits.take(4)? as usize + 1, bits.take(4)? as usize + 1);
    let (width, height) = (bits.take(w)? as i32 + 1, bits.take(h)? as i32 + 1);
    const CHROMA_420: u8 = 0b0000_1100;
    let mut config = vec![0x81, (profile << 5 | level) as u8, (tier << 7) as u8 | CHROMA_420, 0];
    config.extend(obu);
    Some((config, (width, height)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_layer_of_the_whole_picture_is_under_the_part_shown() {
        let rect = |x, y, width, height| Rect { x, y, width, height };
        let at = inside(rect(-100.0, 42.0, 1000.0, 500.0), rect(0.0, 42.0, 600.0, 400.0));
        assert_eq!((at.x, at.y, at.width, at.height), (-100.0, -100.0, 1000.0, 500.0), "its top is the part's top, in coordinates that go up");
    }

    #[test]
    fn a_sequence_header_says_the_size() {
        let pictures = crate::clips::pictures(crate::clips::ALL[3].1);
        let (sets, body) = av1_parts(pictures[0]);
        let (config, size) = av1_config(&sets[0]).unwrap();
        assert_eq!((size, config[0], config[2] & 0b0111_1100), ((256, 144), 0x81, 0b0000_1100));
        assert!(body.starts_with(&sets[0]), "the delimiter is left out, the sequence header is not");
        assert!(av1_parts(pictures[1]).0.is_empty());
    }

    /// Every codec this computer decodes, with the colours that were sent.
    #[test]
    fn pictures_keep_their_colours() {
        #[link(name = "CoreVideo", kind = "framework")]
        extern "C" {
            fn CVPixelBufferLockBaseAddress(image: Ref, flags: u64) -> i32;
            fn CVPixelBufferGetBaseAddressOfPlane(image: Ref, plane: usize) -> *const u8;
            fn CVPixelBufferGetBytesPerRowOfPlane(image: Ref, plane: usize) -> usize;
        }
        let here = decodes();
        for (name, clip) in crate::clips::ALL {
            let pictures = crate::clips::pictures(clip);
            let (codec, full) = crate::kind::kind(pictures[0]);
            if full || !here.iter().any(|(c, _)| *c == codec) { println!("{name}: not here"); continue; }
            let mut decoder = Decoder::of(codec);
            for picture in &pictures { assert!(decoder.decode(picture).unwrap(), "{name}: a picture out for each one in"); }
            let image = decoder.picture.image.as_ref().unwrap().0;
            let at = |x: usize| unsafe {
                CVPixelBufferLockBaseAddress(image, 1);
                let plane = |index| CVPixelBufferGetBaseAddressOfPlane(image, index).add(CVPixelBufferGetBytesPerRowOfPlane(image, index) * (72 >> index));
                let (y, u, v) = (f64::from(*plane(0).add(x)) - 16.0, f64::from(*plane(1).add(x)) - 128.0, f64::from(*plane(1).add(x + 1)) - 128.0);
                [1.1644 * y + 2.1124 * u, 1.1644 * y - 0.2132 * u - 0.5329 * v, 1.1644 * y + 1.7927 * v].map(|n| n.round().clamp(0.0, 255.0) as u8)
            };
            crate::clips::check(name, &at(64), &at(192));
            println!("{name}: {}", if decoder.hardware() { "hardware" } else { "software" });
        }
    }
}
