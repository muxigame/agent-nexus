// The 远程桌面 viewer's picture in the desktop app: the app decodes it and draws it behind this page, which is
// transparent there (docs/design.md §22.14; desktop/src-tauri/src/picture.rs, packaging/ubuntu/remote_windows.py). The
// page has the session, the input and everything over the picture; it tells the app which session's pictures to take
// (every one of them goes to the app's socket, agent_nexus/desktop_video.py) and where they go, and hears the
// counters. A browser has no such app: there desktop-h264.js and desktop-video.js draw. Neither stands in for the other.
//
// The picture is the tab's, not the session's: it keeps the last one while the tab sleeps, reconnects or moves to
// another window, where its id comes with the tab (tab-layout.js cleanSpec).
// No /ui/ imports: node's tests load it (tests/test_desktop_native.cjs).

/** The app that draws pictures: { decodes, tell(message) }, or null in a browser. ``decodes``: { h264, hevc, av1:
 *  "hardware" | "software" | missing, full: 4:4:4 }. */
export function pictureApp(win = globalThis) {
  const app = win.__ANX_PICTURE__;
  return app && typeof app.tell === "function" ? app : null;
}

export const newId = (crypto = globalThis.crypto) => [...crypto.getRandomValues(new Uint8Array(16))].map((byte) => byte.toString(16).padStart(2, "0")).join("");

/** ``width`` x ``height`` as large as it goes into ``box``, in its middle. */
export function fitted(box, [width, height]) {
  const scale = Math.min(box.width / width, box.height / height);
  const w = width * scale, h = height * scale;
  return { x: box.x + (box.width - w) / 2, y: box.y + (box.height - h) / 2, width: w, height: h };
}

/** A tab's picture. ``screen``: the element it is seen through; ``hole``: one under it, black all round, which is kept
 *  where the picture is; ``from``: what the tab brought ({ picture, size }). */
export class NativePicture {
  constructor(app, screen, hole, from = {}, win = globalThis) {
    Object.assign(this, { app, screen, hole, win });
    this.id = from.picture || newId();
    /** the picture's size, to know its place while there is no session */
    this.size = from.size || null;
    this.canvas = null;
    this.hidden = false;
    this.told = 0;
    this.last = "";
    this.session = 0;
    this.decoder = null;
    this.onReport = (event) => { if (event.detail?.id === this.id) this.decoder?.report(event.detail); };
    this.onPlace = () => this.place();
    win.addEventListener("anx:picture", this.onReport);
    screen.addEventListener("scroll", this.onPlace);
    this.observer = new win.ResizeObserver(this.onPlace);
    this.observer.observe(screen);
  }

  tell(message) { this.app.tell({ ...message, id: this.id }); }

  /** The pictures of a session: ``decoder`` (NativeDecoder) hears of them. ``at``: { port, sid, peer } of their socket. */
  take(decoder, at) {
    this.session = Math.max(Date.now(), this.session + 1);
    decoder.session = this.session;
    this.decoder = decoder;
    this.tell({ do: "take", session: this.session, ...at });
  }

  /** The session is over; the last picture stays. */
  leave() {
    if (this.decoder) this.tell({ do: "leave" });
    this.decoder = null;
  }

  /** Where noVNC lays out the host's screen is where the picture goes. */
  follow(canvas) {
    if (this.canvas) this.observer.unobserve(this.canvas);
    this.canvas = canvas;
    this.observer.observe(canvas);
    this.place();
  }

  place() {
    const box = this.screen.getBoundingClientRect();
    const shown = { x: box.x, y: box.y, width: this.screen.clientWidth, height: this.screen.clientHeight };
    let whole = null;
    if (this.canvas?.isConnected && this.canvas.width) {
      this.size = [this.canvas.width, this.canvas.height];
      const at = this.canvas.getBoundingClientRect();
      whole = { x: at.x, y: at.y, width: at.width, height: at.height };
    } else if (this.size && !this.last) whole = fitted(shown, this.size);  // it came here without a session
    if (this.hidden || !whole || !whole.width) return;
    const message = { do: "show", whole, shown };
    const now = JSON.stringify(message);
    if (now === this.last) return;
    this.last = now;
    Object.assign(this.hole.style, { left: `${whole.x - shown.x}px`, top: `${whole.y - shown.y}px`, width: `${whole.width}px`, height: `${whole.height}px` });
    this.tell({ ...message, n: ++this.told });
  }

