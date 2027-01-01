//! Linux: a window draws its picture itself, in a GL area under its page (packaging/ubuntu/remote_windows.py), when it
//! is told that there is another one. What it draws is taken from here.
use std::collections::HashMap;
use std::ffi::{c_char, c_int, c_uint, c_void, CStr, CString};
use std::path::Path;
use std::sync::{Arc, LazyLock, Mutex, MutexGuard, OnceLock};

use crate::ffmpeg::{self, Frame, Library};
use crate::kind::Codec;
use crate::Place;

/// The launcher's number for a window.
pub type Window = u64;
type Done<T = ()> = Result<T, String>;

fn locked<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> { lock.lock().unwrap_or_else(|e| e.into_inner()) }

// ---------------------------------------------------------------- the windows

/// Called from any thread: a window has something else to draw.
pub static WAKE: OnceLock<extern "C" fn(Window)> = OnceLock::new();
fn wake(window: Window) { if let Some(wake) = WAKE.get() { wake(window); } }

#[derive(Clone, Default)]
struct Shown { window: Option<Window>, place: Option<Place>, frame: Option<Arc<Frame>> }

/// What is in the windows; a window has one picture.
static STAGE: LazyLock<Mutex<HashMap<Window, Arc<Mutex<Shown>>>>> = LazyLock::new(Mutex::default);

/// A window is closed.
pub fn forget(window: Window) { locked(&STAGE).remove(&window); }

pub struct Layer(Arc<Mutex<Shown>>);

impl Layer {
    pub fn new() -> Done<Self> { Ok(Self(Arc::default())) }

    pub fn put(&self, window: Window, place: &Place) {
        let before = { let mut shown = locked(&self.0); shown.place = Some(*place); shown.window.replace(window) };
        if before != Some(window) { self.take_off(before); }
        locked(&STAGE).insert(window, self.0.clone());
        wake(window);
    }

    pub fn hide(&self) {
        let before = locked(&self.0).window.take();
        self.take_off(before);
    }

    fn take_off(&self, window: Option<Window>) {
        let Some(window) = window else { return };
        {
            let mut stage = locked(&STAGE);
            if !stage.get(&window).is_some_and(|shown| Arc::ptr_eq(shown, &self.0)) { return; }
            stage.remove(&window);
        }
        wake(window);
    }
}

// ---------------------------------------------------------------- decoding

/// The program's FFmpeg knows NVIDIA's cards; on others the processor decodes.
fn card() -> Option<ffmpeg::Device> {
    if !Path::new("/dev/nvidiactl").exists() { return None; }
    ffmpeg::Device::new(ffmpeg::api().ok()?, c"cuda")
}

/// The codecs the card really decodes: it is given one picture of each.
fn on_card() -> &'static [Codec] {
    static KNOWN: OnceLock<Vec<Codec>> = OnceLock::new();
    KNOWN.get_or_init(|| {
        let Some(card) = card() else { return vec![] };
        let works = |codec: &Codec| ffmpeg::Decoder::new(*codec, Some(&card)).is_ok_and(|mut decoder| {
            let (_, clip) = crate::clips::ALL.iter().find(|(name, _)| *name == codec.name()).unwrap();
            decoder.decode(crate::clips::pictures(clip)[0]).is_ok_and(|new| new) && decoder.on_card()
        });
        Codec::ALL.into_iter().filter(works).collect()
    })
}

/// How each codec is decoded here: "hardware" or "software".
pub fn decodes() -> Vec<(Codec, &'static str)> {
    Codec::ALL.iter().map(|codec| (*codec, if on_card().contains(codec) { "hardware" } else { "software" })).collect()
}

pub struct Decoder(ffmpeg::Decoder);
impl Decoder {
    pub fn new(painter: &Painter, codec: Codec, card: bool) -> Done<Self> {
        ffmpeg::Decoder::new(codec, painter.card.as_ref().filter(|_| card && on_card().contains(&codec))).map(Self)
    }
    pub fn decode(&mut self, data: &[u8]) -> Done<bool> { self.0.decode(data) }
    pub fn hardware(&self) -> bool { self.0.hardware() }
}

