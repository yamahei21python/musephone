"""report.py の session保持・number=None防御・write_summary再試行テスト。"""
import os
import tempfile
import unittest
import wave
from unittest import mock

import helpers  # noqa: F401
import report
import test_call


def _cleanup_orch(orch):
    try:
        orch.elog.close()
    except Exception:
        pass
    try:
        os.remove(orch.elog.path)
    except OSError:
        pass


class TestBuildSummary(unittest.TestCase):
    def test_summary_keeps_session(self):
        orch = test_call.Orchestrator(dial=False,
                                      save_prefix="test-report-session")
        try:
            summary = report.build_summary(orch)
            self.assertEqual(summary["session"], orch.elog.session)
            self.assertTrue(summary["session"])
        finally:
            _cleanup_orch(orch)

    def test_summary_number_none_is_safe(self):
        orch = test_call.Orchestrator(dial=False,
                                      save_prefix="test-report-num")
        try:
            orch.number = None
            summary = report.build_summary(orch)
            self.assertIsNone(summary["number_last4"])
        finally:
            _cleanup_orch(orch)


class TestSaveNumberNone(unittest.TestCase):
    def test_save_with_number_none(self):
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
                self.title = "記録"
                self.number = None
                self.offhook_at = 1.0
                self.answered_speech_at = 2.0
                self.first_ai_at = 3.0
                self.gate_discarded = 0
                self.gate_released = True
                self.failure_reason = None
                self.conversation_established = lambda: True
                self.transcripts = []
                self.events = []
                self.save_prefix = "test-report-none"
                self.user_frames = 1
                self.ai_frames = 1
                self.elog = _Elog()
                self.now = lambda: 4.0

            def log(self, *a):
                pass

        with tempfile.TemporaryDirectory() as td:
            orch = _Orch()
            with mock.patch.object(report, "HERE", td):
                report.save(orch)
            with open(os.path.join(
                    td, "test-report-none-transcript.md")) as f:
                content = f.read()
        self.assertIn("宛先: 末尾不明", content)


class TestWriteSummaryRetry(unittest.TestCase):
    def test_failure_emits_and_allows_retry(self):
        class _Elog:
            session = "s1"

            def __init__(self):
                self.events = []
                self.closed = 0

            def emit(self, ev, data=None):
                self.events.append((ev, data))

            def close(self):
                self.closed += 1

        class _Orch:
            save_prefix = "test-report-retry"

            def __init__(self):
                self._summary_written = False
                self.elog = _Elog()

        orch = _Orch()
        fake_summary = {"session": "s1", "kind": "dry_run",
                        "timing": {"durations_s": {}}}
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(report, "HERE", td), \
                mock.patch.object(report, "build_summary",
                                  return_value=fake_summary):
            with mock.patch.object(report, "append_index",
                                   side_effect=RuntimeError("disk full")):
                report.write_summary(orch)
            self.assertFalse(orch._summary_written)
            self.assertIn("summary_write_failed",
                          [e for e, _ in orch.elog.events])
            self.assertNotIn("summary_written",
                             [e for e, _ in orch.elog.events])
            self.assertEqual(orch.elog.closed, 1)
            # 失敗後も再試行できる
            report.write_summary(orch)
            self.assertTrue(orch._summary_written)
            self.assertIn("summary_written",
                          [e for e, _ in orch.elog.events])
            self.assertTrue(os.path.exists(
                os.path.join(td, "test-report-retry-summary.json")))
            # 成功後の再呼び出しは何もしない
            report.write_summary(orch)
            self.assertEqual(orch.elog.closed, 2)


class TestWriteWav(unittest.TestCase):
    def test_default_rate_16000_and_bytes_roundtrip(self):
        pcm = bytes(range(256)) * 4
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "out.wav")
            report.write_wav(path, pcm)
            with wave.open(path, "rb") as w:
                self.assertEqual(w.getframerate(), 16000)
                self.assertEqual(w.getnchannels(), 1)
                self.assertEqual(w.getsampwidth(), 2)
                self.assertEqual(w.readframes(w.getnframes()), pcm)

    def test_custom_rate(self):
        pcm = b"\x01\x02\x03\x04" * 8
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "out24k.wav")
            report.write_wav(path, pcm, rate=24000)
            with wave.open(path, "rb") as w:
                self.assertEqual(w.getframerate(), 24000)
                self.assertEqual(w.getnframes(), len(pcm) // 2)
                self.assertEqual(w.readframes(w.getnframes()), pcm)


if __name__ == "__main__":
    unittest.main()
