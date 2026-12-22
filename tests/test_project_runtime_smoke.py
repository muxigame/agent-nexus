"""Exercise the shipped project UI's routing picker with Edge and gateway fixtures."""
import re

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


def test_project_uses_verified_model_and_keeps_directory_device_separate(console):
    page, data = console
    data["/api/devices"]["devices"][1]["agents"] = True
    peer = "peer." + "a" * 64 + "." + "b" * 64
    data["/api/agents/peer-catalog"] = {"devices": [
        {"id": peer, "name": "不能用于项目的独立设备", "online": True, "peerNetwork": "a" * 64}
    ]}
    member = {"id": "fixture-member", "name": "样例", "state": "active", "device_id": "d1",
              "device": "测试电脑", "kind": "codex", "access": "ask"}
    detail = {"id": "p1", "name": "活动项目", "state": "active", "settings": {"memory": {}},
              "dirs": [{"id": "ownfiles", "device_id": "self", "device": "本机", "path": "/fixture/source"}],
              "members": []}
    data["/api/projects/p1"] = detail
    roster = {"agents": [{"kind": "codex", "installed": True, "login": "ok", "models": {"flag": "-m"}},
                         {"kind": "api:gw." + "a" * 32 + "/demo", "label": "网关样例", "source": "gateway_model",
                          "installed": True, "login": "ok"}]}
    data["/api/agents/local/agent_info"] = roster
    data["/api/agents/remote/d1/agent_info"] = roster
    data["/api/agents/local/agent_models"] = {"source": "hints", "models": [{"id": "unverified"}]}
    data["/api/agents/remote/d1/agent_models"] = {"source": "cli", "models": [{"id": "verified-v1"}, {"id": "verified-v2"}]}
    data["/api/agents/prompt-libraries/gateway/read"] = {"scope": "gateway", "revision": 1, "digest": "a" * 64, "authority": "c" * 64,
        "presets": [{"id": "default", "name": "默认"}, {"id": "worker", "name": "建模师"}]}
    calls = []

    def save(route):
        body = route.request.post_data_json
        calls.append(body)
        detail["members"] = [dict(member, model=body["model"], preset=body["preset"])]
        route.fulfill(json={"member": detail["members"][0]})

    page.route("**/api/projects/p1/members", save)
    page.route("**/api/projects/p1/members/fixture-member", save)
    page.goto(ORIGIN + "/#/projects/p1?tab=settings")
    page.get_by_role("button", name="添加成员").first.click()
    page.get_by_text("新建会话", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("模型名称").fill("verified-v1")
    dialog.get_by_role("button", name="查找支持的设备").click()
    search = dialog.get_by_role("button", name=re.compile("verified-v1.*测试电脑"))
    expect(search).to_have_count(1)
    search.click()
    expect(dialog.get_by_label("运行设备")).to_have_value("d1")
    expect(dialog.get_by_label("CLI 账号模型")).to_have_value("verified-v1")
    expect(dialog.get_by_label("运行设备")).not_to_contain_text("不能用于项目")
    dialog.get_by_label("工作目录所在设备 / 目录").select_option("ownfiles")
    dialog.get_by_label("成员名称").fill("样例")
    dialog.get_by_label("成员提示词预设").select_option("worker")
    dialog.get_by_role("button", name="新建并加入").click()
    page.get_by_role("button", name="编辑", exact=True).click()
    expect(dialog.get_by_label("运行设备")).to_be_disabled()
    dialog.get_by_label("CLI 账号模型").select_option("verified-v2")
    dialog.get_by_label("成员提示词预设").select_option("default")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_have_count(0)
    assert calls == [{"device_id": "d1", "kind": "codex", "name": "样例", "prompt": "", "dir_id": "ownfiles",
                      "model": "verified-v1", "preset": "worker"}, {"model": "verified-v2", "preset": "default"}]
