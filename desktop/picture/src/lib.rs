//! The remote desktop's picture in the app (docs/design.md §22.14). The page (agent_nexus/static/local/desktop.js) has
//! the connection, the input and everything drawn over the picture; it says which session's pictures to take and where
//! in its window they go. They come from the core's video socket (agent_nexus/desktop_video.py), are decoded by the
//! graphics card or, where it does not know the codec, by the processor, and go on the screen behind the page, which is
//! transparent there. Nothing of this is a page's work, and no page does it instead.
//!
//! A [`Picture`] is a tab's: it keeps the last picture while the tab has no session (asleep, reconnecting) and while the
//! tab goes to another window.
//!
//! Each system has one file with the same three things: `Layer` (the picture's place in a window), `Painter` (draws
//! into it) and `Decoder`; `decodes` says what the computer decodes, and how.
mod kind;
mod socket;
#[cfg(any(windows, target_os = "linux"))]
mod ffmpeg;
#[cfg_attr(windows, path = "windows.rs")]
#[cfg_attr(target_os = "macos", path = "macos.rs")]
#[cfg_attr(target_os = "linux", path = "linux.rs")]
mod screen;
#[cfg(target_os = "linux")]
mod launcher;

use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

pub use kind::Codec;
pub use screen::{decodes, forget, Window};
#[cfg(target_os = "macos")]
pub use screen::see_through;
#[cfg(any(windows, target_os = "linux"))]
pub use ffmpeg::set_folder;

/// A picture that waited this long for its turn is old: those behind are left out up to the next key picture.
const LATE: Duration = Duration::from_millis(200);
/// A key picture is asked for at most this often, and again when none came.
const KEY_GAP: Duration = Duration::from_millis(300);
const KEY_AGAIN: Duration = Duration::from_secs(1);
/// Failures within this time move a codec to the processor, and then mark it as one that does not work here.
const FAILURES: Duration = Duration::from_secs(30);
const REPORT: Duration = Duration::from_millis(250);
/// A longer pause between two pictures is a still screen, not a gap.
const STILL: Duration = Duration::from_millis(1000);
/// The core hears once a second when which pictures were drawn (lane_metrics.py), at most this many.
const DRAWN_EVERY: Duration = Duration::from_secs(1);
const DRAWN_MAX: usize = 120;
/// desktop_video.HEADER
const HEADER: usize = 14;

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Rect { pub x: f64, pub y: f64, pub width: f64, pub height: f64 }

/// Where the picture is in its window, in the window's pixels (macOS: points) from the top left of the page: the whole
/// of it, and the part that is not scrolled out of its place.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Place { pub whole: Rect, pub shown: Rect }

impl Place {
    /// ``shown`` cut to ``whole``; None when nothing of the picture is to be seen.
    pub fn new(whole: Rect, shown: Rect) -> Option<Self> {
        let (x, y) = (shown.x.max(whole.x), shown.y.max(whole.y));
        let (right, bottom) = ((shown.x + shown.width).min(whole.x + whole.width), (shown.y + shown.height).min(whole.y + whole.height));
        let all = [whole.x, whole.y, whole.width, whole.height, x, y, right, bottom];
        if all.iter().any(|n| !n.is_finite() || n.abs() > 100_000.0) || right - x < 1.0 || bottom - y < 1.0 { return None; }
        Some(Self { whole, shown: Rect { x, y, width: right - x, height: bottom - y } })
    }

    /// The part shown, as fractions of the picture: left, top, right, bottom.
    #[cfg(not(target_os = "macos"))]
    fn part(&self) -> [f64; 4] {
        let (w, s) = (self.whole, self.shown);
        [(s.x - w.x) / w.width, (s.y - w.y) / w.height, (s.x + s.width - w.x) / w.width, (s.y + s.height - w.y) / w.height]
    }

    #[cfg(not(target_os = "macos"))]
    fn size(&self) -> (u32, u32) { ((self.shown.width.round() as u32).max(1), (self.shown.height.round() as u32).max(1)) }
}

/// One message of the video socket.
struct Unit { key: bool, number: u32, width: u32, height: u32, at: Instant, data: Vec<u8> }

impl Unit {
    fn parse(message: Vec<u8>) -> Option<Self> {
        if message.len() <= HEADER || message[0] != 1 { return None; }
        let long = |at: usize| u32::from_be_bytes([message[at], message[at + 1], message[at + 2], message[at + 3]]);
        let short = |at: usize| u32::from(u16::from_be_bytes([message[at], message[at + 1]]));
        let (key, number, width, height) = (message[1] & 1 != 0, long(2), short(10), short(12));
        Some(Self { key, number, width, height, at: Instant::now(), data: message })
    }
    fn picture(&self) -> &[u8] { &self.data[HEADER..] }
}

