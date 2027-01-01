import { el, icon } from "./ui.js";
import { chatToolBody, chatToolCard } from "./chat-tool-card.js";
import { formatToolInput, formatToolOutput, splitToolName, toolDisplay, toolLabel } from "./tool-format.js";

const states = {
  request_pending: "等待发送", gateway_sent: "已发送",
  device_running: "运行中",
  device_exit: "已结束", device_terminated: "已终止", unconfirmed: "状态未确认",
  tool_succeeded: "成功", tool_failed: "失败", reported: "汇报",
};
const availabilityMessage = {
  not_allowed: "当前设备未开启执行记录。",
  not_authorized: "这台设备的执行记录未授权。",
  offline: "设备已断线，暂时无法查看执行记录。",
  locked: "设备已锁定，暂时无法查看执行记录。",
  unsupported: "该设备暂不支持执行记录。",
};
const RESULT_MS = 3000;
const POLL_MS = 1000;
const MAX_HISTORY = 40;

const connectionSources = {
  "mcp-session": "MCP 连接",
  "workspace-context": "工作区连接",
  "unlinked-mcp-call": "单次调用",
};
const eventKinds = new Set(["exec", "tool", "file", "report"]);
const services = {
  desktop: ["monitor", "远程桌面"], "desktop-passive": ["monitor", "远程桌面（只看）"],
  terminal: ["terminal", "远程终端"], system: ["server", "服务器桌面"],
};
const isObject = value => !!value && typeof value === "object" && !Array.isArray(value);

function lasting(ms) {
  const seconds = Math.max(0, Math.floor(ms / 1000)), minutes = Math.floor(seconds / 60);
  return seconds < 60 ? `${seconds} 秒` : minutes < 60 ? `${minutes} 分钟`
    : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}
function wayText(way) {
  const name = { direct: "直连", relay: way?.via ? `经 ${way.via} 中转` : "中转", gateway: "网关中转" }[way?.kind];
  return name ? name + (Number.isFinite(way.rtt_ms) ? ` · ${way.rtt_ms} ms` : "") : "";
}

