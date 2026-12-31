// The server desktop's own pictures: application icons, folders and files. One drawing per application, filled shapes on
// a 24 grid in two tones (``class="b"`` is the paler one); sd.css sets it as each look does -- white on a coloured plate
// (macOS, Ubuntu) or coloured without one (Windows 11).
import { el, icon as line } from "/ui/ui.js";

/** id -> [first colour, second colour, drawing] */
const APPS = {
  terminal: ["#3b4252", "#14171f", '<path d="M5.3 7.3a1.2 1.2 0 0 1 1.7 0l3.9 3.9a1.2 1.2 0 0 1 0 1.7L7 16.8a1.2 1.2 0 1 1-1.7-1.7L8.4 12 5.3 9a1.2 1.2 0 0 1 0-1.7Z"/><rect class="b" x="11.5" y="15" width="7.5" height="2.3" rx="1.15"/>'],
  files: ["#49b1f5", "#1677d6", '<path class="b" d="M3.5 7.2A2.2 2.2 0 0 1 5.7 5h3.2c.6 0 1.2.3 1.6.7l1.2 1.4h6.6a2.2 2.2 0 0 1 2.2 2.2v1.2h-17Z"/><path d="M3.5 10h17v6.8a2.2 2.2 0 0 1-2.2 2.2H5.7a2.2 2.2 0 0 1-2.2-2.2Z"/>'],
  editor: ["#ffb340", "#f0790a", '<path class="b" d="M6.4 3.5h7.2l4.4 4.4v10.4a2.2 2.2 0 0 1-2.2 2.2H6.4a2.2 2.2 0 0 1-2.2-2.2V5.7c0-1.2 1-2.2 2.2-2.2Z"/><path d="m18.9 9.7 1.4 1.4c.5.5.5 1.3 0 1.8l-6 6-3.3.8c-.4.1-.7-.3-.6-.7l.8-3.2 6-6c.4-.6 1.2-.6 1.7-.1Z"/>'],
  monitor: ["#4cd07d", "#149a52", '<rect class="b" x="3.5" y="4.5" width="17" height="15" rx="2.6"/><path d="M4.6 13.3h3l1.7-5.1c.2-.7 1.2-.7 1.4 0l2.4 7 1.2-3.1c.1-.3.4-.5.7-.5h4.4v1.7h-3.8l-1.9 4.7c-.2.6-1.1.6-1.4 0L10 11l-1.1 3.5c-.1.3-.4.5-.7.5H4.6Z"/>'],
  services: ["#8f97a8", "#565d6e", '<path d="M10.4 3.6h3.2l.5 2.2 1.6.9 2.1-.7 1.6 2.8-1.6 1.5v1.9l1.6 1.5-1.6 2.8-2.1-.7-1.6.9-.5 2.2h-3.2l-.5-2.2-1.6-.9-2.1.7-1.6-2.8 1.6-1.5v-1.9L4.6 8.8 6.2 6l2.1.7 1.6-.9Z"/><circle class="h" cx="12" cy="11.3" r="2.7"/>'],
  logs: ["#7e8cf8", "#4a55d9", '<rect class="b" x="4.5" y="3.5" width="15" height="17" rx="2.6"/><rect x="7.3" y="7" width="9.4" height="1.9" rx=".95"/><rect x="7.3" y="11" width="9.4" height="1.9" rx=".95"/><rect x="7.3" y="15" width="5.6" height="1.9" rx=".95"/>'],
  docker: ["#3aa5f5", "#0c62c4", '<path class="b" d="M5 9.2h2.8V12H5Zm3.4 0h2.8V12H8.4Zm3.4 0h2.8V12h-2.8ZM8.4 5.8h2.8v2.8H8.4Zm3.4 0h2.8v2.8h-2.8Z"/><path d="M2.8 12.8h14c1 0 1.7-.3 2.2-1 .7.1 1.6 0 2.3-.4-.3 1.6-1.4 2.6-3 2.8-1.200 3.200-3.900 4.800-7.900 4.800-4.700 0-7.200-2.100-7.600-6.200Z"/>'],
  web: ["#35c4b5", "#0b8b86", '<circle class="b" cx="12" cy="12" r="8.7"/><path d="M12 3.300c2.700 0 4.500 4 4.500 8.700s-1.800 8.700-4.500 8.700S7.500 16.700 7.500 12 9.300 3.300 12 3.300Zm0 1.700c-1.300 0-2.800 3-2.800 7s1.500 7 2.800 7 2.800-3 2.800-7-1.500-7-2.800-7Z"/><path d="M3.700 11.150h16.600v1.700H3.700Z"/>'],
  firewall: ["#ff7a6b", "#d33a2f", '<path class="b" d="M12 3.200c2 1.600 4.300 2.400 7 2.500.5 0 .8.400.8.800v5c0 4.500-2.600 7.500-7.500 9.300a.9.9 0 0 1-.6 0c-4.900-1.800-7.500-4.800-7.500-9.300v-5c0-.4.300-.8.800-.8 2.700-.1 5-.9 7-2.500Z"/><path d="M15.900 8.900a1 1 0 0 1 .1 1.400l-4.300 5a1 1 0 0 1-1.500 0l-2.200-2.300a1 1 0 1 1 1.500-1.400l1.400 1.500 3.600-4.100a1 1 0 0 1 1.400-.1Z"/>'],
  tasks: ["#b588f7", "#7b45d8", '<circle class="b" cx="12" cy="12.400" r="8.400"/><path d="M12 7.200c.5 0 .95.400.95.950v3.850l2.750 1.700a.95.95 0 1 1-1 1.600l-3.200-1.950a.95.95 0 0 1-.45-.8V8.150c0-.55.4-.95.95-.95Z"/><path d="M9.700 2.400h4.600v1.800H9.700Z"/>'],
  store: ["#5aa7ff", "#2463eb", '<path class="b" d="M8 8V7a4 4 0 0 1 8 0v1h-1.800V7a2.200 2.200 0 0 0-4.400 0v1Z"/><path d="M5.300 8h13.400c.6 0 1 .5 1 1l-.8 9.500a2.200 2.200 0 0 1-2.200 2H7.300a2.200 2.200 0 0 1-2.200-2L4.300 9c0-.5.4-1 1-1Zm6.700 2.200c-.5 0-.9.400-.9.900v3.700l-1.100-1.100a.9.9 0 0 0-1.300 1.300l2.700 2.600c.3.300.9.300 1.200 0l2.700-2.600a.9.900 0 0 0-1.300-1.300l-1.100 1.100v-3.700c0-.5-.4-.9-.9-.9Z" fill-rule="evenodd"/>'],
  database: ["#f7a14a", "#c95f12", '<path d="M12 3.300c4.300 0 7.300 1.300 7.300 3.100S16.300 9.500 12 9.500 4.700 8.200 4.700 6.400 7.700 3.300 12 3.300Z"/><path class="b" d="M4.700 8.600c1.400 1.300 4.100 2.100 7.300 2.100s5.900-.8 7.300-2.100v3.200c0 1.800-3 3.100-7.300 3.100s-7.300-1.300-7.300-3.100Z"/><path d="M4.700 14c1.400 1.300 4.100 2.100 7.300 2.100s5.900-.8 7.300-2.100v3.500c0 1.800-3 3.200-7.300 3.200s-7.300-1.400-7.300-3.200Z"/>'],
  git: ["#f4664a", "#c73a20", '<path class="b" d="M12 2.900c.5 0 1 .2 1.400.6l7.100 7.100c.8.800.8 2 0 2.800l-7.100 7.100c-.8.8-2 .8-2.800 0l-7.100-7.100c-.8-.8-.8-2 0-2.800l7.100-7.100c.4-.4.900-.6 1.400-.6Z"/><path d="M10.900 6.600a1.700 1.700 0 0 1 2.300 1.900l2.300 2.300a1.700 1.700 0 1 1-1.200 1.200l-1.500-1.500v3.700a1.700 1.700 0 1 1-1.600 0V9.800a1.700 1.700 0 0 1-.6-1l-.7-.7Z"/>'],
  ssh: ["#5e6a86", "#2d3550", '<path class="b" d="M14.700 3.300a6 6 0 1 1-1.900 11.700l-1.200 1.200H9.900v1.700H8.200v1.700H4.300a.9.900 0 0 1-.9-.9v-2.600c0-.3.100-.5.300-.7l5.300-5.300a6 6 0 0 1 5.700-6.800Z"/><circle class="h" cx="16.100" cy="7.900" r="1.900"/>'],
  disks: ["#aab3c2", "#6a7488", '<path class="b" d="M6.700 4.500h10.600c.8 0 1.500.4 1.900 1.200l2 6.300H2.800l2-6.300c.4-.8 1.100-1.200 1.900-1.200Z"/><path d="M2.800 13.300h18.400v4a2.200 2.200 0 0 1-2.200 2.200H5a2.200 2.200 0 0 1-2.200-2.200Z"/><circle class="h" cx="17.600" cy="16.400" r="1.200"/><circle class="h" cx="13.900" cy="16.400" r="1.200"/>'],
  settings: ["#9aa1ad", "#5f6673", '<path class="b" d="M4 6.100h9.500v1.900H4Zm12.800 0H20v1.900h-3.200ZM4 11.050h3.200v1.900H4Zm6.500 0H20v1.900h-9.500ZM4 16h7.500v1.900H4Zm10.800 0H20v1.900h-5.200Z"/><circle cx="15.200" cy="7.050" r="2.300"/><circle cx="8.900" cy="12" r="2.300"/><circle cx="13.200" cy="16.950" r="2.300"/>'],
  history: ["#6fc6a8", "#2b8a6c", '<path class="b" d="M6 3.500h12a2 2 0 0 1 2 2V21l-2.700-1.700L14.700 21 12 19.300 9.300 21l-2.600-1.700L4 21V5.500a2 2 0 0 1 2-2Z"/><rect x="7.500" y="7.200" width="9" height="1.800" rx=".9"/><rect x="7.500" y="11" width="9" height="1.800" rx=".9"/><rect x="7.500" y="14.800" width="5" height="1.800" rx=".9"/>'],
  bin: ["#e6e9ee", "#b9c0cb", '<path class="b" d="M5.600 7.500h12.800l-1 11.300a2.200 2.200 0 0 1-2.200 2H8.800a2.200 2.200 0 0 1-2.200-2Z"/><path d="M9.800 3.200h4.400c.5 0 .9.300 1 .8l.3 1h3.200c.6 0 1 .4 1 1v.300c0 .6-.4 1-1 1H5.300a1 1 0 0 1-1-1V6c0-.6.4-1 1-1h3.200l.3-1c.1-.5.500-.8 1-.8Z"/>'],
};