/// Hands the decoded pictures to the window.
pub struct Painter { layer: Arc<Layer>, card: Option<ffmpeg::Device>, frame: Option<Arc<Frame>> }
impl Painter {
    pub fn new(layer: &Arc<Layer>) -> Done<Self> {
        ffmpeg::api()?;
        Ok(Self { layer: layer.clone(), card: if on_card().is_empty() { None } else { card() }, frame: None })
    }
    pub fn onto(&mut self, layer: &Arc<Layer>) { self.layer = layer.clone(); }

    pub fn draw(&mut self, decoder: &mut Decoder, _: &Place) -> Done {
        if let Some(frame) = decoder.0.take()? { self.frame = Some(Arc::new(frame)); }
        let window = { let mut shown = locked(&self.layer.0); shown.frame = self.frame.clone(); shown.window };
        if let Some(window) = window { wake(window); }
        Ok(())
    }
}

// ---------------------------------------------------------------- drawing, in the window's own GL context

macro_rules! gl { ($($name:ident: fn($($t:ty),*) $(-> $r:ty)?;)*) => {
    #[allow(non_snake_case)]
    struct Gl { $($name: unsafe extern "C" fn($($t),*) $(-> $r)?,)* }
    impl Gl {
        /// GTK's own way to OpenGL (libepoxy), whichever kind the context is: its names are variables with the functions.
        unsafe fn load(library: &Library) -> Done<Self> { Ok(Self { $($name: {
            let name = CString::new(concat!("epoxy_gl", stringify!($name))).unwrap();
            let at = library.get(&name).ok_or(concat!("no gl", stringify!($name)))?;
            std::mem::transmute::<*const (), unsafe extern "C" fn($($t),*) $(-> $r)?>(*at.cast::<*const ()>())
        },)* }) }
    }
} }
gl! {
    GetString: fn(c_uint) -> *const c_char;
    Viewport: fn(c_int, c_int, c_int, c_int);
    ClearColor: fn(f32, f32, f32, f32);
    Clear: fn(c_uint);
    CreateShader: fn(c_uint) -> c_uint;
    ShaderSource: fn(c_uint, c_int, *const *const c_char, *const c_int);
    CompileShader: fn(c_uint);
    DeleteShader: fn(c_uint);
    CreateProgram: fn() -> c_uint;
    AttachShader: fn(c_uint, c_uint);
    LinkProgram: fn(c_uint);
    GetProgramiv: fn(c_uint, c_uint, *mut c_int);
    DeleteProgram: fn(c_uint);
    UseProgram: fn(c_uint);
    GetUniformLocation: fn(c_uint, *const c_char) -> c_int;
    Uniform1i: fn(c_int, c_int);
    Uniform1f: fn(c_int, f32);
    Uniform4f: fn(c_int, f32, f32, f32, f32);
    GenVertexArrays: fn(c_int, *mut c_uint);
    BindVertexArray: fn(c_uint);
    DeleteVertexArrays: fn(c_int, *const c_uint);
    GenTextures: fn(c_int, *mut c_uint);
    DeleteTextures: fn(c_int, *const c_uint);
    ActiveTexture: fn(c_uint);
    BindTexture: fn(c_uint, c_uint);
    TexParameteri: fn(c_uint, c_uint, c_int);
    PixelStorei: fn(c_uint, c_int);
    TexImage2D: fn(c_uint, c_int, c_int, c_int, c_int, c_int, c_uint, c_uint, *const c_void);
    TexSubImage2D: fn(c_uint, c_int, c_int, c_int, c_int, c_int, c_uint, c_uint, *const c_void);
    DrawArrays: fn(c_uint, c_int, c_int);
}

