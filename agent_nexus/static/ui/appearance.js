/* Appearance boot: a classic (blocking) script loaded in <head> before the stylesheets, so the
 * page's look is decided before first paint. Two independent axes, both remembered per browser:
 *   anx-style  "auto" | "pure" | "mica" | "adwaita" -> <html data-style="pure|mica|adwaita">
 *              (auto: mica on Windows, adwaita on Linux desktops such as Ubuntu, pure elsewhere)
 *   anx-theme  "system" | "light" | "dark" -> <html data-theme="light|dark"> (system: no attribute)
 * ui.js exports setStyle / setTheme that write the same keys and attributes. */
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
  var theme = read("anx-theme");
  if ((theme === "light" || theme === "dark") && !root.hasAttribute("data-theme")) root.setAttribute("data-theme", theme);
})();
