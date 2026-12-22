"""Actual shipped console in headless Edge; all API data is synthetic."""
from __future__ import annotations

import time

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect  # noqa: E402

from test_workbench_smoke import ORIGIN, console  # noqa: E402,F401


def test_independent_network_landing_settings_and_invite(console):
    page, data = console
    writes = []
    state = {
        "networks": [], "transport": {"enabled": False, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": []},
        "listener": None, "locked": False, "error": None
    }
    data["/api/peer-network"] = state
    data["/api/cloud"] = {"state": "not_joined"}

    def controls(route):
        action = route.request.url.rsplit("/", 1)[-1]
        body = route.request.post_data_json
        writes.append((action, body))
        if action == "settings":
            state["transport"] = {**body, "relays": list(body["relays"])}
            state["listener"] = ["127.0.0.1", 32001]
        if action == "create":
            state["networks"] = [{"id": "fixture-net", "name": body["name"], "owner": True, "can_invite": True, "peers": []}]
        if action == "invite":
            route.fulfill(json={"invite": "anxp1.synthetic"})
            return
        route.fulfill(json={"ok": True})

    page.route("**/api/peer-network/*", controls)
    page.goto(ORIGIN)
    page.get_by_role("link", name="创建/加入去中心化网络").click()
    expect(page.get_by_role("heading", name="独立组网")).to_be_visible()
    expect(page.get_by_text(ORIGIN + "/mcp/peers", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="验签并预览")).to_be_enabled()
    page.get_by_role("checkbox", name="开启独立组网").check()
    page.get_by_role("button", name="添加中转").click()
    page.get_by_label("中转地址", exact=True).fill("wss://relay.example.test/peer/relay")
    page.get_by_label("中转密钥", exact=True).fill("synthetic_relay_access_token_only")
    page.get_by_role("button", name="保存连接配置").click()
    expect(page.get_by_role("button", name="验签并预览")).to_be_enabled()
    expect(page.get_by_label("中转密钥", exact=True)).to_have_value("")
    page.get_by_label("网络名称").fill("测试网络")
    page.get_by_role("button", name="创建自己的网络").click()
    expect(page.get_by_role("heading", name="测试网络")).to_be_visible()
    page.get_by_role("checkbox", name="允许对方继续邀请").check()
    page.get_by_role("button", name="签发单次邀请").click()
    expect(page.get_by_label("已签发的邀请码")).to_have_value("anxp1.synthetic")
    page.get_by_role("dialog").get_by_role("button", name="关闭", exact=True).last.click()
    assert writes[-1] == ("invite", {"network": "fixture-net", "can_invite": True, "device_name": "", "share_devices": False})
    assert [action for action, _ in writes] == ["settings", "create", "invite"]
    for width in (320, 768, 1280):
        page.set_viewport_size({"width": width, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    assert page.evaluate("location.hash") == "#/peer-network"
    assert page.evaluate("!location.href.includes('synthetic')")
    page.get_by_role("link", name="连接中心化网关").click()
    expect(page).to_have_url(ORIGIN + "/#/cloud")


def test_hung_cloud_does_not_block_local_navigation_or_invitation_preview(console):
    page, data = console
    held = []
    writes = []
    data["/api/peer-network"] = {"networks": [], "locked": False, "listener": None,
        "transport": {"enabled": False, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": []}}
    page.route("**/api/cloud", lambda route: held.append(route))

    def inspect(route):
        writes.append(route.request.post_data_json)
        route.fulfill(json={"network_name": "测试网络", "name_verified": True, "issuer": "ab" * 32,
                            "contacts": ["anx+tls://peer.example.test:443"],
                            "devices": [{"fingerprint": "ab" * 32, "name": "测试工作站", "inviter": True}]})
    page.route("**/api/peer-network/inspect", inspect)
    started = time.perf_counter()
    page.goto(ORIGIN, wait_until="domcontentloaded")
    page.get_by_role("link", name="创建/加入去中心化网络").click(timeout=2200)
    expect(page.get_by_role("heading", name="独立组网")).to_be_visible(timeout=2200)
    elapsed = time.perf_counter() - started
    assert held and elapsed < 2.4, elapsed
    print(f"local peer page with a hung cloud request: {elapsed * 1000:.0f} ms")
    page.get_by_label("设备邀请码").fill("anxp2.synthetic")
    page.get_by_role("button", name="验签并预览").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading", name="测试网络")).to_be_visible()
    expect(dialog.get_by_text("测试工作站 · 邀请设备")).to_be_visible()
    expect(dialog.get_by_role("button", name="信任邀请并加入")).to_have_count(0)
    assert writes == [{"invite": "anxp2.synthetic"}]
    assert "anxp2.synthetic" not in page.url
    dialog.get_by_role("button", name="关闭", exact=True).last.click()
    page.goto(ORIGIN + "/#/projects", wait_until="domcontentloaded")
    expect(page.get_by_text("项目需要连接网关")).to_be_visible(timeout=2000)

def test_peer_port_dialog_uses_only_independent_scope(console):
    page, data = console
    net, member = "a" * 64, "b" * 64
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/peer-network"] = {"networks": [{"id": net, "name": "测试网络", "can_invite": False,
        "peers": [{"id": member, "grants": [], "revoked": False}]}],
        "transport": {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": []},
        "listener": ["127.0.0.1", 12345], "locked": False, "port_scope": "fixture-binding"}
    calls = []
    held = []

    def port_operation(route):
        req = route.request
        assert req.headers.get("x-anx-peer") == "fixture-binding"
        assert "x-anx-gateway" not in req.headers
        calls.append((req.method, req.post_data_json))
        route.fulfill(json={"id": "fixture-map", "local_port": 31555} if req.method == "POST"
                      else {"grants": [], "mappings": []})

    page.route("**/api/port-mapping**", lambda route: held.append(route))
    page.route("**/api/peer-network/ports/**", port_operation)
    page.route("**/api/peer-network/device/**", lambda route: route.fulfill(json={"devices": [
        {"display_name": "测试设备", "port_mapping": True, "terminal": True, "desktop": True}]}))
    page.goto(ORIGIN + "/#/peer-network")
    page.get_by_role("button", name="授权本机端口").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("授权给").select_option(member)
    dialog.get_by_label("本机服务端口（TCP）").fill("31111")
    dialog.get_by_role("button", name="授权 15 分钟").click()
    expect(dialog.get_by_text("已授权，可以在对应设备开启映射。")).to_be_visible()
    dialog.get_by_role("button", name="完成").click()
    page.get_by_role("button", name="打开设备").click()
    panel = page.get_by_role("dialog")
    expect(panel.get_by_role("link", name="进入桌面")).to_be_visible()
    expect(panel.get_by_role("link", name="终端")).to_be_visible()
    panel.get_by_role("button", name="端口映射").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("目标服务端口（TCP）").fill("31111")
    dialog.get_by_role("button", name="开启映射").click()
    expect(dialog.get_by_text("已开启：请连接 127.0.0.1:31555。")).to_be_visible()
    assert [body for method, body in calls if method == "POST"] == [
        {"peer": member, "port": 31111}, {"peer": member, "port": 31111, "local_port": 0},
    ]
    assert not held


def test_chat_picker_routes_peer_runner_back_to_local_folder(console):
    page, data = console
    remote = "peer." + "a" * 64 + "." + "b" * 64
    here = "peer." + "a" * 64 + "." + "c" * 64
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/peer-catalog"] = {"devices": [
        {"id": remote, "self_id": here, "name": "132 样机", "online": True, "agents": True, "peerNetwork": "fixture"},
    ]}
    requested = []
    def future_run(route):
        requested.append(route.request.post_data_json)
        route.fulfill(json={"rid": "fixture-peer-run"})
    page.route(f"**/api/agents/remote/{remote}/agent_run_open", future_run)
    page.goto(ORIGIN + "/#/chat")
    result = page.evaluate("""async ({remote, here}) => {
        const {localAgentApi} = await import('/ui/agent-wire.js');
        const {contextTargets} = await import('/ui/chat.js');
        const api=localAgentApi();
        const devices=await api.devices();
        const dir=contextTargets(devices,remote)[0];
        const result=await api.call("agent_run_open",{kind:"codex",
            context:{mode:"gateway",device:dir.id,workdir:"C:/isolated-131"}},remote);
        return {name:devices[1].name, dir, result, legacy:contextTargets(devices,"ordinary-gateway-device")};
    }""", {"remote": remote, "here": here})
    assert result["name"] == "132 样机"
    assert result["dir"]["id"] == here and result["dir"]["call"] is None
    assert result["result"]["rid"] == "fixture-peer-run"
    assert result["legacy"] == []
    assert requested == [{"kind": "codex", "context": {"mode": "gateway", "device": here,
                                                      "workdir": "C:/isolated-131"}}]