fn gl() -> Done<&'static Gl> {
    static GL: OnceLock<Done<Gl>> = OnceLock::new();
    GL.get_or_init(|| unsafe { Gl::load(&Library::open(Path::new("libepoxy.so.0"))?) }).as_ref().map_err(Clone::clone)
}

/// A rectangle with the part of the picture that is shown, its top at the top.
const CORNERS: &str = "uniform vec4 part; out vec2 at;
void main() {
  vec2 corner = vec2(gl_VertexID & 1, gl_VertexID >> 1);
  at = mix(part.xy, part.zw, vec2(corner.x, 1.0 - corner.y));
  gl_Position = vec4(corner * 2.0 - 1.0, 0.0, 1.0);
}";
/// BT.709 in its limited range. Halved colours belong to the left one of their two pixels.
const COLOURS: &str = "uniform sampler2D light, blue, red; uniform int pairs; uniform float beside; in vec2 at; out vec4 colour;
void main() {
  vec2 c = vec2(at.x + beside, at.y);
  vec2 chroma = pairs == 1 ? texture(blue, c).rg : vec2(texture(blue, c).r, texture(red, c).r);
  float y = (texture(light, at).r - 16.0 / 255.0) * 255.0 / 219.0;
  float u = (chroma.x - 128.0 / 255.0) * 255.0 / 224.0, v = (chroma.y - 128.0 / 255.0) * 255.0 / 224.0;
  colour = vec4(y + 1.5748 * v, y - 0.1873 * u - 0.4681 * v, y + 1.8556 * u, 1.0);
}";

/// The size in memory of one plane, and how many bytes its pixels have.
#[derive(Clone, Copy, PartialEq)]
struct Plane { width: c_int, height: c_int, bytes: c_int }

fn planes(frame: &Frame) -> Done<Vec<Plane>> {
    let (width, height) = (frame.size().0 as c_int, frame.size().1 as c_int);
    let (half, all) = (Plane { width: (width + 1) / 2, height: (height + 1) / 2, bytes: 1 }, Plane { width, height, bytes: 1 });
    Ok(match frame.format_name() {
        "nv12" => vec![all, Plane { bytes: 2, ..half }],
        "yuv420p" => vec![all, half, half],
        "yuv444p" => vec![all, all, all],
        other => return Err(format!("no pictures in {other}")),
    })
}

/// One window's objects in its context.
struct Canvas { gl: &'static Gl, program: c_uint, corners: c_uint, textures: [c_uint; 3], planes: Vec<Plane>, holds: Option<Arc<Frame>> }

static CANVASES: LazyLock<Mutex<HashMap<Window, Canvas>>> = LazyLock::new(Mutex::default);

const TEXTURE_2D: c_uint = 0x0de1;
const TEXTURE0: c_uint = 0x84c0;

impl Canvas {
    unsafe fn new() -> Done<Self> {
        let gl = gl()?;
        let version = (gl.GetString)(0x1f02);
        if version.is_null() { return Err("no OpenGL here".into()); }
        let version = CStr::from_ptr(version).to_string_lossy();
        let head = if version.starts_with("OpenGL ES") { "#version 300 es\nprecision highp float; precision highp int;\n" } else { "#version 130\n" };
        let program = (gl.CreateProgram)();
        for (kind, source) in [(0x8b31, CORNERS), (0x8b30, COLOURS)] {
            let (shader, text) = ((gl.CreateShader)(kind), CString::new(format!("{head}{source}")).unwrap());
            (gl.ShaderSource)(shader, 1, &text.as_ptr(), std::ptr::null());
            (gl.CompileShader)(shader);
            (gl.AttachShader)(program, shader);
            (gl.DeleteShader)(shader);
        }
        (gl.LinkProgram)(program);
        let mut linked = 0;
        (gl.GetProgramiv)(program, 0x8b82, &mut linked);
        if linked == 0 { (gl.DeleteProgram)(program); return Err(format!("{version} does not take the colours' program")); }
        let (mut corners, mut textures) = (0, [0; 3]);
        (gl.GenVertexArrays)(1, &mut corners);
        (gl.GenTextures)(3, textures.as_mut_ptr());
        (gl.UseProgram)(program);
        for (index, name) in [c"light", c"blue", c"red"].iter().enumerate() {
            (gl.ActiveTexture)(TEXTURE0 + index as c_uint);
            (gl.BindTexture)(TEXTURE_2D, textures[index]);
            for (what, value) in [(0x2801, 0x2601), (0x2800, 0x2601), (0x2802, 0x812f), (0x2803, 0x812f)] { (gl.TexParameteri)(TEXTURE_2D, what, value); }  // linear, to the edge
            (gl.Uniform1i)((gl.GetUniformLocation)(program, name.as_ptr()), index as c_int);
        }
        (gl.PixelStorei)(0x0cf5, 1);  // rows at any byte
        Ok(Self { gl, program, corners, textures, planes: vec![], holds: None })
    }

