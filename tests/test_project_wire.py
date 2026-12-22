"""The projects wire contract (docs/projects.md §4.0, §4.2; slice S0): ``schemas/project-wire.v1.json``.

The schema is the one place the gateway (S2) and the device (S3) agree on; this module checks that it is a valid
Draft 2020-12 document, that every op's examples pass their own schemas, that the id formats match the code that
makes them, and that what §4.2 forbids is refused. S2 / S3 tests build their requests from the same examples
(``ops[op]["examples"]``; :func:`validator` here shows how to resolve the ``#/$defs`` references)."""
from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "schemas" / "project-wire.v1.json"
SCHEMA = json.loads(PATH.read_text(encoding="utf-8"))
OPS = SCHEMA["ops"]
REGISTRY = Registry().with_resource(SCHEMA["$id"], Resource.from_contents(SCHEMA))

#: §4.2: gateway -> device (peer.call) and device -> gateway (hub_call) ops the contract freezes.
GATEWAY_TO_DEVICE = {"agent_project_join", "agent_project_leave", "agent_project_notice", "agent_run_open"}
DEVICE_TO_GATEWAY = {"project_take", "project_ack", "project_bind", "project_local"}
SNAPSHOT_KEYS = {"id", "name", "rev", "prompt", "member_id", "member_name", "member_prompt", "full", "fallback",
                 "dirs", "members"}
PRIVATE = ("_remote", "via", "auto_approve")


def validator(pointer: str) -> Draft202012Validator:
    """A validator for the subschema at ``pointer`` (``/ops/project_take/params``, ``/$defs/snapshot``...)."""
    return Draft202012Validator({"$ref": f"{SCHEMA['$id']}#{pointer}"}, registry=REGISTRY)


def valid(pointer: str, value) -> bool:
    return validator(pointer).is_valid(value)


def error_validator(op: str) -> Draft202012Validator:
    spec = OPS[op]
    schema = copy.deepcopy(SCHEMA["$defs"]["error"])
    if not spec.get("errors_open"):
        schema["properties"]["code"] = {"enum": sorted(spec["errors"])}
    return Draft202012Validator(schema)


def examples():
    for op, spec in OPS.items():
        for index, example in enumerate(spec["examples"]):
            yield pytest.param(op, example, id=f"{op}[{index}]")


def snapshot(**changes) -> dict:
    base = copy.deepcopy(OPS["agent_project_join"]["examples"][0]["params"]["project"])
    base.update(changes)
    return base


# -- the document -------------------------------------------------------------------------------------------------
def test_schema_is_valid_draft_2020_12():
    Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["$id"] == "urn:agent-nexus:schema:project-wire:v1"
    for op, spec in OPS.items():
        for part in ("params", "result"):
            Draft202012Validator.check_schema(spec[part])
            validator(f"/ops/{op}/{part}")  # the references resolve
        Draft202012Validator.check_schema(SCHEMA["$defs"]["snapshot"])


def test_every_reference_resolves():
    refs = re.findall(r'"\$ref":\s*"([^"]+)"', PATH.read_text(encoding="utf-8"))
    assert refs
    for ref in refs:
        assert ref.startswith("#/$defs/"), ref
        assert ref.removeprefix("#/$defs/") in SCHEMA["$defs"], ref


def test_ops_cover_section_4_2():
    assert set(OPS) == GATEWAY_TO_DEVICE | DEVICE_TO_GATEWAY
    for op in GATEWAY_TO_DEVICE:
        assert (OPS[op]["direction"], OPS[op]["transport"]) == ("gateway->device", "peer.call"), op
        assert OPS[op]["timeout_s"] > 0
    for op in DEVICE_TO_GATEWAY:
        assert (OPS[op]["direction"], OPS[op]["transport"]) == ("device->gateway", "hub_call"), op
    assert SCHEMA["x-anx-features"] == {"gateway": "projects/1", "device": "agent_project/1"}
    assert set(SCHEMA["x-anx-delegated-ops"]["ops"]) == {"agent_project_send", "agent_project_read",
                                                         "agent_project_doc_write"}
    assert SCHEMA["x-anx-private-fields"]["fields"] == list(PRIVATE)


