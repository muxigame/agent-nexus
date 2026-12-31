"""The core's parts (agent_nexus/child.py) on the test's own event loop, with the same link but no process."""
from __future__ import annotations

import asyncio

from agent_nexus.child import Link


def _make(verb: str):
    if verb == "__desktop":
        from agent_nexus.desktop_part import DesktopPart
        return DesktopPart()
    raise AssertionError(verb)


async def in_process(child):
    """In place of ``Child._open``."""
    loop = asyncio.get_running_loop()
    part = child.part = _make(child.verb)
    core = Link(lambda line: loop.call_soon(part.link.received, line), child.handlers)
    part.link = Link(lambda line: loop.call_soon(core.received, line), part.handlers)
    ended = child.ended = loop.create_future()

    async def end():
        part.link.close()
        await part.stop()
    return core, ended, end


def desktop_socket(app, offered: dict, **query):
    """The page's socket to the remote desktop process, for what the prepare call answered (``socket``)."""
    from websockets.sync.client import connect
    host = f"127.0.0.1:{app.state.sup.cfg.port}"
    text = "".join(f"&{key}={value}" for key, value in query.items())
    return connect(f"ws://127.0.0.1:{offered['port']}/desktop/ws?token={offered['token']}{text}", origin=f"http://{host}",
                   subprotocols=["binary"], proxy=None, max_size=None)
