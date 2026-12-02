// A file the Agent sent the owner (mailbox kind "file", send_file; docs/agent-chat.md §11, docs/design.md): the file
// stays on its device, the message only refers to it ({device_id, path, name, size, mime}). The chat stream and the
// inbox show it the same way: an image (png / jpeg / gif / webp / bmp / avif, at most 20 MB) as an inline preview,
// loaded only when it scrolls into view; anything else as a card with name, size and a 下载 button. Both read the
// bytes through the console's remote file route on demand:
//   local console  GET /api/remote/devices/{id}/files/download?path=   (P2P or relayed)
//   cloud console  GET /api/devices/{id}/files/read?path=&offset=&length=   (files/1 relay, chunk by chunk)
// Everything is built with el() and text; an image is shown as a data: URL (the cloud console's CSP allows data:
// images, not blob:), a download goes through a short-lived blob: URL that is revoked right after the click.
//
//   import { fileMessageNode, imagePlaceholder, showImageModal } from "/ui/file-message.js";
//   fileMessageNode(message, {showImages, deviceName(id)})   -> node | null (not a usable file message)

import { el, icon, toast, modal } from "./ui.js";
import { fileAttachment, filePreviewKind, fileSize, FILE_PREVIEW_MAX } from "./tool-format.js";

export const FILE_ERROR = "设备不在线或文件已不存在";
const enc = encodeURIComponent;
const CHUNK = 768 * 1024;
let route = null;   // "remote" (local console) | "devices" (cloud console), learnt on the first read

async function readRemote(device, path, max) {
  const response = await fetch(`/api/remote/devices/${enc(device)}/files/download?path=${enc(path)}`, { credentials: "same-origin", cache: "no-store" });
  if (response.status === 404 && !/json/.test(response.headers.get("content-type") || "")) return null;   // no such route here
  if (!response.ok) throw new Error(FILE_ERROR);
  const length = Number(response.headers.get("content-length"));
  if (Number.isFinite(length) && length > max) { try { await response.body?.cancel(); } catch { /* gone */ } throw new Error(`文件太大（${fileSize(length)}）`); }
  return response.blob();
}

async function readDevices(device, path, max) {
  const parts = [];
  let offset = 0;
  for (;;) {
    const response = await fetch(`/api/devices/${enc(device)}/files/read?path=${enc(path)}&offset=${offset}&length=${CHUNK}`, { credentials: "same-origin", cache: "no-store" });
    if (!response.ok) throw new Error(FILE_ERROR);
    const chunk = new Uint8Array(await response.arrayBuffer());
    parts.push(chunk);
    offset += chunk.length;
    if (offset > max) throw new Error("文件太大");
    if (response.headers.get("X-ANX-EOF") === "1" || !chunk.length) break;
  }
  return new Blob(parts);
}

/** A device's file as a Blob through whichever remote file route this console has. */
export async function fetchDeviceFile(device, path, { max = Infinity } = {}) {
  if (route !== "devices") {
    const blob = await readRemote(device, path, max);
    if (blob) { route = "remote"; return blob; }
    route = "devices";
  }
  return readDevices(device, path, max);
}

const asDataUrl = (blob, mime) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result));
  reader.onerror = () => reject(reader.error || new Error(FILE_ERROR));
  reader.readAsDataURL(new Blob([blob], { type: mime }));
});

/** Saves a device file: its bytes as application/octet-stream through <a download> (never opened as a page). */
export async function downloadDeviceFile(att) {
  if (att.size === null || att.size > 4 * 1024 * 1024) toast(`正在下载 ${att.name}…`, { type: "info" });
  try {
    const blob = await fetchDeviceFile(att.device, att.path);
    const url = URL.createObjectURL(new Blob([blob], { type: "application/octet-stream" }));
    const a = el("a", { href: url, download: att.name || "download", hidden: true });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return true;
  } catch (error) {
    toast(error.message === FILE_ERROR ? FILE_ERROR : `${FILE_ERROR}（${error.message}）`, { type: "bad", title: "没能下载" });
    return false;
  }
}

