import unittest

import helpers  # noqa: F401
import gemini_live
import store_call
from conversation_control import (ConversationStageTracker,
                                  GreetingFallbackMonitor, NarrationFilter,
                                  classify_turn_text)
from jobs import JobQueue

JOB = {"owner": "依頼者",
       "purpose": "サンプル薬局中央店への在庫確認（店員役テスト）",
       "questions": ["サンプル錠剤120錠の在庫と値段"]}


class TestClassify(unittest.TestCase):
    def test_job5_narration_chunks(self):
        # job=5 の実際の出力文字起こしチャンク
        self.assertEqual(classify_turn_text("相手が店舗"), "narration")
        self.assertEqual(classify_turn_text("（相手が店舗名を名乗る"),
                         "narration")
        self.assertEqual(classify_turn_text("（まだ店舗の明確"),
                         "narration")

    def test_legit_greeting(self):
        self.assertEqual(
            classify_turn_text("お忙しいところすみません、AIアシスタントです"),
            "legit")
        self.assertEqual(classify_turn_text("お電話口でお待ちしております"),
                         "legit")
        self.assertEqual(classify_turn_text("ありがとうございます。120錠は"),
                         "legit")

    def test_insufficient_material(self):
        self.assertIsNone(classify_turn_text(""))
        self.assertIsNone(classify_turn_text("はい"))


class TestNarrationFilter(unittest.TestCase):
    PCM = b"\x01\x00" * 1600  # 100ms

    def test_narration_turn_dropped(self):
        f = NarrationFilter()
        # 音声が文字起こしより先行するケース (job=5 1ターン目)
        self.assertEqual(f.feed_audio(self.PCM, now=0.0), [])
        self.assertEqual(f.feed_audio(self.PCM, now=0.1), [])
        self.assertEqual(f.feed_transcript("相手が店舗", now=0.8), [])
        self.assertEqual(f.feed_audio(self.PCM, now=0.9), [])
        self.assertEqual(f.turn_complete(now=1.0), [])
        self.assertEqual(f.dropped_turns, 1)
        self.assertEqual(f.dropped_bytes, len(self.PCM) * 3)

    def test_transcript_first_narration_dropped(self):
        f = NarrationFilter()
        self.assertEqual(f.feed_transcript("（まだ店舗の明確", now=0.0), [])
        self.assertEqual(f.feed_audio(self.PCM, now=0.1), [])
        f.turn_complete(now=0.5)
        self.assertEqual(f.dropped_turns, 1)

    def test_legit_turn_released(self):
        f = NarrationFilter()
        self.assertEqual(f.feed_audio(self.PCM, now=0.0), [])
        out = f.feed_transcript("お忙しいところすみません", now=0.5)
        self.assertEqual(out, [self.PCM])
        # 解放後は素通し
        self.assertEqual(f.feed_audio(self.PCM, now=0.6), [self.PCM])
        f.turn_complete(now=1.0)
        self.assertEqual(f.dropped_turns, 0)
        self.assertEqual(f.released_turns, 1)

    def test_timeout_fail_open(self):
        f = NarrationFilter(hold_timeout=1.2)
        self.assertEqual(f.feed_audio(self.PCM, now=0.0), [])
        self.assertEqual(f.update(now=1.0), [])
        self.assertEqual(f.update(now=1.3), [self.PCM])
        self.assertEqual(f.timeout_releases, 1)

    def test_next_turn_after_drop(self):
        f = NarrationFilter()
        f.feed_transcript("相手が店舗名を名乗るまで待機します", now=0.0)
        f.turn_complete(now=0.5)
        out = f.feed_transcript("お忙しいところすみません", now=1.0)
        self.assertEqual(out, [])  # まだ音声なし
        self.assertEqual(f.feed_audio(self.PCM, now=1.1), [self.PCM])


class TestStageTrackerDocStages(unittest.TestCase):
    def test_purpose_to_answer_without_awaiting_answer(self):
        t = ConversationStageTracker()
        t.feed("user", "サンプル薬局中央店です", 1.0)
        t.feed("ai", "在庫と値段を確認させてください", 2.0)
        t.feed("user", "120錠はありません", 3.0)
        stages = [stage for _t, stage in t.transitions]
        self.assertEqual(stages, ["greeting", "purpose", "answer"])
        self.assertNotIn("awaiting_answer", stages)


class TestGreetingFallback(unittest.TestCase):
    def test_fires_after_gate_and_silence(self):
        m = GreetingFallbackMonitor()
        m.note_gate_released(10.0)
        self.assertIsNone(m.update(16.9))
        self.assertEqual(m.update(17.0), "fallback_greeting")
        # 2回目は8秒後
        self.assertIsNone(m.update(24.9))
        self.assertEqual(m.update(25.0), "fallback_greeting")
        self.assertIsNone(m.update(40.0))  # 上限2回

    def test_long_user_speech_postpones(self):
        m = GreetingFallbackMonitor()
        m.note_gate_released(0.0)
        m.note_user_speech(6.0)  # 相手が長く話している
        self.assertIsNone(m.update(7.0))
        self.assertEqual(m.update(10.0), "fallback_greeting")

    def test_greeting_started_stops(self):
        m = GreetingFallbackMonitor()
        m.note_gate_released(0.0)
        m.note_greeting_started(2.0)
        self.assertIsNone(m.update(30.0))


class TestScriptPromptAndVocabulary(unittest.TestCase):
    def test_extract_vocabulary(self):
        vocab = gemini_live.extract_vocabulary(JOB)
        for term in ("サンプル薬局中央店", "サンプル",
                     "サンプル錠剤", "サンプル", "120錠"):
            self.assertIn(term, vocab)

    def test_extract_vocabulary_store_fragments(self):
        # docstring記載の断片 (カタカナ語幹・漢字+店) と一致する
        vocab = gemini_live.extract_vocabulary(JOB)
        self.assertEqual(
            vocab,
            ["サンプル薬局中央店", "サンプル", "薬局中央店",
             "サンプル薬局中央", "サンプル錠剤", "120錠"])

    def test_prompt_has_script_and_vocab(self):
        p = gemini_live.build_system_prompt(JOB)
        for kw in ("会話の台本", "想定語彙", "サンプル薬局中央店",
                   "サンプル錠剤", "復唱確認", "お礼・終了",
                   "音声で読み上げない", "聞き取れなくても",
                   "AIアシスタントです", "挨拶は最小限"):
            self.assertIn(kw, p)

    def test_setup_custom_vocabulary(self):
        s = gemini_live.build_setup_message(JOB)["setup"]
        vocab = s["inputAudioTranscription"]["customVocabulary"]
        self.assertIn("サンプル薬局中央店", vocab)
        self.assertEqual(s["inputAudioTranscription"]["languageCodes"],
                         ["ja-JP"])
        s2 = gemini_live.build_setup_message(
            JOB, custom_vocabulary=False)["setup"]
        self.assertNotIn("customVocabulary", s2["inputAudioTranscription"])

    def test_store_job_vocabulary_roundtrip(self):
        q = JobQueue(":memory:")
        job_id = q.enqueue("0661435938", JOB["purpose"], JOB["questions"],
                           vocabulary=["サンプル薬局中央店"])
        job = q.get(job_id)
        self.assertEqual(job["vocabulary"], ["サンプル薬局中央店"])
        d = store_call.store_job_dict(job)
        self.assertIn("サンプル薬局中央店",
                      gemini_live.extract_vocabulary(d))


if __name__ == "__main__":
    unittest.main()