#[derive(Default)]
struct State {
    units: VecDeque<Unit>,
    place: Option<Place>,
    /// the place is another one, or the window wants the picture again
    redraw: bool,
    /// the session's number, as the page gave it; what an older one still says is not heard
    session: u64,
    socket: Option<socket::Outgoing>,
    /// the session began: its first picture is a key picture, and the counters start
    fresh: bool,
    /// another place on the screen for the drawing thread (`Picture::split`)
    layer: Option<Arc<screen::Layer>>,
    bytes: u64,
    received: u64,
    closed: bool,
}

struct Shared { state: Mutex<State>, wake: Condvar }

impl Shared {
    fn lock(&self) -> MutexGuard<'_, State> { self.state.lock().unwrap_or_else(|e| e.into_inner()) }
    fn say(&self, text: &str) {
        if let Some(socket) = &mut self.lock().socket { let _ = socket.text(text); }
    }
}

pub struct Picture { shared: Arc<Shared>, layer: Mutex<Arc<screen::Layer>>, drawing: Option<JoinHandle<()>> }

impl Picture {
    /// ``report`` gets the counters (JSON, [`Counters`]) a few times a second while there are pictures.
    pub fn new(report: impl Fn(String) + Send + 'static) -> Result<Self, String> {
        let shared = Arc::new(Shared { state: Mutex::default(), wake: Condvar::new() });
        let layer = Arc::new(screen::Layer::new()?);
        let drawing = {
            let (shared, layer) = (shared.clone(), layer.clone());
            std::thread::Builder::new().name("remote picture".into()).spawn(move || Drawing::new(layer, Box::new(report)).run(&shared)).map_err(|e| e.to_string())?
        };
        Ok(Self { shared, layer: Mutex::new(layer), drawing: Some(drawing) })
    }

    fn layer(&self) -> MutexGuard<'_, Arc<screen::Layer>> { self.layer.lock().unwrap_or_else(|e| e.into_inner()) }

    /// Take the pictures of another session: its video socket on this computer. ``session``: its number, higher than
    /// the last one's. ``ended`` is called when it closes, not when this or [`Picture::leave`] closes it.
    pub fn take(&self, session: u64, port: u16, path: &str, ended: impl FnOnce() + Send + 'static) {
        self.leave();
        self.shared.lock().session = session;
        let (shared, path) = (self.shared.clone(), path.to_owned());
        std::thread::spawn(move || {
            let live = |state: &State| state.session == session && !state.closed;
            if let Ok((mut incoming, outgoing)) = socket::connect(port, &path) {
                {
                    let mut state = shared.lock();
                    if !live(&state) { outgoing.close(); return; }
                    state.socket = Some(outgoing);
                    state.fresh = true;
                }
                while let Ok(message) = incoming.next() {
                    let mut state = shared.lock();
                    if !live(&state) { return; }
                    state.bytes += message.len() as u64;
                    if let Some(unit) = Unit::parse(message) {
                        state.received += 1;
                        state.units.push_back(unit);
                        shared.wake.notify_one();
                    }
                }
            }
            let mut state = shared.lock();
            if live(&state) { state.socket = None; drop(state); ended(); }
        });
    }

    /// The session is over; the last picture stays.
    pub fn leave(&self) {
        let mut state = self.shared.lock();
        state.session = 0;
        (state.received, state.bytes) = (0, 0);
        state.units.clear();
        if let Some(socket) = state.socket.take() { socket.close(); }
    }

    /// Show it at ``place`` in ``window`` (where it is taken from another one, in one step), or nowhere.
    pub fn show(&self, at: Option<(Window, Place)>) {
        let place = at.as_ref().map(|(_, place)| *place);
        {
            let mut state = self.shared.lock();
            if state.place != place { state.place = place; state.redraw = place.is_some(); }
        }
        match at {
            Some((window, place)) => self.layer().put(window, &place),
            None => self.layer().hide(),
        }
        self.shared.wake.notify_one();
    }

    /// To another window, at the same place.
    pub fn move_to(&self, window: Window) {
        let place = self.shared.lock().place;
        if let Some(place) = place { self.layer().put(window, &place); }
    }

