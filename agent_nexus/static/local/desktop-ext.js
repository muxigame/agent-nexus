// The 远程桌面 viewer's side of the Agent Nexus RFB extension (ANX_EXT; the host is agent_nexus/vnc.py and
// desktop_clipboard.py, docs/design.md §22.6): the framing of the type-251 messages, what the viewer does
// with each message (hello, screens, clip, clip-ok / clip-error), the paste classification, the screen
// tabs, the bar's short status and the 在新窗口打开 window. No DOM and no /ui/ imports: node's tests load
// it as it is (tests/test_desktop_ext.cjs).
//
//   * Negotiation: the viewer lists ANX_EXT in SetEncodings (desktop-rfb.js); only then does the host send
//     extension messages, and only then may the viewer send them.
//   * Framing, both ways: u8 type 251, 3 bytes padding, u32 big-endian length, that many bytes of UTF-8
//     JSON (at most EXT_MAX; more is a protocol error).

/** 0xBEACB800 as a signed 32-bit int (vnc.ANX_EXT; the host also takes 0xBEAD0000, vnc.ANX_EXT_ALT) */
export const ANX_EXT = -1095976960;
export const EXT_TYPE = 251;
export const EXT_MAX = 24 * 1024 * 1024;
/** an image goes as image data up to this size (decoded); a larger one goes as a file */
export const IMAGE_MAX = 16 * 1024 * 1024;
/** how long a paste waits for the host's clip-ok before it gives up (then no key chord is sent) */
export const CLIP_TIMEOUT_MS = 20000;
/** a Ctrl/Cmd+V whose DOM paste event did not come by then is forwarded as the plain key chord */
export const PASTE_EVENT_MS = 300;
export const FEATURES = ["screens", "clip-text", "clip-image", "clip-files"];
/** the video features a host may offer in its hello's ``video`` list (vnc.VIDEO_FEATURES): "feedback" -- send
 *  it {"t":"fb"} reports; "yuv444" -- it takes {"t":"chroma","mode":"444"}. A host without the list (older)
 *  is sent neither. "kf": it takes {"t":"kf"} (a key frame now, throttled), so the decoder may skip deltas
 *  behind a backlog (SteadyH264Decoder.skipBacklog); "stats": it takes {"t":"stats"} (the fb report's
 *  newer name: this viewer keeps sending fb, which such a host takes too). */
export const VIDEO_FEATURES = ["feedback", "yuv444", "kf", "stats", "fence-join/1", "commit-gaps/1"];
/** how often the viewer reports to a host that takes feedback (ms) */
export const FEEDBACK_MS = 250;

const encoder = new TextEncoder();
const decoder = new TextDecoder();

/** One extension message as bytes on the wire (throws over EXT_MAX). */
export function encodeExt(message) {
  const body = encoder.encode(JSON.stringify(message));
  if (body.length > EXT_MAX) throw new Error(`extension message too large (${body.length} bytes)`);
  const out = new Uint8Array(8 + body.length);
  out[0] = EXT_TYPE;
  new DataView(out.buffer).setUint32(4, body.length);
  out.set(body, 8);
  return out;
}

/** Read one extension message off noVNC's receive queue (Websock: rQwait, rQskipBytes, rQshift32,
 *  rQshiftBytes), the type byte not yet taken: { wait: true } while it is incomplete (nothing taken),
 *  { error } for a protocol error, else { message } (null for a body that is not a JSON object). */
export function readExt(sock) {
  if (sock.rQwait("anx ext header", 8)) return { wait: true };
  sock.rQskipBytes(4);  // type + padding
  const length = sock.rQshift32();
  if (length > EXT_MAX) return { error: `extension message too large (${length} bytes)` };
  if (sock.rQwait("anx ext body", length, 8)) return { wait: true };
  const body = sock.rQshiftBytes(length, false);
  let message = null;
  try { message = JSON.parse(decoder.decode(body)); } catch { /* not JSON */ }
  return { message: message && typeof message === "object" && !Array.isArray(message) ? message : null };
}

