//! Windows: a composition surface *behind* a window's children, so the page (transparent there) is over it. It goes from
//! one window to another in one step. The decoder's pictures stay on the graphics card all the way.
use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};

use windows::core::{Interface, GUID};
use windows::Win32::Foundation::{HMODULE, HWND, RECT};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE, D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP};
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::DirectComposition::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;

use crate::ffmpeg::{self, Scaler};
use crate::kind::Codec;
use crate::Place;

/// A top-level window's handle.
pub type Window = isize;

type Done<T = ()> = Result<T, String>;
trait Said<T> { fn said(self) -> Done<T>; }
impl<T> Said<T> for windows::core::Result<T> { fn said(self) -> Done<T> { self.map_err(|e| e.to_string()) } }

// ---------------------------------------------------------------- the windows

/// The pictures' places in the windows; a window has one.
struct Stage { device: IDCompositionDevice, targets: HashMap<Window, (IDCompositionTarget, Option<usize>)> }
unsafe impl Send for Stage {}

fn stage() -> Done<MutexGuard<'static, Stage>> {
    static STAGE: OnceLock<Done<Mutex<Stage>>> = OnceLock::new();
    STAGE.get_or_init(|| Ok(Mutex::new(Stage { device: unsafe { DCompositionCreateDevice(None::<&IDXGIDevice>) }.said()?, targets: HashMap::new() })))
        .as_ref().map_err(Clone::clone).map(|stage| stage.lock().unwrap_or_else(|e| e.into_inner()))
}

/// A window is closed: its handle may come back as another one's.
pub fn forget(window: Window) { if let Ok(mut stage) = stage() { stage.targets.remove(&window); } }

pub struct Layer { visual: IDCompositionVisual, at: Mutex<(Option<Window>, [f32; 2])> }
unsafe impl Send for Layer {}
unsafe impl Sync for Layer {}

impl Layer {
    pub fn new() -> Done<Self> { Ok(Self { visual: unsafe { stage()?.device.CreateVisual() }.said()?, at: Mutex::default() }) }
    fn key(&self) -> usize { self.visual.as_raw() as usize }

    /// Into ``window`` at once. Within the same window the place changes with the next picture drawn (`settle`), which
    /// has the new size.
    pub fn put(&self, window: Window, place: &Place) {
        let put = || unsafe {
            let (mut stage, mut at) = (stage()?, self.at.lock().unwrap_or_else(|e| e.into_inner()));
            if !stage.targets.contains_key(&window) {
                let target = stage.device.CreateTargetForHwnd(HWND(window as _), false).said()?;
                stage.targets.insert(window, (target, None));
            }
            if at.0 != Some(window) {
                self.take_off(&mut stage, at.0.replace(window))?;
                self.offset(&mut at.1, place)?;
            }
            let (target, root) = stage.targets.get_mut(&window).unwrap();
            if *root == Some(self.key()) { return Ok(()); }
            target.SetRoot(&self.visual).said()?;
            *root = Some(self.key());
            stage.device.Commit().said()
        };
        if let Err::<(), String>(error) = put() { eprintln!("remote picture: {error}"); }
    }

    pub fn hide(&self) {
        let (Ok(mut stage), mut at) = (stage(), self.at.lock().unwrap_or_else(|e| e.into_inner())) else { return };
        if self.take_off(&mut stage, at.0.take()).is_ok() { let _ = unsafe { stage.device.Commit() }; }
    }

    fn take_off(&self, stage: &mut Stage, window: Option<Window>) -> Done {
        if let Some((target, root)) = window.and_then(|window| stage.targets.get_mut(&window)).filter(|(_, root)| *root == Some(self.key())) {
            unsafe { target.SetRoot(None) }.said()?;
            *root = None;
        }
        Ok(())
    }

    fn offset(&self, now: &mut [f32; 2], place: &Place) -> Done<bool> {
        let wanted = [place.shown.x.round() as f32, place.shown.y.round() as f32];
        if *now == wanted { return Ok(false); }
        unsafe { self.visual.SetOffsetX2(wanted[0]).said()?; self.visual.SetOffsetY2(wanted[1]).said()?; }
        *now = wanted;
        Ok(true)
    }

    fn settle(&self, place: &Place) -> Done {
        let (stage, mut at) = (stage()?, self.at.lock().unwrap_or_else(|e| e.into_inner()));
        if self.offset(&mut at.1, place)? { unsafe { stage.device.Commit() }.said()?; }
        Ok(())
    }
}

// ---------------------------------------------------------------- the graphics card

