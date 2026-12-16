"""Where the device keeps its state: its folder from source, the root's plugin-data when frozen (the installed
program's folder is read-only on Ubuntu, sealed inside the macOS .app, replaced by every Windows update)."""
import sys
from pathlib import Path

from mcpkit import Service
from mcpkit.config import ServiceConfig

from src.settings import from_service


def service(tmp_path: Path) -> Service:
    program = tmp_path / "usr/lib/agent-nexus/builtins/device"
    program.mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    return Service(ServiceConfig(name="device", root=root, dir=program, port=8400), version="test")


def test_from_source_the_state_is_in_the_plugin_folder(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    config = from_service(service(tmp_path))
    assert config.watch_db_path() == tmp_path / "usr/lib/agent-nexus/builtins/device/logs/watchers.sqlite3"


def test_frozen_the_state_is_in_plugin_data(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    config = from_service(service(tmp_path))
    assert config.watch_db_path() == tmp_path / "root/plugin-data/device/logs/watchers.sqlite3"
    assert config.audit_path() == tmp_path / "root/plugin-data/device/logs/audit.jsonl"
