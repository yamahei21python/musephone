"""通話中音量キー方式 (反響対策) のテスト。実ネットワーク/adbなし。

背景 (2026-12-20): 本人の声だけ反響。settings値書き換えは
AudioService実音量に効かないと実測で判明 (VOICE_CALL 7/7・BT_SCO
15/15のまま)。cmd media_session volumeもAppOps不具合で不可。
対策は通話開始直後の音量キー (keyevent 25) 複数回で、Android実音量の
前後をdumpsysで記録すること。job=10実測でキーはSTREAM_BLUETOOTH_SCO
15->9 (6回=6段) を操作し、wpctl sink 0.5はAndroidへ同期しなかった
ため外した。下限1まで下げたjob=11では相手音声RMS最大151で
ゲート閾値450に届かず会話不成立だったため、目標値は6へ見直し、
現在値が目標未満なら音量キー上げで戻す方式にした。
"""
import unittest
from unittest import mock

import helpers  # noqa: F401

import pi_bridge

DUMPSYS_AUDIO = """\
Audio State:
- STREAM_VOICE_CALL:
   Muted: false
   Min: 1
   Max: 7
   streamVolume:7
   Current: 1 (earpiece): 7, 2 (speaker): 7, 10 (bt_sco): 5, 80 (bt_a2dp): 5, 40000000 (default): 5
   Devices: bt_sco(10)
   Volume Group: AUDIO_STREAM_VOICE_CALL

- STREAM_MUSIC:
   Min: 0
   Max: 15
   Current: 2 (speaker): 13
   Devices: speaker(2)

- STREAM_BLUETOOTH_SCO:
   Muted: false
   Min: 0
   Max: 15
   streamVolume:15
   Current: 1 (earpiece): 15, 10 (bt_sco): 15, 80 (bt_a2dp): 7, 40000000 (default): 7
   Devices: bt_sco(10)
   Volume Group: AUDIO_STREAM_BLUETOOTH_SCO

- VOLUME GROUP AUDIO_STREAM_VOICE_CALL:
   Min: 1
   Max: 7
   Current: 1 (earpiece): 1, 2 (speaker): 1
   Devices: earpiece
"""


class TestParseStreamVolumes(unittest.TestCase):
    def test_parses_voice_call_and_bt_sco(self):
        out = pi_bridge.parse_stream_volumes(DUMPSYS_AUDIO)
        vc = out["STREAM_VOICE_CALL"]
        self.assertEqual((vc["min"], vc["max"]), (1, 7))
        self.assertEqual(vc["current"]["earpiece"], 7)
        self.assertEqual(vc["current"]["speaker"], 7)
        self.assertEqual(vc["current"]["bt_sco"], 5)
        self.assertEqual(vc["devices"], "bt_sco(10)")
        sco = out["STREAM_BLUETOOTH_SCO"]
        self.assertEqual((sco["min"], sco["max"]), (0, 15))
        self.assertEqual(sco["current"]["bt_sco"], 15)

    def test_ignores_other_streams_and_volume_group(self):
        out = pi_bridge.parse_stream_volumes(DUMPSYS_AUDIO)
        self.assertNotIn("STREAM_MUSIC", out)
        # VOLUME GROUP側のCurrent (1) で上書きされていないこと
        self.assertEqual(
            out["STREAM_VOICE_CALL"]["current"]["earpiece"], 7)

    def test_empty_input(self):
        self.assertEqual(pi_bridge.parse_stream_volumes(""), {})
        self.assertEqual(pi_bridge.parse_stream_volumes(None), {})


class TestAndroidAudioVolumes(unittest.TestCase):
    def test_snapshot_via_adb(self):
        def fake_run(cmd, **kw):
            self.assertEqual(cmd, ["adb", "shell", "dumpsys", "audio"])
            return mock.Mock(stdout=DUMPSYS_AUDIO, returncode=0)

        out = pi_bridge.android_audio_volumes(run=fake_run)
        self.assertEqual(out["STREAM_VOICE_CALL"]["current"]["bt_sco"], 5)

    def test_failure_returns_error_not_raise(self):
        def fake_run(cmd, **kw):
            raise OSError("adb gone")

        out = pi_bridge.android_audio_volumes(run=fake_run)
        self.assertIn("error", out)


