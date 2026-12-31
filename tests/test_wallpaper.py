"""The desktop picture on a device's page: made there, given by the file service, kept by the console."""
import asyncio
import io
import sys

import pytest
from PIL import Image

from agent_nexus import wallpaper
from agent_nexus.file_share import FileShare, FileShareError

ASK = {"path": wallpaper.PATH}


def image(size=(2560, 1440), colour="navy", kind="PNG"):
    data = io.BytesIO()
    Image.new("RGB", size, colour).save(data, kind)
    return data.getvalue()


@pytest.fixture
def chosen(tmp_path, monkeypatch):
    file = tmp_path / "chosen.png"
    file.write_bytes(image())
    for system in ("_windows", "_mac", "_linux"):
        monkeypatch.setattr(wallpaper, system, lambda: file)
    return file


def test_a_small_jpeg_is_made_once_and_again_for_another_picture(tmp_path, chosen, monkeypatch):
    first = wallpaper.picture(tmp_path)
    with Image.open(first) as made:
        assert made.format == "JPEG" and made.size == (1280, 720)
    shrink, made_again = wallpaper._shrink, []
    monkeypatch.setattr(wallpaper, "_shrink", lambda *args: (made_again.append(1), shrink(*args)))
    assert wallpaper.picture(tmp_path) == first and not made_again
    chosen.write_bytes(image((800, 600), "red"))
    second = wallpaper.picture(tmp_path)
    assert second != first and second.is_file() and not first.exists() and made_again == [1]
    chosen.unlink()
    with pytest.raises(wallpaper.NoWallpaper):
        wallpaper.picture(tmp_path)


def test_the_file_service_gives_it_by_name(tmp_path, chosen):
    share = FileShare()
    with pytest.raises(FileShareError):  # a device that does not know it yet
        share.stat_file(ASK)
    share.made[wallpaper.PATH] = lambda: wallpaper.picture(tmp_path)
    assert share.stat_file(ASK)[1] == wallpaper.picture(tmp_path).stat().st_size
    chosen.unlink()
    with pytest.raises(FileShareError) as none:
        share.stat_file(ASK)
    assert none.value.code == "missing"


async def test_the_console_shows_the_last_one_and_asks_behind_it(tmp_path):
    answers, asked = [image(kind="JPEG", size=(64, 36))], []

    async def fetch(device):
        asked.append(device)
        answer = answers[-1]
        if isinstance(answer, Exception):
            raise answer
        return answer
    walls = wallpaper.Wallpapers(tmp_path, fetch)
    first = await walls.get("pc-b")
    assert first.read_bytes() == answers[0] and asked == ["pc-b"]
    assert await walls.get("pc-b") == first and asked == ["pc-b"]  # asked a moment ago
    # later, the device is off: the old one stays
    answers.append(ConnectionError("offline"))
    walls.asked.clear()
    assert await walls.get("pc-b") == first
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert first.is_file() and len(asked) == 2 and not walls.asking
    # and gone once the device has none
    answers.append(None)
    assert await walls.get("pc-b") == first
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert await walls.get("pc-b") is None and len(asked) == 3
    answers.append(b"<html>not a picture")
    assert await walls.get("pc-c") is None


@pytest.mark.skipif(sys.platform == "linux", reason="CI machines have no desktop session")
def test_this_computers_own_or_none(tmp_path):
    try:
        with Image.open(wallpaper.picture(tmp_path)) as made:
            assert made.format == "JPEG" and made.width <= wallpaper.WIDTH
    except OSError as none:
        assert str(none)
