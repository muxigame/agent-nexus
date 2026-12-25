"""Agent prompt editor entry point in Edge: explicit publication, scope isolation."""
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


def test_publish_gateway_template_and_never_mix_the_private_library(console):
    page, data = console
    prefix = "/api/agents/prompt-library-active/"
    state = {"mode": "gateway", "binding": "gateway:A"}
    books = {
        "gateway": {
            "revision": 1, "digest": "c" * 64, "authority": "gateway-fixture", "writable": True,
            "fragments": [{"id": "g", "title": "网关片段", "text": "fixture gateway"}],
            "presets": [{"id": "default", "name": "默认", "order": ["g"], "enabled": {}}],
        },
        "local": {
            "writable": True,
            "fragments": [{"id": "l", "title": "本机片段", "text": "fixture private"}],
            "presets": [{"id": "default", "name": "默认", "order": ["l"], "enabled": {}}],
        },
    }
    reads, writes, bypass = [], [], []

    def active(route):
        action = route.request.url.split(prefix)[-1]
        mode = state["mode"]
        assert route.request.headers.get("x-anx") == "1"
        binding = route.request.headers.get("x-anx-prompt-binding")
        if mode == "unknown":
            return route.fulfill(status=409, json={"error": "无法确认当前网络模式", "code": "prompt_scope"})
        if mode == "disconnected":
            return route.fulfill(status=409, json={"error": "网关未连接，没有改用本机",
                                                   "code": "prompt_library_unavailable"})
        if action == "scope":
            assert route.request.method == "GET" and binding is None
            return route.fulfill(json={"scope": mode, "binding": state["binding"]})
        if binding != state["binding"]:
            return route.fulfill(status=409, json={"error": "网络模式已改变", "code": "prompt_scope"})
        book = books[mode]
        if action == "read":
            assert route.request.method == "GET"
            reads.append(mode)
            return route.fulfill(json=book)
        if action == "save":
            assert route.request.method == "POST"
            body = route.request.post_data_json
            writes.append((mode, body))
            if mode == "gateway":
                book.update(body["doc"], revision=2, digest="e" * 64)
            else:
                book.update(body)
            return route.fulfill(json=book)
        assert action == "preview"
        return route.fulfill(json={"text": "fixture preview", "segments": [], "unknown_vars": []})

    def legacy(route):
        bypass.append(route.request.url)
        return route.fulfill(status=404, json={})

    page.route("**" + prefix + "*", active)
    page.route("**/api/agents/local/agent_prompts", legacy)
    page.route("**/api/agents/prompt-libraries/*/read", legacy)

    # Legacy scope selection cannot divert the configured gateway into the private library.
    data["/api/peer-network"]["network_mode"] = "gateway"
    page.goto(ORIGIN + "/#/agent?tab=prompts&scope=local")
    expect(page.get_by_label("提示词库范围")).to_have_count(0)
    expect(page.get_by_text("网关片段", exact=True).first).to_be_visible()
    expect(page.get_by_text("本机片段", exact=True)).to_have_count(0)
    page.get_by_role("button", name="新建预设").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("预设名称").fill("助手提示词")
    dialog.get_by_role("button", name="创建", exact=True).click()
    publish = page.get_by_role("button", name="发布模板")
    expect(publish).to_be_visible()
    assert not writes and reads == ["gateway"]
    publish.click()
    expect(page.get_by_text("中心化网关 · 第 2 版", exact=False)).to_contain_text("已发布")
    (mode, payload), = writes
    assert mode == "gateway"
    assert payload["revision"] == 1 and payload["digest"] == "c" * 64
    assert payload["authority"] == "gateway-fixture"
    assert [entry["id"] for entry in payload["doc"]["fragments"]] == ["g"]
    assert any(entry["name"] == "助手提示词" for entry in payload["doc"]["presets"])

    # Configured gateway outage and unknown mode must not read or save another library.
    for unavailable, message in (("disconnected", "网关未连接"), ("unknown", "无法确认当前网络模式")):
        state.update(mode=unavailable)
        page.reload()
        expect(page.get_by_text(message, exact=False)).to_contain_text("不会改用其他提示词库")
        expect(publish).to_have_count(0)
        expect(page.get_by_text("本机片段", exact=True)).to_have_count(0)
        assert reads == ["gateway"] and len(writes) == 1

    # Independent and standalone modes both edit the same private library, not a peer/shared scope.
    data["/api/cloud"] = {"state": "not_joined"}
    for mode in ("peer", "none"):
        data["/api/peer-network"]["network_mode"] = mode
        state.update(mode="local", binding=f"local:{mode}")
        page.goto(ORIGIN + "/#/agent?tab=prompts&scope=gateway")
        page.reload()
        expect(page.get_by_text("本机片段", exact=True).first).to_be_visible()
        expect(page.get_by_text("网关片段", exact=True)).to_have_count(0)
        expect(publish).to_have_count(0)
        if mode == "peer":
            page.get_by_role("button", name="编辑", exact=True).first.click()
            page.get_by_role("textbox", name="片段内容").fill("只保存到本机")
            with page.expect_response("**" + prefix + "save"):
                page.get_by_role("button", name="保存", exact=True).click()
    assert [mode for mode, _ in writes] == ["gateway", "local"]
    assert books["local"]["fragments"][0]["text"] == "只保存到本机"
    assert books["gateway"]["fragments"][0]["text"] == "fixture gateway"
    assert not bypass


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