def test_constants_match_the_design():
    c = SCHEMA["x-anx-constants"]
    assert c["lease_s"] == 5 * 60 and c["retell_after_s"] == 120 and c["notice_timeout_s"] == 30
    assert c["notice_retry_s"] == [30, 120, 600, 1800] and c["delivery_expire_s"] == 24 * 3600
    assert c["device_project_turns"] == 3 and c["max_hop"] == 6 and c["waiting_ack_min_interval_s"] == 5
    assert c["final_text_max_bytes"] == 16 * 1024 and c["turn_prompt_max_chars"] == 30000
    assert c["member_backlog"] == 50 and c["max_members"] == 24 and c["max_dirs"] == 64
    assert OPS["project_take"]["result"]["oneOf"][0]["properties"]["hop"]["maximum"] == c["max_hop"]
    assert SCHEMA["$defs"]["snapshot"]["properties"]["members"]["maxItems"] == c["max_members"] - 1
    assert SCHEMA["$defs"]["snapshot"]["properties"]["dirs"]["maxItems"] == c["max_dirs"]


def test_snapshot_has_exactly_the_section_4_2_keys():
    snap = SCHEMA["$defs"]["snapshot"]
    assert set(snap["required"]) == SNAPSHOT_KEYS
    assert set(snap["properties"]) == SNAPSHOT_KEYS | {"runtime"}
    assert valid("/$defs/snapshot", snapshot(runtime={"model": "model-v1", "preset": "default"}))
    assert not valid("/$defs/snapshot", snapshot(runtime={"model": "model-v1", "auto_approve": True}))
    assert snap["additionalProperties"] is False


# -- examples ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("op", "example"), list(examples()))
def test_example_matches_its_op(op, example):
    assert example.get("title")
    params_errors = sorted(validator(f"/ops/{op}/params").iter_errors(example["params"]), key=str)
    assert not params_errors, [e.message for e in params_errors]
    result = example["result"]
    if "error" in result:
        errors = list(error_validator(op).iter_errors(result))
        assert not errors, [e.message for e in errors]
        assert result["code"] in OPS[op]["errors"]
    else:
        assert "code" not in result
        errors = sorted(validator(f"/ops/{op}/result").iter_errors(result), key=str)
        assert not errors, [e.message for e in errors]


@pytest.mark.parametrize("op", sorted(OPS))
def test_each_op_shows_success_and_failure(op):
    results = [example["result"] for example in OPS[op]["examples"]]
    assert any("error" not in r for r in results), op
    assert any("error" in r for r in results), op
    assert OPS[op]["errors"], op


def test_examples_carry_no_private_fields():
    def walk(value):
        if isinstance(value, dict):
            for key, inner in value.items():
                assert key not in PRIVATE
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)
    for op in GATEWAY_TO_DEVICE:  # (project_take's result has a real auto_approve: the gateway's setting)
        walk([example["params"] for example in OPS[op]["examples"]])


def test_examples_pass_the_scrub_check():
    from scripts import scrub_check
    assert not scrub_check.main(["--root", str(ROOT), str(PATH), str(Path(__file__).resolve())])


# -- formats agree with the code that makes the values -----------------------------------------------------------
def test_ids_match_their_generators():
    import secrets
    import time

    from agent_nexus.agents import registry, tmpdirs
    from agent_nexus.agents.api import config
    from agent_nexus.mailbox import ulid

    assert valid("/$defs/message_id", ulid(time.time()))
    assert valid("/$defs/handle", uuid.uuid4().hex)
    assert valid("/$defs/rid", uuid.uuid4().hex[:12])
    assert valid("/$defs/project_id", "p_" + secrets.token_hex(6))
    assert valid("/$defs/member_id", "m_" + secrets.token_hex(6))
    assert valid("/$defs/job_id", "pj_" + secrets.token_hex(10))
    assert valid("/$defs/lease_id", "pl_" + secrets.token_hex(10))
    assert SCHEMA["$defs"]["rid"]["pattern"] == "^" + tmpdirs._RID.pattern + "$"
    kind = SCHEMA["$defs"]["kind"]["pattern"]
    assert registry._KIND.pattern in kind
    local_provider = "p" + "_" * 31
    managed_provider = "gw." + "f" * 32
    model = "org/model-v1"
    generated = [config.kind_of(provider, model) for provider in (local_provider, managed_provider)]
    assert [config.parse_kind(item) for item in generated] == [(local_provider, model), (managed_provider, model)]
    for good in ("claude", "codex", "dsh", "gemini", "api:openrouter", *generated):
        assert valid("/$defs/kind", good), good
    for bad in ("Claude", "api:", "api:Bad", "api:openrouter/a b", "x" * 40):
        assert not valid("/$defs/kind", bad), bad