  show() { this.hidden = false; this.place(); }
  hide() {
    this.hidden = true;
    this.last = "";
    this.tell({ do: "hide", n: ++this.told });
  }

  /** What goes with the tab to another window; ``copy``: this view stays with its other tabs. */
  describe(copy) { return { ...(copy ? { picture: newId(this.win.crypto), copy: this.id } : { picture: this.id }), ...(this.size ? { size: this.size } : {}) }; }

  close() {
    this.observer.disconnect();
    this.win.removeEventListener("anx:picture", this.onReport);
    this.screen.removeEventListener("scroll", this.onPlace);
    this.tell({ do: "close" });
  }
}

/** One session's pictures as the app counts them (desktop/picture/src/lib.rs Counters), with what the page asks of a
 *  decoder (desktop-h264.js SteadyH264Decoder).
 *    events: first() -- a picture is on the screen; bytes(n); software(codec) -- the graphics card did not
 *    manage; unfit(codec) -- nothing here decodes it after all; ended() -- the socket closed */
export class NativeDecoder {
  constructor(app, events = {}, now = () => performance.now()) {
    Object.assign(this, { native: true, app, events, now });
    this.session = 0;
    this.received = this.bytes = this.decoded = this.drawn = this.skipped = this.dropped = 0;
    this.codec = "h264";
    this.software = null;  // not known before the first picture
    this.times = [];
    this.queueMax = this.gapMax = 0;
    this.mark = { at: null, decoded: 0, skipped: 0, dropped: 0, sum: 0, count: 0 };
  }

  report(said) {
    if (said.session !== this.session) return;
    if (said.ended) { this.events.ended?.(); return; }
    const before = { bytes: this.bytes, drawn: this.drawn };
    for (const key of ["received", "bytes", "decoded", "drawn", "skipped", "dropped"]) this[key] = said[key];
    if (this.bytes > before.bytes) this.events.bytes?.(this.bytes - before.bytes);
    this.times.push(...said.times);
    for (const ms of said.times) { this.mark.sum += ms; this.mark.count++; }
    this.queueMax = Math.max(this.queueMax, said.queue);
    this.gapMax = Math.max(this.gapMax, said.gap);
    if (said.error) console.warn("remote desktop: picture:", said.error);
    if (said.codec) {
      const fell = this.software === false && said.codec === this.codec && !said.hardware;
      this.codec = said.codec;
      this.software = !said.hardware;
      if (fell) this.events.software?.(said.codec);
    }
    if (this.drawn > before.drawn) this.events.first?.();
    if (said.unfit) this.events.unfit?.(said.unfit);
  }

  feedbackWindow() {
    const { at, decoded, skipped, dropped, sum, count } = this.mark;
    const now = this.now(), seconds = at === null ? 0 : (now - at) / 1000;
    this.mark = { at: now, decoded: this.decoded, skipped: this.skipped, dropped: this.dropped, sum: 0, count: 0 };
    return { q: 0, dec: count ? Math.round((sum / count) * 10) / 10 : 0, drop: this.dropped - dropped, skip: this.skipped - skipped,
      fps: seconds > 0 ? Math.round((this.decoded - decoded) / seconds) : 0 };
  }

  takeWindow() {
    const times = this.times.sort((a, b) => a - b);
    const window = { queue: 0, queueMax: this.queueMax, gapMax: this.gapMax, dropped: this.dropped,
      outputP95: times.length ? times[Math.ceil(times.length * 0.95) - 1] : null };
    this.times = [];
    this.queueMax = this.gapMax = 0;
    return window;
  }

  watch() { /* the app watches its own decoder */ }
  close() { this.session = 0; }
}
