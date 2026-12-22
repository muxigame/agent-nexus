"""The hosted console keeps its own owner-authenticated terminal API in child windows."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "agent_nexus/static"


def test_hosted_terminal_windows():
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Microsoft Edge unavailable: {exc}")
        origin = "https://gateway.example.test"
        opened = []
        try:
            ctx = browser.new_context()
            p = ctx.new_page()

            def handle(r):
                u = urlsplit(r.request.url)
                assert u.netloc == "gateway.example.test"
                asset = (STATIC / (u.path.lstrip("/") or "console.html")).resolve()
                if STATIC in asset.parents and asset.is_file():
                    return r.fulfill(path=asset, content_type="text/javascript" if asset.suffix == ".js" else None)
                if u.path == "/api/devices":
                    return r.fulfill(json={"devices": [dict(device_id=d, display_name=d, online=True, terminal=True)
                                                       for d in ("alpha", "beta")]})
                return r.fulfill(json={})

            def terminal(ws):
                opened.append(urlsplit(ws.url).path)
                ws.send('{"type":"ready"}')

            ctx.route("**/*", handle)
            ctx.route_web_socket("**/*", terminal)
            p.goto(origin + "/#/devices")
            for id in ("alpha", "beta"):
                with p.expect_popup() as launch:
                    p.locator(f'tr[data-device="{id}"] a[title*="终端"]').click()
                expect(launch.value.locator(".term-status")).to_contain_text("已连接")
            p.locator('tr[data-device="alpha"] a[title*="终端"]').click()
            p.locator('.sidebar a[href="#/topology"]').click()
            assert len(ctx.pages) == 3 and sorted(opened) == [f"/api/devices/{id}/terminal/ws" for id in ("alpha","beta")]
            ctx.pages[1].locator('[data-action=exit]').click()
            expect(ctx.pages[-1].locator(".term-status")).to_contain_text("已连接")
        finally:
            browser.close()
