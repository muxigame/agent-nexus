"""Actual shipped console in headless Edge; all API data is synthetic."""
from __future__ import annotations

import time

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect  # noqa: E402

from test_workbench_smoke import ORIGIN, console  # noqa: E402,F401


@pytest.fixture
def invitation_codes(tmp_path):
    from agent_nexus.invites import encode_invite, invite_link
    from agent_nexus.peer_trust import PeerStore, inspect_invite

    store = PeerStore(tmp_path / "fixture-only")
    net = store.create("测试网络")
    contacts = ["anx+tls://peer.example.test:443"]
    current = store.invite(net, contacts, preview=True, device_name="测试工作站")
    legacy_store = PeerStore(tmp_path / "fixture-legacy")
    legacy = legacy_store.invite(legacy_store.create(), contacts)
    assert legacy.startswith("anxp1.") and current.startswith("anxp2.")
    gateway = encode_invite("https://hub.example.test", "inv_" + "d" * 16, "x" * 48)
    return gateway, invite_link(gateway), current, legacy, inspect_invite


def empty_network():
    return {"network_mode": "none", "networks": [], "listener": None, "locked": False, "error": None,
            "transport": {"enabled": False, "contacts": [], "relays": []}}


def test_unified_navigation_create_and_role_gated_invite(console, invitation_codes):
    page, data = console
    writes = []
    _, _, peer_code, _, _ = invitation_codes
    state = data["/api/peer-network"] = empty_network()
    data["/api/cloud"] = {"state": "not_joined"}
    def controls(route):
        action = route.request.url.rsplit("/", 1)[-1]
        body = route.request.post_data_json
        writes.append((action, body))
        if action == "create":
            state["networks"] = [{"id": "fixture-net", "name": body["name"], "owner": True,
                                  "can_invite": True, "peers": []}]
            state.update(network_mode="peer", listener=["127.0.0.1", 32001])
        route.fulfill(json={"invite": peer_code} if action == "invite" else {"ok": True})
    page.route("**/api/peer-network/*", controls)
    page.goto(ORIGIN)
    page.get_by_role("link", name="打开组网", exact=True).click()
    expect(page.get_by_role("heading", name="组网", exact=True)).to_be_visible()
    main = page.locator("main")
    expect(main.get_by_role("button")).to_have_text(["创建", "加入"])
    expect(main.get_by_text("连接配置", exact=True)).to_have_count(0)
    assert not writes
    main.get_by_role("button", name="创建", exact=True).click()
    page.get_by_label("网络名称").fill("测试网络")
    page.get_by_role("button", name="创建网络", exact=True).click()
    expect(page.get_by_role("heading", name="测试网络")).to_be_visible()
    expect(page.get_by_role("button", name="创建", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="加入", exact=True)).to_have_count(0)
    expect(page.get_by_text("暂时无法签发邀请码", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="签发单次邀请")).to_have_count(0)
    state["transport"]["relays"] = ["wss://relay.example.test/peer/relay"]
    page.reload()
    page.get_by_role("checkbox", name="允许对方继续邀请").check()
    page.get_by_role("button", name="签发单次邀请").click()
    expect(page.get_by_label("已签发的邀请码")).to_have_value(peer_code)
    page.get_by_role("dialog").get_by_role("button", name="关闭", exact=True).last.click()
    assert writes == [("create", {"name": "测试网络", "start_transport": True}),
                      ("invite", {"network": "fixture-net", "can_invite": True,
                                  "device_name": "", "share_devices": False})]
    state["networks"][0]["can_invite"] = False
    page.reload()
    expect(page.get_by_role("heading", name="测试网络")).to_be_visible()
    expect(page.get_by_role("button", name="签发单次邀请")).to_have_count(0)
    for width in (320, 768, 1280):
        page.set_viewport_size({"width": width, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    expect(page).to_have_url(ORIGIN + "/#/network")


@pytest.mark.parametrize("width", [320, 1280])
def test_one_join_form_dispatches_gateway_and_signed_mesh(console, invitation_codes, width):
    page, data = console
    page.set_viewport_size({"width": width, "height": 780})
    gateway, gateway_link, current, legacy, inspect_invite = invitation_codes
    calls = []
    data["/api/cloud"] = {"state": "not_joined"}
    state = data["/api/peer-network"] = empty_network()

    def cloud(route):
        calls.append(("gateway", route.request.post_data_json))
        assert route.request.post_data_json == {"invite": gateway}
        state["network_mode"] = "gateway"
        data["/api/cloud"] = {"state": "error", "joined": True, "hub": "https://hub.example.test", "agent_id": "fixture"}
        route.fulfill(json=data["/api/cloud"])

    def peer(route):
        op = route.request.url.rsplit("/", 1)[-1]
        body = route.request.post_data_json
        calls.append((op, body))
        if op == "inspect":
            route.fulfill(json=inspect_invite(body["invite"]))
        elif op == "join":
            state["network_mode"] = "peer"
            state["networks"] = [{"id": "fixture-peer", "name": "测试网络",
                                  "owner": False, "can_invite": False, "peers": []}]
            route.fulfill(json={"network": "fixture-peer"})
        elif op == "leave":
            state["network_mode"] = "none"
            route.fulfill(json={"ok": True})
        else:
            pytest.fail(f"Unexpected peer operation: {op}")

    def leave_cloud(route):
        calls.append(("cloud-leave", {}))
        state["network_mode"] = "none"
        data["/api/cloud"] = {"state": "not_joined", "joined": False}
        route.fulfill(json=data["/api/cloud"])

    page.route("**/api/cloud/join", cloud)
    page.route("**/api/cloud/leave", leave_cloud)
    page.route("**/api/peer-network/*", peer)
    page.goto(ORIGIN + "/#/peer-network")
    expect(page).to_have_url(ORIGIN + "/#/network")
    page.get_by_role("button", name="加入", exact=True).click()
    code = page.get_by_role("textbox", name="邀请码", exact=True)
    submit = page.get_by_role("button", name="继续", exact=True)
    code.fill("unknown-invite")
    submit.click()
    expect(page.get_by_text("无法识别这个邀请码，请检查是否完整。")).to_be_visible()
    assert not calls
    code.fill(gateway_link)
    expect(page.get_by_text("网关：hub.example.test")).to_be_visible()
    submit.click()
    expect(page.get_by_text("fixture", exact=True)).to_be_visible()
    expect(page.get_by_text("连接不上网关")).to_be_visible()
    expect(page.get_by_role("button", name="加入", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="创建", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="退出网关")).to_be_visible()
    data["/api/cloud"]["state"] = "connected"
    page.reload()
    expect(page.get_by_role("button", name="退出网关")).to_be_visible()
    expect(page.get_by_role("button", name="加入", exact=True)).to_have_count(0)
    page.get_by_role("button", name="退出网关").click()
    page.get_by_role("dialog").get_by_role("button", name="退出", exact=True).click()
    page.get_by_role("button", name="加入", exact=True).click()
    code.fill(legacy)
    submit.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("设备签名已验证", exact=False)).to_be_visible()
    dialog.get_by_role("button", name="关闭", exact=True).last.click()
    code.fill(current)
    submit.click()
    expect(dialog.get_by_text("测试工作站 · 邀请设备")).to_be_visible()
    assert [op for op, _ in calls] == ["gateway", "cloud-leave", "inspect", "inspect"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    dialog.get_by_role("button", name="信任邀请并加入").click()
    expect(page.get_by_role("heading", name="测试网络")).to_be_visible()
    assert calls[-1] == ("join", {"invite": current, "start_transport": True})
    assert [op for op, _ in calls] == ["gateway", "cloud-leave", "inspect", "inspect", "join"]
    expect(page.get_by_role("button", name="退出网关")).to_have_count(0)
    expect(page.get_by_role("button", name="创建", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="加入", exact=True)).to_have_count(0)
    expect(page.get_by_text("已登记，未连接")).to_be_visible()
    page.get_by_role("button", name="断开设备网络").click()
    page.get_by_role("dialog").get_by_role("button", name="断开", exact=True).click()
    expect(page.get_by_role("button", name="创建", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="测试网络")).to_have_count(0)
    expect(page).to_have_url(ORIGIN + "/#/network")


def test_slow_cloud_does_not_block_signed_preview_and_lock(console, invitation_codes):
    page, data = console
    held = []
    _, _, current, _, inspect_invite = invitation_codes
    data["/api/peer-network"] = {**empty_network(), "locked": True}
    page.route("**/api/cloud", lambda route: held.append(route))
    page.route("**/api/peer-network/inspect", lambda route:
               route.fulfill(json=inspect_invite(route.request.post_data_json["invite"])))
    started = time.perf_counter()
    page.goto(ORIGIN, wait_until="domcontentloaded")
    page.get_by_role("link", name="打开组网", exact=True).click(timeout=2200)
    expect(page.get_by_role("heading", name="组网", exact=True)).to_be_visible(timeout=2200)
    assert held and time.perf_counter() - started < 2.4
    expect(page.get_by_text("本机已锁定", exact=False)).to_be_visible()
    page.get_by_role("button", name="加入", exact=True).click()
    page.get_by_role("textbox", name="邀请码", exact=True).fill(current)
    page.get_by_role("button", name="继续", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("测试工作站 · 邀请设备")).to_be_visible()
    expect(dialog.get_by_role("button", name="信任邀请并加入")).to_have_count(0)
    expect(dialog.get_by_text("解锁本机后才能加入。")).to_be_visible()


def test_legacy_conflict_keeps_both_exit_actions_and_suppresses_invitation(console):
    page, data = console
    data["/api/cloud"] = {"joined": True, "state": "revoked", "hub": "https://hub.example.test"}
    data["/api/peer-network"] = {**empty_network(), "network_mode": "conflict"}
    page.goto(ORIGIN + "/#/network?invite=retained")
    expect(page.get_by_text("本机保留了两种组网登记", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="退出网关")).to_be_visible()
    expect(page.get_by_role("button", name="断开设备网络")).to_be_visible()
    expect(page.get_by_role("button", name="创建", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="加入", exact=True)).to_have_count(0)
    expect(page.get_by_role("textbox", name="邀请码")).to_have_count(0)


def test_peer_port_dialog_uses_only_independent_scope(console):
    page, data = console
    net, member = "a" * 64, "b" * 64
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/peer-network"] = {"network_mode": "peer", "networks": [{"id": net, "name": "测试网络", "can_invite": False,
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
