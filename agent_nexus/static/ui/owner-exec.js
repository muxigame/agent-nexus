import { el } from "./ui.js";
import { chatToolCard } from "./chat-tool-card.js";
import { toolLabel, splitToolName } from "./tool-format.js";

const states = {
  request_pending: "等待发送", gateway_sent: "已发送",
  device_running: "设备确认仍在运行",
  device_exit: "设备已退出", device_terminated: "设备已终止", unconfirmed: "状态未确认",
  tool_succeeded: "工具成功", tool_failed: "工具失败", reported: "汇报",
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
  "workspace-context": "Workspace 关联连接",
  "unlinked-mcp-call": "未关联 MCP 调用",
};
const eventKinds = new Set(["exec", "tool", "file", "report"]);

export function mountOwnerExecution(target, { deviceName = id => id, localDevice = false, localSelf = false } = {}) {
  const { route, device, scope } = target.dataset;
  let generation = 0, serial = 0, dead = false, pending = null, empty;
  const records = new Map();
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
    const history = document.createElement("div");
    history.id = "owner-exec-history-" + (++serial);
    history.className = "owner-exec-history";
    history.hidden = true;
    name.setAttribute("aria-controls", history.id);
    strip.append(heading, line, destination, copy, activity);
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
      seq: -1, historyItems: [], reportPreview, reportText, serial};
    function toggle() {
      history.hidden = !history.hidden;
      name.setAttribute("aria-expanded", String(!history.hidden));
      if (history.hidden) {
        history.replaceChildren();
        card.historyStamp = null;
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
    const key = splitToolName(item.tool_name).tool;
    const known = toolLabel(key);
    return known && (known !== key || /^[\p{Script=Han}· ]+$/u.test(known)) ? known : item.kind === "exec" ? "执行命令"
      : item.kind === "file" ? "文件操作" : "调用工具";
  }
  function intentFor(item) {
    return typeof item.intent === "string" ? item.intent.trim().slice(0, 180) : "";
  }
  function safeSummary(item) {
    if (item.kind === "exec" || !item.kind) return item.summary || "";
    // File/tool payloads historically displayed only a safe tool identifier.
    // Do not promote an arbitrary summary to a visible or copyable argument.
    return "";
  }
  function visibleCommand(item) {
    if (item.kind === "report") return reportContent(item);
    return intentFor(item) || safeSummary(item) || translated(item);
  }
  function destinationFor(item) {
    if (!eventKinds.has(item.kind)) return "";
    if (item.target_device_id === null) return "网关";
    if (typeof item.target_device_id !== "string" || !item.target_device_id) return "目标未确认";
    return deviceName(item.target_device_id) || item.target_device_id;
  }
  function describe(item) {
    const exit = item.state === "device_exit" && (!item.kind || item.kind === "exec") && Number.isInteger(item.exit_code);
    return states[item.state] + (exit ? " · 退出码 " + item.exit_code : "");
  }
  function renderHistory(card) {
    if (card.history.hidden) return;
    const fingerprint = JSON.stringify(card.historyItems.map(item =>
      [item.seq, item.id, visibleCommand(item), safeSummary(item), translated(item), destinationFor(item), item.kind, item.state, item.exit_code, item.duration_ms]));
    if (card.historyStamp === fingerprint) return;
    card.historyStamp = fingerprint;
    const title = document.createElement("h3");
    title.textContent = "执行历史";
    const out = document.createDocumentFragment();
    out.append(title);
    if (!card.historyItems.length) out.append("当前会话暂无执行记录。");
    for (const item of card.historyItems) {
      if (item.kind === "report") {
        const text = reportContent(item);
        out.append(chatToolCard({status:"reported", label:"汇报", open:true,
          titleNode: el("span", {class:"chat-tool-title truncate", title:text}, text),
          body: () => el("div", {class:"chat-tool-body"},
            el("p", {class:"owner-exec-report-full"}, text)) }));
        continue;
      }
      const hasExit = item.state === "device_exit" && (!item.kind || item.kind === "exec") && Number.isInteger(item.exit_code);
      const failed = (hasExit && item.exit_code !== 0) || item.state === "tool_failed";
      const status = failed ? "error" : hasExit || item.state === "tool_succeeded" ? "ok"
        : ["device_running", "gateway_sent", "request_pending"].includes(item.state) ? "running" : "unknown";
      const elapsed = Number.isSafeInteger(item.duration_ms) && item.duration_ms >= 0
        ? (item.duration_ms >= 1000 ? (item.duration_ms / 1000).toFixed(1) + " s" : item.duration_ms + " ms") : "";
      const summary = safeSummary(item);
      const visible = visibleCommand(item);
      const destination = splitToolName(item.tool_name).tool === "use_device"
        && typeof item.target_device_id === "string" ? destinationFor(item) : "";
      const text = [visible === translated(item) ? "" : visible, destination].filter(Boolean).join(" · ");
      out.append(chatToolCard({status, label: translated(item), open: true,
        titleNode: el("span", {class:"chat-tool-title truncate", title: text}, text),
        body: () => el("div", {class:"chat-tool-body"},
          el("div", {class:"chat-tool-meta"}, el("span", {class:`chat-tool-chip ${failed ? "bad" : ""}`}, describe(item)),
            elapsed ? el("span", {class:"chat-tool-chip"}, elapsed) : null),
          summary ? el("pre", {class:"chat-tool-input"}, summary) : null) }));
    }
    card.history.replaceChildren(out);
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
    const destination = destinationFor(item);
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
  function render(rows) {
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
    if (records.size) empty?.remove();
    else message("当前没有活跃连接");
  }
  async function refresh() {
    if (dead || document.hidden || pending || (localDevice && window.__mcpmNativeVisible === false)) return;
    const controller = new AbortController();
    pending = controller;
    const request = generation;
    try {
      const res = await fetch(route, { cache: "no-store", credentials: "same-origin", signal: controller.signal,
        ...(localDevice ? { headers: { "X-ANX": "1" }, redirect: "error" } : {}) });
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
      render(data.sessions);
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
