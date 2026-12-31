"""The X11 clipboard (clip_x11.py) against a real X server: two programs, each its own connection."""
from __future__ import annotations

import io
import os
import sys
import time

import pytest

if sys.platform != "linux" or not os.environ.get("DISPLAY"):
    pytest.skip("needs an X server", allow_module_level=True)

from agent_nexus.clip_x11 import X11Clipboard


def _until(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_what_one_program_copies_the_other_reads():
    from PIL import Image
    ours, theirs = X11Clipboard(), X11Clipboard()
    before = theirs.counter()
    ours.write_text("第一行\nline two")
    _until(lambda: theirs.counter() > before)
    assert theirs.read() == {"kind": "text", "text": "第一行\nline two"}
    picture = io.BytesIO()
    Image.frombytes("RGB", (700, 700), os.urandom(700 * 700 * 3)).save(picture, "PNG")  # in many pieces
    theirs.write_image(picture.getvalue())
    _until(lambda: (ours.read() or {}).get("kind") == "image")
    assert ours.read()["data"] == picture.getvalue()
    ours.write_files(["/tmp/a b.txt", "/tmp/目录"])
    _until(lambda: (theirs.read() or {}).get("kind") == "files")
    assert theirs.read() == {"kind": "files", "paths": ["/tmp/a b.txt", "/tmp/目录"]}
    assert ours.read() == theirs.read(), "its own copy as well"


def test_a_connection_the_server_ended_is_made_again():
    ours, theirs = X11Clipboard(), X11Clipboard()
    ours.write_text("before")
    count = ours.counter()
    ours.display.display.socket.shutdown(2)
    _until(lambda: ours.error is not None)
    ours.write_text("after")
    _until(lambda: (theirs.read() or {}).get("text") == "after")
    assert ours.counter() > count and ours.error is None
