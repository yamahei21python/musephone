"""Live再接続の競合/状態持越しバグ (A1〜A4) 修正の回帰テスト。実ネットワークなし。"""
import threading
import time
import unittest
from unittest import mock

import helpers  # noqa: F401

import test_call
from conversation_control import NarrationFilter

JOB = {"store": "サンプル薬局中央店", "purpose": "在庫確認",
       "questions": ["在庫と値段"]}

_TIMEOUT = object()


def wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    ev = threading.Event()
    while time.time() < deadline:
        if pred():
            return True
        ev.wait(0.01)
    return pred()


class FakeLive:
    def __init__(self, job=None, resumption_handle=None, gate=None,
                 recv_result=_TIMEOUT, on_close=None):
        self.resumption_handle = resumption_handle
        self.sent_audio = []
        self.sent_turns = []
        self.close_info = None
        self.closed = False
        self.gate = gate
        self.recv_result = recv_result
        self.on_close = on_close
        self.recv_entered = threading.Event()

    def connect(self, timeout=20):
        return {"setupComplete": {}}

    def send_audio(self, pcm):
        self.sent_audio.append(pcm)
        return True

    def send_client_turn(self, text):
        self.sent_turns.append(text)

    def recv_json(self, timeout=None):
        self.recv_entered.set()
        if self.gate is not None:
            self.gate.wait(2)
        else:
            threading.Event().wait(0.05)
        if self.recv_result is _TIMEOUT:
            raise TimeoutError
        return self.recv_result

    def close(self):
        self.closed = True
        if self.on_close is not None:
            self.on_close()


class TestDisconnectLock(unittest.TestCase):
    def test_concurrent_disconnect_single_reconnect(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-a1")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            created = []
            flag_at_close = []
            gate = threading.Event()

            class SlowConnectLive(FakeLive):
                def connect(self, timeout=20):
                    gate.wait(2)
                    return {"setupComplete": {}}

            def factory(job, resumption_handle=None):
                c = SlowConnectLive(job, resumption_handle)
                created.append(c)
                return c

            old = FakeLive(
                JOB, resumption_handle="handle-a1",
                on_close=lambda: flag_at_close.append(
                    orch.live_reconnecting))
            orch.live = old
            barrier = threading.Barrier(3)

            def caller():
                barrier.wait(2)
                orch._on_live_disconnect("recv_error: test", None)

            threads = [threading.Thread(target=caller) for _ in range(2)]
            with mock.patch.object(test_call, "RealLiveClient", factory):
                for t in threads:
                    t.start()
                barrier.wait(2)
                for t in threads:
                    t.join(2)
                self.assertTrue(wait_until(
                    lambda: len(created) == 1 and orch.live_reconnecting))
                gate.set()
                self.assertTrue(wait_until(
                    lambda: orch.live is not None
                    and not orch.live_reconnecting))
            self.assertEqual(len(created), 1)
            self.assertEqual(len(orch.live_disconnects), 1)
            self.assertEqual(orch.live_reconnects, 1)
            # flagはold.close()より前に立っている
            self.assertEqual(flag_at_close, [True])
            self.assertTrue(old.closed)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestRecvLoopClientFixed(unittest.TestCase):
    def test_old_loop_does_not_affect_new_client(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-a2a")
        try:
            orch.dial_requested = True
            gate = threading.Event()
            c1 = FakeLive(gate=gate, recv_result=None)
            c2 = FakeLive()
            orch.live = c1
            t = threading.Thread(target=orch.live_recv_loop, args=(c1,),
                                 daemon=True)
            t.start()
            self.assertTrue(c1.recv_entered.wait(2))
            orch.live = c2
            before = len(orch.live_disconnects)
            gate.set()
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(orch.live_disconnects), before)
            self.assertIs(orch.live, c2)
            self.assertFalse(c2.closed)
            self.assertFalse(orch.live_reconnecting)
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_default_arg_uses_current_live(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-a2b")
        try:
            orch.dial_requested = False
            c = FakeLive(recv_result=None)
            orch.live = c
            t = threading.Thread(target=orch.live_recv_loop, daemon=True)
            t.start()
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertTrue(c.recv_entered.is_set())
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("live_closed", kinds)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestReconnectStateReset(unittest.TestCase):
    def test_success_resets_session_state(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-a3")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            old_nf = orch.narration_filter
            orch._ai_buf = b"\x01\x02"
            orch.ai_batch = [b"x"]
            orch.echo_mute.ai_playout_end = 12345.0
            orch.live = FakeLive(JOB, resumption_handle="handle-a3")
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_live_disconnect("recv_error: x", None)
                self.assertTrue(wait_until(
                    lambda: orch.live is not None
                    and not orch.live_reconnecting))
            self.assertIsNot(orch.narration_filter, old_nf)
            self.assertIsInstance(orch.narration_filter, NarrationFilter)
            self.assertEqual(orch._ai_buf, b"")
            self.assertEqual(orch.ai_batch, [])
            self.assertIsNone(orch.echo_mute.ai_playout_end)
            self.assertTrue(created[0].sent_turns)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestReconnectBufferAndFlush(unittest.TestCase):
    def _prep_orch(self, prefix):
        orch = test_call.Orchestrator(dial=False, save_prefix=prefix)
        orch.dial_requested = True
        orch.live_job = JOB
        orch.live = None
        orch.live_reconnecting = True
        orch.gate_released = True
        orch.dec.decode = lambda p: p
        orch.input_proc.gate_released = True
        orch.input_proc.normalizer.process = lambda p: p
        return orch

    def test_buffer_keeps_latest_50_frames(self):
        orch = self._prep_orch("test-live-fix-a4a")
        try:
            frames = [bytes([i]) * 640 for i in range(60)]
            for f in frames:
                orch._on_pi_audio(f)
            self.assertEqual(test_call.RECONNECT_BUFFER_MAX_FRAMES, 50)
            self.assertEqual(len(orch._live_audio_buffer), 50)
            self.assertEqual(orch._live_audio_buffer, frames[-50:])
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_flush_oldest_dropped_and_paced(self):
        orch = self._prep_orch("test-live-fix-a4b")
        try:
            frames = [bytes([i]) * 640 for i in range(60)]
            for f in frames:
                orch._on_pi_audio(f)
            self.assertEqual(len(orch._live_audio_buffer), 50)
            orch.live_reconnecting = False
            orch.live = FakeLive(JOB, resumption_handle="handle-a4")
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            sleeps = []

            def fake_sleep(d):
                sleeps.append(d)

            with mock.patch.object(test_call, "RealLiveClient", factory), \
                    mock.patch.object(test_call.time, "sleep",
                                      side_effect=fake_sleep):
                orch._on_live_disconnect("recv_error: x", None)
                self.assertTrue(wait_until(
                    lambda: orch.live is not None
                    and not orch.live_reconnecting))
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].sent_audio, frames[-50:])
            self.assertEqual(len([d for d in sleeps if d == 0.02]), 49)
            self.assertTrue(created[0].sent_turns)
        finally:
            orch.call_ended.set()
            orch.elog.close()


if __name__ == "__main__":
    unittest.main()
