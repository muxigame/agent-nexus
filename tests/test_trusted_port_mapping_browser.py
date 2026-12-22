"""Real browser verifies private mapping buttons with fake-only API receipts."""
import os
from pathlib import Path

import pytest

STATIC = (Path(__file__).resolve().parents[1] / "agent_nexus/static").resolve()
ORIGIN = "https://anx-port-fixture.invalid"


def test_trusted_port_mapping_only_uses_explicit_capability():
    playwright = pytest.importorskip("playwright.sync_api")
    writes = []
    errors = []
    reject_auto = True
    data = {"grants": [{"id": "in-1", "peer": "new", "port": 4001, "remaining_s": 119}], "mappings": []}

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("ANX_PW_CHROMIUM"), chromium_sandbox=True)
        try:
            ctx = browser.new_context(viewport={"width": 700, "height": 720}, service_workers="block")

            def route(req):
                path = req.request.url.removeprefix(ORIGIN)
                method = req.request.method
                if method == "GET" and path == "/":
                    return req.fulfill(content_type="text/html; charset=utf-8",
                       body="<!doctype html><meta charset=utf-8><link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css><body>")
                if method == "GET" and path == "/favicon.ico":
                    return req.fulfill(status=204)
                if path.startswith("/api/port-mapping"):
                    assert req.request.headers.get("x-anx-gateway") == "fake-current-gateway"
                    if method == "GET":
                        return req.fulfill(json=data)
                    payload = req.request.post_data_json if method == "POST" else None
                    writes.append((method, path, payload))
                    if method == "POST":
                        if reject_auto and payload.get("auto_grant"):
                            return req.fulfill(status=409, json={"error": "denied", "code": "port_auto_unavailable"})
                        item = {"id": "out-1", "peer": payload["peer"], "port": payload["port"], "local_port": 4199, "remaining_s": 119}
                        data["mappings"].append(item)
                        return req.fulfill(status=201, json=item)
                    if method == "DELETE":
                        kind, identity = path.split("/")[-2:]
                        data[kind] = [item for item in data[kind] if item["id"] != identity]
                        return req.fulfill(json=data)
                item = (STATIC / path.lstrip("/")).resolve()
                if method == "GET" and req.request.url.startswith(ORIGIN + "/") and STATIC in item.parents and item.suffix in (".js", ".css") and item.is_file():
                    return req.fulfill(path=item)
                errors.append(req.request.url)
                return req.abort()

            ctx.route("**/*", route)
            page = ctx.new_page()
            page.goto(ORIGIN + "/")
            page.evaluate("""async () => {
              const {portMappingDialog}=await import("/local/port-mapping.js");
              const one=(device_id,extra)=>({device_id,display_name:device_id,online:true,port_mapping:true,...extra});
              const devices=[one("me",{self:true}),one("new",{port_mapping_auto:true}),one("old",{}),
                one("offline",{port_mapping_auto:true,online:false}),
                one("locked",{port_mapping_auto:true,locked:true}),
                one("revoked",{port_mapping_auto:true,revoked:true})];
              window.openPort=(id)=>portMappingDialog(devices.find(d=>d.device_id===id),devices,"fake-current-gateway",()=>true);
              window.openPort("me");
            }""")
            target = page.get_by_role("combobox", name="目标设备")
            assert target.locator("option").all_text_contents() == ["选择一台设备", "new"]
            target.select_option("new")
            port = page.get_by_role("spinbutton", name="目标服务端口（TCP）")
            port.fill("65536")
            page.get_by_role("button", name="开启映射").click()
            assert not writes
            port.fill("4001")
            page.get_by_role("button", name="开启映射").click()
            page.get_by_text("一键映射当前不可用。", exact=False).wait_for()
            assert len(writes) == 1
            assert writes[0][2] == {"peer": "new", "port": 4001, "local_port": 0, "auto_grant": True}
            assert not page.get_by_text("已开启：", exact=False).count()
            reject_auto = False
            page.get_by_role("button", name="开启映射").click()
            page.get_by_text("已开启：请连接 127.0.0.1:4199。").wait_for()
            page.get_by_role("button", name="停止映射").click()
            page.get_by_text("已停止映射").wait_for()
            page.get_by_role("button", name="撤销授权").click()
            page.get_by_text("已撤销授权").wait_for()
            assert writes[2:4] == [
                ("DELETE", "/api/port-mapping/mappings/out-1", None),
                ("DELETE", "/api/port-mapping/grants/in-1", None),
            ]
            page.get_by_role("button", name="完成").click()
            page.evaluate('window.openPort("old")')
            page.get_by_text("请先让对方", exact=False).wait_for()
            page.get_by_role("spinbutton", name="目标服务端口（TCP）").fill("4010")
            page.get_by_role("button", name="开启映射").click()
            page.get_by_text("已开启：请连接 127.0.0.1:4199。").wait_for()
            assert writes[-1] == ("POST", "/api/port-mapping/mappings", {"peer": "old", "port": 4010, "local_port": 0})
        finally:
            browser.close()
    assert not errors
