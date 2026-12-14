// The 远程桌面 viewer's video socket: the UDP lane's frames (agent_nexus/lane.py) straight from the local
// core (agent_nexus/desktop_video.py), beside the RFB socket, decoded by our steady decoder
// (desktop-h264.js SteadyH264Decoder) and drawn newest first -- never through noVNC's render queue.
//
//   * Negotiation: the core puts "lane_ws": <sid> into the host's extension hello when it runs a lane for the
//     session (desktop-ext.js ExtState keeps it as hello.laneWs). The page opens the socket only then, and
//     only when this browser decodes H.264 (canDecodeH264); otherwise -- and whenever the socket closes --
//     the frames keep coming inline in the RFB stream, as before.
//   * One binary message per access unit: u8 ver (1), u8 flags (1 key, 2 reset), u32 frame_no, u32 cap_ts,
//     u16 width, u16 height, then the AU (desktop_video.pack). {"t":"kf"} goes back as text (the lane's PLI).
//   * Newest-frame slot: a decoded picture waits in one slot per screen for the next animation frame; a newer
//     one replaces it (the older is closed, counted as skipped), so a burst never replays.
// No DOM and no /ui/ imports: node's tests load it with a mocked VideoDecoder (tests/desktop_video.test.cjs).
import { SteadyH264Decoder } from "./desktop-h264.js";

export const VIDEO_VERSION = 1;
export const HEADER_BYTES = 14;
export const F_KEY = 1;
export const F_RESET = 2;
/** a size mismatch asks for a key frame at most this often (the core and the lane throttle too) */
export const KF_GAP_MS = 300;
/** lane pictures drawn within this long make the lane the active source (feedback, the stats overlay) */
export const ACTIVE_MS = 1000;

/** One video message -> { key, reset, frame, capTs, width, height, au } (au: a view, no copy), or null. */
export function parseVideoMessage(data) {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  if (bytes.length < HEADER_BYTES) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (view.getUint8(0) !== VIDEO_VERSION) return null;
  const flags = view.getUint8(1);
  return {
    key: (flags & F_KEY) !== 0,
    reset: (flags & F_RESET) !== 0,
    frame: view.getUint32(2),
    capTs: view.getUint32(6),
    width: view.getUint16(10),
    height: view.getUint16(12),
    au: bytes.subarray(HEADER_BYTES),
  };
}

