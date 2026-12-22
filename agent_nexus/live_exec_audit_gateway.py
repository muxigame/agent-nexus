"""Disabled gateway-side observations, not a device execution audit."""
import asyncio
from dataclasses import asdict, dataclass
from typing import Callable
from threading import RLock

from .live_exec_audit import LiveExecAudit
from .live_exec_audit_scope import negotiated_device, resolve_live_workspace
from .federation import RoutingError


@dataclass(frozen=True)
class GatewayExecScope:
    actor: str
    device: str
    workspace: str
    session: str


def reply_status(result: object) -> tuple[str, int | None]:
    """Extract only current device exec result fields, preserving uncertainty."""
    if not isinstance(result, dict) or result.get("isError", False) is not False:
        return "unconfirmed", None
    value = result.get("structuredContent")
    if not isinstance(value, dict) or "error" in value:
        return "unconfirmed", None
    code, sid = value.get("exit_code"), value.get("session_id")
    if type(code) is int and sid is None:
        return "device_exit", code
    if code is None and type(sid) is int and sid > 0:
        return "device_running", None
    return "unconfirmed", None


async def dispatch_observed_exec(
    audit: LiveExecAudit, hub, peer, params: dict, *, scope: GatewayExecScope | None,
    permitted: Callable[[GatewayExecScope], bool], builtin_exec: bool = False, enabled: bool = False,
):
    """One unchanged Peer call; scope and builtin marker come from gateway, not arguments.

    A caller must provide its normal authorization predicate over the explicit
    live Workspace session and same actor/device. This is not a routing API.
    """
    def eligible() -> bool:
        return bool(builtin_exec is True and scope is not None and peer.agent_id == scope.device
                    and negotiated_device(hub, peer, enabled=enabled) and permitted(scope))

    def observing() -> bool:
        try:
            return eligible()
        except Exception:
            return False

    if params.get("tool") != "exec_command" or not observing():
        return await peer.call("tool_call", params)
    assert scope is not None
    binding = asdict(scope)
    arguments = params.get("arguments")
    command = arguments.get("cmd") if isinstance(arguments, dict) else None
    try:
        request = audit.requested(**binding, command=command if type(command) is str else "")
    except Exception:
        request = None
    if request is None:
        return await peer.call("tool_call", params)

    def update(state: str, exit_code=None) -> None:
        try:
            audit.request_status(**binding, request=request, state=state, exit_code=exit_code)
        except Exception:
            pass

    def sent():
        if observing():
            update("gateway_sent")

    try:
        result = await peer.call("tool_call", params, after_send=sent)
    except (Exception, asyncio.CancelledError):
        update("unconfirmed")
        raise
    update(*(reply_status(result) if observing() else ("unconfirmed", None)))
    return result

class GatewayExecObserver:
    """Private explicit opt-in adapter for Gateway; never an authorization grant."""

    def __init__(self, gateway, *, may_observe: Callable[[str, str], bool], enabled: bool = False,
                 valid_grant=None):
        self.gateway = gateway
        self.may_observe = may_observe
        self.valid_grant = valid_grant
        self.enabled = enabled
        self.audit = LiveExecAudit()
        self._scope_lock = RLock()

    def _permitted(self, actor, device, workspace) -> bool:
        if self.enabled is not True or not actor or not isinstance(workspace, str):
            return False
        record = resolve_live_workspace(self.gateway.store, workspace)
        return bool(record and record["client_id"] == actor and record["agent_id"] == device
                    and self.may_observe(actor, device))

    def _keep_scope(self, actor, device, workspace) -> bool:
        allowed = self._permitted(actor, device, workspace)
        if not allowed and actor:
            self.audit.discard_scope(actor=actor, device=device, workspace=workspace)
        return allowed

    def _grant_current(self, ident) -> bool:
        binding = self.audit.grant_binding(ident)
        return bool(binding and (self.valid_grant is None or not binding[1]
                    or (binding[2] and self.valid_grant(binding[0], binding[2]))))

    def action(self, actor, action, *, device, workspace, task_kind=None, session=None, grant_ref=None):
        if not self._keep_scope(actor, device, workspace):
            raise RoutingError("execution observation scope is unavailable")
        binding = dict(actor=actor, device=device, workspace=workspace)
        peer = self.gateway.hub.peers.get(device)
        with self._scope_lock:
            runs = self.audit.live(**binding)
            if action == "list":
                return {"sessions": [run for run in runs if negotiated_device(self.gateway.hub, peer, enabled=self.enabled)
                                     and self.audit.link_matches(run["id"], peer) and self._grant_current(run["id"])]}
            if action == "close" and isinstance(session, str):
                return {"closed": self.audit.close(**binding, session=session)}
            if action in ("open", "open_shared") and isinstance(task_kind, str):
                if action == "open_shared" and self.valid_grant is not None and (
                        not grant_ref or not self.valid_grant(actor, grant_ref)):
                    raise RoutingError("execution sharing grant is not active")
                if not negotiated_device(self.gateway.hub, peer, enabled=self.enabled):
                    raise RoutingError("device observation is unavailable")
                if any(self.audit.link_matches(run["id"], peer) for run in runs):
                    raise RoutingError("this Workspace already has an active observation")
                for run in runs:
                    self.audit.close(**binding, session=run["id"])
                return {"session_id": self.audit.open(**binding, label=task_kind, link=peer,
                                                    share_with_owner=(action == "open_shared"),
                                                    grant_ref=grant_ref if action == "open_shared" else None)}
        raise RoutingError("invalid execution observation action")

    def shared_for_owner(self, device):
        """Projection for an already authenticated owner of this gateway only."""
        if self.enabled is not True:
            return []
        with self._scope_lock:
            peer = self.gateway.hub.peers.get(device)
            sessions = []
            for ident, actor, workspace in self.audit.shared_bindings(device):
                if (self._keep_scope(actor, device, workspace)
                        and negotiated_device(self.gateway.hub, peer, enabled=True)
                        and self.audit.link_matches(ident, peer) and self._grant_current(ident)):
                    sessions.extend(x for x in self.audit.live(actor=actor, device=device, workspace=workspace)
                                    if x["id"] == ident)
                else:
                    self.audit.close(actor=actor, device=device, workspace=workspace, session=ident)
            return sessions

    async def dispatch(self, actor, peer, workspace, params):
        scope = None
        try:
            if self._keep_scope(actor, peer.agent_id, workspace):
                runs = self.audit.live(actor=actor, device=peer.agent_id, workspace=workspace)
                if (len(runs) == 1 and self.audit.link_matches(runs[0]["id"], peer)
                        and self._grant_current(runs[0]["id"])):
                    scope = GatewayExecScope(actor, peer.agent_id, workspace, runs[0]["id"])
        except Exception:
            # Telemetry availability must not participate in routing a tool.
            pass
        if scope is None:
            return await peer.call("tool_call", params)
        return await dispatch_observed_exec(
            self.audit, self.gateway.hub, peer, params, scope=scope,
            permitted=lambda s: self._keep_scope(s.actor, s.device, s.workspace)
                and self.audit.link_matches(s.session, peer) and self._grant_current(s.session),
            builtin_exec=True, enabled=self.enabled,
        )
