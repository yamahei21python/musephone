"""gemini-3.8-live既定化のテスト。実ネットワークなし。

背景 (2026-12-20): gemini-4-liveは実通話job=6/7/8で3回連続Live切断、
再現プローブでも切断頻発。本人指示で3.8-liveへ変更。3.8-liveは
thinkingLevel非対応 (setup 1007拒否を実測) のためthinking指定なし。
反響対策の音量制御は tests/test_volume_control.py 参照
(settings最小化は実音量に効かず廃止、通話中音量キー方式へ)。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gemini_live
from gemini_live import build_setup_message

JOB = {"purpose": "サンプル錠剤120錠の在庫と値段確認",
       "store_name": "サンプル薬局中央店",
       "questions": ["サンプル錠剤120錠の在庫と値段"]}


class TestDefaultModel(unittest.TestCase):
    def test_default_is_38_live(self):
        self.assertEqual(gemini_live.LIVE_MODEL, "models/gemini-3.8-live")

    def test_default_thinking_none(self):
        # 3.8-liveはthinkingLevel指定でsetupが1007拒否される
        self.assertIsNone(gemini_live.DEFAULT_THINKING)

    def test_setup_has_no_thinking_config(self):
        s = build_setup_message(JOB)["setup"]
        self.assertEqual(s["model"], "models/gemini-3.8-live")
        self.assertNotIn("thinkingConfig", s["generationConfig"])

    def test_setup_keeps_vocab_and_language(self):
        s = build_setup_message(JOB)["setup"]
        vocab = s["inputAudioTranscription"]["customVocabulary"]
        self.assertIn("サンプル薬局中央店", vocab)
        self.assertEqual(s["inputAudioTranscription"]["languageCodes"],
                         ["ja-JP"])



if __name__ == "__main__":
    unittest.main()
