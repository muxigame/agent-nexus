"""Shared foundation for the WorkSpace/mcp servers: FastMCP 4, one config file, one auth module.

The names below are loaded when they are first used: ``mcpkit.runtime`` alone must not bring the whole server
framework into a process that has no server (Agent Nexus's guard, its remote desktop)."""
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import ConfigError, ServiceConfig
    from .service import Service, main

__version__ = "0.2.0"
__all__ = ["ConfigError", "Service", "ServiceConfig", "main"]


def __getattr__(name: str):
    if name in ("ConfigError", "ServiceConfig"):
        from . import config as module
    elif name in ("Service", "main"):
        from . import service as module
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(module, name)