fn create(driver: D3D_DRIVER_TYPE) -> Option<ID3D11Device> {
    let mut device = None;
    unsafe { D3D11CreateDevice(None, driver, HMODULE::default(), D3D11_CREATE_DEVICE_BGRA_SUPPORT, None, D3D11_SDK_VERSION, Some(&mut device), None, None) }.ok()?;
    device
}

fn profile(codec: Codec) -> GUID {
    match codec { Codec::H264 => D3D11_DECODER_PROFILE_H264_VLD_NOFGT, Codec::Hevc => D3D11_DECODER_PROFILE_HEVC_VLD_MAIN, Codec::Av1 => D3D11_DECODER_PROFILE_AV1_VLD_PROFILE0 }
}

fn card_decodes(device: &ID3D11Device, codec: Codec) -> bool {
    let about = D3D11_VIDEO_DECODER_DESC { Guid: profile(codec), SampleWidth: 1920, SampleHeight: 1088, OutputFormat: DXGI_FORMAT_NV12 };
    device.cast::<ID3D11VideoDevice>().is_ok_and(|video| unsafe {
        video.CheckVideoDecoderFormat(&about.Guid, DXGI_FORMAT_NV12).is_ok_and(|yes| yes.as_bool()) && video.GetVideoDecoderConfigCount(&about).is_ok_and(|n| n > 0)
    })
}

/// How each codec is decoded here: "hardware" or "software".
pub fn decodes() -> Vec<(Codec, &'static str)> {
    let device = create(D3D_DRIVER_TYPE_HARDWARE);
    Codec::ALL.iter().map(|codec| (*codec, if device.as_ref().is_some_and(|device| card_decodes(device, *codec)) { "hardware" } else { "software" })).collect()
}

pub struct Decoder(ffmpeg::Decoder);
impl Decoder {
    pub fn new(painter: &Painter, codec: Codec, card: bool) -> Done<Self> {
        ffmpeg::Decoder::new(codec, painter.card.as_ref().filter(|_| card && card_decodes(&painter.device, codec))).map(Self)
    }
    pub fn decode(&mut self, data: &[u8]) -> Done<bool> { self.0.decode(data) }
    pub fn hardware(&self) -> bool { self.0.hardware() }
}

// ---------------------------------------------------------------- drawing

pub struct Painter { layer: Arc<Layer>, card: Option<ffmpeg::Device>, device: ID3D11Device, context: ID3D11DeviceContext, chain: Option<(IDXGISwapChain1, (u32, u32))>, video: Option<Video>, scaler: Scaler }

/// The card's own conversion from a part of a decoded picture to the place's size.
struct Video { device: ID3D11VideoDevice, context: ID3D11VideoContext1, like: ((u32, u32), (u32, u32), RECT), list: ID3D11VideoProcessorEnumerator, processor: ID3D11VideoProcessor }

/// The part shown in the picture's own pixels; on even ones, as its colours are.
fn part(place: &Place, (width, height): (u32, u32)) -> RECT {
    let [left, top, right, bottom] = place.part();
    let even = |fraction: f64, length: u32| (fraction * f64::from(length) / 2.0).round() as i32 * 2;
    let (left, top) = (even(left, width).min(width as i32 - 2).max(0), even(top, height).min(height as i32 - 2).max(0));
    RECT { left, top, right: even(right, width).clamp(left + 2, width as i32), bottom: even(bottom, height).clamp(top + 2, height as i32) }
}

impl Painter {
    pub fn new(layer: &Arc<Layer>) -> Done<Self> {
        let card = ffmpeg::Device::new(ffmpeg::api()?, c"d3d11va");
        let device = match &card {
            Some(card) => unsafe { ID3D11Device::from_raw_borrowed(&card.first()).cloned() },
            None => create(D3D_DRIVER_TYPE_HARDWARE).or_else(|| create(D3D_DRIVER_TYPE_WARP)),
        }.ok_or("no Direct3D here")?;
        let context = unsafe { device.GetImmediateContext() }.said()?;
        Ok(Self { layer: layer.clone(), card, device, context, chain: None, video: None, scaler: Scaler::default() })
    }

    /// Draw there from now on; the other layer keeps the last picture.
    pub fn onto(&mut self, layer: &Arc<Layer>) { (self.layer, self.chain) = (layer.clone(), None); }

