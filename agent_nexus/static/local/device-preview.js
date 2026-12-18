// Explicit, transient device preview. Nothing runs on page load, hover or selection.
// Reuse the normal local console/desktop ticket + RFB handshake. Keep the viewer
// detached and read-only; request exactly one Tight/JPEG full frame. No ANX_EXT,
// clipboard, pointer, keyboard, continuous updates, retries or video lane.
import { fetchJSON } from "/ui/ui.js";
import { desktopSocketURL } from "./desktop.js";

const TIMEOUT = 12000;
const unavailable = () => new Error("暂时无法预览桌面");
const abortError = () => new DOMException("预览已取消", "AbortError");

// The host (vnc.Session._rect) sends a single baseline JPEG. Validate both
// declared sizes before allowing a decode, even if the RFB header looked fine.
function sameSize(bytes, width, height) {
  if (!bytes || bytes.length > 0x3fffff || bytes[0] !== 0xff || bytes[1] !== 0xd8) return false;
  const word = (i) => (bytes[i] << 8) | bytes[i + 1];
  for (let i = 2; i + 4 <= bytes.length;) {
    if (bytes[i] !== 0xff) return false;
    const marker = bytes[i + 1], size = word(i + 2);
    if (size < 2 || i + 2 + size > bytes.length) return false;
    if (marker === 0xc0) {
      return size >= 8 && word(i + 5) === height && word(i + 7) === width;
    }
    if (marker === 0xda || marker === 0xd9) return false;
    i += size + 2;
  }
  return false;
}

// Narrow hooks into the bundled noVNC, checked by the browser test. Its normal
// _normalMsg requests the NEXT frame, so stop after the initial update instead.
// We need no full-sized backing canvas, nor a data URL for the decoded JPEG.
function oneFrame(RFB, encodings) {
  return class extends RFB {
    _handleMessage() {
      try { super._handleMessage(); } catch { this.failed(); }
    }
    _resize(width, height) {
      if (!width || !height || width > 8192 || height > 8192 || width * height > 4096 * 2160) throw unavailable();
      this._fbWidth = width;
      this._fbHeight = height;
    }
    _sendEncodings() {
      RFB.messages.clientEncodings(this._sock, [encodings.encodingTight, encodings.pseudoEncodingQualityLevel0 + 6]);
    }
    _handleRect() {
      const { rects, encoding, x, y, width, height } = this._FBU;
      if (rects !== 1 || encoding !== encodings.encodingTight || x || y ||
          width !== this._fbWidth || height !== this._fbHeight) throw unavailable();
      if (!this._jpegStarted) {
        if (this._sock.rQwait("Tight control", 1)) return false;
        if (this._sock.rQpeek8() !== 0x90) throw unavailable();
        this._jpegStarted = true;
      }
      return this._decoders[encoding].decodeRect(x, y, width, height, this._sock, {
        imageRect: (_x, _y, w, h, type, bytes) => {
          if (type !== "image/jpeg" || !sameSize(bytes, w, h)) throw unavailable();
          this.still = new Blob([bytes], { type });
        },
      }, this._fbDepth);
    }
    _normalMsg() {
      if (!this._FBU.rects && this._sock.rQshift8() !== 0) throw unavailable();
      if (this._framebufferUpdate()) {
        if (!this.still) throw unavailable();
        this.ready(this.still, this._fbWidth, this._fbHeight);
      }
      return false;
    }
  };
}

/** The caller owns the returned canvas and discards it on selection, lock or
 * gateway change. An abort also closes a session that's still negotiating. */
export function loadDesktopPreview(device, { signal, gatewayId } = {}) {
  const id = device?.device_id;
  if (signal?.aborted || document.hidden) return Promise.reject(abortError());
  if (!id || !gatewayId || !device?.online || !device.desktop || device.self || device.revoked ||
      device.desktop_mac_permissions?.screen === false) return Promise.reject(unavailable());
  return new Promise((resolve, reject) => {
    const controller = new AbortController();
    let session, settled = false;
    const timer = setTimeout(() => finish(new Error("预览超时，请重试")), TIMEOUT);

    function disconnect() {
      const current = session;
      session = null;
      if (!current) return;
      current.still = null;
      current.removeEventListener("disconnect", failed);
      try { current.disconnect(); } catch { current._sock?.close(); }
    }
    function finish(error, canvas) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", cancel);
      controller.abort();
      disconnect();
      if (error) reject(error); else resolve(canvas);
    }
    function failed() { finish(unavailable()); }
    function cancel() { finish(abortError()); }
    function onVisibility() { if (document.hidden) cancel(); }
    signal?.addEventListener("abort", cancel, { once: true });
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", cancel);

    async function decode(still, width, height) {
      disconnect(); // stop the remote stream BEFORE decoding, including on decode failure
      const picture = await createImageBitmap(still);
      try {
        if (settled) return;
        if (picture.width !== width || picture.height !== height) throw unavailable();
        const scale = Math.min(960 / width, 540 / height, 1);
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(width * scale));
        canvas.height = Math.max(1, Math.round(height * scale));
        canvas.getContext("2d").drawImage(picture, 0, 0, canvas.width, canvas.height);
        finish(null, canvas);
      } finally { picture.close(); }
    }

    async function start() {
      const [prepared, { default: RFB }, { encodings }] = await Promise.all([
        fetchJSON(`/api/remote/devices/${encodeURIComponent(id)}/desktop/prepare?preview=1`,
          { method: "POST", quiet: true, keepCache: true, signal: controller.signal,
            headers: { "X-ANX-Gateway": gatewayId } }),
        import("/vendor/novnc/core/rfb.js"),
        import("/vendor/novnc/core/encodings.js"),
      ]);
      if (settled) return;
      if (prepared?.gateway_id !== gatewayId || prepared.device_id !== id) throw unavailable();
      const Viewer = oneFrame(RFB, encodings);
      const url = desktopSocketURL(id) + "?preview=1&gateway_id=" + encodeURIComponent(gatewayId);
      session = new Viewer(document.createElement("div"), url, { wsProtocols: ["binary"] });
      session.viewOnly = true;
      session.focusOnClick = false;
      session.resizeSession = false;
      session.failed = failed;
      session.ready = (...args) => decode(...args).catch(failed);
      session.addEventListener("disconnect", failed);
      session.addEventListener("credentialsrequired", failed);
      session.addEventListener("securityfailure", failed);
    }
    start().catch(failed);
  });
}