class TestSendVolumeDown(unittest.TestCase):
    def test_presses_requested_times(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout="", returncode=0)

        rcs = pi_bridge.send_volume_down(14, run=fake_run,
                                         sleep=lambda s: None)
        self.assertEqual(len(calls), 14)
        for c in calls:
            self.assertEqual(
                c, ["adb", "shell", "input", "keyevent", "25"])
        self.assertEqual(rcs, [0] * 14)


class TestVolumeKeyPlan(unittest.TestCase):
    def _before(self, current):
        return {"STREAM_BLUETOOTH_SCO": {
            "min": 0, "max": 15, "current": {"bt_sco": current}}}

    def test_target_is_six(self):
        # job=11: 下限1では相手RMS最大151でゲート不発。目標6へ見直し
        self.assertEqual(pi_bridge.SCO_VOLUME_TARGET_INDEX, 6)

    def test_down_from_max_and_current(self):
        # job=10実測: 1回=1段。15->6 は下げ9回、9->6 は下げ3回
        self.assertEqual(pi_bridge.volume_key_plan(self._before(15)),
                         [(25, 9)])
        self.assertEqual(pi_bridge.volume_key_plan(self._before(9)),
                         [(25, 3)])

    def test_zero_press_stage_is_omitted(self):
        # 現在値不明+target=0 で上げ0回の段を計画に含めない
        self.assertEqual(pi_bridge.volume_key_plan({}, target=0),
                         [(pi_bridge.VOLUME_DOWN_KEYEVENT,
                           pi_bridge.SCO_VOLUME_MAX_PRESSES)])

    def test_up_when_below_target(self):
        # job=11後の現在値1等、目標未満なら上げて戻す
        self.assertEqual(pi_bridge.volume_key_plan(self._before(1)),
                         [(24, 5)])
        self.assertEqual(pi_bridge.volume_key_plan(self._before(0)),
                         [(24, 6)])

    def test_at_target_no_presses(self):
        self.assertEqual(pi_bridge.volume_key_plan(self._before(6)), [])

    def test_unknown_current_resets_via_min(self):
        # 現在値不明時は下げ15回で最小0へ頭打ち→上げ6回で確定
        self.assertEqual(pi_bridge.SCO_VOLUME_MAX_PRESSES, 15)
        for before in (None, {}, {"error": "adb gone"},
                       {"STREAM_BLUETOOTH_SCO": {"current": {}}}):
            self.assertEqual(pi_bridge.volume_key_plan(before),
                             [(25, 15), (24, 6)])


class TestSendVolumeKeys(unittest.TestCase):
    def test_plan_sent_in_order(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd[-1])
            return mock.Mock(stdout="", returncode=0)

        rcs = pi_bridge.send_volume_keys([(25, 2), (24, 1)],
                                         run=fake_run,
                                         sleep=lambda s: None)
        self.assertEqual(calls, ["25", "25", "24"])
        self.assertEqual(rcs, [0] * 3)


class TestWpctlSinkRemoved(unittest.TestCase):
    def test_wpctl_sink_lowering_gone(self):
        # job=10でAndroid同期なし・AI音声を小さくするだけのため廃止
        self.assertFalse(hasattr(pi_bridge, "lower_sco_sink_volume"))
        self.assertFalse(hasattr(pi_bridge, "SCO_SINK_VOLUME_TARGET"))


class TestShouldRun(unittest.TestCase):
    def test_fires_once_when_offhook_with_fresh_nodes(self):
        self.assertTrue(pi_bridge.volume_control_should_run(
            dialed=True, state=2, have_fresh_nodes=True,
            already_done=False))

    def test_not_before_offhook(self):
        # 通話外で送るとMUSIC音量が下がるだけなので送らない
        for state in (0, 1, None):
            self.assertFalse(pi_bridge.volume_control_should_run(
                dialed=True, state=state, have_fresh_nodes=True,
                already_done=False))

    def test_not_without_nodes_or_dial_or_twice(self):
        self.assertFalse(pi_bridge.volume_control_should_run(
            True, 2, False, False))
        self.assertFalse(pi_bridge.volume_control_should_run(
            False, 2, True, False))
        self.assertFalse(pi_bridge.volume_control_should_run(
            True, 2, True, True))


class TestSettingsMinimizationRemoved(unittest.TestCase):
    def test_quiet_xperia_earpiece_gone(self):
        # settings書き換えは実音量に効かないため廃止済み
        self.assertFalse(hasattr(pi_bridge, "quiet_xperia_earpiece"))


if __name__ == "__main__":
    unittest.main()
