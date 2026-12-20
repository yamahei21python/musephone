"""録音プロセス予期しないEOF時の自己修復・VM通知テスト。"""
import json
import subprocess
import tempfile
import threading
import time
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


class FakeManagedProc:
    def __init__(self, wait_timeout=False):
        self.stdin = mock.Mock()
        self.stderr = mock.Mock()
        self.terminated = False
        self.killed = False
        self.waits = []
        self.wait_timeout = wait_timeout

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_timeout and not self.killed:
            raise subprocess.TimeoutExpired("pw-play", timeout)
        return 0

    def kill(self):
        self.killed = True


class _BatchFakeStdout:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def read(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        return b""


class _BatchFakeProc:
    def __init__(self, chunks):
        self.stdout = _BatchFakeStdout(chunks)
        self.stderr = []
        self.terminated = False

    def terminate(self):
        self.terminated = True


class TestPlayerCleanupAndSendFailure(unittest.TestCase):
    def _bridge(self, tmp):
        b = make_bridge(tmp)
        self.addCleanup(b.user_raw.close)
        self.addCleanup(b.ai_raw.close)
        self.addCleanup(b.elog.close)
        return b

    def test_player_error_terminates_and_closes_streams(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeManagedProc()
            b.play_proc = proc
            b.play_sink = "sco-sink"
            b._on_player_error(proc, BrokenPipeError("gone"))
            self.assertTrue(proc.terminated)
            self.assertEqual(proc.waits, [2.0])
            proc.stdin.close.assert_called_once()
            proc.stderr.close.assert_called_once()
            self.assertIsNone(b.play_proc)
            self.assertIsNone(b.play_sink)
            self.assertIn({"event": "player_eof", "sink": "sco-sink"},
                          b.link.ctrl)

    def test_player_error_kills_on_wait_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeManagedProc(wait_timeout=True)
            b.play_proc = proc
            b.play_sink = "sco-sink"
            b._on_player_error(proc, BrokenPipeError("gone"))
            self.assertTrue(proc.terminated)
            self.assertTrue(proc.killed)
            self.assertEqual(len(proc.waits), 2)
            proc.stdin.close.assert_called_once()
            proc.stderr.close.assert_called_once()

    def test_stop_audio_uses_common_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeManagedProc()
            b.play_proc = proc
            b.play_sink = "sco-sink"
            b._stop_audio("play")
            self.assertTrue(proc.terminated)
            self.assertEqual(proc.waits, [2.0])
            proc.stdin.close.assert_called_once()
            proc.stderr.close.assert_called_once()
            self.assertIsNone(b.play_proc)
            self.assertIsNone(b.play_sink)

    def test_player_error_clears_under_play_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            proc = FakeManagedProc()
            b.play_proc = proc
            b.play_sink = "sco-sink"
            b._play_lock.acquire()
            done = threading.Event()

            def run():
                b._on_player_error(proc, BrokenPipeError("gone"))
                done.set()
            t = threading.Thread(target=run)
            t.start()
            time.sleep(0.05)
            self.assertIs(b.play_proc, proc)
            self.assertFalse(done.is_set())
            b._play_lock.release()
            t.join(timeout=2)
            self.assertTrue(done.is_set())
            self.assertIsNone(b.play_proc)

    def test_send_batch_failure_clears_stops_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp)
            frame = b"\x00" * pi_bridge.FRAME_BYTES
            proc = _BatchFakeProc([frame] * pi_bridge.BATCH_FRAMES)
            b.rec_proc = proc
            b.rec_source = "sco-src"
            b.enc = mock.Mock()
            b.enc.encode.return_value = b"opus"
            with mock.patch.object(b.link, "send_batch",
                                   side_effect=RuntimeError("link down"),
                                   create=True):
                b._rec_loop(proc)
            self.assertIsNone(b.rec_proc)
            self.assertIsNone(b.rec_source)
            self.assertTrue(proc.terminated)
            self.assertIn({"event": "recorder_failed", "source": "sco-src",
                           "reason": "send_failed"}, b.link.ctrl)
            events = [e["event"] for e in read_events(b)]
            self.assertIn("recorder_failed", events)
            self.assertTrue(any(e["kind"] == "send_user_audio_error"
                                for e in b.pi_errors))


if __name__ == "__main__":
    unittest.main()
