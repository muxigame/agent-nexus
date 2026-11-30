/* Appearance boot: a classic (blocking) script loaded in <head> before the stylesheets, so the
 * page's look is decided before first paint. Two independent axes, both remembered per browser:
 *   anx-style  "auto" | "pure" | "mica" | "adwaita" -> <html data-style="pure|mica|adwaita">
 *              (auto: mica on Windows, adwaita on Linux desktops such as Ubuntu, pure elsewhere)
 *   anx-theme  "system" | "light" | "dark" -> <html data-theme="light|dark"> (system: no attribute)
 * ui.js exports setStyle / setTheme that write the same keys and attributes.
 * Inside the desktop app (its shell defines window.__ANX_DESKTOP__, docs/ui-spec.md §1.8) the page draws its own
 * window bar: <html data-desktop="windows|macos|linux"> (and data-desktop-controls="none" on macOS, whose traffic
 * lights stay native) is set here too, with the remembered 侧边栏 choice (anx-sidebar -> data-sidebar="hidden"),
 * so the layout has room for the bar from the first frame. A browser has no bridge and keeps its layout. */
(function () {
  var root = document.documentElement;
  function read(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function isWindows() {
    try {
      var data = navigator.userAgentData;
      if (data && data.platform) return /windows/i.test(data.platform);
    } catch (e) { /* ignore */ }
    return /windows/i.test(navigator.userAgent || "") || /^win/i.test(navigator.platform || "");
  }
  function isLinuxDesktop() {
    var ua = navigator.userAgent || "";
    if (/android|cros/i.test(ua)) return false;
    try {
      var data = navigator.userAgentData;
      if (data && data.platform) return /linux/i.test(data.platform);
    } catch (e) { /* ignore */ }
    return /linux|x11|ubuntu/i.test(ua) || /linux/i.test(navigator.platform || "");
  }
  var style = read("anx-style");
  if (style !== "pure" && style !== "mica" && style !== "adwaita") style = isWindows() ? "mica" : isLinuxDesktop() ? "adwaita" : "pure";
  if (!root.hasAttribute("data-style")) root.setAttribute("data-style", style);
  var desktop = typeof window !== "undefined" ? window.__ANX_DESKTOP__ : null;
  if (desktop && typeof desktop.call === "function") {
    root.setAttribute("data-desktop", String(desktop.platform || "desktop"));
    if (desktop.controls === false) root.setAttribute("data-desktop-controls", "none");
    if (read("anx-sidebar") === "hidden") root.setAttribute("data-sidebar", "hidden");
  }
  var theme = read("anx-theme");
  if ((theme === "light" || theme === "dark") && !root.hasAttribute("data-theme")) root.setAttribute("data-theme", theme);
})();