/** What a host clip carries, normalised; null for something unusable. */
export function hostClip(message) {
  if (message.kind === "text") {
    if (message.omitted) return { kind: "text-omitted", bytes: Number(message.bytes) || 0 };
    return typeof message.text === "string" ? { kind: "text", text: message.text } : null;
  }
  if (message.kind === "image") {
    if (message.omitted) return { kind: "image-omitted", bytes: Number(message.bytes) || 0 };
    if (typeof message.data === "string" && message.data) return { kind: "image", mime: message.mime || "image/png", data: message.data };
    return null;
  }
  if (message.kind === "files" && Array.isArray(message.files)) {
    const files = message.files.filter((f) => f && typeof f.path === "string")
      .map((f) => ({ path: f.path, name: String(f.name || baseName(f.path)), size: Number(f.size) || 0, dir: Boolean(f.dir) }));
    return files.length ? { kind: "files", files } : null;
  }
  return null;
}

/** The extension's state on one connection. ``receive(message)`` returns what the page does:
 *    { do: "hello" }                       features / clip_dir / host_os are known (state.hello)
 *    { do: "screens" }                     the monitors and the current one changed (state.screens, .current)
 *    { send: {...} }                       an extension message to send (the screen asked for, when the
 *                                          host started on another one: an older core that dropped ?screen=)
 *    { do: "clip-done", id, ok, error }    the host's answer to a paste
 *    { do: "host-clip", clip }             something was copied on the host (hostClip)
 *  ``want``: the monitor this connection asked for (?screen=), or null. */
export class ExtState {
  constructor(want = null) {
    this.want = Number.isInteger(want) ? want : null;
    this.hello = null;
    this.screens = [];
    this.current = null;
    this.asked = false;
  }

  has(feature) { return Boolean(this.hello?.features.has(feature)); }

  receive(message) {
    switch (message?.t) {
      case "hello": {
        const features = new Set((Array.isArray(message.features) ? message.features : []).filter((f) => FEATURES.includes(f)));
        const clipDir = typeof message.clip_dir === "string" && message.clip_dir ? message.clip_dir : "";
        if (!clipDir) features.delete("clip-files");  // nowhere to upload to
        for (const f of Array.isArray(message.video) ? message.video : []) if (VIDEO_FEATURES.includes(f)) features.add(f);
        // lane_ws: the local core runs the UDP lane for this session and serves its frames on a video socket
        // of their own (agent_nexus/desktop_video.py, desktop-video.js); added by the core, not the host
        const laneWs = typeof message.lane_ws === "string" && /^[A-Za-z0-9_-]{8,64}$/.test(message.lane_ws) ? message.lane_ws : "";
        this.hello = { v: Number(message.v) || 1, features, clipDir, hostOs: String(message.host_os || ""), laneWs,
          virtualScreen: Boolean(message.virtual_screen) };
        return [{ do: "hello" }];
      }
      case "chroma": return [{ do: "chroma", mode: message.mode === "444" ? "444" : "420" }];
      case "screens": {
        if (!Array.isArray(message.screens)) return [];
        this.screens = message.screens.filter((s) => s && Number.isInteger(s.index)).map((s) => ({
          index: s.index, name: String(s.name || `显示器 ${s.index + 1}`), width: Number(s.width) || 0, height: Number(s.height) || 0,
          left: Number(s.left) || 0, top: Number(s.top) || 0, primary: Boolean(s.primary), scale: Number(s.scale) || 1,
        })).sort((a, b) => a.index - b.index);
        this.current = Number.isInteger(message.current) ? message.current : null;
        const actions = [{ do: "screens" }];
        if (!this.asked && this.want !== null && this.want !== this.current && this.screens.some((s) => s.index === this.want)) {
          this.asked = true;
          actions.push({ send: { t: "screen", index: this.want } });
        }
        return actions;
      }
      case "screen-add-result":
        return [{ do: "screen-add-result", ok: Boolean(message.ok),
          index: Number.isInteger(message.index) ? message.index : null, error: String(message.error || "") }];
      case "clip-ok": return [{ do: "clip-done", id: message.id, ok: true, error: "" }];
      case "clip-error": return [{ do: "clip-done", id: message.id, ok: false, error: String(message.error || "主机没有说明原因") }];
      case "clip": {
        const clip = hostClip(message);
        return clip ? [{ do: "host-clip", clip }] : [];
      }
      default: return [];
    }
  }
}

