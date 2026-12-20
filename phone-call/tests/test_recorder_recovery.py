"""録音プロセス予期しないEOF時の自己修復・VM通知テスト。"""
import json
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import pi_bridge


class FakeLink:
    def __init__(self):
        self.ctrl = []

    def send_ctrl(self, obj):
        self.ctrl.append(obj)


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


def make_bridge(tmp):
    return pi_bridge.Bridge(link=FakeLink(), token="secret-token",
                            raw_dir=tmp)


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


if __name__ == "__main__":
    unittest.main()
