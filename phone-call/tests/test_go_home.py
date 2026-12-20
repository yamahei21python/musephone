#!/usr/bin/env python3
"""ホーム画面開始・終了 (本人恒常指示 2026-12-20) のテスト。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pi_bridge


class TestGoHome(unittest.TestCase):
    def test_go_home_sends_keyevent_3(self):
        with mock.patch.object(pi_bridge.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(pi_bridge.go_home(sleep=lambda s: None))
            run.assert_called_once()
            self.assertEqual(
                run.call_args[0][0],
                ["adb", "shell", "input", "keyevent", "3"])

    def test_go_home_failure_is_false(self):
        with mock.patch.object(pi_bridge.subprocess, "run",
                               side_effect=OSError("no adb")):
            self.assertFalse(pi_bridge.go_home(sleep=lambda s: None))

    def test_precheck_and_session_end_call_go_home(self):
        # 呼び出し箇所が消えていないことをソースで担保
        src = open(os.path.join(os.path.dirname(__file__), "..",
                                "pi_bridge.py")).read()
        self.assertIn('"when": "precheck_start"', src)
        self.assertIn('"when": "session_end"', src)


if __name__ == "__main__":
    unittest.main()
