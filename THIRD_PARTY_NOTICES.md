# Third-party notices

agent-nexus is licensed under the Apache License 2.0 (see `LICENSE`). This file
lists third-party material that is included in, derived from, or optionally
downloaded by this repository. Python and Rust dependencies installed from
their package registries keep their own licenses; the lock files
(`uv.lock`, `builtins/*/uv.lock`, `desktop/src-tauri/Cargo.lock`) list them
exactly.

## Optional vision models: OmniParser and ultralytics (AGPL-3.0, not distributed)

The `vision` tool of the device plugin can load OmniParser v2 (an icon detector
derived from YOLOv8 plus a Florence-2 caption model).

- OmniParser repository code: MIT. The icon-detection weights are a YOLOv8
  derivative; `ultralytics` is licensed under **AGPL-3.0**.
- These packages are only in the optional `vision` extra of
  `builtins/device/pyproject.toml`. Neither the Python packages nor the
  model weights are committed to this repository or bundled into any release
  artifact (installer, runtime ZIP, wheel or Debian package). They are
  downloaded on the user's machine only when the user installs the extra and
  loads the model.
- Users who enable the extra are responsible for complying with the AGPL-3.0
  and the model licenses for their use.

## Business plugins (not part of this repository)

The WeCom, payment, jubian-go, ONES, Unity and Chrome DevTools plugins live in
separate private repositories with their own licenses and notices (for
example, the upstream licenses of wecom-reader, unity-mcp and
chrome-devtools-mcp). A local build bundles them only when such a checkout is
present under `builtins/`; public builds never include them.

## ripgrep (MIT or Unlicense)

