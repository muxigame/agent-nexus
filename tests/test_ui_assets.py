"""The shared design system is served under /ui/ by the gateway and by the local console."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_nexus.cloud import build_cloud_app
from agent_nexus.supervisor import Supervisor
from agent_nexus.ui_assets import UI_DIR, ui_file
from agent_nexus.web import build_app

CORE = {"tokens.css": "text/css", "ui.css": "text/css", "icons.js": "text/javascript", "ui.js": "text/javascript",
        "appearance.js": "text/javascript", "style-pure.css": "text/css", "style-mica.css": "text/css",
        "style-adwaita.css": "text/css",
        "LICENSE-lucide.txt": "text/plain", "LICENSE-simple-icons.txt": "text/plain",
        "LICENSE-lobe-icons.txt": "text/plain"}


def gateway_client(monkeypatch, tmp_path):
    for key, value in {"SERVER_TOKEN": "s" * 40, "A_TOKEN": "a" * 40}.items():
        monkeypatch.setenv(key, value)
    config = {"token_env": "SERVER_TOKEN", "agents": {"pc-a": "A_TOKEN"}}
    return TestClient(build_cloud_app(config, tmp_path))


def local_client(tmp_path):
    return TestClient(build_app(Supervisor(tmp_path)), base_url="http://127.0.0.1:8399")


def test_design_system_files_exist():
    for name in CORE:
        assert (UI_DIR / name).is_file(), name
    # ui.js imports icons.js relatively, so both mounts resolve it under /ui/.
    assert 'from "./icons.js"' in (UI_DIR / "ui.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("which", ["gateway", "local"])
def test_ui_assets_are_served_with_types(which, monkeypatch, tmp_path):
    client = gateway_client(monkeypatch, tmp_path) if which == "gateway" else local_client(tmp_path)
    with client:
        for name, media_type in CORE.items():
            response = client.get(f"/ui/{name}")
            assert response.status_code == 200, name
            assert response.headers["content-type"].startswith(media_type)
            assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get("/ui/missing.css").status_code == 404
        assert client.get("/ui/..%2Fweb.py").status_code == 404
        assert client.get("/ui/ui.css/x").status_code == 404


@pytest.mark.parametrize("name", ["../web.py", "..", ".hidden.css", "sub/ui.css", "ui.py", "", "a" * 80 + ".css"])
def test_ui_file_rejects_unsafe_names(name):
    assert ui_file(name) is None


def test_ui_has_no_external_urls_at_runtime():
    for path in UI_DIR.iterdir():
        if path.suffix in (".css", ".js"):
            text = path.read_text(encoding="utf-8")
            for marker in ("@import url(http", "src=\"http", "href=\"http", "fonts.googleapis", "cdn."):
                assert marker not in text, (path.name, marker)


def test_every_page_loads_the_appearance_styles():
    """Each page on the design system boots the style before paint and loads both scoped skins after ui.css."""
    static = UI_DIR.parent
    pages = [static / name for name in ("console.html", "index.html", "pwa.html", "downloads.html")]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        boot, ui = text.index("/ui/appearance.js"), text.index("/ui/ui.css")
        assert boot < text.index("/ui/tokens.css") < ui, page.name
        for name in ("pure", "mica", "adwaita"):
            assert ui < text.index(f"/ui/style-{name}.css"), (page.name, name)
        assert 'type="module" src="/ui/appearance.js"' not in text  # must block, not defer
    # the gateway login page (console.py) and every mockup load the same three styles
    from agent_nexus import console
    login = Path(console.__file__).read_text(encoding="utf-8")
    mockups = sorted((Path(__file__).resolve().parents[1] / "docs" / "mockups").glob("*.html"))
    for text, label in [(login, "console.py")] + [(m.read_text(encoding="utf-8"), m.name) for m in mockups]:
        if "style-mica.css" in text:
            assert text.index("style-mica.css") < text.index("style-adwaita.css"), label


def test_style_sheets_are_scoped():
    """Every rule in the skins applies only under <html data-style=...>, so they never mix."""
    import re
    for name in ("pure", "mica", "adwaita"):
        css = re.sub(r"/\*.*?\*/", "", (UI_DIR / f"style-{name}.css").read_text(encoding="utf-8"), flags=re.DOTALL)
        for prelude in re.findall(r"([^{}]+)\{", css):
            prelude = prelude.strip()
            if prelude.startswith("@"):
                continue
            for selector in prelude.split(","):
                assert f'[data-style="{name}"]' in selector, (name, selector)


def test_adwaita_style_is_registered():
    """The Ubuntu (Adwaita) style is offered in the 外观 picker next to pure and mica (docs/ui-spec.md §1.7)."""
    ui = (UI_DIR / "ui.js").read_text(encoding="utf-8")
    assert '["adwaita", "Ubuntu（Adwaita）"]' in ui
    assert re.search(r'STYLES = \[\["auto", "自动"\], \["pure", [^]]+\], \["mica", [^]]+\], \["adwaita", ', ui)
    css = (UI_DIR / "style-adwaita.css").read_text(encoding="utf-8")
    for needle in ("#E95420", '"Ubuntu Sans", "Ubuntu", "Cantarell"', "#fafafa", "#242424", "#ebebeb", "#303030",
                   'prefers-color-scheme: dark', ':root:where([data-style="adwaita"])[data-theme="dark"]',
                   ':not([data-theme="light"])'):
        assert needle in css, needle
    # like the other skins, the chat itself never gets a card surface back (tests/test_chat_page_ui.cjs)
    assert not re.search(r"\.chat[\s.{,]", re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))


def test_appearance_groups_wrap_on_phones():
    """Four styles do not fit one row at 375px: the 外观 groups wrap instead of hiding 'Ubuntu（Adwaita）' behind a sideways scroll."""
    ui = (UI_DIR / "ui.js").read_text(encoding="utf-8")
    assert 'class: "segmented appearance-seg"' in ui
    assert "panel.style.maxWidth" in ui
    css = (UI_DIR / "ui.css").read_text(encoding="utf-8")
    assert re.search(r"\.segmented\.appearance-seg \{[^}]*flex-wrap: wrap;[^}]*overflow: visible;", css)
    static = UI_DIR.parent
    for hint_file in (static / "local" / "settings.js", static / "console" / "pages.js"):
        text = hint_file.read_text(encoding="utf-8")
        assert "Ubuntu / Linux 上用 Ubuntu（Adwaita）" in text, hint_file


APPEARANCE_PROBE = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const [dir, casesJson] = process.argv.slice(2);
const boot = fs.readFileSync(path.join(dir, "appearance.js"), "utf8");
const cases = JSON.parse(casesJson);
(async () => {
  const ui = await import(pathToFileURL(path.join(dir, "ui.js")).href);
  const out = [];
  for (const c of cases) {
    const attrs = {};
    const store = c.stored ? { "anx-style": c.stored } : {};
    const navigator = { userAgent: c.ua, platform: c.platform || "", userAgentData: c.uaPlatform ? { platform: c.uaPlatform } : undefined };
    const document = { documentElement: { hasAttribute: (k) => k in attrs, setAttribute: (k, v) => { attrs[k] = v; } } };
    const localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } };
    vm.runInNewContext(boot, { document, navigator, localStorage });
    Object.defineProperty(globalThis, "navigator", { value: navigator, configurable: true, writable: true });
    globalThis.localStorage = localStorage;
    out.push({ boot: attrs["data-style"], auto: ui.autoStyle(), mode: ui.styleMode() });
  }
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_style_defaults_by_platform_and_explicit_choice_wins(tmp_path):
    """auto → mica on Windows, adwaita on Linux desktops (Ubuntu, WebKitGTK), pure on macOS / Android / ChromeOS;
    a remembered style always wins. appearance.js (before paint) and ui.js (autoStyle / styleMode) agree."""
    ubuntu_webkit = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    chrome_linux = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    windows = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    mac = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15"
    android = "Mozilla/5.0 (Linux; Android 15; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36"
    cros = "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    cases = [
        ({"ua": ubuntu_webkit, "platform": "Linux x86_64"}, ("adwaita", "adwaita", "auto")),
        ({"ua": chrome_linux, "platform": "Linux x86_64", "uaPlatform": "Linux"}, ("adwaita", "adwaita", "auto")),
        ({"ua": windows, "platform": "Win32", "uaPlatform": "Windows"}, ("mica", "mica", "auto")),
        ({"ua": mac, "platform": "MacIntel"}, ("pure", "pure", "auto")),
        ({"ua": android, "platform": "Linux armv81", "uaPlatform": "Android"}, ("pure", "pure", "auto")),
        ({"ua": android, "platform": "Linux armv81"}, ("pure", "pure", "auto")),
        ({"ua": cros, "platform": "Linux x86_64"}, ("pure", "pure", "auto")),
        # the user's explicit choice always wins, on every platform
        ({"ua": ubuntu_webkit, "platform": "Linux x86_64", "stored": "mica"}, ("mica", "adwaita", "mica")),
        ({"ua": ubuntu_webkit, "platform": "Linux x86_64", "stored": "pure"}, ("pure", "adwaita", "pure")),
        ({"ua": windows, "platform": "Win32", "stored": "adwaita"}, ("adwaita", "mica", "adwaita")),
        ({"ua": ubuntu_webkit, "platform": "Linux x86_64", "stored": "bogus"}, ("adwaita", "adwaita", "auto")),
    ]
    probe = tmp_path / "probe.cjs"
    probe.write_text(APPEARANCE_PROBE, encoding="utf-8")
    result = subprocess.run(["node", str(probe), str(UI_DIR), json.dumps([case for case, _ in cases])],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    got = json.loads(result.stdout.strip().splitlines()[-1])
    for (case, (boot, auto, mode)), seen in zip(cases, got):
        assert (seen["boot"], seen["auto"], seen["mode"]) == (boot, auto, mode), (case, seen)


AGENT_CHAT = ("chat.js", "chat-page.js", "prompts.js", "agent-admin.js", "agent-wire.js", "api-admin.js", "kind-icons.js",
              "markdown.js", "slash-menu.js", "send-queue.js", "session-tree.js", "side-resize.js")


@pytest.mark.parametrize("which", ["gateway", "local"])
def test_agent_chat_modules_are_served(which, monkeypatch, tmp_path):
    """The 对话 page, the Overview card and the Agent page (docs/agent-chat.md §11, §16) load from /ui/ in both consoles."""
    client = gateway_client(monkeypatch, tmp_path) if which == "gateway" else local_client(tmp_path)
    with client:
        for name in AGENT_CHAT:
            response = client.get(f"/ui/{name}")
            assert response.status_code == 200, name
            assert response.headers["content-type"].startswith("text/javascript"), name


def test_agent_chat_imports_resolve_and_both_consoles_wire_it():
    import re
    static = UI_DIR.parent
    for name in AGENT_CHAT:
        text = (UI_DIR / name).read_text(encoding="utf-8")
        for target in re.findall(r'from "(\.\/[^"]+|/ui/[^"]+)"', text):
            assert (UI_DIR / target.rsplit("/", 1)[-1]).is_file(), (name, target)
    # §16.1: the Overviews show a 对话 card (recent sessions → #/chat); the chat itself is the 对话 page
    local_overview = (static / "local" / "overview.js").read_text(encoding="utf-8")
    console_pages = (static / "console" / "pages.js").read_text(encoding="utf-8")
    assert "chatCard(" in local_overview and "localAgentApi()" in local_overview and "mountChat(" not in local_overview
    assert "chatCard(" in console_pages and "cloudAgentApi()" in console_pages and "mountChat(" not in console_pages
    for app, local in ((static / "local" / "app.js", "true"), (static / "console" / "app.js", "false")):
        text = app.read_text(encoding="utf-8")
        assert '"/agent"' in text and "agentPage(" in text, app
        assert '"/chat"' in text and "chatPage(" in text and f"local: {local}" in text, app
    page = (UI_DIR / "chat-page.js").read_text(encoding="utf-8")
    assert "mountChat(" in page and "persistent: true" in page and "anx-chat:" in page
    wire = (UI_DIR / "agent-wire.js").read_text(encoding="utf-8")
    assert "/api/agents/local/" in wire and "/api/agents/remote/" in wire and "/agents/${enc(op)}" in wire
    assert "/api/inbox/conversation" in wire


@pytest.mark.parametrize("which", ["gateway", "local"])
def test_api_admin_tab_assets(which, monkeypatch, tmp_path):
    """Agent 设置 → API (docs/agent-chat.md §16.5): its script and stylesheet are served and both consoles link the CSS."""
    client = gateway_client(monkeypatch, tmp_path) if which == "gateway" else local_client(tmp_path)
    with client:
        response = client.get("/ui/api-admin.css")
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    static = UI_DIR.parent
    for page in ("console.html", "index.html"):
        text = (static / page).read_text(encoding="utf-8")
        assert text.index("/ui/ui.css") < text.index("/ui/api-admin.css") < text.index("/ui/style-pure.css"), page
    admin = (UI_DIR / "agent-admin.js").read_text(encoding="utf-8")
    assert 'from "./api-admin.js"' in admin and "AGENT_PAGE_TABS" in admin
    script = (UI_DIR / "api-admin.js").read_text(encoding="utf-8")
    for op in ("agent_api_providers", "agent_api_provider_save", "agent_api_provider_delete", "agent_api_key_set",
               "agent_api_test", "agent_api_models"):
        assert f'"{op}"' in script, op


PROJECT_UI = {"project-page.js": "text/javascript", "project-model.js": "text/javascript",
              "project-wire.js": "text/javascript", "project.css": "text/css"}


@pytest.mark.parametrize("which", ["gateway", "local"])
def test_project_page_assets_are_served(which, monkeypatch, tmp_path):
    """The 项目 page (docs/projects.md §12) loads from /ui/ in both consoles; both pages link its stylesheet."""
    client = gateway_client(monkeypatch, tmp_path) if which == "gateway" else local_client(tmp_path)
    with client:
        for name, media_type in PROJECT_UI.items():
            response = client.get(f"/ui/{name}")
            assert response.status_code == 200, name
            assert response.headers["content-type"].startswith(media_type), name
    static = UI_DIR.parent
    for page in ("console.html", "index.html"):
        text = (static / page).read_text(encoding="utf-8")
        assert text.index("/ui/ui.css") < text.index("/ui/project.css") < text.index("/ui/style-pure.css"), page


def test_project_page_imports_resolve_and_both_consoles_route_it():
    import re
    static = UI_DIR.parent
    for name in PROJECT_UI:
        if not name.endswith(".js"):
            continue
        text = (UI_DIR / name).read_text(encoding="utf-8")
        for target in re.findall(r'from "(\.\/[^"]+|/ui/[^"]+)"', text):
            assert (UI_DIR / target.rsplit("/", 1)[-1]).is_file(), (name, target)
    for app, local in ((static / "local" / "app.js", "true"), (static / "console" / "app.js", "false")):
        text = app.read_text(encoding="utf-8")
        assert '"/projects/:id?"' in text and "projectsPage(" in text and f"local: {local} }})" in text, app
        assert text.index('path: "/chat"') < text.index('path: "/projects"'), app
    wire = (UI_DIR / "project-wire.js").read_text(encoding="utf-8")
    assert 'projectApi(base = "/api/projects")' in wire and "/view" in wire


def test_chat_layout_v3_assets():
    """对话 page layout: no card, a light head line, the settings as chips in the composer (and the mockup drives them)."""
    from pathlib import Path
    chat = (UI_DIR / "chat.js").read_text(encoding="utf-8")
    css = (UI_DIR / "ui.css").read_text(encoding="utf-8")
    assert 'class: "chat card"' not in chat and 'class: "chat" }' in chat
    assert '"chat-chips"' in chat and '"chat-head"' in chat and '"chat-bar"' not in chat
    for rule in (".chat-head {", ".chat-chips {", ".chat-chip {"):
        assert rule in css, rule
    mockup = (Path(__file__).resolve().parents[1] / "docs" / "mockups" / "agent-chat.html").read_text(encoding="utf-8")
    for selector in (".chat-chip-agent", ".chat-chip-dir", ".chat-chip-perm", ".chat-chip-device", ".chat-more"):
        assert selector in mockup, selector
    assert ".chat-bar" not in mockup and ".chat-pick" not in mockup
    # the 目录 chip offers other devices' folders (gateway mode); the mockup shows several, one without agents/1
    fake = (Path(__file__).resolve().parents[1] / "docs" / "mockups" / "agent-fake-api.js").read_text(encoding="utf-8")
    assert "reachable: true" in fake and "async files(device, path)" in fake and 'mode: "gateway"' in fake
    assert "?ctx=1" in mockup and "?gw=off" in mockup
    assert "contextTargets(" in chat and "function dirMenu(" in chat and "其他设备 · 经网关" in chat


def test_chat_animations_stay_cheap():
    """§16.8: a long chat must not repaint the whole document every frame. The live dot pulses with a composited
    ring (transform / opacity), never an animated box-shadow; both chat animations pause while the page is hidden."""
    import re
    css = (UI_DIR / "ui.css").read_text(encoding="utf-8")
    live = re.search(r"^\.chat-live \{[^}]*\}", css, re.M).group(0)
    assert "animation" not in live and "box-shadow" not in live
    ring = re.search(r"^\.chat-live::after \{[^}]*\}", css, re.M).group(0)
    assert "chat-live-ring" in ring
    frames = re.search(r"@keyframes chat-live-ring \{.*?\} \}", css).group(0)
    assert "box-shadow" not in frames and "transform" in frames
    assert ".chat.chat-bg .chat-live::after, .chat.chat-bg .chat-dots i { animation-play-state: paused; }" in css
    chat = (UI_DIR / "chat.js").read_text(encoding="utf-8")
    assert 'root.classList.toggle("chat-bg", isHidden())' in chat
    # the stream is windowed and a history opens lazily (only the newest blocks are built)
    assert "DOM_KEEP = 240" in chat and "OLDER_KEEP = 4000" in chat
    assert "beginBulk();" in chat and "endBulk();" in chat