def test_permission_values_are_the_registrys():
    from agent_nexus.agents.registry import PERMISSION_MODES
    assert set(SCHEMA["$defs"]["permission"]["enum"]) <= set(PERMISSION_MODES)
    assert "readonly" not in SCHEMA["$defs"]["fallback"]["enum"]


@pytest.mark.parametrize("name", ["后端", "前端2", "qa.bot", "a-b_c", "所有人们"])
def test_member_names_accepted(name):
    assert valid("/$defs/member_name", name)


@pytest.mark.parametrize("name", ["", "all", "ALL", "所有人", "owner", "Owner", "主人", "a b", "@后端", "x" * 33])
def test_member_names_refused(name):
    assert not valid("/$defs/member_name", name)


# -- what §4.2 forbids --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("op", ["agent_project_join", "agent_project_notice", "agent_run_open"])
@pytest.mark.parametrize("field", PRIVATE)
def test_private_fields_are_not_part_of_gateway_calls(op, field):
    params = copy.deepcopy(OPS[op]["examples"][0]["params"])
    assert valid(f"/ops/{op}/params", params)
    params[field] = True
    assert not valid(f"/ops/{op}/params", params)


def test_snapshot_forced_to_full_false_is_still_valid():
    # remote_handlers(allow_full=lambda: False) rewrites project.full / snapshot.full (S3)
    for op, key in (("agent_project_join", "project"), ("agent_run_open", "project")):
        params = copy.deepcopy(OPS[op]["examples"][0]["params"])
        params[key]["full"] = False
        assert valid(f"/ops/{op}/params", params)
    notice = copy.deepcopy(OPS["agent_project_notice"]["examples"][2]["params"])
    notice["snapshot"]["full"] = False
    assert valid("/ops/agent_project_notice/params", notice)


def test_snapshot_rejects_unknown_and_missing_keys():
    assert valid("/$defs/snapshot", snapshot())
    assert not valid("/$defs/snapshot", snapshot(permission="full"))
    for key in SNAPSHOT_KEYS:
        broken = snapshot()
        del broken[key]
        assert not valid("/$defs/snapshot", broken), key
    assert not valid("/$defs/snapshot", snapshot(fallback="full"))
    assert not valid("/$defs/snapshot", snapshot(member_name="all"))


def test_calls_name_a_session():
    join = copy.deepcopy(OPS["agent_project_join"]["examples"][0]["params"])
    del join["session_id"]
    assert not valid("/ops/agent_project_join/params", join)
    join["rid"] = "a1b2c3d4e5f6"
    assert valid("/ops/agent_project_join/params", join)
    leave = {"kind": "claude", "project_id": "p_0a1b2c3d4e5f"}
    assert not valid("/ops/agent_project_leave/params", leave)
    notice = copy.deepcopy(OPS["agent_project_notice"]["examples"][0]["params"])
    for key in ("session_id", "rid"):
        del notice[key]
    assert valid("/ops/agent_project_notice/params", notice)  # the handle alone finds the run
    del notice["handle"]
    assert not valid("/ops/agent_project_notice/params", notice)


def test_notice_types():
    deliver = copy.deepcopy(OPS["agent_project_notice"]["examples"][0]["params"])
    refresh = copy.deepcopy(OPS["agent_project_notice"]["examples"][2]["params"])
    assert not valid("/ops/agent_project_notice/params", {k: v for k, v in deliver.items() if k != "job_id"})
    assert not valid("/ops/agent_project_notice/params", {**deliver, "snapshot": refresh["snapshot"]})
    assert not valid("/ops/agent_project_notice/params", {k: v for k, v in refresh.items() if k != "snapshot"})
    assert not valid("/ops/agent_project_notice/params", {**refresh, "job_id": deliver["job_id"]})
    assert not valid("/ops/agent_project_notice/params", {**deliver, "type": "wake"})


def test_run_open_needs_the_project_turn():
    params = copy.deepcopy(OPS["agent_run_open"]["examples"][0]["params"])
    for key in ("project", "prompt", "origin", "origin_meta"):
        broken = {k: v for k, v in params.items() if k != key}
        assert not valid("/ops/agent_run_open/params", broken), key
    assert not valid("/ops/agent_run_open/params", {**params, "origin": "mail"})
    assert not valid("/ops/agent_run_open/params", {**params, "origin_meta": {"intro": False}})
    assert not valid("/ops/agent_run_open/params", {**params, "prompt": ""})
    # permission is agent_run_open's own param: allowed, and ignored by the device when project is set
    assert valid("/ops/agent_run_open/params", {**params, "permission": "full"})


