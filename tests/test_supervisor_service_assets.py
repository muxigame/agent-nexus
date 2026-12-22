import pytest
from starlette.requests import Request

from agent_nexus.registry import load_manager_config
from agent_nexus.supervisor_pipe import WorkerUnavailable
from agent_nexus.web import build_app


@pytest.mark.asyncio
async def test_owner_log_stream_ends_with_its_generation_and_never_replays(tmp_path):
    from types import SimpleNamespace

    path = tmp_path / "only-fixture.log"
    path.write_text("initial synthetic line\n")
    calls = []

    class Control:
        online = True
        generation = object()
        async def asset(self, name, kind, source):
            calls.append((name, kind, source))
            if not self.online:
                raise WorkerUnavailable("fixture closed")
            generation = self.generation
            return {"status": 200, "path": str(path)}, lambda: (
                self.online and generation is self.generation)

    def endpoint_for(app, suffix):
        return next(route.endpoint for route in app.app.routes
                    if route.path == "/api/services/{name}/logs" + suffix)

    control = Control()
    cfg = load_manager_config(tmp_path)
    # No in-process supervisor or spec lookup exists.
    app = build_app(SimpleNamespace(cfg=cfg), supervisor_control=control)
    request = Request({"type": "http", "path_params": {"name": "fixture"}, "query_string": b""})
    stream = await endpoint_for(app, "/stream")(request)
    assert "initial synthetic line" in await anext(stream.body_iterator)
    control.generation = object()
    path.write_text("must not appear in the old stream\n")
    with pytest.raises(StopAsyncIteration):
        await anext(stream.body_iterator)
    assert calls == [("fixture", "log", "stdout")]
    control.online = False
    rejected = await endpoint_for(app, "")(request)
    assert rejected.status_code == 503
    assert calls == [("fixture", "log", "stdout")] * 2

    # The legacy/default code path remains independent of the control plane.
    legacy = build_app(SimpleNamespace(cfg=cfg, log_path=lambda *_: path))
    reply = await endpoint_for(legacy, "")(request)
    assert reply.status_code == 200
    assert b"must not appear" in reply.body
