// The client's 远程桌面: noVNC over the P2P tunnel to another device's built-in VNC (agent_nexus/vnc.py).
// One view of a window of remote tabs (ui/tab-window.js), which has the bar, the strip and the dragging: here are the
// remote screen, a few words of status and the 控制中心 button, which holds every control (画质, 帧率, view, the
// connection's details, 重连). A dropped connection reconnects by itself; a host that refuses
// (4404 + "code:<x>", e.g. a Mac without the screen-recording permission) gets its guidance and a 重试 button
// instead (desktop-protocol.js).
//
// The Agent Nexus extension (desktop-ext.js, docs/design.md §22.6) brings the host's monitors and its clipboard: a tab
// per monitor, all on this view's one connection (switching sends {"t":"screen"} -- no second punch; a reconnect
// asks for that monitor with ?screen=). A monitor's tab moved to another window gets a view of its own there. Ctrl/Cmd+V on the
// remote screen first puts this machine's clipboard (text, an image, files uploaded into the host's
// clip_dir) on the host's, then sends the paste chord; a copy on the host lands in this clipboard, or as a
// 下载 chip for files.
import { desktopTransfers } from "/local/desktop-transfers.js";
import { tabWindow } from "/ui/tab-window.js";
import { viewerLink } from "/ui/viewer-window.js";
import { el, mount, icon, fetchJSON, cachedJSON, toast, pill } from "/ui/ui.js";
import { BETTER, CODEC_NAMES, commonCodecs, decoding, wantedCodecs } from "/local/desktop-codecs.js";
import { InlineCommitGaps } from "/local/desktop-commit-gaps.js";
import { ENCODING_H264, armFirstPicture, withH264 } from "/local/desktop-rfb.js";
import { factChips, hearRow, keySelect, volumeRow, wheelSelects } from "/local/desktop-controls.js";
import { HostPads, padName, rumble } from "/local/desktop-pads.js";
import { DesktopSound, soundPlays } from "/local/desktop-sound.js";
import { ENDED, GATEWAY_AWAY, LIVE_SHOWN, closeOutcome, connectionFacts, displayDecoder, effectiveFps, fpsChoices, fpsTitle, hostLimit, linkStuck, liveFacts, macPermissionGaps, macPermissionText, STUCK_MS } from "/local/desktop-protocol.js";
import { ExtState, FEEDBACK_MS, PASTE_EVENT_MS, PendingClips, base64ToBytes, bytesToBase64, chromaRequest, classifyPaste, clipPath,
  feedbackMessage, filesChipText, h264444Codec, isPasteKey, pasteChord, shortStatus } from "/local/desktop-ext.js";
import { NativeDecoder, NativePicture, newId, pictureApp } from "/local/desktop-native.js";
import { laneVideoSid, openLaneVideo, videoSocketURL } from "/local/desktop-video.js";
/** how often the page asks the host for the round-trip time, and the core for the route in use (ms) */
const PING_MS = 2000;
const ROUTE_POLL_MS = 2000;

export { ENCODING_H264 };
/** the quality levels offered (noVNC 0..9; the server maps them to a bit-rate ceiling and a size) */
export const QUALITIES = [
  [8, "自动", "清晰优先：原始分辨率（2560×1600 以内），码率随网速自动升降（最高 30 Mbps）；更大的屏幕缩到约 1600p"],
  [9, "原画", "原始分辨率、码率最高 50 Mbps（需要好网络）"],
  [6, "均衡", "码率上限 8 Mbps"],
  [3, "省流", "码率上限 4 Mbps"],
  [1, "极省", "码率上限 2 Mbps，适合很差的网络"],
];
const DEFAULT_QUALITY = 8;
const RECONNECT_DELAYS = [1000, 2000, 4000, 8000, 15000];

/** WebCodecs can decode H.264 here (hardware where the GPU allows). noVNC's own probe also
 *  decodes a tiny test frame, which Windows' hardware decoders often refuse -- and then every
 *  session fell back to JPEG -- so the configuration check is what decides. */
export async function canDecodeH264() {
  if (!("VideoDecoder" in window)) return "";
  for (const hardwareAcceleration of ["prefer-hardware", "no-preference"]) {
    try {
      const result = await VideoDecoder.isConfigSupported({ codec: "avc1.42401f", codedWidth: 1920, codedHeight: 1080,
        optimizeForLatency: true, hardwareAcceleration });
      if (result.supported) return hardwareAcceleration === "prefer-hardware" ? "hardware" : "software";
    } catch { /* try the next */ }
  }
  return "";
}

/** WebCodecs can decode H.264 High 4:4:4 Predictive (profile_idc 244: "avc1.f4...") here -- full-color text
 *  for 文字锐利 (4:4:4); usually only in software. Probed at the picture's own size (at least 2560x1600). A yes is not a promise: a 4:4:4 stream that then fails goes back to 4:2:0 (desktop.js giveUp). */
export async function canDecodeH264444(width = 2560, height = 1600) {
  if (!("VideoDecoder" in window)) return false;
  for (const hardwareAcceleration of ["no-preference", "prefer-software"]) {
    try {
      const result = await VideoDecoder.isConfigSupported({ codec: h264444Codec(width, height), codedWidth: width, codedHeight: height,
        optimizeForLatency: true, hardwareAcceleration });
      if (result.supported) return true;
    } catch { /* try the next */ }
  }
  return false;
}

let novnc = null;
/** noVNC's RFB (57 small modules: once per window; the shell preloads them while idle). */
export function loadNoVNC() {
  if (!novnc) {
    novnc = Promise.all([import("/vendor/novnc/core/rfb.js"), import("/vendor/novnc/core/decoders/h264.js")])
      .then(([rfb, h264]) => withH264(rfb.default, h264.H264Parser));
    novnc.catch(() => { novnc = null; });
  }
  return novnc;
}

/** The desktop socket; ``screen``: the host's monitor to show. ``socket``: what the prepare call answered, the port
 *  and the token of the remote desktop process (desktop_part.py). Without one the console itself has the socket:
 *  an independent network's device, a device card's picture. ``picture``: the sid of the app's socket for the pictures. */
export function desktopSocketURL(deviceId, loc = location, screen = null, socket = null, picture = "") {
  const scheme = loc.protocol === "https:" ? "wss" : "ws";
  const params = new URLSearchParams();
  if (socket) params.set("token", socket.token);
  if (Number.isInteger(screen) && screen >= 0) params.set("screen", String(screen));
  if (picture) params.set("picture", picture);
  const query = params.size ? `?${params}` : "";
  return socket ? `${scheme}://${loc.hostname}:${socket.port}/desktop/ws${query}`
    : `${scheme}://${loc.host}/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/ws${query}`;
}

const prefKey = (deviceId) => `anx.desktop.${deviceId}`;
function loadPrefs(deviceId) {
  try { return JSON.parse(localStorage.getItem(prefKey(deviceId)) || "{}") || {}; } catch { return {}; }
}
function savePrefs(deviceId, prefs) {
  try { localStorage.setItem(prefKey(deviceId), JSON.stringify(prefs)); } catch { /* private mode */ }
}

/** Why this device's desktop cannot open, from the device list ("" = it can). */
function refusal(list, device) {
  if (list.lock?.locked) return "这台设备已锁定，解锁后才能操作其他设备（右上角的锁）";
  if (!device) return "没有这台设备";
  if (!device.online) return `${device.display_name} 现在不在线`;
  if (!device.desktop) return `${device.display_name} 没有可共享的桌面，或客户端低于 0.5.0`;
  return "";
}

/** a hidden desktop stops streaming after this long; it reconnects when its tab is shown again */
const SLEEP_MS = 30000;

/** The desktop kind of a tab window. ``onReady(device, "desktop", gateway)``: the first picture is there. */
export function desktopKind({ onReady = null, passive = false } = {}) {
  const kind = (spec, tab, win) => desktopView(spec, tab, win, { onReady, passive });
  /** The + menu's part: this device's desktop, when it shares one and no tab here shows it. */
  kind.menu = ({ device, gateway, name, os }, win) => {
    const known = (cachedJSON(catalogOf(device))?.devices || []).find((d) => d.device_id === device);
    if (!known?.desktop || win.hasView("desktop", device, gateway)) return [];
    return [{ label: "远程桌面", icon: "monitor", run: () => win.open({ kind: "desktop", device, gateway, name, os }) }];
  };
  return kind;
}

const catalogOf = (deviceId) => (deviceId.startsWith("peer.") ? `/api/peer-network/device/${encodeURIComponent(deviceId)}` : "/api/devices");

/** A desktop inside a console page (``#/desktop/<device>``). */
export async function desktopPage(ctx, { params, query, passive = false }) {
  const { page, shell: appShell } = ctx;
  const back = params.device.startsWith("peer.") ? { label: "独立组网", href: "#/network" } : { label: "设备", href: "#/devices" };
  if (window.__ANX_DESKTOP__ && !passive) {  // the app draws the picture in windows of their own
    viewerLink("desktop", params.device, ctx.gatewayId || "").open();
    location.replace(back.href);
    return;
  }
  appShell.setTitle("远程桌面", [back]);
  page.classList.add("wide", "tabwin-page");
  const win = tabWindow(page, { embedded: true, movable: !passive, onEmpty: () => { location.hash = back.href; },
    kinds: { desktop: desktopKind({ passive }) } });
  ctx.onLeave(() => { win.dispose(); page.classList.remove("wide", "tabwin-page"); });
  const screen = /^\d{1,2}$/.test(query?.get?.("screen") || "") ? Number(query.get("screen")) : undefined;
  win.open({ kind: "desktop", device: params.device, gateway: ctx.gatewayId || "", screen });
}

