// The 远程桌面 viewer's side of the private RFB extensions (agent_nexus/vnc.py, docs/design.md §22) and
// the words for a host's refusal. No DOM and no /ui/ imports: node's tests load it as it is.
//
//   * 帧率: the viewer asks for a frame rate with the pseudo-encoding ANX_FPS_BASE - fps (none sent, or 0,
//     is 自动) and opts into idle heartbeats with ANX_KEEPALIVE. Hosts with desktop/3 understand both;
//     an older one ignores unknown pseudo-encodings, but it caps at 60 anyway, so nothing is sent to it.
//   * 拒绝: a host that will not share its desktop closes the viewer's socket with 4404 and the reason
//     "code:<x> <text>" (remote.desktop_close_reason, at most 123 bytes -- too short for Chinese, so the
//     ASCII code comes first and the guidance is worded here).
import { CODEC_NAMES } from "./desktop-codecs.js";

/** Must match vnc.ANX_FPS_BASE / ANX_FPS_MAX / ANX_KEEPALIVE (tests/test_desktop_viewer.cjs checks). */
export const ANX_FPS_BASE = -0x414E5000;
export const ANX_FPS_MAX = 240;
export const ANX_KEEPALIVE = ANX_FPS_BASE + 1;
/** Must match vnc.ANX_VIDEO: this viewer sends {"t":"fb"} reports and draws only the newest picture, so a
 *  host of this release may give 自动 its native size, high ceiling and fast ramp (an older viewer's 自动
 *  keeps the old profile). Always listed: an older host ignores it. */
export const ANX_VIDEO = ANX_FPS_BASE + 2;
/** Must match vnc.ANX_CODECS: the codecs better than H.264 that the viewer wants, in its order. */
export const ANX_CODECS = { av1: ANX_FPS_BASE + 3, hevc: ANX_FPS_BASE + 4 };
/** the 帧率 menu (0 = 自动: the host adapts 15-60 to the link) */
export const FPS_CHOICES = [0, 15, 30, 60, 90, 120, 144];
/** what a host without desktop/3 can do (its loop is fixed at 60) */
export const LEGACY_FPS_MAX = 60;
/** Pointer moves go out at least this many ms apart, in place of noVNC's 17: a mouse that reports 125 times a second is
 *  never held back, one that reports 1000 times sends every fifth position. */
export const MOVE_GAP = 5;
/** the WebSocket close code of a refused desktop (remote.p2p_desktop) */
export const CLOSE_REFUSED = 4404;
/** the local core's code while its link to the gateway is away (web.py gateway_ready) */
export const GATEWAY_AWAY = "hub_reconnecting";

/** The 帧率 choices this device can take: 90 and above only from a desktop/3 host. */
export function fpsChoices(device) {
  return FPS_CHOICES.filter((fps) => fps <= LEGACY_FPS_MAX || device?.desktop_fps);
}

/** The frame rate that applies with this device: the saved one, held to what the host can do. */
export function effectiveFps(fps, device) {
  const wanted = Math.max(0, Math.min(ANX_FPS_MAX, Math.round(Number(fps) || 0)));
  return device?.desktop_fps ? wanted : Math.min(wanted, LEGACY_FPS_MAX);
}

/** The pseudo-encodings to add to SetEncodings: none for a host without desktop/3 (or not known yet --
 *  the page sends them again once the device list says), else the heartbeat opt-in and the frame rate
 *  (自动 sends none, which a host reads as 自动). */
export function fpsEncodings(fps, device) {
  if (!device?.desktop_fps) return [];
  const rate = effectiveFps(fps, device);
  return rate > 0 ? [ANX_FPS_BASE - rate, ANX_KEEPALIVE] : [ANX_KEEPALIVE];
}

/** The host's capture limit (device.desktop_hz, its monitor's refresh rate), or 0 when it does not say. */
export function hostLimit(device) {
  const hz = Number(device?.desktop_hz);
  return Number.isInteger(hz) && hz > 1 ? hz : 0;
}

/** The 帧率 control's tooltip for the rate that applies (0 = 自动): with 主机上限 N fps when the host's
 *  monitor refreshes slower than asked (no more pictures than that; the faster rate still cuts latency). */
