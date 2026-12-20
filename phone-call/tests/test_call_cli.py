"""call.py の run 例外捕捉・watch の絶対上限/None連続検知テスト。"""
import argparse
import subprocess
import unittest
from unittest import mock

import helpers  # noqa: F401
import call as callmod


class TestRunErrors(unittest.TestCase):
    def test_run_catches_timeout_and_oserror(self):
        with mock.patch.object(callmod.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(
                                   ["adb"], 30)):
            self.assertEqual(callmod.run(["adb", "devices"], False), "")
        with mock.patch.object(callmod.subprocess, "run",
                               side_effect=OSError("adb not found")):
            self.assertEqual(callmod.run(["adb", "devices"], False), "")

    def test_run_success_and_nonzero(self):
        ok = mock.Mock(stdout="out", stderr="", returncode=0)
        with mock.patch.object(callmod.subprocess, "run", return_value=ok):
            self.assertEqual(callmod.run(["adb"], False), "out")
        ng = mock.Mock(stdout="", stderr="err", returncode=1)
        with mock.patch.object(callmod.subprocess, "run", return_value=ng):
            self.assertEqual(callmod.run(["adb"], False), "")


class TestWatchLimits(unittest.TestCase):
    def test_hard_limit_stops_and_hangups_even_if_never_offhook(self):
        commands = []
        fake_now = [1000.0]

        def fake_run(cmd, dry):
            commands.append(cmd)
            return "mCallState=1"

        args = argparse.Namespace(serial=None, max_seconds=10,
                                  execute=True, approved=True)
        with mock.patch.object(callmod, "run", side_effect=fake_run), \
                mock.patch.object(callmod.time, "time",
                                  side_effect=lambda: fake_now[0]), \
                mock.patch.object(callmod.time, "sleep",
                                  side_effect=lambda s: fake_now.__setitem__(
                                      0, fake_now[0] + 100)):
            callmod.cmd_watch(args)
        self.assertTrue(any("keyevent" in c and "6" in c for c in commands),
                        commands)

    def test_consecutive_none_stops_monitoring(self):
        states = []

        def fake_state(serial):
            states.append(1)
            return None

        with mock.patch.object(callmod, "call_state",
                               side_effect=fake_state), \
                mock.patch.object(callmod.time, "sleep"), \
                mock.patch.object(callmod, "cmd_hangup") as hangup:
            callmod.cmd_watch(argparse.Namespace(serial=None, max_seconds=300,
                                                 execute=True,
                                                 approved=True))
        self.assertEqual(len(states), callmod.MAX_NONE_STREAK)
        hangup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