    /// Three buffers and DXGI_PRESENT_RESTART: a picture takes the place of those still waiting for the screen. With
    /// any other way they queue up when the host sends as many as the screen shows, and stay behind for good.
    fn chain(&mut self, size: (u32, u32)) -> Done<IDXGISwapChain1> {
        unsafe {
            if let Some((chain, now)) = &mut self.chain {
                if *now != size {
                    self.video = None;
                    chain.ResizeBuffers(0, size.0, size.1, DXGI_FORMAT_UNKNOWN, DXGI_SWAP_CHAIN_FLAG(0)).said()?;
                    *now = size;
                }
                return Ok(chain.clone());
            }
            let factory: IDXGIFactory2 = self.device.cast::<IDXGIDevice>().and_then(|d| d.GetAdapter()).and_then(|a| a.GetParent()).said()?;
            let about = DXGI_SWAP_CHAIN_DESC1 { Width: size.0, Height: size.1, Format: DXGI_FORMAT_B8G8R8A8_UNORM, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                BufferUsage: DXGI_USAGE_RENDER_TARGET_OUTPUT, BufferCount: 3, SwapEffect: DXGI_SWAP_EFFECT_FLIP_DISCARD, AlphaMode: DXGI_ALPHA_MODE_IGNORE, ..Default::default() };
            let chain = factory.CreateSwapChainForComposition(&self.device, &about, None).said()?;
            self.chain = Some((chain.clone(), size));
            Ok(chain)
        }
    }

    pub fn draw(&mut self, decoder: &mut Decoder, place: &Place) -> Done {
        let (size, frame, new) = (place.size(), decoder.0.frame().size(), self.chain.is_none());
        let source = part(place, frame);
        let chain = self.chain(size)?;
        unsafe {
            let back: ID3D11Texture2D = chain.GetBuffer(0).said()?;
            if decoder.0.on_card() {
                let texture = decoder.0.frame().plane(0);
                let texture = ID3D11Texture2D::from_raw_borrowed(&texture).ok_or("no texture")?;
                self.convert(texture, decoder.0.frame().plane(1) as usize as u32, frame, source, &back, size).said()?;
            } else {
                self.scaler.scale(&decoder.0, [source.left, source.top, source.right, source.bottom], size)?;
                self.context.UpdateSubresource(&back, 0, None, self.scaler.data.as_ptr().cast(), size.0 * 4, 0);
            }
            chain.Present(0, DXGI_PRESENT_RESTART).ok().said()?;
            if new {  // the old one, of a card that was reset, showed its last picture until now
                let stage = stage()?;
                self.layer.visual.SetContent(&chain).said()?;
                stage.device.Commit().said()?;
            }
        }
        self.layer.settle(place)
    }

