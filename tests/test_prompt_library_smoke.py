"""Agent prompt editor entry point in Edge: explicit publication, scope isolation."""
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


def test_publish_shared_template_in_selected_network_and_never_mix_the_private_library(console):
    page, data = console
    one, two = "a" * 64, "b" * 64
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/prompt-libraries"] = {"gateway": False, "gateway_connected": False, "networks": [
        {"id": one, "name": "网络甲", "owner": True}, {"id": two, "name": "网络乙", "owner": False}]}
    data[f"/api/agents/prompt-libraries/{one}/read"] = {
        "scope": one, "revision": 1, "digest": "c" * 64, "writable": True,
        "fragments": [{"id": "a", "title": "网络甲片段", "text": "fixture a"}],
        "presets": [{"id": "default", "name": "默认", "order": ["a"], "enabled": {}}]}
    data[f"/api/agents/prompt-libraries/{two}/read"] = {
        "scope": two, "revision": 8, "digest": "d" * 64, "writable": False, "stale": True,
        "fragments": [{"id": "b", "title": "网络乙片段", "text": "fixture b"}],
        "presets": [{"id": "other", "name": "乙预设", "order": ["b"], "enabled": {}}]}
    data[f"/api/agents/prompt-libraries/{one}/preview"] = {"text": "fixture preview", "segments": [], "unknown_vars": []}
    publications, private_reads = [], []

    def private(route):
        private_reads.append(route.request.url)
        route.fulfill(json={"presets": [], "fragments": []})

    def publish(route):
        body = route.request.post_data_json
        publications.append(body)
        route.fulfill(json={**data[f"/api/agents/prompt-libraries/{one}/read"], **body["doc"], "revision": 2, "digest": "e" * 64})

    page.route("**/api/agents/local/agent_prompts", private)
    page.route(f"**/api/agents/prompt-libraries/{one}/save", publish)
    page.goto(ORIGIN + f"/#/agent?tab=prompts&scope={one}")
    expect(page.get_by_label("提示词库范围")).to_have_value(one)
    page.get_by_role("button", name="新建预设").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("预设名称").fill("助手提示词")
    dialog.get_by_role("button", name="创建", exact=True).click()
    button = page.get_by_role("button", name="发布模板")
    expect(button).to_be_visible()
    assert not publications and not private_reads
    button.click()
    expect(page.get_by_text("网络甲 · 独立网络 · 第 2 版 · 已发布", exact=True)).to_be_visible()
    payload, = publications
    assert payload["revision"] == 1 and payload["digest"] == "c" * 64
    assert [entry["id"] for entry in payload["doc"]["fragments"]] == ["a"]
    assert any(entry["name"] == "助手提示词" for entry in payload["doc"]["presets"])
    page.get_by_label("提示词库范围").select_option(two)
    expect(page.get_by_text("乙预设", exact=True)).to_be_visible()
    expect(page.get_by_text("网络乙片段", exact=True)).to_be_visible()
    expect(page.get_by_text("网络甲片段", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="发布模板")).to_have_count(0)
    assert not private_reads


def test_local_runner_can_use_a_joined_network_preset_without_opening_gateway(console):
    page, data = console
    network = "a" * 64
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/prompt-libraries"] = {"gateway_connected": False, "networks": [
        {"id": network, "name": "独立共享", "owner": True}]}
    data[f"/api/agents/prompt-libraries/{network}/read"] = {"scope": network, "revision": 4, "digest": "d" * 64,
        "presets": [{"id": "default", "name": "默认"}, {"id": "artist", "name": "建模师提示词"}]}
    data["/api/agents/local/agent_info"] = {"agents": [{"kind": "claude", "login": "ok", "installed": True,
        "permissions": ["ask", "edits"], "supports": {"resume": True}}]}
    sent = []

    def open_run(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"rid": "fixture", "permission": "ask", "state": "idle"})

    page.route("**/api/agents/local/agent_run_open", open_run)
    page.goto(ORIGIN + "/#/chat?new=1")
    page.get_by_role("button", name="对话配置：", exact=False).click()
    popover = page.get_by_role("dialog", name="对话配置")
    popover.get_by_label("本机提示词库范围").select_option(network)
    popover.get_by_label("提示词预设", exact=False).select_option("artist")
    page.keyboard.press("Escape")
    page.locator(".chat-input").fill("synthetic local turn")
    with page.expect_response("**/api/agents/local/agent_run_open"):
        page.get_by_role("button", name="发送", exact=True).click()
    assert sent[0]["prompt_ref"] == {"scope": network, "revision": 4, "digest": "d" * 64, "preset": "artist"}