export function fpsTitle(shown, device) {
  const limit = hostLimit(device);
  const cap = limit ? `主机上限 ${limit} fps（对方显示器刷新率）` : "";
  if (!shown) {
    if (!limit) return "自动：按网速在 15–60 fps 之间调整";
    return limit >= 90 ? `自动：按网速在 15–60 fps 之间调整，网络一直很好时到 ${limit} fps（${cap}）`
      : `自动：按网速在 15–${Math.min(LEGACY_FPS_MAX, limit)} fps 之间调整（${cap}）`;
  }
  if (device && !device.desktop_fps) return "对方客户端版本较旧，最高 60 fps（升级后可选 90–144）";
  if (limit && shown > limit) return `${cap}：选 ${shown} fps 不会多出画面，主要是降低延迟；码率随帧率提高`;
  return shown > LEGACY_FPS_MAX ? `${shown} fps：码率随帧率提高` : `最高 ${shown} fps`;
}

/** A desktop/3 host sends a heartbeat every 200 ms even on a still screen: nothing at all for this long
 *  while the page is visible means the session is wedged (the socket still looks open) -- the page
 *  reconnects by itself instead of showing one picture that takes no clicks. */
export const STUCK_MS = 10000;

/** Whether to reconnect a session that went silent ({ silentMs, heartbeats, visible }). */
export function linkStuck({ silentMs = 0, heartbeats = false, visible = true }) {
  return Boolean(heartbeats && visible && silentMs >= STUCK_MS);
}

/** WebCodecs exposes a preference, not the actual backend. A still lane remains the source until
 *  an inline rectangle resets lastDrawn, even after LaneVideo.active() times out for rate feedback. */
export function displayDecoder(inline, lane) {
  return lane?.lastDrawn != null ? lane.decoder : inline;
}

/** heartbeats come every 200 ms while still: this long without a byte means the link is gone */
export const SILENT_MS = 3000;

/** "2.4 Mbps" / "860 kbps" */
export function bitrateLabel(bitsPerSecond) {
  if (!(bitsPerSecond > 0)) return "0 kbps";
  return bitsPerSecond >= 1e6 ? `${(bitsPerSecond / 1e6).toFixed(bitsPerSecond >= 1e7 ? 0 : 1)} Mbps` : `${Math.round(bitsPerSecond / 1e3)} kbps`;
}

/** the live numbers the bar (and the picture) can show, in this order, and the ones it shows unless told otherwise */
export const LIVE_FACTS = ["线路", "帧率", "延迟", "码率", "丢帧", "解码"];
export const LIVE_SHOWN = LIVE_FACTS.slice(0, 3);

/** Each of them in as few characters as will do, "" while not known. ``relayed``: null in a mesh. */
export function liveFacts({ relayed = null, fps = null, rtt = null, bits = null, window = null }) {
  const ms = (value) => `${Math.max(1, Math.round(value))}ms`;
  return {
    线路: relayed === null ? "已连接" : relayed ? "中转" : "直连",
    帧率: fps === null ? "" : fps > 0 ? `${fps}fps` : "静止",
    延迟: rtt === null ? "" : ms(rtt),
    码率: bits === null ? "" : bitrateLabel(bits),
    丢帧: window ? `丢 ${window.dropped}` : "",
    解码: window?.outputP95 == null ? "" : `解码 ${ms(window.outputP95)}`,
  };
}

/** 控制中心's details while connected, [[name, value], ...]: names and values only, "—" while not known.
 *  ``silentMs``: since the host's last byte, when it is one that sends heartbeats; ``relayed``: null in a mesh;
 *  ``tunnel``: [this machine's, the peer's] address and port, null when the core does not say; ``screen``:
 *  { name, width, height }; ``hardware``: this browser decodes the picture's codec in hardware; ``decoder``: the one that
 *  draws, ``window`` its takeWindow, ``lane`` whether that is the video socket's (``native``: the app's). */
