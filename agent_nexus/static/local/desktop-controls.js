// 控制中心's 外设 and 显示 of a remote desktop (desktop.js): keyboard and wheel of the computer that is controlled, its sound
// here (音量) and on its own speakers (外放), and which live numbers the bar and the picture show. ``prefs`` are the
// device's; ``changed()`` saves and applies them.
import { el, icon, mount } from "/ui/ui.js";
import { LIVE_FACTS, LIVE_SHOWN } from "/local/desktop-protocol.js";

const WHEEL = [[0.4, "慢"], [1, "标准"], [2, "快"], [4, "很快"]];

const choice = (label, options, value, pick) => el("select", { class: "desktop-select", "aria-label": label, onchange: (event) => pick(event.target.value) },
  options.map(([v, text]) => el("option", { value: String(v), selected: v === value }, text)));

export function keySelect(prefs, changed, command) {
  return choice("按键", [["", "原样"], ["swap", `Ctrl 与 ${command} 互换`]], prefs.swap ? "swap" : "", (v) => { prefs.swap = v === "swap"; changed(); });
}

export function wheelSelects(prefs, changed) {
  return [choice("滚轮速度", WHEEL, prefs.wheel || 1, (v) => { prefs.wheel = Number(v); changed(); }),
    choice("滚轮方向", [["", "正常方向"], ["back", "反向"]], prefs.wheelBack ? "back" : "", (v) => { prefs.wheelBack = v === "back"; changed(); })];
}

/** A volume with its mute button; ``title``: what it is, in full. ``change({ level })`` or ``change({ muted })``: what was done to it. */
function levelRow(label, title, change) {
  const range = el("input", { type: "range", min: 0, max: 100, "aria-label": title });
  const shown = el("output", {});
  const mute = el("button", { class: "desktop-btn", type: "button", onclick: () => change({ muted: mute.getAttribute("aria-pressed") !== "true" }) });
  range.addEventListener("input", () => { shown.textContent = range.value; change({ level: Number(range.value) }); });
  return {
    row: el("div", { class: "desk-cc-row", hidden: true, title }, el("span", { class: "desk-cc-label" }, label), mute, range, shown),
    draw(level, muted) {
      range.value = String(level);
      shown.textContent = String(level);
      mute.setAttribute("aria-pressed", String(muted));
      mute.title = muted ? "取消静音" : "静音";
      mute.setAttribute("aria-label", mute.title);
      mount(mute, icon(muted ? "volume-x" : "volume-2", { size: 14 }));
    },
  };
}

/** How loud the host's sound is here, whatever its own volume is. */
export function hearRow(prefs, changed) {
  const { row, draw } = levelRow("音量", "对方的声音在这里的音量", ({ level = prefs.hear ?? 100, muted = false }) => {
    prefs.hear = level;
    prefs.deaf = muted;
    draw(level, muted);
    changed();
  });
  draw(prefs.hear ?? 100, prefs.deaf === true);
  return row;
}

/** The host's own volume. ``ask(message)`` sends one; the host answers each with what it is now: ``show``. */
export function volumeRow(ask) {
  const { row, draw } = levelRow("外放", "对方电脑自己的音量", (change) => send(change));
  let waiting = false;
  let next = null;  // what was asked for while an answer is on its way: the last one counts
  const send = (change) => {
    if (waiting) { next = { ...next, ...change }; return; }
    waiting = ask({ t: "volume", ...change });
  };
  return {
    row,
    /** the panel opened, or the connection is new */
    ask() {
      waiting = false;
      next = null;
      send({});
      if (!waiting) row.hidden = true;
    },
    show({ level, muted }) {
      waiting = false;
      row.hidden = level === null;
      if (next) { const change = next; next = null; send(change); return; }
      if (!row.hidden) draw(level, muted);
    },
  };
}

/** Which numbers show (``prefs.shown``), as buttons to press. */
export function factChips(prefs, changed) {
  const shown = () => prefs.shown || LIVE_SHOWN;
  return el("div", { class: "chips" }, LIVE_FACTS.map((name) => el("button", { class: "chip", type: "button", "aria-pressed": String(shown().includes(name)),
    onclick: (event) => {
      const on = !shown().includes(name);
      prefs.shown = LIVE_FACTS.filter((one) => (one === name ? on : shown().includes(one)));
      event.currentTarget.setAttribute("aria-pressed", String(on));
      changed();
    } }, name)));
}
