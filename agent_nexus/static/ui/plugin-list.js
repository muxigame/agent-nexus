// 本机 · 插件: which rows the list shows (docs/ui-spec.md §4.2, design §6.12).
// Besides the plugins this device has or its agent-nexus.json names, the list offers every plugin of the
// gateway's 插件库 that runs here and is not on this device yet: a 未安装 row with “从插件库安装”, the row
// ONES gets when a migrated configuration names it. So the private plugins (聚变云, ONES, 收款目录 …) show
// up on every device that has joined the gateway, not only where an old configuration registered them.

/**
 * ``plugins`` (from /api/plugins) followed by a 未安装 entry for the newest version of each 插件库 package
 * this device can run and does not have. Library-only entries carry ``library_only: true``: there is no
 * configuration entry to remove for them.
 */
export function listedPlugins(plugins, packages) {
  const list = Array.isArray(plugins) ? plugins : [];
  const known = new Set(list.map((p) => p.name));
  const extra = [];
  for (const pkg of Array.isArray(packages) ? packages : []) {
    if (!pkg || !pkg.latest || pkg.installed || pkg.supported === false || known.has(pkg.name)) continue;
    known.add(pkg.name);
    extra.push({ name: pkg.name, title: pkg.title || pkg.name, description: pkg.description || "",
      installed: false, enabled: false, status: "not_installed", library_only: true });
  }
  extra.sort((a, b) => a.name.localeCompare(b.name));
  return [...list, ...extra];
}