export function connectionFacts({ silentMs = 0, relayed, tunnel, rtt, screen, h264, hardware, fps, bits, decoder, window, lane }) {
  const channel = decoder?.native ? "原生" : lane ? "独立" : "RFB";
  const ms = (value) => (value == null ? "—" : `${Math.max(1, Math.round(value))} ms`);
  return [
    ["状态", silentMs >= SILENT_MS ? "无响应" : "已连接"],
    ["线路", relayed === null ? "去中心化网络" : relayed ? "中转" : "直连"],
    ...(tunnel ? [["隧道", tunnel.join(" → ")]] : []),
    ["延迟", ms(rtt)],
    ["屏幕", [screen.name, `${screen.width}×${screen.height}`].filter(Boolean).join(" ")],
    ["编码", h264 ? CODEC_NAMES[decoder?.codec] || CODEC_NAMES.h264 : "JPEG"],
    ["帧率", fps == null ? "—" : fps > 0 ? `${fps} fps` : "静止"],
    ["码率", bits == null ? "—" : bitrateLabel(bits)],
    ["解码方式", h264 && hardware && !decoder?.software ? "硬件解码" : "软件解码"],
    ...(h264 ? [
      ["视频通道", channel],
      ["解码延迟", ms(window?.outputP95)],
      ["解码队列", window ? `${window.queue}，最长 ${window.queueMax}` : "—"],
      ["最长间隔", window ? `${window.gapMax} ms` : "—"],
      ["丢帧", window ? String(window.dropped) : "—"],
    ] : []),
  ];
}

/** "code:mac_screen_permission 这台设备…" ->{ code: "mac_screen_permission", text: "这台设备…" }; a reason
 *  without a code (an older host) is all text. */
export function parseCloseReason(reason) {
  const match = /^code:([A-Za-z0-9_.-]+)(?:\s+([\s\S]*))?$/.exec(String(reason || ""));
  return match ? { code: match[1], text: (match[2] || "").trim() } : { code: "", text: String(reason || "").trim() };
}

const MAC_UNSIGNED = "未正式签名的版本每次更新后，macOS 会把它当成新程序：在列表里选中 Agent Nexus 点「−」删掉，再点「+」加回来，然后重新打开 Agent Nexus。";
const MAC_IN_PERSON = "这一步必须有人在那台 Mac 前点，远程无法代为授权。";

/** What each refusal code means for the person at the viewer. ``grantable``: the owner fixes it at the
 *  machine (a macOS privacy permission), then 重试 works without anything else changing. */
export const REFUSALS = {
  mac_screen_permission: {
    grantable: true,
    title: "这台 Mac 还没有允许 Agent Nexus 录制屏幕",
    hint: "macOS 不给权限时只会给一张深灰色的假画面，所以这里不显示黑屏，而是停下来等授权。",
    steps: [
      "在那台 Mac 上打开设置：系统设置 → 隐私与安全性 → 屏幕录制（macOS 15 起叫「屏幕与系统音频录制」）",
      "打开 Agent Nexus 的开关（列表里没有就点「+」添加）",
      "按提示退出并重新打开 Agent Nexus，然后点下面的「重试」",
    ],
    notes: [MAC_IN_PERSON, MAC_UNSIGNED],
  },
  mac_accessibility_permission: {
    grantable: true,
    title: "这台 Mac 还没有允许 Agent Nexus 控制键盘和鼠标",
    hint: "没有「辅助功能」权限时只能看画面，不能操作。",
    steps: [
      "在那台 Mac 上打开设置：系统设置 → 隐私与安全性 → 辅助功能",
      "打开 Agent Nexus 的开关（列表里没有就点「+」添加）",
      "重新打开 Agent Nexus，然后点下面的「重试」",
    ],
    notes: [MAC_IN_PERSON, MAC_UNSIGNED],
  },
  no_display: { title: "这台设备没有图形桌面", hint: "在设备页点「进入桌面」，打开的是服务器桌面。" },
  no_desktop: { title: "这台设备现在没有可共享的桌面", hint: "Windows 的交互桌面不可用（服务模式或没有人登录）。" },
  session_disconnected: {
    transient: true,
    title: "这台电脑的桌面会话已断开（远程桌面已关闭）",
    hint: "那台电脑上的 Agent Nexus 只装给了当前用户，只能取到他登录的那个桌面，而他的远程桌面（mstsc）已经关闭。在那台电脑上卸载后重新安装新版（装成系统服务），就能直接看到登录界面并登录进去。",
  },
  no_desktop_user: { title: "这台设备现在没有人登录桌面", hint: "没有可以共享的屏幕：在那台设备上登录桌面后重试。" },
  no_session_helper: { title: "桌面会话里没有运行会话助手", hint: "那台设备没能启动会话助手。稍后重试；一直这样就在那台设备上更新或重启 Agent Nexus。" },
  session_helper_timeout: { transient: true, title: "那台设备的会话助手没有响应", hint: "稍后重试；一直这样就在那台设备上重新登录一次桌面。" },
  taken: { status: "已在别处打开", title: "已在另一台电脑上直接打开", hint: "正在远控这台电脑的人把这个桌面直接打开了。要在这里继续看，点「重试」。" },
  missing_dependency: { title: "那台设备缺少远程桌面组件", hint: "在那台设备上更新或重新安装 Agent Nexus。" },
};

