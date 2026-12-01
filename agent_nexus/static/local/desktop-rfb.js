// The 远程桌面 viewer's noVNC subclass: H.264 through our steady decoder (desktop-h264.js), the 帧率 and
// heartbeat pseudo-encodings sent live, a pointer rate that keeps up with 90-144 fps, and the socket's
// close event kept for the page (a host's refusal is 4404 + "code:<x> ..."). No DOM and no /ui/ imports:
// node's tests subclass a stub RFB with it (tests/test_desktop_viewer.cjs).
import { SteadyH264Decoder } from "./desktop-h264.js";
import { MOUSE_MOVE_DELAY, effectiveFps, fpsEncodings, mouseDelay } from "./desktop-protocol.js";

export const ENCODING_H264 = 50;

/** noVNC with H.264 offered whenever this client can decode it, our steady decoder, and counters. */
export function withH264(RFB, Parser) {
  return class extends RFB {
    constructor(...args) {
      super(...args);
      this.anxStats = { updates: 0 };
      this.anxEvents = {};
      /** pseudo-encodings added to SetEncodings (the 帧率 and heartbeats: anxSetFps) */
      this.anxExtra = [];
      /** pointer moves go out at most this often (noVNC's MOUSE_MOVE_DELAY is a module constant) */
      this.anxMouseDelay = MOUSE_MOVE_DELAY;
      /** the socket's close event ({ code, reason }): a refusal is 4404 + "code:<x> ..." */
      this.anxClose = null;
      if ("VideoDecoder" in window) {
        this.anxDecoder = new SteadyH264Decoder({ Parser, VideoDecoder: window.VideoDecoder, EncodedVideoChunk: window.EncodedVideoChunk }, {
          keyFrame: () => this.anxRequestKeyFrame(),
          software: () => this.anxEvents.software?.(),
          giveUp: () => this.anxEvents.giveUp?.(),
        });
        this._decoders[ENCODING_H264] = this.anxDecoder;
      }
    }

    /** A full update request: the server answers with a key frame. */
    anxRequestKeyFrame() {
      try {
        if (this._rfbConnectionState === "connected") {
          RFB.messages.fbUpdateRequest(this._sock, false, 0, 0, this._fbWidth, this._fbHeight);
        }
      } catch { /* closing */ }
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
        return original.call(RFB.messages, sock, encodings);
      };
      try { super._sendEncodings(); } finally { RFB.messages.clientEncodings = original; }
    }

    /** The 帧率 for this device: its pseudo-encodings (sent now when connected -- the host switches
     *  without a reconnect, as for 画质) and the pointer rate that goes with it. */
    anxSetFps(fps, device) {
      const extra = fpsEncodings(fps, device);
      this.anxMouseDelay = mouseDelay(effectiveFps(fps, device));
      const same = extra.length === this.anxExtra.length && extra.every((e, i) => e === this.anxExtra[i]);
      this.anxExtra = extra;
      if (!same && this._rfbConnectionState === "connected") this._sendEncodings();
    }

    /** noVNC's _handleMouseMove with anxMouseDelay in place of its fixed 17 ms (60 Hz), so pointer moves
     *  keep up with 90-144 fps. Mirrors vendor/novnc/core/rfb.js -- check it on a noVNC update. */
    _handleMouseMove(x, y) {
      this._mousePos = { x, y };
      if (this._mouseMoveTimer != null) return;
      const delay = this.anxMouseDelay;
      const since = Date.now() - this._mouseLastMoveTime;
      if (since > delay) {
        this._sendMouse(x, y, this._mouseButtonMask);
        this._mouseLastMoveTime = Date.now();
      } else {
        this._mouseMoveTimer = setTimeout(() => this._handleDelayedMouseMove(), delay - since);
      }
    }

    _socketClose(event) {
      this.anxClose = { code: event?.code || 0, reason: event?.reason || "" };
      return super._socketClose(event);
    }

    disconnect() {
      this.anxDecoder?.close();
      super.disconnect();
    }
  };
}

