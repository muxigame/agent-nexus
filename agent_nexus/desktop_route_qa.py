"""Startup-opt-in, single-use route selection for a local desktop QA viewer."""
import hmac
import ipaddress
import os
import re
import secrets
import time

PROTO = "anx-qa."
HEADER = "X-ANX-Desktop-QA"
_MODE = frozenset(("direct", "relay"))
_KEY = re.compile(r"[a-zA-Z0-9_-]{32,96}")


class Denied(ValueError):
    pass


class OneRoute:
    def __init__(self, startup_key=None, clock=time.monotonic):
        self.key = startup_key if isinstance(startup_key, str) and _KEY.fullmatch(startup_key) else None
        self.clock = clock
        self.end = clock() + 300
        self.pending = None

    @classmethod
    def from_env(cls):
        return cls(os.getenv("ANX_DESKTOP_QA_ONCE"))

    @staticmethod
    def local(peer):
        try:
            return ipaddress.ip_address(peer).is_loopback
        except (TypeError, ValueError):
            return False

    def begin(self, header, peer):
        mode, _, key = header.partition(".")
        if (not self.local(peer) or not self.key or self.clock() >= self.end or mode not in _MODE
                or not _KEY.fullmatch(key) or not hmac.compare_digest(key, self.key)):
            raise Denied("desktop QA startup authorization unavailable")
        self.key = None  # consume before await: concurrent prepare cannot reuse it
        return mode

    def issue(self, device, mode, selection):
        if self.clock() >= self.end:
            raise Denied("desktop QA startup authorization expired")
        path, _, _ = selection
        if mode not in _MODE or bool(path.relayed) != (mode == "relay"):
            raise Denied("desktop QA route does not match requested mode")
        tag = PROTO + secrets.token_urlsafe(24)
        self.pending = (tag, device, selection, min(self.end, self.clock() + 45))
        return tag

    def take(self, protocols, device, peer):
        qa = [p for p in protocols if p.startswith(PROTO)]
        if not qa:
            return None
        if not self.local(peer) or len(qa) != 1 or self.pending is None:
            raise Denied("desktop QA session unavailable")
        tag, selected_device, selection, expires = self.pending
        if (device != selected_device or self.clock() >= expires or not qa[0].isascii()
                or not hmac.compare_digest(qa[0], tag)):
            raise Denied("desktop QA session does not match or expired")
        self.pending = None
        return selection
