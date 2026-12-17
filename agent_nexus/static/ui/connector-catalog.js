// Presentation only: catalog entries retain their original records, IDs and actions. In
// particular, a local name is never an alias for a hub name or a reason to share credentials.
const PURPOSES = [
  ["设备与文件", /device|workspace|filesystem|file-system|desktop|文件|设备|桌面/i],
  ["协作与沟通", /\bones\b|wechat|wecom|slack|notion|mail|feishu|lark|jira|钉钉|飞书|微信|邮件|协作/i],
  ["开发与运维", /git(hub|lab)|unity|browser|devtools|playwright|chrome|vscode|cursor|cloudflare|aliyun|yunxiao|jubian-go|开发|云效|云端|阿里云|浏览器|聚变云/i],
  ["数据与业务", /payment|database|postgres|mysql|sqlite|redis|数据|收款|支付/i],
];
export const PURPOSE_LABELS = [...PURPOSES.map(([label]) => label), "其他工具"];

function hostOf(url) {
  try { return new URL(url).hostname; } catch { return ""; }
}

// Names and display labels are user-controlled. Only curated adapter IDs / exact endpoints
// may group different transports. Even then, keep every account as a separately targeted row.
function serviceKey(item, source) {
  if (source === "package") return null;
  if (item.transport === "stdio") {
    const args = item.command || [];
    if (args[0] === "github-mcp-server" && args[1] === "stdio") return "GitHub";
    if (args[0] === "npx" && args[args[1] === "-y" ? 2 : 1] === "@modelcontextprotocol/server-github") return "GitHub";
  } else {
    try {
      const url = new URL(item.url);
      if (url.origin === "https://api.githubcopilot.com" && /^\/mcp\/?$/.test(url.pathname)) return "GitHub";
    } catch { /* no public endpoint */ }
  }
  return null;
}

export function connectorInfo(item, source) {
  const builtin = item.builtin || item.source?.type === "builtin";
  const method = source === "gateway" ? "API" : source === "package" ? (builtin ? "内置" : "MCP")
    : item.transport === "stdio" ? "CLI" : "MCP";
  const scope = source === "gateway" ? "网关" : "本机";
  const host = hostOf(item.url);
  const service = serviceKey(item, source);
  // Do not index command arguments, URL paths/query strings, auth fields, or service responses.
  const text = [service, item.name, item.title, host, item.command?.[0], item.description].filter(Boolean).join(" ");
  const purpose = PURPOSES.find(([, pattern]) => pattern.test(text))?.[0] || "其他工具";
  const search = [text, purpose, scope, method].join(" ").toLowerCase();
  return { item, source, method, scope, service, purpose, search, host };
}

export function catalogGroups(entries, filter = "") {
  const groups = new Map(PURPOSE_LABELS.map((purpose) => [purpose, []]));
  const services = new Map();
  const query = filter.toLowerCase().trim();
  for (const entry of entries) {
    if (query && !entry.search.includes(query)) continue;
    const previous = entry.service && services.get(entry.service);
    if (previous) { previous.push(entry); continue; }
    const card = [entry];
    groups.get(entry.purpose).push(card);
    if (entry.service) services.set(entry.service, card);
  }
  return [...groups.entries()].filter(([, cards]) => cards.length);
}
