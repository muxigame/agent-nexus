"use strict";
// 重新生成 Agent Nexus 应用图标（「精修枢纽」）的全部位图。源文件就在本目录：
//   icon.svg        >= 48 px 用（带 8/256 留白、中心空心环）
//   icon-small.svg  16-32 px 用（同一造型：满版底板、空心环保留，线和节点加粗，小尺寸不糊）
// 用法（仓库根目录）：node desktop/src-tauri/icons/source/render.cjs
// 需要 Playwright 的 chromium（require('playwright')）。每个尺寸都按目标像素直接栅格化
// （deviceScaleFactor 1、透明背景），不做缩放，所以没有二次插值的模糊。
// 产物（都提交进 git）：
//   desktop/src-tauri/icons/32x32.png 128x128.png 256x256.png icon.png(512) icon.ico icon.iconset/
//     - tauri.conf.json bundle.icon 引用；Windows 窗口/托盘底图取 icon.ico 的第一条（32），Linux/macOS 取第一张 png；
//     - build_android.py 把 128x128.png 拷成 ic_launcher.png；build_desktop.py 用 icon.iconset/ 经 iconutil 生成 macOS icns。
//   agent_nexus/static/icon.png(128)   托盘（tray.py 再叠状态点）、/favicon.png、收件箱 PWA、Ubuntu .deb 图标
//   agent_nexus/static/console/favicon.svg   控制台/下载页的标签页图标（小尺寸版，原样矢量）
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");

const HERE = __dirname;
const ROOT = path.resolve(HERE, "../../../..");
const ICONS = path.resolve(HERE, "..");
const BIG = fs.readFileSync(path.join(HERE, "icon.svg"), "utf8");
const SMALL = fs.readFileSync(path.join(HERE, "icon-small.svg"), "utf8");
const svgFor = (size) => (size <= 32 ? SMALL : BIG);
// .ico 里的各尺寸：资源管理器、开始菜单按尺寸挑一张。32 必须排第一：tauri-codegen 只把
// 第一条（entries()[0]）解码成 Windows 的 default_window_icon()，tao 拿这一张同时当
// ICON_SMALL/ICON_BIG（标题栏、任务栏、Alt-Tab），Tauri 托盘底图和 bootstrap.rs 的
// status_icon 状态点也画在它上面；16 放第一会被放大糊掉、状态点只剩 2 px。
const ICO_SIZES = [32, 16, 24, 48, 64, 128, 256];
// macOS iconset（iconutil 的固定文件名 → 像素）；build_desktop.py 直接 iconutil 打成 icns，
// 不再用 sips 从一张 512 缩放，所以 16/32 档也是小尺寸版，512@2x 是真 1024。
const ICONSET = {
  "icon_16x16.png": 16, "icon_16x16@2x.png": 32, "icon_32x32.png": 32, "icon_32x32@2x.png": 64,
  "icon_128x128.png": 128, "icon_128x128@2x.png": 256, "icon_256x256.png": 256,
  "icon_256x256@2x.png": 512, "icon_512x512.png": 512, "icon_512x512@2x.png": 1024,
};

/** 在 size×size 的透明页面里画 svg，返回 PNG 字节。 */
async function rasterize(page, svg, size) {
  const uri = "data:image/svg+xml;base64," + Buffer.from(svg).toString("base64");
  await page.setViewportSize({ width: size, height: size });
  await page.setContent(`<html><body style="margin:0;background:transparent">` +
    `<img src="${uri}" width="${size}" height="${size}" style="display:block"></body></html>`);
  await page.waitForFunction(() => document.images[0].complete);
  return page.screenshot({ omitBackground: true, clip: { x: 0, y: 0, width: size, height: size } });
}

/** PNG 条目的 .ico（Vista 起支持；256 必须是 PNG，其余也用 PNG 保住 alpha）。 */
function ico(entries) {
  const header = Buffer.alloc(6 + 16 * entries.length);
  header.writeUInt16LE(0, 0); header.writeUInt16LE(1, 2); header.writeUInt16LE(entries.length, 4);
  let offset = header.length;
  entries.forEach(({ size, png }, i) => {
    const at = 6 + 16 * i;
    header.writeUInt8(size >= 256 ? 0 : size, at);       // 0 表示 256
    header.writeUInt8(size >= 256 ? 0 : size, at + 1);
    header.writeUInt8(0, at + 2); header.writeUInt8(0, at + 3);
    header.writeUInt16LE(1, at + 4); header.writeUInt16LE(32, at + 6);
    header.writeUInt32LE(png.length, at + 8); header.writeUInt32LE(offset, at + 12);
    offset += png.length;
  });
  return Buffer.concat([header, ...entries.map((e) => e.png)]);
}

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ deviceScaleFactor: 1 });
  const png = {};
  for (const size of new Set([...ICO_SIZES, ...Object.values(ICONSET)])) png[size] = await rasterize(page, svgFor(size), size);
  await browser.close();
  const out = {
    [path.join(ICONS, "32x32.png")]: png[32],
    [path.join(ICONS, "128x128.png")]: png[128],
    [path.join(ICONS, "256x256.png")]: png[256],
    [path.join(ICONS, "icon.png")]: png[512],
    [path.join(ICONS, "icon.ico")]: ico(ICO_SIZES.map((size) => ({ size, png: png[size] }))),
    [path.join(ROOT, "agent_nexus/static/icon.png")]: png[128],
    // 标签页图标直接用小尺寸版矢量：去掉注释和缩进，一行。
    [path.join(ROOT, "agent_nexus/static/console/favicon.svg")]:
      SMALL.replace(/<!--[\s\S]*?-->/g, "").replace(/>\s+</g, "><").trim() + "\n",
  };
  fs.mkdirSync(path.join(ICONS, "icon.iconset"), { recursive: true });
  for (const [name, size] of Object.entries(ICONSET)) out[path.join(ICONS, "icon.iconset", name)] = png[size];
  for (const [file, data] of Object.entries(out)) {
    fs.writeFileSync(file, data);
    console.log(path.relative(ROOT, file), data.length, "bytes");
  }
})().catch((error) => { console.error(error); process.exit(1); });
