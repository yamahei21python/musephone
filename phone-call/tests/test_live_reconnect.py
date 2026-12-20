"""Live切断対策 (job=6) + 観測面拡充のテスト。実ネットワークなし。"""
import argparse
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gemini_live
import observability
import store_call
from conversation_control import ConversationStageTracker
from event_log import sanitize
from gemini_live import RealLiveClient, build_setup_message, mask_handle
from jobs import JobQueue

JOB = {"owner": "依頼者", "purpose": "在庫確認",
       "questions": ["120錠の在庫と値段"]}


class TestResumptionSetup(unittest.TestCase):
    def test_setup_enables_resumption(self):
        s = build_setup_message(JOB)["setup"]
        self.assertEqual(s["sessionResumption"], {"handle": None})

    def test_setup_with_handle(self):
        s = build_setup_message(JOB, resumption_handle="h-1234")["setup"]
        self.assertEqual(s["sessionResumption"], {"handle": "h-1234"})

    def test_handle_update_only_when_resumable(self):
        c = RealLiveClient(JOB)
        c.note_server_message({"sessionResumptionUpdate":
                               {"newHandle": "handle-aaaa",
                                "resumable": True}})
        self.assertEqual(c.resumption_handle, "handle-aaaa")
        c.note_server_message({"sessionResumptionUpdate":
                               {"newHandle": "", "resumable": False}})
        self.assertEqual(c.resumption_handle, "handle-aaaa")
        self.assertFalse(c.resumable)

    def test_goaway_recorded(self):
        c = RealLiveClient(JOB)
        c.note_server_message({"goAway": {"timeLeft": "60s"}})
        self.assertEqual(c.goaway, {"timeLeft": "60s"})

    def test_close_snapshot_masks_handle(self):
        c = RealLiveClient(JOB)
        c.resumption_handle = "secret-handle-1234"
        snap = c._close_snapshot("tcp_closed_without_close_frame")
        self.assertEqual(snap["resumption_handle"], "***1234")
        self.assertNotIn("secret", str(snap))

    def test_mask_handle(self):
        self.assertIsNone(mask_handle(None))
        self.assertEqual(mask_handle("abcdef"), "***cdef")

    def test_sanitize_masks_uuid_handle(self):
        out = sanitize({"detail": "{'newHandle': "
                        "'d3a87137-5e45-436b-9952-316587e3c8d8'}"})
        self.assertNotIn("d3a87137", out["detail"])
        self.assertIn("***c8d8", out["detail"])


class TestStageTracker(unittest.TestCase):
    def test_full_flow_completes(self):
        t = ConversationStageTracker()
        t.feed("user", "サンプル薬局中央店です", 1)
        t.feed("ai", "お忙しいところすみません、AIアシスタントです", 2)
        t.feed("ai", "120錠の在庫と値段を教えていただけますか", 3)
        t.feed("user", "120錠はなく、80錠933円です", 5)
        t.feed("ai", "80錠933円ですね。ありがとうございました", 6)
        self.assertTrue(t.purpose_completed())
        self.assertEqual(t.stage, "closing")

    def test_greeting_only_incomplete(self):
        # job=6再現: 挨拶途中で切断
        t = ConversationStageTracker()
        t.feed("user", "サンプル薬局", 1)
        t.feed("ai", "お忙しいところすみません、AIアシスタントです。"
                     "依頼者の代わりに", 2)
        self.assertFalse(t.purpose_completed())

    def test_declined_is_legitimate_outcome(self):
        t = ConversationStageTracker()
        t.feed("user", "AIとの通話はお断りします", 1)
        self.assertTrue(t.purpose_completed())
        self.assertEqual(t.outcome, "declined")

    def test_voicemail_is_legitimate_outcome(self):
        t = ConversationStageTracker()
        t.feed("user", "留守番電話に接続します。発信音の後に"
                       "メッセージをどうぞ", 1)
        self.assertTrue(t.purpose_completed())


class TestStorePurposeGate(unittest.TestCase):
    def _run(self, purpose_ok):
        q = JobQueue(":memory:")
        job_id = q.enqueue("0300000000", "在庫確認",
                           ["120錠の在庫と値段"], approved=True)

        class FakeOrch:
            failure_reason = None

            def __init__(self, **kw):
                self.stage_tracker = ConversationStageTracker()

            def run(self):
                return 0

            def conversation_established(self):
                return True

            def purpose_completed(self):
                return purpose_ok

            def transcript_text(self):
                return "[  1.00s] user: はい"

        args = argparse.Namespace(job=job_id, approved=True)
        rc = store_call.cmd_dial(q, args, orchestrator_factory=FakeOrch)
        return rc, q.get(job_id)

    def test_purpose_incomplete_not_done(self):
        rc, job = self._run(False)
        self.assertEqual(rc, 1)
        self.assertEqual(job["state"], "failed")
        self.assertIn("purpose_incomplete", job["error"] or "")

    def test_purpose_complete_done(self):
        rc, job = self._run(True)
        self.assertEqual(rc, 0)
        self.assertEqual(job["state"], "done")