    unsafe fn convert(&mut self, texture: &ID3D11Texture2D, slice: u32, frame: (u32, u32), source: RECT, back: &ID3D11Texture2D, size: (u32, u32)) -> windows::core::Result<()> {
        if self.video.as_ref().is_none_or(|v| v.like != (frame, size, source)) {
            let (device, context): (ID3D11VideoDevice, ID3D11VideoContext1) = (self.device.cast()?, self.context.cast()?);
            let rate = DXGI_RATIONAL { Numerator: 60, Denominator: 1 };
            let list = device.CreateVideoProcessorEnumerator(&D3D11_VIDEO_PROCESSOR_CONTENT_DESC { InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
                InputFrameRate: rate, InputWidth: frame.0, InputHeight: frame.1, OutputFrameRate: rate, OutputWidth: size.0, OutputHeight: size.1,
                Usage: D3D11_VIDEO_USAGE_OPTIMAL_SPEED })?;
            let processor = device.CreateVideoProcessor(&list, 0)?;
            context.VideoProcessorSetStreamColorSpace1(&processor, 0, DXGI_COLOR_SPACE_YCBCR_STUDIO_G22_LEFT_P709);
            context.VideoProcessorSetOutputColorSpace1(&processor, DXGI_COLOR_SPACE_RGB_FULL_G22_NONE_P709);
            context.VideoProcessorSetStreamAutoProcessingMode(&processor, 0, false);
            context.VideoProcessorSetStreamSourceRect(&processor, 0, true, Some(&source));
            self.video = Some(Video { device, context, like: (frame, size, source), list, processor });
        }
        let v = self.video.as_ref().unwrap();
        let (mut from, mut to) = (None, None);
        v.device.CreateVideoProcessorInputView(texture, &v.list, &D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC { FourCC: 0, ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 { Texture2D: D3D11_TEX2D_VPIV { MipSlice: 0, ArraySlice: slice } } }, Some(&mut from))?;
        v.device.CreateVideoProcessorOutputView(back, &v.list, &D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC { ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 { Texture2D: D3D11_TEX2D_VPOV { MipSlice: 0 } } }, Some(&mut to))?;
        let mut stream = D3D11_VIDEO_PROCESSOR_STREAM { Enable: true.into(), pInputSurface: std::mem::ManuallyDrop::new(from), ..Default::default() };
        let done = v.context.VideoProcessorBlt(&v.processor, to.as_ref().unwrap(), 0, std::slice::from_ref(&stream));
        std::mem::ManuallyDrop::drop(&mut stream.pInputSurface);
        done
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Rect;

    #[test]
    fn the_part_shown_is_on_even_pixels_inside_the_picture() {
        let place = |whole, shown| Place::new(whole, shown).unwrap();
        let rect = |x, y, width, height| Rect { x, y, width, height };
        let all = place(rect(0.0, 0.0, 960.0, 540.0), rect(0.0, 0.0, 960.0, 540.0));
        assert_eq!(part(&all, (1920, 1080)), RECT { left: 0, top: 0, right: 1920, bottom: 1080 });
        assert_eq!(part(&all, (1921, 1081)), RECT { left: 0, top: 0, right: 1921, bottom: 1081 });
        let some = place(rect(-101.0, 0.0, 1920.0, 1080.0), rect(0.0, 0.0, 500.0, 300.0));
        assert_eq!(part(&some, (1920, 1080)), RECT { left: 102, top: 0, right: 602, bottom: 300 });
        let last = place(rect(-1919.0, 0.0, 1920.0, 1080.0), rect(0.0, 0.0, 500.0, 300.0));
        let last = part(&last, (1920, 1080));
        assert!(last.right <= 1920 && last.right - last.left >= 2);
    }

    /// With FFmpeg's libraries (ANX_FFMPEG: PyAV's av.libs): every codec decodes, on the card where it can, and the
    /// colours are the ones sent.
    #[test]
    fn pictures_keep_their_colours_on_the_card_and_without_it() {
        let Some(folder) = std::env::var_os("ANX_FFMPEG") else { return };
        ffmpeg::set_folder(folder.as_ref());
        let layer = Arc::new(Layer::new().unwrap());
        for (name, clip) in crate::clips::ALL {
            for card in [false, true] {
                let mut painter = Painter::new(&layer).unwrap();
                let pictures = crate::clips::pictures(clip);
                let (codec, full) = crate::kind::kind(pictures[0]);
                assert_eq!((name, full), (if full { "h264-full" } else { codec.name() }, name == "h264-full"));
                let mut decoder = Decoder::new(&painter, codec, card && !full).unwrap();
                for picture in &pictures { assert!(decoder.decode(picture).unwrap(), "{name}: a picture out for each one in"); }
                assert_eq!(decoder.hardware(), card && !full && painter.card.is_some() && card_decodes(&painter.device, codec));
                let (size, whole) = ((64, 36), RECT { left: 0, top: 0, right: 256, bottom: 144 });
                let data = if decoder.hardware() { read_back(&mut painter, &decoder, whole, size) } else {
                    painter.scaler.scale(&decoder.0, [whole.left, whole.top, whole.right, whole.bottom], size).unwrap();
                    painter.scaler.data.clone()
                };
                let at = |x: usize| &data[(18 * 64 + x) * 4..][..3];
                crate::clips::check(&format!("{name} {card}"), at(16), at(48));
                println!("{name}: {}", if decoder.hardware() { "hardware" } else { "software" });
            }
        }
    }

    fn read_back(painter: &mut Painter, decoder: &Decoder, source: RECT, size: (u32, u32)) -> Vec<u8> {
        unsafe {
            let about = |usage, bind: u32, cpu: u32| D3D11_TEXTURE2D_DESC { Width: size.0, Height: size.1, MipLevels: 1, ArraySize: 1, Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 }, Usage: usage, BindFlags: bind, CPUAccessFlags: cpu, MiscFlags: 0 };
            let (mut target, mut copy) = (None, None);
            painter.device.CreateTexture2D(&about(D3D11_USAGE_DEFAULT, D3D11_BIND_RENDER_TARGET.0 as u32, 0), None, Some(&mut target)).unwrap();
            painter.device.CreateTexture2D(&about(D3D11_USAGE_STAGING, 0, D3D11_CPU_ACCESS_READ.0 as u32), None, Some(&mut copy)).unwrap();
            let (target, copy) = (target.unwrap(), copy.unwrap());
            let (texture, slice) = (decoder.0.frame().plane(0), decoder.0.frame().plane(1) as usize as u32);
            painter.convert(ID3D11Texture2D::from_raw_borrowed(&texture).unwrap(), slice, decoder.0.frame().size(), source, &target, size).unwrap();
            painter.context.CopyResource(&copy, &target);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            painter.context.Map(&copy, 0, D3D11_MAP_READ, 0, Some(&mut mapped)).unwrap();
            let rows = (0..size.1).flat_map(|y| std::slice::from_raw_parts(mapped.pData.cast::<u8>().add((y * mapped.RowPitch) as usize), size.0 as usize * 4).to_vec()).collect();
            painter.context.Unmap(&copy, 0);
            rows
        }
    }
}
