import os
from pathlib import Path
import subprocess
import sys

import pytest

from agent_nexus.plugins import install_interlock as mark
from agent_nexus.supervisor_root import RootOwnerUnavailable, exclusive_root


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows owner lease")
NONCE = "a" * 32
PLUGIN = "fixture"


def test_restart_fails_closed_after_child_exit(tmp_path):
    root = tmp_path.resolve()
    job = subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import os,sys
from agent_nexus.supervisor_root import exclusive_root
from agent_nexus.plugins import install_interlock as m
root=Path(sys.argv[1])
with exclusive_root(root):
    m.require_clear(root)
    m.begin(root, sys.argv[2], sys.argv[3])
    (root/'fixture-effect').touch()
    os._exit(23)
""", str(root), NONCE, PLUGIN], check=False)
    assert job.returncode == 23
    with pytest.raises(RootOwnerUnavailable, match="maintenance"):
        with exclusive_root(root):
            pytest.fail("new mutable entry bypassed maintenance")
    assert (root / "fixture-effect").exists()
    assert (root / ".anx/install-pending-v1.json").is_file()


def test_verified_terminal_outcome_and_wrong_identity(tmp_path):
    root = tmp_path.resolve()
    with exclusive_root(root):
        mark.require_clear(root)
        mark.begin(root, NONCE, PLUGIN)
        with pytest.raises(mark.InstallRecoveryRequired):
            mark.begin(root, NONCE, PLUGIN)
        with pytest.raises(mark.InstallRecoveryRequired):
            mark.finish_verified(root, "b" * 32, PLUGIN)
        with pytest.raises(mark.InstallRecoveryRequired):
            mark.require_clear(root)
        mark.finish_verified(root, NONCE, PLUGIN)
        mark.require_clear(root)


def test_partial_marker_is_not_replayed_or_removed(tmp_path):
    root = tmp_path.resolve()
    with exclusive_root(root):
        marker = root / ".anx/install-pending-v1.json"
        marker.write_text("{")
        with pytest.raises(mark.InstallRecoveryRequired):
            mark.require_clear(root)
        with pytest.raises(mark.InstallRecoveryRequired):
            mark.finish_verified(root, NONCE, PLUGIN)
        assert marker.read_text() == "{"