export function mountOwnerExecution(target, { deviceName = id => id, localDevice = false, localSelf = false } = {}) {
  const { route, device, scope } = target.dataset;
  let generation = 0, serial = 0, dead = false, pending = null, empty;
  const records = new Map();
  const visits = new Map();
  const asking = signal => ({ cache: "no-store", credentials: "same-origin", signal,
    ...(localDevice ? { headers: { "X-ANX": "1" }, redirect: "error" } : {}) });
  const signal = !localDevice && typeof BroadcastChannel === "function" ? new BroadcastChannel("anx-owner-session") : null;
  function message(text) {
    if (!empty?.isConnected) {
      empty = document.createElement("p");
      empty.setAttribute("role", "status");
      target.append(empty);
    }
    empty.textContent = text;
  }
  function clear(text = "") {
    generation++;
    pending?.abort();
    pending = null;
    for (const item of records.values()) clearTimeout(item.timer);
    records.clear();
    visits.clear();
    target.replaceChildren();
    if (text) message(text);
  }
  function makeRow() {
    const root = document.createElement("section");
    root.className = "card owner-exec-row";
    const strip = document.createElement("div");
    strip.className = "owner-exec-strip";
    const heading = document.createElement("h2");
    heading.className = "owner-exec-heading";
    const name = document.createElement("button");
    name.type = "button";
    name.className = "owner-exec-toggle";
    name.setAttribute("aria-expanded", "false");
    heading.append(name);
    const line = document.createElement("div");
    line.className = "owner-exec-line";
    const destination = document.createElement("span");
    destination.className = "owner-exec-destination";
    const destinationText = document.createElement("span");
    destinationText.className = "owner-exec-destination-text";
    destination.append(destinationText);
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "btn btn-sm owner-exec-copy";
    copy.textContent = "复制";
    const activity = document.createElement("span");
    activity.className = "owner-exec-activity";
    const spinner = document.createElement("span");
    spinner.className = "owner-exec-ring";
    spinner.setAttribute("aria-hidden", "true");
    const symbol = document.createElement("span");
    symbol.className = "owner-exec-result";
    symbol.setAttribute("aria-hidden", "true");
    const status = document.createElement("span");
    status.className = "sr-only owner-exec-status";
    status.setAttribute("role", "status");
    activity.append(spinner, symbol, status);
    const caret = document.createElement("span");
    caret.className = "owner-exec-caret";
    caret.setAttribute("aria-hidden", "true");
    const history = document.createElement("div");
    history.id = "owner-exec-history-" + (++serial);
    history.className = "owner-exec-history";
    history.hidden = true;
    name.setAttribute("aria-controls", history.id);
    strip.append(heading, line, destination, copy, activity, caret);
    const reportText = document.createElement("span");
    reportText.className = "owner-exec-report-text";
    const reportPreview = document.createElement("div");
    reportPreview.className = "owner-exec-report";
    reportPreview.hidden = true;
    const reportLabel = document.createElement("strong");
    reportLabel.textContent = "汇报";
    reportPreview.append(reportLabel, reportText);
    root.append(strip, reportPreview, history);
    const card = {root, strip, name, line, destinationText, copy, symbol, status, history,
      seq: -1, historyItems: [], calls: new Map(), reportPreview, reportText, serial};
    function toggle() {
      history.hidden = !history.hidden;
      name.setAttribute("aria-expanded", String(!history.hidden));
      if (history.hidden) {
        history.replaceChildren();
        card.calls.clear();
      } else renderHistory(card);
    }
    name.addEventListener("click", toggle);
    strip.addEventListener("click", event => {
      if (!event.target.closest("button")) toggle();
    });
    reportPreview.addEventListener("click", toggle);
    return card;
  }
  function reportContent(item) {
    const text = item.intent || item.summary;
    if (typeof text !== "string") return "";
    const chars = Array.from(text.trim().slice(0, 640));
    return chars.length > 320 ? chars.slice(0, 319).join("") + "…" : chars.join("");
  }
  function valid(item) {
    if (!item || !Object.hasOwn(states, item.state)) return false;
    if (item.kind === "report" || item.state === "reported") {
      return item.kind === "report" && item.state === "reported" && !!reportContent(item)
        && typeof item.id === "string" && Number.isSafeInteger(item.seq) && item.seq >= 0;
    }
    if (!eventKinds.has(item.kind)) return typeof item.summary === "string"; // legacy owner shares
    return item.kind === "exec" ? typeof item.summary === "string"
      : typeof item.tool_name === "string" && item.tool_name.length > 0 && item.tool_name.length <= 180;
  }
  function translated(item) {
    if (item.kind === "report") return "汇报";
    const label = toolLabel(splitToolName(item.tool_name).tool);
    return label && label !== "MCP tool" ? label : item.kind === "exec" || !item.kind ? "执行命令"
      : item.kind === "file" ? "文件操作" : "调用工具";
  }
  function intentFor(item) {
    return typeof item.intent === "string" ? item.intent.trim().slice(0, 180) : "";
  }
  /** What was asked, as the caller wrote it: the command, the file, the pattern... An older gateway sends no
   *  arguments, only a command's summary. */
  function argument(item) {
    const tool = splitToolName(item.tool_name).tool;
    if ((tool === "use_device" || tool === "use_workspace") && typeof item.target_device_id === "string")
      return [destinationFor(item), item.input?.workdir].filter(Boolean).join(" · ");
    if (isObject(item.input)) {
      const shown = toolDisplay({ name: item.tool_name, input: item.input });
      return shown.file || shown.title;
    }
    return item.kind === "exec" || !item.kind ? item.summary || "" : "";
  }
  function visibleCommand(item) {
    if (item.kind === "report") return reportContent(item);
    const text = argument(item);
    if (item.kind === "exec" || !item.kind) return text || intentFor(item) || translated(item);
    return text ? `${translated(item)} ${text}` : intentFor(item) || translated(item);
  }
  function destinationFor(item) {
    if (!eventKinds.has(item.kind)) return "";
    if (item.target_device_id === null) return "网关";
    if (typeof item.target_device_id !== "string" || !item.target_device_id) return "目标未确认";
    return deviceName(item.target_device_id) || item.target_device_id;
  }
  function describe(item) {
    const exit = item.state === "device_exit" && (!item.kind || item.kind === "exec") && Number.isInteger(item.exit_code);
    return exit ? "退出码 " + item.exit_code : states[item.state];
  }
  /** One call, whole; null when the gateway no longer has it. */
  async function detailOf(item) {
    try {
      const res = await fetch(`${route}?event=${encodeURIComponent(item.id)}`, asking());
      return res.ok ? await res.json() : null;
    } catch { return null; }
  }
  function callBody(item, call, { status, failed, elapsed }) {
    const holder = el("div");
    const paintBody = () => {
      const given = call.detail || item;
      const input = isObject(given.input) ? formatToolInput(given.input, { name: item.tool_name })
        : { blocks: argument(item) ? [{ label: "命令", text: argument(item) }] : [], fields: [], text: "" };
      const intent = intentFor(item);
      if (intent) input.fields.unshift(["说明", intent]);
      const out = formatToolOutput(call.detail?.output || "", { name: item.tool_name });
      const chips = [describe(item), elapsed].filter(Boolean);
      holder.replaceChildren(chatToolBody({ input, raw: item.tool_name || "",
        out: { ...out, meta: [...chips, ...out.meta], badChip: failed ? 0 : -1 },
        none: status === "running" ? "等待输出…" : !item.detail ? "没有保留这次调用的输出" : call.detail ? "没有输出" : "正在读取…" }));
    };
    paintBody();
    if (item.detail) detailOf(item).then(detail => {
      call.detail = detail || call.detail || { input: item.input, output: "" };
      paintBody();
    });
    return holder;
  }
  function callCard(item, call) {
    if (item.kind === "report") {
      const text = reportContent(item);
      return chatToolCard({status:"reported", label:"汇报", open: call.open ?? true,
        titleNode: el("span", {class:"chat-tool-title truncate", title:text}, text),
        body: () => el("div", {class:"chat-tool-body"}, el("p", {class:"owner-exec-report-full"}, text)) });
    }
    const hasExit = item.state === "device_exit" && (!item.kind || item.kind === "exec") && Number.isInteger(item.exit_code);
    const failed = (hasExit && item.exit_code !== 0) || item.state === "tool_failed";
    const status = failed ? "error" : hasExit || item.state === "tool_succeeded" ? "ok"
      : ["device_running", "gateway_sent", "request_pending"].includes(item.state) ? "running" : "unknown";
    const elapsed = Number.isSafeInteger(item.duration_ms) && item.duration_ms >= 0
      ? (item.duration_ms >= 1000 ? (item.duration_ms / 1000).toFixed(1) + " s" : item.duration_ms + " ms") : "";
    const text = argument(item) || intentFor(item);
    return chatToolCard({status, label: translated(item), nameTip: item.tool_name || null, open: call.open,
      titleNode: el("span", {class:"chat-tool-title truncate", title: text}, text),
      body: () => callBody(item, call, { status, failed, elapsed }) });
  }
  /** The calls of an opened connection, each a card as in the chat. A card stays the same node (open or not, and
   *  where it was scrolled) until its call changed. */
  function renderHistory(card) {
    if (card.history.hidden) return;
    if (!card.historyList?.isConnected) {
      card.historyList = el("div", { class: "owner-exec-calls" });
      card.history.replaceChildren(card.historyList);
    }
    const kept = new Set();
    const nodes = card.historyItems.map(item => {
      const id = item.id ?? `${item.seq}:${item.summary}`;
      const stamp = JSON.stringify([item.seq, visibleCommand(item), intentFor(item), destinationFor(item), item.state, item.exit_code,
        item.duration_ms, item.detail]);
      let call = card.calls.get(id);
      if (!call) card.calls.set(id, call = {});
      if (call.stamp !== stamp) {
        call.stamp = stamp;
        const old = call.node;
        call.open = old?.open;
        call.node = callCard(item, call);
        old?.replaceWith(call.node);
      }
      kept.add(id);
      return call.node;
    });
    for (const [id, call] of card.calls) if (!kept.has(id)) {
      call.node.remove();
      card.calls.delete(id);
    }
    if (!nodes.length) card.historyList.replaceChildren("当前会话暂无执行记录。");
    else nodes.forEach((node, i) => {
      if (card.historyList.childNodes[i] !== node) card.historyList.insertBefore(node, card.historyList.childNodes[i] || null);
    });
  }
  /** Show somebody out; the row goes with the next answer. */
  async function endVisit(event, id, note) {
    event.preventDefault();  // the row does not open or close
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const res = await fetch(`/api/remote-sessions/${encodeURIComponent(id)}/end`, { ...asking(), method: "POST" });
      if (!res.ok) throw new Error((await res.json()).error);
    } catch (error) {
      note.textContent = `没能断开：${error.message || "没有回应"}`;
    }
    button.disabled = false;
    refresh();
  }
  /** Who controls whom now: one row per remote desktop, terminal or server desktop. */
  function renderVisits(rows) {
    const kept = new Set();
    for (const row of Array.isArray(rows) ? [...rows].reverse() : []) {  // the newest on top
      if (typeof row?.id !== "string" || !Object.hasOwn(services, row.service) || !Number.isFinite(row.age_ms)) continue;
      const [mark, name] = services[row.service];
      const caller = row.caller_device_label || row.caller_device_id, controlled = row.target_device_label || row.target_device_id;
      const who = scope === "gateway" ? `${caller} → ${controlled}`
        : row.target_device_id === device ? `来自 ${caller}` : `正在控制 ${controlled}`;
      let visit = visits.get(row.id);
      if (!visit) {
        const field = () => el("dd");
        visit = { since: Date.now() - row.age_ms, who: el("span", { class: "owner-visit-who truncate" }), time: el("span", { class: "owner-visit-time" }),
          way: field(), from: field(), to: field(), note: el("span", { class: "owner-visit-note", role: "status" }) };
        visit.node = el("details", { class: "card owner-exec-row owner-visit" },
          el("summary", {}, icon(mark, { size: 16 }), el("strong", {}, name), visit.who, visit.time,
            el("span", { class: "owner-visit-live", title: "进行中" }), visit.note,
            // a server desktop has no connection to end: each of its requests is one
            row.service === "system" ? null : el("button", { type: "button", class: "btn btn-sm btn-danger",
              onclick: (event) => endVisit(event, row.id, visit.note) }, "断开"),
            icon("chevron-right", { size: 14, cls: "chat-caret" })),
          el("dl", { class: "chat-tool-fields" }, el("dt", {}, "发起设备"), visit.from, el("dt", {}, "被控设备"), visit.to,
            el("dt", {}, "开始时间"), el("dd", {}, new Date(visit.since).toLocaleString("zh-CN", { hour12: false })),
            el("dt", {}, "线路"), visit.way));
        visits.set(row.id, visit);
        target.prepend(visit.node);
      }
      kept.add(row.id);
      for (const [node, text] of [[visit.who, who], [visit.time, lasting(row.age_ms)], [visit.from, caller], [visit.to, controlled],
        [visit.way, wayText(row.way) || "未知"]]) if (node.textContent !== text) node.textContent = text;
    }
    for (const [id, visit] of visits) if (!kept.has(id)) {
      visit.node.remove();
      visits.delete(id);
    }
  }
  function paint(card, item) {
    const ordered = Number.isSafeInteger(item.seq) && item.seq >= 0;
    if ((ordered && item.seq < card.seq) || (!ordered && card.seq >= 0)) return;
    const stamp = ordered ? "seq:" + item.seq : "legacy:" + (item.id ?? visibleCommand(item));
    if (card.stamp !== stamp) {
      clearTimeout(card.timer);
      card.seq = ordered ? item.seq : -1;
      card.stamp = stamp;
      card.terminalState = null;
      card.deadline = null;
      card.symbol.textContent = "";
      delete card.symbol.dataset.result;
      const pre = document.createElement("pre");
      pre.className = "owner-exec-command";
      pre.textContent = visibleCommand(item);
      pre.title = item.kind ? translated(item) + " · " + pre.textContent : pre.textContent;
      card.line.replaceChildren(pre);
      card.copy.onclick = () => navigator.clipboard?.writeText(pre.textContent)?.catch(() => {});
    }
    // A stale pending/running status can't replace an authoritative completion for this sequence.
    if (card.terminalState && card.terminalState !== item.state) return;
    const exit = item.state === "device_exit" && (!item.kind || item.kind === "exec") && Number.isInteger(item.exit_code);
    const toolResult = (item.kind === "tool" || item.kind === "file") &&
      ["tool_succeeded", "tool_failed"].includes(item.state);
    const age = item.completed_age_ms;
    if (exit || toolResult || item.state === "device_terminated") card.terminalState = item.state;
    const description = describe(item);
    if (card.status.textContent !== description) card.status.textContent = description;
    card.root.dataset.state = item.state;
    const destination = scope === "gateway" ? destinationFor(item) : "";  // a device's own page needs no name
    card.strip.dataset.destination = String(!!destination);
    card.destinationText.textContent = destination;
    card.destinationText.title = destination;
    if ((!exit && !toolResult) || (!Number.isFinite(age) && ordered) || age < 0) return;
    const remaining = RESULT_MS - (Number.isFinite(age) ? age : 0);
    const current = performance.now();
    card.deadline = Math.min(card.deadline ?? Infinity, current + remaining);
    clearTimeout(card.timer);
    const dismiss = () => {
      card.symbol.textContent = "";
      delete card.symbol.dataset.result;
    };
    if (card.deadline <= current) return dismiss();
    const succeeded = exit ? item.exit_code === 0 : item.state === "tool_succeeded";
    card.symbol.textContent = succeeded ? "✓" : "×";
    card.symbol.dataset.result = succeeded ? "ok" : "error";
    card.timer = setTimeout(dismiss, card.deadline - current);
  }
  function latest(items) {
    let result;
    for (const candidate of items) {
      if (!valid(candidate)) continue;
      if (Number.isSafeInteger(result?.seq) && (!Number.isSafeInteger(candidate.seq) || candidate.seq < result.seq)) continue;
      result = candidate;
    }
    return result;
  }
  function render(rows, remote) {
    renderVisits(remote);
    const seen = new Set();
    for (const [index, row] of rows.entries()) {
      if (row?.state !== "active") continue;
      const source = Object.hasOwn(connectionSources, row.source) ? connectionSources[row.source] : null;
      const requested = device;
      const globalView = scope === "gateway";
      if (source) {
        if (typeof row.id !== "string" || !row.id) continue;
        if (!globalView && (!requested || !Array.isArray(row.device_ids) || !row.device_ids.includes(requested))) continue;
      } else if (globalView || row.device_id !== requested) continue;
      const matching = items => Array.isArray(items) ? items.filter(item => valid(item) &&
        (!source || (eventKinds.has(item.kind) && (globalView || item.target_device_id === requested)))) : [];
      const history = matching(Array.isArray(row.history) ? row.history : row.commands);
      const current = matching(row.commands);
      const report = source ? latest([...history, ...current, ...matching([row.report])]
        .filter(entry => entry.kind === "report")) : null;
      const item = latest([...(source ? history : []), ...current].filter(entry => entry.kind !== "report"));
      if (!item && !report) continue;
      const id = typeof row.id === "string" && row.id ? "session:" + row.id : "legacy:" + index;
      if (seen.has(id)) continue;
      seen.add(id);
      let card = records.get(id);
      if (!card) {
        card = makeRow();
        records.set(id, card);
        target.append(card.root);
      }
      const name = source ? source + " " + String(card.serial).padStart(2, "0")
        : typeof row.task_label === "string" ? row.task_label : "Workspace 会话";
      if (card.name.textContent !== name) {
        card.name.textContent = name;
        card.name.title = name;
      }
      card.reportPreview.hidden = !report;
      card.reportText.textContent = report ? reportContent(report) : "";
      card.reportText.title = card.reportText.textContent;
      card.strip.dataset.reportOnly = String(!item);
      if (item) paint(card, item);
      else {
        clearTimeout(card.timer);
        card.line.replaceChildren();
        card.status.textContent = "汇报";
        card.symbol.textContent = "";
        delete card.symbol.dataset.result;
        delete card.root.dataset.state;
        card.stamp = null;
        card.seq = -1;
      }
      // An older command snapshot may update neither the list nor history.
      if (!item || card.seq < 0 || (Number.isSafeInteger(item.seq) && item.seq >= card.seq)) {
        card.historyItems = history;
        if (report && !history.some(entry => entry.kind === "report" && entry.id === report.id)) {
          card.historyItems = [...history, report];
        }
        if (card.historyItems.every(entry => Number.isSafeInteger(entry.seq))) {
          card.historyItems.sort((a, b) => b.seq - a.seq);
          card.historyItems = card.historyItems.slice(0, MAX_HISTORY);
          if (report && !card.historyItems.some(entry => entry.kind === "report" && entry.id === report.id)) {
            card.historyItems[MAX_HISTORY - 1] = report;
          }
        } else {
          card.historyItems = card.historyItems.slice(-MAX_HISTORY).reverse();
        }
        renderHistory(card);
      }
    }
    // A missing row can be a scope revocation. Never keep its text on screen through an animation.
    for (const [id, card] of records) if (!seen.has(id)) {
      clearTimeout(card.timer);
      card.root.remove();
      records.delete(id);
    }
    if (records.size || visits.size) empty?.remove();
    else message("当前没有活跃连接");
  }
  async function refresh() {
    if (dead || document.hidden || pending || (localDevice && window.__mcpmNativeVisible === false)) return;
    const controller = new AbortController();
    pending = controller;
    const request = generation;
    try {
      const res = await fetch(route, asking(controller.signal));
      if (request !== generation) return;
      if (localDevice && [401, 403, 404, 503].includes(res.status)) {
        const unavailable = {
          401: "此设备当前无法查看执行记录。",
          403: "执行记录访问被拒绝，可能已锁定或吊销。",
          404: "该设备已不在当前网关，无法查看执行记录。",
          503: localSelf ? "本机执行记录暂不可用。" : "当前网关暂未提供活跃连接。",
        };
        clear(unavailable[res.status]);
        return;
      }
      if (res.status === 401 || res.status === 403) {
        dead = true;
        clear("登录已过期或查看权限已撤销。");
        return;
      }
      if (!res.ok) throw new Error("unavailable");
      const data = await res.json();
      if (request !== generation || dead || document.hidden
          || (localDevice && window.__mcpmNativeVisible === false)) return;
      if (!Array.isArray(data.sessions)) throw new Error("unavailable");
      if (data.enabled === false || (data.availability !== undefined && data.availability !== "ready")) {
        clear(Object.hasOwn(availabilityMessage, data.availability)
          ? availabilityMessage[data.availability] : "执行记录暂不可用。");
        return;
      }
      render(data.sessions, data.remote);
    } catch {
      if (request === generation && !dead) clear("执行记录暂不可用。");
    } finally {
      if (pending === controller) pending = null;
    }
  }
  const onVisibility = () => (document.hidden || (localDevice && window.__mcpmNativeVisible === false))
    ? clear() : refresh();
  const onPagehide = () => clear();
  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("pagehide", onPagehide);
  window.addEventListener("pageshow", refresh);
  if (localDevice) window.addEventListener("mcpmvisibilitychange", onVisibility);
  signal?.addEventListener("message", event => {
    if (event.data === "logout") {
      dead = true;
      clear("已退出登录");
    }
  });
  message("正在加载活跃连接…");
  const timer = setInterval(refresh, POLL_MS);
  refresh();
  return () => {
    dead = true;
    clearInterval(timer);
    signal?.close();
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("pagehide", onPagehide);
    window.removeEventListener("pageshow", refresh);
    if (localDevice) window.removeEventListener("mcpmvisibilitychange", onVisibility);
    clear();
  };
}

const standalone = document.querySelector("#owner-exec");
if (standalone) mountOwnerExecution(standalone);
