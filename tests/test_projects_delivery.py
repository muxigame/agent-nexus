"""Getting project messages into member sessions (docs/projects.md §6.2, §5, §7, §15 "投递"): ``ProjectRouter``
and the gateway's ``hub_call project_*`` wiring.

A real :class:`~agent_nexus.gateway.Gateway` (its ProjectService, ProjectRouter and GatewayStore with a moving
clock); devices are fakes in ``hub.peers`` that record their reverse RPCs and check every call the gateway makes
against ``schemas/project-wire.v1.json``. The device side of a turn (take, ack) is driven by the tests through
``gateway.hub_call`` exactly as a device sends it."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from agent_nexus.federation import Hub, RoutingError
from agent_nexus.gateway import Gateway, check_project_wire
from agent_nexus.projects import brief, delivery
from agent_nexus.projects.service import HOP_LIMIT
from agent_nexus.store import GatewayStore

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "schemas" / "project-wire.v1.json").read_text(encoding="utf-8"))
REGISTRY = Registry().with_resource(SCHEMA["$id"], Resource.from_contents(SCHEMA))


def validator(pointer: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"{SCHEMA['$id']}#{pointer}"}, registry=REGISTRY)


def wire_errors(pointer: str, value) -> list[str]:
    return [error.message for error in sorted(validator(pointer).iter_errors(value), key=lambda error: list(error.path))]


def assert_valid(pointer: str, value) -> None:
    errors = wire_errors(pointer, value)
    assert not errors, f"{pointer}: {errors}"


class Device:
    """A member device: announces ``agent_project/1`` and answers the gateway's reverse RPCs."""

    def __init__(self, agent_id: str, features=("agents/1", "agent_project/1")):
        self.agent_id = agent_id
        self.features = frozenset(features)
        self.catalog = {"workspaces": {"w": {"path": "/w", "mcp": "device"}}, "mcps": {}}
        self.calls: list[tuple[str, dict]] = []
        #: calls that broke the wire contract (checked when the test ends: the router swallows a raising device)
        self.errors: list[str] = []
        self.replies: dict[str, list[dict]] = {}
        self.sessions = 0

    def reply(self, method: str, *answers: dict) -> None:
        self.replies.setdefault(method, []).extend(answers)

    async def call(self, method: str, params: dict):
        self.calls.append((method, params))
        if method in ("agent_project_join", "agent_project_leave", "agent_project_notice", "agent_run_open"):
            self.errors += [f"{method}: {error}" for error in wire_errors(f"/ops/{method}/params", params)]
        queued = self.replies.get(method)
        if queued:
            answer = queued.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if method == "agent_project_join":
            return {"access": "full", "session_id": params.get("session_id"), "rid": "r" + uuid.uuid4().hex[:10],
                    "handle": uuid.uuid4().hex}
        if method == "agent_run_open":
            return {"rid": "r" + uuid.uuid4().hex[:10], "session_id": None, "handle": uuid.uuid4().hex,
                    "access": "full"}
        if method == "agent_project_leave":
            return {"left": True, "session_id": params.get("session_id")}
        if method == "agent_project_notice":
            return {"accepted": True, "state": "refreshed" if params["type"] == "refresh" else "turn"}
        return {}

    def method_calls(self, method: str) -> list[dict]:
        return [params for name, params in self.calls if name == method]


class Env:
    def __init__(self, tmp_path):
        self.now = [1_765_180_800.0]
        self.store = GatewayStore(tmp_path / "gateway.sqlite3", clock=lambda: self.now[0])
        self.hub = Hub()
        self.gateway = Gateway(self.hub, self.store)
        self.service = self.gateway.projects
        self.router = self.gateway.project_router
        self.devices: dict[str, Device] = {}
        for agent_id, host in (("dev-a", "laptop"), ("dev-b", "desktop")):
            self.store.device_connected(agent_id, hostname=host, features=[], device=None)
            self.connect(agent_id)

    def connect(self, agent_id: str, **kwargs) -> Device:
        device = self.devices.get(agent_id) or Device(agent_id, **kwargs)
        self.devices[agent_id] = device
        self.hub.peers[agent_id] = device
        return device

    def disconnect(self, agent_id: str) -> None:
        self.hub.peers.pop(agent_id, None)

    def advance(self, seconds: float) -> None:
        self.now[0] += seconds

    async def project(self, *names: str, device=None, **create) -> tuple[dict, dict]:
        project = await self.service.call("create", {"name": create.pop("name", "星图"), **create})
        members = {}
        for index, name in enumerate(names):
            agent = device or ("dev-a" if index % 2 == 0 else "dev-b")
            added = await self.service.call("member_add", {"project_id": project["id"], "device_id": agent,
                                                           "kind": "claude", "session_id": f"s-{index}-{uuid.uuid4().hex[:8]}",
                                                           "name": name})
            members[name] = added["member"]
        await self.router.settle()
        return project, members

    async def send(self, project: dict, body: str, *names: str, members: dict) -> dict:
        to = ["m:" + members[name]["id"] for name in names]
        return (await self.service.call("send", {"project_id": project["id"], "body": body, "to": to}))["message"]

    async def dispatch(self) -> None:
        await self.router.tick()
        await self.router.settle()

    async def hub_call(self, device: str, op: str, args: dict) -> dict:
        return await self.gateway.hub_call(self.devices[device], {"op": op, "args": args})

    def notices(self, device: str, kind: str = "deliver") -> list[dict]:
        return [params for params in self.devices[device].method_calls("agent_project_notice") if params["type"] == kind]

    async def take(self, member: dict, *, fresh: bool = False, snapshot_rev=None, rid: bool = True) -> dict:
        member = self.member(member)
        notice = self.notices(member["device_id"])[-1]
        args = {"job_id": notice["job_id"], "project_id": member["project_id"], "member_id": member["id"],
                "fresh": fresh, "snapshot_rev": snapshot_rev}
        if rid:
            args["rid"] = member["rid"]
        result = await self.hub_call(member["device_id"], "project_take", args)
        if "error" not in result:
            assert_valid("/ops/project_take/result", result)
        return result

    async def ack(self, member: dict, lease_id: str, state: str, **extra) -> dict:
        result = await self.hub_call(member["device_id"], "project_ack", {"lease_id": lease_id, "state": state, **extra})
        if "error" not in result:
            assert_valid("/ops/project_ack/result", result)
        return result

    def member(self, member: dict) -> dict:
        return self.service.db.member(member["id"])

    def states(self, message: dict) -> dict[str, tuple[str, str | None]]:
        rows = self.service.db.deliveries([message["id"]])[message["id"]]
        names = self.service._names(message.get("project_id") or self.service.db.message(message["id"])["project_id"])
        return {names[row["member_id"]]: (row["state"], row["reason"]) for row in rows}


