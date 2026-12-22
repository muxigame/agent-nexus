"""Device-local MCP execution presence, independent of UI observation."""
from contextlib import contextmanager
from time import monotonic

# Passive maintenance/readback must not keep an idle device waiting to update.
_IDLE_TOOLS = frozenset({
    "health", "ping", "device_info", "device_list", "mcpdetail", "mcplist",
    "session_probe", "workspace_status", "exec_tail", "exec_list", "mail_poll",
    "fxjob_status", "watch_list", "watch_event", "watch_events", "control_status",
})


class LocalMcpBusy:
    """One Manager event-loop counter for accepted, genuinely local calls."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self.active_calls = 0
        self.last_active_at = None

    @contextmanager
    def call(self, tool, *, confirmed=None):
        counted = isinstance(tool, str) and tool not in _IDLE_TOOLS
        if counted:
            self.active_calls += 1
        try:
            yield
        finally:
            if counted:
                self.active_calls -= 1
                if confirmed is None or confirmed():
                    self.last_active_at = self.clock()