class TestObservabilityParsers(unittest.TestCase):
    def test_cpu(self):
        prev = observability.parse_proc_stat_cpu(
            "cpu  100 0 100 800 0 0 0 0 0 0\n")
        cur = observability.parse_proc_stat_cpu(
            "cpu  150 0 150 900 0 0 0 0 0 0\n")
        self.assertEqual(observability.cpu_percent(prev, cur), 50.0)

    def test_meminfo_netdev_retrans(self):
        mem = observability.parse_meminfo(
            "MemTotal: 4000000 kB\nMemAvailable: 2000000 kB\n")
        self.assertEqual(mem["MemAvailable"], 1953)
        net = observability.parse_net_dev(
            "Inter-| Receive | Transmit\n"
            " usb0: 1000 10 1 0 0 0 0 0 2000 20 2 0 0 0 0 0\n")
        self.assertEqual(net["usb0"]["rx_bytes"], 1000)
        self.assertEqual(net["usb0"]["tx_bytes"], 2000)
        self.assertEqual(observability.parse_tcp_retrans(
            "Tcp: RtoAlgorithm RetransSegs\nTcp: 1 42\n"), 42)

    def test_hcitool_and_route(self):
        self.assertEqual(observability.parse_hcitool_lq(
            "Link quality: 255"), 255)
        self.assertEqual(observability.parse_hcitool_rssi(
            "RSSI return value: 0"), 0)
        self.assertEqual(observability.parse_audio_route(
            "CallAudioRouteStateMachine:\n"
            "      Current state: ActiveBluetoothRoute\n"),
            "ActiveBluetoothRoute")

    def test_series_stats(self):
        s = observability.SeriesStats()
        for v in (1, 3, None, 2):
            s.add("x", v)
        self.assertEqual(s.summary()["x"],
                         {"n": 3, "min": 1, "max": 3, "avg": 2.0,
                          "last": 2})


if __name__ == "__main__":
    unittest.main()


class TestOrchestratorReconnect(unittest.TestCase):
    def test_reconnect_with_handle_and_buffer_flush(self):
        import test_call
        orch = test_call.Orchestrator(dial=False, save_prefix="test-reconnect")
        orch.live_job = JOB
        orch.dial_requested = True
        orch.gate_released = True  # 応答後切断 (継続指示を送る条件)
        orch.transcripts = [(1.0, "user", "サンプル薬局")]

        class FakeLive:
            def __init__(self, job, resumption_handle=None):
                self.resumption_handle = resumption_handle
                self.sent_audio = []
                self.sent_turns = []
                self.close_info = None

            def connect(self, timeout=20):
                return {"setupComplete": {}}

            def send_audio(self, pcm):
                self.sent_audio.append(pcm)
                return True

            def send_client_turn(self, text):
                self.sent_turns.append(text)

            def recv_json(self, timeout=None):
                import time as _t
                _t.sleep(0.05)
                raise TimeoutError

            def close(self):
                pass

        old = FakeLive(JOB)
        old.resumption_handle = "handle-9999"
        orch.live = old
        orch._live_audio_buffer = [b"\x00\x00" * 320]
        created = []

        def factory(job, resumption_handle=None):
            c = FakeLive(job, resumption_handle)
            created.append(c)
            return c

        with mock.patch.object(test_call, "RealLiveClient", factory):
            orch._on_live_disconnect(
                "recv_error: connection closed by server",
                {"kind": "tcp_closed_without_close_frame"})
            import time as _t
            for _ in range(100):
                if orch.live is not None and not orch.live_reconnecting:
                    break
                _t.sleep(0.05)
        self.assertIsNotNone(orch.live)
        self.assertEqual(created[0].resumption_handle, "handle-9999")
        self.assertEqual(len(created[0].sent_audio), 1)  # バッファflush
        self.assertTrue(created[0].sent_turns)           # 継続指示
        self.assertEqual(orch.live_reconnects, 1)
        self.assertFalse(orch.call_ended.is_set())
        orch.call_ended.set()
        orch.elog.close()