    /// One of a tab's monitors goes to ``window``: a picture of its own, with what this one shows now, while this one
    /// goes on in ``from`` with the same picture until the session has the next.
    pub fn split(&self, from: Window, window: Window, report: impl Fn(String) + Send + 'static) -> Result<Self, String> {
        let other = Self::new(report)?;
        let place = self.shared.lock().place;
        {
            let (mut own, mut given) = (self.layer(), other.layer());
            std::mem::swap(&mut *own, &mut *given);
            if let Some(place) = place { given.put(window, &place); own.put(from, &place); }
            self.shared.lock().layer = Some(own.clone());
            other.shared.lock().layer = Some(given.clone());
        }
        other.shared.lock().place = place;
        self.shared.wake.notify_one();
        Ok(other)
    }
}

impl Drop for Picture {
    fn drop(&mut self) {
        self.leave();
        self.shared.lock().closed = true;
        self.shared.wake.notify_one();
        self.layer().hide();
        if let Some(drawing) = self.drawing.take() { let _ = drawing.join(); }
    }
}

/// What the page hears (desktop-native.js). The numbers count from the session's start; ``times``, ``queue`` and ``gap``
/// are since the last report.
#[derive(Default)]
struct Counters {
    session: u64,
    received: u64,
    bytes: u64,
    decoded: u64,
    drawn: u64,
    /// decoded, but a newer one was there
    skipped: u64,
    /// not decoded: late, failed or without its key picture
    dropped: u64,
    /// from its arrival to its decoded picture, ms
    times: Vec<f64>,
    queue: usize,
    gap: Duration,
    keys: u64,
    codec: Option<(Codec, bool)>,
    size: (u32, u32),
    /// a codec whose pictures do not decode here after all
    unfit: Option<Codec>,
    error: Option<String>,
}

impl Counters {
    fn json(&mut self) -> String {
        let times: Vec<_> = self.times.drain(..).map(|ms| format!("{ms:.1}")).collect();
        let (codec, hardware) = self.codec.map_or(("", false), |(codec, hardware)| (codec.name(), hardware));
        let text = |s: Option<String>| s.map_or("null".into(), |s| format!("\"{}\"", s.replace(['"', '\\'], "'").replace(|c: char| c.is_control(), " ")));
        let json = format!("{{\"session\":{},\"received\":{},\"bytes\":{},\"decoded\":{},\"drawn\":{},\"skipped\":{},\"dropped\":{},\"times\":[{}],\"queue\":{},\
            \"gap\":{},\"keys\":{},\"codec\":\"{codec}\",\"hardware\":{hardware},\"width\":{},\"height\":{},\"unfit\":{},\"error\":{}}}",
            self.session, self.received, self.bytes, self.decoded, self.drawn, self.skipped, self.dropped, times.join(","), self.queue,
            self.gap.as_millis(), self.keys, self.size.0, self.size.1, text(self.unfit.take().map(|c| c.name().into())), text(self.error.take()));
        (self.queue, self.gap) = (0, Duration::ZERO);
        json
    }
}

/// The drawing thread's own: everything that decodes and draws lives and ends here.
struct Drawing {
    layer: Arc<screen::Layer>,
    report: Box<dyn Fn(String) + Send>,
    painter: Option<screen::Painter>,
    decoder: Option<(Codec, bool, screen::Decoder)>,
    /// a decoded picture is there to draw (again)
    picture: bool,
    /// codecs the graphics card failed with
    soft: Vec<Codec>,
    failures: Vec<Instant>,
    await_key: bool,
    asked: Option<Instant>,
    counters: Counters,
    /// something to report since, and when the last report went out
    news: bool,
    reported: Instant,
    last: Option<Instant>,
    drawn: Vec<String>,
    told: Instant,
}

impl Drawing {
    fn new(layer: Arc<screen::Layer>, report: Box<dyn Fn(String) + Send>) -> Self {
        let now = Instant::now();
        Self { layer, report, painter: None, decoder: None, picture: false, soft: vec![], failures: vec![], await_key: true, asked: None,
            counters: Counters::default(), news: false, reported: now, last: None, drawn: vec![], told: now }
    }

