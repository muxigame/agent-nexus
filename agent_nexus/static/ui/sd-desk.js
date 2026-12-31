// The server desktop's line to its device (agent_nexus/sysdesk): one operation, one answer, over whichever way there is
// (the tunnel, a relay device, the gateway). It asks for the administrator's password when the device wants one, keeps
// the counters the whole desktop looks at, and carries files.
import { bytes } from "/ui/ui.js";

/** the password typed for sudo stays in this page's memory, for this long after its last use */
const SUDO_MS = 15 * 60 * 1000;
const STATS_KEPT = 90;

export class DeskError extends Error {
  constructor(body) {
    super(body?.error || "设备没有回应");
    this.code = body?.code || "failed";
    this.body = body || {};
  }
}

/** ``base``: "/api/remote/devices" (the client) or "/api/devices" (the gateway console). */
export function connectDesk(deviceId, base) {
  const root = `${base}/${encodeURIComponent(deviceId)}`;
  const client = base.includes("/remote/");
  let sudo = null, sudoAt = 0, asking = null, closed = false;
  let askPassword = async () => null;
  const watchers = new Set();   // the connection's state: "live" | "lost"
  let state = "live", route = "";

  function setState(next) {
    if (state === next) return;
    state = next;
    for (const fn of watchers) fn(state);
  }

  async function post(op, args, password) {
    let response;
    try {
      response = await fetch(`${root}/system`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-ANX": "1" },
        body: JSON.stringify({ op, args, sudo: password || undefined }) });
    } catch {
      setState("lost");
      throw new DeskError({ error: "连接已断开，正在重新连接", code: "offline" });
    }
    if (response.status === 401) window.dispatchEvent(new CustomEvent("anx:unauthorized"));
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) {
      const gone = [502, 503, 504, 409].includes(response.status);
      setState(gone ? "lost" : "live");
      throw new DeskError({ code: gone ? "offline" : "refused", ...(body || {}), ...(gone ? { code: "offline" } : {}), error: body?.error || `请求失败（${response.status}）` });
    }
    setState("live");
    if (body.route) route = body.route;
    if (!("ok" in body)) throw new DeskError(body);
    return body.ok;
  }

  /** One operation; its answer. ``quiet``: a poll -- never opens the password dialog. */
  async function call(op, args = {}, { quiet = false } = {}) {
    if (closed) throw new DeskError({ error: "桌面已关闭", code: "closed" });
    if (sudo && Date.now() - sudoAt > SUDO_MS) sudo = null;
    try {
      const answer = await post(op, args, sudo);
      if (sudo) sudoAt = Date.now();
      return answer;
    } catch (error) {
      if (error.code !== "sudo" || quiet) throw error;
      for (let wrong = false; ;) {
        const typed = await password(error.body.user, wrong);
        if (typed === null) throw new DeskError({ error: "已取消", code: "cancelled" });
        try {
          const answer = await post(op, args, typed);
          sudo = typed; sudoAt = Date.now();
          return answer;
        } catch (again) {
          if (again.code !== "sudo") { sudo = typed; sudoAt = Date.now(); throw again; }
          wrong = true;
        }
      }
    }
  }

  /** One question for everything that waits on the password. */
  async function password(user, wrong) {
    if (!wrong && sudo) return sudo;
    asking = asking || askPassword({ user, wrong }).finally(() => { asking = null; });
    return asking;
  }

  // -- the machine's counters: one poll for the bar, the monitor and whoever else looks
  const lookers = new Map();   // fn -> milliseconds
  const samples = [];
  let timer = 0, polling = false;
  async function poll() {
    timer = 0;
    if (closed || polling || !lookers.size) return;
    if (!document.hidden) {
      polling = true;
      try {
        const now = await call("sys.stats", {}, { quiet: true });
        samples.push({ ...rates(samples.at(-1)?.raw, now), raw: now });
        if (samples.length > STATS_KEPT) samples.shift();
        for (const fn of lookers.keys()) fn(samples);
      } catch { /* the bar says that the connection is lost */ }
      polling = false;
    }
    if (!closed && lookers.size && !timer) timer = setTimeout(poll, samples.length === 1 ? 700 : state === "live" ? Math.min(...lookers.values()) : 3000);  // the second look makes the first rates
  }
  /** Look at the counters every ``ms``; the function that stops looking. */
  function stats(fn, ms = 3000) {
    lookers.set(fn, ms);
    if (samples.length) fn(samples);
    if (timer) { clearTimeout(timer); timer = 0; }
    if (!polling) poll();
    return () => lookers.delete(fn);
  }
  const wake = () => { if (!document.hidden && !polling) { clearTimeout(timer); poll(); } };
  document.addEventListener("visibilitychange", wake);

  // -- files: the same roads the 文件 page takes (file_share.py), not the operations above
  const transfers = [];
  const transferWatchers = new Set();
  const told = () => { for (const fn of transferWatchers) fn(transfers); };

  function upload(file, dir) {
    const item = { name: file.name, size: file.size, moved: 0, state: "running", dir, error: "" };
    transfers.unshift(item);
    transfers.splice(60);
    told();
    const done = client ? uploadThroughClient(file, dir, item) : uploadThroughGateway(file, dir, item);
    return done.then(() => { item.state = "done"; item.moved = item.size; }, (error) => { item.state = "failed"; item.error = error.message; throw error; })
      .finally(told);
  }

  function uploadThroughClient(file, dir, item) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      const query = new URLSearchParams({ dir, name: file.name, size: String(file.size) });
      request.open("POST", `${root}/files/upload?${query}`);
      request.setRequestHeader("X-ANX", "1");
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.upload.onprogress = (event) => { item.moved = event.loaded; told(); };
      request.onerror = () => reject(new Error("上传中断"));
      request.onload = () => {
        let body = null;
        try { body = JSON.parse(request.responseText); } catch { /* not JSON */ }
        if (request.status === 200 && !body?.error) resolve(body); else reject(new Error(body?.error || `上传失败（${request.status}）`));
      };
      request.send(file);
    });
  }

  async function uploadThroughGateway(file, dir, item) {
    const ask = async (path, options) => {
      const response = await fetch(`${root}/files/put/${path}`, { method: "POST", credentials: "same-origin", ...options });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.error || `上传失败（${response.status}）`);
      return body;
    };
    const json = (body) => ({ headers: { "Content-Type": "application/json", "X-ANX": "1" }, body: JSON.stringify(body) });
    const begin = await ask("begin", json({ dir, name: file.name, size: file.size }));
    for (let offset = 0; offset < file.size; offset += begin.chunk) {
      await ask(`write?${new URLSearchParams({ id: begin.id, offset: String(offset) })}`,
        { headers: { "X-ANX": "1" }, body: file.slice(offset, offset + begin.chunk) });
      item.moved = Math.min(file.size, offset + begin.chunk);
      told();
    }
    return ask("end", json({ id: begin.id }));
  }

  /** Where a file can be shown from (a picture, sound, a PDF); "" when only a download can bring it. */
  const link = (path) => (client ? `${root}/files/download?${new URLSearchParams({ path, inline: "1" })}` : "");

  async function download(path) {
    if (client) {
      const link = Object.assign(document.createElement("a"), { href: `${root}/files/download?${new URLSearchParams({ path })}`, download: path.split("/").pop() });
      link.click();
      return;
    }
    const item = { name: path.split("/").pop(), size: 0, moved: 0, state: "running", dir: "", down: true, error: "" };
    transfers.unshift(item);
    told();
    try {
      const parts = [];
      for (let offset = 0, eof = false; !eof;) {
        const response = await fetch(`${root}/files/read?${new URLSearchParams({ path, offset: String(offset) })}`, { credentials: "same-origin" });
        if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || "下载失败");
        const part = await response.arrayBuffer();
        parts.push(part);
        offset += part.byteLength;
        item.size = Number(response.headers.get("X-ANX-Size")) || offset;
        item.moved = offset;
        eof = response.headers.get("X-ANX-EOF") === "1" || !part.byteLength;
        if (item.size > 1024 ** 3) throw new Error(`文件有 ${bytes(item.size)}，请在客户端里下载`);
        told();
      }
      const url = URL.createObjectURL(new Blob(parts));
      Object.assign(document.createElement("a"), { href: url, download: item.name }).click();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      item.state = "done";
    } catch (error) {
      item.state = "failed"; item.error = error.message;
      throw error;
    } finally { told(); }
  }

  return {
    id: deviceId, call, stats, upload, download, link, transfers,
    get route() { return route; },
    get state() { return state; },
    get hasSudo() { return !!sudo; },
    forgetSudo() { sudo = null; },
    samples,
    set askPassword(fn) { askPassword = fn; },
    onState(fn) { watchers.add(fn); return () => watchers.delete(fn); },
    onTransfers(fn) { transferWatchers.add(fn); return () => transferWatchers.delete(fn); },
    close() { closed = true; sudo = null; clearTimeout(timer); document.removeEventListener("visibilitychange", wake); lookers.clear(); },
  };
}

/** What happened between two readings of the counters, per second and in percent. */
export function rates(before, now) {
  const seconds = before ? Math.max(.001, now.at - before.at) : 0;
  const share = (a, b) => (a && b && b[1] > a[1] ? Math.max(0, Math.min(100, 100 * (b[0] - a[0]) / (b[1] - a[1]))) : 0);
  const flow = (a = {}, b = {}) => {
    let into = 0, out = 0;
    if (before) for (const [name, [i, o]] of Object.entries(b)) if (a[name]) { into += Math.max(0, i - a[name][0]); out += Math.max(0, o - a[name][1]); }
    return seconds ? [into / seconds, out / seconds] : [0, 0];
  };
  const memory = now.memory;
  return {
    time: now.time, cpu: share(before?.cpu?.[0], now.cpu[0]), cores: now.cpu.slice(1).map((core, i) => share(before?.cpu?.[i + 1], core)),
    memory: memory.total ? 100 * (memory.total - memory.available) / memory.total : 0,
    swap: memory.swap_total ? 100 * (memory.swap_total - memory.swap_free) / memory.swap_total : 0,
    net: flow(before?.net, now.net), disk: flow(before?.disk, now.disk),
  };
}
