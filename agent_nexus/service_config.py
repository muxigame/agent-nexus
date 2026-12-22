"""Shared service configuration transaction, executed by the Supervisor owner."""
from .registry import OBSERVE_EDITABLE_FIELDS, RegistryError, save_override
from .supervisor import SupervisorError

_FIELDS = {"port": int, "autostart": bool, "autorestart": bool, "enabled": bool}


def configure_service(sup, name, body):
    def failure(status, message):
        return {"status": status, "body": {"error": message}}

    try:
        spec = sup.spec(name)
        if not isinstance(body, dict) or not body:
            return failure(400, "body must be a non-empty object")
        if spec.observed and set(body) - OBSERVE_EDITABLE_FIELDS:
            return failure(409, f"{name} is observe-only: only 'enabled' can be changed")
        for key, value in body.items():
            kind = _FIELDS.get(key)
            if kind is None:
                return failure(400, f"not editable here: {key}")
            if kind is bool and not isinstance(value, bool):
                return failure(400, f"{key} must be true or false")
            if kind is int and (isinstance(value, bool) or not isinstance(value, (int, str))):
                return failure(400, f"{key} must be a number")
        save_override(sup.cfg, name, dict(body))
        sup.rescan()
        sup.tick()
        snap = sup.snapshot(name)
    except RegistryError as exc:
        return failure(400, str(exc))
    except SupervisorError as exc:
        return failure(404 if str(exc).startswith("unknown ") else 409, str(exc))
    return {"status": 200, "body": {"service": snap, "restart_needed": bool(snap.get("pending_restart"))}}
