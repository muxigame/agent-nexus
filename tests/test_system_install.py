"""The per-user Windows installation that turns itself into the system service (system_install.offer)."""
from __future__ import annotations

import asyncio
import os

import pytest

from agent_nexus import p2p_firewall, system_install


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(system_install.sys, "platform", "win32")
    monkeypatch.delenv("ANX_SYSTEM_SERVICE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    kept = tmp_path / system_install.SETUP
    kept.parent.mkdir()
    kept.write_bytes(b"MZ")
    return tmp_path / "Desktop" / "client"  # the data folder may be anywhere


def offer(root, answer=None, present=True, **kwargs):
    asked = []

    def run(app, parameters, timeout_s, foreground):
        assert timeout_s == 0, "the installer waits for this process, not the other way round"
        asked.append((app.name, parameters, foreground))
        return answer

    return asyncio.run(system_install.offer(root, present=lambda: present, run=run, **kwargs)), asked


def test_the_prompt_comes_once_a_day_while_somebody_is_there(root):
    assert offer(root, present=False) == (False, [])
    assert offer(root) == (True, [("system-setup.exe", "/S /UPDATE /R", True)])
    assert offer(root) == (False, []), "declined: not again now"
    asked = root / system_install.ASKED_FILE
    os.utime(asked, (1_000_000, 1_000_000))
    assert offer(root, wall=lambda: 1_000_000 + system_install.ASK_AGAIN_S - 1)[0] is False
    assert offer(root, wall=lambda: 1_000_000 + system_install.ASK_AGAIN_S + 1, answer=p2p_firewall.PENDING)[0] is True


def test_only_a_per_user_core_with_the_installer_asks(root, monkeypatch):
    monkeypatch.setenv("ANX_SYSTEM_SERVICE", "1")
    assert offer(root) == (False, [])
    monkeypatch.delenv("ANX_SYSTEM_SERVICE")
    monkeypatch.setattr(system_install.sys, "platform", "darwin")
    assert offer(root) == (False, [])
    monkeypatch.setattr(system_install.sys, "platform", "win32")
    system_install.kept_setup().unlink()
    assert offer(root) == (False, [])
    monkeypatch.delenv("LOCALAPPDATA")
    assert offer(root) == (False, [])
