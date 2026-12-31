"""服务器桌面 (``system/1``): the operations behind the desktop a device without a screen shows (docs/design.md §4.8).

The desktop itself is a page (``static/ui/sd-*.js``); this package answers it. Every operation is one
request and one answer (``core.ServerDesktop.call``), so it goes the same way over the P2P tunnel
(``link.py``, the remote hub's ``system`` service) and through the gateway (``system_bridge.py``,
reverse RPC ``sys_call``). Nothing runs here while no desktop is open: no process, no timer.
"""
from .core import FEATURE, OpError, ServerDesktop, available

__all__ = ["FEATURE", "OpError", "ServerDesktop", "available"]