def test_take_permission_and_auto_approve_go_together():
    ok = copy.deepcopy(OPS["project_take"]["examples"][0]["result"])
    assert valid("/ops/project_take/result", ok)
    assert not valid("/ops/project_take/result", {**ok, "auto_approve": False})
    assert not valid("/ops/project_take/result", {**ok, "permission": "ask"})
    assert valid("/ops/project_take/result", {**ok, "permission": "edits", "auto_approve": False})
    assert not valid("/ops/project_take/result", {**ok, "permission": "readonly", "auto_approve": False})
    assert not valid("/ops/project_take/result", {**ok, "hop": 7})
    assert not valid("/ops/project_take/result", {**ok, "message_ids": []})
    assert not valid("/ops/project_take/result", {**ok, "prompt": None})
    assert not valid("/ops/project_take/result", {"prompt": None, "lease_id": ok["lease_id"]})
    assert valid("/ops/project_take/result", {"prompt": None})


def test_take_params():
    params = copy.deepcopy(OPS["project_take"]["examples"][0]["params"])
    for key in ("job_id", "project_id", "member_id", "fresh", "snapshot_rev"):
        assert not valid("/ops/project_take/params", {k: v for k, v in params.items() if k != key}), key
    assert valid("/ops/project_take/params", {**params, "rid": None})
    assert not valid("/ops/project_take/params", {**params, "snapshot_rev": 0})
    assert not valid("/ops/project_take/params", {**params, "job_id": "w_0123456789abcdef0123"})  # a mail job


@pytest.mark.parametrize(("params", "ok"), [
    ({"state": "started"}, True),
    ({"state": "started", "final_text": "x"}, False),
    ({"state": "failed"}, False),
    ({"state": "failed", "error": "too_many_runs"}, True),
    ({"state": "waiting"}, False),
    ({"state": "waiting", "what": "question"}, True),
    ({"state": "waiting", "what": "tool"}, False),
    ({"state": "started", "what": "approval"}, False),
    ({"state": "ended"}, True),
    ({"state": "ended", "final_text": ""}, True),
    ({"state": "ended", "final_text": "x" * 16385}, False),
    ({"state": "ended", "error": "x"}, False),
    ({"state": "done"}, False),
])
def test_ack_states(params, ok):
    assert valid("/ops/project_ack/params", {"lease_id": "pl_aaaaaaaaaaaaaaaaaaaa", **params}) is ok


def test_bind_states():
    live = copy.deepcopy(OPS["project_bind"]["examples"][0]["params"])
    forked = copy.deepcopy(OPS["project_bind"]["examples"][1]["params"])
    gone = copy.deepcopy(OPS["project_bind"]["examples"][2]["params"])
    assert not valid("/ops/project_bind/params", {k: v for k, v in forked.items() if k != "old_session_id"})
    assert not valid("/ops/project_bind/params", {**live, "old_session_id": forked["old_session_id"]})
    assert not valid("/ops/project_bind/params", {**live, "rid": None})  # a live session has a run
    assert valid("/ops/project_bind/params", {**live, "handle": None})
    assert valid("/ops/project_bind/params", gone)
    assert not valid("/ops/project_bind/params", {**gone, "state": "closed"})


def test_join_result_access_values():
    result = copy.deepcopy(OPS["agent_project_join"]["examples"][0]["result"])
    for access in ("full", "ask", "edits", "pending", "refused"):
        assert valid("/ops/agent_project_join/result", {**result, "access": access})
    assert not valid("/ops/agent_project_join/result", {**result, "access": "readonly"})
    assert not valid("/ops/agent_project_join/result", {**result, "reason": "because"})
    assert not valid("/ops/agent_project_join/result", {k: v for k, v in result.items() if k != "handle"})


def test_error_envelope():
    check = error_validator("project_take")
    assert check.is_valid({"error": "项目已暂停", "code": "paused"})
    assert not check.is_valid({"code": "paused"})
    assert not check.is_valid({"error": "x", "code": "storm"})
    assert error_validator("agent_run_open").is_valid({"error": "x", "code": "bad_model"})  # errors_open


def test_schema_ships_with_the_gateway():
    from scripts.build_release import release_files
    assert "schemas/project-wire.v1.json" in {name for _, name in release_files("gateway")}
