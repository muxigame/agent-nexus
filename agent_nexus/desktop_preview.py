"""Narrow adapter for the console's explicit, single-image desktop preview.

This is not an authentication layer: the ordinary local same-origin, lock and
remote-ticket checks still apply. Only the new preview connection uses it.
"""
from __future__ import annotations

# The bundled noVNC viewer (device-preview.js), RFB 3.8 as sent by vnc.Session:
# version + security choice + shared; SetPixelFormat; Tight & JPEG quality 6;
# one non-incremental update at (0,0). The last four bytes are width and height.
# Validate across WebSocket packet boundaries. Never forward a key, pointer,
# clipboard, continuous-update, next frame or extension message.
_PREFIX = b"RFB 003.008\n\x01\x01" + bytes.fromhex(
    "00000000 20180001 00ff00ff00ff 000810000000 "
    "02000002 00000007 ffffffe6 "
    "030000000000"
)
MAX_SECONDS = 12


class PreviewSocket:
    def __init__(self, socket, current):
        self._socket = socket
        self._current = current
        self._sent = 0
        self._remaining = 5 * 1024 * 1024  # Tight compact length (<4 MiB) + headers

    async def receive(self):
        msg = await self._socket.receive()
        if msg["type"] == "websocket.disconnect":
            return msg
        data = msg.get("bytes")
        if not data or not self._current():
            raise ConnectionError("preview unavailable")
        end = self._sent + len(data)
        expected = _PREFIX[self._sent:end]
        if end > len(_PREFIX) + 4 or not data.startswith(expected):
            raise ConnectionError("invalid preview request")
        self._sent = end
        return msg

    async def send_bytes(self, data):
        self._remaining -= len(data)
        if self._remaining < 0 or not self._current():
            raise ConnectionError("preview unavailable")
        await self._socket.send_bytes(data)

    async def close(self, **kwargs):
        await self._socket.close(**kwargs)