@pytest.fixture
def env(tmp_path):
    environment = Env(tmp_path)
    yield environment
    environment.store.close()
    assert [error for device in environment.devices.values() for error in device.errors] == []


# -- the happy path ---------------------------------------------------------------------------------------------------
async def test_a_message_goes_queued_notified_leased_taken_and_the_answer_is_posted(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "把登录接口改成 OAuth", "后端", members=members)
    assert env.states(message) == {"后端": ("queued", None)}

    await env.dispatch()
    notice = env.notices("dev-b")[-1]
    assert notice["member_id"] == backend["id"] and notice["session_id"] == backend["session_id"]
    assert notice["job_id"].startswith("pj_") and len(notice["job_id"]) == 23
    assert env.states(message) == {"后端": ("notified", None)}

    taken = await env.take(backend)
    assert taken["permission"] == "full" and taken["auto_approve"] is True and taken["hop"] == 0
    assert taken["message_ids"] == [message["id"]] and taken["lease_id"].startswith("pl_")
    assert "snapshot" in taken                                     # the device had none
    assert "【项目「星图」· 群聊消息】你是 @后端。" in taken["prompt"] and "<简报>" in taken["prompt"]
    assert f"── #{message['id']} · " in taken["prompt"] and "来自 主人 → @后端" in taken["prompt"]
    assert f"workspace_id=\"{env.member(backend)['handle']}\"" in taken["prompt"]
    assert env.states(message) == {"后端": ("leased", None)}

    assert await env.ack(backend, taken["lease_id"], "started") == {"ok": True}
    assert env.states(message) == {"后端": ("taken", None)}
    row = env.member(backend)
    assert row["turn_lease"] == taken["lease_id"] and row["turn_hop"] == 0
    assert row["last_seen_msg"] == message["id"] and row["brief_rev"] == env.service.db.project(project["id"])["rev"]

    assert await env.ack(backend, taken["lease_id"], "waiting", what="approval") == {"ok": True}
    assert env.service._member_view(env.member(backend))["status"]["waiting"] == "approval"

    ended = await env.ack(backend, taken["lease_id"], "ended", final_text="已把 /login 改为 OAuth，测试通过。")
    assert ended == {"ok": True, "posted": True}
    assert env.member(backend)["turn_lease"] is None
    reply = env.service.db.messages(project["id"], kinds=("reply",))[-1]
    assert reply["sender"] == "m:" + backend["id"] and reply["to"] == ["owner"] and reply["reply_to"] == message["id"]
    assert env.service.db.deliveries([reply["id"]])[reply["id"]] == []          # delivered to no agent
    assert "waiting" not in env.service._member_view(env.member(backend))["status"]


