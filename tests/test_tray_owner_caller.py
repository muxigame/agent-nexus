from types import SimpleNamespace
import asyncio

import pytest

from agent_nexus.tray_owner import TrayOwnerControl, TrayOwnerError


@pytest.mark.asyncio
async def test_tray_worker_uses_cached_and_async_owner_without_takeover():
    called = []
    rows = [{"name": "sample", "status": "running"}]

    async def act(action, name, options):
        called.append((action, name, options))
        return {"message": "owner acknowledged"}

    adapter = TrayOwnerControl(SimpleNamespace(cached=lambda: rows, act=act), asyncio.get_running_loop())
    cached = adapter.cached()
    cached[0]["status"] = "changed"
    assert rows[0]["status"] == "running"
    assert await asyncio.to_thread(adapter.action, "restart", "sample") == "owner acknowledged"
    assert called == [("restart", "sample", {"takeover": False})]
    with pytest.raises(TrayOwnerError):
        adapter.action("stop", "sample")
    assert len(called) == 1


@pytest.mark.asyncio
async def test_tray_timeout_does_not_cancel_repeat_or_call_unavailable_owner():
    responses = []
    ready = True

    async def act(action, name, options):
        await asyncio.sleep(.08)
        responses.append((action, name, options))
        return {"message": "finished late"}

    adapter = TrayOwnerControl(SimpleNamespace(cached=lambda: [] if ready else None, act=act),
                               asyncio.get_running_loop(), timeout=.02)
    with pytest.raises(TrayOwnerError):
        await asyncio.to_thread(adapter.action, "start", "sample")
    await asyncio.sleep(.15)
    assert responses == [("start", "sample", {})]
    ready = False
    assert adapter.cached() is None
    with pytest.raises(TrayOwnerError):
        await asyncio.to_thread(adapter.action, "stop", "sample")
    assert len(responses) == 1


def test_tray_controller_source_does_not_create_second_supervisor():
    # Use real Tray methods without constructing its icon or touching the desktop.
    pytest.importorskip("pystray")
    from agent_nexus.tray import Tray

    def forbidden(*_args):
        pytest.fail("must not use legacy supervisor in owner mode")

    tray = object.__new__(Tray)
    tray.sup = SimpleNamespace(snapshots=forbidden, start=forbidden, tick=forbidden, rescan=forbidden)
    tray._owner = SimpleNamespace(cached=lambda: None,
                                  action=lambda *args: (_ for _ in ()).throw(TrayOwnerError("offline")))
    tray._notify = []
    notices = tray._notify
    tray._notify = notices.append
    tray.refresh = lambda **kwargs: None
    assert tray._service_rows() == []
    assert tray._owner_unavailable
    tray._perform("sample", "start")
    tray._rescan()
    assert notices == ["sample: offline"]
    tray._owner = None
    tray.sup = SimpleNamespace(snapshots=lambda: [{"name": "sample"}],
                               start=lambda name: "legacy " + name, tick=lambda: None)
    assert tray._service_rows() == [{"name": "sample"}]
    tray._perform("sample", "start")
    assert notices[-1] == "legacy sample"
