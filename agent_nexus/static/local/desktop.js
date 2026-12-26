// The client's 远程桌面: noVNC over the P2P tunnel to another device's built-in VNC (agent_nexus/vnc.py).
// The page fills the content area: a slim bar (device, one tab per monitor of the host, a few words of
// status, the 控制中心 button) over the remote screen. 控制中心 holds every control (画质, 帧率, view, keys,
// 剪贴板同步, the connection's details, 重连, full screen, 退出). A dropped connection reconnects by itself;
// a host that refuses (4404 + "code:<x>", e.g. a Mac without the screen-recording permission) gets its
// guidance and a 重试 button instead (desktop-protocol.js).
//
// The Agent Nexus extension (desktop-ext.js, docs/design.md §22.6) brings the host's monitors and its
// clipboard: a tab per monitor (switching sends {"t":"screen"} on the same connection -- no second punch;
// a reconnect asks for that monitor with ?screen=), a tab dragged out of the bar (or its menu's 在新窗口打开)
// opens that monitor alone in a window of its own (#/desktop/<id>?screen=n&solo=1), and Ctrl/Cmd+V on the
// remote screen first puts this machine's clipboard (text, an image, files uploaded into the host's
// clip_dir) on the host's, then sends the paste chord; a copy on the host lands in this clipboard, or as a
// 下载 chip for files.
import { desktopTransfers } from "/local/desktop-transfers.js";
import { mountViewerCaption } from "/ui/winbar.js";
import { el, mount, icon, fetchJSON, cachedJSON, toast, errorState, pill } from "/ui/ui.js";
import { osMark } from "/ui/os-icons.js";
import { InlineCommitGaps } from "/local/desktop-commit-gaps.js";
import { ENCODING_H264, armFirstPicture, withH264 } from "/local/desktop-rfb.js";
import { closeOutcome, codecLabel, displayDecoder, effectiveFps, fpsChoices, fpsTitle, hostLimit, linkStuck, macPermissionGaps, macPermissionText, statsText, statsTitle, STUCK_MS } from "/local/desktop-protocol.js";
import { ExtState, FEEDBACK_MS, PASTE_EVENT_MS, PendingClips, base64ToBytes, bytesToBase64, chromaRequest, classifyPaste, clipPath, draggedOut,
  feedbackMessage, filesChipText, h264444Codec, isPasteKey, pasteChord, screenTabs, shortStatus, soloFeatures, soloURL } from "/local/desktop-ext.js";
import { laneVideoSid, openLaneVideo, videoSocketURL } from "/local/desktop-video.js";
/** how often a relayed session asks whether it moved to the direct tunnel (ms) */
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
  if (!("VideoDecoder" in window)) return false;
  for (const hardwareAcceleration of ["prefer-hardware", "no-preference"]) {
    try {
      const result = await VideoDecoder.isConfigSupported({ codec: "avc1.42401f", codedWidth: 1920, codedHeight: 1080,
        optimizeForLatency: true, hardwareAcceleration });
      if (result.supported) return true;
    } catch { /* try the next */ }
  }
  return false;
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

/** The desktop socket; ``screen``: the host's monitor to show (web.py forwards ?screen= to the host). */
export function desktopSocketURL(deviceId, loc = location, screen = null, passive = false) {
  const scheme = loc.protocol === "https:" ? "wss" : "ws";
  const params = new URLSearchParams();
  if (Number.isInteger(screen) && screen >= 0) params.set("screen", String(screen));
  const query = params.size ? `?${params}` : "";
  return `${scheme}://${loc.host}/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/${passive ? "passive/" : ""}ws${query}`;
}

/** "2.4 Mbps" / "860 kbps" */
export function bitrateLabel(bitsPerSecond) {
  if (!(bitsPerSecond > 0)) return "0 kbps";
  return bitsPerSecond >= 1e6 ? `${(bitsPerSecond / 1e6).toFixed(bitsPerSecond >= 1e7 ? 0 : 1)} Mbps` : `${Math.round(bitsPerSecond / 1e3)} kbps`;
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
  if (!device.desktop) return `${device.display_name} 没有可共享的桌面（无桌面的服务器只能用终端），或客户端低于 0.5.0`;
  return "";
}

/** The Ubuntu launcher's window opens no second window: 在新窗口打开 goes to the browser there. */
const inGtk = () => window.__ANX_DESKTOP__?.shell === "gtk";

/** The page draws at once and connects as soon as the tunnel is prepared: the device list (a
 *  gateway round trip) is checked meanwhile instead of first. */
