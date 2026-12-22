"""Private rendezvous checks for a future, unmounted audit adapter."""

from .store import GatewayStore

AUDIT_FEATURE = "exec-audit/1"  # Gateway observation of builtin exec receipts; no device payload expansion.


def resolve_live_workspace(store: GatewayStore, workspace_id: str) -> dict | None:
    """Read a named handle without touching its expiry or making it authority."""
    record = store.handle_record(workspace_id)
    if not record or record["expires_at"] <= store.clock():
        return None
    actor, device = record.get("client_id"), record.get("agent_id")
    if not isinstance(actor, str) or not actor or not isinstance(device, str) or not device:
        return None
    return {"client_id": actor, "agent_id": device}


def negotiated_device(hub, peer, *, enabled: bool = False) -> bool:
    """Only a currently registered, individually enrolled peer may negotiate.

    Apply this to the peer object already furnished by ingress, never an ID or
    enrollment field submitted as tool arguments. Permission to view or bind
    a specific workspace is an additional gateway check, not this predicate.
    """
    ident = getattr(peer, "agent_id", None)
    return bool(enabled is True and ident and hub.peers.get(ident) is peer
                and not getattr(peer, "_closed", True)
                and getattr(peer, "enrolled_via", None) == "invite"
                and AUDIT_FEATURE in getattr(peer, "features", ()))