/** The view draws at once and connects as soon as the tunnel is prepared: the device list (a
 *  gateway round trip) is checked meanwhile instead of first. */
function desktopView(spec, firstTab, win, { onReady, passive }) {
  const deviceId = spec.device;
  const gateway = spec.gateway || "";
  const prepareURL = `/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/${passive ? "passive/" : ""}prepare`;
  const askedScreen = Number.isInteger(spec.screen) ? spec.screen : null;
  const peer = deviceId.startsWith("peer.");
  const deviceCatalog = catalogOf(deviceId);

  const findDevice = (list) => (list?.devices || []).find((d) => d.device_id === deviceId) || null;
  let device = findDevice(cachedJSON(deviceCatalog));
  const filesBase = `/api/remote/devices/${encodeURIComponent(deviceId)}/files`;
  // the tunnel (and the socket's ticket) is prepared while the page loads, not after it
  const requests = new AbortController();
  let preparing = peer ? null : fetchJSON(prepareURL,
    { method: "POST", quiet: true, keepCache: true, signal: requests.signal,
      headers: gateway ? { "X-ANX-Gateway": gateway } : {} })
    .catch((error) => ({ failed: error }));
  /** the desktop app, which draws the picture itself, or null: this browser does */
  const app = pictureApp();
  const h264Check = app ? Promise.resolve(app.decodes.h264 || "software") : canDecodeH264();
  const prefs = { quality: DEFAULT_QUALITY, fps: 0, fit: true, ...loadPrefs(deviceId) };
  /** HEVC and AV1: what this browser decodes, and what the host encodes; those whose pictures failed here */
  const decodes = {};
  let encodes = [];
  const unfit = new Set();
  /** 文字锐利 (4:4:4): asked only when this browser decodes it (canDecodeH264444) and the host offers it */
  let decode444 = null;
  /** 自动 (8) needs a device of this release (desktop/2: flow control, adaptive rate, scaling); an older
   *  one would take 8 as a fixed 14 Mbps at full size, so it gets 均衡 (6), as the old viewer sent. */
  const sentQuality = () => (prefs.quality === DEFAULT_QUALITY && !device?.desktop_auto ? 6 : prefs.quality);
  let failed = false;
  let leaving = false;
  fetchJSON(deviceCatalog, { quiet: true }).then((list) => {
    if (leaving || requests.signal.aborted) return;
    device = findDevice(list) || device;
    drawTabs();
    if (rfb) rfb.qualityLevel = sentQuality();
    drawFps();
    drawPermissions();
    const why = refusal(list, findDevice(list));
    if (why && !connected) fail(why);
  }, () => { /* the connection says what is wrong */ });

  /** This device cannot show its desktop (from the device list): the reason, and 重试. */
  function fail(why) {
    if (failed) return;
    stop();
    failed = true;
    setStatus("error", "无法连接");
    showOverlay(why, { busy: false, action: retryButton("重试") });
  }
  const retryButton = (label) => el("button", { class: "btn btn-primary", type: "button",
    onclick: () => { failed = leaving = false; attempts = 0; connect(); } }, icon("refresh-cw", { size: 14 }), label);

  let h264 = false;
  let hardware = false;  // this browser has a hardware H.264 decoder (canDecodeH264)
  let jpegOnly = false;  // H.264 gave up on this page: JPEG from now on
  let connected = false;
  let rfb = null;
  const transfers = desktopTransfers((session) => !passive && !leaving && connected && session === rfb);
  let attempts = 0;
  let gatewayAway = "";  // what the page waits for while the link to the gateway is away
  /** each connect() takes a number; one that a newer call overtook stops at its next step */
  let connecting = 0;
  let retryTimer = null;
  let statsTimer = null;
  /** the UDP lane's video socket on the current connection (desktop-video.js openLaneVideo), or null: inline */
  let laneVideo = null;
  /** the extension on the current connection (desktop-ext.js): hello, the monitors */
  let ext = new ExtState(null);
  /** the monitor to show: the one asked for (?screen=), else the last one on this device; null = the host's main one */
  let screenIndex = askedScreen ?? (Number.isInteger(prefs.screen) ? prefs.screen : null);
  /** a tab clicked, until the host's screens message says it switched */
  let pendingScreen = null;
  const pending = new PendingClips();
  /** the route ({ relayed, tunnel }) and the live numbers, for the status and 控制中心's details */
  let link = null;
  let liveFps = null;
  let liveBits = null;
  let rtt = null;
  /** the drawing decoder's last second (SteadyH264Decoder.takeWindow) */
  let decodeWindow = null;
  let statusState = "connecting";
  let statusLabel = "连接中…";

  // -- the bar's right side: status, 控制中心
  const status = el("span", { class: "tw-status" });
  /** the state for a screen reader, said once per change (the bar's pill repaints every second with the fps) */
  const statusLive = el("span", { class: "sr-only", "aria-live": "polite" });
  /** a Mac without 辅助功能 streams but takes no input (vnc_mac): say so in the bar, from the device list */
  const permTag = el("span", { class: "desktop-chip is-warn", hidden: true });
  function drawPermissions() {
    const gaps = macPermissionGaps(device);
    permTag.hidden = !gaps.length;
    permTag.textContent = gaps.some((g) => g.kind === "screen") ? "未授权录屏" : "只能查看";
    permTag.title = macPermissionText(gaps);
  }
  drawPermissions();

  // 画质 / 帧率: their rows in 控制中心 carry the words, so the options are short
  const fpsLabel = (v) => {
    const limit = hostLimit(device);
    return (v ? `${v} fps` : "自动") + (limit && v > limit ? `（主机上限 ${limit}）` : "");
  };
  const quality = el("select", { class: "desktop-select", "aria-label": "画质",
    onchange: () => {
      prefs.quality = Number(quality.value);
      savePrefs(deviceId, prefs);
      if (rfb) rfb.qualityLevel = sentQuality();
      quality.title = QUALITIES.find(([v]) => v === prefs.quality)?.[2] || "画质";
    } },
  QUALITIES.map(([v, label, hint]) => el("option", { value: v, selected: v === prefs.quality, title: hint }, label)));
  quality.title = QUALITIES.find(([v]) => v === prefs.quality)?.[2] || "画质";
  /** 帧率: kept per device like 画质; 90+ only for a desktop/3 host (an older one stays at 60 and is
   *  sent nothing). A change goes out at once (rfb.anxSetFps -> SetEncodings), no reconnect. */
  const fpsSelect = el("select", { class: "desktop-select", "aria-label": "帧率",
    onchange: () => {
      prefs.fps = Number(fpsSelect.value);
      savePrefs(deviceId, prefs);
      drawFps();
    } });
  function drawFps() {
    const shown = effectiveFps(prefs.fps, device);
    const choices = fpsChoices(device);
    const key = `${choices.join(",")}/${hostLimit(device)}`;
    if (fpsSelect.dataset.choices !== key) {
      fpsSelect.dataset.choices = key;
      mount(fpsSelect, choices.map((v) => el("option", { value: v }, fpsLabel(v))));
    }
    fpsSelect.value = String(choices.includes(shown) ? shown : 0);
    fpsSelect.title = fpsTitle(shown, device);  // with 主机上限 N fps (device.desktop_hz) when it applies
    rfb?.anxSetFps(prefs.fps, device);
  }
  /** 编码: 自动 takes the best that both computers do in hardware; a choice is kept per device */
  const codecSelect = el("select", { class: "desktop-select", "aria-label": "编码",
    onchange: () => { prefs.codec = codecSelect.value; savePrefs(deviceId, prefs); askCodecs(); } });
  function drawCodecs() {
    const choices = ["", ...commonCodecs({ encodes, decodes, unfit }), "h264"];
    mount(codecSelect, choices.map((codec) => el("option", { value: codec },
      codec ? CODEC_NAMES[codec] + (decodes[codec] === "software" ? "（软解）" : "") : "自动")));
    codecSelect.value = choices.includes(prefs.codec) ? prefs.codec : "";
    const names = (list) => [...list, "h264"].map((codec) => CODEC_NAMES[codec]).join("、");
    codecSelect.title = `对方能编：${names(encodes.filter((codec) => BETTER.includes(codec)))}\n这台能解：${names(BETTER.filter((codec) => decodes[codec]))}`;
  }
  drawCodecs();
  /** Draw the choices and ask for what is wanted now (sent when it changed; a new session: with its first message). */
  function askCodecs() {
    drawCodecs();
    rfb?.anxSetCodecs(wantedCodecs({ want: prefs.codec, decodes, unfit }));
  }
  Promise.all(BETTER.map(async (codec) => { decodes[codec] = app ? app.decodes[codec] || "" : await decoding(codec); })).then(askCodecs);
  /** Its pictures do not decode here after all: the next best, and no more of it on this page. */
  function codecUnfit(session, codec) {
    if (session !== rfb || unfit.has(codec)) return;
    unfit.add(codec);
    askCodecs();
    toast(`这台电脑解不了对方的 ${CODEC_NAMES[codec]} 画面，已换一种编码`, { type: "warn" });
  }
  const fitButton = el("button", { class: "desktop-btn", type: "button", onclick: () => {
    prefs.fit = !prefs.fit;
    savePrefs(deviceId, prefs);
    applyFit();
  } });
  const fullButton = el("button", { class: "desktop-btn", type: "button",
    onclick: () => { closePanel(); return win.toggleFullscreen(); } });
  /** 外设: the keyboard and the wheel as they are at the host, and only looking (until this view is closed) */
  let looking = false;
  const mac = /mac/i.test(navigator.platform);
  function applyInput() {
    if (!rfb) return;
    rfb.anxKeys.swap = prefs.swap === true;
    rfb.anxWheel = { speed: prefs.wheel, reversed: prefs.wheelBack === true };
    if (!passive && rfb.viewOnly !== looking) rfb.viewOnly = looking;
  }
  const inputChanged = () => { savePrefs(deviceId, prefs); applyInput(); };
  const volume = volumeRow((message) => Boolean(ext.has("volume") && rfb?.anxSendExt(message)));
  /** what the host plays, heard here */
  const sound = new DesktopSound(deviceId, (on) => rfb?.anxSendExt({ t: "sound", on }));
  const hear = hearRow(prefs, () => { savePrefs(deviceId, prefs); applySound(); });
  function applySound() {
    const offered = ext.has("sound") && soundPlays();
    hear.hidden = !offered;
    sound.setLevel((prefs.hear ?? 100) / 100);
    sound.want(offered && prefs.deaf !== true);
  }
  /** this computer's game pads, for the host while this view is in front */
  const pads = new HostPads((message) => rfb?.anxSendExt(message));
  const padsHere = () => [...(navigator.getGamepads?.() || [])];
  const padNames = el("span", { class: "desk-cc-hint" });
  const padRow = el("div", { class: "desk-cc-row", hidden: true }, el("span", { class: "desk-cc-label" }, "手柄"), padNames);
  let padFrame = 0;
  function followPads() {
    cancelAnimationFrame(padFrame);
    padFrame = 0;
    const offer = ext.hello?.pads || "", here = padsHere().filter((pad) => pad?.connected);
    padRow.hidden = !offer;
    padNames.textContent = offer === "driver" ? "对方没有手柄驱动" : offer === "no" ? "对方系统不支持" : here.map((pad) => padName(pad.id)).join("、") || "未连接";
    if (!connected || offer !== "yes") return;
    pads.tell(here, false);  // one that is gone
    if (here.length) padFrame = requestAnimationFrame(pollPads);
  }
  function pollPads() {
    pads.tell(padsHere(), !looking && document.hasFocus() && win.isShown(view));
    padFrame = requestAnimationFrame(pollPads);
  }
  const padEvents = ["gamepadconnected", "gamepaddisconnected", "blur"];  // in the back no frame comes to let its buttons go
  for (const event of padEvents) window.addEventListener(event, followPads);
  const lookSwitch = el("input", { type: "checkbox", role: "switch", onchange: () => { looking = lookSwitch.checked; applyInput(); } });

  /** 显示: the live numbers in the bar, and over the picture too when wanted (the bar is away in fullscreen) */
  const hud = el("div", { class: "desk-hud mono", hidden: true });
  const shownChanged = () => { savePrefs(deviceId, prefs); drawStatus(); };
  const hudSwitch = el("input", { type: "checkbox", role: "switch", checked: prefs.hud === true,
    onchange: () => { prefs.hud = hudSwitch.checked; shownChanged(); } });

  /** 文字锐利 (4:4:4): off by default (4:2:0 halves the color resolution -- colored text on a colored
   *  background blurs -- but costs a third fewer bits and decodes in hardware) */
  let chromaMode = null;  // what the host says it encodes ({"t":"chroma"}), null: not asked / not known
  let chromaAsked = false;  // "444" sent on this connection and not taken back (chromaRequest)
  let probedSize = "";  // the picture size decode444 was probed at
  const chromaSwitch = el("input", { type: "checkbox", role: "switch", checked: prefs.yuv444 === true,
    onchange: () => { prefs.yuv444 = chromaSwitch.checked; savePrefs(deviceId, prefs); sendChroma(); drawChroma(); } });
  const chromaHint = el("span", { class: "desk-cc-hint" });
  function drawChroma() {
    chromaHint.textContent = !prefs.yuv444 ? "" : decode444 === false ? "这台电脑不支持"
      : (connected && ext.hello && !ext.has("yuv444")) || chromaMode === "420" ? "对方不支持" : "";
  }
  drawChroma();
  /** Tell the host the chroma to encode: 4:4:4 when switched on, this browser decodes it (probed at the
   *  picture's size), and the host offers it; back to 4:2:0 when switched off after it was asked -- decided
   *  after the probe, on the switch as it is then (chromaRequest). */
  async function sendChroma() {
    const session = rfb;
    if (!session || !connected || !h264 || !ext.has("yuv444")) return;
    // the picture's size, and at least 2560x1600: the hello comes before 自动 / 原画 resize the picture
    const width = Math.max(session._fbWidth || 0, 2560), height = Math.max(session._fbHeight || 0, 1600);
    if (prefs.yuv444 && (decode444 === null || probedSize !== `${width}x${height}`)) {
      probedSize = `${width}x${height}`;
      decode444 = app ? app.decodes.full === true : await canDecodeH264444(width, height);
      if (session !== rfb || !connected) return;
      drawChroma();
    }
    const mode = chromaRequest({ want: prefs.yuv444 === true, decodes: decode444, offered: ext.has("yuv444"), asked: chromaAsked });
    if (!mode || !session.anxSendExt({ t: "chroma", mode })) return;
    chromaAsked = mode === "444";
    if (mode === "420") chromaMode = null;
  }

  const details = el("div", { class: "desk-cc-details desk-cc-facts mono" });
  const reconnectButton = el("button", { class: "desktop-btn", type: "button", onclick: () => { closePanel(); attempts = 0; connect(); } },
    icon("refresh-cw", { size: 14 }), "重新连接");
  const exitButton = el("button", { class: "desktop-btn danger", type: "button", "data-action": "exit", title: "断开并关闭标签页",
    onclick: () => win.close(win.current()) }, icon("log-out", { size: 14 }), "断开");

  const group = (title, ...rows) => el("section", { class: "desk-cc-group" }, el("h3", {}, title), ...rows);
  const row = (label, ...controls) => el(controls.length > 1 ? "div" : "label", { class: "desk-cc-row" }, el("span", { class: "desk-cc-label" }, label), controls);
  const toggle = (input, label, ...rest) => el("label", { class: "desk-cc-row desk-cc-switch" }, input, el("span", {}, label), rest);
  const panel = el("div", { class: "desk-cc", id: `desk-cc-${deviceId}`, role: "dialog", "aria-label": "控制中心", hidden: true,
    onkeydown: (event) => { if (event.key === "Escape") { event.stopPropagation(); closePanel(true); } } },
  group("画面", row("画质", quality), row("帧率", fpsSelect), row("编码", codecSelect), row("视图", fitButton, fullButton),
    toggle(chromaSwitch, "文字锐利（4:4:4）", chromaHint)),
  passive ? null : group("外设", row("按键", keySelect(prefs, inputChanged, mac || device?.os_family === "macos" ? "⌘" : "Win")),
    row("滚轮", ...wheelSelects(prefs, inputChanged)), hear, volume.row, padRow, toggle(lookSwitch, "仅观看")),
  group("显示", factChips(prefs, shownChanged), toggle(hudSwitch, "显示在画面上")),
  group("连接", details), el("div", { class: "desk-cc-row desk-cc-actions desk-cc-end" }, reconnectButton, exitButton));
  const ccButton = el("button", { class: "tw-btn", type: "button", title: "控制中心", "aria-label": "控制中心",
    "aria-haspopup": "dialog", "aria-expanded": "false", "aria-controls": panel.id,
    onclick: (event) => { event.stopPropagation(); if (panel.hidden) openPanel(); else closePanel(true); } }, icon("sliders-horizontal", { size: 15 }));
  function openPanel() {
    drawDetails();
    drawChroma();
    volume.ask();
    panel.hidden = false;
    ccButton.setAttribute("aria-expanded", "true");
    panel.querySelector("select, button, input")?.focus();
  }
  function closePanel(refocus = false) {
    if (panel.hidden) return;
    panel.hidden = true;
    ccButton.setAttribute("aria-expanded", "false");
    if (refocus) ccButton.focus();
  }
  const outside = (event) => { if (!panel.hidden && !panel.contains(event.target) && !ccButton.contains(event.target)) closePanel(); };
  document.addEventListener("pointerdown", outside, true);
  const escape = (event) => { if (event.key === "Escape" && !panel.hidden) closePanel(true); };
  document.addEventListener("keydown", escape);

  // -- the host's monitors are this view's tabs (tab.screen; one connection: the shown one owns it)
  firstTab.screen = askedScreen;
  /** a window made for some of the monitors shows only those; null: all of them, new ones too, but for ``elsewhere`` */
  const only = spec.only ? new Set([askedScreen]) : null;
  /** monitors whose tab was closed here, or went to another window */
  const elsewhere = new Set();
  let ordered = false;
  let syncing = false;
  let addingScreen = false;
  const canAddScreen = () => Boolean(connected && !passive && ext.hello?.virtualScreen);
  function addVirtualScreen() {
    if (addingScreen || !canAddScreen()) return;
    addingScreen = true;
    if (!rfb.anxSendExt({ t: "screen-add", width: 1920, height: 1080 })) { addingScreen = false; toast("连接尚未就绪", { type: "warn" }); return; }
    toast("正在创建远程虚拟屏…", { type: "info" });
    setTimeout(() => { addingScreen = false; }, 6000);
  }

  /** The tabs as the host's monitors are now: their words, new monitors, monitors that were unplugged. */
  function drawTabs() {
    const own = win.tabsOf(view);
    if (!own.length) return;  // not in the window yet, or on its way out
    const wanted = ext.screens.filter((s) => (only ? only.has(s.index) : !elsewhere.has(s.index)));
    const shown = pendingScreen ?? ext.current;
    if (ext.screens.length) {
      syncing = true;
      if (!wanted.length) wanted.push(ext.screens.find((s) => s.index === shown) || ext.screens[0]);
      const unnamed = own.find((tab) => !wanted.some((s) => s.index === tab.screen));
      if (unnamed && !own.some((tab) => tab.screen === shown)) unnamed.screen = shown;
      for (const s of wanted) if (!win.tabsOf(view).some((tab) => tab.screen === s.index)) win.addTab(view, { ...spec, screen: s.index }).screen = s.index;
      for (const tab of win.tabsOf(view)) if (!wanted.some((s) => s.index === tab.screen)) win.dropTab(tab);
      if (!ordered) { ordered = true; win.reorder(view, win.tabsOf(view).sort((a, b) => a.screen - b.screen)); }
      syncing = false;
    }
    for (const tab of win.tabsOf(view)) {
      const s = ext.screens.find((one) => one.index === tab.screen);
      win.update(tab, { name: device?.display_name || spec.name || deviceId, os: device?.os_family || spec.os || "",
        detail: ext.screens.length > 1 && s ? `屏幕 ${s.index + 1}` : spec.detail || "远程桌面",
        state: statusState === "online" ? "online" : statusState === "connecting" ? "connecting" : "offline",
        tip: s ? `${s.name} · ${s.width}×${s.height}${s.primary && ext.screens.length > 1 ? " · 主显示器" : ""}` : "" });
    }
    const front = win.tabsOf(view).find((tab) => tab.screen === shown);
    if (front && win.isShown(view) && win.current() !== front) win.select(front);
  }
  let pendingScreenAt = 0;
  function selectScreen(index) {
    if (index === (pendingScreen ?? ext.current)) return;
    screenIndex = index;
    if (!only) { prefs.screen = index; savePrefs(deviceId, prefs); }
    if (rfb?.anxSendExt({ t: "screen", index })) {
      pendingScreen = index;
      pendingScreenAt = Date.now();
      setTimeout(() => { if (pendingScreen === index) { pendingScreen = null; drawTabs(); } }, 8000);
    }
    drawTabs();
    rfb?.focus();
  }
  // -- the screen, with an overlay for every state that is not a live picture
  const screen = el("div", { class: "desktop-screen" });
  const overlayText = el("div", { class: "desktop-overlay-text" });
  const overlayHint = el("div", { class: "desktop-overlay-hint" });
  const overlaySteps = el("div", { class: "desktop-overlay-steps" });
  const overlayAction = el("div", { class: "desktop-overlay-action" });
  const spinner = el("span", { class: "desktop-spinner" }, icon("loader-circle", { size: 22 }));
  const overlay = el("div", { class: "desktop-overlay" }, spinner, overlayText, overlayHint, overlaySteps, overlayAction);
  /** what the host copied, when it cannot go to this clipboard by itself (files, a refused write) */
  const clipChip = el("div", { class: "desk-clip-chip", hidden: true, role: "status" });
  /** the person at the host uses it: what is done here does not count until they stop */
  const yieldChip = el("div", { class: "desk-yield", hidden: true, role: "status" }, icon("mouse-pointer-2", { size: 13 }), "对方正在操作，稍等");
  /** the last picture of a tab that came from another window (or slept), until the live one is here */
  const poster = el("img", { class: "desktop-poster", alt: "", hidden: !spec.poster, ...(spec.poster ? { src: spec.poster } : {}) });
  const hole = app && el("div", { class: "desktop-hole" });
  const native = app && new NativePicture(app, screen, hole, spec);
  const root = el("div", { class: "tw-view desktop-view" }, el("div", { class: "desktop-stage" }, hole && el("div", { class: "desktop-behind" }, hole), poster, screen, hud, overlay, clipChip, yieldChip), panel);
  function picture() {
    if (native) return "";  // it keeps the last one, and goes with the tab
    const canvas = screen.querySelector("canvas");
    if (!connected || !canvas?.width) return "";
    const small = document.createElement("canvas");
    small.width = Math.min(960, canvas.width);
    small.height = Math.max(1, Math.round((canvas.height * small.width) / canvas.width));
    try { small.getContext("2d").drawImage(canvas, 0, 0, small.width, small.height); return small.toDataURL("image/jpeg", 0.6); } catch { return ""; }
  }

  function showOverlay(text, { hint = "", busy = true, action = null, steps = [], notes = [] } = {}) {
    overlay.hidden = false;
    spinner.hidden = !busy;
    overlayText.textContent = text;
    overlayHint.textContent = hint;
    mount(overlaySteps, steps.length ? el("ol", {}, steps.map((step) => el("li", {}, step))) : null,
      notes.map((note) => el("p", {}, note)));
    mount(overlayAction, action);
  }
  overlay.classList.toggle("late", Boolean(native && spec.picture));  // the picture is here already: nothing over it if it is quick
  function hideOverlay() {
    overlay.hidden = poster.hidden = true;
    overlay.classList.remove("late");
  }
  showOverlay("正在建立直连…", { hint: "首次连接要打洞，可能需要几秒" });

  function applyFit() {
    fitButton.title = prefs.fit ? "当前：适应窗口（点击改为原始大小）" : "当前：原始大小（点击改为适应窗口）";
    mount(fitButton, icon(prefs.fit ? "minimize" : "maximize", { size: 14 }), prefs.fit ? "适应窗口" : "原始大小");
    screen.classList.toggle("native", !prefs.fit);
    if (rfb) { rfb.scaleViewport = prefs.fit; rfb.clipViewport = false; }
  }
  applyFit();
  drawFps();
  const fullscreenChanged = () => {
    const on = win.fullscreen();
    mount(fullButton, icon(on ? "minimize-2" : "maximize", { size: 14 }), on ? "退出全屏" : "全屏");
    fullButton.title = on ? "退出全屏（Esc）" : "全屏";
  };
  document.addEventListener("fullscreenchange", fullscreenChanged);
  fullscreenChanged();

  // -- the status: a few words in the bar, the details in its tooltip and in 控制中心
  function setStatus(state, label) {
    if (state !== statusState || label !== statusLabel) statusLive.textContent = state === "online" ? "已连接" : label || "";
    const changed = state !== statusState;
    statusState = state;
    statusLabel = label;
    if (state !== "online") liveFps = liveBits = rtt = decodeWindow = null;
    drawStatus();
    if (changed) drawTabs();
  }
  function drawStatus() {
    const online = statusState === "online";
    const live = { relayed: link ? link.relayed : null, fps: liveFps, rtt, bits: liveBits, window: decodeWindow };
    const shown = prefs.shown || LIVE_SHOWN;
    mount(status, pill(statusState, shortStatus({ state: statusState === "connecting" && attempts ? "reconnecting" : statusState, label: statusLabel, shown, ...live })));
    const facts = online && prefs.hud ? liveFacts(live) : {};
    const lines = shown.map((name) => facts[name]).filter(Boolean);
    hud.hidden = !lines.length;
    if (lines.length) mount(hud, lines.map((line) => el("span", {}, line)));
    if (!panel.hidden) drawDetails();
  }
  const LONG_FACTS = new Set(["隧道", "屏幕"]);
  /** name -> the element of its value: only what changed is written, so an address can be selected */
  let factRows = new Map();
  function drawDetails() {
    const facts = rfb && connected && link ? connectedFacts() : [["状态", statusLabel]];
    if (String([...factRows.keys()]) !== String(facts.map(([name]) => name))) {
      factRows = new Map(facts.map(([name]) => [name, el("span")]));
      mount(details, [...factRows].map(([name, value]) => el("div", { class: `desk-cc-detail${LONG_FACTS.has(name) ? " is-long" : ""}` }, el("span", {}, name), value)));
    }
    for (const [name, value] of facts) if (factRows.get(name).textContent !== value) factRows.get(name).textContent = value;
  }
  function connectedFacts() {
    const decoder = displayDecoder(rfb.anxDecoder, laneVideo?.video);
    return connectionFacts({
      silentMs: device?.desktop_fps ? performance.now() - (rfb.anxLastByte || performance.now()) : 0,
      relayed: link.relayed, tunnel: link.tunnel, rtt,
      screen: ext.screens.find((s) => s.index === ext.current) || { width: rfb._fbWidth, height: rfb._fbHeight },
      h264, hardware: app ? true : BETTER.includes(decoder?.codec) ? decodes[decoder.codec] === "hardware" : hardware, fps: liveFps, bits: liveBits, decoder, window: decodeWindow, lane: decoder !== rfb.anxDecoder });
  }

  // -- live numbers: pictures and bits a second, from the socket and the decoder
  let sample = null;
  let windowAt = 0;
  /** the ping the host has not answered yet: { id, at } */
  let pinged = null;
  let pingId = 0;
  let pingedAt = -Infinity;
  function measureRtt(session) {
    const now = performance.now();
    if (pinged) {
      if (rtt !== null) rtt = Math.max(rtt, now - pinged.at);  // held up right now
    } else if (ext.has("ping") && now - pingedAt >= PING_MS) {
      pingedAt = now;
      pinged = { id: ++pingId, at: now };
      session.anxSendExt({ t: "ping", id: pinged.id });
    }
  }
  function readStats() {
    if (!rfb || !connected) return;
    const now = performance.now();
    const bytes = rfb.anxBytes || 0;
    const updates = rfb.anxStats.updates;
    const decoded = (rfb.anxDecoder?.decoded ?? 0) + (laneVideo?.video.decoder.decoded ?? 0);
    const session = rfb;
    session.anxDecoder?.watch(session._flushing === true);
    if (rfb !== session) return;  // giving up can synchronously start a JPEG reconnect
    laneVideo?.video.watch();
    if (sample) {
      const seconds = (now - sample.at) / 1000;
      liveFps = Math.round((h264 ? decoded - sample.decoded : updates - sample.updates) / seconds);
      liveBits = ((bytes - sample.bytes) * 8) / seconds;
    }
    sample = { at: now, bytes, updates, decoded };
    // the viewer's side (decode queue, longest gap, dropped pictures), once a second
    if (h264 && rfb.anxDecoder && now - windowAt >= 1000) {
      windowAt = now;
      const lane = laneVideo?.video;
      const inline = rfb.anxDecoder.takeWindow();
      const separate = lane?.decoder.takeWindow();
      decodeWindow = displayDecoder(rfb.anxDecoder, lane) === rfb.anxDecoder ? inline : separate;
    }
    drawStatus();
    // a host that sends heartbeats went silent while the socket still looks open: the session is wedged
    // (the picture would stay as it is and take no clicks) -- drop it and reconnect with the usual
    // back-off (RECONNECT_DELAYS, then 连接中断 with 重新连接) rather than wait for a close. The host
    // beats on while its capture fails too (lock screen, UAC), so that is not taken for wedged.
    if (linkStuck({ silentMs: now - (rfb.anxLastByte || now), heartbeats: Boolean(device?.desktop_fps),
      visible: document.visibilityState !== "hidden" && win.isShown(view) })) {
      console.warn("remote desktop: nothing from the host for", Math.round(now - rfb.anxLastByte), "ms; reconnecting");
      dropStuck();
    }
  }

  /** Close the session without its disconnect handler. */
  function drop() {
    clearInterval(statsTimer);
    resetClipboardWork();
    closeLaneVideo();
    pending.fail("连接已断开");
    const old = rfb;
    rfb = null;
    connected = false;
    try { old?.disconnect(); } catch { /* already closed */ }
  }

  /** The session went silent (linkStuck). */
  function dropStuck() {
    drop();
    scheduleRetry(`对方 ${Math.round(STUCK_MS / 1000)} 秒没有任何数据（会话卡住），正在重新连接`);
  }

  function closeLaneVideo() {
    native?.leave();
    const old = laneVideo;
    laneVideo = null;
    old?.close();
  }

  /** The core runs the UDP lane for this session (hello.laneWs) and this browser decodes H.264: the lane's
   *  frames on a socket of their own, drawn newest first (desktop-video.js). Anything that fails there leaves
   *  the video inline -- the core moves the frames back into the RFB stream when the socket closes. */
  function startLaneVideo(session) {
    const sid = laneVideoSid(ext.hello, h264 && !jpegOnly);
    if (!sid || native || session !== rfb || !session.anxDecoder || laneVideo?.sid === sid) return;
    closeLaneVideo();
    const handle = openLaneVideo(videoSocketURL(link.port, sid), {
      api: session.anxDecoder.api,
      draw: (frame, width, height) => (session === rfb ? session.anxDrawVideo(frame, width, height) : true),
      size: () => [session._fbWidth, session._fbHeight],
      events: { giveUp: () => { if (laneVideo === handle) closeLaneVideo(); }, unfit: (codec) => codecUnfit(session, codec) },
    }, {
      onClose: () => { if (laneVideo === handle) laneVideo = null; },
      onBytes: (n) => { session.anxBytes = (session.anxBytes || 0) + n; session.anxLastByte = performance.now(); },
    });
    handle.sid = sid;
    laneVideo = handle;
    session.anxEvents.inlineVideo = () => { if (session === rfb) laneVideo?.video.reset(); };
  }

  function resetClipboardWork() {
    yieldChip.hidden = true;
    hideNested();
    transfers.reset();
    localWrite = null;
    lastHostText = null;
    clearTimeout(pasteTimer);
    pasteTimer = null;
    heldKey = null;
    hideChip();
  }

  function stop() {
    leaving = true;
    if (!passive) document.removeEventListener("paste", onDocumentPaste);
    resetClipboardWork();
    closeLaneVideo();
    sound.want(false);
    cancelAnimationFrame(padFrame);
    for (const event of padEvents) window.removeEventListener(event, followPads);
    clearTimeout(retryTimer);
    clearInterval(statsTimer);
    pending.fail("连接已断开");
    try { rfb?.disconnect(); } catch { /* closed */ }
    rfb = null;
  }

  /** The link to the gateway is away, which heals by itself (an update takes seconds): ask until it is back. */
  function awaitGateway(text) {
    if (leaving || failed) return;
    gatewayAway = text;
    setStatus("connecting", text);
    showOverlay(`${text}…`);
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, 1000);
  }

  function scheduleRetry(reason) {
    if (leaving || failed) return;
    if (passive) { cannotConnect(reason || "Passive desktop disconnected"); return; }
    if (attempts >= RECONNECT_DELAYS.length) {
      setStatus("offline", "连接中断");
      showOverlay("连接中断", { busy: false, hint: reason || "多次重连没有成功：对方可能已离线或网络不通",
        action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } }, icon("refresh-cw", { size: 14 }), "重新连接") });
      return;
    }
    const delay = RECONNECT_DELAYS[attempts++];
    setStatus("connecting", "重连中…");
    showOverlay(`连接中断，${Math.round(delay / 1000)} 秒后重连（第 ${attempts} 次）…`, { hint: reason || "" });
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, delay);
  }

  /** The first try failed (the tunnel, the gateway, the socket): the reason, with 重试. */
  function cannotConnect(hint, title = "无法连接这台设备的桌面") {
    setStatus("error", "无法直连");
    showOverlay(title, { busy: false, hint,
      action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } }, icon("refresh-cw", { size: 14 }), "重试") });
  }

  /** A refusal's guidance (desktop-protocol.js refusalInfo), with 重试; no reconnecting by itself. */
  function refused(info) {
    attempts = 0;
    clearTimeout(retryTimer);
    setStatus(info.grantable ? "needs_login" : "error", info.grantable ? "需要授权" : info.status || "无法共享");
    showOverlay(info.title, { busy: false, hint: info.hint, steps: info.steps, notes: info.notes,
      action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } },
        icon("refresh-cw", { size: 14 }), info.again || "重试") });
  }

  // -- the extension's messages (desktop-ext.js ExtState)
  function commitBoundary() {
    const display = rfb?._display;
    if (!display?._anxCommitObserver) return;
    display._anxInlineEpoch = null;
    const visible = document.visibilityState === "visible";
    display._anxCommitObserver.reset(visible);
    rfb?._sock?._anxFenceProbe?.clockBoundary?.(visible);
  }
  document.addEventListener("visibilitychange", commitBoundary);
  document.addEventListener("fullscreenchange", commitBoundary);
  window.addEventListener("resize", commitBoundary);
  window.addEventListener("pageshow", commitBoundary);
  function onExt(session, message) {
    if (session !== rfb) return;
    for (const action of ext.receive(message)) {
      if (action.send) session.anxSendExt(action.send);
      else if (action.do === "hello") {
        if (ext.has("commit-gaps/1") && session._display && session.anxDecoder) {
          session._display._anxCommitObserver = new InlineCommitGaps();
          commitBoundary();
        }
        sendChroma();
        if (session.anxDecoder) session.anxDecoder.skipBacklog = ext.has("kf");
        startLaneVideo(session);
        sound.connected();
        applySound();
        pads.connected();
        followPads();
        if (!panel.hidden) volume.ask();
      }
      else if (action.do === "pong") { if (action.id === pinged?.id) { rtt = performance.now() - pinged.at; pinged = null; drawStatus(); } }
      else if (action.do === "yield") yieldChip.hidden = !action.on;
      else if (action.do === "ended") { drop(); refused(ENDED); return; }
      else if (action.do === "volume") volume.show(action);
      else if (action.do === "sound") sound.play(action.number, action.data);
      else if (action.do === "rumble") rumble(padsHere()[action.index], action.strong, action.weak);
      else if (action.do === "codecs") { encodes = action.encodes; drawCodecs(); }
      else if (action.do === "chroma") { chromaMode = action.mode; drawChroma(); }
      else if (action.do === "screens") {
        // Ignore stale in-flight screens notifications from the old monitor while a switch is pending.
        if (pendingScreen !== null && ext.current !== pendingScreen && Date.now() - pendingScreenAt < 3500) {
          continue;
        }
        pendingScreen = null;
        if (ext.current !== null) screenIndex = ext.current;
        drawTabs();
        drawStatus();
      } else if (action.do === "screen-add-result") {
        addingScreen = false;
        if (action.ok) {
          toast("已创建远程虚拟屏");
        } else {
          toast(action.error || "无法创建远程虚拟屏", { type: "warn", timeout: 8000 });
        }
      } else if (action.do === "clip-done") pending.settle(action.id, action.ok, action.error);
      else if (action.do === "host-clip" && !passive) hostCopied(session, action.clip);
      else if (action.do === "nested" && !passive && !peer) nestedOpen(session, action.devices);
    }
  }

  // -- a desktop opened inside this one: it can be opened from here, without the way through this host
  const nestedCard = el("div", { class: "desk-nested", role: "alertdialog", "aria-label": "嵌套远程", hidden: true });
  root.firstChild.append(nestedCard);
  /** the ones already answered, as long as they stay open over there */
  let nestedSeen = new Set();
  let nestedAsked = null;
  let nestedNow = null;
  async function nestedOpen(session, devices) {
    nestedNow = devices;
    nestedSeen = new Set([...nestedSeen].filter((id) => devices.some((d) => d.id === id)));
    if (nestedAsked && !devices.some((d) => d.id === nestedAsked)) hideNested();
    const list = await fetchJSON(deviceCatalog, { quiet: true }).catch(() => null);
    if (session !== rfb || nestedAsked || devices !== nestedNow) return;
    for (const { id, kind } of devices) {
      const inside = (list?.devices || []).find((d) => d.device_id === id);
      if (!inside || inside.self || nestedSeen.has(id)) continue;
      const answer = (take) => {
        nestedSeen.add(id);
        hideNested();
        if (take) {
          win.open({ kind, device: id, gateway, name: inside.display_name, os: inside.os_family });
          session.anxSendExt({ t: "nested-take", id });
        }
        nestedOpen(session, devices);
      };
      nestedAsked = id;
      mount(nestedCard, el("p", {}, `${device?.display_name || spec.name || "这台电脑"} 正在远控 ${inside.display_name}，要在这里直接打开吗？`),
        el("div", {}, el("button", { class: "btn btn-sm", type: "button", onclick: () => answer(false) }, "不用"),
          el("button", { class: "btn btn-sm btn-primary", type: "button", onclick: () => answer(true) }, icon("monitor", { size: 14 }), "直接打开")));
      nestedCard.hidden = false;
      return;
    }
  }
  function hideNested() { nestedAsked = null; nestedCard.hidden = true; }

  // -- paste: this clipboard to the host's, then the paste chord (Ctrl+V; Cmd+V on a Mac host)
  const clipOn = () => Boolean(!passive && !looking && rfb && connected
    && (ext.has("clip-text") || ext.has("clip-image") || ext.has("clip-files")));
  /** the text the host copied last: pasting it back needs no clip message */
  let lastHostText = null;
  let heldKey = null;
  let pasteTimer = null;
  /** Files go from clipboard to clipboard through this computer's core (agent_nexus/clip_share.py), which reads them when
   *  they are pasted: { kind, state, ... }. null when it cannot (an independent device, no clipboard): then they are
   *  uploaded and downloaded. */
  const share = (body) => (peer ? Promise.resolve(null) : fetchJSON("/api/remote/clipboard",
    { method: "POST", quiet: true, keepCache: true, body: { device: deviceId, ...body } }).catch(() => null));
  /** the host copied something since it was given files */
  let hostChanged = false;
  /** This clipboard's files onto the host's, before a paste there. */
  function give(again = false) {
    hostChanged = false;
    return share({ do: "give", again });
  }
  /** the ``give`` of the Ctrl/Cmd+V under way */
  let given = null;
  const sendChord = () => rfb?.anxKeys.paste(pasteChord(ext.hello?.hostOs), (...key) => rfb.sendKey(...key));
  /** Whether the paste is dealt with: files that the host has now. */
  async function pasteFiles(owner, what) {
    const now = await given;
    if (!sessionActive(owner)) return true;
    if (now?.kind !== "files") return false;
    if (now.state === "ready") { lastHostText = null; sendChord(); return true; }
    if (what?.kind === "files") return false;  // uploaded
    toast(`粘贴失败：${now.error || "那台电脑的 Agent Nexus 版本太旧，请先更新"}`, { type: "bad" });
    return true;
  }
  async function fallbackClipboardPaste() {
    if (!clipOn()) { sendChord(); return; }
    const owner = rfb;
    if (await pasteFiles(owner, null)) return;
    try {
      if (navigator.clipboard?.read && (ext.has("clip-image") || ext.has("clip-text"))) {
        const items = await navigator.clipboard.read();
        for (const item of items) {
          const imgType = item.types.find((t) => t === "image/png" || t === "image/jpeg");
          if (imgType && ext.has("clip-image")) {
            const blob = await item.getType(imgType);
            const file = new File([blob], "clipboard.png", { type: imgType });
            await pasteToHost({ kind: "image", file });
            return;
          }
          if (item.types.includes("text/plain") && ext.has("clip-text")) {
            const text = await (await item.getType("text/plain")).text();
            if (text && text !== lastHostText) { await pasteToHost({ kind: "text", text }); return; }
          }
        }
      } else if (navigator.clipboard?.readText && ext.has("clip-text")) {
        const text = await navigator.clipboard.readText();
        if (text && text !== lastHostText) { await pasteToHost({ kind: "text", text }); return; }
      }
    } catch (error) {
      if (transfers.active(owner) && error?.name !== "AbortError" && error?.name !== "NotAllowedError") {
        toast(`粘贴失败：${error.message || error}`, { type: "bad" });
      }
    }
    if (sessionActive(owner)) sendChord();
  }
  function sessionActive(owner) { return owner && owner === rfb && connected; }
  function keyDown(event) {
    if (!clipOn() || !isPasteKey(event)) return;
    // noVNC would send the V and keep the browser from pasting: hold it back, wait for the paste event
    event.stopPropagation();
    heldKey = event.code;
    given = give(hostChanged);
    clearTimeout(pasteTimer);
    pasteTimer = setTimeout(() => { pasteTimer = null; fallbackClipboardPaste(); }, PASTE_EVENT_MS);
  }
  function keyUp(event) {
    if (heldKey && event.code === heldKey) { event.stopPropagation(); heldKey = null; }
  }
  async function onPaste(event) {
    if (!clipOn()) return;
    event.preventDefault();
    if (!pasteTimer) given = give(hostChanged);  // pasted without the keys
    clearTimeout(pasteTimer);
    pasteTimer = null;
    const data = event.clipboardData;
    const files = [...(data?.files || [])];
    const what = classifyPaste({ text: data?.getData("text/plain") || "", files }, (f) => ext.has(f));
    const owner = rfb;
    if (await pasteFiles(owner, what)) return;
    if (!what || (what.kind === "text" && what.text === lastHostText)) { sendChord(); return; }
    pasteToHost(what).catch((error) => {
      if (transfers.active(owner) && error.name !== "AbortError") toast(`粘贴失败：${error.message || error}`, { type: "bad" });
    });
  }
  async function uploadToClipDir(file, clipDir, signal) {
    const name = file.name || "粘贴的文件";
    const query = new URLSearchParams({ dir: clipDir, name, size: String(file.size) });
    const response = await fetch(`${filesBase}/upload?${query}`, { method: "POST", body: file, signal,
      headers: { "X-ANX": "1", "Content-Type": "application/octet-stream" } });
    let answer = {};
    try { answer = await response.json(); } catch { /* not JSON */ }
    if (!response.ok) throw new Error(answer.error || `上传 ${name} 失败（HTTP ${response.status}）`);
    return clipPath(clipDir, name, answer, ext.hello?.hostOs);
  }
  async function pasteToHost(what) {
    const session = rfb;
    const id = pending.id();
    let message;
    if (what.kind === "text") message = { t: "clip", id, kind: "text", text: what.text };
    else if (what.kind === "image") {
      const bytes = new Uint8Array(await what.file.arrayBuffer());
      message = { t: "clip", id, kind: "image", mime: what.file.type, data: bytesToBase64(bytes) };
    } else {
      showChip(`正在上传 ${what.files.length} 个文件…`);
      const clipDir = ext.hello.clipDir;
      try {
        const paths = await transfers.upload(session, what.files, (file, signal) => uploadToClipDir(file, clipDir, signal));
        message = { t: "clip", id, kind: "files", paths };
      } finally { if (transfers.active(session)) hideChip(); }
    }
    if (session !== rfb) return;
    // the host clipboard changes now (its echo is not reported back): only a text it took counts as known
    lastHostText = null;
    const answer = pending.wait(id);
    if (!session.anxSendExt(message)) pending.settle(id, false, "连接已断开");
    const result = await answer;
    if (session !== rfb) return;
    if (result.ok) {
      if (what.kind === "text") lastHostText = what.text;
      sendChord();
      return;
    }
    toast(`粘贴失败：${result.error}`, { type: "bad" });
  }
  function onDocumentPaste(event) {
    if (!clipOn() || !win.isShown(view)) return;
    const active = document.activeElement;
    // Let inputs/textareas outside the remote canvas paste normally.
    if (active && !screen.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.isContentEditable)) return;
    if (screen.contains(event.target)) return;  // screen listener already handles it
    onPaste(event);
  }
  if (!passive) {
    screen.addEventListener("keydown", keyDown, true);
    screen.addEventListener("keyup", keyUp, true);
    screen.addEventListener("paste", onPaste);
    document.addEventListener("paste", onDocumentPaste);
  }

  // -- copy on the host: to this clipboard (when the page has focus, else on the next focus)
  let chipTimer = null;
  function showChip(text, { action = null, label = "", timeout = 0 } = {}) {
    clearTimeout(chipTimer);
    mount(clipChip, el("span", { class: "truncate" }, text),
      action ? el("button", { class: "desk-clip-act", type: "button", onclick: () => { action(); } }, label) : null,
      el("button", { class: "desk-clip-x", type: "button", "aria-label": "关闭", onclick: hideChip }, icon("x", { size: 13 })));
    clipChip.hidden = false;
    if (timeout) chipTimer = setTimeout(hideChip, timeout);
  }
  function hideChip() { clearTimeout(chipTimer); clipChip.hidden = true; }
  /** what the host copied while another window was in front: { run, seen: this clipboard as it was then } */
  let localWrite = null;
  /** when this window went to the back: a copy made just before is only heard of now */
  let leftAt = -Infinity;
  const left = () => { leftAt = performance.now(); };
  if (!passive) window.addEventListener("blur", left);
  function whenFocused(owner, run, late = 0) {
    localWrite = null;
    if (document.hasFocus() || performance.now() - leftAt < late) run();
    else localWrite = { run: () => { if (transfers.active(owner)) run(); }, seen: share({ do: "now" }) };
  }
  function writeLocal(run, what) {
    const owner = rfb;
    whenFocused(owner, () => {
      run().catch(() => {
        if (!transfers.active(owner)) return;
        // refused (no focus, no permission): a click is a user gesture, which the clipboard takes
        showChip(`远程复制了${what}`, { label: "复制到本机", timeout: 30000,
          action: () => { if (transfers.active(owner)) run().then(() => { hideChip(); toast(`已复制${what}`); }, (e) => toast(`无法写入剪贴板：${e.message || e}`, { type: "bad" })); } });
      });
    });
  }
  /** Back in this window: what the host copied meanwhile comes here, unless something was copied here since; files copied
   *  here go there, for a paste with the mouse. */
  async function focused() {
    if (!clipOn() || !win.isShown(view)) return;
    const waiting = localWrite;
    localWrite = null;
    if (waiting) {
      const [then, now] = await Promise.all([waiting.seen, share({ do: "now" })]);
      if (then?.n === now?.n) { waiting.run(); return; }
    }
    give();
  }
  if (!passive) window.addEventListener("focus", focused);
  function hostCopied(owner, clip) {
    hostChanged = !clip.kind.endsWith("-omitted");
    if (clip.kind === "text") {
      lastHostText = clip.text;
      writeLocal(() => navigator.clipboard.writeText(clip.text), "文字");
    } else if (clip.kind === "image") {
      lastHostText = null;
      const blob = new Blob([base64ToBytes(clip.data)], { type: clip.mime });
      writeLocal(() => navigator.clipboard.write([new ClipboardItem({ [clip.mime]: blob })]), "图片");
    } else if (clip.kind === "text-omitted") {
      lastHostText = null;
      showChip(`远程复制的文字太大（${Math.max(1, Math.round(clip.bytes / 1048576))} MB），没有同步`, { timeout: 10000 });
    } else if (clip.kind === "image-omitted") {
      lastHostText = null;
      showChip(`远程复制的图片太大（${Math.round(clip.bytes / 1048576)} MB），没有同步`, { timeout: 10000 });
    } else if (clip.kind === "files") {
      lastHostText = null;
      whenFocused(owner, async () => {
        const taken = await share({ do: "take", paths: clip.files.map((file) => file.path) });
        if (taken?.id === "") hostChanged = false;  // what it was given from here
        if (!taken && transfers.active(owner)) showChip(filesChipText(clip.files), { label: "下载", timeout: 60000, action: () => downloadFiles(owner, clip.files) });
      }, 3000);  // the browser writes no text or picture from the back, but these are not written by it
    }
  }
  /** Each file through the download route (streamed, any size); a folder cannot go this way. */
  function downloadFiles(owner, files) {
    if (!transfers.active(owner)) return;
    hideChip();
    const plain = files.filter((f) => !f.dir);
    if (plain.length < files.length) toast("文件夹请在「文件」里下载", { type: "info" });
    transfers.download(owner, plain, (file) => {
      const a = el("a", { href: `${filesBase}/download?path=${encodeURIComponent(file.path)}`, download: file.name, hidden: true });
      document.body.append(a);
      a.click();
      a.remove();
    });  // one at a time; stop() cancels pending downloads
  }

  async function connect() {
    const turn = ++connecting;
    resetClipboardWork();
    clearTimeout(retryTimer);
    clearInterval(statsTimer);
    if (rfb) { const old = rfb; rfb = null; try { old.disconnect(); } catch { /* already closed */ } }
    closeLaneVideo();
    pending.fail("连接已断开");
    connected = false;
    sample = pinged = null;
    mount(screen);
    setStatus("connecting", gatewayAway || (attempts ? "重连中…" : "连接中…"));
    if (gatewayAway) showOverlay(`${gatewayAway}…`);
    else showOverlay(attempts ? `正在重连（第 ${attempts} 次）…` : peer ? "正在连接独立设备…" : "正在建立直连…",
      { hint: attempts || peer ? "" : "首次连接要打洞，可能需要几秒" });
    let RFB, socket;
    try {
      // Independent streams authenticate at open; a duplicate probe doesn't
      // warm a socket or reserve a ticket on that route.
      const prepared = peer ? { route: "去中心化网络", relayed: null } : preparing ? await preparing
        : await fetchJSON(prepareURL,
          { method: "POST", quiet: true, keepCache: true, signal: requests.signal,
          headers: gateway ? { "X-ANX-Gateway": gateway } : {} });
      preparing = null;  // a reconnect prepares again
      gatewayAway = "";
      if (prepared.failed) throw prepared.failed;
      if (passive && prepared.passive_desktop !== true) throw new Error("Passive desktop unavailable");
      socket = prepared.socket;
      link = { relayed: peer ? null : Boolean(prepared.relayed), tunnel: prepared.tunnel || null, port: prepared.socket?.port };
      drawStatus();
      [RFB, h264] = await Promise.all([loadNoVNC(), h264Check.then((how) => {
        hardware = how === "hardware";
        return Boolean(how) && !jpegOnly;
      })]);
    } catch (error) {
      if (leaving || turn !== connecting) return;
      preparing = null;
      if (error.data?.code === GATEWAY_AWAY && !passive) { awaitGateway(error.message); return; }
      gatewayAway = "";
      if (error.data?.code === "gateway_changed") { cannotConnect(error.message); return; }  // for good
      if (attempts > 0) { scheduleRetry(error.message); return; }  // reconnecting: keep trying by itself
      cannotConnect(error.message);
      return;
    }
    if (leaving || turn !== connecting) return;
    showOverlay("正在打开画面…");
    const sid = native ? newId() : "";
    const decoder = native ? new NativeDecoder(app, {
      first: () => { session.anxUncover(); session.anxEvents.firstPicture?.(); },
      bytes: (n) => { session.anxBytes = (session.anxBytes || 0) + n; session.anxLastByte = performance.now(); },
      software: (codec) => { if (session === rfb) toast(`显卡解不了对方的 ${CODEC_NAMES[codec]} 画面，已改为软件解码`, { type: "warn" }); },
      unfit: (codec) => (codec === "h264" ? session.anxEvents.giveUp() : codecUnfit(session, codec)),
      ended: () => setTimeout(takePictures, 300),
    }) : undefined;
    const session = new RFB(screen, desktopSocketURL(deviceId, location, screenIndex, socket, sid), { wsProtocols: ["binary"], anxPassive: passive, anxDecoder: decoder });
    const takePictures = () => { if (session === rfb && connected) native.take(decoder, { port: link.port || Number(location.port), sid, peer }); };
    rfb = session;
    if (!passive) transfers.begin(session);
    ext = new ExtState(screenIndex);
    pendingScreen = null;
    chromaMode = null;
    chromaAsked = false;
    encodes = [];
    askCodecs();
    session.anxH264 = h264;
    session.scaleViewport = prefs.fit;
    applyInput();
    session.resizeSession = false;
    session.qualityLevel = sentQuality();
    session.compressionLevel = 2;
    session.focusOnClick = true;
    session.anxSetFps(prefs.fps, device);
    session.background = native ? "transparent" : "#000";
    native?.follow(screen.querySelector("canvas"));
    session.anxEvents.ext = (message) => onExt(session, message);
    session.anxEvents.software = () => {
      if (session === rfb && connected) toast(`H.264 ${session.anxDecoder.fallbackReason}，已改为软件解码优先`, { type: "warn" });
    };
    session.anxEvents.unfit = (codec) => codecUnfit(session, codec);
    session.anxEvents.giveUp = () => {
      if (session !== rfb) return;
      if (chromaAsked && connected) {
        // 4:4:4 that this browser said it decodes but does not: back to 4:2:0, still H.264 (not JPEG), and
        // the switch off (the next visit would only fail the same way); not asked again on this page
        prefs.yuv444 = false;
        chromaSwitch.checked = false;
        savePrefs(deviceId, prefs);
        decode444 = false;
        sendChroma();
        session.anxDecoder?.recover?.();
        drawChroma();
        toast(`这台电脑${app ? "" : "的浏览器"}解不了 4:4:4 画面，已改回 4:2:0`, { type: "warn" });
        return;
      }
      if (app) { drop(); cannotConnect("这台电脑解不了对方的 H.264 画面"); return; }
      jpegOnly = true;
      toast("这台电脑解不了 H.264 画面，已改用 JPEG", { type: "warn" });
      connect();
    };
    armFirstPicture(session, () => session === rfb && connected && !leaving, () => {
      onReady?.(deviceId, "desktop", gateway);
      hideOverlay();
      if (win.isShown(view)) { session.focus(); if (document.hasFocus()) focused(); }
    });
    session.addEventListener("connect", () => {
      if (session !== rfb) return;
      connected = true;
      if (native) takePictures();
      setStatus("online", "已连接");
      showOverlay("等待第一帧画面…");
      const socket = session._sock?._websocket;
      session.anxBytes = 0;
      session.anxLastByte = performance.now();
      socket?.addEventListener("message", (event) => {
        session.anxBytes += event.data?.byteLength || 0;
        session.anxLastByte = performance.now();
      });
      let reported = null;
      let laneWasActive = false;
      let routeAsked = -Infinity;
      statsTimer = setInterval(() => {
        readStats();
        if (session === rfb) measureRtt(session);
        // a session that moves from a relay to the direct tunnel (resume/1) keeps its socket: the route
        // badge follows what the core says the device's streams use now, and so do the details while they show
        if (session === rfb && (link.relayed || !panel.hidden) && performance.now() - routeAsked >= ROUTE_POLL_MS) {
          routeAsked = performance.now();
          fetchJSON(`/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/route`, { quiet: true }).then((now) => {
            if (session !== rfb || !now || now.relayed === null) return;
            if (now.relayed !== link.relayed) commitBoundary();
            link = { ...link, relayed: now.relayed, tunnel: now.tunnel };
            drawStatus();
          }).catch(() => {});
        }
        // the host's rate control hears how this viewer keeps up (a host whose hello offers "feedback")
        if (session === rfb && h264 && session.anxDecoder && ext.has("feedback")) {
          const now = performance.now();
          // the source that draws now: the lane's video socket, else the inline decoder
          const separate = laneVideo?.video.active() ? laneVideo.video : null;
          const lane = decoder || separate;  // not through noVNC
          const message = lane ? feedbackMessage(lane.feedbackWindow(), separate?.renderQueue() ?? 0, session.anxBytes || 0, now, reported)
            : feedbackMessage(session.anxDecoder.feedbackWindow(), session.anxRenderQueue(), session.anxBytes || 0, now, reported);
          if (Boolean(lane) !== laneWasActive) {
            laneWasActive = Boolean(lane);
            commitBoundary();
            session.anxDecoder.resetCadenceBoundary?.();
          }
          const fenceProbe = session._sock?._anxFenceProbe;
          if (!lane && ext.has("commit-gaps/1")) {
            const gaps = session._display?._anxCommitObserver?.take();
            if (gaps) message.commitGaps = gaps;
          }
          const clockRows = fenceProbe?.takeClockRows?.();
          if (!lane && ext.has("commit-gaps/1") && clockRows) message.viewerFenceClock = clockRows;
          const viewerFence = fenceProbe?.take();
          const fenceRows = fenceProbe?.takeRows();
          if (!lane && viewerFence) message.viewerFence = viewerFence;
          if (!lane && fenceRows?.length && ext.has("fence-join/1")) message.viewerFenceRows = fenceRows;
          if (!lane) {
            const cadence = session.anxDecoder.takeCadence?.(now);
            if (cadence) message.cadence = cadence;  // older hosts ignore the optional field
          }
          reported = { bytes: session.anxBytes || 0, at: now };
          session.anxSendExt(message);
        }
        // JPEG and legacy hosts can still draw without ever calling our H.264 decoder.
        if (session.anxStats.painted > 0 && !session.anxDecoder?.received) session.anxEvents.firstPicture?.();
      }, FEEDBACK_MS);
      setTimeout(() => { if (session === rfb && connected) attempts = 0; }, 30000);
    });
    session.addEventListener("disconnect", (event) => {
      if (session !== rfb || leaving) return;
      clearInterval(statsTimer);
      closeLaneVideo();
      connected = false;
      resetClipboardWork();
      pending.fail("连接已断开");
      // 4404 + a reason (desktop-protocol.js closeOutcome): a host's refusal ("code:<x> <text>") says why
      // and waits for 重试 -- reconnecting by itself would only be refused again (a macOS permission is
      // granted in person at that Mac); the local core's tunnel / gateway failures reconnect as usual.
      const outcome = closeOutcome(session.anxClose, attempts);
      if (outcome?.kind === "refused") { refused(outcome.info); return; }
      if (outcome?.kind === "gateway" && !passive) { awaitGateway(outcome.hint); return; }
      if (outcome?.kind === "retry") { scheduleRetry(outcome.hint); return; }
      if (outcome?.kind === "failed") { cannotConnect(outcome.hint, outcome.title); return; }
      // noVNC calls every close from the other end clean. What this page ends itself never gets here, so it is a
      // process that died or was updated over there (or here): it is back within seconds.
      if (passive && event.detail?.clean) {
        setStatus("offline", "已断开");
        showOverlay("远程桌面已断开", { busy: false,
          action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } }, icon("refresh-cw", { size: 14 }), "重新连接") });
        return;
      }
      scheduleRetry();
    });
    session.addEventListener("securityfailure", (event) => toast(`远程桌面被拒绝：${event.detail?.reason || ""}`, { type: "bad" }));
  }

  // -- a tab nobody looks at does not stream for long
  let asleep = false;
  let sleepTimer = null;
  function sleep() {
    if (leaving || win.isShown(view) || (!connected && !retryTimer)) return;
    const last = picture();
    if (last) { poster.src = last; poster.hidden = false; }
    asleep = true;
    connecting += 1;  // a connect() under way stops
    clearTimeout(retryTimer);
    retryTimer = null;
    drop();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    requests.abort();
    clearTimeout(sleepTimer);
    stop();
    native?.close();
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("visibilitychange", commitBoundary);
    document.removeEventListener("fullscreenchange", commitBoundary);
    window.removeEventListener("resize", commitBoundary);
    window.removeEventListener("pageshow", commitBoundary);
    document.removeEventListener("keydown", escape);
    document.removeEventListener("fullscreenchange", fullscreenChanged);
    window.removeEventListener("focus", focused);
    window.removeEventListener("blur", left);
  }
  let disposed = false;

  const view = {
    el: root,
    right: el("div", { class: "tw-view-right" }, permTag, status, statusLive, ccButton),
    show(tab) {
      root.classList.remove("hidden");
      native?.show();
      clearTimeout(sleepTimer);
      drawTabs();
      if (Number.isInteger(tab.screen)) selectScreen(tab.screen);
      if (asleep) { asleep = false; attempts = 0; connect(); } else focused();
    },
    hide() {
      root.classList.add("hidden");
      native?.hide();
      closePanel();
      drawTabs();
      clearTimeout(sleepTimer);
      sleepTimer = setTimeout(sleep, SLEEP_MS);
    },
    focus() { rfb?.focus(); },
    /** a link to this device's desktop finds the window that shows all of it */
    scope: (tab) => (only ? { screen: tab.screen, only: true } : {}),
    describe: (tab, light) => ({ ...(Number.isInteger(tab.screen) ? { screen: tab.screen } : {}), only: Boolean(only) || ext.screens.length > 1,
      ...(native && !light && win.isShown(view) ? native.describe(win.tabsOf(view).length > 1) : {}),
      poster: light || !win.isShown(view) ? "" : picture() }),
    /** a tab of the same desktop joins this connection */
    take(other) {
      if (passive || other.kind !== "desktop" || other.device !== deviceId || (other.gateway || "") !== gateway) return null;
      if (app && other.picture) app.tell({ do: "close", id: other.picture });  // this view has its own
      const own = win.tabsOf(view);
      if (!Number.isInteger(other.screen)) return own[0];
      const here = own.find((tab) => tab.screen === other.screen);
      if (here) return here;
      only?.add(other.screen);
      elsewhere.delete(other.screen);
      const tab = win.addTab(view, other);
      tab.screen = other.screen;
      return tab;
    },
    menu: () => [...ext.screens.filter((s) => !win.tabsOf(view).some((tab) => tab.screen === s.index))
      .map((s) => ({ label: `屏幕 ${s.index + 1}（${s.width}×${s.height}）`, icon: "monitor", run: () => win.open({ kind: "desktop", device: deviceId, gateway, screen: s.index }) })),
    ...(canAddScreen() ? [{ label: "新建远程虚拟屏", icon: "plus", run: addVirtualScreen }] : [])],
    release(tab) {
      if (!win.tabsOf(view).length) { dispose(); return true; }
      if (!syncing && Number.isInteger(tab.screen)) { only?.delete(tab.screen); elsewhere.add(tab.screen); }
      return false;
    },
    dispose,
  };
  connect();
  return view;
}