    fn run(mut self, shared: &Shared) {
        loop {
            let (units, place, redraw) = {
                let mut state = shared.lock();
                loop {
                    if state.closed { return; }
                    if !state.units.is_empty() || state.redraw || state.layer.is_some() { break; }
                    let now = Instant::now();
                    let due = [(self.news, self.reported + REPORT), (!self.drawn.is_empty(), self.told + DRAWN_EVERY),
                        (self.await_key && state.socket.is_some(), self.asked.map_or(now, |at| at + KEY_AGAIN))];
                    let next = due.iter().filter(|(wanted, _)| *wanted).map(|(_, at)| *at).min();
                    if next.is_some_and(|at| at <= now) { break; }
                    state = match next {
                        Some(at) => shared.wake.wait_timeout(state, at - now).unwrap_or_else(|e| e.into_inner()).0,
                        None => shared.wake.wait(state).unwrap_or_else(|e| e.into_inner()),
                    };
                }
                if std::mem::take(&mut state.fresh) {
                    (self.await_key, self.asked) = (true, None);
                    self.counters = Counters { session: state.session, ..Counters::default() };
                }
                if let Some(layer) = state.layer.take() {
                    if let Some(painter) = &mut self.painter { painter.onto(&layer); }
                    self.layer = layer;
                    state.redraw = true;
                }
                (self.counters.received, self.counters.bytes) = (state.received, state.bytes);
                (std::mem::take(&mut state.units), state.place, std::mem::take(&mut state.redraw))
            };
            self.step(units, place, redraw, shared);
        }
    }

    fn step(&mut self, units: VecDeque<Unit>, place: Option<Place>, redraw: bool, shared: &Shared) {
        let count = units.len();
        self.counters.queue = self.counters.queue.max(count);
        self.news |= count > 0;
        let mut newest: Option<Unit> = None;
        for unit in units {
            if !unit.key && (self.await_key || unit.at.elapsed() > LATE) {
                self.await_key = true;
                self.counters.dropped += 1;
                continue;
            }
            match self.decode(&unit) {
                Ok(false) => {}
                Ok(true) => {
                    self.counters.decoded += 1;
                    self.counters.times.push(unit.at.elapsed().as_secs_f64() * 1000.0);
                    self.counters.size = (unit.width, unit.height);
                    self.picture = true;
                    if newest.replace(unit).is_some() { self.counters.skipped += 1; }
                }
                Err(error) => { self.counters.dropped += 1; self.failed(error); }
            }
        }
        if let Some(place) = place.filter(|_| self.picture && (redraw || newest.is_some())) {
            if let Err(error) = self.draw(&place) { self.failed(error); } else if let Some(unit) = &newest { self.note(unit); }
        }
        if self.await_key && self.asked.is_none_or(|at| at.elapsed() >= if count > 0 { KEY_GAP } else { KEY_AGAIN }) {
            self.asked = Some(Instant::now());
            self.counters.keys += 1;
            shared.say("{\"t\":\"kf\"}");
        }
        if !self.drawn.is_empty() && self.told.elapsed() >= DRAWN_EVERY {
            shared.say(&format!("{{\"t\":\"drawn\",\"f\":[{}]}}", self.drawn.join(",")));
            self.drawn.clear();
            self.told = Instant::now();
        }
        let first = self.counters.drawn == 1 && newest.is_some();
        if first || self.news && self.reported.elapsed() >= REPORT {
            (self.news, self.reported) = (false, Instant::now());
            (self.report)(self.counters.json());
        }
    }

    /// Whether there is a new picture. A key picture brings the decoder it needs.
    fn decode(&mut self, unit: &Unit) -> Result<bool, String> {
        if self.painter.is_none() { self.painter = Some(screen::Painter::new(&self.layer)?); }
        if unit.key {
            self.await_key = false;
            let (codec, full) = kind::kind(unit.picture());
            if !self.decoder.as_ref().is_some_and(|(c, f, _)| (*c, *f) == (codec, full)) {
                self.decoder = None;  // its pictures go back first
                self.picture = false;
                let card = !full && !self.soft.contains(&codec);
                self.decoder = Some((codec, full, screen::Decoder::new(self.painter.as_ref().unwrap(), codec, card)?));
            }
        }
        let Some((codec, _, decoder)) = &mut self.decoder else { return Ok(false) };
        let new = decoder.decode(unit.picture())?;
        if new { self.counters.codec = Some((*codec, decoder.hardware())); }
        Ok(new)
    }

    fn draw(&mut self, place: &Place) -> Result<(), String> {
        let (Some(painter), Some((.., decoder))) = (&mut self.painter, &mut self.decoder) else { return Ok(()) };
        painter.draw(decoder, place)
    }

    /// A picture reached the screen.
    fn note(&mut self, unit: &Unit) {
        let now = Instant::now();
        self.counters.drawn += 1;
        if let Some(gap) = self.last.replace(now).map(|last| now - last).filter(|gap| *gap < STILL) { self.counters.gap = self.counters.gap.max(gap); }
        if unit.number != 0 && self.drawn.len() < DRAWN_MAX { self.drawn.push(format!("[{},{}]", unit.number, unit.at.elapsed().as_millis())); }
    }

