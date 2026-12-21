import unittest
from unittest.mock import Mock, patch

from agent_nexus import supervisor as s


class WindowsLiveness(unittest.TestCase):
    def check(self,platform,proc,rt):
        with patch.object(s.sys,"platform",platform),patch.object(s.psutil,"Process",return_value=proc):
            return s.Supervisor._alive(None,rt)

    def test_windows_no_redundant_whole_system_status(self):
        proc=Mock();proc.create_time.return_value=400;proc.is_running.return_value=True
        self.assertTrue(self.check("win32",proc,s.Runtime(pid=30,create_time=400)))
        proc.status.assert_not_called()
        proc.create_time.assert_called_once()
        proc.is_running.assert_called_once()

    def test_reused_or_dead_pid_is_rejected(self):
        proc=Mock();proc.create_time.return_value=450;proc.is_running.return_value=True
        self.assertFalse(self.check("win32",proc,s.Runtime(pid=30,create_time=400)))
        proc.is_running.assert_not_called()
        proc.create_time.return_value=400;proc.is_running.return_value=False
        self.assertFalse(self.check("win32",proc,s.Runtime(pid=30,create_time=400)))
        proc.status.assert_not_called()

    def test_unix_zombie_rule_and_child_exit_unchanged(self):
        proc=Mock();proc.create_time.return_value=400;proc.is_running.return_value=True
        proc.status.return_value=s.psutil.STATUS_ZOMBIE
        self.assertFalse(self.check("linux",proc,s.Runtime(pid=30,create_time=400)))
        proc.status.assert_called_once()
        child=Mock();child.poll.return_value=17
        old=s.Runtime(pid=30,proc=child)
        self.assertFalse(self.check("win32",proc,old));self.assertEqual(old.exit_code,17)
