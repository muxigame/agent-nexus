"""Explicit non-file abilities of the bundled device service.

These tools still pass through the device's control/approval checks; a filesystem
lease cannot grant desktop control. Unknown tools and disk-writing variants fail
closed on both the gateway and the eventual host.
"""

SESSION_TOOLS = frozenset({
    "sleep", "update_plan", "request_user_input", "request_user_input_async", "request_user_input_result",
    "control_status", "stop_control", "list_screens", "read_ui",
})
SCOPED_TOOLS = frozenset({"start_control", "element", "mouse", "keyboard", "notify"})
_CAPTURE_ARGS = frozenset({"screen", "region", "max_edge"})


def screenshot_is_memory_only(properties: dict) -> bool:
    return properties.keys() <= _CAPTURE_ARGS


def session_tool(tool: str, arguments: dict) -> bool:
    if tool == "screenshot":
        # Current bundled screenshot returns ImageContent only. An older or
        # different signature must not smuggle an output path to the device.
        return screenshot_is_memory_only(arguments)
    return tool in SESSION_TOOLS
