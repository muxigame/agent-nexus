// The 远程桌面 viewer's noVNC subclass: H.264 through our steady decoder (desktop-h264.js), the 帧率 and
// heartbeat pseudo-encodings sent live, pointer moves as the mouse reports them, the socket's
// close event kept for the page (a host's refusal is 4404 + "code:<x> ..."), and the Agent Nexus extension
// (ANX_EXT in SetEncodings, type-251 JSON messages both ways: desktop-ext.js). No DOM and no /ui/ imports:
// node's tests subclass a stub RFB with it (tests/test_desktop_viewer.cjs).
import { ViewerFenceProbe } from "./desktop-fence-probe.js";
import { ViewerMediaWireTrace } from "./desktop-media-wire.js";
import { SteadyH264Decoder, pruneRenderQueue } from "./desktop-h264.js";
import { ANX_CODECS, ANX_VIDEO, MOVE_GAP, fpsEncodings } from "./desktop-protocol.js";
import { ANX_EXT, EXT_TYPE, encodeExt, readExt } from "./desktop-ext.js";
import { HostKeys, wheelTurns } from "./desktop-input.js";

export const ENCODING_H264 = 50;
const ENCODING_CURSOR = -239;
const MIXED_READ_AHEAD_AU_LIMIT = 4 * 1024 * 1024;
const MIXED_READ_AHEAD_CURSOR_LIMIT = 256;

/** One successful draw uncovers the current connection. A late event from a previous connection
 *  must not uncover (or focus) the new one. The polling fallback uses this same guard for JPEG. */
export function armFirstPicture(session, active, reveal) {
  session.anxEvents.firstPicture = () => {
    if (!active()) return;
    session.anxEvents.firstPicture = null;
    reveal();
  };
}

