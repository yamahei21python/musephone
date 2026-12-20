"""録音プロセス予期しないEOF時の自己修復・VM通知テスト。"""
import json
import tempfile
import unittest
from unittest import mock

from helpers import make_bridge
import pi_bridge


class FakeStdout:
    """指定チャンクを順に返し、最後にEOF(b"")を返す。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def read(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        return b""


class FakeProc:
    def __init__(self, chunks=(b"\x00",)):
        self.stdout = FakeStdout(chunks)
        self.stderr = []

    def terminate(self):
        pass


class FakePlayStdin:
    def write(self, data):
        raise BrokenPipeError("gone")

    def flush(self):
        pass


class FakePlayProc:
    def __init__(self):
        self.stdin = FakePlayStdin()
        self.stderr = []


def read_events(b):
    out = []
    with open(b.elog.path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


class TestRecorderRecovery(unittest.TestCase):
    def _bridge(self, tmp):
        b = make_bridge(tmp)
        self.addCleanup(b.user_raw.close)
        self.addCleanup(b.ai_raw.close)
        self.addCleanup(b.elog.close)
        return b

    def test_unexpected_eof_notifies_and_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"
            with mock.patch.object(b, "start_recorder") as start:
                b._rec_loop(proc)
                start.assert_called_once_with("sco-src")
            self.assertIn({"event": "recorder_eof", "source": "sco-src"},
                          b.link.ctrl)
            events = [e["event"] for e in read_events(b)]
            self.assertIn("recorder_eof", events)
            self.assertIn("recorder_restarted", events)

    def test_stop_set_does_not_notify_or_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"
            b.stop = True
            with mock.patch.object(b, "start_recorder") as start:
                b._rec_loop(proc)
                b._on_recorder_eof(proc)
                start.assert_not_called()
            self.assertEqual(b.link.ctrl, [])
            events = [e["event"] for e in read_events(b)]
            self.assertNotIn("recorder_eof", events)
            self.assertNotIn("recorder_restarted", events)

    def test_replaced_proc_does_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            other = FakeProc()
            b.rec_proc = other
            b.rec_source = "sco-src"
            with mock.patch.object(b, "start_recorder") as start:
                b._rec_loop(proc)
                b._on_recorder_eof(proc)
                start.assert_not_called()
            self.assertEqual(b.link.ctrl, [])
            events = [e["event"] for e in read_events(b)]
            self.assertNotIn("recorder_eof", events)

    def test_rec_source_none_does_not_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = None
            with mock.patch.object(b, "start_recorder") as start:
                b._on_recorder_eof(proc)
                start.assert_not_called()
            events = [e["event"] for e in read_events(b)]
            self.assertNotIn("recorder_restarted", events)

    def test_restart_retries_then_gives_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"
            with mock.patch.object(b, "start_recorder",
                                   side_effect=OSError("boom")) as start, \
                    mock.patch.object(pi_bridge.time, "sleep") as sleep:
                b._on_recorder_eof(proc)
                self.assertEqual(start.call_count,
                                 pi_bridge.REC_RESTART_MAX)
                self.assertGreaterEqual(
                    sleep.call_count, pi_bridge.REC_RESTART_MAX - 1)
            events = [e["event"] for e in read_events(b)]
            self.assertIn("recorder_eof", events)
            self.assertNotIn("recorder_restarted", events)

    def test_send_ctrl_exception_is_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"

            def boom(obj):
                raise RuntimeError("link down")
            with mock.patch.object(b.link, "send_ctrl", side_effect=boom), \
                    mock.patch.object(b, "start_recorder") as start:
                b._on_recorder_eof(proc)
                start.assert_called_once_with("sco-src")
            self.assertTrue(any(e["kind"] == "send_recorder_eof_error"
                                for e in b.pi_errors))

    def test_restart_failure_clears_source_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"
            with mock.patch.object(b, "start_recorder",
                                   side_effect=OSError("boom")), \
                    mock.patch.object(pi_bridge.time, "sleep"):
                b._on_recorder_eof(proc)
            self.assertIsNone(b.rec_source)
            self.assertIsNone(b.rec_proc)
            self.assertIn({"event": "recorder_failed",
                           "source": "sco-src",
                           "reason": "restart_failed"}, b.link.ctrl)
            events = [e["event"] for e in read_events(b)]
            self.assertIn("recorder_failed", events)

    def test_restart_rechecks_source_before_later_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeProc()
            b.rec_proc = proc
            b.rec_source = "sco-src"
            calls = []

            def fake_start(src):
                calls.append(src)
                b.rec_source = None  # 再起動中に停止が割り込んだ相当
                raise OSError("boom")

            with mock.patch.object(b, "start_recorder",
                                   side_effect=fake_start), \
                    mock.patch.object(pi_bridge.time, "sleep") as sleep:
                b._on_recorder_eof(proc)
            self.assertEqual(calls, ["sco-src"])
            self.assertEqual(sleep.call_count, 1)
            events = [e["event"] for e in read_events(b)]
            self.assertNotIn("recorder_failed", events)

    def test_liveness_requires_live_procs(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            b.rec_source = "sco-src"
            b.play_sink = "sco-sink"
            b.rec_proc = FakeProc()
            b.play_proc = FakeProc()
            self.assertTrue(b._have_fresh_nodes("sco-sink", "sco-src"))
            b.rec_proc = None
            self.assertFalse(b._have_fresh_nodes("sco-sink", "sco-src"))
            b.rec_proc = FakeProc()
            b.play_proc = None
            self.assertFalse(b._have_fresh_nodes("sco-sink", "sco-src"))

    def test_player_write_error_clears_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakePlayProc()
            b.play_proc = proc
            b.play_sink = "sco-sink"
            b._play_loop(proc)
            self.assertIsNone(b.play_proc)
            self.assertIsNone(b.play_sink)
            self.assertIn({"event": "player_eof", "sink": "sco-sink"},
                          b.link.ctrl)
            events = [e["event"] for e in read_events(b)]
            self.assertIn("player_eof", events)
            self.assertTrue(any(e["kind"] == "player_write_error"
                                for e in b.pi_errors))


if __name__ == "__main__":
    unittest.main()
