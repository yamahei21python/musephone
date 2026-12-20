"""待機ゲートのオフラインテスト（ネットワーク不要）。"""
import threading
import time
import unittest

import helpers  # noqa: F401
import mock_call
from mock_call import GatedPlayer
from gemini_live import build_system_prompt


class TestSilenceSenderControl(unittest.TestCase):
    class _Client:
        def __init__(self):
            self.sent = []

        def send_audio(self, data):
            self.sent.append(len(data))

    def test_send_silence_stops_immediately_when_set(self):
        client = self._Client()
        ev = threading.Event()
        ev.set()
        t0 = time.monotonic()
        mock_call.send_silence(client, 5.0, stop_event=ev)
        self.assertEqual(client.sent, [])
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_start_sender_join_and_stop(self):
        client = self._Client()
        thread, stop = mock_call.start_silence_sender(client, 5.0)
        try:
            deadline = time.monotonic() + 1.0
            while not client.sent and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(client.sent)
        finally:
            stop.set()
            thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        count = len(client.sent)
        stop.set()
        time.sleep(0.15)
        self.assertEqual(len(client.sent), count)  # 停止後は送信しない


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
