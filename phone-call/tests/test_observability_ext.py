"""観測拡張 (通話終了理由・電波状態) のテスト。adbは叩かない。"""
import tempfile
import unittest
from unittest import mock

from helpers import FakeLink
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


class TestPiiMasking(unittest.TestCase):
    def test_bt_profile_state_masks_mac_and_phone(self):
        text = ("Headset State: connected AA:BB:CC:DD:EE:FF 09012345678\n")
        r = observability.parse_bt_profile_state(text)
        self.assertIsNotNone(r)
        joined = "\n".join(r)
        self.assertNotIn("AA:BB:CC:DD:EE:FF", joined)
        self.assertNotIn("09012345678", joined)
        self.assertIn("**:**:**:**:**:", joined)
        self.assertIn("***5678", joined)

    def test_telecom_end_fallback_masks_pii(self):
        text = ("disconnect reason: 09012345678 "
                "aa:bb:cc:dd:ee:ff\n")
        r = observability.parse_telecom_end(text)
        self.assertEqual(len(r["disconnect_causes"]), 1)
        entry = r["disconnect_causes"][0]
        self.assertNotIn("09012345678", entry)
        self.assertNotIn("aa:bb:cc:dd:ee:ff", entry.lower())
        self.assertIn("***5678", entry)
        self.assertIn("**:**:**:**:**:", entry)

    def test_mask_text_separated_international_phone_and_uuid(self):
        uuid = "d3a87137-5e45-436b-9952-316587e3c8d8"
        for raw in ("090-1234-5678", "090 1234 5678", "+81 90-1234-5678",
                    "+819012345678", "03-1234-5678"):
            out = observability._mask_text(f"tel {raw} end")
            self.assertEqual(out, "tel ***5678 end", raw)
        out = observability._mask_text(f"handle {uuid} end")
        self.assertNotIn("d3a87137", out)
        self.assertIn("***c8d8", out)

    def test_summary_masks_raw_snapshot_lines(self):
        s = observability.SystemSampler()
        s.android_snapshots.append(
            {"when": "t", "bt_profile": ["HFP 09012345678"]})
        raw = ("Call id=1 state=ACTIVE\n"
               "disconnect reason: 09012345678\n")
        s.call_end_snapshots.append(
            {"when": "t", **observability.parse_telecom_end(raw)})
        summ = str(s.summary())
        self.assertNotIn("09012345678", summ)
        self.assertIn("***5678", summ)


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
