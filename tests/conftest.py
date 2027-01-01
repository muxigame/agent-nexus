"""Shared test setup."""
from __future__ import annotations

import pytest

#: Set when the tests themselves run under an installed Agent Nexus (for example
#: through its device plugin). Servers started by a test must never be parented
#: to that real desktop shell (agent_nexus/winspawn.py), so tests run without it
#: unless they set it on purpose.
DESKTOP_SHELL_VARS = ("ANX_DESKTOP_APP", "MCPM_DESKTOP_APP")


def pytest_configure(config):
    config.addinivalue_line("markers", "real_process: the core's parts run in processes of their own, as installed")


@pytest.fixture(autouse=True)
def _no_real_desktop_shell(monkeypatch):
    for name in DESKTOP_SHELL_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_notice(monkeypatch):
    """Nothing on the screen of the computer the tests run on (agent_nexus/controlled.py)."""
    monkeypatch.setenv("ANX_DESKTOP_NOTICE", "0")


@pytest.fixture(autouse=True)
def _parts_in_this_process(request, monkeypatch):
    """The core's parts with a process of their own (agent_nexus/child.py) run on the test's event loop, where its
    fakes reach them; ``@pytest.mark.real_process`` starts the real ones."""
    if request.node.get_closest_marker("real_process") is None:
        from parts import in_process

        from agent_nexus.child import Child
        monkeypatch.setattr(Child, "_open", in_process)


@pytest.fixture(autouse=True)
def _no_geoip_downloads(monkeypatch):
    """A gateway under test locates devices too: it must not fetch ip2region or DB-IP (11 / 60 MB)."""
    from agent_nexus import geoip

    def offline(*_args, **_kwargs):
        raise RuntimeError("no IP databases are downloaded in tests")

    monkeypatch.setattr(geoip, "_download", offline)
    monkeypatch.setattr(geoip, "_download_dbip", offline)