Windows runtime packages ship `tools/rg.exe`, an unmodified ripgrep release
binary by Andrew Gallant (https://github.com/BurntSushi/ripgrep), used by the
device plugin's `file_grep`. ripgrep is dual-licensed under the MIT license and
the Unlicense; Agent Nexus uses it under the MIT license.

## Lucide icons (vendored subset)

`agent_nexus/static/ui/icons.js` contains the SVG markup of a small subset of the Lucide icon set,
extracted from `lucide-react` v1.47.0, so the web consoles need no CDN at runtime.

- Project: https://lucide.dev
- License: ISC; the icons derived from Feather are MIT (copy: `agent_nexus/static/ui/LICENSE-lucide.txt`)

## Simple Icons (brand marks)

`agent_nexus/static/ui/kind-icons.js` contains the SVG paths of four brand icons from Simple Icons
v16.37.0 (npm `simple-icons`): `claude` (Claude Code), `deepseek` (DeepSeek Harness), `googlegemini`
(Gemini CLI) and `anthropic` (API models of Anthropic). They only name the CLI or provider a chat
session belongs to; the marks remain trademarks of their owners. The generic CLI mark is an original
glyph built from the Lucide icons above.

- Project: https://simpleicons.org
- License: CC0-1.0 (copy: `agent_nexus/static/ui/LICENSE-simple-icons.txt`)

## LobeHub icons (Codex and OpenAI marks)

`agent_nexus/static/ui/kind-icons.js` contains two unaltered SVG paths from `@lobehub/icons-static-svg`
v1.107.0 (npm): `codex` (the Codex CLI) and `openai` (API models of OpenAI). Codex/OpenAI marks are
trademarks of OpenAI, used unaltered and only to name the CLI or provider (nominative use).

- Project: https://github.com/lobehub/lobe-icons
- License: MIT, Copyright (c) 2023 LobeHub (copy: `agent_nexus/static/ui/LICENSE-lobe-icons.txt`)

## OpenAI Codex: the `/init` prompt (Apache-2.0)

`agent_nexus/agents/assets/codex_init.md` is a verbatim copy of
`codex-rs/tui/assets/prompt_for_init_command.md` from the Codex CLI (identical at commit
`6adca62116a3cf3ecb36bc1c815df5b848b6e0f6`). Agent Nexus sends it as the message of the `/init` command in a
Codex chat, as the Codex terminal UI does (docs/agent-chat.md §20). It is not modified.

- Project: https://github.com/openai/codex
- File: https://github.com/openai/codex/blob/6adca62116a3cf3ecb36bc1c815df5b848b6e0f6/codex-rs/tui/assets/prompt_for_init_command.md
- License: Apache-2.0 (the same text as this repository's `LICENSE`)
- Notice (from the project's `NOTICE` file): "OpenAI Codex, Copyright 2025 OpenAI"

## xterm.js (vendored)

`agent_nexus/static/ui/xterm.js`, `xterm.css` and `addon-fit.js` are the unmodified browser builds of
`@xterm/xterm` 5.5.0 and `@xterm/addon-fit` 0.10.0 (source-map comments removed), used by the remote
terminal of the gateway console and the client without a CDN.

- Project: https://xtermjs.org
- License: MIT (copy: `agent_nexus/static/ui/LICENSE-xterm.txt`)

## noVNC (vendored)

`agent_nexus/static/vendor/novnc/` holds the unmodified `core/` and `vendor/` folders of `@novnc/novnc`
1.7.0, the remote desktop viewer of the client. noVNC is MPL-2.0 (its bundled pako is MIT); the license
texts are `agent_nexus/static/vendor/novnc/LICENSE.txt` and `vendor/pako/LICENSE`.

- Project: https://novnc.com

## MsQuic (bundled with the P2P tools)

The client packages carry `msquic.dll` (Windows, NuGet Microsoft.Native.Quic.MsQuic.Schannel) or
`libmsquic.so.2` (Ubuntu, Microsoft's libmsquic package) next to `muxi-p2p-agent`, so QUIC hole
punching works where the system has none. MIT, copy: `tools/LICENSE-msquic.txt`.

- Project: https://github.com/microsoft/msquic

## muxi-p2p (submodule)

`third_party/muxi-p2p` (agent and signaling) is Apache-2.0: https://github.com/muxigame/muxi-p2p

## PyAV and FFmpeg (dependency)

The remote desktop encodes H.264, and the desktop device plugin decodes audio previews, with PyAV (`av`, BSD-3-Clause), whose binary wheels bundle FFmpeg
(LGPL-2.1+, built with libx264, GPL-2.0+). The hardware encoders (NVENC, Quick Sync, AMF, Media
Foundation, VAAPI) are used first; FFmpeg's sources are available from https://ffmpeg.org and PyAV's
wheel build from https://github.com/PyAV-Org/pyav-ffmpeg.

## mss, python-xlib (dependencies)

Screen capture for the remote desktop uses `mss` (MIT); X11 input on Linux uses `python-xlib` (LGPL-2.1+,
used as an unmodified library).

## pywinpty (Windows dependency)

The remote terminal uses `pywinpty` (MIT) for Windows ConPTY sessions.

- Project: https://github.com/andfoy/pywinpty

## zstandard (dependency)

The agent chat reads DeepSeek Harness session transcripts (`.jsonl.zstd`) with `zstandard` (BSD-3-Clause),
which bundles the zstd library (BSD-3-Clause).

- Project: https://github.com/indygreg/python-zstandard

## IP location data (gateway, downloaded or derived)

The gateway places devices on the 设备 / 拓扑 globe offline (`agent_nexus/geoip.py`):

- ip2region (https://github.com/lionsoul2014/ip2region), Apache-2.0 OR MIT: downloaded by the
  gateway from a pinned commit, not distributed here.
- DB-IP City Lite (https://db-ip.com), CC BY 4.0: downloaded monthly by the gateway, not
  distributed here. "IP Geolocation by DB-IP" is credited under the globe.
- GeoNames (https://www.geonames.org), CC BY 4.0: `agent_nexus/geo_cn_cities.json` holds the
  coordinates of the seat of every Chinese city ip2region names, taken from GeoNames
  `cities1000` by `scripts/build_cn_cities.py`, and credited under the globe.

## QR Code generator (port)

`agent_nexus/static/ui/qr.js` is a compact JavaScript port of the encoding algorithm of Project Nayuki's
"QR Code generator library" (used to show invite links as QR codes without a CDN). It was checked
module-for-module against the npm package `qrcode` 1.5.4 (MIT); `tests/fixtures/qr_golden.json` holds
matrices generated with that package.

- Project: https://www.nayuki.io/page/qr-code-generator-library
- License: MIT

  Copyright (c) Project Nayuki. (MIT License)

  Permission is hereby granted, free of charge, to any person obtaining a copy of
  this software and associated documentation files (the "Software"), to deal in
  the Software without restriction, including without limitation the rights to
  use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
  the Software, and to permit persons to whom the Software is furnished to do so,
  subject to the following conditions:
  - The above copyright notice and this permission notice shall be included in
    all copies or substantial portions of the Software.
  - The Software is provided "as is", without warranty of any kind, express or
    implied, including but not limited to the warranties of merchantability,
    fitness for a particular purpose and noninfringement. In no event shall the
    authors or copyright holders be liable for any claim, damages or other
    liability, whether in an action of contract, tort or otherwise, arising from,
    out of or in connection with the Software or the use or other dealings in the
    Software.
