"""The gateway's file copy tools (docs/design.md §18): ``file_copy`` starts a background job that
copies a file or a folder between two devices (or within one); ``file_copy_status`` /
``file_copy_cancel`` / ``file_copy_list`` follow it.

The external MCP requires an authorized destination workspace. The separately
authenticated human Files interface keeps its existing copy operations.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from mcp_types import ToolAnnotations

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from .gateway import Gateway

#: file_copy may overwrite (overwrite=true): destructive; it acts only on the owner's own devices.
COPY_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
COPY_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
COPY_CANCEL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
FILE_COPY_TOOL_NAMES = ("file_copy", "file_copy_status", "file_copy_cancel", "file_copy_list")


def with_wait_url(gateway: "Gateway", result: dict) -> dict:
    """A running job's result also carries a wait URL (wait_urls.py): ``curl -sN <url>``.
    A finished one starts the expiry of the URLs handed out for it ('unknown' is usually a
    device that is reconnecting: those URLs live on, at most IDLE_MAX_S after their last use)."""
    from .file_copy import TERMINAL
    from .wait_urls import wait_hint
    job_id = result.get("job_id") if isinstance(result, dict) else None
    if not isinstance(job_id, str):
        return result
    agent_id = job_id.split(":", 1)[0]
    if result.get("state") in TERMINAL:
        gateway.wait_urls.ended("copy", agent_id, job_id=job_id)
        return result
    if result.get("state") == "unknown":
        return result
    url = gateway.wait_url("copy", agent_id=agent_id, job_id=job_id)
    if url:
        result = {**result, "wait_url": url, "wait_hint": wait_hint(url, windows=gateway.caller_windows())}
    return result


def register(server: "FastMCP", gateway: "Gateway") -> None:
    service = gateway.file_copy

    @server.tool(title="Copy files between devices", annotations=COPY_WRITE)
    async def file_copy(src_device: str, src_path: str, dst_device: str, dst_path: str, overwrite: bool = False,
                        route: Literal["auto", "p2p"] = "auto", concurrency: int | None = None,
                        workspace_id: str | None = None) -> dict:
        """Copy into a selected destination workspace or its cache.

        Supply the destination's use_workspace handle. Auto prefers a scoped
        destination-side P2P pull; it uses Gateway relay only if no P2P job
        started. Use p2p to require the direct data path.
        """
        from .federation import RoutingError
        from .gateway import progress_heartbeat

        gateway.check_caller_lock()
        _, peer = service._online(dst_device)
        actor = gateway._workspace_actor()
        state = gateway._workspace_writes
        grant = state.checked(peer, workspace_id, actor)
        if grant is None:
            raise RoutingError("请先用 use_workspace 选择目标设备的工作区，并传入该 workspace_id")
        def validate():
            if state.checked(peer, workspace_id, actor) is not grant:
                raise RoutingError("目标工作区已切换、撤销或过期，复制停止")
        await gateway._touch(workspace_id)
        async with progress_heartbeat("file_copy"):
            return with_wait_url(gateway, await service.start_scoped(
                src_device, src_path, dst_device, dst_path, grant=grant, validate=validate,
                overwrite=overwrite, route=route, concurrency=concurrency))

    @server.tool(title="Check a file copy", annotations=COPY_READ_ONLY)
    async def file_copy_status(job_id: str, wait_ms: int = 0, workspace_id: str | None = None) -> dict:
        """Progress of a file_copy job (state, files, bytes, errors); wait_ms (max 50000 unless this client
        allows longer waits) waits for it to end; a running job also returns wait_hint (run it in your shell to wait).
        After interruption, start a new copy with an active destination workspace. Files already finished can be skipped."""
        gateway.check_caller_lock()
        service.scoped_owner(job_id, gateway._workspace_actor(), workspace_id)
        from .gateway import progress_heartbeat
        async with progress_heartbeat("file_copy_status"):
            cap_ms = int(gateway.client_wait_max_s() * 1000) if gateway.client_wait_max_s() > 50 else None
            return with_wait_url(gateway, await service.status(job_id, wait_ms, cap_ms=cap_ms))

    @server.tool(title="Cancel a file copy", annotations=COPY_CANCEL)
    async def file_copy_cancel(job_id: str, workspace_id: str | None = None) -> dict:
        """Cancel a running file_copy job. Files already copied stay; the file in progress is discarded."""
        gateway.check_caller_lock()
        service.scoped_owner(job_id, gateway._workspace_actor(), workspace_id)
        return await service.cancel(job_id)

    @server.tool(title="List file copies", annotations=COPY_READ_ONLY)
    async def file_copy_list(workspace_id: str | None = None) -> dict:
        """List this authenticated destination handle’s recent scoped copy jobs."""
        gateway.check_caller_lock()
        return service.scoped_list(gateway._workspace_actor(), workspace_id)