    /// The picture into the card's memory, if it is not there yet.
    unsafe fn load(&mut self, frame: &Arc<Frame>) -> Done {
        if self.holds.as_ref().is_some_and(|held| Arc::ptr_eq(held, frame)) { return Ok(()); }
        let (gl, planes) = (self.gl, planes(frame)?);
        for (index, plane) in planes.iter().enumerate() {
            let (format, inside) = if plane.bytes == 2 { (0x8227, 0x822b) } else { (0x1903, 0x8229) };  // RG, RG8 | RED, R8
            (gl.ActiveTexture)(TEXTURE0 + index as c_uint);
            (gl.BindTexture)(TEXTURE_2D, self.textures[index]);
            (gl.PixelStorei)(0x0cf2, frame.pitch(index) / plane.bytes);
            let data = frame.plane(index).cast_const();
            if self.planes.get(index) == Some(plane) { (gl.TexSubImage2D)(TEXTURE_2D, 0, 0, 0, plane.width, plane.height, format, 0x1401, data); }
            else { (gl.TexImage2D)(TEXTURE_2D, 0, inside, plane.width, plane.height, 0, format, 0x1401, data); }
        }
        self.planes = planes;
        self.holds = Some(frame.clone());
        Ok(())
    }

    unsafe fn draw(&mut self, place: &Place, height: c_int) {
        let (gl, part, (w, h)) = (self.gl, place.part().map(|n| n as f32), place.size());
        let place_of = |name: &CStr| (gl.GetUniformLocation)(self.program, name.as_ptr());
        let (light, colours) = (self.planes[0], self.planes[1]);
        (gl.Viewport)(place.shown.x.round() as c_int, height - place.shown.y.round() as c_int - h as c_int, w as c_int, h as c_int);
        (gl.UseProgram)(self.program);
        (gl.Uniform4f)(place_of(c"part"), part[0], part[1], part[2], part[3]);
        (gl.Uniform1i)(place_of(c"pairs"), c_int::from(colours.bytes == 2));
        (gl.Uniform1f)(place_of(c"beside"), if colours.width < light.width { 0.5 / light.width as f32 } else { 0.0 });
        for (index, texture) in self.textures.iter().enumerate() {
            (gl.ActiveTexture)(TEXTURE0 + index as c_uint);
            (gl.BindTexture)(TEXTURE_2D, *texture);
        }
        (gl.BindVertexArray)(self.corners);
        (gl.DrawArrays)(5, 0, 4);
        (gl.BindVertexArray)(0);
    }
}

/// Draw ``window``, ``width`` x ``height`` pixels, in its current context: black, and its picture where that goes.
pub fn draw(window: Window, width: i32, height: i32) -> Done {
    let shown = locked(&STAGE).get(&window).map(|shown| locked(shown).clone());
    let mut canvases = locked(&CANVASES);
    unsafe {
        if let std::collections::hash_map::Entry::Vacant(free) = canvases.entry(window) { free.insert(Canvas::new()?); }
        let canvas = canvases.get_mut(&window).unwrap();
        (canvas.gl.Viewport)(0, 0, width, height);
        (canvas.gl.ClearColor)(0.0, 0.0, 0.0, 1.0);
        (canvas.gl.Clear)(0x4000);
        if let Some(Shown { frame: Some(frame), place: Some(place), .. }) = shown {
            canvas.load(&frame)?;
            canvas.draw(&place, height);
        }
    }
    Ok(())
}

/// The window's context, which is current, ends.
pub fn undraw(window: Window) {
    if let Some(Canvas { gl, program, corners, textures, .. }) = locked(&CANVASES).remove(&window) {
        unsafe { (gl.DeleteTextures)(3, textures.as_ptr()); (gl.DeleteVertexArrays)(1, &corners); (gl.DeleteProgram)(program); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// With FFmpeg's libraries (ANX_FFMPEG: PyAV's av.libs): every codec decodes, on the card where it can, and the
    /// colours are the ones sent.
    #[test]
    fn pictures_keep_their_colours_on_the_card_and_without_it() {
        let Some(folder) = std::env::var_os("ANX_FFMPEG") else { return };
        ffmpeg::set_folder(folder.as_ref());
        let layer = Arc::new(Layer::new().unwrap());
        for (name, clip) in crate::clips::ALL {
            for card in [false, true] {
                let painter = Painter::new(&layer).unwrap();
                let pictures = crate::clips::pictures(clip);
                let (codec, full) = crate::kind::kind(pictures[0]);
                let mut decoder = Decoder::new(&painter, codec, card && !full).unwrap();
                for picture in &pictures { assert!(decoder.decode(picture).unwrap(), "{name}: a picture out for each one in"); }
                assert_eq!(decoder.hardware(), card && !full && on_card().contains(&codec));
                println!("{name}: {}", if decoder.hardware() { "hardware" } else { "software" });
                let frame = decoder.0.take().unwrap().unwrap();
                assert!(decoder.0.take().unwrap().is_none() && frame.size() == (256, 144));
                let at = |x: usize| colour(&frame, x, 72);
                crate::clips::check(&format!("{name} {card}"), &at(64), &at(192));
            }
        }
    }

    /// As COLOURS does it; BGR.
    fn colour(frame: &Frame, x: usize, y: usize) -> [u8; 3] {
        let planes = planes(frame).unwrap();
        let byte = |index: usize, which: usize| unsafe {
            let (x, y) = if planes[index].width < planes[0].width { (x / 2, y / 2) } else { (x, y) };
            f64::from(*frame.plane(index).cast::<u8>().add(y * frame.pitch(index) as usize + x * planes[index].bytes as usize + which))
        };
        let (light, blue, red) = (byte(0, 0), byte(1, 0), if planes.len() == 2 { byte(1, 1) } else { byte(2, 0) });
        let (y, u, v) = ((light - 16.0) * 255.0 / 219.0, (blue - 128.0) * 255.0 / 224.0, (red - 128.0) * 255.0 / 224.0);
        [y + 1.8556 * u, y - 0.1873 * u - 0.4681 * v, y + 1.5748 * v].map(|n| n.round().clamp(0.0, 255.0) as u8)
    }

    #[test]
    fn a_window_has_the_last_picture_put_into_it() {
        let place = |x| Place::new(crate::Rect { x, y: 0.0, width: 100.0, height: 50.0 }, crate::Rect { x: 0.0, y: 0.0, width: 800.0, height: 600.0 }).unwrap();
        let (one, other) = (Layer::new().unwrap(), Layer::new().unwrap());
        let has = |window: Window, layer: &Layer| locked(&STAGE).get(&window).is_some_and(|shown| Arc::ptr_eq(shown, &layer.0));
        one.put(901, &place(1.0));
        other.put(902, &place(2.0));
        one.put(902, &place(3.0));
        assert!(!has(901, &one) && has(902, &one));
        other.hide();  // it was covered: the one over it stays
        assert!(has(902, &one));
        one.hide();
        assert!(!has(902, &one));
    }
}
