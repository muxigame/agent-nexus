// Pure settings and helpers of the remote terminal page (importable by node tests).

// Windows Terminal's proportions (Cascadia, a bar cursor, room around the text) on a slightly cool black; the bright
// colours are brighter than the plain ones, so bold prompts and `ls` keep their weight.
export const TERMINAL_THEME = {
  background: "#0e1116", foreground: "#d5dae3", cursor: "#7ab4ff", cursorAccent: "#0e1116",
  selectionBackground: "#2f5d9e80", selectionInactiveBackground: "#3a455880",
  black: "#1b2028", red: "#f0717b", green: "#8fce7e", yellow: "#e8c46c", blue: "#6cb0ff", magenta: "#cf8ef4", cyan: "#5cc9d3", white: "#d5dae3",
  brightBlack: "#67718a", brightRed: "#ff8f97", brightGreen: "#aee59d", brightYellow: "#ffdc8a", brightBlue: "#93c7ff",
  brightMagenta: "#e0b0ff", brightCyan: "#86e3ea", brightWhite: "#ffffff",
};
export const TERMINAL_FONT = '"Cascadia Mono", "Cascadia Code", "JetBrains Mono", "SF Mono", "Sarasa Mono SC", Consolas, Menlo, "Microsoft YaHei Mono", "PingFang SC", monospace';
export const FONT_SIZES = [10, 11, 12, 13, 14, 15, 16, 17, 18, 20, 22, 24];

/** ws(s)://host<base>/<id>/terminal/ws?shell=…&cols=…&rows=… — base is /api/devices (gateway) or /api/remote/devices (client). */
export function terminalSocketURL(deviceId, { shell = "", cols = 120, rows = 32 } = {}, loc = location, base = "/api/devices") {
  const scheme = loc.protocol === "https:" ? "wss" : "ws";
  const query = new URLSearchParams({ shell, cols: String(cols), rows: String(rows) });
  return `${scheme}://${loc.host}${base}/${encodeURIComponent(deviceId)}/terminal/ws?${query}`;
}

/** Where the terminal page talks to: the gateway console (owner) or the local client (this device's credential). */
export const GATEWAY_TERMINAL_API = {
  devices: "/api/devices",
  info: (id) => `/api/devices/${encodeURIComponent(id)}/terminal`,
  socketBase: "/api/devices",
  external: null,
  back: { label: "设备", href: "#/devices" },
};
export const CLIENT_TERMINAL_API = {
  devices: "/api/devices",
  info: (id) => `/api/remote/devices/${encodeURIComponent(id)}/terminal`,
  socketBase: "/api/remote/devices",
  external: (id) => `/api/remote/devices/${encodeURIComponent(id)}/terminal/external`,
  back: { label: "设备", href: "#/devices" },
};

/** "ps" (PowerShell), "cmd", or "sh" (bash, zsh, Git Bash, …): how a shell id quotes and chains commands. */
export function shellFamily(shell = "") {
  if (/^(pwsh|powershell)/.test(shell)) return "ps";
  return shell === "cmd" ? "cmd" : "sh";
}

/** A program by name, or by full path (quoted; PowerShell runs a quoted path only after `&`). */
export function runCommand(command, shell = "") {
  if (!/[\\/]/.test(command)) return command;
  return shellFamily(shell) === "ps" ? `& "${command}"` : `"${command}"`;
}

/** OpenAI's standalone installers (github.com/openai/codex README); they put codex in the user's
 *  own folder, which a shell opened before the install does not have on its PATH yet. */
export const CODEX_INSTALL = {
  sh: "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
  windows: 'powershell -ExecutionPolicy ByPass -c "irm https://chatgpt.com/codex/install.ps1 | iex"',
};
const CODEX_INSTALLED = {
  ps: "$env:LOCALAPPDATA\\Programs\\OpenAI\\Codex\\bin\\codex.exe",
  cmd: "%LOCALAPPDATA%\\Programs\\OpenAI\\Codex\\bin\\codex.exe",
  sh: "$LOCALAPPDATA/Programs/OpenAI/Codex/bin/codex.exe",  // Git Bash
};

/** What the 终端 page's Codex button types (then Enter), for ``cli`` = the device's codex entry
 *  (null: not installed) in ``shell`` on ``platform`` (sys.platform of the device):
 *  - launch: codex;
 *  - login: not signed in -- a device code first (the browser sign-in would open on that
 *    computer's screen, and its callback is that computer's localhost), then codex either way
 *    (its own sign-in screen remains when device codes are off for the account);
 *  - install: the official installer, then the same sign-in, then codex. */
export function codexPlan({ platform = "", shell = "", cli = null } = {}) {
  const family = shellFamily(shell);
  const then = family === "cmd" ? " & " : "; ";
  if (cli) {
    const run = runCommand(cli.command || "codex", shell);
    if (cli.signed_in === false) return { kind: "login", text: `${run} login --device-auth${then}${run}` };
    return { kind: "launch", text: run };
  }
  const windows = platform === "win32";
  const path = windows ? CODEX_INSTALLED[family] : "$HOME/.local/bin/codex";
  const run = family === "ps" ? `& "${path}"` : `"${path}"`;
  const install = windows ? CODEX_INSTALL.windows : CODEX_INSTALL.sh;
  const after = family === "ps" ? `if ($?) { ${run} login --device-auth; ${run} }` : `${run} login --device-auth${then}${run}`;
  return { kind: "install", text: family === "ps" ? `${install}; ${after}` : `${install} && ${after}`,
    install, path };
}

/** Keys a phone keyboard lacks, as the bytes a terminal sends. */
export const EXTRA_KEYS = [
  ["Esc", "\x1b"], ["Tab", "\t"], ["Ctrl+C", "\x03"], ["Ctrl+D", "\x04"], ["Ctrl+L", "\x0c"],
  ["↑", "\x1b[A"], ["↓", "\x1b[B"], ["←", "\x1b[D"], ["→", "\x1b[C"],
];
