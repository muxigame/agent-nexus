"""Opt-in static MCP App for an already-authorized bounded audio response."""
from pathlib import Path

from .federation import RoutingError

URI = "ui://agent-nexus/audio-preview-v1.html"
MIME = "text/html;profile=mcp-app"


def register(server, gateway):
    from .gateway import ROUTING_READ_ONLY, _client_id

    @server.resource(URI, mime_type=MIME, meta={"ui":{"csp":{"connectDomains":[],"resourceDomains":[]}}})
    def audio_preview_app() -> str:
        return (Path(__file__).parent / "static" / "mcp_audio_preview.html").read_text(encoding="utf-8")

    @server.tool(title="Play an audio preview", annotations=ROUTING_READ_ONLY,
                 meta={"ui":{"resourceUri":URI}, "openai/outputTemplate":URI})
    async def play_audio_preview(path: str, workspace_id: str, start_seconds: float = 0.0,
                                 seconds: float = 8.0, workdir: str | None = None):
        """Play a bounded audio clip from an explicitly selected device in an MCP Apps host."""
        actor = _client_id()

        def owned_workspace():
            row = gateway.store.handle_record(workspace_id) if 0 < len(workspace_id) <= 200 else None
            return bool(actor and row and row.get("client_id") == actor)

        if not owned_workspace():
            raise RoutingError("An active Workspace selection belonging to this client is required.")
        selection = await gateway.selection(workspace_id)
        peer, workspace, _ = gateway.hub.workspace(selection)
        name = workspace["mcp"]
        if not gateway.is_device_mcp(peer, name):
            raise RoutingError("Audio previews need an Agent Nexus device workspace.")
        args = {"path":path,"start_seconds":start_seconds,"seconds":seconds}
        if workdir is not None:
            args["workdir"] = workdir
        result = await gateway.call(f"{peer.agent_id}/{name}", "view_audio", args, workspace_id)
        if not owned_workspace():
            raise RoutingError("The Workspace selection ended.")
        return result
