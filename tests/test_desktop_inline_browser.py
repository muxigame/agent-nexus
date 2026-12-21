"""Optional Edge/WebCodecs replay using the project's existing Playwright test pattern.

Set ANX_RUN_INLINE_BROWSER_REPLAY=1; needs Playwright, installed Edge and FFmpeg
with x264. The test neither starts a server nor opens an Agent Nexus session.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("ANX_RUN_INLINE_BROWSER_REPLAY") != "1", reason="opt-in isolated browser replay",
)
ROOT = Path(__file__).resolve().parents[1]
STATIC = (ROOT / "agent_nexus" / "static").resolve()
FIXTURE = Path(__file__).with_name("fixtures") / "desktop_inline_browser.js"
ORIGIN = "https://anx-fixture.invalid"


@pytest.fixture
def browser_fixture():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright
    unexpected = []
    errors = []

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.method == "GET" and request.url.startswith(ORIGIN + "/"):
            if path == "/":
                return route.fulfill(content_type="text/html; charset=utf-8", body=(
                    "<!doctype html><meta charset=utf-8>"
                    "<meta http-equiv=Content-Security-Policy "
                    "content=\"default-src 'none'; script-src 'self'; connect-src 'none'\">"
                    "<title>Offline inline H.264 fixture</title><body></body>"
                ))
            if path == "/fixture.js":
                return route.fulfill(content_type="text/javascript", body=FIXTURE.read_bytes())
            if path == "/favicon.ico":
                return route.fulfill(status=204)
            candidate = (STATIC / path.lstrip("/")).resolve()
            if STATIC in candidate.parents and candidate.is_file() and candidate.suffix == ".js":
                return route.fulfill(content_type="text/javascript", body=candidate.read_bytes())
        unexpected.append(path)
        return route.abort()

    with sync_playwright() as p:
        # Fresh headless profile, normal Chromium sandbox, no user's real tabs.
        browser = p.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True)
        try:
            context = browser.new_context(service_workers="block")
            context.route("**/*", serve)
            def reject_websocket(websocket):
                unexpected.append("unexpected websocket")
                websocket.close()
            context.route_web_socket("**/*", reject_websocket)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(ORIGIN + "/")
            assert page.evaluate("isSecureContext")
            yield page
        finally:
            browser.close()
    assert not unexpected
    assert not errors


def test_browser_render_queue_holds_and_watchdog(browser_fixture):
    result = browser_fixture.evaluate("""async () => {
      const m = await import("/fixture.js");
      return { baseline: await m.periodic(false), candidate: await m.periodic(true), broken: await m.broken() };
    }""")
    baseline, candidate, broken = (result[key] for key in ("baseline", "candidate", "broken"))
    assert baseline["maxGap"] == 2140 and baseline["painted"] == 594
    assert [item["ms"] for item in baseline["faults"]] == [7100, 12100]
    assert baseline["software"] == 1
    assert candidate["maxGap"] <= 40 and candidate["painted"] == 806 and candidate["peak"] == 2
    assert candidate["holds"] == [5000, 10000, 15000] and not candidate["faults"]
    assert not broken["before"] and broken["faults"] == [{"ms": 2001, "kind": "stall"}]
    assert broken["keyRequests"] == 1 and broken["peak"] == 2
    print("Browser/virtual clock:", result)


def segment(ffmpeg, width, height, colors):
    """Generate legal Annex-B AUs strictly from changing solid RGB test colors."""
    raw = b"".join(bytes(color) * width * height for color in colors)
    proc = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-framerate", "50",
        "-pixel_format", "rgb24", "-video_size", f"{width}x{height}", "-i", "pipe:0", "-threads", "1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-preset", "ultrafast",
        "-tune", "zerolatency", "-x264-params", "aud=1:keyint=25:min-keyint=25:scenecut=0",
        "-f", "h264", "pipe:1",
    ], check=True, input=raw, capture_output=True, timeout=30)
    start = [(match.start(), match.end()) for match in re.finditer(rb"\x00\x00(?:\x00)?\x01", proc.stdout)]
    delimiters = [i for i, end in start if proc.stdout[end] & 31 == 9] + [len(proc.stdout)]
    sps = next(end for _, end in start if proc.stdout[end] & 31 == 7)
    assert delimiters[0] == 0 and len(delimiters) == len(colors) + 1
    return {"width": width, "height": height, "codec": "avc1." + proc.stdout[sps + 1:sps + 4].hex(),
            "packets": [list(proc.stdout[a:b]) for a, b in zip(delimiters, delimiters[1:])]}


def test_browser_native_webcodecs_changes_pixels_and_resets_size(browser_fixture):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg not available")
    colors = [(65 + (i * 13) % 140, 93, 146) for i in range(59)]
    first, second = list(reversed(colors)) + [(0, 0, 0)], colors + [(255, 255, 255)]
    # A final white patch is invariant across the browser's legal YUV/transfer
    # conversions; the changing colored frames still prove real motion.
    segments = [segment(ffmpeg, 64, 48, first), segment(ffmpeg, 192, 112, second)]
    result = browser_fixture.evaluate("""async (segments) => (await import("/fixture.js")).native(segments)""", segments)
    if not result["supported"]:
        pytest.skip(result["reason"])
    assert result["sent"] == result["decoded"] == 120
    assert not result["faults"] and result["keyRequests"] == 0
    assert all(n >= 55 for n in result["segmentPaints"]) and result["distinctColors"] >= 40
    assert (result["first"]["width"], result["first"]["height"]) == (64, 48)
    assert (result["last"]["width"], result["last"]["height"]) == (192, 112)
    assert all(abs(a - b) <= 6 for a, b in zip(result["finalPixel"], second[-1]))
    print("Browser/native WebCodecs and canvas (synthetic 50 fps; local wall time):", result)
