"""The hidden Windows helper can keep only bounded, content-free cadence logging."""

import json
import logging
from pathlib import Path

import pytest

from agent_nexus import session_cadence_log as sink, session_helper, vnc


@pytest.fixture
def user_profile(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    directory = home / "AppData" / "Local"
    directory.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LOCALAPPDATA", str(directory))
    target = directory / "AgentNexus" / ".anx" / "logs" / sink.FILENAME
    return home, directory, target


def test_only_regular_helper_cadence_not_other_output_is_persisted(user_profile, caplog):
    _, _, target = user_profile
    logger = logging.getLogger(sink.LOGGER)
    before = list(logger.handlers)
    session = vnc.Session(None, None, "private fixture session label")
    session.stats.frame(10, 1 / 60, now=0)
    session.stats.cadence.observed(True, now=0.1)
    with caplog.at_level(logging.INFO, logger=sink.LOGGER), sink.helper_cadence_log(enabled=True):
        handler = logger.handlers[-1]
        assert not target.exists(), "delay opening until an actual report"
        logger.info("dummy camera or input content should never be persisted")
        logging.getLogger("other").info(sink.CADENCE_MESSAGE, "{}")
        logger.info(sink.CADENCE_MESSAGE, '{"unexpected":"invalid content"}')
        assert not target.exists()
        session._log_cadence(2.0)
        assert handler.stream is None
    assert logger.handlers == before
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].split()[0].endswith("Z")
    payload = json.loads(lines[0].split("cadence: ", 1)[1])
    assert payload["open_send_gap"] == {"state": "observed_pending_change", "at_least_ms": 2000}
    assert "fixture session label" not in lines[0] and "input content" not in lines[0]


def test_optional_fence_correlation_survives_hidden_helper_filter(user_profile, caplog):
    _, _, target = user_profile
    session = vnc.Session(None, None, "local")
    session.flow.enabled = True
    seq = 0xfffffffd
    session.flow.cadence.confirmed(2.0, 1.5, seq)
    session.flow.cadence.viewer_probe([4, 2, [seq, 1200, 2, 3, 900]])
    with caplog.at_level(logging.INFO, logger=sink.LOGGER), sink.helper_cadence_log(enabled=True):
        session._log_cadence(3.0)
        logger = logging.getLogger(sink.LOGGER)
        invalid = session.stats.cadence.report(3.0)
        invalid["fence"] = {"viewer_fence": {"seen": 1, "unknown_tail": 0,
                                              "max_local_example": [seq, 2, 1, 0, 0, "unexpected"]}}
        logger.info(sink.CADENCE_MESSAGE, json.dumps(invalid))
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    fence = json.loads(lines[0].split("cadence: ", 1)[1])["fence"]
    assert fence["viewer_fence"]["max_local_example"] == [seq, 1200, 2, 3, 900, 1500]


def test_rotation_is_fixed_and_one_backup_is_kept(user_profile, caplog, monkeypatch):
    _, _, target = user_profile
    monkeypatch.setattr(sink, "MAX_BYTES", 600)
    session = vnc.Session(None, None, "local")
    session.stats.frame(80, 1 / 60, now=0)
    with caplog.at_level(logging.INFO, logger=sink.LOGGER), sink.helper_cadence_log(enabled=True):
        for counter in range(12):
            session.stats.cadence.boundaries = counter
            session._log_cadence(float(counter + 1))
    backup = target.with_name(target.name + ".1")
    assert sorted(p.name for p in target.parent.iterdir()) == sorted((target.name, backup.name))
    assert 0 < target.stat().st_size < 600 and 0 < backup.stat().st_size < 600
    counters = [json.loads(line.split("cadence: ", 1)[1])["boundaries"]
                for f in (backup, target) for line in f.read_text(encoding="utf-8").splitlines()]
    assert counters[-1] == 11
    assert counters[0] > 0 and counters == list(range(counters[0], 12))