    /// Everything is made anew, from a key picture: a stream the decoder does not take, or a graphics card that was
    /// reset. Twice within a while: the processor decodes that codec, and when it cannot either, the codec is unfit.
    fn failed(&mut self, error: String) {
        let codec = self.decoder.take().map(|(codec, ..)| codec);
        (self.painter, self.picture, self.await_key, self.news) = (None, false, true, true);
        self.counters.error = Some(error);
        self.failures.retain(|at| at.elapsed() < FAILURES);
        self.failures.push(Instant::now());
        if self.failures.len() < 2 { return; }
        self.failures.clear();
        let Some(codec) = codec else { return };
        if !self.soft.contains(&codec) { self.soft.push(codec); } else { self.counters.unfit = Some(codec); }
    }
}

/// Three pictures in each codec, 256x144: red (200, 30, 40) on the left, blue (30, 60, 200) on the right.
#[cfg(any(test, target_os = "linux"))]
mod clips {
    pub const ALL: [(&str, &[u8]); 4] = [("h264", include_bytes!("../testdata/h264.bin")), ("h264-full", include_bytes!("../testdata/h264-full.bin")),
        ("hevc", include_bytes!("../testdata/hevc.bin")), ("av1", include_bytes!("../testdata/av1.bin"))];
    pub fn pictures(mut data: &[u8]) -> Vec<&[u8]> {
        let mut all = vec![];
        while let Some((length, rest)) = data.split_first_chunk::<4>() {
            let (picture, rest) = rest.split_at(u32::from_be_bytes(*length) as usize);
            all.push(picture);
            data = rest;
        }
        all
    }
    /// BGRA pixels in the middle of both halves.
    #[cfg(test)]
    pub fn check(what: &str, left: &[u8], right: &[u8]) {
        for (got, wanted) in [(left, [40, 30, 200]), (right, [200, 60, 30])] {
            assert!(got.iter().zip(wanted).all(|(a, b): (&u8, u8)| a.abs_diff(b) <= 6), "{what}: {got:?} for {wanted:?}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_is_the_part_of_the_picture_that_is_to_be_seen() {
        let rect = |x, y, width, height| Rect { x, y, width, height };
        let place = Place::new(rect(-100.0, 42.0, 1000.0, 500.0), rect(0.0, 42.0, 600.0, 400.0)).unwrap();
        assert_eq!(place.shown, rect(0.0, 42.0, 600.0, 400.0));
        #[cfg(not(target_os = "macos"))]
        assert_eq!((place.part(), place.size()), ([0.1, 0.0, 0.7, 0.8], (600, 400)));
        assert_eq!(Place::new(rect(10.0, 10.0, 50.0, 50.0), rect(0.0, 0.0, 600.0, 400.0)).unwrap().shown, rect(10.0, 10.0, 50.0, 50.0));
        assert!(Place::new(rect(0.0, 0.0, 100.0, 100.0), rect(200.0, 0.0, 100.0, 100.0)).is_none());
        assert!(Place::new(rect(f64::NAN, 0.0, 100.0, 100.0), rect(0.0, 0.0, 100.0, 100.0)).is_none());
    }

    #[test]
    fn a_message_of_the_core_is_a_picture_with_its_number() {
        // desktop_video.pack(7, 123456, 1920, 1080, b"AU", key=True, reset=True)
        let unit = Unit::parse(b"\x01\x03\0\0\0\x07\0\x01\xe2\x40\x07\x80\x04\x38AU".to_vec()).unwrap();
        assert_eq!((unit.key, unit.number, unit.width, unit.height, unit.picture()), (true, 7, 1920, 1080, &b"AU"[..]));
        assert!(Unit::parse(vec![1; HEADER]).is_none() && Unit::parse(vec![2; 40]).is_none());
    }

    #[test]
    fn the_counters_are_json_and_start_their_window_anew() {
        let mut counters = Counters { drawn: 2, times: vec![1.25, 3.0], queue: 4, gap: Duration::from_millis(40), codec: Some((Codec::Av1, true)),
            unfit: Some(Codec::Hevc), error: Some("a \"b\"\n".into()), ..Counters::default() };
        let json = counters.json();
        for part in ["\"drawn\":2", "\"times\":[1.2,3.0]", "\"queue\":4", "\"gap\":40", "\"codec\":\"av1\",\"hardware\":true", "\"unfit\":\"hevc\"", "\"error\":\"a 'b' \""] { assert!(json.contains(part), "{part} in {json}"); }
        assert!(counters.json().contains("\"drawn\":2,\"skipped\":0,\"dropped\":0,\"times\":[],\"queue\":0,\"gap\":0"));
    }
}