/** An application's icon, ``size`` px square. */
export function appIcon(id, size = 48) {
  const [from, to, drawing] = APPS[id] || APPS.settings;
  const box = el("span", { class: `sd-icon sd-icon-${id}`, "aria-hidden": "true", style: `--i:${size}px;--from:${from};--to:${to}` });
  box.innerHTML = `<svg viewBox="0 0 24 24">${drawing}</svg>`;
  return box;
}

const KINDS = [
  ["image", /\.(png|jpe?g|gif|webp|svg|ico|bmp|avif|heic)$/i, "#2fa86b"], ["video", /\.(mp4|mkv|mov|webm|avi|m4v)$/i, "#8f5be8"],
  ["audio", /\.(mp3|flac|wav|ogg|m4a|aac)$/i, "#e3568a"], ["archive", /\.(zip|t?gz|tar|bz2|xz|zst|7z|rar|deb|rpm|tbz2|txz)$/i, "#c08a2d"],
  ["code", /\.(js|mjs|cjs|ts|tsx|jsx|py|sh|bash|zsh|go|rs|c|h|cpp|java|kt|rb|php|lua|pl|sql|css|scss|html?|vue|svelte)$/i, "#2b7fe0"],
  ["config", /(\.(conf|cfg|ini|ya?ml|json|toml|env|service|timer|socket|xml|list|rules|properties)|^\.[a-z]+rc|^(Dockerfile|Makefile|crontab|fstab|hosts))$/i, "#6b7486"],
  ["text", /\.(txt|md|log|csv|rst|out|err)$/i, "#6b7486"], ["pdf", /\.pdf$/i, "#d3423a"],
];
export function fileKind(name) { return KINDS.find(([, pattern]) => pattern.test(name)) || ["file", null, "#8a93a3"]; }