/** The video socket's URL (web.py remote_desktop_video). */
export function videoSocketURL(deviceId, sid, loc = location) {
  const scheme = loc.protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${loc.host}/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/video?sid=${encodeURIComponent(sid)}`;
}

/** The sid to open the video socket with, or "" to keep the video inline: the core offered it (hello.laneWs)
 *  and this browser decodes H.264 (``h264``: the page's canDecodeH264 / jpegOnly result) with WebCodecs. */
export function laneVideoSid(hello, h264, hasDecoder = typeof window !== "undefined" && "VideoDecoder" in window) {
  const sid = hello?.laneWs;
  return typeof sid === "string" && sid && h264 === true && hasDecoder ? sid : "";
}

/** The lane's pictures: ``receive(bytes)`` for each message, drawing on the next animation frame.
 *    api: { Parser, VideoDecoder, EncodedVideoChunk } (noVNC's H264Parser and WebCodecs)
 *    draw(frame, width, height) -> bool: put the picture on the screen (false: not now, it stays in the slot)
 *    size() -> [width, height]: the framebuffer's size (a picture of another size waits for a key frame)
 *    keyFrame(): ask for a key frame ({"t":"kf"} on the socket)
 *    raf(run): requestAnimationFrame; now(): performance.now */
export class LaneVideo {
  constructor({ api, draw, size = () => null, keyFrame = () => {}, raf = (run) => requestAnimationFrame(run),
    now = () => performance.now(), events = {} }) {
    this.draw = draw;
    this.size = size;
    this.keyFrame = keyFrame;
    this.raf = raf;
    this.now = now;
    this.decoder = new SteadyH264Decoder(api, {
      keyFrame: () => this.askKey(true),
      backlog: () => this.askKey(true),
      software: () => events.software?.(),
      giveUp: () => events.giveUp?.(),
    }, now);
    this.decoder.skipBacklog = true;  // behind: deltas skipped to the next key frame, asked for at once
    this.slot = null;
    this.scheduled = false;
    this.awaitKey = true;
    this.keyAsked = -1e9;
    this.closed = false;
    this.received = 0;
    this.bytes = 0;
    this.drawn = 0;
    this.skipped = 0;
    this.mismatched = 0;
    this.lastDrawn = null;
    this.lastCapTs = null;
  }

  askKey(force = false) {
    const now = this.now();
    if (!force && now - this.keyAsked < KF_GAP_MS) return;
    this.keyAsked = now;
    try { this.keyFrame(); } catch { /* closing */ }
  }

  /** The lane pictures are the screen's source now (one drawn within ACTIVE_MS). */
  active() { return this.lastDrawn !== null && this.now() - this.lastDrawn < ACTIVE_MS; }

  /** One message off the socket (an ArrayBuffer or bytes). -> false for one that is not a video message. */
  receive(data) {
    if (this.closed) return false;
    const message = parseVideoMessage(data);
    if (!message) return false;
    this.received++;
    this.bytes += message.au.length + HEADER_BYTES;
    const size = this.size();
    if (Array.isArray(size) && size[0] > 0 && (size[0] !== message.width || size[1] !== message.height)) {
      // the framebuffer has another size (the RFB stream's resize not here yet, or a stale picture): wait for
      // a key frame at the right size
      this.mismatched++;
      this.awaitKey = true;
      this.askKey();
      return true;
    }
    if (message.key) this.awaitKey = false;
    else if (this.awaitKey) { this.askKey(); return true; }
    const context = this.decoder.context(0, 0, message.width, message.height, message.reset);
    this.decoder.received++;
    this.decoder.bytes += message.au.length;
    const picture = context.decode(message.au);
    if (picture !== null) picture.promise.then(() => this.ready(picture, message));
    return true;
  }

  /** A picture came out of the decoder: into the slot (replacing an older one not drawn yet). */
  ready(picture, message) {
    if (this.closed || picture.blank) { if (this.closed) this.closeFrame(picture.frame); return; }
    if (this.slot) {
      this.closeFrame(this.slot.frame);
      this.skipped++;
      this.decoder.skipped++;
    }
    this.slot = { frame: picture.frame, width: message.width, height: message.height, capTs: message.capTs };
    this.schedule();
  }

  schedule() {
    if (this.scheduled || this.closed) return;
    this.scheduled = true;
    this.raf(() => this.paint());
  }

  paint() {
    this.scheduled = false;
    const slot = this.slot;
    if (!slot || this.closed) return;
    let done = false;
    try { done = this.draw(slot.frame, slot.width, slot.height) !== false; } catch (error) {
      console.warn("remote desktop: drawing a lane picture", error);
      done = true;
    }
    if (!done) { this.schedule(); return; }  // the screen is busy (noVNC still drawing): the next frame
    this.slot = null;
    this.closeFrame(slot.frame);
    this.drawn++;
    this.lastDrawn = this.now();
    this.lastCapTs = slot.capTs;
  }

  closeFrame(frame) {
    try { frame?.close?.(); } catch { /* closed */ }
  }

  /** The video went inline again (an H.264 rectangle in the RFB stream): an undrawn lane picture is stale,
   *  and the next lane frame used is a key frame. */
  reset() {
    if (this.slot) { this.closeFrame(this.slot.frame); this.slot = null; }
    this.awaitKey = true;
    this.lastDrawn = null;
  }

  /** The host's feedback window (desktop-ext.js feedbackMessage) while the lane is the source. */
  feedbackWindow() { return this.decoder.feedbackWindow(); }

  /** Pictures waiting: in the decoder, plus one in the slot (the feedback's render queue). */
  renderQueue() { return this.slot ? 1 : 0; }

  watch() { this.decoder.watch(); }

  close() {
    this.closed = true;
    if (this.slot) { this.closeFrame(this.slot.frame); this.slot = null; }
    this.decoder.close();
  }
}

/** Open the video socket: ``LaneVideo`` fed by it, {"t":"kf"} sent on it. ``onClose()`` when it closes (the
 *  video is inline again by then: the core moves the frames back into the RFB stream); ``onBytes(n)`` for
 *  each message (the page's byte count and its liveness clock). -> { video, socket, close() }. */
export function openLaneVideo(url, options, { WebSocket: Socket = globalThis.WebSocket, onClose = () => {}, onBytes = () => {} } = {}) {
  let socket = null;
  let closing = false;
  const video = new LaneVideo({
    ...options,
    keyFrame: () => { if (socket && socket.readyState === 1) socket.send(JSON.stringify({ t: "kf" })); },
  });
  socket = new Socket(url);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (event) => {
    if (typeof event.data === "string") return;
    onBytes(event.data?.byteLength || 0);
    video.receive(event.data);
  };
  socket.onclose = () => {
    video.close();
    if (!closing) onClose();
  };
  return {
    video,
    socket,
    close() {
      closing = true;
      video.close();
      try { socket.close(); } catch { /* closed */ }
    },
  };
}
