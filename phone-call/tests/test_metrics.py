#!/usr/bin/env python3
"""時間計測・ログ強化 (2026-12-20) のモックテスト。実発信なし。"""
import json
import os
import tempfile
import unittest

import helpers  # noqa: F401
from metrics import (Distribution, JitterEstimator, SecondSeries,
                     StateTransitions, TimingTracker, TurnTracker,
                     append_index, clock_offset, render_summary_markdown)


class TestDistribution(unittest.TestCase):
    def test_percentiles(self):
        d = Distribution()
        for v in range(1, 101):
            d.add(v)
        s = d.summary()
        self.assertEqual(s["count"], 100)
        self.assertAlmostEqual(s["p50"], 50.5, places=1)
        self.assertAlmostEqual(s["p95"], 95.05, places=1)
        self.assertEqual(s["max"], 100)

    def test_cap_thinning(self):
        d = Distribution(cap=100)
        for v in range(10000):
            d.add(v)
        self.assertEqual(d.count, 10000)
        self.assertLessEqual(len(d.vals), 100)


class TestJitter(unittest.TestCase):
    def test_gap_and_seq(self):
        j = JitterEstimator()
        j.note_frame(0.0, seq=0)
        j.note_frame(0.02, seq=1)
        j.note_frame(0.04, seq=3)   # seq2欠落
        j.note_frame(0.24, seq=4)   # 200ms gap
        j.note_frame(0.26, seq=4)   # 順序逆転/重複
        s = j.summary()
        self.assertEqual(s["seq_missing"], 1)
        self.assertEqual(s["seq_out_of_order"], 1)
        self.assertEqual(s["gaps_over_60ms"], 1)
        self.assertAlmostEqual(s["max_gap_ms"], 200.0, places=0)
        self.assertGreater(s["jitter_ms"], 0)


class TestTiming(unittest.TestCase):
    def test_spans(self):
        t = TimingTracker()
        t.mark("session_start", 0)
        t.mark("dial_requested", 10)
        t.mark("offhook", 12)
        t.mark("sco_nodes_first", 13.6)
        t.mark("gate_released", 15)
        t.mark("first_ai_audio", 15.8)
        d = t.durations()
        self.assertEqual(d["dial_to_offhook"], 2.0)
        self.assertEqual(d["offhook_to_sco_nodes"], 1.6)
        self.assertEqual(d["gate_to_first_ai"], 0.8)

    def test_first_mark_wins(self):
        t = TimingTracker()
        t.mark("offhook", 1.0)
        t.mark("offhook", 2.0)
        self.assertEqual(t.marks["offhook"], 1.0)
        t.mark("offhook", 2.0, overwrite=True)
        self.assertEqual(t.marks["offhook"], 2.0)


class TestTurns(unittest.TestCase):
    def test_response_latency(self):
        tr = TurnTracker()
        # 相手発話 1.0〜2.0s (RMS高), 無音で終了確定
        for i in range(50):
            tr.note_user_frame(1.0 + i * 0.02, 2000)
        for i in range(30):
            tr.note_user_frame(2.0 + i * 0.02, 0)
        # AI音声 2.8sから50フレーム
        for i in range(50):
            tr.note_ai_frame(2.8 + i * 0.02)
        tr.note_turn_complete(3.9)
        s = tr.summary()
        self.assertEqual(len(s["turns"]), 1)
        turn = s["turns"][0]
        self.assertAlmostEqual(turn["response_latency_s"], 0.82, places=2)
        self.assertAlmostEqual(turn["ai_audio_s"], 1.0, places=2)
        self.assertEqual(s["response_latency_ms"]["count"], 1)


class TestSeriesAndState(unittest.TestCase):
    def test_second_series(self):
        ss = SecondSeries()
        ss.add(0.1, rms=1000, gain=1.5)
        ss.add(0.5, rms=3000, gain=1.2)
        ss.add(1.1, rms=0, gain=1.2)
        out = ss.summary()
        self.assertEqual(out[0]["rms_mean"], 2000)
        self.assertEqual(out[0]["rms_max"], 3000)
        self.assertEqual(out[0]["gain_min"], 1.2)
        self.assertEqual(len(out), 2)

    def test_rms_mean_uses_rms_sample_count(self):
        ss = SecondSeries()
        ss.add(0.1, rms=800, gain=1.0)
        ss.add(0.2, gain=2.0)     # RMS未観測は平均に含めない
        ss.add(0.3, rms=1200)
        out = ss.summary()
        self.assertEqual(out[0]["rms_mean"], 1000)
        self.assertEqual(out[0]["rms_max"], 1200)
        self.assertEqual(out[0]["n"], 3)

    def test_rms_mean_none_when_unobserved(self):
        ss = SecondSeries()
        ss.add(0.5, gain=1.5)
        out = ss.summary()
        self.assertIsNone(out[0]["rms_mean"])
        self.assertIsNone(out[0]["rms_max"])
        self.assertEqual(out[0]["gain_last"], 1.5)

    def test_state_transitions(self):
        st = StateTransitions()
        self.assertTrue(st.note(1.0, True))
        self.assertFalse(st.note(1.5, True))
        self.assertTrue(st.note(3.0, False))
        s = st.summary(now=4.0)
        self.assertEqual(s["on_count"], 1)
        self.assertEqual(s["total_on_s"], 2.0)