const GLYPH = { image: '<path d="m7.500 17 3-4 2 2.400 1.700-2 2.800 3.600Z"/><circle cx="9.200" cy="10.700" r="1.200"/>', archive: '<path d="M11 8h1.200v1.400H11Zm1.200 1.400h1.200v1.400h-1.200ZM11 10.800h1.200v1.400H11Zm1.200 1.400h1.200v1.400h-1.200ZM11 14.400h2.400V17H11Z"/>',
  code: '<path d="m9.800 10.300-2.500 2.500 2.500 2.500.9-.9-1.600-1.600 1.600-1.600Zm4.400 0-.9.9 1.600 1.600-1.600 1.600.9.9 2.500-2.500Z"/>', text: '<path d="M8 10h8v1.100H8Zm0 2.600h8v1.100H8Zm0 2.600h5v1.100H8Z"/>',
  config: '<path d="M8 10.300h4v1.100H8Zm5.500 0H16v1.100h-2.500ZM8 12.900h1.500V14H8Zm3 0h5V14h-5Zm-3 2.600h5v1.100H8Z"/>', video: '<path d="M10.300 9.800v6l5-3Z"/>',
  audio: '<path d="M11 9.500 15.500 8.600v6a1.700 1.700 0 1 1-1.200-1.600v-2.600l-2.100.4v4.700a1.700 1.700 0 1 1-1.200-1.600Z"/>', pdf: '<path d="M8 10h8v1.100H8Zm0 2.600h8v1.100H8Zm0 2.600h8v1.100H8Z"/>', file: "" };

