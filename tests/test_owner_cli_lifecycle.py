import asyncio
import socket

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_nexus.owner_cli_lifecycle import OwnerModePrerequisites, OwnerTrayLifecycle
from agent_nexus.tray_owner import TrayOwnerError


class FixtureOwner:
    def __init__(self, label, initially_ready=False):
        self.label = label
        self.alive = True
        self.rows = [{"name": label}] if initially_ready else None
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.writes = []

    def cached(self):
        return self.rows

    async def act(self, verb, name, kwargs):
        self.writes.append((verb, name, kwargs))
        self.arrived.set()
        await self.release.wait()
        return {"message": self.label}


@pytest.mark.asyncio
async def test_incomplete_prerequisites_never_publish_owner():
    owner = FixtureOwner("one", initially_ready=True)
    for guards in (OwnerModePrerequisites(), OwnerModePrerequisites(True, True, True, False)):
        proxy = OwnerTrayLifecycle(guards)
        assert not proxy.publish_ready(owner, lease=object(), is_current=lambda: True)
        assert proxy.cached() is None
        with pytest.raises(TrayOwnerError):
            await asyncio.to_thread(proxy.action, "start", "one")
    assert owner.writes == []


@pytest.mark.asyncio
async def test_loopback_http_worker_with_unavailable_ready_and_reconnect():
    proxy = OwnerTrayLifecycle(OwnerModePrerequisites(True, True, True, True))
    first = FixtureOwner("one")
    next_owner = FixtureOwner("two", initially_ready=True)
    old_lease, new_lease = object(), object()

    async def rows(_request):
        data = proxy.cached()
        return JSONResponse({"available": data is not None, "rows": data}, status_code=200 if data is not None else 503)

    async def act(_request):
        try:
            return JSONResponse({"message": await asyncio.to_thread(proxy.action, "start", "sample")})
        except TrayOwnerError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    app = Starlette(routes=[Route("/tray/services", rows), Route("/tray/services/start", act, methods=["POST"])])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        server_socket.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(server_socket.getsockname()[1])
        listener = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        server = asyncio.create_task(listener.serve(sockets=[server_socket]))
        try:
            async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                for _ in range(100):
                    if listener.started:
                        break
                    await asyncio.sleep(.02)
                assert listener.started
                assert (await client.get("/tray/services")).json() == {"available": False, "rows": None}
                assert (await client.post("/tray/services/start")).status_code == 503
                assert not proxy.publish_ready(first, lease=old_lease, is_current=lambda: first.alive)
                first.rows = [{"name": "one"}]
                assert proxy.publish_ready(first, lease=old_lease, is_current=lambda: first.alive)
                assert (await client.get("/tray/services")).json()["rows"] == [{"name": "one"}]
                assert not proxy.publish_ready(next_owner, lease=new_lease, is_current=lambda: True)
                pending = asyncio.create_task(client.post("/tray/services/start"))
                await asyncio.wait_for(first.arrived.wait(), 2)
                first.alive = False
                proxy.invalidate(old_lease)
                assert (await client.get("/tray/services")).status_code == 503
                assert proxy.publish_ready(next_owner, lease=new_lease, is_current=lambda: next_owner.alive)
                proxy.invalidate(old_lease)  # Delayed invalidation cannot erase the new lease.
                first.release.set()
                assert (await pending).status_code == 503
                assert first.writes == [("start", "sample", {})] and next_owner.writes == []
                assert (await client.get("/tray/services")).json()["rows"] == [{"name": "two"}]
                next_owner.release.set()
                assert (await client.post("/tray/services/start")).json() == {"message": "two"}
                assert next_owner.writes == [("start", "sample", {})]
                proxy.close()
                assert (await client.get("/tray/services")).status_code == 503
                assert not proxy.publish_ready(next_owner, lease=new_lease, is_current=lambda: True)
        finally:
            listener.should_exit = True
            await asyncio.wait_for(server, 3)
