import os
import sys
import unittest

import helpers  # noqa: F401
from pi_bridge import ScoWatchdog, SCO_WATCHDOG_TIMEOUT_S


class TestScoWatchdog(unittest.TestCase):
    def test_nodes_appear_in_time(self):
        w = ScoWatchdog()
        w.start(100.0)
        self.assertIsNone(w.update(103.0, True))
        self.assertIsNone(w.update(120.0, False))  # 以後発火しない

    def test_timeout_only_no_profile_switch(self):
        # 通話中のプロファイル切替はeSCO競合を踏むため廃止 (2026-12-20)。
        # 5秒時点では何もせず、12秒でtimeoutのみ。
        w = ScoWatchdog(timeout_after=SCO_WATCHDOG_TIMEOUT_S)
        w.start(0.0)
        self.assertIsNone(w.update(4.9, False))
        self.assertIsNone(w.update(5.0, False))
        self.assertIsNone(w.update(11.9, False))
        self.assertEqual(w.update(12.0, False), "timeout")
        self.assertIsNone(w.update(13.0, False))  # 1回だけ

    def test_nodes_before_timeout(self):
        w = ScoWatchdog()
        w.start(0.0)
        self.assertIsNone(w.update(8.0, True))
        self.assertIsNone(w.update(20.0, False))

    def test_not_started(self):
        w = ScoWatchdog()
        self.assertIsNone(w.update(100.0, False))


if __name__ == "__main__":
    unittest.main()