/** The {"t":"fb"} report for the host (vnc.Feedback): the decoder's window (SteadyH264Decoder.feedbackWindow:
 *  q, dec, drop, skip, fps), the render queue's length (rq) and the bytes a second received since the last
 *  report (rx, from the socket's byte count). ``last``: { bytes, at } of the previous report (null at first). */
export function feedbackMessage(window, renderQueue, bytes, now, last) {
  const seconds = last ? (now - last.at) / 1000 : 0;
  const rx = seconds > 0 ? Math.max(0, Math.round((bytes - last.bytes) / seconds)) : 0;
  const n = (v) => (Number.isFinite(v) && v >= 0 ? v : 0);
  return { t: "fb", rx, q: n(window?.q), rq: n(renderQueue), dec: n(window?.dec), drop: n(window?.drop), skip: n(window?.skip), fps: n(window?.fps) };
}

/** The chroma to ask the host for now ({"t":"chroma","mode":...}), or null for nothing to send. ``want``: the
 *  文字锐利 switch; ``decodes``: this browser decodes High 4:4:4 at the picture's size (null: not probed
 *  yet); ``offered``: the host's hello offers "yuv444"; ``asked``: "444" was sent on this connection and not
 *  taken back. 4:4:4 once when wanted and decodable; 4:2:0 whenever it was asked and is no longer wanted --
 *  whether or not the host has answered yet (an answer still on its way must not leave the host at 4:4:4). */
export function chromaRequest({ want, decodes, offered, asked }) {
  if (!offered) return null;
  if (want && decodes === true) return asked ? null : "444";
  return asked ? "420" : null;
}

/** The codec string to probe High 4:4:4 decoding with at ``width`` x ``height``: level 5.1 up to 4096x2304
 *  (36864 macroblocks), level 6 above. */
export function h264444Codec(width, height) {
  const blocks = Math.ceil((width || 0) / 16) * Math.ceil((height || 0) / 16);
  return blocks > 36864 ? "avc1.f4003c" : "avc1.f40033";
}

/** The screen tabs: one per monitor in the OS's order ("屏幕 1", "屏幕 2"…), the current one active; none
 *  for a single monitor. ``pending``: the monitor just clicked, shown active until the host answers. */
export function screenTabs(screens, current, pending = null) {
  if (!Array.isArray(screens) || screens.length < 2) return [];
  const active = pending ?? current;
  return screens.map((s) => ({
    index: s.index,
    label: `屏幕 ${s.index + 1}`,
    title: `${s.name} · ${s.width}×${s.height}${s.primary ? " · 主显示器" : ""}${s.scale && s.scale !== 1 ? ` · 缩放 ${Math.round(s.scale * 100)}%` : ""}`,
    active: s.index === active,
    primary: s.primary,
  }));
}

/** Whether a tab dragged to (x, y) was pulled out of the bar's rectangle (by more than ``margin``). */
export function draggedOut(rect, x, y, margin = 24) {
  return x < rect.left - margin || x > rect.right + margin || y < rect.top - margin || y > rect.bottom + margin;
}

/** The page's URL for one monitor in a window of its own (#/desktop/<id>?screen=n&solo=1). */
export function soloURL(href, deviceId, index) {
  const base = String(href).split("#")[0];
  return `${base}#/desktop/${encodeURIComponent(deviceId)}?screen=${index}&solo=1`;
}

/** window.open's features for a monitor: its aspect ratio, within ``avail`` (the viewer's screen), plus
 *  the slim bar. */
export function soloFeatures(screen, avail = { width: 1920, height: 1080 }, bar = 40) {
  const aspect = screen?.width > 0 && screen?.height > 0 ? screen.width / screen.height : 16 / 9;
  let width = Math.min(1280, Math.round((avail.width || 1920) * 0.8));
  let height = Math.round(width / aspect) + bar;
  const maxHeight = Math.round((avail.height || 1080) * 0.85);
  if (height > maxHeight) {
    height = maxHeight;
    width = Math.round((height - bar) * aspect);
  }
  width = Math.max(480, width);
  height = Math.max(320, height);
  return `popup=yes,width=${width},height=${height}`;
}

/** The bar's status, a few characters (the tooltip has the rest):
 *  connecting "连接中…", reconnecting "重连中…", online "直连 · 60fps" / "中转 · 静止", else the label. */
