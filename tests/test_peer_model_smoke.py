"""Run the fused model/device controls through the shipped Edge console."""
from __future__ import annotations

import re

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect

from test_workbench_smoke import ORIGIN, console


def test_api_model_first_and_device_first_share_the_same_route(console):
    page, data = console
    net, other = "a" * 64, "f" * 64
    first, second, outside = (f"peer.{n}.{d * 64}" for n, d in ((net, "b"), (net, "c"), (other, "b")))
    kind = "api:fixture/demo"
    entries = [
        {"id": first, "name": "早加入的 132", "online": True, "peerNetwork": net, "network_name": "工作网络"},
        {"id": second, "name": "第二提供设备", "online": True, "peerNetwork": net, "network_name": "工作网络"},
        {"id": outside, "name": "别的网络", "online": True, "peerNetwork": other, "network_name": "其他网络"},
    ]
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/peer-catalog"] = {"devices": [
        {**row, "self_id": f"peer.{row['peerNetwork']}.{('d' * 64)}", "models": [
            {"kind": kind, "model": "demo", "label": "示例模型", "provider_label": "示例提供商",
             "allowed": True, "ready": True, "published_at": index + 100}],
         "cli": True, "agents": True} for index, row in enumerate(entries)
    ]}
    data[f"/api/agents/prompt-libraries/{net}/read"] = {"scope": net, "revision": 2, "digest": "e" * 64,
        "presets": [{"id": "default", "name": "默认"}, {"id": "selected", "name": "手选预设"}]}
    requests = []

    def rpcs(route):
        _, device, op = route.request.url.rsplit("/", 2)
        if op == "agent_info":
            route.fulfill(json={"agents": [{"kind": kind, "adapter": "api", "model": "demo",
                "label": "示例模型", "group": "api", "peer_model": True, "allowed": True, "ready": True,
                "installed": True, "login": "ok", "permissions": ["ask", "readonly", "edits"]}]})
        elif op == "agent_run_open":
            requests.append((device, route.request.post_data_json))
            route.fulfill(json={"rid": "peer-demo-run", "permission": "ask"})
        elif op == "agent_run_read":
            route.fulfill(json={"state": "done", "events": []})
        else:
            route.fulfill(json={})
    page.route("**/api/agents/remote/**", rpcs)
    page.goto(ORIGIN + "/#/chat?new=1")
    opener = page.get_by_role("button", name="对话配置：", exact=False)
    expect(opener).to_be_visible()
    opener.click()
    panel = page.get_by_role("dialog", name="对话配置")
    expect(panel.get_by_label("查找方式")).to_have_value("model")
    panel.get_by_label("对话类型").select_option("api")
    panel.get_by_label("模型网络范围").select_option(net)
    panel.get_by_label("API 模型", exact=True).select_option("demo")
    assert first in panel.get_by_label("模型运行设备").input_value()
    assert "别的网络" not in panel.get_by_label("模型运行设备").inner_text()
    panel.get_by_label("查找方式").select_option("device")
    panel.get_by_label("先选设备").select_option('"' + second + '"')
    panel.get_by_label("API 模型", exact=True).select_option("demo")
    assert second in panel.get_by_label("模型运行设备").input_value()
    panel.get_by_role("button", name="使用此模型").click()
    expect(opener).to_have_attribute("title", re.compile("第二提供设备"), timeout=4000)
    opener.click()
    expect(panel.get_by_label("提示词预设", exact=False).locator('option[value="selected"]')).to_have_count(1)
    panel.get_by_label("提示词预设", exact=False).select_option("selected")
    page.keyboard.press("Escape")
    composer = page.locator(".chat-input")
    try:
        expect(composer).to_be_enabled(timeout=2500)
        composer.fill("fixture message", timeout=2500)
    except Exception:
        print(page.locator("main").inner_text())
        raise
    with page.expect_request("**/agent_run_open"):
        page.get_by_role("button", name="发送", exact=True).click()
    page.wait_for_function("() => !document.querySelector('.chat-input').value")
    assert len(requests) == 1
    device, sent = requests[0]
    assert device == second and sent["kind"] == kind
    assert sent["prompt_ref"] == {"scope": net, "revision": 2, "digest": "e" * 64, "preset": "selected"}
    assert not {"peer_preset", "preset_text", "fragments", "doc"} & sent.keys()
    assert sent["context"] == {"mode": "direct"} and sent["workdir"] == ""
    assert "model" not in sent and "preset" not in sent


def test_cli_model_search_only_lists_verified_device_catalogs(console):
    page, data = console
    net = "a" * 64
    good, hints = (f"peer.{net}.{x * 64}" for x in ("b", "c"))
    known = {good: "真实目录设备", hints: "提示目录设备"}
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/peer-catalog"] = {"devices": [{"id": d, "name": label, "online": True,
        "peerNetwork": net, "network_name": "测试网络", "cli": True, "agents": True} for d, label in known.items()]}
    calls = []

    def rpcs(route):
        _, device, op = route.request.url.rsplit("/", 2)
        calls.append((device, op))
        if op == "agent_info":
            route.fulfill(json={"agents": [{"kind": "codex", "adapter": "codex-exec", "installed": True, "login": "ok",
                "models": {"flag": True}}]})
        elif op == "agent_models":
            route.fulfill(json={"source": "cli" if device == good else "hints", "models": [{"id": "sample-model", "label": "样例模型"}]})
        else:
            route.fulfill(json={})
    page.route("**/api/agents/remote/**", rpcs)
    page.goto(ORIGIN + "/#/chat?new=1")
    page.get_by_role("button", name="对话配置：", exact=False).click()
    panel = page.get_by_role("dialog", name="对话配置")
    panel.get_by_label("CLI 搜索范围").select_option(net)
    panel.get_by_role("searchbox", name="查找 CLI 模型").fill("sample-model")
    panel.get_by_role("button", name="查找支持这个模型的设备").click()
    expect(panel.get_by_role("button", name="样例模型 · Codex · 真实目录设备")).to_be_visible()
    expect(panel).not_to_contain_text("提示目录设备")
    expect(panel.get_by_text("部分目录仅有静态提示", exact=False)).to_be_visible()
    assert (good, "agent_models") in calls and (hints, "agent_models") in calls