/** The person at the host ended it ({"t":"ended"}): shown like a refusal, and no reconnecting either */
export const ENDED = { title: "对方结束了远程控制", status: "已结束", again: "重新连接" };

/** What the viewer does with a socket that closed ({ code, reason }; ``attempts`` = reconnects so far):
 *   { kind: "refused", info }  a host's refusal (a REFUSALS code): its guidance and 重试, no reconnecting
 *                              by itself -- it would only be refused again;
 *   { kind: "retry", hint }    reconnect with backoff, as for a dropped connection;
 *   { kind: "failed", title, hint }  the first try failed: say so, with 重试;
 *   { kind: "gateway", hint }  the link to the gateway is away (an update, a drop): wait for it;
 *   null                       not a 4404 with a reason: the caller's usual clean-close / reconnect.
 *  4404 is not only the host's: the local core closes with it too when the tunnel or the gateway fails
 *  (web.py remote_desktop_socket: "code:p2p_failed 无法直连：…", timeout, gateway_unreachable, no_relay,
 *  or an older core's plain text) -- passing failures, often right after a network drop, so a reason
 *  that is no REFUSALS code (or a transient one) keeps the reconnect loop going. */
export function closeOutcome(close, attempts = 0) {
  if (close?.code !== CLOSE_REFUSED || !close.reason) return null;
  const { code, text } = parseCloseReason(close.reason);
  if (code === GATEWAY_AWAY) return { kind: "gateway", hint: text };
  const known = REFUSALS[code];
  if (known && !(known.transient && attempts > 0)) return { kind: "refused", info: refusalInfo(close.reason) };
  const hint = known ? known.title : text;
  if (attempts > 0) return { kind: "retry", hint };
  return { kind: "failed", title: "无法连接这台设备的桌面", hint: hint || "对方没有说明原因" };
}

/** The overlay for a refusal: { code, title, hint, steps, notes, grantable }. An unknown code, or an
 *  older host's plain text, shows the host's own words. */
export function refusalInfo(reason) {
  const { code, text } = parseCloseReason(reason);
  const known = REFUSALS[code];
  if (known) return { code, steps: [], notes: [], grantable: false, ...known, detail: text };
  return { code, title: "这台设备拒绝了远程桌面", hint: text || "对方没有说明原因", steps: [], notes: [], grantable: false, detail: "" };
}

/** A Mac's missing remote-desktop permissions, from the device list's ``desktop_mac_permissions``
 *  ({screen, accessibility}: false = refused, null = unknown; vnc_mac.permissions): [] when none is
 *  known to be missing. ``code`` is the matching REFUSALS entry, ``action`` the /api/desktop/permissions
 *  action that opens its pane on that Mac. */
export function macPermissionGaps(device) {
  const perms = device?.desktop_mac_permissions;
  if (!perms) return [];
  const gaps = [];
  if (perms.screen === false) gaps.push({ kind: "screen", code: "mac_screen_permission", label: "屏幕录制", action: "open_screen" });
  if (perms.accessibility === false) {
    gaps.push({ kind: "accessibility", code: "mac_accessibility_permission", label: "辅助功能", action: "open_accessibility" });
  }
  return gaps;
}

/** One line for a tooltip / chip: what the Mac lacks and what that means here. */
export function macPermissionText(gaps) {
  if (!gaps.length) return "";
  const names = gaps.map((g) => g.label).join("、");
  const effect = gaps.some((g) => g.kind === "screen") ? "远程桌面看不到画面" : "远程桌面只能查看，不能操作";
  return `这台 Mac 没有允许 Agent Nexus 使用「${names}」：${effect}。在那台 Mac 上打开 系统设置 → 隐私与安全性 → ${names}，打开 Agent Nexus。`;
}