/** noVNC with H.264 offered whenever this client can decode it, our steady decoder, and counters. */
export function withH264(RFB, Parser) {
  return class extends RFB {
    constructor(target, url, options) {
      super(target, url, options);
      this.anxPassive = options?.anxPassive === true;
      if (this.anxPassive) this.viewOnly = true;
      /** framebuffer updates, and the rectangles in them that are drawn here but are not video (JPEG, an old host) */
      this.anxStats = { updates: 0, painted: 0 };
      if (typeof this._sock?.rQlen === "function")
        this._sock._anxFenceProbe = new ViewerFenceProbe(this._sock.rQlen());
      // Private QA profile explicitly sets this sessionStorage flag before navigation.
      // No trace object in an ordinary viewer.
      try {
        if (!this.anxPassive && typeof this._sock?.rQlen === "function" &&
            window.sessionStorage.getItem("anx.qa.mediaWire") === "1") {
          const trace = new ViewerMediaWireTrace(this._sock.rQlen());
          this._sock._anxMediaWire = trace;
          window.__anxMediaWireTrace = trace;
        }
      } catch { /* diagnostic cannot prevent normal viewer start */ }
      this.anxEvents = {};
      /** pseudo-encodings added to SetEncodings (the 帧率 and heartbeats: anxSetFps) */
      this.anxExtra = [];
      /** the codecs better than H.264 to ask for, best first (anxSetCodecs) */
      this.anxCodecs = [];
      // A browser hands out mousemove once per picture of this screen: up to 17 ms late at 60 Hz. Chromium's
      // pointerrawupdate comes at once.
      this.anxRaw = false;
      this.anxRawMove = (event) => this._handleRawMove(event);
      window.addEventListener?.("pointerrawupdate", this.anxRawMove);
      /** this keyboard's keys at the host, and how its wheel turns there ({ speed, reversed }) */
      this.anxKeys = new HostKeys(/mac|iphone|ipad/i.test(globalThis.navigator?.platform || ""));
      this.anxWheel = {};
      /** the socket's close event ({ code, reason }): a refusal is 4404 + "code:<x> ..." */
      this.anxClose = null;
      /** offer ANX_EXT (the extension); its messages go to anxEvents.ext(message) */
      this.anxExt = true;
      if (options?.anxDecoder) {  // the app's (desktop-native.js): the video is not in this stream
        this.anxDecoder = options.anxDecoder;
      } else if ("VideoDecoder" in window) {
        this.anxDecoder = new SteadyH264Decoder({ Parser, VideoDecoder: window.VideoDecoder, EncodedVideoChunk: window.EncodedVideoChunk }, {
          keyFrame: () => this.anxRequestKeyFrame(),
          backlog: () => { if (!this.anxSendExt({ t: "kf" })) this.anxRequestKeyFrame(); },
          software: () => this.anxEvents.software?.(),
          unfit: (codec) => this.anxEvents.unfit?.(codec),
          giveUp: () => this.anxEvents.giveUp?.(),
        });
        this._decoders[ENCODING_H264] = this.anxDecoder;
        // an H.264 rectangle in the RFB stream: the video is inline (again) -- the lane's video socket, if
        // any, drops what it has not drawn (desktop-video.js LaneVideo.reset)
        const decodeRect = this.anxDecoder.decodeRect.bind(this.anxDecoder);
        this.anxDecoder.decodeRect = (...args) => {
          const done = decodeRect(...args);
          if (done) this.anxEvents.inlineVideo?.();
          return done;
        };
        this.anxNewestOnly(this._display);
      }
    }

    sendKey(...args) { if (!this.anxPassive) super.sendKey(...args); }
    sendCtrlAltDel(...args) { if (!this.anxPassive) super.sendCtrlAltDel(...args); }
    clipboardPasteFrom(...args) { if (!this.anxPassive) super.clipboardPasteFrom(...args); }
    _handleKeyEvent(keysym, code, down, ...locks) {
      super._handleKeyEvent(...this.anxKeys.press(keysym, code, down), down, ...locks);
    }

    _handleWheel(event) {
      for (const turn of wheelTurns(event, this.anxWheel)) super._handleWheel(turn);
    }

    _sendMouse(...args) { if (!this.anxPassive) super._sendMouse(...args); }

    /** Draw only the newest ready picture: before each scan of noVNC's render queue the older ready
     *  pictures of the same rectangle go (desktop-h264.js pruneRenderQueue). Mirrors
     *  vendor/novnc/core/display.js _scanRenderQ (an instance property shadows it; the queue's own calls
     *  go through this.) -- check it on a noVNC update. */
    anxNewestOnly(display) {
      if (!display || typeof display._scanRenderQ !== "function" || !Array.isArray(display._renderQ)) return;
      const scan = display._scanRenderQ;
      const decoder = this.anxDecoder;
      const events = this.anxEvents;
      display._scanRenderQ = function scanNewest(...args) {
        decoder.skipped += pruneRenderQueue(this._renderQ);
        const head = this._renderQ[0];
        const picture = head?.type === "frame" && head.frame?.ready && !head.frame.blank;
        const result = scan.apply(this, args);
        if (picture && this._renderQ[0] !== head) events.firstPicture?.();
        return result;
      };
    }

    /** A picture from the lane's video socket (desktop-video.js LaneVideo's draw): straight onto the screen,
     *  not through the render queue. false -- not now (the render queue still draws, or the picture is not
     *  the framebuffer's size): it stays in the newest-frame slot for the next animation frame. */
    anxDrawVideo(frame, width, height) {
      const display = this._display;
      if (!display || this._rfbConnectionState !== "connected") return true;  // nothing to draw on: dropped
      if (Array.isArray(display._renderQ) && display._renderQ.length) return false;
      if (width !== this._fbWidth || height !== this._fbHeight) return true;
      this._sock?._anxMediaWire?.boundary();
    if (display._anxCommitObserver && !display._anxLaneBoundary) {
        display._anxLaneBoundary = true; display._anxInlineEpoch = null;
        display._anxCommitObserver.reset();
      }
      display.drawImage(frame, 0, 0, width, height, 0, 0, width, height);
      display.flip();
      this.anxEvents.firstPicture?.();
      this.anxStats.lanePictures = (this.anxStats.lanePictures || 0) + 1;
      return true;
    }

    /** Pictures waiting in noVNC's render queue (decoded or not): the feedback's rq. Pictures, not entries:
     *  noVNC queues a 'flip' after every update while the queue is busy, so two pictures in flight (a
     *  hardware decoder's ordinary latency at 60 fps) were four entries -- over the host's BACKLOG_FRAMES (3),
     *  read as a viewer that does not keep up: the bit rate was cut to what the content needed and held there,
     *  and the next change was encoded starved (smeared). */
    anxRenderQueue() {
      const queue = this._display?._renderQ;
      if (!Array.isArray(queue)) return 0;
      let pictures = 0;
      for (const item of queue) if (item?.type === "frame") pictures++;
      return pictures;
    }

    /** A full update request: the server answers with a key frame. */
    anxRequestKeyFrame() {
      try {
        if (this._rfbConnectionState === "connected") {
          RFB.messages.fbUpdateRequest(this._sock, false, 0, 0, this._fbWidth, this._fbHeight);
        }
      } catch { /* closing */ }
    }

    /** noVNC's header gate (before any rectangle is consumed). A decoder may
     *  retain one accepted picture until it receives another. Let it read one
     *  more same-surface inline AU, but keep real draw operations in the render
     *  queue. At capacity wait for the oldest output, not for all outputs: the
     *  newest one can still need the next AU even when TCP batched the updates.
     *
     *  true: admit; false: stock full flush; null: incomplete header (message
     *  type rewound by rQwait); Promise: wait for one decoder slot.
     */
    _framebufferReadAhead() {
      const queue = this._display?._renderQ;
      if (!this.anxDecoder || !Array.isArray(queue) || queue[0]?.type !== "frame" || queue.length > 4) return false;
      const width = this._fbWidth, height = this._fbHeight;
      let frames = 0, pending = 0, oldest = null;
      for (const action of queue) {
        if (action.type === "flip") continue;
        if (action.type !== "frame" || !action.frame?.inlineH264 ||
            action.x !== 0 || action.y !== 0 || action.width !== width || action.height !== height) return false;
        if (++frames > 2) return false;
        if (!action.frame.ready) { pending++; oldest ??= action.frame.promise; }
      }
      if (!oldest || pending !== this.anxDecoder.queueLength()) return false;

      const sock = this._sock;
      // Peek only. A standard Cursor changes the pointer shape immediately; it does
      // not draw into the framebuffer or order video. Keep the ordinary full-flush
      // gate for all other combinations. Our host writes H.264 first, Cursor last.
      const header = sock.rQpeekBytes(3, false);
      const count = header[1] * 256 + header[2];
      if (count !== 1 && count !== 2) return false;
      if (sock.rQwait("inline H.264 read-ahead header", 23, 1)) return null;
      const bytes = sock.rQpeekBytes(23, false);
      const fields = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
      const length = fields.getUint32(15);
      if (fields.getInt32(11) !== ENCODING_H264 || fields.getUint16(3) !== 0 || fields.getUint16(5) !== 0 ||
          fields.getUint16(7) !== width || fields.getUint16(9) !== height ||
          length === 0 || fields.getUint32(19) !== 0) return false;
      if (count === 2) {
        if (length > MIXED_READ_AHEAD_AU_LIMIT) return false;
        const next = 23 + length;
        if (sock.rQwait("inline H.264 trailing rectangle", next + 12, 1)) return null;
        const span = sock.rQpeekBytes(next + 12, false);
        const cursor = new DataView(span.buffer, span.byteOffset + next, 12);
        const w = cursor.getUint16(4), h = cursor.getUint16(6);
        if (cursor.getInt32(8) !== ENCODING_CURSOR || !w || !h ||
            w > MIXED_READ_AHEAD_CURSOR_LIMIT || h > MIXED_READ_AHEAD_CURSOR_LIMIT ||
            cursor.getUint16(0) >= w || cursor.getUint16(2) >= h) return false;
        const cursorBytes = (w * 4 + Math.ceil(w / 8)) * h;
        if (sock.rQwait("inline H.264 trailing cursor", next + 12 + cursorBytes, 1)) return null;
      }
      return pending < 2 ? true : oldest;
    }

    _handleRect() {
      const encoding = this._FBU.encoding, done = super._handleRect();
      if (done && encoding >= 0 && encoding !== ENCODING_H264) this.anxStats.painted++;
      return done;
    }

    /** The app drew a picture behind this page: what was painted here before it goes. */
    anxUncover() {
      const { _display: display, anxStats: stats } = this;
      if (stats.painted === (stats.uncovered || 0)) return;
      stats.uncovered = stats.painted;
      for (const context of [display._drawCtx, display._targetCtx]) context.clearRect(0, 0, context.canvas.width, context.canvas.height);
    }

    _framebufferUpdate() {
      const done = super._framebufferUpdate();
      if (done) this.anxStats.updates++;
      return done;
    }

    _sendEncodings() {
      const original = RFB.messages.clientEncodings;
      const offer = this.anxH264;
      const extra = this.anxExtra;
      RFB.messages.clientEncodings = (sock, encodings) => {
        if (offer && !encodings.includes(ENCODING_H264)) encodings.splice(1, 0, ENCODING_H264);
        if (!offer) encodings = encodings.filter((e) => e !== ENCODING_H264);
        encodings = [...encodings, ...extra.filter((e) => !encodings.includes(e))];
        if (this.anxExt && !encodings.includes(ANX_EXT)) encodings.push(ANX_EXT);
        if (offer && this.anxDecoder) encodings.push(ANX_VIDEO, ...this.anxCodecs.map((codec) => ANX_CODECS[codec]));
        return original.call(RFB.messages, sock, encodings);
      };
      try { super._sendEncodings(); } finally { RFB.messages.clientEncodings = original; }
    }

    /** The codecs wanted from now on, best first: at once, as the 帧率 below. */
    anxSetCodecs(codecs) {
      const same = codecs.join() === this.anxCodecs.join();
      this.anxCodecs = codecs;
      if (!same && this._rfbConnectionState === "connected") this._sendEncodings();
    }

    /** The 帧率 for this device: its pseudo-encodings (sent now when connected -- the host switches
     *  without a reconnect, as for 画质). */
    anxSetFps(fps, device) {
      const extra = fpsEncodings(fps, device);
      const same = extra.length === this.anxExtra.length && extra.every((e, i) => e === this.anxExtra[i]);
      this.anxExtra = extra;
      if (!same && this._rfbConnectionState === "connected") this._sendEncodings();
    }

    /** The mouse moved over the picture, or anywhere while a button pressed there is held (noVNC's setCapture). */
    _handleRawMove(event) {
      this.anxRaw = event.pointerType === "mouse";  // fingers and pens: noVNC's gestures, and mousemove
      if (!this.anxRaw || (event.target !== this._canvas && document.captureElement !== this._canvas)) return;
      // whole pixels, as the mousedown that may come next has them
      super._handleMouse({ type: "mousemove", clientX: Math.floor(event.clientX), clientY: Math.floor(event.clientY),
        buttons: event.buttons, stopPropagation() {}, preventDefault() {} });
    }

    /** noVNC's _handleMouse without the mousemove that only repeats what pointerrawupdate brought. */
    _handleMouse(event) {
      if (event.type !== "mousemove" || !this.anxRaw) { super._handleMouse(event); return; }
      event.stopPropagation();
      event.preventDefault();
    }

    /** noVNC's _handleMouseMove with MOVE_GAP in place of its fixed 17 ms. Mirrors vendor/novnc/core/rfb.js -- check
     *  it on a noVNC update. */
    _handleMouseMove(x, y) {
      if (this.anxPassive) return;
      this._mousePos = { x, y };
      if (this._mouseMoveTimer != null) return;
      const since = Date.now() - this._mouseLastMoveTime;
      if (since >= MOVE_GAP) {
        this._sendMouse(x, y, this._mouseButtonMask);
        this._mouseLastMoveTime = Date.now();
      } else {
        this._mouseMoveTimer = setTimeout(() => this._handleDelayedMouseMove(), MOVE_GAP - since);
      }
    }

    /** A server message: the extension's type 251 here (desktop-ext.js readExt), the rest noVNC's.
     *  Mirrors vendor/novnc/core/rfb.js _normalMsg's start -- check it on a noVNC update. */
    _normalMsg() {
      if (this._FBU.rects > 0 || this._sock.rQpeek8() !== EXT_TYPE || !this.anxExt) return super._normalMsg();
      const read = readExt(this._sock);
      if (read.wait) return false;
      if (read.error) { this._fail(read.error); return true; }
      if (read.message) {
        try { this.anxEvents.ext?.(read.message); } catch (error) { console.warn("remote desktop: extension message", error); }
      }
      return true;
    }

    /** One extension message to the host: false when it cannot go (not connected, no ANX_EXT offered, too large). */
    anxSendExt(message) {
      if (this.anxPassive && message?.t === "clip") return false;
      if (!this.anxExt || this._rfbConnectionState !== "connected") return false;
      let bytes;
      try { bytes = encodeExt(message); } catch { return false; }
      this._sock.sQpushBytes(bytes);
      this._sock.flush();
      return true;
    }

    _socketClose(event) {
      window.removeEventListener?.("pointerrawupdate", this.anxRawMove);
      if (this._sock) this._sock._anxFenceProbe = null;
      this.anxClose = { code: event?.code || 0, reason: event?.reason || "" };
      return super._socketClose(event);
    }

    disconnect() {
      window.removeEventListener?.("pointerrawupdate", this.anxRawMove);
      if (this._sock) this._sock._anxFenceProbe = null;
      this.anxDecoder?.close();
      super.disconnect();
    }
  };
}