def test_other_profile_or_service_root_is_never_used(user_profile, tmp_path, monkeypatch):
    home, _, target = user_profile
    other = tmp_path / "other" / "AppData" / "Local"
    other.mkdir(parents=True)
    monkeypatch.setenv("ANX_ROOT", str(other))
    monkeypatch.setenv("LOCALAPPDATA", str(other))
    assert sink._log_file(home, str(other)) is None
    with sink.helper_cadence_log(enabled=True):
        assert not target.parent.exists()
    assert list(other.iterdir()) == []


def test_reparse_of_product_log_directory_is_rejected_before_write(user_profile, tmp_path, monkeypatch):
    home, local, target = user_profile
    other = tmp_path / "other-destination"
    other.mkdir()
    resolve = Path.resolve

    def emulate_junction(self, strict=False):
        if self in (target, target.with_name(target.name + ".1")):
            return other / self.name
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", emulate_junction)
    assert sink._log_file(home, str(local)) is None
    assert list(other.iterdir()) == [] and not target.parent.exists()


def test_redirected_log_file_and_shared_hardlink_fail_closed(user_profile, tmp_path):
    home, local, target = user_profile
    other = tmp_path / "other.log"
    other.write_text("unchanged", encoding="utf-8")
    target.parent.mkdir(parents=True)
    try:
        target.hardlink_to(other)
    except OSError:
        pytest.skip("temporary test filesystem cannot create a hardlink")
    assert sink._log_file(home, str(local)) is None
    assert other.read_text(encoding="utf-8") == "unchanged"


def test_disabled_or_failing_log_setup_does_not_stop_old_helper(user_profile, monkeypatch):
    _, _, target = user_profile
    before = list(logging.getLogger(sink.LOGGER).handlers)
    with sink.helper_cadence_log(enabled=False):
        assert not target.parent.exists()
    monkeypatch.setattr(sink, "_BriefFileHandler", lambda *a, **k: (_ for _ in ()).throw(PermissionError()))
    with sink.helper_cadence_log(enabled=True):
        assert not target.exists()
    assert logging.getLogger(sink.LOGGER).handlers == before


def test_help_process_owns_logging_lifetime_and_service_early_exit_is_unchanged(user_profile, monkeypatch):
    _, _, target = user_profile
    logger = logging.getLogger(sink.LOGGER)
    before = list(logger.handlers)
    monkeypatch.setattr(session_helper, "WINDOWS", True)
    monkeypatch.setattr(session_helper, "_outside_a_login", lambda: True)
    assert session_helper.main() == 2
    assert not target.parent.exists()
    monkeypatch.setattr(session_helper, "_outside_a_login", lambda: False)
    monkeypatch.setattr(session_helper, "_single_instance", lambda: object())

    def run(coroutine):
        coroutine.close()
        assert len(logger.handlers) == len(before) + 1
        raise KeyboardInterrupt()

    monkeypatch.setattr(session_helper.asyncio, "run", run)
    assert session_helper.main() == 0
    assert logger.handlers == before


def test_the_service_helper_logs_in_the_service_root_never_in_the_persons_folders(user_profile, tmp_path, monkeypatch, caplog):
    """As LocalSystem it carries the environment of the person at the screen (0.8.78 CI: the folder it made there
    looked like an installation for that user alone)."""
    from agent_nexus import winsession
    _, local, _ = user_profile
    root = tmp_path / "ProgramData" / "AgentNexus"
    root.mkdir(parents=True)
    monkeypatch.setattr(session_helper, "WINDOWS", True)
    monkeypatch.setattr(winsession, "is_system", lambda: True)
    monkeypatch.setenv("ANX_ROOT", str(root))
    session = vnc.Session(None, None, "local")
    session.stats.frame(10, 1 / 60, now=0)
    session.stats.cadence.observed(True, now=0.1)
    with caplog.at_level(logging.INFO, logger=sink.LOGGER), session_helper._cadence_log():
        session._log_cadence(2.0)
    assert "cadence: " in (root / ".anx" / "logs" / sink.FILENAME).read_text(encoding="utf-8")
    monkeypatch.delenv("ANX_ROOT")
    # no root known: no log, and still not the person's
    with caplog.at_level(logging.INFO, logger=sink.LOGGER), session_helper._cadence_log():
        session._log_cadence(3.0)
    assert list(local.iterdir()) == []