export async function desktopPage(ctx, { params, query, passive = false }) {
  const deviceId = params.device;
  const { page, shell: appShell } = ctx;
  const solo = query?.get?.("solo") === "1";
  const prepareURL = `/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/${passive ? "passive/" : ""}prepare`;
  const askedScreen = /^\d{1,2}$/.test(query?.get?.("screen") || "") ? Number(query.get("screen")) : null;
  const peer = deviceId.startsWith("peer.");
  const deviceCatalog = peer ? `/api/peer-network/device/${encodeURIComponent(deviceId)}` : "/api/devices";
  const back = peer ? "#/network" : "#/devices";
  appShell.setTitle("远程桌面", [{ label: peer ? "独立组网" : "设备", href: back }]);
  page.classList.add("wide", "page-desktop");
  // a monitor in a window of its own: only the remote screen, none of the console around it
  if (solo) document.documentElement.dataset.deskSolo = "1";

  const findDevice = (list) => (list?.devices || []).find((d) => d.device_id === deviceId) || null;
  let device = findDevice(cachedJSON(deviceCatalog));
  const filesBase = `/api/remote/devices/${encodeURIComponent(deviceId)}/files`;
  // the tunnel (and the socket's ticket) is prepared while the page loads, not after it
  const requests = new AbortController();
  ctx.onLeave(() => requests.abort());
  let preparing = peer ? null : fetchJSON(prepareURL,
    { method: "POST", quiet: true, keepCache: true, signal: requests.signal,
      headers: ctx.gatewayId ? { "X-ANX-Gateway": ctx.gatewayId } : {} })
    .catch((error) => ({ failed: error }));
  const h264Check = canDecodeH264();
  const prefs = { quality: DEFAULT_QUALITY, fps: 0, fit: true, clip: true, ...loadPrefs(deviceId) };
  /** 文字锐利 (4:4:4): asked only when this browser decodes it (canDecodeH264444) and the host offers it */
  let decode444 = null;
  /** 自动 (8) needs a device of this release (desktop/2: flow control, adaptive rate, scaling); an older
   *  one would take 8 as a fixed 14 Mbps at full size, so it gets 均衡 (6), as the old viewer sent. */
  const sentQuality = () => (prefs.quality === DEFAULT_QUALITY && !device?.desktop_auto ? 6 : prefs.quality);
  let failed = false;
  let leaving = false;
  fetchJSON(deviceCatalog, { quiet: true, signal: requests.signal }).then((list) => {
    if (leaving || requests.signal.aborted) return;
    device = findDevice(list) || device;
    drawName();
    drawMark();
    if (rfb) rfb.qualityLevel = sentQuality();
    drawFps();
    drawPermissions();
    const why = refusal(list, findDevice(list));
    if (why && !connected && !leaving) fail(new Error(why));
  }, () => { /* the connection says what is wrong */ });

  function fail(error) {
    if (failed) return;
    failed = true;
    stop();
    mount(page, el("div", { class: "page-head" }, el("div", { class: "titles" }, el("h1", {}, "远程桌面"))),
      errorState(error, () => { page.classList.remove("page-desktop"); desktopPage(ctx, { params, query, passive }); }));
    page.classList.remove("page-desktop");
  }

  let h264 = false;
  let jpegOnly = false;  // H.264 gave up on this page: JPEG from now on
  let connected = false;
  let rfb = null;
  const transfers = desktopTransfers((session) => !passive && !leaving && connected && session === rfb);
  let attempts = 0;
  /** each connect() takes a number; one that a newer call overtook stops at its next step */
  let connecting = 0;
  let retryTimer = null;
  let statsTimer = null;
  /** the UDP lane's video socket on the current connection (desktop-video.js openLaneVideo), or null: inline */
  let laneVideo = null;
  /** the extension on the current connection (desktop-ext.js): hello, the monitors */
  let ext = new ExtState(null);
  /** the monitor to show: the one asked for (?screen=), else the last one on this device; null = the host's main one */
  let screenIndex = askedScreen ?? (solo || !Number.isInteger(prefs.screen) ? null : prefs.screen);
  /** a tab clicked, until the host's screens message says it switched */
  let pendingScreen = null;
  const pending = new PendingClips();
  /** the route ({ relayed, route }) and the live numbers, for the status and 控制中心's details */
  let link = null;
  let liveFps = null;
  let statsLine = "";
  let decodeLine = "";
  let statusState = "connecting";
  let statusLabel = "连接中…";

  // -- the bar: device, monitor tabs, status, 控制中心
  const nameNode = el("span", { class: "desktop-name truncate" });
  const drawName = () => {
    const name = device?.display_name || deviceId;
    nameNode.textContent = name;
    nameNode.title = `${name}（${deviceId}）`;
    if (ctx.detached && !solo) document.title = `${name} · 远程桌面`;
    if (solo) document.title = `${name} · 屏幕 ${(screenIndex ?? 0) + 1}`;
  };
  drawName();
  const markNode = el("span", { class: "desktop-mark" }, icon("monitor", { size: 15 }));
  const drawMark = () => {
    const mark = device ? osMark(device.os_family) : null;
    if (mark) { markNode.innerHTML = mark.svg; markNode.title = mark.label; }
  };
  drawMark();
  const status = el("span", { class: "desktop-status" });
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
  const fitButton = el("button", { class: "desktop-btn", type: "button", onclick: () => {
    prefs.fit = !prefs.fit;
    savePrefs(deviceId, prefs);
    applyFit();
  } });
  const fullButton = el("button", { class: "desktop-btn", type: "button",
    onclick: () => { closePanel(); return document.fullscreenElement ? document.exitFullscreen() : shell.requestFullscreen?.(); } });
  const keys = el("div", { class: "desk-cc-keys" },
    keyItem("Ctrl+Alt+Del", "Ctrl + Alt + Del", () => rfb?.sendCtrlAltDel()),
    keyItem("Win", "Win（开始菜单）", () => tap(0xFFEB, "MetaLeft")),
    keyItem("Alt+Tab", "Alt + Tab", () => combo([[0xFFE9, "AltLeft"], [0xFF09, "Tab"]])),
    keyItem("Win+D", "Win + D（显示桌面）", () => combo([[0xFFEB, "MetaLeft"], [0x0064, "KeyD"]])),
    keyItem("PrtSc", "PrintScreen", () => tap(0xFF61, "PrintScreen")));
  function keyItem(label, title, run) {
    return el("button", { class: "desktop-btn", type: "button", title, onclick: () => { run(); closePanel(); rfb?.focus(); } }, label);
  }
  function tap(keysym, code) { rfb?.sendKey(keysym, code, true); rfb?.sendKey(keysym, code, false); }
  function combo(chord) {
    for (const [keysym, code] of chord) rfb?.sendKey(keysym, code, true);
    for (const [keysym, code] of [...chord].reverse()) rfb?.sendKey(keysym, code, false);
  }

  /** 文字锐利 (4:4:4): off by default (4:2:0 halves the color resolution -- colored text on a colored
   *  background blurs -- but costs a third fewer bits and decodes in hardware) */
  let chromaMode = null;  // what the host says it encodes ({"t":"chroma"}), null: not asked / not known
  let chromaAsked = false;  // "444" sent on this connection and not taken back (chromaRequest)
  let probedSize = "";  // the picture size decode444 was probed at
  const chromaSwitch = el("input", { type: "checkbox", role: "switch", checked: prefs.yuv444 === true,
    onchange: () => { prefs.yuv444 = chromaSwitch.checked; savePrefs(deviceId, prefs); sendChroma(); drawChroma(); } });
  const chromaHint = el("div", { class: "desk-cc-hint" });
  function drawChroma() {
    chromaHint.textContent = !prefs.yuv444 ? "全彩色度（4:4:4）：彩色文字更锐利，码率约高三分之一，多数电脑只能软解"
      : decode444 === false ? "这台电脑的浏览器解不了 4:4:4，仍为 4:2:0"
        : connected && ext.hello && !ext.has("yuv444") ? "对方版本较旧，不支持 4:4:4"
          : chromaMode === "420" ? "对方的编码器不支持 4:4:4，仍为 4:2:0"
            : chromaMode === "444" ? "已启用 4:4:4" : "连接后启用";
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
      decode444 = await canDecodeH264444(width, height);
      if (session !== rfb || !connected) return;
      drawChroma();
    }
    const mode = chromaRequest({ want: prefs.yuv444 === true, decodes: decode444, offered: ext.has("yuv444"), asked: chromaAsked });
    if (!mode || !session.anxSendExt({ t: "chroma", mode })) return;
    chromaAsked = mode === "444";
    if (mode === "420") chromaMode = null;
  }

  const clipSwitch = el("input", { type: "checkbox", role: "switch", checked: prefs.clip !== false,
    onchange: () => { prefs.clip = clipSwitch.checked; savePrefs(deviceId, prefs); drawClip(); } });
  const clipHint = el("div", { class: "desk-cc-hint" });
  function drawClip() {
    const features = ["clip-text", "clip-image", "clip-files"].filter((f) => ext.has(f));
    clipHint.textContent = !ext.hello ? (connected ? "对方版本较旧，不支持剪贴板同步" : "连接后可用")
      : !features.length ? "对方没有可用的剪贴板（Linux 需要 wl-clipboard 或 xclip）"
        : !clipSwitch.checked ? "已关闭：Ctrl+V 只发送按键"
          : `在远程画面里粘贴会先同步本机的${["文字", "图片", "文件"].filter((_, i) => ext.has(["clip-text", "clip-image", "clip-files"][i])).join("、")}；远程复制的内容同步到本机`;
  }

  const screensGroup = el("section", { class: "desk-cc-group" });
  const details = el("div", { class: "desk-cc-details mono" });
  const reconnectButton = el("button", { class: "desktop-btn", type: "button", onclick: () => { closePanel(); attempts = 0; connect(); } },
    icon("refresh-cw", { size: 14 }), "重新连接");
  const exitButton = el("button", { class: "desktop-btn danger", type: "button", "data-action": "exit",
    title: (solo || ctx.detached) ? "断开并关闭这个窗口" : "断开远程桌面并返回设备列表",
    onclick: () => {
      stop();
      if (document.fullscreenElement) document.exitFullscreen();
      if (solo || ctx.detached) {
        window.close();
        // a window the page did not open stays (a browser tab opened by hand): say so, offer to come back
        setTimeout(() => {
          if (window.closed) return;
          setStatus("offline", "已断开");
          showOverlay("已断开", { busy: false, hint: "可以关闭这个窗口了",
            action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { leaving = false; attempts = 0; connect(); } },
              icon("refresh-cw", { size: 14 }), "重新连接") });
        }, 500);
        return;
      }
      location.hash = back;
    } }, icon("log-out", { size: 14 }), solo ? "关闭" : "退出");

  const group = (title, ...rows) => el("section", { class: "desk-cc-group" }, el("h3", {}, title), ...rows);
  const row = (label, control) => el("label", { class: "desk-cc-row" }, el("span", { class: "desk-cc-label" }, label), control);
  const panel = el("div", { class: "desk-cc", id: `desk-cc-${deviceId}`, role: "dialog", "aria-label": "控制中心", hidden: true,
    onkeydown: (event) => { if (event.key === "Escape") { event.stopPropagation(); closePanel(true); } } },
  group("画面", row("画质", quality), row("帧率", fpsSelect), el("div", { class: "desk-cc-row" }, el("span", { class: "desk-cc-label" }, "视图"), fitButton, fullButton),
    el("label", { class: "desk-cc-row desk-cc-switch" }, chromaSwitch, el("span", {}, "文字锐利（4:4:4）")), chromaHint),
  screensGroup,
  group("发送按键", keys),
  group("剪贴板", el("label", { class: "desk-cc-row desk-cc-switch" }, clipSwitch, el("span", {}, "剪贴板同步")), clipHint),
  group("连接", details, el("div", { class: "desk-cc-row desk-cc-actions" }, reconnectButton, exitButton)));
  const ccButton = el("button", { class: "desktop-btn desk-cc-button", type: "button", title: "控制中心", "aria-label": "控制中心",
    "aria-haspopup": "dialog", "aria-expanded": "false", "aria-controls": panel.id,
    onclick: (event) => { event.stopPropagation(); if (panel.hidden) openPanel(); else closePanel(true); } }, icon("sliders-horizontal", { size: 16 }));
  function openPanel() {
    drawDetails();
    drawClip();
    drawChroma();
    drawScreenItems();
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
  const outside = (event) => {
    if (!panel.hidden && !panel.contains(event.target) && !ccButton.contains(event.target)) closePanel();
    if (!tabMenu.hidden && !tabMenu.contains(event.target)) tabMenu.hidden = true;
  };
  document.addEventListener("pointerdown", outside, true);
  const escape = (event) => {
    if (event.key !== "Escape") return;
    if (!tabMenu.hidden) { tabMenu.hidden = true; return; }
    if (!panel.hidden) closePanel(true);
  };
  document.addEventListener("keydown", escape);

  // -- the monitor tabs (one connection: the active tab owns it; switching sends {"t":"screen"})
  const tabs = el("div", { class: "desk-tabs", role: "tablist", "aria-label": "屏幕" });
  const tabMenu = el("div", { class: "desktop-menu desk-tab-menu", role: "menu", hidden: true });
  let drag = null;
  let addingScreen = false;
  function addVirtualScreen() {
    if (addingScreen || !rfb || !connected) return;
    addingScreen = true;
    drawTabs();
    const sent = rfb.anxSendExt({ t: "screen-add", width: 1920, height: 1080 });
    if (!sent) { addingScreen = false; drawTabs(); toast("连接尚未就绪", { type: "warn" }); return; }
    setTimeout(() => { if (addingScreen) { addingScreen = false; drawTabs(); } }, 6000);
  }
  function drawTabs() {
    let list = solo ? [] : screenTabs(ext.screens, ext.current, pendingScreen);
    const canAddScreen = Boolean(!solo && !passive && ext.hello?.virtualScreen);
    if (!solo && !list.length && ext.screens.length === 1 && canAddScreen) {
      const only = ext.screens[0];
      list = [{ index: only.index, label: "屏幕 1", title: `${only.name} · ${only.width}×${only.height}`, active: true, primary: only.primary }];
    }
    tabs.hidden = !list.length;
    const addBtn = canAddScreen ? el("button", {
      class: "desk-tab-add", type: "button", disabled: addingScreen,
      title: addingScreen ? "正在创建远程虚拟屏…" : "新建远程虚拟屏", "aria-label": "新建远程虚拟屏",
      onclick: addVirtualScreen,
    }, icon(addingScreen ? "loader-circle" : "plus", { size: 14 })) : null;
    mount(tabs, [...list.map((tab) => el("button", { class: `desk-tab${tab.active ? " active" : ""}`, type: "button", role: "tab",
      "aria-selected": String(tab.active), tabindex: tab.active ? "0" : "-1", title: `${tab.title}\n长按或拖出标签栏可在新窗口打开`,
      dataset: { index: tab.index },
      onclick: () => { if (drag?.moved) return; selectScreen(tab.index); },
      onkeydown: (event) => tabKey(event, tab.index, list),
      oncontextmenu: (event) => { event.preventDefault(); showTabMenu(tab.index, event.clientX, event.clientY); },
      onpointerdown: (event) => startDrag(event, tab.index) },
    tab.label, tab.primary ? el("span", { class: "desk-tab-dot", title: "主显示器" }) : null)), addBtn]);
    drawName();
  }
  function tabKey(event, index, list) {
    const at = list.findIndex((t) => t.index === index);
    const step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (step) {
      event.preventDefault();
      const next = list[(at + step + list.length) % list.length];
      selectScreen(next.index);
      tabs.querySelector(`[data-index="${next.index}"]`)?.focus();
    } else if ((event.key === "F10" && event.shiftKey) || event.key === "ContextMenu") {
      event.preventDefault();
      const box = event.currentTarget.getBoundingClientRect();
      showTabMenu(index, box.left, box.bottom);
    }
  }
  function startDrag(event, index) {
    if (event.button !== 0) return;
    const tab = event.currentTarget;
    drag = { index, x: event.clientX, y: event.clientY, moved: false, out: false, timer: null };
    tab.setPointerCapture?.(event.pointerId);
    // Long-press (320ms) lifts the tab immediately so touch/trackpad users can drag it out cleanly.
    drag.timer = setTimeout(() => {
      if (!drag || drag.moved) return;
      drag.moved = true;
      tab.classList.add("dragging");
      tabs.classList.add("is-dragging");
    }, 320);
    const move = (e) => {
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 6) {
        clearTimeout(drag.timer);
        drag.moved = true;
      }
      drag.out = drag.moved && draggedOut(bar.getBoundingClientRect(), e.clientX, e.clientY);
      tab.classList.toggle("dragging", drag.moved);
      tabs.classList.toggle("is-dragging", drag.moved);  // the tab leaves the strip's scroll box
      tab.classList.toggle("tearing", drag.out);
      if (drag.moved) tab.style.transform = `translate(${e.clientX - drag.x}px, ${e.clientY - drag.y}px)`;
    };
    const up = () => {
      clearTimeout(drag.timer);
      tab.removeEventListener("pointermove", move);
      tab.removeEventListener("pointerup", up);
      tab.removeEventListener("pointercancel", up);
      tab.classList.remove("dragging", "tearing");
      tabs.classList.remove("is-dragging");
      tab.style.transform = "";
      const done = drag;
      if (done.out) openSolo(done.index);
      setTimeout(() => { if (drag === done) drag = null; }, 0);  // the click that follows a drag is not a switch
    };
    tab.addEventListener("pointermove", move);
    tab.addEventListener("pointerup", up);
    tab.addEventListener("pointercancel", up);
  }
  const soloLabel = () => (inGtk() ? "在浏览器中打开" : "在新窗口打开");
  function showTabMenu(index, x, y) {
    mount(tabMenu, el("button", { class: "desktop-menu-item", type: "button", role: "menuitem",
      onclick: () => { tabMenu.hidden = true; openSolo(index); } }, icon("external-link", { size: 14 }), ` ${soloLabel()}`));
    const box = shell.getBoundingClientRect();
    tabMenu.style.left = `${Math.max(4, x - box.left)}px`;
    tabMenu.style.top = `${Math.max(4, y - box.top)}px`;
    tabMenu.hidden = false;
    tabMenu.querySelector("button")?.focus();
  }
  function drawScreenItems() {
    const list = solo ? [] : screenTabs(ext.screens, ext.current, pendingScreen);
    screensGroup.hidden = !list.length;
    if (!list.length) return;
    mount(screensGroup, el("h3", {}, "屏幕"), el("div", { class: "desk-cc-row desk-cc-wrap" }, list.map((tab) =>
      el("button", { class: `desktop-btn${tab.active ? " active" : ""}`, type: "button", title: `${soloLabel()}：${tab.title}`,
        onclick: () => { closePanel(); openSolo(tab.index); } }, icon("external-link", { size: 13 }), tab.label))));
  }
  let pendingScreenAt = 0;
  function selectScreen(index) {
    if (index === (pendingScreen ?? ext.current)) return;
    screenIndex = index;
    if (!solo) { prefs.screen = index; savePrefs(deviceId, prefs); }
    if (rfb?.anxSendExt({ t: "screen", index })) {
      pendingScreen = index;
      pendingScreenAt = Date.now();
      setTimeout(() => { if (pendingScreen === index) { pendingScreen = null; drawTabs(); } }, 8000);
    }
    drawTabs();
    rfb?.focus();
  }
  /** One monitor alone in a new window (Tauri: console_window.rs opens it; the Ubuntu launcher: the browser). */
  function openSolo(index) {
    const screenInfo = ext.screens.find((s) => s.index === index);
    if (passive) return false; // Never open an ordinary (input-capable) monitor window.
    const bound = ctx.gatewayId ? "&gateway=" + encodeURIComponent(ctx.gatewayId) : "";
    const name = "anx-screen-" + encodeURIComponent(JSON.stringify([ctx.gatewayId || "", deviceId, index]));
    const opened = window.open(soloURL(location.href, deviceId, index) + bound, name,
      soloFeatures(screenInfo, { width: window.screen?.availWidth, height: window.screen?.availHeight }));
    if (!opened && !window.__ANX_DESKTOP__ && !window.__ANX_NATIVE_POPUPS__) toast("浏览器拦截了新窗口：请允许这个页面打开弹出窗口", { type: "warn" });
    // the monitor this window showed went to its own window: this one moves on to another
    const others = ext.screens.filter((s) => s.index !== index);
    if (index === ext.current && others.length) selectScreen((others.find((s) => s.primary) || others[0]).index);
  }

  const captionDrag = el("div", { "aria-hidden": "true" });
  const bar = el("div", { class: "desktop-bar" },
    el("div", { class: "desktop-bar-left" }, markNode, nameNode, tabs),
    el("div", { class: "desktop-bar-right" }, permTag, status, statusLive, ccButton));
  let unmountCaption = null;
  if (window.__ANX_VIEWER_CAPTION__ && (solo || ctx.detached)) {
    bar.insertBefore(captionDrag, bar.lastElementChild);
    unmountCaption = mountViewerCaption(bar, captionDrag, () => exitButton.click());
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
  const reveal = el("div", { class: "desktop-reveal", "aria-hidden": "true" });
  const shell = el("div", { class: `desktop-shell${solo ? " is-solo" : ""}` }, reveal, bar, panel, tabMenu,
    el("div", { class: "desktop-stage" }, screen, overlay, clipChip));
  mount(page, shell);

  function showOverlay(text, { hint = "", busy = true, action = null, steps = [], notes = [] } = {}) {
    overlay.hidden = false;
    spinner.hidden = !busy;
    overlayText.textContent = text;
    overlayHint.textContent = hint;
    mount(overlaySteps, steps.length ? el("ol", {}, steps.map((step) => el("li", {}, step))) : null,
      notes.map((note) => el("p", {}, note)));
    mount(overlayAction, action);
  }
  function hideOverlay() { overlay.hidden = true; }
  showOverlay("正在建立直连…", { hint: "首次连接要打洞，可能需要几秒" });

  function applyFit() {
    fitButton.title = prefs.fit ? "当前：适应窗口（点击改为原始大小）" : "当前：原始大小（点击改为适应窗口）";
    mount(fitButton, icon(prefs.fit ? "minimize" : "maximize", { size: 14 }), prefs.fit ? "适应窗口" : "原始大小");
    screen.classList.toggle("native", !prefs.fit);
    if (rfb) { rfb.scaleViewport = prefs.fit; rfb.clipViewport = false; }
  }
  applyFit();
  drawFps();
  drawTabs();
  const fullscreenChanged = () => {
    const on = document.fullscreenElement === shell;
    mount(fullButton, icon(on ? "minimize-2" : "maximize", { size: 14 }), on ? "退出全屏" : "全屏");
    fullButton.title = on ? "退出全屏（Esc）" : "全屏";
  };
  document.addEventListener("fullscreenchange", fullscreenChanged);
  fullscreenChanged();

  // -- the status: a few words in the bar, the details in its tooltip and in 控制中心
  function setStatus(state, label) {
    if (state !== statusState || label !== statusLabel) statusLive.textContent = state === "online" ? "已连接" : label || "";
    statusState = state;
    statusLabel = label;
    if (state !== "online") liveFps = null;
    drawStatus();
  }
  function routeText() {
    if (!link) return "";
    if (peer) return "去中心化网络 · 端到端加密，不经过网关";
    return link.relayed ? `中转 · ${link.route}（端到端加密）` : `直连 · ${link.route}（不经过网关）`;
  }
  function drawStatus() {
    const short = statusState === "online" ? shortStatus({ state: "online", relayed: link ? link.relayed : null, fps: liveFps })
      : shortStatus({ state: statusState === "connecting" && attempts ? "reconnecting" : statusState, label: statusLabel });
    mount(status, pill(statusState, short));
    status.title = [routeText(), statsLine, decodeLine, ext.current !== null && ext.screens.length > 1 ? `屏幕 ${ext.current + 1}` : ""]
      .filter(Boolean).join("\n") || statusLabel;
    if (!panel.hidden) drawDetails();
  }
  function drawDetails() {
    const current = ext.screens.find((s) => s.index === ext.current);
    mount(details, [
      ["状态", statusState === "online" ? "已连接" : statusLabel],
      ["线路", routeText() || "—"],
      ["画面", statsLine || "—"],
      ["解码", decodeLine || "—"],
      current ? ["屏幕", `${current.name} · ${current.width}×${current.height}`] : null,
    ].filter(Boolean).map(([k, v]) => el("div", { class: "desk-cc-detail" }, el("span", {}, k), el("span", { class: "truncate", title: v }, v))));
  }

  // -- live numbers: updates per second and bits per second, from the socket and the decoder
  let sample = null;
  let windowAt = 0;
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
    const lane = laneVideo?.video;
    const decoder = displayDecoder(rfb.anxDecoder, lane);
    if (sample) {
      const seconds = (now - sample.at) / 1000;
      const fps = Math.round(((h264 ? decoded - sample.decoded : updates - sample.updates)) / seconds);
      const bits = ((bytes - sample.bytes) * 8) / seconds;
      // a still screen is 静止 (heartbeats keep the bit rate above 0); 连接中断？ only when a host that
      // sends heartbeats (desktop/3) sent nothing at all for a while
      statsLine = statsText({ codec: codecLabel(h264, decoder), fps, bits,
        silentMs: now - (rfb.anxLastByte || now), heartbeats: Boolean(device?.desktop_fps) }, bitrateLabel);
      liveFps = fps;
    }
    // the viewer's side (decode queue, longest gap, dropped pictures), once a second
    if (h264 && decoder && now - windowAt >= 1000) {
      windowAt = now;
      const inlineWindow = rfb.anxDecoder.takeWindow();
      const laneWindow = lane?.decoder.takeWindow();
      const current = decoder === rfb.anxDecoder ? inlineWindow : laneWindow;
      decodeLine = (decoder === rfb.anxDecoder ? "RFB" : "独立视频") + " · " + statsTitle(current).split("\n")[1];
    }
    sample = { at: now, bytes, updates, decoded };
    drawStatus();
    // a host that sends heartbeats went silent while the socket still looks open: the session is wedged
    // (the picture would stay as it is and take no clicks) -- drop it and reconnect with the usual
    // back-off (RECONNECT_DELAYS, then 连接中断 with 重新连接) rather than wait for a close. The host
    // beats on while its capture fails too (lock screen, UAC), so that is not taken for wedged.
    if (linkStuck({ silentMs: now - (rfb.anxLastByte || now), heartbeats: Boolean(device?.desktop_fps),
      visible: document.visibilityState !== "hidden" })) {
      console.warn("remote desktop: nothing from the host for", Math.round(now - rfb.anxLastByte), "ms; reconnecting");
      dropStuck();
    }
  }

  /** The session went silent (linkStuck): close it without its disconnect handler, then scheduleRetry. */
  function dropStuck() {
    clearInterval(statsTimer);
    const old = rfb;
    rfb = null;
    connected = false;
    closeLaneVideo();
    pending.fail("连接已断开");
    try { old?.disconnect(); } catch { /* already closed */ }
    scheduleRetry(`对方 ${Math.round(STUCK_MS / 1000)} 秒没有任何数据（会话卡住），正在重新连接`);
  }

  function closeLaneVideo() {
    const old = laneVideo;
    laneVideo = null;
    old?.close();
  }

  /** The core runs the UDP lane for this session (hello.laneWs) and this browser decodes H.264: the lane's
   *  frames on a socket of their own, drawn newest first (desktop-video.js). Anything that fails there leaves
   *  the video inline -- the core moves the frames back into the RFB stream when the socket closes. */
  function startLaneVideo(session) {
    const sid = laneVideoSid(ext.hello, h264 && !jpegOnly);
    if (!sid || session !== rfb || !session.anxDecoder || laneVideo?.sid === sid) return;
    closeLaneVideo();
    const handle = openLaneVideo(videoSocketURL(deviceId, sid), {
      api: session.anxDecoder.api,
      draw: (frame, width, height) => (session === rfb ? session.anxDrawVideo(frame, width, height) : true),
      size: () => [session._fbWidth, session._fbHeight],
      events: { giveUp: () => { if (laneVideo === handle) closeLaneVideo(); } },
    }, {
      onClose: () => { if (laneVideo === handle) laneVideo = null; },
      onBytes: (n) => { session.anxBytes = (session.anxBytes || 0) + n; session.anxLastByte = performance.now(); },
    });
    handle.sid = sid;
    laneVideo = handle;
    session.anxEvents.inlineVideo = () => { if (session === rfb) laneVideo?.video.reset(); };
  }

  function resetClipboardWork() {
    transfers.reset();
    localWrite = null;
    lastHostText = null;
    clearTimeout(pasteTimer);
    pasteTimer = null;
    heldKey = heldModifier = null;
    hideChip();
  }

  function stop() {
    leaving = true;
    if (!passive) document.removeEventListener("paste", onDocumentPaste);
    resetClipboardWork();
    closeLaneVideo();
    clearTimeout(retryTimer);
    clearInterval(statsTimer);
    pending.fail("连接已断开");
    try { rfb?.disconnect(); } catch { /* closed */ }
    rfb = null;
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
    setStatus(info.grantable ? "needs_login" : "error", info.grantable ? "需要授权" : "无法共享");
    showOverlay(info.title, { busy: false, hint: info.hint, steps: info.steps, notes: info.notes,
      action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } },
        icon("refresh-cw", { size: 14 }), "重试") });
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
        drawClip(); sendChroma();
        if (session.anxDecoder) session.anxDecoder.skipBacklog = ext.has("kf");
        startLaneVideo(session);
      }
      else if (action.do === "chroma") { chromaMode = action.mode; drawChroma(); }
      else if (action.do === "screens") {
        // Ignore stale in-flight screens notifications from the old monitor while a switch is pending.
        if (pendingScreen !== null && ext.current !== pendingScreen && Date.now() - pendingScreenAt < 3500) {
          drawTabs();
          if (!panel.hidden) drawScreenItems();
          continue;
        }
        pendingScreen = null;
        if (ext.current !== null) screenIndex = ext.current;
        drawTabs();
        if (!panel.hidden) drawScreenItems();
        drawStatus();
      } else if (action.do === "screen-add-result") {
        addingScreen = false;
        if (action.ok) {
          toast("已创建远程虚拟屏");
        } else {
          toast(action.error || "无法创建远程虚拟屏", { type: "warn", timeout: 8000 });
        }
        drawTabs();
      } else if (action.do === "clip-done") pending.settle(action.id, action.ok, action.error);
      else if (action.do === "host-clip" && !passive && prefs.clip !== false) hostCopied(session, action.clip);
    }
  }

  // -- paste: this clipboard to the host's, then the paste chord (Ctrl+V; Cmd+V on a Mac host)
  const clipOn = () => Boolean(!passive && rfb && connected && prefs.clip !== false
    && (ext.has("clip-text") || ext.has("clip-image") || ext.has("clip-files")));
  /** the text the host copied last: pasting it back needs no clip message */
  let lastHostText = null;
  let heldKey = null;
  let pasteTimer = null;
  /** the modifier of the Ctrl/Cmd+V just held back: noVNC already sent it down to the host */
  let heldModifier = null;
  function sendChord() {
    const mac = ext.hello?.hostOs === "darwin";
    // Cmd on a Mac viewer is the host's Win key (Win+Ctrl+V is another shortcut there), Ctrl on a Mac host is
    // not its paste key: let go of the one that does not belong first
    if (heldModifier === "meta" && !mac) rfb?.sendKey(0xFFEB, "MetaLeft", false);
    if (heldModifier === "ctrl" && mac) rfb?.sendKey(0xFFE3, "ControlLeft", false);
    heldModifier = null;
    combo(pasteChord(ext.hello?.hostOs));
  }
  async function fallbackClipboardPaste() {
    if (!clipOn()) { sendChord(); return; }
    const owner = rfb;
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
    heldModifier = event.metaKey ? "meta" : "ctrl";
    clearTimeout(pasteTimer);
    pasteTimer = setTimeout(() => { pasteTimer = null; fallbackClipboardPaste(); }, PASTE_EVENT_MS);
  }
  function keyUp(event) {
    if (heldKey && event.code === heldKey) { event.stopPropagation(); heldKey = null; }
  }
  function onPaste(event) {
    if (!clipOn()) return;
    event.preventDefault();
    clearTimeout(pasteTimer);
    pasteTimer = null;
    const data = event.clipboardData;
    const files = [...(data?.files || [])];
    const what = classifyPaste({ text: data?.getData("text/plain") || "", files }, (f) => ext.has(f));
    if (!what || (what.kind === "text" && what.text === lastHostText)) { sendChord(); return; }
    const owner = rfb;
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
    if (!clipOn()) return;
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

  // -- copy on the host: to this clipboard (when the page has focus, else on the next focus), files as a chip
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
  let localWrite = null;
  function writeLocal(run, what) {
    const owner = rfb;
    const attempt = () => {
      if (!transfers.active(owner)) return;
      return run().then(() => { if (localWrite === attempt) localWrite = null; }, () => {
        if (localWrite === attempt) localWrite = null;
        if (!transfers.active(owner)) return;
        // refused (no focus, no permission): a click is a user gesture, which the clipboard takes
        showChip(`远程复制了${what}`, { label: "复制到本机", timeout: 30000,
          action: () => { if (transfers.active(owner)) run().then(() => { hideChip(); toast(`已复制${what}`); }, (e) => toast(`无法写入剪贴板：${e.message || e}`, { type: "bad" })); } });
      });
    };
    if (document.hasFocus()) attempt();
    else localWrite = attempt;
  }
  const focused = () => { if (localWrite) localWrite(); };
  if (!passive) window.addEventListener("focus", focused);
  function hostCopied(owner, clip) {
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
      showChip(filesChipText(clip.files).replace(/ · 下载$/, ""), { label: "下载", timeout: 60000, action: () => downloadFiles(owner, clip.files) });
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
    sample = null;
    statsLine = "";
    decodeLine = "";
    mount(screen);
    setStatus("connecting", attempts ? "重连中…" : "连接中…");
    showOverlay(attempts ? `正在重连（第 ${attempts} 次）…` : peer ? "正在连接独立设备…" : "正在建立直连…",
      { hint: attempts || peer ? "" : "首次连接要打洞，可能需要几秒" });
    let RFB;
    try {
      // Independent streams authenticate at open; a duplicate probe doesn't
      // warm a socket or reserve a ticket on that route.
      const prepared = peer ? { route: "去中心化网络", relayed: null } : preparing ? await preparing
        : await fetchJSON(prepareURL,
          { method: "POST", quiet: true, keepCache: true, signal: requests.signal,
          headers: ctx.gatewayId ? { "X-ANX-Gateway": ctx.gatewayId } : {} });
      preparing = null;  // a reconnect prepares again
      if (prepared.failed) throw prepared.failed;
      if (passive && prepared.passive_desktop !== true) throw new Error("Passive desktop unavailable");
      link = { relayed: peer ? null : Boolean(prepared.relayed), route: prepared.route || "" };
      drawStatus();
      [RFB, h264] = await Promise.all([loadNoVNC(), h264Check.then((ok) => ok && !jpegOnly)]);
    } catch (error) {
      if (leaving || turn !== connecting) return;
      if (attempts > 0) { scheduleRetry(error.message); return; }  // reconnecting: keep trying by itself
      cannotConnect(error.message);
      return;
    }
    if (leaving || turn !== connecting) return;
    showOverlay("正在打开画面…");
    const viewerURL = new URL(desktopSocketURL(deviceId, location, screenIndex, passive));
    if (ctx.gatewayId) viewerURL.searchParams.set("gateway_id", ctx.gatewayId);
    const session = new RFB(screen, viewerURL.href, { wsProtocols: ["binary"], anxPassive: passive });
    rfb = session;
    if (!passive) transfers.begin(session);
    ext = new ExtState(screenIndex);
    pendingScreen = null;
    chromaMode = null;
    chromaAsked = false;
    session.anxH264 = h264;
    session.scaleViewport = prefs.fit;
    session.resizeSession = false;
    session.qualityLevel = sentQuality();
    session.compressionLevel = 2;
    session.focusOnClick = true;
    session.anxSetFps(prefs.fps, device);
    session.background = "#000";
    session.anxEvents.ext = (message) => onExt(session, message);
    session.anxEvents.software = () => {
      if (session === rfb && connected) toast(`H.264 ${session.anxDecoder.fallbackReason}，已改为软件解码优先`, { type: "warn" });
    };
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
        toast("这台电脑的浏览器解不了 4:4:4 画面，已改回 4:2:0", { type: "warn" });
        return;
      }
      jpegOnly = true;
      toast("这台电脑解不了 H.264 画面，已改用 JPEG", { type: "warn" });
      connect();
    };
    armFirstPicture(session, () => session === rfb && connected && !leaving, () => {
      ctx.remoteReady?.(deviceId, "desktop");
      hideOverlay();
      session.focus();
    });
    session.addEventListener("connect", () => {
      if (session !== rfb) return;
      connected = true;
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
      let routeAsked = performance.now();
      statsTimer = setInterval(() => {
        readStats();
        // a session that moves from a relay to the direct tunnel (resume/1) keeps its socket: the route
        // badge follows what the core says the device's streams use now
        if (session === rfb && link.relayed && performance.now() - routeAsked >= ROUTE_POLL_MS) {
          routeAsked = performance.now();
          fetchJSON(`/api/remote/devices/${encodeURIComponent(deviceId)}/desktop/route`, { quiet: true }).then((now) => {
            if (session !== rfb || !now || now.relayed !== false || !now.route) return;
            commitBoundary();
            link = { relayed: false, route: now.route };
            drawStatus();
          }).catch(() => {});
        }
        // the host's rate control hears how this viewer keeps up (a host whose hello offers "feedback")
        if (session === rfb && h264 && session.anxDecoder && ext.has("feedback")) {
          const now = performance.now();
          // the source that draws now: the lane's video socket, else the inline decoder
          const lane = laneVideo?.video.active() ? laneVideo.video : null;
          const message = lane ? feedbackMessage(lane.feedbackWindow(), lane.renderQueue(), session.anxBytes || 0, now, reported)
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
        if (session.anxStats.updates > 0 && !session.anxDecoder?.received) session.anxEvents.firstPicture?.();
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
      if (outcome?.kind === "retry") { scheduleRetry(outcome.hint); return; }
      if (outcome?.kind === "failed") { cannotConnect(outcome.hint, outcome.title); return; }
      if (event.detail?.clean) {
        setStatus("offline", "已断开");
        showOverlay("远程桌面已断开", { busy: false,
          action: el("button", { class: "btn btn-primary", type: "button", onclick: () => { attempts = 0; connect(); } }, icon("refresh-cw", { size: 14 }), "重新连接") });
        return;
      }
      scheduleRetry();
    });
    session.addEventListener("securityfailure", (event) => toast(`远程桌面被拒绝：${event.detail?.reason || ""}`, { type: "bad" }));
  }
  connect();

  ctx.onLeave(() => {
    unmountCaption?.();
    stop();
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("visibilitychange", commitBoundary);
    document.removeEventListener("fullscreenchange", commitBoundary);
    window.removeEventListener("resize", commitBoundary);
    window.removeEventListener("pageshow", commitBoundary);
    document.removeEventListener("keydown", escape);
    document.removeEventListener("fullscreenchange", fullscreenChanged);
    window.removeEventListener("focus", focused);
    delete document.documentElement.dataset.deskSolo;
    page.classList.remove("wide", "page-desktop");
  });
}
