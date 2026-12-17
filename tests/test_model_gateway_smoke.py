"""Actual API admin tab with synthetic gateway and local provider inventories (no live network)."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect  # noqa: E402
from test_connector_catalog_smoke import ORIGIN, catalog  # noqa: E402, F401

PATH = "/api/gateway/model-providers"


def test_model_destination_is_explicit_and_offline_never_falls_back(catalog):
    page, state = catalog
    saved = []
    gateway = {"gateway_id": "binding", "gateway_origin": "https://gateway.invalid",
               "endpoints": [{"protocol": "openai", "base_url": "https://api.openai.com/v1"}], "providers": []}

    def models(route):
        request = route.request
        assert urlsplit(request.url).path == PATH
        if request.method == "GET":
            if gateway.get("gateway_id"):
                route.fulfill(json=gateway)
            else:
                route.fulfill(status=409, json={"error": "未连接网关"})
            return
        assert request.headers["x-anx-gateway"] == "binding"
        body = request.post_data_json
        saved.append(body)
        assert body["op"] == "save"
        view = {**body["provider"], "source": "gateway_model", "revision": "rev", "key": {"set": True}}
        gateway["providers"] = [view]
        route.fulfill(json={"provider": view, "ok": True})

    page.route(ORIGIN + PATH, models)
    page.goto(ORIGIN + "/#/agent?tab=api")
    page.get_by_role("button", name="新增网关模型", exact=True).click()
    modal = page.locator(".aapi-modal")
    modal.locator(".aapi-preset").first.click()
    modal.locator('input[type="password"]').fill("fake-gateway-only")
    modal.get_by_role("button", name="添加模型", exact=True).click()
    modal.get_by_label("模型 ID", exact=True).fill("example-1")
    modal.get_by_role("button", name="添加", exact=True).click()
    expect(modal).to_have_count(0)
    expect(page.locator(".aapi-row")).to_have_count(1)
    assert saved[0]["key"] == "fake-gateway-only" and saved[0]["provider"]["models"][0]["id"] == "example-1"
    assert "fake-gateway-only" not in page.content()
    assert "fake-gateway-only" not in str(state["writes"])
    page.locator(".aapi-row").get_by_role("button", name="编辑").click()
    expect(modal.locator('input[type="password"]')).to_have_value("")
    modal.get_by_role("button", name="保存", exact=True).click()
    expect(modal).to_have_count(0)
    assert saved[-1]["revision"] == "rev" and "key" not in saved[-1]
    gateway["gateway_id"] = None
    page.reload()
    expect(page.get_by_text("未连接网关", exact=True).first).to_be_visible()
    expect(page.get_by_role("button", name="新增网关模型")).to_have_count(0)
    expect(page.get_by_role("button", name="仅添加到设备")).to_be_visible()
    assert not any("agent_api_key_set" in path or "agent_api_provider_save" in path for _, path, *_ in state["writes"])
