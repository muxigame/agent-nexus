"""Where this computer's own MCP plugins answer: endpoint URL and bearer token of a managed plugin.

Shared by the gateway link (``LocalGateway.configured_targets``, which reaches every plugin) and the 本机 MCP's
``/mcp/self`` route (which reaches only the device plugin, for ``anx exec .``). The token never leaves the process.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple
from ipaddress import ip_address
from urllib.parse import urlsplit

from .federation import MCP_ALIASES

#: The device plugin's names (renamed from ``workspace``).
DEVICE_NAMES = ("device", MCP_ALIASES["device"])
CACHE_TTL_S = 5.0


class DeviceEndpoint(NamedTuple):
    url: str
    token: str | None
    bundled: bool = False


def local_endpoint(endpoint) -> bool:
    if not isinstance(endpoint, DeviceEndpoint) or not endpoint.bundled:
        return False
    try:
        parsed = urlsplit(endpoint.url)
        return (parsed.scheme in {"http", "https"} and parsed.username is None and parsed.password is None
                and bool(parsed.port) and ip_address(parsed.hostname).is_loopback)
    except (ValueError, TypeError):
        return False


class Unsupported(Exception):
    """The plugin needs an interactive login (OAuth): not usable unattended."""


def plugin_endpoint(spec: Any, root: Path) -> tuple[str, str, str | None] | None:
    """``(mcp endpoint, http base, bearer token)`` of one discovered plugin, None when it cannot be called now
    (disabled, observed, not installed, no port). Raises :class:`Unsupported` for an OAuth-only plugin."""
    from mcpkit import Service
    from mcpkit.config import read_secret
    if (spec.observed or not spec.enabled or not spec.supported or spec.error or spec.port is None
            or not spec.installed or spec.missing):
        return None
    service = Service.load(spec.dir, root=root)
    token = None
    if service.config.auth.bearer_secrets:
        token = read_secret(service.config, service.config.auth.bearer_secrets[0])
    elif service.config.auth.mode != "none":
        raise Unsupported(spec.name)
    host = "127.0.0.1" if spec.host in ("0.0.0.0", "::") else spec.host
    if ":" in host:
        host = f"[{host}]"
    base = f"http://{host}:{spec.port}"
    return base + service.config.path, base, token


def bundled_device(spec) -> bool:
    from . import paths
    from .registry import MANIFEST_NAME
    expected = paths.builtins_dir().resolve() / "device"
    if (spec.dir.resolve() != expected or spec.kind != "process" or spec.source == "config"
            or not spec.runnable):
        return False
    try:
        manifest = json.loads((expected / MANIFEST_NAME).read_text(encoding="utf-8"))
        command = manifest.get("command")
        if isinstance(command, dict):
            command = command.get(sys.platform) or command.get("default")
        return bool(manifest.get("name") == "device" and command == spec.command
                    and str(manifest.get("cwd", ".")) == spec.cwd)
    except (OSError, ValueError, AttributeError):
        return False


def device_plugin(root: Path) -> DeviceEndpoint | None:
    """``(endpoint, token)`` of this computer's device plugin, None when there is none to call."""
    from .registry import discover, load_manager_config
    specs = discover(load_manager_config(Path(root)))
    for name in DEVICE_NAMES:
        spec = specs.get(name)
        if spec is None:
            continue
        try:
            found = plugin_endpoint(spec, Path(root))
        except Unsupported:
            continue
        if found is not None:
            return DeviceEndpoint(found[0], found[2], bundled_device(spec))
    return None


class DevicePluginCache:
    """:func:`device_plugin`, read again at most every :data:`CACHE_TTL_S` seconds (config, secret, port)."""

    def __init__(self, root: Path, lookup=device_plugin):
        self.root = Path(root)
        self.lookup = lookup
        self._at = float("-inf")
        self._value: DeviceEndpoint | None = None
        self._lock = threading.Lock()

    def get(self) -> DeviceEndpoint | None:
        with self._lock:
            if time.monotonic() - self._at < CACHE_TTL_S:
                return self._value
        try:
            value = self.lookup(self.root)
        except Exception:  # noqa: BLE001 - a broken config: no device plugin to call
            value = None
        with self._lock:
            self._at, self._value = time.monotonic(), value
        return value

    def forget(self) -> None:
        with self._lock:
            self._at = float("-inf")