async def test_the_next_turn_has_no_brief_unless_the_project_changed(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    rev = env.service.db.project(project["id"])["rev"]
    for body in ("一", "二"):
        await env.send(project, body, "后端", members=members)
        await env.dispatch()
        taken = await env.take(backend, snapshot_rev=rev)
        await env.ack(backend, taken["lease_id"], "started")
        await env.ack(backend, taken["lease_id"], "ended", final_text="")
    assert "<简报>" not in taken["prompt"] and "snapshot" not in taken
    await env.service.call("update", {"project_id": project["id"], "prompt": "新的项目提示词"})
    await env.router.settle()
    await env.send(project, "三", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend, snapshot_rev=rev)
    assert "<简报>" in taken["prompt"] and "项目提示词：│ 新的项目提示词" in taken["prompt"]
    assert taken["snapshot"]["rev"] == rev + 1 and taken["snapshot"]["prompt"] == "新的项目提示词"
    await env.ack(backend, taken["lease_id"], "started")
    await env.ack(backend, taken["lease_id"], "ended")
    # a reopened session (fresh) gets the brief again
    await env.send(project, "四", "后端", members=members)
    await env.dispatch()
    assert "<简报>" in (await env.take(backend, fresh=True, rid=False, snapshot_rev=rev + 1))["prompt"]


async def test_messages_arriving_while_notified_join_the_same_job_and_one_turn(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    first = await env.send(project, "第一条", "后端", members=members)
    await env.dispatch()
    second = await env.send(project, "第二条", "后端", members=members)
    await env.dispatch()
    notices = env.notices("dev-b")
    assert len(notices) == 1                                            # merged, not a second notice
    assert env.states(second) == {"后端": ("notified", None)}
    rows = env.service.db.member_deliveries(backend["id"], ("notified",))
    assert {row["job_id"] for row in rows} == {notices[0]["job_id"]}
    taken = await env.take(backend)
    assert taken["message_ids"] == [first["id"], second["id"]]
    assert taken["prompt"].index("第一条") < taken["prompt"].index("第二条")


# -- leases, failures, retells ----------------------------------------------------------------------------------------
async def test_a_lease_without_started_runs_out_and_the_job_is_told_again(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    env.advance(delivery.LEASE_S + 1)
    await env.dispatch()
    assert len(env.notices("dev-b")) == 2
    assert env.states(message) == {"后端": ("notified", None)}
    late = await env.ack(backend, taken["lease_id"], "started")
    assert late["code"] == "unknown_lease"
    again = await env.take(backend)
    assert again["lease_id"] != taken["lease_id"] and again["message_ids"] == [message["id"]]


async def test_failed_puts_deliveries_back_with_the_reason_and_backs_off(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    assert await env.ack(backend, taken["lease_id"], "failed", error="too_many_runs") == {"ok": True}
    assert env.states(message) == {"后端": ("queued", "too_many_runs")}
    await env.dispatch()
    assert len(env.notices("dev-b")) == 1                               # backing off
    env.advance(delivery.NOTICE_RETRY_S[0] + 1)
    await env.dispatch()
    assert len(env.notices("dev-b")) == 2
    assert env.states(message) == {"后端": ("notified", None)}


async def test_a_notified_job_not_taken_is_retold_after_120_s_with_the_same_job_id(env):
    project, members = await env.project("前端", "后端")
    await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    env.advance(60)
    await env.dispatch()
    assert len(env.notices("dev-b")) == 1
    env.advance(delivery.RETELL_AFTER_S)
    await env.dispatch()
    first, second = env.notices("dev-b")
    assert first["job_id"] == second["job_id"]


async def test_refused_notices_back_off_30s_2min_10min(env):
    project, members = await env.project("前端", "后端")
    device = env.devices["dev-b"]
    device.reply("agent_project_notice", {"error": "出错了", "code": "internal"},
                 {"error": "出错了", "code": "internal"}, {"error": "出错了", "code": "internal"})
    message = await env.send(project, "hello", "后端", members=members)
    for delay in (0, 30, 120, 600):
        env.advance(delay + 0.5 if delay else 0)
        await env.dispatch()
    assert len(env.notices("dev-b")) == 4
    assert env.states(message) == {"后端": ("notified", None)}
    rows = env.service.db.member_deliveries(members["后端"]["id"], ("notified",))
    assert rows[0]["attempts"] == 3


# -- offline devices, to-dos, expiry -----------------------------------------------------------------------------------
async def test_an_offline_device_keeps_deliveries_queued_and_gets_them_when_it_is_back(env):
    project, members = await env.project("前端", "后端")
    env.disconnect("dev-b")
    message = await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    assert env.states(message) == {"后端": ("queued", "device_offline")}
    assert env.service._member_view(env.member(members["后端"]))["online"] is False
    env.connect("dev-b")
    env.router.device_online("dev-b")
    await env.router.settle()
    await env.dispatch()
    assert env.states(message) == {"后端": ("notified", None)}


async def test_join_and_leave_to_dos_are_replayed_when_the_device_comes_back(env):
    project, _members = await env.project("前端")
    env.disconnect("dev-b")
    added = await env.service.call("member_add", {"project_id": project["id"], "device_id": "dev-b", "kind": "codex",
                                                  "session_id": "s-offline", "name": "后端"})
    member = added["member"]
    assert member["access"] == "pending" and member["access_reason"] == "device_offline"
    assert [todo["op"] for todo in env.service.db.todos("dev-b")] == ["join"]
    env.connect("dev-b")
    env.router.device_online("dev-b")
    await env.router.settle()
    row = env.member(member)
    assert row["access"] == "full" and row["access_reason"] is None and row["handle"]
    assert env.service.db.todos("dev-b") == []
    # a removal while offline: the leave is remembered, survives the project's deletion, and is sent later
    env.disconnect("dev-b")
    await env.service.call("delete", {"project_id": project["id"], "confirm": True})
    assert [todo["op"] for todo in env.service.db.todos("dev-b")] == ["leave"]
    env.connect("dev-b")
    env.router.device_online("dev-b")
    await env.router.settle()
    leave = env.devices["dev-b"].method_calls("agent_project_leave")[-1]
    assert leave == {"kind": "codex", "session_id": "s-offline", "rid": row["rid"], "project_id": project["id"]}
    assert env.service.db.todos("dev-b") == []


async def test_deliveries_expire_after_24_hours(env):
    project, members = await env.project("前端", "后端")
    env.disconnect("dev-b")
    message = await env.send(project, "hello", "后端", members=members)
    env.advance(24 * 3600 + 1)
    await env.dispatch()
    assert env.states(message) == {"后端": ("skipped", "expired")}


async def test_refresh_reaches_members_and_offline_ones_get_a_to_do(env):
    project, members = await env.project("前端", "后端")
    env.disconnect("dev-b")
    await env.service.call("update", {"project_id": project["id"], "name": "星图 2"})
    await env.router.settle()
    refresh = env.notices("dev-a", "refresh")[-1]
    assert refresh["snapshot"]["name"] == "星图 2" and refresh["member_id"] == members["前端"]["id"]
    assert [todo["op"] for todo in env.service.db.todos("dev-b")] == ["refresh"]
    await env.service.call("update", {"project_id": project["id"], "description": "再改一次"})
    await env.router.settle()
    assert [todo["op"] for todo in env.service.db.todos("dev-b")] == ["refresh"]   # one to-do per member
    env.connect("dev-b")
    env.router.device_online("dev-b")
    await env.router.settle()
    assert env.notices("dev-b", "refresh")[-1]["snapshot"]["name"] == "星图 2"
    assert env.service.db.todos("dev-b") == []


# -- take re-checks ---------------------------------------------------------------------------------------------------
async def test_take_rechecks_pause_member_state_and_device(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    notice = env.notices("dev-b")[-1]
    args = {"job_id": notice["job_id"], "project_id": project["id"], "member_id": backend["id"], "fresh": False,
            "snapshot_rev": 1}
    # only the member's running device may take
    assert (await env.hub_call("dev-a", "project_take", args))["code"] == "forbidden"
    # paused after the notice: held, no turn
    await env.service.call("update", {"project_id": project["id"], "state": "paused"})
    assert (await env.hub_call("dev-b", "project_take", args))["code"] == "paused"
    assert env.states(message) == {"后端": ("held", None)}
    await env.service.call("resume", {"project_id": project["id"], "deliver_held": True})
    await env.dispatch()
    # removed meanwhile: gone
    await env.service.call("member_remove", {"project_id": project["id"], "member_id": backend["id"]})
    assert (await env.hub_call("dev-b", "project_take", args))["code"] == "gone"
    assert env.states(message) == {"后端": ("skipped", "left")}


async def test_nothing_left_to_take_is_prompt_null(env):
    project, members = await env.project("前端", "后端")
    await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    taken = await env.take(members["后端"])
    await env.ack(members["后端"], taken["lease_id"], "started")
    assert await env.take(members["后端"]) == {"prompt": None}


async def test_full_access_off_gives_the_fallback_without_auto_approval(env):
    project, members = await env.project("前端", "后端", settings={"full_access": False,
                                                                  "fallback_permission": "edits"})
    await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    taken = await env.take(members["后端"])
    assert taken["permission"] == "edits" and taken["auto_approve"] is False


async def test_at_most_three_project_turns_per_device(env):
    project, members = await env.project("一", "二", "三", "四", device="dev-a")
    leases = {}
    for name in ("一", "二", "三"):
        await env.send(project, "做事", name, members=members)
        await env.dispatch()
        taken = await env.take(members[name])
        await env.ack(members[name], taken["lease_id"], "started")
        leases[name] = taken["lease_id"]
    message = await env.send(project, "做事", "四", members=members)
    await env.dispatch()
    assert env.states(message) == {"四": ("queued", None)}
    assert env.router.member_status(env.member(members["四"]))["device_busy"] is True
    await env.ack(members["一"], leases["一"], "ended", final_text="")
    await env.dispatch()
    assert env.states(message) == {"四": ("notified", None)}


async def test_no_session_marks_the_member_missing_and_gone_marks_it_left(env):
    project, members = await env.project("前端", "后端", "测试")
    env.devices["dev-b"].reply("agent_project_notice", {"error": "这台设备上没有这个会话", "code": "no_session"})
    await env.send(project, "hello", "后端", members=members)
    await env.dispatch()
    assert env.member(members["后端"])["state"] == "missing"
    later = await env.send(project, "again", "后端", members=members)
    assert env.states(later) == {"后端": ("skipped", "missing")}

    env.devices["dev-a"].reply("agent_project_notice", {"error": "这个会话已经不在这个项目里", "code": "gone"})
    message = await env.send(project, "hello", "测试", members=members)
    await env.dispatch()
    assert env.member(members["测试"])["state"] == "left"
    assert env.states(message) == {"测试": ("skipped", "gone")}


# -- hop, limits, storm ----------------------------------------------------------------------------------------------
async def test_hop_follows_the_turn_even_after_30_minutes_and_is_1_outside_project_turns(env):
    _project, members = await env.project("前端", "后端")
    front, back = members["前端"], members["后端"]
    outside = await env.service.call("member_send", {"to": ["后端"], "body": "直接驱动时发的"}, via="m:" + front["id"])
    assert outside["hop"] == 1
    await env.dispatch()
    taken = await env.take(back)
    assert taken["hop"] == 1
    await env.ack(back, taken["lease_id"], "started")
    env.advance(31 * 60)
    sent = await env.service.call("member_send", {"to": ["前端"], "body": "回你"}, via="m:" + back["id"])
    assert sent["hop"] == 2


async def test_beyond_hop_6_nothing_is_delivered_and_forward_resets_it(env):
    project, members = await env.project("前端", "后端")
    front, back = members["前端"], members["后端"]
    env.service.db.update_member(front["id"], turn_lease="pl_" + "0" * 20, turn_hop=HOP_LIMIT)
    sent = await env.service.call("member_send", {"to": ["后端"], "body": "第七跳"}, via="m:" + front["id"])
    assert sent["hop"] == HOP_LIMIT + 1 and sent["queued"] == []
    message = env.service.db.message(sent["message_id"])
    assert env.states(message) == {"后端": ("skipped", "hop_limit")}
    await env.service.call("forward", {"project_id": project["id"], "message_id": message["id"]})
    await env.dispatch()
    taken = await env.take(back)
    assert taken["message_ids"] == [message["id"]] and taken["hop"] == 0


async def test_the_receive_limit_skips_and_the_next_turn_says_so(env):
    _project, members = await env.project("前端", "后端")
    front, back = members["前端"], members["后端"]
    for index in range(12):
        await env.service.call("member_send", {"to": ["后端"], "body": f"第 {index} 条"}, via="m:" + front["id"])
    assert env.member(back)["skipped_since"] == 2
    await env.dispatch()
    taken = await env.take(back)
    assert "（另有 2 条发给你的 Agent 消息因限流未送达" in taken["prompt"]
    await env.ack(back, taken["lease_id"], "started")
    assert env.member(back)["skipped_since"] == 0


async def test_sixty_agent_turns_in_an_hour_pause_the_project(env, monkeypatch):
    from agent_nexus.projects import service as service_module
    monkeypatch.setattr(service_module, "STORM_LIMIT", (3, 3600))
    monkeypatch.setattr(service_module, "RECEIVE_LIMIT", (100, 600))
    project, members = await env.project("前端", "后端")
    front, back = members["前端"], members["后端"]
    for index in range(3):
        await env.service.call("member_send", {"to": ["后端"], "body": f"{index}"}, via="m:" + front["id"])
        await env.dispatch()
        taken = await env.take(back)
        await env.ack(back, taken["lease_id"], "started")
        await env.ack(back, taken["lease_id"], "ended")
    assert env.service.db.project(project["id"])["state"] == "paused"
    assert env.service.db.project(project["id"])["paused_reason"] == "storm"
    held = await env.service.call("member_send", {"to": ["后端"], "body": "暂停后"}, via="m:" + front["id"])
    assert held["queued"] == [] and held["skipped"][0]["reason"] == "paused"


async def test_owner_messages_are_not_rate_limited(env):
    project, members = await env.project("前端", "后端")
    for index in range(15):
        await env.send(project, f"{index}", "后端", members=members)
    assert env.member(members["后端"])["skipped_since"] == 0
    await env.dispatch()
    assert len((await env.take(members["后端"]))["message_ids"]) == 15


# -- the turn's answer --------------------------------------------------------------------------------------------------
async def test_the_answer_is_not_posted_after_a_project_send_to_the_owner_or_for_an_intro(env):
    project, members = await env.project("前端", "后端")
    back = members["后端"]
    await env.send(project, "问题", "后端", members=members)
    await env.dispatch()
    taken = await env.take(back)
    await env.ack(back, taken["lease_id"], "started")
    await env.service.call("member_send", {"to": ["owner"], "body": "结论在这里"}, via="m:" + back["id"])
    assert (await env.ack(back, taken["lease_id"], "ended", final_text="结论在这里"))["posted"] is False
    await env.send(project, "再来", "后端", members=members)
    await env.dispatch()
    taken = await env.take(back)
    await env.ack(back, taken["lease_id"], "started")
    assert (await env.ack(back, taken["lease_id"], "ended", final_text="已就绪。"))["posted"] is False
    assert env.service.db.messages(project["id"], kinds=("reply",)) == []


async def test_memory_requests_go_only_to_the_secretary(env):
    project, members = await env.project("前端", "后端", "秘书")
    settings = {"memory": {"member_id": members["秘书"]["id"], "every_messages": 10}}
    await env.service.call("update", {"project_id": project["id"], "settings": settings})
    await env.router.settle()
    for index in range(10):
        await env.service.call("send", {"project_id": project["id"], "body": f"{index}", "to": []})
    env.router.sweep()
    request = env.service.db.messages(project["id"], kinds=("memory_request",))[-1]
    assert env.states(request) == {"秘书": ("queued", None)}
    env.router.sweep()
    assert len(env.service.db.messages(project["id"], kinds=("memory_request",))) == 1   # one open request


# -- new sessions ------------------------------------------------------------------------------------------------------
async def test_a_new_member_session_opens_with_the_intro_turn_and_binds(env):
    project, _ = await env.project("前端")
    added = await env.service.call("member_add", {"project_id": project["id"], "device_id": "dev-b", "kind": "codex",
                                                  "name": "后端", "workdir": "/srv/api", "prompt": "负责后端"})
    member = added["member"]
    opened = env.devices["dev-b"].method_calls("agent_run_open")[-1]
    assert opened["origin"] == "project" and opened["origin_meta"]["intro"] is True
    assert opened["origin_meta"]["member_id"] == member["id"] and opened["workdir"] == "/srv/api"
    assert opened["prompt"].rstrip().endswith(brief.INTRO_ASK) and "你的职责：│ 负责后端" in opened["prompt"]
    assert opened["project"]["member_name"] == "后端" and opened["name"].startswith("member-")
    row = env.member(member)
    assert row["session_id"] is None and row["rid"] and row["handle"]
    bind = {"project_id": project["id"], "member_id": member["id"], "kind": "codex",
            "session_id": "0199aa10-2b3c-7d4e-8f50-6a7b8c9d0e1f", "rid": row["rid"], "handle": row["handle"],
            "state": "live"}
    assert await env.hub_call("dev-b", "project_bind", bind) == {"ok": True}
    assert env.member(member)["session_id"] == bind["session_id"]
    joined = env.service.db.messages(project["id"], kinds=("system",))[-1]
    assert joined["body"] == "@后端 已加入"
    assert (await env.hub_call("dev-a", "project_bind", bind))["code"] == "forbidden"


async def test_too_many_runs_on_open_leaves_the_member_pending(env):
    project, _ = await env.project("前端")
    env.devices["dev-b"].reply("agent_run_open", {"error": "这台设备上同时打开的对话已满", "code": "too_many_runs"})
    added = await env.service.call("member_add", {"project_id": project["id"], "device_id": "dev-b", "kind": "codex",
                                                  "name": "后端", "workdir": "/srv/api"})
    assert added["member"]["access"] == "pending" and added["member"]["access_reason"] == "too_many_runs"


async def test_a_device_without_agent_project_cannot_host_members(env):
    project, _ = await env.project("前端")
    env.connect("dev-c", features=("agents/1",))
    env.store.device_connected("dev-c", hostname="old", features=[], device=None)
    with pytest.raises(Exception) as excinfo:
        await env.service.call("member_add", {"project_id": project["id"], "device_id": "dev-c", "kind": "claude",
                                              "session_id": "s1", "name": "旧"})
    assert excinfo.value.code == "agents_remote_off"


# -- hub_call wiring ----------------------------------------------------------------------------------------------------
async def test_malformed_device_calls_are_routing_errors(env):
    await env.project("前端", "后端")
    with pytest.raises(RoutingError):
        await env.hub_call("dev-a", "project_take", {"job_id": "x", "project_id": "p_0a1b2c3d4e5f"})
    with pytest.raises(RoutingError):
        await env.hub_call("dev-a", "project_ack", {"lease_id": "pl_" + "a" * 20, "state": "waiting"})  # no what
    with pytest.raises(RoutingError):
        await env.hub_call("dev-a", "project_ack", {"lease_id": "pl_" + "a" * 20, "state": "started",
                                                    "final_text": "x"})


def test_the_wire_examples_pass_the_gateway_check_and_broken_ones_do_not():
    for op in ("project_take", "project_ack", "project_bind", "project_local"):
        for example in SCHEMA["ops"][op]["examples"]:
            check_project_wire(op, example["params"])
            broken = {**example["params"], "unexpected": True}
            with pytest.raises(RoutingError):
                check_project_wire(op, broken)


async def test_project_local_is_the_owner_s_service_with_errors_in_band(env):
    project, _ = await env.project("前端")
    listed = await env.hub_call("dev-a", "project_local", {"op": "list", "args": {}})
    assert [item["id"] for item in listed["projects"]] == [project["id"]]
    missing = await env.hub_call("dev-a", "project_local", {"op": "get", "args": {"project_id": "p_000000000000"}})
    assert missing["code"] == "not_found" and missing["status"] == 404 and missing["error"]


async def test_api_runs_reach_the_project_tools_by_their_handle(env):
    _project, members = await env.project("前端", "后端")
    front = env.member(members["前端"])
    env.store.put_handle(front["handle"], "dev-a", "w", meta={"kind": "claude", "console_run": True})
    sent = await env.hub_call("dev-a", "agent_project_send", {"workspace_id": front["handle"], "to": ["后端"],
                                                              "body": "接口改好了"})
    assert sent["queued"] == ["后端"] and sent["hop"] == 1
    read = await env.hub_call("dev-a", "agent_project_read", {"workspace_id": front["handle"], "what": "info"})
    assert read["you"]["name"] == "前端"
    # another device presenting the handle, an unknown handle, or a handle that is not a console run's
    assert (await env.hub_call("dev-b", "agent_project_send", {"workspace_id": front["handle"], "to": ["后端"],
                                                               "body": "x"}))["code"] == "not_member"
    assert (await env.hub_call("dev-a", "agent_project_read", {"workspace_id": "f" * 32, "what": "info"}))["code"] \
        == "not_member"
    env.store.put_handle("e" * 32, "dev-a", "w", meta={"kind": "claude"})
    env.service.db.update_member(front["id"], handle="e" * 32)
    assert (await env.hub_call("dev-a", "agent_project_read", {"workspace_id": "e" * 32, "what": "info"}))["code"] \
        == "not_member"


def test_without_a_mailbox_there_are_no_projects(tmp_path):
    store = GatewayStore(tmp_path / "g.sqlite3")
    gateway = Gateway(Hub(), store, mailbox={"enabled": False})
    assert gateway.projects is None and gateway.project_router is None
    store.close()


def test_the_gateway_announces_projects_only_with_the_service():
    from agent_nexus.features import gateway_anx
    assert "projects/1" in gateway_anx("g")["features"]
    assert "projects/1" not in gateway_anx("g", projects=False)["features"]


# -- review fixes: pause / archive during a lease, lost acks, the take-time turn, a locked device ------------------------
async def test_a_failed_or_run_out_lease_while_paused_is_held_and_resume_without_delivery_skips_it(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    first = await env.send(project, "改接口", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    await env.service.call("update", {"project_id": project["id"], "state": "paused"})
    await env.ack(backend, taken["lease_id"], "failed", error="busy")
    assert env.states(first) == {"后端": ("held", None)}
    assert env.member(backend)["turn_lease"] is None
    await env.service.call("update", {"project_id": project["id"], "state": "active", "deliver_held": False})
    assert env.states(first)["后端"][0] == "skipped"

    second = await env.send(project, "再改", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    await env.service.call("update", {"project_id": project["id"], "state": "paused"})
    env.advance(delivery.LEASE_S + 1)
    await env.dispatch()
    assert env.states(second) == {"后端": ("held", None)}
    await env.service.call("update", {"project_id": project["id"], "state": "active", "deliver_held": False})
    assert env.states(second)["后端"][0] == "skipped"


async def test_a_lease_that_fails_after_the_archive_is_skipped(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "改接口", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    await env.service.call("update", {"project_id": project["id"], "state": "archived"})
    await env.ack(backend, taken["lease_id"], "failed", error="busy")
    assert env.states(message) == {"后端": ("skipped", "archived")}


async def test_the_member_is_in_the_turn_from_the_take_on(env):
    project, members = await env.project("前端", "后端")
    front = env.member(members["前端"])
    env.store.put_handle(front["handle"], "dev-a", "w", meta={"kind": "claude", "console_run": True})
    await env.send(project, "看下登录页", "前端", members=members)
    await env.dispatch()
    taken = await env.take(front)
    assert env.member(front)["turn_lease"] == taken["lease_id"] and env.member(front)["turn_hop"] == 0
    # project_send before the started ack lands: the turn's hop and lease
    sent = await env.hub_call("dev-a", "agent_project_send", {"workspace_id": front["handle"], "to": ["owner"],
                                                              "body": "我先看看"})
    assert sent["hop"] == 1
    assert env.service.db.messages(project["id"])[-1]["meta"].get("lease") == taken["lease_id"]
    await env.ack(front, taken["lease_id"], "started")
    ended = await env.ack(front, taken["lease_id"], "ended", final_text="看完了")
    assert ended == {"ok": True, "posted": False}                          # it already wrote to the owner
    # a failed turn clears it again
    await env.send(project, "再看", "前端", members=members)
    await env.dispatch()
    again = await env.take(front)
    await env.ack(front, again["lease_id"], "failed", error="busy")
    assert env.member(front)["turn_lease"] is None


async def test_an_offline_device_keeps_its_lease_and_its_late_started_ack_counts(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "改接口", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    env.disconnect("dev-b")                     # the started ack cannot reach the gateway
    env.advance(delivery.LEASE_S * 3)
    await env.dispatch()
    assert env.states(message) == {"后端": ("leased", None)}
    env.connect("dev-b")
    env.router.device_online("dev-b")
    await env.router.settle()
    await env.dispatch()
    assert env.states(message) == {"后端": ("leased", None)}             # another lease time to retry in
    assert await env.ack(backend, taken["lease_id"], "started") == {"ok": True}
    assert env.states(message) == {"后端": ("taken", None)}
    assert len(env.notices("dev-b")) == 1                                 # never told twice


async def test_turns_whose_ended_was_lost_are_forgotten_when_the_device_says_so(env):
    project, members = await env.project("一", "二", "三", "四", device="dev-a")
    leases = {}
    for name in ("一", "二", "三"):
        await env.send(project, "做事", name, members=members)
        await env.dispatch()
        taken = await env.take(members[name])
        await env.ack(members[name], taken["lease_id"], "started")
        leases[name] = taken["lease_id"]
    message = await env.send(project, "做事", "四", members=members)
    await env.dispatch()
    assert env.states(message) == {"四": ("queued", None)}                  # three turns on dev-a
    # the device manager restarted: it reconnects and runs no project turn; 二 says it still runs its turn
    device = env.devices["dev-a"]
    answers = {members["一"]["id"]: None, members["二"]["id"]: leases["二"], members["三"]["id"]: None}
    original = device.call

    async def call(method, params):
        if method == "agent_project_notice" and params["type"] == "refresh" and params["member_id"] in answers:
            device.calls.append((method, params))
            answer = {"accepted": True, "state": "refreshed", "turn": answers[params["member_id"]]}
            assert_valid("/ops/agent_project_notice/result", answer)
            return answer
        return await original(method, params)

    device.call = call
    env.router.device_online("dev-a")
    await env.router.settle()
    await env.dispatch()
    assert env.member(members["一"])["turn_lease"] is None and env.member(members["三"])["turn_lease"] is None
    assert env.member(members["二"])["turn_lease"] == leases["二"]
    assert env.states(message) == {"四": ("notified", None)}
    # an older device that does not say keeps the turn
    device.call = original
    env.router.device_online("dev-a")
    await env.router.settle()
    assert env.member(members["二"])["turn_lease"] == leases["二"]


async def test_restart_needed_fails_the_turn_and_says_so_on_the_card(env):
    project, members = await env.project("前端", "后端")
    backend = members["后端"]
    message = await env.send(project, "改接口", "后端", members=members)
    await env.dispatch()
    taken = await env.take(backend)
    await env.ack(backend, taken["lease_id"], "failed", error="restart_needed")
    assert env.states(message) == {"后端": ("queued", "restart_needed")}
    row = env.member(backend)
    assert (row["access"], row["access_reason"]) == ("pending", "restart_needed")


async def test_a_locked_device_reads_projects_but_does_not_act_as_the_owner_or_send(env):
    project, members = await env.project("前端", "后端")
    front = env.member(members["前端"])
    env.store.put_handle(front["handle"], "dev-a", "w", meta={"kind": "claude", "console_run": True})
    env.devices["dev-a"].locked = True
    listed = await env.hub_call("dev-a", "project_local", {"op": "list", "args": {}})
    assert [item["id"] for item in listed["projects"]] == [project["id"]]
    refused = await env.hub_call("dev-a", "project_local", {"op": "send", "args": {
        "project_id": project["id"], "body": "x", "to": ["m:" + members["后端"]["id"]]}})
    assert refused["code"] == "locked" and refused["status"] == 423
    for op in ("member_add", "update", "doc_put"):
        assert (await env.hub_call("dev-a", "project_local", {"op": op, "args": {}}))["code"] == "locked"
    sent = await env.hub_call("dev-a", "agent_project_send", {"workspace_id": front["handle"], "to": ["后端"],
                                                              "body": "x"})
    assert sent["code"] == "locked"
    read = await env.hub_call("dev-a", "agent_project_read", {"workspace_id": front["handle"], "what": "info"})
    assert read["you"]["name"] == "前端"
    assert env.service.db.messages(project["id"], kinds=("message",)) == []


async def test_project_model_edit_is_persisted_on_the_gateway_and_used_on_next_delivery(env):
    from agent_nexus.projects import ProjectError

    project, _ = await env.project()
    args = {"project_id": project["id"]}
    directory = (await env.service.call("dir_add", {**args, "device_id": "dev-a", "path": "/srv/selected"}))["dir"]
    member = (await env.service.call("member_add", {**args, "device_id": "dev-b", "kind": "codex",
        "name": "模型测试", "dir_id": directory["id"], "model": "first-model"}))["member"]
    opening = env.devices["dev-b"].method_calls("agent_run_open")[-1]
    assert opening["model"] == "first-model"
    assert opening["context"] == {"mode": "gateway", "device": "dev-a", "workdir": "/srv/selected"}
    member_args = {**args, "member_id": member["id"]}
    edited = (await env.service.call("member_update", {**member_args, "model": "next-model"}))["member"]
    assert edited["model"] == "next-model" and edited["device_id"] == "dev-b" and edited["dir_id"] == directory["id"]
    with pytest.raises(ProjectError) as refused:
        await env.service.call("member_update", {**member_args, "device_id": "dev-a"})
    assert refused.value.code == "member_binding_locked"
    with pytest.raises(ProjectError) as refused:
        await env.service.call("member_add", {**args, "device_id": "peer." + "a" * 64,
                                              "kind": "codex", "name": "禁止"} )
    assert refused.value.code == "unsupported_network"
    await env.send(project, "use the edited model", "模型测试", members={"模型测试": edited})
    await env.dispatch()
    taken = await env.take(edited)
    assert taken["snapshot"]["runtime"] == {"model": "next-model"}

async def test_api_project_members_pass_exact_provider_model_kind(env):
    project, _ = await env.project()
    added = (await env.service.call("member_add", {"project_id": project["id"], "device_id": "dev-b",
        "kind": "api:gw." + "a" * 32 + "/test-model", "name": "API成员"}))["member"]
    assert added["kind"] == "api:gw." + "a" * 32 + "/test-model"
    assert env.devices["dev-b"].method_calls("agent_run_open")[-1]["kind"] == added["kind"]


async def test_project_preset_is_gateway_owned_and_no_old_runner_fallback(env):
    from agent_nexus.features import PROMPT_LIBRARY
    from agent_nexus.projects import ProjectError

    book = env.gateway.prompt_book.read(initialize=True)
    env.gateway.prompt_book.save({"revision": book["revision"], "digest": book["digest"], "authority": book["authority"],
        "doc": {"version": 1, "fragments": [{"id": "role", "text": "fixture role"}],
                "presets": [{"id": "worker", "name": "Worker"}]}})
    project, members = await env.project("老版本")
    base = {"project_id": project["id"], "device_id": "dev-b", "kind": "codex", "model": "test-model"}
    with pytest.raises(ProjectError) as refused:
        await env.service.call("member_add", {**base, "name": "错预设", "preset": "no-such"})
    assert refused.value.code == "prompt_preset_missing"
    result = await env.service.call("member_add", {**base, "name": "需要升级", "preset": "worker"})
    assert result["member"]["access_reason"] == "prompt_library_unsupported"
    assert not env.devices["dev-b"].method_calls("agent_run_open")
    env.devices["dev-b"].features |= frozenset({PROMPT_LIBRARY})
    result = await env.service.call("member_update", {"project_id": project["id"], "member_id": result["member"]["id"], "retry": True})
    assert result["member"]["preset"] == "worker"
    opened = env.devices["dev-b"].method_calls("agent_run_open")[-1]
    assert opened["preset"] == "worker" and opened["project"]["runtime"]["preset"] == "worker"
    assert "fixture role" not in str(opened["project"].get("runtime"))  # ID, not expanded text, crosses the project wire
