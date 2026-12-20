"""Gemini Live 実接続テスト（ネットワーク必須・無料枠消費）。

通常の unittest discover では skip される。実行するには:
  MUSEPHONE_LIVE_TEST=1 python3 -m unittest tests.test_live_network -v
実発信はしない。接続は1回、短時間のみ。
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from gemini_live import RealLiveClient


@unittest.skipUnless(os.environ.get("MUSEPHONE_LIVE_TEST") == "1",
                     "network test: set MUSEPHONE_LIVE_TEST=1")
class TestLiveNetwork(unittest.TestCase):
    def test_text_input_audio_response(self):
        job = {"owner": "依頼者", "questions": ["在庫と値段を確認する"]}
        client = RealLiveClient(job)
        try:
            t0 = time.monotonic()
            msg = client.connect()
            self.assertIn("setupComplete", msg)
            self.assertLess(time.monotonic() - t0, 20)
            client.send_text("こんにちは。短く返事をしてください。")
            pcm, transcripts, events = client.collect_turn(timeout=40)
            self.assertGreater(len(pcm), 0, "audio response expected")
            out = "".join(t for k, t in transcripts
                          if k == "outputTranscription")
            self.assertIn("AIアシスタント", out)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
