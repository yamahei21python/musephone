"""Live再接続の競合/状態持越しバグ (A1〜A4) 修正の回帰テスト。実ネットワークなし。"""
import json
import threading
import time
import unittest
from unittest import mock

from helpers import FakeLive as _FakeLive

import test_call
from conversation_control import NarrationFilter

JOB = {"store": "サンプル薬局中央店", "purpose": "在庫確認",
       "questions": ["在庫と値段"]}


def wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    ev = threading.Event()
    while time.time() < deadline:
        if pred():
            return True
        ev.wait(0.01)
    return pred()


class FakeLive(_FakeLive):
    def __init__(self, *a, **kw):
        kw.setdefault("recv_wait", 0.05)
        super().__init__(*a, **kw)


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


class TestPreGateResetOnReconnect(unittest.TestCase):
    def test_live_reconnect_success_resets_pre_gate_suppressed(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r62-01a")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            orch._pre_gate_ai_suppressed = True
            orch.live = FakeLive(JOB, resumption_handle="handle-r1")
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
            self.assertEqual(len(created), 1)
            self.assertFalse(orch._pre_gate_ai_suppressed)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestEndingPath(unittest.TestCase):
    def test_begin_ending_stops_keepalive(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r62-03a")
        try:
            orch.live = FakeLive(JOB)
            orch.gate_released = True
            orch._last_live_audio_at = orch.now() - 1.0
            t = threading.Thread(target=orch._live_keepalive, daemon=True)
            t.start()
            time.sleep(0.12)
            orch._begin_ending()
            t.join(1)
            self.assertFalse(t.is_alive())
            # 終了フラグは call_ended と別 (bridge_end待ちを潰さない)
            self.assertFalse(orch.call_ended.is_set())
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_ending_suppresses_reconnect_and_close_safe(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r62-03b")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            old = FakeLive(JOB, resumption_handle="handle-e1")
            orch.live = old
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            orch._begin_ending()
            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_live_disconnect("recv_error: closed", None)
                orch._on_goaway({"timeLeft": "1s"})
                time.sleep(0.05)
            self.assertEqual(created, [])
            self.assertIs(orch.live, old)
            self.assertFalse(orch.call_ended.is_set())
            # 終了中の live.close() 相当でも再接続しない
            old.close()
            self.assertEqual(created, [])
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestSilenceNudgeText(unittest.TestCase):
    def test_nudge_text_uses_silence_nudge_after(self):
        phone = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r62-07a")
        ext = test_call.Orchestrator(
            dial=False, external=True,
            save_prefix="test-live-fix-r62-07b")
        try:
            self.assertIn("45秒", phone._silence_nudge_text())
            self.assertIn("60秒", ext._silence_nudge_text())
            self.assertNotIn("45秒", ext._silence_nudge_text())
            phone.silence.nudge_after = 12.5
            self.assertIn("12.5秒", phone._silence_nudge_text())
        finally:
            phone.call_ended.set()
            ext.call_ended.set()
            phone.elog.close()
            ext.elog.close()


class TestReconnectPublishAfterFlush(unittest.TestCase):
    def test_new_audio_buffered_until_flush_done_in_order(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r62-10")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            orch.dec.decode = lambda p: p
            orch.input_proc.gate_released = True
            orch.input_proc.normalizer.process = lambda p: p
            f1, f2, f3 = b"\x01" * 640, b"\x02" * 640, b"\x03" * 640
            orch.live = FakeLive(JOB, resumption_handle="handle-o1")
            orch._live_audio_buffer = [f1, f2]
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            entered = threading.Event()
            release = threading.Event()

            def blocked_sleep(_d):
                entered.set()
                release.wait(3)

            try:
                with mock.patch.object(
                        test_call, "RealLiveClient", factory), \
                        mock.patch.object(test_call.time, "sleep",
                                          side_effect=blocked_sleep):
                    orch._on_live_disconnect("recv_error: x", None)
                    self.assertTrue(entered.wait(2))
                    # flush途中は self.live を公開しない
                    self.assertIsNone(orch.live)
                    self.assertTrue(orch.live_reconnecting)
                    orch._on_pi_audio(f3)
                    self.assertEqual(orch._live_audio_buffer, [f3])
                    release.set()
                    self.assertTrue(wait_until(
                        lambda: orch.live is created[0]
                        and not orch.live_reconnecting))
            finally:
                release.set()
            self.assertEqual(created[0].sent_audio, [f1, f2, f3])
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestDisconnectExpectClient(unittest.TestCase):
    def test_old_client_disconnect_after_goaway_swap_ignored(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-01")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            old = FakeLive(JOB, resumption_handle="handle-old")
            orch.live = old
            created = []
            flag_seen = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            orig_start = orch._start_live_recv

            def spy_start(client):
                flag_seen.append(orch._goaway_reconnecting)
                orig_start(client)

            orch._start_live_recv = spy_start
            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(
                    lambda: len(created) == 1
                    and orch.live is created[0]
                    and not orch._goaway_reconnecting))
            self.assertEqual(flag_seen, [True])
            new = created[0]
            reconnects_before = orch.live_reconnects
            disc_before = len(orch.live_disconnects)
            orch._on_live_disconnect(
                "recv_error: old died", None, expect_client=old)
            self.assertIs(orch.live, new)
            self.assertFalse(new.closed)
            self.assertEqual(orch.live_reconnects, reconnects_before)
            self.assertEqual(len(orch.live_disconnects), disc_before)
            self.assertFalse(orch.live_reconnecting)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestReconnectEndingAndError(unittest.TestCase):
    def test_call_ended_during_connect_closes_without_publish(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-02a")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            old = FakeLive(JOB, resumption_handle="handle-e2")
            orch.live = old
            gate = threading.Event()
            created = []

            class SlowLive(FakeLive):
                def connect(self, timeout=20):
                    gate.wait(2)
                    return {"setupComplete": {}}

            def factory(job, resumption_handle=None):
                c = SlowLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_live_disconnect("recv_error: x", None)
                self.assertTrue(wait_until(lambda: bool(created)))
                orch.call_ended.set()
                gate.set()
                self.assertTrue(wait_until(
                    lambda: not orch.live_reconnecting))
            self.assertIsNone(orch.live)
            self.assertTrue(created[0].closed)
            self.assertEqual(orch.live_reconnects, 1)
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_reconnect_exception_calls_live_lost(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-02b")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.live = FakeLive(JOB, resumption_handle="handle-e3")
            hangups = []
            orch.send_hangup = lambda: hangups.append(True)
            with mock.patch.object(orch, "_reconnect_open_client",
                                   side_effect=RuntimeError("boom")):
                orch._on_live_disconnect("recv_error: x", None)
                self.assertTrue(wait_until(
                    lambda: orch.call_ended.is_set()))
                self.assertTrue(wait_until(
                    lambda: not orch.live_reconnecting))
            self.assertEqual(hangups, [True])
            self.assertTrue(
                (orch.failure_reason or "").startswith("live_lost:"))
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("live_reconnect_error", kinds)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestReconnectGeneration(unittest.TestCase):
    def test_stale_generation_does_not_clear_reconnecting(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-03")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch._live_reconnect_gen = 2
            orch.live_reconnecting = True
            orch._live_reconnect("handle-g", gen=1)
            self.assertTrue(orch.live_reconnecting)
            orch._clear_live_reconnecting(1)
            self.assertTrue(orch.live_reconnecting)
            orch._clear_live_reconnecting(2)
            self.assertFalse(orch.live_reconnecting)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestAiOutSerialization(unittest.TestCase):
    def test_play_ai_pcm_serializes_across_threads(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-04")
        try:
            active = [0]
            max_active = [0]
            lock = threading.Lock()

            def fake_locked(pcm):
                with lock:
                    active[0] += 1
                    max_active[0] = max(max_active[0], active[0])
                time.sleep(0.03)
                with lock:
                    active[0] -= 1
                return True

            orch._play_ai_pcm_locked = fake_locked
            threads = [threading.Thread(target=orch._play_ai_pcm,
                                        args=(b"\x00\x00" * 320,))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
            self.assertEqual(max_active[0], 1)

            # RLockなので同一スレッド再入でも呼べる
            with orch._narration_lock:
                self.assertTrue(orch._play_ai_pcm(b"\x00\x00"))
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_narration_filter_concurrent_operations(self):
        f = NarrationFilter()
        errors = []

        def worker():
            try:
                for i in range(100):
                    f.feed_audio(b"\x00" * 640, i * 0.01)
                    f.feed_transcript("もしもし", i * 0.01 + 0.005)
                    f.update(i * 0.01 + 0.01)
                    f.turn_complete(i * 0.01 + 0.02)
                    f.stats()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(3)
        self.assertEqual(errors, [])


class TestPiCallbackIsolation(unittest.TestCase):
    def test_decode_error_skips_one_frame_and_logs(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-06a")
        try:
            def decode(payload):
                if payload == b"bad":
                    raise RuntimeError("decode boom")
                return b"\x00\x00" * 320

            orch.dec.decode = decode
            orch.input_proc.gate_released = True
            orch._on_pi_audio(b"bad")
            self.assertEqual(orch.user_frames, 0)
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("pi_decode_error", kinds)
            orch._on_pi_audio(b"good")
            self.assertEqual(orch.user_frames, 1)
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_pi_recv_loop_isolates_callback_exceptions(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-06b")
        try:
            calls = []

            def fake_recv(on_audio, on_ctrl, on_close):
                calls.append("audio")
                on_audio(b"payload")
                calls.append("ctrl")
                on_ctrl({"event": "x"})
                calls.append("close")
                on_close()

            def boom(*a, **kw):
                raise RuntimeError("callback boom")

            orch.channel.recv_loop = fake_recv
            orch._on_pi_audio = boom
            orch.on_ctrl = boom
            orch.pi_recv_loop()
            self.assertEqual(calls, ["audio", "ctrl", "close"])
            self.assertTrue(orch.call_ended.is_set())
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("pi_audio_callback_error", kinds)
            self.assertIn("pi_ctrl_callback_error", kinds)
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_pong_missing_or_bad_keys_ignored(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-06c")
        try:
            orch.on_ctrl({"event": "pong", "vm_send_wall": 1.0})
            self.assertIsNone(orch.clock_sync)
            orch.on_ctrl({"event": "pong", "vm_send_wall": "x",
                          "pi_recv_wall": 1.0, "pi_send_wall": 2.0})
            self.assertIsNone(orch.clock_sync)
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("pong_invalid", kinds)
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestBluezMaskInCall(unittest.TestCase):
    def test_on_ctrl_log_and_elog_mask_bluez_mac(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-07")
        raw_mac = "3C_38_F4_16_85_69"
        masked_tail = "85_69"
        sink = f"bluez_output.{raw_mac}.1"
        source = f"bluez_input.{raw_mac}.0"
        try:
            orch.on_ctrl({
                "event": "nodes", "sink": sink, "source": source,
                "nodes": [(sink, "Audio/Sink", ""),
                          (source, "Audio/Source", "")]})
            orch.on_ctrl({
                "event": "precheck_result", "ok": True,
                "bt_reset": {"sink": sink, "source": source},
                "nodes": [sink]})
            blob = json.dumps(orch.events, ensure_ascii=False)
            self.assertNotIn(raw_mac, blob)
            self.assertIn(masked_tail, blob)
            self.assertNotIn(raw_mac, str(orch.precheck))
            self.assertNotIn(raw_mac, str(orch.bt_reset_info))
            with open(orch.elog.path) as f:
                lines = [ln for ln in f
                         if orch.elog.session in ln]
            self.assertTrue(lines)
            elog_blob = "".join(lines)
            self.assertNotIn(raw_mac, elog_blob)
            self.assertIn(masked_tail, elog_blob)
            sent = []
            orch.channel.send_ctrl = lambda obj: sent.append(obj)
            orch.send_ctrl({"cmd": "test", "node": sink})
            self.assertEqual(len(sent), 1)
            self.assertNotIn(raw_mac, json.dumps(sent))
            self.assertIn(masked_tail, json.dumps(sent))
        finally:
            orch.call_ended.set()
            orch.elog.close()


class TestRunFinallyCleanup(unittest.TestCase):
    def test_run_finally_order_and_idempotent_close(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-live-fix-r72-08")
        events = []

        class FakeConn:
            def __init__(self, name):
                self.name = name
                self.closes = 0

            def close(self):
                self.closes += 1
                events.append(("close", self.name,
                               orch.call_ended.is_set()))

        conn = FakeConn("conn")
        sock = FakeConn("sock")
        orig_elog_close = orch.elog.close
        try:
            orch.conn = conn
            orch.channel.sock = sock
            orch._run = lambda: 0
            orch.write_summary = lambda: events.append(
                ("summary", orch.call_ended.is_set()))

            def fake_elog_close():
                events.append(("elog_close", True))
                return orig_elog_close()

            with mock.patch.object(orch.elog, "close",
                                   side_effect=fake_elog_close):
                rc = orch.run()
            self.assertEqual(rc, 0)
            self.assertEqual(conn.closes, 1)
            self.assertEqual(sock.closes, 1)
            close_events = [e for e in events if e[0] == "close"]
            self.assertTrue(all(e[2] for e in close_events))
            summary_idx = events.index(("summary", True))
            self.assertGreater(summary_idx, max(
                i for i, e in enumerate(events) if e[0] == "close"))
            elog_idx = next(i for i, e in enumerate(events)
                            if e[0] == "elog_close")
            self.assertGreater(elog_idx, summary_idx)
            self.assertIsNone(orch.conn)
            self.assertIsNone(orch.channel.sock)
            orch._close_conn_idempotent()
            self.assertEqual(conn.closes, 1)
            self.assertEqual(sock.closes, 1)
        finally:
            orch.call_ended.set()
            try:
                orig_elog_close()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
