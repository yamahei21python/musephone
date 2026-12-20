"""Live耐性 (入力keepalive・goAway先回り再接続・切り分け計装) のテスト。

実ネットワークなし。fake Live / fake RealLiveClient factory を使用。
"""
import json
import os
import threading
import time
import unittest
from unittest import mock

from helpers import FakeLive

import report
import test_call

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


def read_events(orch):
    """EventLog の jsonl からこのセッションのイベントを読む。"""
    out = []
    try:
        with open(orch.elog.path) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("session") == orch.elog.session:
                    out.append(rec)
    except OSError:
        pass
    return out


def close_orch(orch):
    orch.call_ended.set()
    try:
        orch.elog.close()
    except Exception:
        pass
    try:
        os.remove(orch.elog.path)
    except OSError:
        pass


class TestLiveKeepalive(unittest.TestCase):
    def test_sends_dither_when_gate_released_and_stale(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-keepalive-a")
        try:
            fake = FakeLive()
            orch.live = fake
            orch.gate_released = True
            orch._last_live_audio_at = orch.now() - 1.0
            t = threading.Thread(target=orch._live_keepalive, daemon=True)
            t.start()
            time.sleep(0.28)
            orch.call_ended.set()
            t.join(1)
            self.assertFalse(t.is_alive())
            self.assertGreaterEqual(len(fake.sent_audio), 2)
            self.assertLessEqual(len(fake.sent_audio), 4)
            for pcm in fake.sent_audio:
                self.assertEqual(len(pcm), 640)
            self.assertIsNotNone(orch._last_live_audio_at)
        finally:
            close_orch(orch)

    def test_no_send_before_gate_released(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-keepalive-b")
        try:
            fake = FakeLive()
            orch.live = fake
            orch.gate_released = False
            orch._last_live_audio_at = None
            t = threading.Thread(target=orch._live_keepalive, daemon=True)
            t.start()
            time.sleep(0.22)
            orch.call_ended.set()
            t.join(1)
            self.assertEqual(fake.sent_audio, [])
        finally:
            close_orch(orch)

    def test_no_send_when_live_none(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-keepalive-c")
        try:
            orch.live = None
            orch.gate_released = True
            orch._last_live_audio_at = orch.now() - 1.0
            t = threading.Thread(target=orch._live_keepalive, daemon=True)
            t.start()
            time.sleep(0.22)
            orch.call_ended.set()
            t.join(1)
            self.assertIsNone(orch.live)
            # 例外なし・エラーログなし
            kinds = [k for _t, k, _d in orch.events]
            self.assertNotIn("live_keepalive_error", kinds)
        finally:
            close_orch(orch)

    def test_send_error_does_not_crash_and_logs_once(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-keepalive-d")

        class ErrLive(FakeLive):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def send_audio(self, pcm):
                self.calls += 1
                raise RuntimeError("boom")

        try:
            fake = ErrLive()
            orch.live = fake
            orch.gate_released = True
            orch._last_live_audio_at = orch.now() - 1.0
            t = threading.Thread(target=orch._live_keepalive, daemon=True)
            t.start()
            time.sleep(0.25)
            self.assertTrue(t.is_alive())
            orch.call_ended.set()
            t.join(1)
            self.assertFalse(t.is_alive())
            self.assertGreaterEqual(fake.calls, 1)
            errs = [k for _t, k, _d in orch.events
                    if k == "live_keepalive_error"]
            self.assertEqual(len(errs), 1)
        finally:
            close_orch(orch)


class TestGoAwayReconnect(unittest.TestCase):
    def test_goaway_swaps_live_and_closes_old_after_swap(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-a")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            old = FakeLive(resumption_handle="handle-b3")
            order = []
            old.on_close = lambda: order.append(orch.live)
            orch.live = old
            old_nf = orch.narration_filter
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "10s"})
                self.assertTrue(wait_until(
                    lambda: len(created) == 1
                    and orch.live is created[0]
                    and not orch._goaway_reconnecting))
            new = created[0]
            self.assertEqual(new.resumption_handle, "handle-b3")
            self.assertTrue(old.closed)
            # 旧セッションは差し替え後に閉じる
            self.assertEqual(order, [new])
            # 先回りなので継続指示・状態リセットはしない
            self.assertEqual(new.sent_turns, [])
            self.assertIs(orch.narration_filter, old_nf)
            self.assertEqual(orch.live_reconnects, 1)
            # 新recvスレッドが動く
            self.assertTrue(new.recv_entered.wait(1))
            events = read_events(orch)
            rec = [e for e in events
                   if e["event"] == "live_goaway_reconnected"]
            self.assertTrue(any("wait_s" in e["data"]
                                and "resumed" in e["data"] for e in rec))
            self.assertFalse(any(e["event"] == "client_turn"
                                 for e in events))
        finally:
            close_orch(orch)

    def test_goaway_discards_new_client_if_live_replaced(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-b")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            gate = threading.Event()

            class SlowLive(FakeLive):
                def connect(self, timeout=20):
                    gate.wait(2)
                    return {"setupComplete": {}}

            old = FakeLive(resumption_handle="handle-b3")
            orch.live = old
            other = FakeLive()
            created = []

            def factory(job, resumption_handle=None):
                c = SlowLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(lambda: len(created) == 1))
                # 別経路で self.live が置換された
                orch.live = other
                gate.set()
                self.assertTrue(wait_until(
                    lambda: not orch._goaway_reconnecting))
            self.assertIs(orch.live, other)
            self.assertTrue(created[0].closed)
            self.assertFalse(old.closed)
            events = read_events(orch)
            self.assertFalse(any(
                e["event"] == "live_goaway_reconnected"
                for e in events))
        finally:
            close_orch(orch)

    def test_double_goaway_starts_single_thread(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-c")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            gate = threading.Event()

            class SlowLive(FakeLive):
                def connect(self, timeout=20):
                    gate.wait(2)
                    return {"setupComplete": {}}

            orch.live = FakeLive(resumption_handle="handle-b3")
            created = []

            def factory(job, resumption_handle=None):
                c = SlowLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(lambda: len(created) == 1))
                orch._on_goaway({"timeLeft": "4s"})
                time.sleep(0.05)
                self.assertEqual(len(created), 1)
                gate.set()
                self.assertTrue(wait_until(
                    lambda: orch.live is created[0]
                    and not orch._goaway_reconnecting))
            self.assertEqual(len(created), 1)
        finally:
            close_orch(orch)

    def test_goaway_failure_keeps_old_session(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-d")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            old = FakeLive(resumption_handle="handle-b3")
            orch.live = old
            created = []

            class FailLive(FakeLive):
                def connect(self, timeout=20):
                    raise RuntimeError("connect refused")

            def factory(job, resumption_handle=None):
                c = FailLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(
                    lambda: not orch._goaway_reconnecting))
            self.assertIs(orch.live, old)
            self.assertFalse(old.closed)
            self.assertEqual(len(created), test_call.LIVE_RECONNECT_MAX)
            self.assertTrue(all(c.closed for c in created))
            self.assertEqual(orch.live_reconnects,
                             test_call.LIVE_RECONNECT_MAX)
            kinds = [k for _t, k, _d in orch.events]
            self.assertIn("live_goaway_reconnect_failed", kinds)
            # 予算上限到達後は加算しない
            self.assertEqual(orch.live_reconnects,
                             test_call.LIVE_RECONNECT_MAX)
        finally:
            close_orch(orch)


    def test_disconnect_during_goaway_does_not_start_normal(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-e")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            gate = threading.Event()

            class SlowLive(FakeLive):
                def connect(self, timeout=20):
                    gate.wait(2)
                    return {"setupComplete": {}}

            old = FakeLive(resumption_handle="handle-b5")
            orch.live = old
            created = []

            def factory(job, resumption_handle=None):
                c = SlowLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(lambda: len(created) == 1))
                # goAway先回り再接続中に旧セッションが切断しても
                # 通常再接続を重ねて live_reconnects を枯渇させない
                orch._on_live_disconnect("recv_error: old died", None)
                time.sleep(0.05)
                self.assertEqual(orch.live_reconnects, 1)
                self.assertIs(orch.live, old)
                self.assertFalse(orch.call_ended.is_set())
                self.assertEqual(len(created), 1)
                gate.set()
                self.assertTrue(wait_until(
                    lambda: orch.live is created[0]
                    and not orch._goaway_reconnecting))
            self.assertIs(orch.live, created[0])
            self.assertEqual(orch.live_reconnects, 1)
            self.assertFalse(orch.call_ended.is_set())
            self.assertEqual(orch.live_disconnects, [])
            self.assertEqual(created[0].sent_turns, [])
        finally:
            close_orch(orch)

    def test_goaway_success_resets_pre_gate_suppression(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-goaway-f")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch._pre_gate_ai_suppressed = True
            old = FakeLive(resumption_handle="handle-b6")
            orch.live = old
            created = []

            def factory(job, resumption_handle=None):
                c = FakeLive(job, resumption_handle)
                created.append(c)
                return c

            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_goaway({"timeLeft": "5s"})
                self.assertTrue(wait_until(
                    lambda: bool(created) and orch.live is created[0]))
            self.assertFalse(orch._pre_gate_ai_suppressed)
        finally:
            close_orch(orch)


class TestInstrumentation(unittest.TestCase):
    def test_send_client_turn_emits_client_turn_without_body(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-turn")
        try:
            fake = FakeLive()
            orch._send_client_turn(fake, "hello", "silence_nudge")
            self.assertEqual(fake.sent_turns, ["hello"])
            events = read_events(orch)
            ct = [e for e in events if e["event"] == "client_turn"]
            self.assertEqual(len(ct), 1)
            self.assertEqual(ct[0]["data"],
                             {"reason": "silence_nudge", "len": 5})
            self.assertNotIn("hello", json.dumps(ct[0]["data"]))
        finally:
            close_orch(orch)

    def test_reconnect_emits_client_turn_reason(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-reconnect")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.gate_released = True
            orch.live = FakeLive(resumption_handle="handle-b4")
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
            events = read_events(orch)
            reasons = [e["data"]["reason"] for e in events
                       if e["event"] == "client_turn"]
            self.assertEqual(reasons, ["reconnect_resume"])
        finally:
            close_orch(orch)

    def test_live_audio_age_event_and_max(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-age")
        try:
            orch.live = FakeLive()
            orch.gate_released = True
            orch._last_live_audio_at = orch.now() - 1.5
            orch._emit_live_audio_age()
            events = [e for e in read_events(orch)
                      if e["event"] == "live_audio_age"]
            self.assertEqual(len(events), 1)
            data = events[0]["data"]
            self.assertTrue(1.3 <= data["age_s"] <= 1.8, data)
            self.assertTrue(data["live"])
            self.assertTrue(data["gate_released"])
            self.assertEqual(orch.live_audio_age_max, data["age_s"])
            # 未送信なら age_s は None、最大値は更新しない
            orch._last_live_audio_at = None
            orch.live = None
            orch._emit_live_audio_age()
            events = [e for e in read_events(orch)
                      if e["event"] == "live_audio_age"]
            self.assertEqual(len(events), 2)
            data2 = events[1]["data"]
            self.assertIsNone(data2["age_s"])
            self.assertFalse(data2["live"])
            self.assertEqual(orch.live_audio_age_max,
                             data["age_s"])
        finally:
            close_orch(orch)

    def test_disconnect_record_has_audio_age_and_underruns(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-disc")
        try:
            orch.live_job = JOB
            orch.dial_requested = True
            orch.live = FakeLive()
            orch._last_live_audio_at = orch.now() - 0.75
            orch.pi_metrics = {"play_underruns": 4}
            orch.live_reconnects = test_call.LIVE_RECONNECT_MAX
            orch.send_hangup = lambda: None
            orch._on_live_disconnect("recv_error: x", None)
            rec = orch.live_disconnects[-1]
            for k in ("t_s", "why", "close_info", "handle", "stage"):
                self.assertIn(k, rec)
            self.assertTrue(0.6 <= rec["live_audio_age_s"] <= 1.2, rec)
            self.assertEqual(rec["pi_play_underruns"], 4)
        finally:
            close_orch(orch)

        orch2 = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-disc2")
        try:
            orch2.live_job = JOB
            orch2.dial_requested = True
            orch2.live = FakeLive()
            orch2.pi_metrics = None
            orch2.live_reconnects = test_call.LIVE_RECONNECT_MAX
            orch2.send_hangup = lambda: None
            orch2._on_live_disconnect("recv_error: y", None)
            rec = orch2.live_disconnects[-1]
            self.assertIsNone(rec["live_audio_age_s"])
            self.assertIsNone(rec["pi_play_underruns"])
        finally:
            close_orch(orch2)

    def test_summary_has_live_audio_age_max_key(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-summary")
        try:
            orch.live_audio_age_max = 1.23
            summary = report.build_summary(orch)
            self.assertEqual(summary["live_audio_age_max_s"], 1.23)
            # diagnosis が末尾 (2026-12-21 判定セクション追加)
            self.assertEqual(list(summary.keys())[-1], "diagnosis")
            self.assertIn("verdicts", summary["diagnosis"])
            # 属性欠落 (object.__new__ 経路) でも落ちない
            del orch.live_audio_age_max
            summary2 = report.build_summary(orch)
            self.assertIsNone(summary2["live_audio_age_max_s"])
        finally:
            close_orch(orch)

    def test_on_ctrl_recorder_eof_logged_once(self):
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-instr-eof")
        try:
            orch.on_ctrl({"event": "recorder_eof", "source": "sco"})
            self.assertIn(("recorder_eof", "sco"),
                          [(k, d) for _t, k, d in orch.events])
            events = [e for e in read_events(orch)
                      if e["event"] == "recorder_eof"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["data"]["detail"], "sco")
        finally:
            close_orch(orch)


if __name__ == "__main__":
    unittest.main()
