import asyncio

import pytest

from agent_nexus.supervisor_accounts_caller import OwnerAccountCaller
from agent_nexus.supervisor_pipe import WorkerUnavailable


class FixtureOwner:
    def __init__(self):
        self.calls = []
        self.revision = "epoch-1"
        self.arrived = asyncio.Event()
        self.resume = asyncio.Event()

    async def plugins(self, op, **args):
        self.calls.append((op, args))
        if op == "accounts_state":
            return {"status": 200, "body": {"revision": self.revision, "accounts": {"mcp": "fixture-user"}}}
        if op == "active_session_changed":
            assert args == {}
            return {"status": 200, "body": {"outcome": "committed"}}
        if args["expected_revision"] != self.revision:
            return {"status": 409, "body": {"revision": self.revision, "outcome": "refused", "services": []}}
        if args["changes"].get("terminal") == "disconnect":
            raise WorkerUnavailable("fixture disconnected")
        if args["changes"].get("terminal") == "pause":
            self.arrived.set()
            await self.resume.wait()
        self.revision = "epoch-2"
        return {"status": 207, "body": {"revision": self.revision, "outcome": "partial",
                    "services": [{"name": "one", "outcome": "restarted"}, {"name": "two", "outcome": "failed"}]}}


@pytest.mark.asyncio
async def test_off_revision_and_partial_keep_owner_contract():
    owner = FixtureOwner()
    assert (await OwnerAccountCaller(owner).accounts_state())["status"] == 503
    assert not owner.calls
    caller = OwnerAccountCaller(owner, capable=True)
    state = await caller.accounts_state()
    assert state["body"]["revision"] == "epoch-1"
    assert (await caller.accounts_apply("wrong", {"mcp": "fixture-next"}))["body"]["outcome"] == "refused"
    outcome = await caller.accounts_apply("epoch-1", {"mcp": "fixture-next"})
    assert outcome["status"] == 207 and outcome["body"]["outcome"] == "partial"
    assert [row["outcome"] for row in outcome["body"]["services"]] == ["restarted", "failed"]
    assert len(owner.calls) == 3
    assert (await caller.accounts_apply("epoch-2", {"uid": "bogus"}))["status"] == 400
    assert len(owner.calls) == 3
    assert (await caller.active_session_changed())["status"] == 200
    assert owner.calls[-1] == ("active_session_changed", {})


@pytest.mark.asyncio
async def test_disconnect_and_closed_window_do_not_replay_or_falsely_confirm():
    owner = FixtureOwner()
    caller = OwnerAccountCaller(owner, capable=True)
    assert (await caller.accounts_apply("epoch-1", {"terminal": "disconnect"}))["body"]["outcome"] == "unconfirmed"
    task = asyncio.create_task(caller.accounts_apply("epoch-1", {"terminal": "pause"}))
    await asyncio.wait_for(owner.arrived.wait(), 1)
    caller.close()
    owner.resume.set()
    assert (await task)["body"]["outcome"] == "unconfirmed"
    assert len(owner.calls) == 2 and owner.revision == "epoch-2"  # Owner was not cancelled.
    assert (await caller.active_session_changed())["status"] == 503
    assert len(owner.calls) == 2
