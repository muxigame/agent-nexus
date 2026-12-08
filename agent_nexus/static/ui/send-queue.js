// The chat's send queue (docs/agent-chat.md §21): messages written while a turn runs wait here and go out one per
// turn once the run is idle again. Pure state, no DOM: chat.js keeps one queue per conversation (in memory only).
//
//   enqueue    a message ({text, atts}) at the end
//   sendNow    the message moves to the front and is marked "now": the caller stops the current turn and the
//              queue sends it as soon as the run is idle, even after a stop (it was this stop)
//   turnEnded  a turn's end: a failed / stopped turn (not the "now" one) pauses the queue -- nothing fires blindly
//   next       the message to send now, or null (a turn running, approvals / asks waiting, paused, empty)

let seq = 0;

export function makeQueue() { return { items: [], paused: false, why: "", nowKey: null }; }

export function enqueue(q, message) {
  const item = { key: ++seq, text: String(message?.text || ""), atts: Array.isArray(message?.atts) ? message.atts : [] };
  q.items.push(item);
  return item;
}

/** Removes the message (删除 / 编辑) and returns it, or null. */
export function take(q, key) {
  const at = q.items.findIndex((item) => item.key === key);
  if (at < 0) return null;
  const [item] = q.items.splice(at, 1);
  if (q.nowKey === key) q.nowKey = null;
  if (!q.items.length) { q.paused = false; q.why = ""; }
  return item;
}

/** 立即发送: the message goes first and the queue is no longer paused. Returns false when it is not queued. */
export function sendNow(q, key) {
  const at = q.items.findIndex((item) => item.key === key);
  if (at < 0) return false;
  const [item] = q.items.splice(at, 1);
  q.items.unshift(item);
  q.nowKey = key;
  q.paused = false;
  q.why = "";
  return true;
}

/** A turn ended with `state` (idle / done: normally; failed / stopped: not). */
export function turnEnded(q, state) {
  if (!q.items.length) return;
  if (q.nowKey !== null && q.items[0]?.key === q.nowKey) return;   // the stop 立即发送 asked for
  if (state === "failed" || state === "stopped") { q.paused = true; q.why = state; }
}

export function pause(q, why = "") { if (q.items.length) { q.paused = true; q.why = why; } }
export function resume(q) { q.paused = false; q.why = ""; }

/** The message to send now (removed from the queue), or null. `busy`: a turn runs; `waiting`: open approvals / asks. */
export function next(q, { busy = false, waiting = 0 } = {}) {
  if (!q || !q.items.length || busy) return null;
  // 立即发送 was the owner's own word: it goes even past an approval left open by the stopped turn
  const now = q.nowKey !== null && q.items[0].key === q.nowKey;
  if (!now && (q.paused || waiting > 0)) return null;
  const item = q.items.shift();
  q.nowKey = null;
  return item;
}

/** A message that could not be sent goes back to the front and the queue pauses. */
export function putBack(q, item, why = "failed") {
  q.items.unshift(item);
  q.paused = true;
  q.why = why;
}

/** One line of a queued message for its row: the text's first line, or the attachment count. */
export function preview(item, max = 80) {
  const line = String(item?.text || "").replace(/\s+/g, " ").trim();
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}
