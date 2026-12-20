"""待機ゲートのオフラインテスト（ネットワーク不要）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from mock_call import GatedPlayer
from gemini_live import build_system_prompt


class TestGatedPlayer(unittest.TestCase):
    def test_discards_until_release(self):
        gate = GatedPlayer()
        self.assertFalse(gate.feed(b"\x01\x00" * 100, at=1.0))
        self.assertEqual(gate.discarded_bytes, 200)
        self.assertEqual(len(gate.played), 0)
        gate.release()
        self.assertTrue(gate.feed(b"\x01\x00" * 100, at=2.0))
        self.assertEqual(len(gate.played), 200)
        self.assertEqual(gate.first_played_at, 2.0)

    def test_reset_turn_rearms_gate(self):
        gate = GatedPlayer()
        gate.release()
        gate.feed(b"\x01\x00" * 10, at=1.0)
        gate.reset_turn()
        self.assertFalse(gate.feed(b"\x01\x00" * 10, at=2.0))
        self.assertIsNone(gate.first_played_at)

    def test_prompt_has_wait_rule(self):
        prompt = build_system_prompt({"owner": "テスト氏名", "questions": ["在庫確認"]})
        self.assertIn("店舗名を名乗る", prompt)
        self.assertIn("発話しない", prompt)
        # 本人恒常指示: 名前はプロンプトに混入しない (owner指定でも)
        self.assertNotIn("テスト氏名", prompt)
        self.assertNotIn("テストシメイ", prompt)
        self.assertIn("すみません", prompt)
        self.assertIn("聞かれても出さない", prompt)


if __name__ == "__main__":
    unittest.main()