export function shortStatus({ state, relayed = null, fps = null, label = "" }) {
  if (state === "connecting") return label || "连接中…";
  if (state === "reconnecting") return "重连中…";
  if (state === "online") {
    const route = relayed === null ? "已连接" : relayed ? "中转" : "直连";
    if (fps === null || fps === undefined) return route;
    return `${route} · ${fps > 0 ? `${fps}fps` : "静止"}`;
  }
  return label;
}

const IMAGE_TYPES = ["image/png", "image/jpeg"];

/** What a local paste sends ({ text, files: [{ name, type, size }] } from the DOM's clipboardData):
 *    { kind: "files", files }  any file that is not one png / jpeg image (uploaded to clip_dir first)
 *    { kind: "text", text }    plain text (a copy from a document also carries its picture: the text wins)
 *    { kind: "image", file }   one png / jpeg image up to IMAGE_MAX (a screenshot, 复制图片)
 *    null                      nothing usable: the key chord goes as it is
 *  ``features``: the host's (ExtState.has). */
export function classifyPaste({ text = "", files = [] }, has = () => true) {
  const images = files.filter((f) => IMAGE_TYPES.includes(f.type) && f.size <= IMAGE_MAX);
  const others = files.filter((f) => !images.includes(f));
  if (files.length && (others.length || images.length > 1)) return has("clip-files") ? { kind: "files", files } : null;
  if (text && has("clip-text")) return { kind: "text", text };
  if (images.length === 1) {
    if (has("clip-image")) return { kind: "image", file: images[0] };
    return has("clip-files") ? { kind: "files", files: images } : null;
  }
  return null;
}

/** Where an uploaded file landed: the upload's answer, else clip_dir + name in the host's separator. */
export function clipPath(clipDir, name, answer, hostOs = "") {
  if (answer && typeof answer.path === "string" && answer.path) return answer.path;
  const sep = hostOs === "windows" ? "\\" : "/";
  return clipDir.replace(/[\\/]+$/, "") + sep + name;
}

/** The host's paste chord as [keysym, code] pairs: Cmd+V on a Mac host, else Ctrl+V. */
export function pasteChord(hostOs) {
  return hostOs === "darwin" ? [[0xFFEB, "MetaLeft"], [0x0076, "KeyV"]] : [[0xFFE3, "ControlLeft"], [0x0076, "KeyV"]];
}

/** Ctrl/Cmd+V (with or without Shift), not with Alt. */
export function isPasteKey(event) {
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return false;
  return event.code === "KeyV" || String(event.key || "").toLowerCase() === "v";
}

/** The chip for files copied on the host: "远程复制了 3 个文件 · 下载" (a folder counts as a file here). */
export function filesChipText(files) {
  return `远程复制了 ${files.length} 个文件 · 下载`;
}

export function baseName(path) {
  return String(path).split(/[\\/]/).filter(Boolean).pop() || String(path);
}

/** base64 <-> bytes, in chunks (an image is up to 16 MiB). */
export function bytesToBase64(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}
export function base64ToBytes(text) {
  const binary = atob(text);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

/** Pastes waiting for the host's answer, by id: ``wait(id)`` resolves { ok, error } on clip-ok /
 *  clip-error, or { ok: false, error: "超时" } after ``timeout`` ms; ``fail(error)`` settles them all (the
 *  connection went away). */
export class PendingClips {
  constructor(timeout = CLIP_TIMEOUT_MS, timers = { setTimeout: (run, ms) => setTimeout(run, ms), clearTimeout: (timer) => clearTimeout(timer) }) {
    this.timeout = timeout;
    this.timers = timers;
    this.next = 1;
    this.waiting = new Map();
  }

  id() { return this.next++; }

  wait(id) {
    return new Promise((resolve) => {
      const timer = this.timers.setTimeout(() => this.settle(id, false, "主机没有及时回应"), this.timeout);
      this.waiting.set(id, { resolve, timer });
    });
  }

  settle(id, ok, error = "") {
    const entry = this.waiting.get(id);
    if (!entry) return false;
    this.waiting.delete(id);
    this.timers.clearTimeout(entry.timer);
    entry.resolve({ ok, error });
    return true;
  }

  fail(error) {
    for (const id of [...this.waiting.keys()]) this.settle(id, false, error);
  }
}
