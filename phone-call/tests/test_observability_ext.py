"""観測拡張 (通話終了理由・電波状態) のテスト。adbは叩かない。"""
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import observability
import pi_bridge


TELECOM_SAMPLE = """\
Telecom Call Logs:
Call id=1 state=ACTIVE
Call id=1 state=DISCONNECTED
DisconnectCause: DisconnectCause{code=LOCAL, cause=LOCAL}
disconnectCause=REMOTE
connectTime=1000
disconnectTime=1045
CallAudioRouteStateMachine:
  Current state: EARPIECE
"""

TELEPHONY_SAMPLE = """\
mSignalStrength=SignalStrength: level=3 asu=14 -89 dBm
mServiceState={mVoiceRegState=0(IN_SERVICE), mNetworkType=LTE, ...}
mCallState=2
"""


class FakeLink:
    def __init__(self):
        self.ctrl = []

    def send_ctrl(self, obj):
        self.ctrl.append(obj)


class TestParseTelecomEnd(unittest.TestCase):
    def test_sample(self):
        r = observability.parse_telecom_end(TELECOM_SAMPLE)
        self.assertEqual(len(r["states"]), 2)
        self.assertIn("ACTIVE", r["states"])
        self.assertIn("DISCONNECTED", r["states"])
        self.assertIn("LOCAL", r["disconnect_causes"])
        self.assertIn("REMOTE", r["disconnect_causes"])
        self.assertEqual(r["call_duration"], 45.0)
        self.assertEqual(r["audio_route"], "EARPIECE")

    def test_empty_and_minimal(self):
        for bad in ("", None, "no useful info here"):
            r = observability.parse_telecom_end(bad)
            self.assertEqual(set(r.keys()), {"states", "disconnect_causes",
                                             "call_duration",
                                             "audio_route"})
            self.assertEqual(r["states"], [])
            self.assertEqual(r["disconnect_causes"], [])
            self.assertIsNone(r["call_duration"])
            self.assertIsNone(r["audio_route"])


class TestParseTelephonySignal(unittest.TestCase):
    def test_sample(self):
        r = observability.parse_telephony_signal(TELEPHONY_SAMPLE)
        self.assertEqual(r["level"], 3)
        self.assertEqual(r["dbm"], -89)
        self.assertEqual(r["asu"], 14)
        self.assertEqual(r["network_type"], "LTE")
        self.assertEqual(r["call_state"], 2)

    def test_empty(self):
        for bad in ("", None):
            r = observability.parse_telephony_signal(bad)
            self.assertEqual(set(r.keys()), {"level", "dbm", "asu",
                                             "network_type", "call_state"})
            for v in r.values():
                self.assertIsNone(v)


class TestSamplerSnapshots(unittest.TestCase):
    def test_telephony_snapshot(self):
        s = observability.SystemSampler()
        with mock.patch.object(observability, "_run",
                               return_value=TELEPHONY_SAMPLE) as run:
            snap = s.telephony_snapshot()
        self.assertEqual(snap["level"], 3)
        self.assertEqual(s.telephony, snap)
        self.assertEqual(run.call_args[0][0],
                         ["adb", "shell", "dumpsys", "telephony.registry"])
        self.assertEqual(s.stats.data["signal_level"]["last"], 3)
        self.assertEqual(s.stats.data["signal_asu"]["last"], 14)

    def test_call_end_snapshot_capped(self):
        s = observability.SystemSampler()
        with mock.patch.object(observability, "_run",
                               return_value=TELECOM_SAMPLE):
            for i in range(12):
                snap = s.call_end_snapshot(f"w{i}")
        self.assertEqual(snap["when"], "w11")
        self.assertEqual(snap["call_duration"], 45.0)
        self.assertEqual(len(s.call_end_snapshots), 10)
        self.assertEqual(s.call_end_snapshots[0]["when"], "w0")
        self.assertEqual(s.summary()["telephony"], None)
        self.assertIn("call_end_snapshots", s.summary())


class TestBridgeCallEndGate(unittest.TestCase):
    def test_noop_when_capture_btmon_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = pi_bridge.Bridge(link=FakeLink(), token="t", raw_dir=tmp,
                                 capture_btmon=False)
            with mock.patch.object(b.sampler,
                                   "call_end_snapshot") as snap:
                b._call_end_snapshot_async("call_idle")
            snap.assert_not_called()
            self.assertFalse(b._call_end_reported)
            m = b.pi_metrics()
            self.assertIn("telephony", m)
            self.assertIn("call_end_snapshots", m)


if __name__ == "__main__":
    unittest.main()
