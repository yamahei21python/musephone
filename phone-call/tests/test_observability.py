"""observability.SystemSampler / parse_bt_profile_state のテスト。実adb/実procなし。"""
import unittest
from unittest import mock

import helpers  # noqa: F401
import observability


class TestParseBtProfile(unittest.TestCase):
    def test_hits_and_none(self):
        text = ("Headset State: connected\n"
                "other line\n"
                "HFP audio connected\n")
        r = observability.parse_bt_profile_state(text)
        self.assertEqual(len(r), 2)
        self.assertIn("Headset State: connected", r)
        self.assertIn("HFP audio connected", r)
        self.assertIsNone(observability.parse_bt_profile_state(""))
        self.assertIsNone(observability.parse_bt_profile_state("nothing\n"))


class TestCallDurationUnit(unittest.TestCase):
    def _dur(self, start, end):
        return observability._call_duration_seconds(
            f"connectTime={start}\ndisconnectTime={end}")

    def test_epoch_seconds_not_treated_as_ms(self):
        self.assertEqual(self._dur(1700000000, 1700000045), 45.0)
        self.assertEqual(self._dur(1000000000, 1000000001), 1.0)

    def test_epoch_milliseconds(self):
        self.assertEqual(self._dur(1700000000000, 1700000045000), 45.0)

    def test_relative_seconds_and_boundary(self):
        self.assertEqual(self._dur(1000, 1045), 45.0)
        self.assertEqual(self._dur(1000, 4600), 3600.0)
        self.assertIsNone(self._dur(1000, 4601))  # 相対値で3600超は判別不能

    def test_mixed_units_and_negative_are_none(self):
        self.assertIsNone(self._dur(1700000000, 1700000045000))
        self.assertIsNone(self._dur(1700000045, 1700000000))
        self.assertIsNone(observability._call_duration_seconds(
            "connectTime=1000"))

    def test_over_max_duration_is_none(self):
        self.assertIsNone(
            self._dur(1700000000000, 1700000000000 + 86401 * 1000))


class TestSamplerSample(unittest.TestCase):
    def _state(self):
        return {
            "stat": "cpu  100 0 50 850 0 0 0 0 0 0\n",
            "mem": "MemTotal: 4096000 kB\nMemAvailable: 2048000 kB\n",
            "temp": "55000\n",
            "net": ("Inter-| Receive\n"
                    "usb0: 100 0 0 0 0 0 0 0 200 0 0 0 0 0 0 0\n"),
            "snmp": "Tcp: RtoAlgorithm RtoMin RetransSegs\nTcp: 1 200 5\n",
        }

    def _run(self, cmd, timeout=5):
        if cmd[1] == "lq":
            return "Link quality: 200"
        if cmd[1] == "rssi":
            return "RSSI return value: -55"
        return ""

    def _read(self, state):
        def f(path):
            if path == "/proc/stat":
                return state["stat"]
            if path == "/proc/meminfo":
                return state["mem"]
            if path.endswith("thermal_zone0/temp"):
                return state["temp"]
            if path == "/proc/net/dev":
                return state["net"]
            if path == "/proc/net/snmp":
                return state["snmp"]
            return ""
        return f

    def test_first_and_second_sample(self):
        state = self._state()
        s = observability.SystemSampler(get_mac=lambda: "AA:BB:CC:DD:EE:FF")
        with mock.patch.object(observability, "_read",
                               side_effect=self._read(state)), \
                mock.patch.object(observability, "_run",
                                  side_effect=self._run), \
                mock.patch.object(observability.os, "getloadavg",
                                  return_value=(0.5, 0.4, 0.3)):
            snap1 = s.sample()
            self.assertEqual(snap1["cpu_pct"], None)
            self.assertEqual(snap1["mem_avail_mb"], 2000)
            self.assertEqual(snap1["mem_total_mb"], 4000)
            self.assertEqual(snap1["temp_c"], 55.0)
            self.assertEqual(snap1["load1"], 0.5)
            self.assertEqual(snap1["bt_link_quality"], 200)
            self.assertEqual(snap1["bt_rssi"], -55)
            self.assertEqual(snap1["net_delta"], {})
            self.assertIsNone(snap1["tcp_retrans_delta"])
            # 2回目: cpu 500/1000 -> 50%, retrans +2, net delta
            state["stat"] = "cpu  600 0 100 1300 0 0 0 0 0 0\n"
            state["snmp"] = "Tcp: RtoAlgorithm RtoMin RetransSegs\nTcp: 1 200 7\n"
            state["net"] = ("Inter-| Receive\n"
                            "usb0: 150 0 0 0 0 0 0 0 220 0 0 0 0 0 0 0\n")
            snap2 = s.sample()
        self.assertEqual(snap2["cpu_pct"], 55.0)
        self.assertEqual(snap2["tcp_retrans_delta"], 2)
        self.assertEqual(snap2["net_delta"]["usb0"]["rx_bytes"], 50)
        self.assertEqual(snap2["net_delta"]["usb0"]["tx_bytes"], 20)
        self.assertEqual(s.samples, 2)
        summ = s.summary()
        self.assertEqual(summ["series"]["cpu_pct"]["last"], 55.0)

    def test_no_mac_skips_hcitool(self):
        state = self._state()
        s = observability.SystemSampler()
        with mock.patch.object(observability, "_read",
                               side_effect=self._read(state)), \
                mock.patch.object(observability, "_run") as run, \
                mock.patch.object(observability.os, "getloadavg",
                                  return_value=(0.1, 0.1, 0.1)):
            snap = s.sample()
        run.assert_not_called()
        self.assertIsNone(snap["bt_link_quality"])
        self.assertIsNone(snap["bt_rssi"])


class TestSamplerSnapshots(unittest.TestCase):
    def test_service_snapshot(self):
        s = observability.SystemSampler()
        with mock.patch.object(observability, "_run",
                               side_effect=["active\n", "inactive\n", ""]):
            states = s.service_snapshot("t0")
        self.assertEqual(states, {"pipewire": "active",
                                  "wireplumber": "inactive",
                                  "musephone-bridge": "unknown"})
        self.assertIn("t0", s.service_states)

    def test_android_snapshot_and_cap(self):
        telecom = ("CallAudioRouteStateMachine:\n  Current state: SPEAKER\n")
        bt = "Headset State: connected\n"
        s = observability.SystemSampler()

        def fake_run(cmd, timeout=5):
            if "telecom" in cmd:
                return telecom
            return bt

        with mock.patch.object(observability, "_run", side_effect=fake_run):
            for i in range(25):
                snap = s.android_snapshot(f"w{i}")
        self.assertEqual(snap["when"], "w24")
        self.assertEqual(snap["audio_route"], "SPEAKER")
        self.assertEqual(snap["bt_profile"], ["Headset State: connected"])
        self.assertEqual(len(s.android_snapshots), 20)
        self.assertEqual(s.android_snapshots[0]["when"], "w0")


if __name__ == "__main__":
    unittest.main()