class TestClockAndSummary(unittest.TestCase):
    def test_clock_offset(self):
        # Pi時計がVMより0.5秒進み、片道50ms
        r = clock_offset(100.0, 100.55, 100.56, 100.11)
        self.assertAlmostEqual(r["offset_pi_minus_vm_s"], 0.5, places=2)
        self.assertAlmostEqual(r["rtt_s"], 0.10, places=2)

    def test_render_and_index(self):
        summary = {
            "session": "20261220-000000", "ts": "2026-12-20T00:00:00+0900",
            "kind": "dry_run", "save_prefix": "test-call", "dial": False,
            "conversation_established": False, "failure_reason": None,
            "timing": {"marks_s": {"session_start": 0},
                       "durations_s": {"precheck_total": 12.3}},
            "bt_reset": {"duration_s": 12.1},
            "clock_sync": {"offset_pi_minus_vm_s": 0.01, "rtt_s": 0.33},
            "turns": {"turns": [], "response_latency_ms": {"count": 0}},
            "user_frame_arrival": {"frames": 0},
            "ai_frame_send": {"frames": 0},
            "echo_mute": {"on_count": 0, "total_on_s": 0},
            "live_events": {}, "errors": [],
        }
        md = render_summary_markdown(summary)
        self.assertIn("precheck_total", md)
        self.assertIn("bt_reset", md)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "sessions-index.jsonl")
            row = append_index(path, summary)
            self.assertEqual(row["bt_reset_s"], 12.1)
            with open(path) as f:
                self.assertEqual(json.loads(f.readline())["session"],
                                 "20261220-000000")


class TestOrchestratorSummary(unittest.TestCase):
    def test_write_summary_files(self):
        # Orchestrator生成だけ (発信なし)。サマリ生成を確認し後始末する
        import test_call
        o = test_call.Orchestrator(dial=False, save_prefix="test-metrics")
        o.timing.mark("precheck_start", 1.0)
        o.timing.mark("precheck_end", 13.2)
        o.write_summary()
        stamp = o.elog.session
        paths = [os.path.join(test_call.HERE, f"test-metrics-summary-{stamp}.json"),
                 os.path.join(test_call.HERE, f"test-metrics-summary-{stamp}.md"),
                 os.path.join(test_call.HERE, "test-metrics-summary.json"),
                 os.path.join(test_call.HERE, "test-metrics-summary.md"),
                 os.path.join(test_call.HERE, "test-metrics-events.jsonl")]
        try:
            for p in paths:
                self.assertTrue(os.path.exists(p), p)
            with open(paths[0]) as f:
                summary = json.load(f)
            self.assertEqual(
                summary["timing"]["durations_s"]["precheck_total"], 12.2)
            self.assertEqual(summary["kind"], "dry_run")
        finally:
            for p in paths:
                try:
                    os.remove(p)
                except OSError:
                    pass


class TestReportSaveSanitize(unittest.TestCase):
    def test_save_masks_phone_before_writing(self):
        import report
        from unittest import mock

        class _Timing:
            def __init__(self):
                self.marks = {}

            def mark(self, name, t, overwrite=False):
                self.marks[name] = t

            def durations(self):
                return {}

        class _Elog:
            session = "s1"

            def __init__(self):
                self.events = []

            def emit(self, ev, data=None):
                self.events.append((ev, data))

        class _Orch:
            def __init__(self):
                self.timing = _Timing()
                self.user_pcm = bytearray(b"\x00\x00" * 10)
                self.ai_pcm = bytearray(b"\x00\x00" * 10)
                self.title = "記録 09012345678"
                self.number = "09012345678"
                self.offhook_at = 1.0
                self.answered_speech_at = 2.0
                self.first_ai_at = 3.0
                self.gate_discarded = 0
                self.gate_released = True
                self.failure_reason = None
                self.conversation_established = lambda: True
                self.transcripts = [(1.0, "user", "電話 090-1234-5678 です")]
                self.events = [(2.0, "log", "call 09012345678")]
                self.save_prefix = "test-report-sanitize"
                self.user_frames = 1
                self.ai_frames = 1
                self.now = lambda: 4.0

            def log(self, *a):
                pass

        with tempfile.TemporaryDirectory() as td:
            orch = _Orch()
            orch.elog = _Elog()
            with mock.patch.object(report, "HERE", td):
                report.save(orch)
            with open(os.path.join(td,
                                   "test-report-sanitize-transcript.md")) as f:
                content = f.read()
        self.assertNotIn("09012345678", content)
        self.assertNotIn("090-1234-5678", content)
        self.assertIn("***5678", content)
        self.assertIn("記録 ***5678", content)


if __name__ == "__main__":
    unittest.main()