/** A full-size view of an image already in the page (a data: URL). */
export function showImageModal(src, title = "图片", actions = []) {
  modal({ title, size: "lg", body: el("div", { class: "chat-lightbox" }, el("img", { src, alt: title })), actions: [...actions, { label: "关闭" }] });
}

/** "图片（点击显示）": stands in for an image while 显示图片 is off; a click shows that one image (make()). */
export function imagePlaceholder(make, title = "") {
  const button = el("button", { class: "img-hidden", type: "button", title: title || "显示图片已关闭，点击显示这张" },
    icon("image", { size: 14 }), el("span", {}, "图片（点击显示）"));
  button.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();   // inside a <summary>: do not toggle it
    const node = make();
    if (node) button.replaceWith(node);
  });
  return button;
}

/** Runs `load` once the node is (nearly) on screen. */
function whenVisible(node, load) {
  if (typeof IntersectionObserver !== "function") { setTimeout(load, 0); return; }
  const observer = new IntersectionObserver((entries) => {
    if (!entries.some((e) => e.isIntersecting)) return;
    observer.disconnect();
    load();
  }, { rootMargin: "300px" });
  observer.observe(node);
}

function fileCard(att, { deviceName, note = "" }) {
  const size = fileSize(att.size);
  const where = deviceName ? deviceName(att.device) : "";
  const status = el("span", { class: "file-msg-note" }, note);
  const button = el("button", { class: "btn btn-sm", type: "button", "aria-label": `下载 ${att.name}`, onclick: async () => {
    button.disabled = true;
    const ok = await downloadDeviceFile(att);
    button.disabled = false;
    status.textContent = ok ? "" : FILE_ERROR;
  } }, icon("download", { size: 14 }), "下载");
  return el("div", { class: "file-msg-card", title: att.path },
    el("span", { class: "file-msg-icon" }, icon(/^image\//.test(att.mime) ? "image" : "file-text", { size: 18 })),
    el("span", { class: "file-msg-meta" },
      el("span", { class: "file-msg-name truncate" }, att.name),
      el("span", { class: "file-msg-sub truncate" }, [size, where ? `在 ${where} 上` : ""].filter(Boolean).join(" · ")),
      status),
    button);
}

/** The preview (and under it the card, for 下载); on an error the whole preview becomes the card with the error line. */
function imagePreview(att, opts) {
  const wrap = el("div", { class: "file-msg-preview" });
  const box = el("div", { class: "file-msg-img loading", title: att.path }, el("span", { class: "spinner" }), el("span", { class: "faint xs" }, `读取 ${att.name}…`));
  whenVisible(box, async () => {
    try {
      const blob = await fetchDeviceFile(att.device, att.path, { max: FILE_PREVIEW_MAX });
      const src = await asDataUrl(blob, att.mime);
      const img = el("img", { src, alt: att.name, tabindex: "0", title: `${att.name}${att.size !== null ? ` · ${fileSize(att.size)}` : ""} · 点击查看大图` });
      const open = () => showImageModal(src, att.name, [{ label: "下载", icon: "download", onClick: () => { downloadDeviceFile(att); return false; } }]);
      img.addEventListener("click", open);
      img.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
      box.classList.remove("loading");
      box.replaceChildren(img);
    } catch {
      wrap.replaceWith(fileCard(att, { ...opts, note: FILE_ERROR }));
    }
  });
  wrap.append(box, fileCard(att, opts));
  return wrap;
}

/** The body of a kind "file" message: the preview or the card, and the caption. null: not a usable file message. */
export function fileMessageNode(message, { showImages = true, deviceName = null } = {}) {
  const att = fileAttachment(message);
  if (!att) return null;
  const caption = String(message?.body || "").trim();
  let main;
  if (filePreviewKind(att) === "image") {
    const preview = () => imagePreview(att, { deviceName });
    main = showImages ? preview() : imagePlaceholder(preview, att.name);
  } else main = fileCard(att, { deviceName });
  return el("div", { class: "file-msg" }, caption ? el("div", { class: "file-msg-caption" }, caption) : null, main);
}
