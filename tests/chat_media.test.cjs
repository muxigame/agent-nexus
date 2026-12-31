"use strict";
// Images in tool results, gateway file edits, files sent to the owner and the 显示图片 / 富文本显示 settings of the
// 对话 page (docs/agent-chat.md §4, §11): the pure helpers in ui/tool-format.js and static wiring checks of
// ui/chat.js, ui/file-message.js and ui/inbox.js.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agent_nexus/static");
const read = (rel) => fs.readFileSync(path.join(STATIC, rel), "utf8");
const load = () => import(pathToFileURL(path.join(STATIC, "ui/tool-format.js")).href);
const PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

test("image mimes: raster only, never svg", async () => {
  const { safeImageMime } = await load();
  for (const mime of ["image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "IMAGE/PNG"]) assert.equal(safeImageMime(mime), true, mime);
  for (const mime of ["image/svg+xml", "image/jpg", "text/html", "image/png;x", "", null, undefined, 3]) assert.equal(safeImageMime(mime), false, String(mime));
});

test("tool images: valid ones become data: URLs, stubs say how large, the rest is dropped, at most 4", async () => {
  const { toolImages, TOOL_IMAGE_B64_MAX } = await load();
  const out = toolImages([
    { mime: "image/png", data: PNG },
    { mime: "image/svg+xml", data: "PHN2Zz48L3N2Zz4=" },               // svg: dropped
    { mime: "image/png", data: "<script>" },                           // not base64: dropped
    { mime: "image/png", data: "A".repeat(TOOL_IMAGE_B64_MAX + 4) },   // over the cap: dropped
    { mime: "image/jpeg", omitted: true, bytes: 3.2 * 1024 * 1024 },
    "x", null,
  ]);
  assert.equal(out.length, 2);
  assert.equal(out[0].src, `data:image/png;base64,${PNG}`);
  assert.deepEqual(out[1], { omitted: true, mime: "image/jpeg", bytes: 3.2 * 1024 * 1024, text: "图片过大，未显示（3.2 MB）" });
  const many = toolImages(Array.from({ length: 7 }, () => ({ mime: "image/png", data: PNG })));
  assert.equal(many.length, 4);
  assert.deepEqual(toolImages(undefined), []);
  assert.deepEqual(toolImages("nope"), []);
});

test("omitted stub text and sizes", async () => {
  const { omittedImageText, fileSize } = await load();
  assert.equal(omittedImageText(3 * 1024 * 1024), "图片过大，未显示（3.0 MB）");
  assert.equal(omittedImageText(25 * 1024 * 1024), "图片过大，未显示（25 MB）");
  assert.equal(omittedImageText(2000), "图片过大，未显示（0.1 MB）");
  assert.equal(omittedImageText(0), "图片过大，未显示");
  assert.equal(omittedImageText(undefined), "图片过大，未显示");
  assert.equal(fileSize(0), "0 B");
  assert.equal(fileSize(512), "512 B");
  assert.equal(fileSize(1536), "1.5 KB");
  assert.equal(fileSize(12 * 1024 * 1024), "12 MB");
  assert.equal(fileSize(3 * 1024 ** 3), "3.0 GB");
  assert.equal(fileSize(-1), "");
  assert.equal(fileSize("x"), "");
});

test("file messages: the attachment, and preview vs card", async () => {
  const { fileAttachment, filePreviewKind, FILE_PREVIEW_MAX } = await load();
  const att = fileAttachment({ kind: "file", body: "截图", attachments: [
    { type: "file", device_id: "pc-a", path: "/home/user/x/shot.png", name: "shot.png", size: 2048, mime: "image/png" }] });
  assert.deepEqual(att, { device: "pc-a", path: "/home/user/x/shot.png", name: "shot.png", size: 2048, mime: "image/png" });
  assert.equal(filePreviewKind(att), "image");
  assert.equal(filePreviewKind({ ...att, size: FILE_PREVIEW_MAX + 1 }), "card");
  assert.equal(filePreviewKind({ ...att, size: null }), "image");
  assert.equal(filePreviewKind({ ...att, mime: "image/svg+xml" }), "card");
  assert.equal(filePreviewKind({ ...att, mime: "application/pdf" }), "card");
  // the name falls back to the path's base name; an attachment without a device or path is not usable
  assert.equal(fileAttachment({ attachments: [{ type: "file", device_id: "d", path: "C:\\Users\\user\\a.zip" }] }).name, "a.zip");
  assert.equal(fileAttachment({ attachments: [{ type: "file", path: "/x" }] }), null);
  assert.equal(fileAttachment({ attachments: [{ type: "link", device_id: "d", path: "/x" }] }), null);
  assert.equal(fileAttachment({}), null);
});

test("view settings: both on by default, off only when stored false", async () => {
  const { viewPrefs, VIEW_DEFAULTS } = await load();
  assert.deepEqual(VIEW_DEFAULTS, { showImages: true, richText: true });
  assert.deepEqual(viewPrefs({}), { showImages: true, richText: true });
  assert.deepEqual(viewPrefs(null), { showImages: true, richText: true });
  assert.deepEqual(viewPrefs({ showImages: false }), { showImages: false, richText: true });
  assert.deepEqual(viewPrefs({ richText: false, showImages: "no" }), { showImages: true, richText: false });
});

test("chat.js wiring: images in tool rows, remote diffs, file messages, the two settings", () => {
  const chat = read("ui/chat.js");
  // tool images: validated through toolImages, a strip in the summary and larger in the body, full size on click
  assert.match(chat, /const images = toolImages\(ev\.images\)/);
  assert.match(chat, /class: "chat-tool-thumbs"/);
  assert.match(chat, /showImageModal\(image\.src/);
  // the one-line row keeps its ✓ / ✗ status icon first
  const card = read("ui/chat-tool-card.js");
  assert.match(chat, /images: images\.map\(\(image, i\) => toolImage\(image, shown, i, "full"\)\)/);
  assert.match(card, /class: "chat-tool-images" \}, images/);
  assert.match(chat, /return chatToolCard\(\{ status: ev\.status, label: shown\.label, nameTip, titleNode/);
  assert.match(chat, /extra: images.length \? el\("span", \{ class: "chat-tool-thumbs"/);
  assert.match(chat, /body: hasBody \? \(\) => toolBody\(ev, shown, input, output, images\)/);
  assert.match(card, /el\("summary", \{\}, mark,[\s\S]*titleNode,[\s\S]*extra/);
  assert.match(card, /icon\("circle-x",[\s\S]*icon\("circle-check"/);
  // remote file_change: the device before the path, never opened as a run-device file
  assert.match(chat, /ev\.remote === true \? remoteDevice\(ev\.device, ev\.device_name\)/);
  assert.match(chat, /class: "chat-file-device truncate"/);
  // file messages: the conversation poll keeps kind and attachments; mailNode renders them
  assert.match(chat, /kind: m\.kind \|\| ""/);
  assert.match(chat, /ev\.kind === "file" \? fileMessageNode\(ev/);
  // the ⋯ menu settings, stored per viewer, re-render the stream
  assert.match(chat, /label: "显示图片", toggle: true/);
  assert.match(chat, /label: "富文本显示", toggle: true/);
  assert.match(chat, /store\.write\(patch\)/);
  assert.match(chat, /rerenderStream\(\)/);
  assert.match(chat, /let view = viewPrefs\(store\.read\(\)\)/);
  assert.match(chat, /hideImages: !view\.showImages/);
  assert.match(chat, /view\.richText \? renderMarkdown\(text, ctx \|\| mdCtx\(\)\) : plainText\(text\)/);
  assert.match(chat, /case "mail": return \(\) => mailNode\(ev\)/);
});

test("file-message.js and inbox.js: text only, raster images only, the remote routes, the error line", () => {
  const fm = read("ui/file-message.js");
  assert.doesNotMatch(fm, /innerHTML|insertAdjacentHTML|outerHTML/);
  assert.match(fm, /\/api\/remote\/devices\/\$\{enc\(device\)\}\/files\/download\?path=/);
  assert.match(fm, /\/api\/devices\/\$\{enc\(device\)\}\/files\/read\?path=/);
  assert.match(fm, /export const FILE_ERROR = "设备不在线或文件已不存在"/);
  assert.match(fm, /"图片（点击显示）"/);
  assert.match(fm, /URL\.revokeObjectURL/);
  assert.match(fm, /filePreviewKind\(att\) === "image"/);
  const inbox = read("ui/inbox.js");
  assert.match(inbox, /import \{ fileMessageNode \} from "\.\/file-message\.js"/);
  assert.match(inbox, /message\.kind === "file" && !ask \? fileMessageNode\(message\)/);
  assert.match(inbox, /file: "文件"/);
  const css = read("ui/ui.css");
  for (const cls of [".chat-tool-thumbs", ".chat-tool-img.thumb", ".img-hidden", ".chat-plain", ".chat-file-device", ".file-msg-card"]) assert.ok(css.includes(cls), cls);
  assert.match(css, /\.chat-tool-img\.thumb \{ max-height: 120px;/);
  assert.match(css, /details\[open\] > summary \.chat-tool-thumbs \{ display: none; \}/);
  // local console: a plain link to the streaming route (any size); cloud console: chunks, capped, with progress
  assert.match(fm, /clickLink\(remoteUrl\(att\.device, att\.path\), att\.name\)/);
  assert.match(fm, /export const DOWNLOAD_MAX = 512 \* 1024 \* 1024/);
  assert.match(fm, /if \(total > max\)/);
});

test("markdown images honour 显示图片: a placeholder that renders the image on click", () => {
  const chat = read("ui/chat.js");
  assert.match(chat, /if \(ctx\.hideImages && !n\.external\) return imagePlaceholder\(\(\) => mdNode\(n, \{ \.\.\.ctx, hideImages: false \}\)/);
});

test("images: URL-safe base64 is shown, stub reasons get their own text", async () => {
  const { toolImages, omittedImageText } = await load();
  const [img] = toolImages([{ mime: "image/png", data: "iVBO-w_K" }]);
  assert.equal(img.src, "data:image/png;base64,iVBO+w/K");
  assert.equal(toolImages([{ mime: "image/png", data: "iVBORw0" }])[0].src, "data:image/png;base64,iVBORw0=");
  assert.equal(omittedImageText(3000, "type"), "图片未显示（格式不支持）");
  assert.equal(omittedImageText(3000, "invalid"), "图片未显示（数据无效）");
  assert.equal(omittedImageText(3 * 1024 * 1024, "history"), "较早的图片，历史中未保留（3.0 MB）");
  assert.equal(omittedImageText(3 * 1024 * 1024, "size"), "图片过大，未显示（3.0 MB）");
  assert.equal(toolImages([{ mime: "image/svg+xml", omitted: true, bytes: 3000, reason: "type" }])[0].text, "图片未显示（格式不支持）");
});

test("file messages: an unknown size (null) stays unknown", async () => {
  const { fileAttachment } = await load();
  assert.equal(fileAttachment({ attachments: [{ type: "file", device_id: "d", path: "/x/a.png", size: null }] }).size, null);
  assert.equal(fileAttachment({ attachments: [{ type: "file", device_id: "d", path: "/x/a.png", size: 0 }] }).size, 0);
});
