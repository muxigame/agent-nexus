// The desktop itself: the files of the account's own desktop folder on the server (~/Desktop, or where xdg-user-dirs says),
// under the windows. It is that folder: what a terminal puts there shows up, what is put here lies there.
import { onClip } from "/ui/sd-clip.js";
import { entryTile, fileActions, isCut, join, tiles } from "/ui/sd-filekit.js";
import { appIcon } from "/ui/sd-icons.js";
import { sheetsOver } from "/ui/sd-windows.js";

const MAX = 400;

/** ``fixed()``: icons of the look's own, as [application, name]; ``blankMenu()``: what a click beside the icons offers. */
export function desktopField(frame, shell, { fixed, blankMenu }) {
  const { desk } = shell, sheets = sheetsOver(frame);
  let entries = [], unwatch = null, watched = "", there = false;
  const path = () => shell.facts.desktop || "";
  const host = { el: frame, sheet: sheets.sheet, get dialog() { return sheets.open; }, closing: false };
  const actions = fileActions({ host, shell, folder: path, reload: load, go: (to) => shell.open("files", { path: to }) });
  const field = tiles({ size: 46, cls: "desk", onOpen: (row) => (row.app ? shell.open(row.app) : actions.open(row)), onDrag: actions.drag, menu(some) {
    const files = some.filter((row) => !row.fixed);
    if (some.length && !files.length) return [{ label: "打开", run: () => shell.open(some[0].app) }];
    return files.length ? actions.context(files) : [...(path() ? [...actions.making(), "-", actions.pasting(), "-"] : []), ...blankMenu()];
  } });

  function draw() {
    const cut = isCut(desk);
    field.set([...fixed().map(([app, name]) => ({ id: `app:${app}`, name, app, fixed: true, glyph: () => appIcon(app, 42) })), ...entries.map((e) => ({ ...entryTile(e), cls: cut(e.path) ? "cut" : "" }))]);
  }
  async function load() {
    if (!path()) return;
    if (watched !== path()) { unwatch?.(); watched = path(); unwatch = desk.watch(watched, load); }
    try {
      const answer = await desk.call("fs.list", { path: path() }, { quiet: true });
      desk.listed(answer.path, answer.changed);
      there = true;
      entries = answer.entries.filter((e) => !e.name.startsWith(".")).slice(0, MAX).map((e) => ({ ...e, path: join(answer.path, e.name) }));
    } catch (error) {
      if (error.code !== "missing_path") return;  // away for a moment, or not to be read: what was there stays
      desk.listed(watched, 0);
      there = false;
      entries = [];
    }
    draw();
  }
  field.el.addEventListener("keydown", (event) => actions.key(event, field.selection.filter((row) => !row.fixed)));
  actions.zone(field.el, (event) => {
    const row = event.target.closest(".sd-tile"), entry = row && entries.find((e) => e.path === row.dataset.id);
    return entry?.dir ? { path: entry.path, el: row } : { path: path(), el: field.el };
  });
  const forget = onClip(draw);
  return { el: field.el, host, draw, load, get there() { return there; }, dispose() { host.closing = true; forget(); unwatch?.(); } };
}
