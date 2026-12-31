// What was copied in a server desktop: one clipboard for all of them in this browser -- another window and another
// server's desktop included -- beside the computer's own, which says whether something was copied elsewhere since.
import { el } from "/ui/ui.js";

const KEY = "anx.sd.clip";
/** how long the browser may take to say what a paste holds (static/local/desktop-ext.js) */
const PASTE_MS = 300;
const watchers = new Set();
let memory = null;

/** { id, device, from, paths, sizes: [[name, bytes | null (a folder)]], move, root, text, wrote } or null.
 *  ``text`` went to the computer's clipboard, and is there when ``wrote``. */
export function held() {
  try { return JSON.parse(localStorage.getItem(KEY)); } catch { return memory; }
}
export function hold(clip) {
  memory = clip;
  try { if (clip) localStorage.setItem(KEY, JSON.stringify(clip)); else localStorage.removeItem(KEY); } catch { /* private mode: this page alone knows */ }
  for (const fn of watchers) fn();
}
export function onClip(fn) {
  const other = (event) => { if (event.key === KEY) fn(); };
  watchers.add(fn);
  window.addEventListener("storage", other);
  return () => { watchers.delete(fn); window.removeEventListener("storage", other); };
}

/** The clip's own files, fetched onto this computer's clipboard before (sd-filekit.js)? */
const same = (clip, files) => files.length === clip.sizes.length && files.every((f) => clip.sizes.some(([name, size]) => name === f.name && (size === null || size === f.size)));

/** What a paste means: "files" brought from this computer, the "clip" itself, or "" for nothing. ``got``: what the
 *  computer's clipboard holds, null when the browser would not say. */
export function meaning(clip, got) {
  if (got?.files.length && !(clip && same(clip, got.files))) return "files";
  if (!clip || (got && !got.files.length && clip.wrote && got.text.replace(/\r\n/g, "\n") !== clip.text)) return "";
  return "clip";
}

/** Files a paste or a drop brings: to be called while its event lasts. ``trees``: when folders are among them. */
export function brought(data, now = new Date()) {
  const entries = [...(data?.items || [])].filter((item) => item.kind === "file").map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
  let files = [...(data?.files || [])];
  if (files.length === 1 && /^image\.(png|jpe?g)$/.test(files[0].name)) files = [picture(files[0], now)];
  return { files, trees: entries.some((entry) => entry.isDirectory) ? entries : null, text: data?.getData?.("text/plain") || "" };
}
/** A copied picture has no name of its own: every browser calls it "image.png". */
export function picture(blob, now = new Date()) {
  const two = (n) => String(n).padStart(2, "0");
  return new File([blob], `图片 ${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())} ${two(now.getHours())}.${two(now.getMinutes())}.${two(now.getSeconds())}.${blob.type === "image/jpeg" ? "jpg" : "png"}`, { type: blob.type });
}

/** Everything in the folders: { dirs: [[names]], files: [{ file, rel: [names of its folders] }] }. */
export async function unfold(entries) {
  const dirs = [], files = [];
  async function visit(entry, rel) {
    if (!entry.isDirectory) { files.push({ rel, file: await new Promise((resolve, reject) => { entry.file(resolve, reject); }) }); return; }
    const inside = [...rel, entry.name], reader = entry.createReader();
    dirs.push(inside);
    for (;;) {  // a hundred at a time
      const some = await new Promise((resolve, reject) => { reader.readEntries(resolve, reject); });
      if (!some.length) break;
      for (const child of some) await visit(child, inside);
    }
  }
  for (const entry of entries) await visit(entry, []);
  return { dirs, files };
}

/** Called from the keydown of Ctrl+V / Cmd+V, which must not be prevented: browsers hand the clipboard only to something
 *  that can be typed into, so for that moment there is one. What it got (``brought``), or null. */
export function pasteEvent(host) {
  const before = document.activeElement;
  const catcher = el("div", { class: "sd-catch", contenteditable: "true", "aria-hidden": "true" });
  return new Promise((resolve) => {
    const finish = (got) => { clearTimeout(timer); catcher.remove(); before?.focus?.({ preventScroll: true }); resolve(got); };
    const timer = setTimeout(finish, PASTE_MS, null);
    catcher.addEventListener("paste", (event) => { event.preventDefault(); event.stopPropagation(); finish(brought(event.clipboardData)); });
    host.append(catcher);
    catcher.focus({ preventScroll: true });
  });
}
