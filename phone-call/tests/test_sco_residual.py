import argparse
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import store_call
from jobs import JobQueue
from pi_bridge import BtResetter, audio_action, has_sco_nodes
from test_call import ScoSilenceMonitor

SINK = "bluez_output.3C_38_F4_16_85_69.1"
SOURCE = "bluez_input.3C_38_F4_16_85_69.0"
MAC = "3C:38:F4:16:85:69"


class FakePi:
    """BT切断→Xperia発タップ再接続の成否を模擬する。"""

    def __init__(self, tap_works=True, connect_after_tap=True,
                 recover_works=True, residual_after=False):
        self.connected = True
        self.tap_works = tap_works
        self.connect_after_tap = connect_after_tap
        self.recover_works = recover_works
        self.residual_after = residual_after
        self.disconnects = []
        self.discoverable_calls = []
        self.tap_calls = 0
        self.recover_calls = 0
        self.now = 0.0

    def get_mac(self):
        return MAC if self.connected else None

    def disconnect(self, mac):
        self.disconnects.append(mac)
        self.connected = False
        return True

    def set_discoverable(self, on):
        self.discoverable_calls.append(on)
        return True

    def tap_connect(self):
        self.tap_calls += 1
        if self.tap_works and self.connect_after_tap:
            self.connected = True
        return self.tap_works

    def is_connected(self):
        return self.connected

    def get_nodes(self):
        if self.residual_after:
            return SINK, SOURCE, [], 42
        return None, None, [], 42 if self.connected else None

    def get_profile(self):
        return 42, "audio-gateway"

    def recover(self):
        self.recover_calls += 1
        return self.recover_works

    def sleep(self, s):
        self.now += s

    def resetter(self):
        return BtResetter(
            self.get_mac, self.disconnect, self.set_discoverable,
            self.tap_connect, self.is_connected, self.get_nodes,
            self.get_profile, self.recover,
            sleep=self.sleep, clock=lambda: self.now,
            connect_wait=5.0, card_wait=2.0, poll_interval=0.5)


class TestBtResetter(unittest.TestCase):
    def test_every_time_full_reconnect(self):
        # 残存ノードが無くても毎回ACLを張り直す (store-call-3対策)
        pi = FakePi()
        r = pi.resetter().reset(42, None, None)
        self.assertTrue(r["ok"])
        self.assertEqual(r["action"], "bt_reconnect")
        self.assertFalse(r["residual_before"])
        self.assertEqual(pi.disconnects, [MAC])
        self.assertEqual(pi.tap_calls, 1)
        # 発見可能化は必ず戻す
        self.assertEqual(pi.discoverable_calls, [True, False])
        self.assertFalse(has_sco_nodes(r["sink"], r["source"]))
        self.assertIn("duration_s", r)

    def test_residual_before_recorded(self):
        pi = FakePi()
        r = pi.resetter().reset(42, SINK, SOURCE)
        self.assertTrue(r["ok"])
        self.assertTrue(r["residual_before"])

    def test_recover_controller_on_connect_failure(self):
        # 1回目タップで接続せず、コントローラ復旧後の再試行で成功
        pi = FakePi(connect_after_tap=False)

        def tap_connect():
            pi.tap_calls += 1
            if pi.recover_calls > 0:
                pi.connected = True
            return True
        pi.tap_connect = tap_connect
        r = pi.resetter().reset(42, None, None)
        self.assertTrue(r["ok"])
        self.assertTrue(r["recovered_controller"])
        self.assertEqual(pi.recover_calls, 1)
        self.assertEqual(pi.tap_calls, 2)

    def test_still_disconnected_fails(self):
        pi = FakePi(connect_after_tap=False, recover_works=False)
        r = pi.resetter().reset(42, None, None)
        self.assertFalse(r["ok"])

    def test_residual_after_reconnect_fails(self):
        pi = FakePi(residual_after=True)
        r = pi.resetter().reset(42, None, None)
        self.assertFalse(r["ok"])


class TestAudioAction(unittest.TestCase):
    def test_not_started_before_dial(self):
        # 残存ノードがあっても発信前は起動しない
        self.assertIsNone(audio_action(False, SOURCE, None))

    def test_start_after_dial(self):
        self.assertEqual(audio_action(True, SOURCE, None), "start")

    def test_running_same_node(self):
        self.assertIsNone(audio_action(True, SOURCE, SOURCE))

    def test_node_gone_stops(self):
        self.assertEqual(audio_action(True, None, SOURCE), "stop")

    def test_node_changed_restarts(self):
        self.assertEqual(audio_action(True, "bluez_input.X.0", SOURCE),
                         "restart")


class TestScoSilenceMonitor(unittest.TestCase):
    def test_silence_10s_fires(self):
        m = ScoSilenceMonitor()
        m.start(0.0)
        m.note_frame(1.0)
        self.assertIsNone(m.update(9.9, gate_released=False))
        self.assertEqual(m.update(10.0, gate_released=False), "sco_silence")
        self.assertIsNone(m.update(20.0, gate_released=False))  # 1回だけ

    def test_ringtone_prevents(self):
        m = ScoSilenceMonitor()
        m.start(0.0)
        m.note_frame(3000.0)  # 呼出音
        self.assertIsNone(m.update(30.0, gate_released=False))

    def test_gate_released_prevents(self):
        m = ScoSilenceMonitor()
        m.start(0.0)
        self.assertIsNone(m.update(30.0, gate_released=True))

    def test_not_started(self):
        m = ScoSilenceMonitor()
        self.assertIsNone(m.update(100.0, gate_released=False))


class TestJobConversationGate(unittest.TestCase):
    def _run(self, orch_cls):
        q = JobQueue(":memory:")
        job_id = q.enqueue("0300000000", "在庫確認", ["120錠の在庫と値段"],
                           approved=False)
        q.approve(job_id)
        args = argparse.Namespace(job=job_id, approved=True)
        rc = store_call.cmd_dial(q, args, orchestrator_factory=orch_cls)
        return rc, q.get(job_id)

    def test_silent_call_not_done(self):
        class FakeOrch:
            failure_reason = "sco_silence"

            def __init__(self, **kw):
                pass

            def run(self):
                return 0  # rc=0でも会話不成立ならdoneにしない

            def conversation_established(self):
                return False

            def transcript_text(self):
                return ""

        rc, job = self._run(FakeOrch)
        self.assertEqual(rc, 1)
        self.assertEqual(job["state"], "failed")
        self.assertIn("no_conversation", job["error"])

    def test_established_call_done(self):
        class FakeOrch:
            failure_reason = None

            def __init__(self, **kw):
                pass

            def run(self):
                return 0

            def conversation_established(self):
                return True

            def transcript_text(self):
                return "[  1.00s] user: はい、あります。"

        rc, job = self._run(FakeOrch)
        self.assertEqual(rc, 0)
        self.assertEqual(job["state"], "done")


if __name__ == "__main__":
    unittest.main()