/** A folder or a file as the look draws it. ``entry``: { name, dir, link, special }. */
export function fileIcon(entry, size = 20) {
  const box = el("span", { class: `sd-file ${entry.dir ? "dir" : ""}`, "aria-hidden": "true", style: `--i:${size}px` });
  if (entry.dir) {
    box.innerHTML = '<svg viewBox="0 0 24 24"><path class="back" d="M2.500 6.200c0-1 .8-1.900 1.900-1.900h4.300c.5 0 1 .2 1.400.6l1.200 1.300h8.300c1 0 1.900.8 1.900 1.900v9.700H2.500Z"/><path class="front" d="M2.500 9.100h19v8.700c0 1-.8 1.900-1.900 1.900H4.400c-1 0-1.900-.8-1.900-1.900Z"/></svg>';
  } else {
    const [kind, , tone] = fileKind(entry.name);
    box.style.setProperty("--tone", tone);
    box.innerHTML = `<svg viewBox="0 0 24 24"><path class="sheet" d="M6.700 2.500h7l5.300 5.300v11.500c0 1.200-1 2.200-2.200 2.200H6.700c-1.200 0-2.200-1-2.200-2.200V4.700c0-1.200 1-2.200 2.200-2.200Z"/><path class="fold" d="M13.700 2.500 19 7.800h-3.600c-.9 0-1.700-.8-1.700-1.700Z"/><g class="mark">${GLYPH[kind] || ""}</g></svg>`;
  }
  if (entry.link) box.append(line("arrow-up-right", { size: Math.max(9, Math.round(size * .42)), cls: "sd-link" }));
  return box;
}

/** The mark of each look's own menu button. */
export const MARKS = {
  pure: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.800 20 7.400v9.200l-8 4.600-8-4.600V7.400Zm0 3.200L6.800 9v6l5.200 3 5.200-3V9Z" fill-rule="evenodd"/><circle cx="12" cy="12" r="2.300"/></svg>',
  mica: '<svg viewBox="0 0 24 24"><defs><linearGradient id="sd-w" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#6fd3ff"/><stop offset="1" stop-color="#0067c0"/></linearGradient></defs><path fill="url(#sd-w)" d="M3 4.200C3 3.500 3.500 3 4.200 3h7v8.200H3ZM12.800 3h7c.7 0 1.200.5 1.200 1.200v7h-8.200ZM3 12.800h8.200V21h-7c-.7 0-1.200-.5-1.200-1.200Zm9.800 0H21v7c0 .7-.5 1.200-1.200 1.200h-7Z"/></svg>',
  grid: '<svg viewBox="0 0 24 24" fill="currentColor"><circle cx="5.500" cy="5.500" r="1.900"/><circle cx="12" cy="5.500" r="1.900"/><circle cx="18.500" cy="5.500" r="1.900"/><circle cx="5.500" cy="12" r="1.900"/><circle cx="12" cy="12" r="1.900"/><circle cx="18.500" cy="12" r="1.900"/><circle cx="5.500" cy="18.500" r="1.900"/><circle cx="12" cy="18.500" r="1.900"/><circle cx="18.500" cy="18.500" r="1.900"/></svg>',
};
