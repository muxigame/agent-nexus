"""Real bundled UI in Edge, with isolated storage API receipts."""
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


@pytest.mark.parametrize("width", [1280, 390])
def test_storage_defaults_changes_and_reset(console, width):
    page, data = console
    page.set_viewport_size({"width": width, "height": 800})
    data["/api/peer-network"]["network_mode"] = "gateway"
    defaults = {"work_directory": "", "cache_directory": "", "restricted": False,
                "effective_cache_directory": r"C:\Fixture\chats", "restart_required": False}
    writes = []

    def storage(route):
        assert route.request.headers["x-anx"] == "1"
        if route.request.method == "GET":
            return route.fulfill(json=defaults)
        body = route.request.post_data_json
        writes.append(body)
        if body["work_directory"] == "relative":
            return route.fulfill(status=422, json={"detail": "请使用绝对路径"})
        return route.fulfill(json={**defaults, **body, "restart_required": bool(body["work_directory"])})

    page.route("**/api/storage", storage)
    page.goto(ORIGIN + "/#/agent?tab=tmp")
    expect(page.get_by_role("tab", name="存储")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_text("未设置工作区范围上限。创建新文件仍须先选工作区。")).to_be_visible()
    expect(page.get_by_text(defaults["effective_cache_directory"], exact=False)).to_be_visible()
    expect(page.get_by_text("编辑已有文件", exact=False)).to_contain_text("use_workspace")
    expect(page.get_by_text("规范化工作区路径", exact=False)).to_be_visible()
    command_policy = page.get_by_text("未选工作区也能运行指令", exact=False)
    expect(command_policy).to_contain_text("常见的新建文件或目录命令")
    expect(command_policy).to_contain_text("无法拦住所有脚本或写入方式")
    expect(command_policy).to_contain_text("指令按执行账户原有权限运行")
    expect(page.get_by_text("独立 MCP 插件", exact=False)).to_contain_text("完全信任")
    work = page.get_by_label("工作目录路径")
    cache = page.get_by_label("缓存目录路径")
    save = page.get_by_role("button", name="保存", exact=True)
    expect(work).to_have_value("")
    expect(cache).to_have_value("")
    expect(save).to_be_disabled()
    work.fill("relative")
    cache.fill(r"C:\Fixture\cache")
    save.click()
    expect(page.get_by_text("保存未确认：请使用绝对路径")).to_be_visible()
    expect(work).to_have_value("relative")
    expect(cache).to_have_value(r"C:\Fixture\cache")
    work.fill(r"C:\Fixture\work")
    save.click()
    expect(page.get_by_text("已保存。重启 Agent Nexus 后应用此设置。")).to_be_visible()
    expect(page.get_by_text(defaults["effective_cache_directory"], exact=False)).to_be_visible()
    page.get_by_role("button", name="恢复默认").click()
    assert len(writes) == 2
    save.click()
    expect(page.get_by_text("已保存。未设置工作区范围上限。创建新文件仍须先选工作区。")).to_be_visible()
    assert writes[-1] == {"work_directory": "", "cache_directory": ""}
    assert page.locator(".aa-storage").evaluate("(el) => el.scrollWidth <= el.clientWidth")


def test_storage_legacy_endpoint_keeps_existing_cache(console):
    page, data = console
    data["/api/agents/local/agent_tmp_list"] = {"items": []}
    page.route("**/api/storage", lambda route: route.fulfill(status=404, json={"detail": "Not Found"}))
    page.goto(ORIGIN + "/#/agent?tab=storage")
    expect(page.get_by_text("当前客户端尚不支持工作目录设置。")).to_be_visible()
    expect(page.get_by_role("button", name="保存", exact=True)).to_be_disabled()
    expect(page.get_by_text("没有会话文件夹")).to_be_visible()


def test_workspace_ceiling_does_not_grant_writes(console):
    page, data = console
    data["/api/storage"] = {"work_directory": "/fixture/projects", "cache_directory": "",
                            "restricted": False, "effective_cache_directory": "/fixture/chats",
                            "restart_required": False}
    page.goto(ORIGIN + "/#/agent?tab=storage")
    expect(page.get_by_label("工作目录路径")).to_have_value("/fixture/projects")
    expect(page.get_by_text("已设置可选工作区范围，尚未因此授予写权限。")).to_be_visible()
    expect(page.get_by_text("工作目录限制可选范围", exact=False)).to_contain_text("撤销旧授权")
    expect(page.get_by_text("磁盘根和用户主目录", exact=False)).to_contain_text("会创建该目录")


def test_remote_storage_never_writes_or_reads_the_local_work_policy(console):
    page, data = console
    reads = []
    data["/api/devices"]["devices"][1]["agents"] = True
    page.route("**/api/storage", lambda route: (reads.append(route.request.method), route.abort()))
    data["/api/agents/remote/d1/agent_tmp_list"] = {"items": []}
    page.goto(ORIGIN + "/#/agent?tab=storage&device=d1")
    expect(page.get_by_label("运行设备")).to_have_value("d1")
    expect(page.get_by_text("请在目标设备的本机 Agent 配置中修改目录。")).to_be_visible()
    expect(page.get_by_label("工作目录路径")).to_have_count(0)
    expect(page.get_by_text("没有会话文件夹")).to_be_visible()
    assert not reads
