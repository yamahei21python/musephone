"""bt_control / volume_control モジュールのテスト。実機/adbなし。

BT接続・切断・リセットとSCO音量取得・設定を再利用モジュール化した
(2026-12-21本人指示)。CLIの安全策 (--yes必須、--dry-run無操作、
通話外の音量キー中止) もここで検証する。
"""
import unittest
from unittest import mock

import helpers  # noqa: F401

import android
import bt  # noqa: F401
import bt_control
import volume_control
from bt_control import BtControl, mask_mac
from volume_control import ScoVolumeControl, sco_current_index

VOLUMES_15 = {"STREAM_BLUETOOTH_SCO": {"min": 0, "max": 15,
                                       "current": {"bt_sco": 15}}}
VOLUMES_6 = {"STREAM_BLUETOOTH_SCO": {"min": 0, "max": 15,
                                      "current": {"bt_sco": 6}}}


def make_bt(**over):
    deps = dict(
        get_mac=lambda: "AA:BB:CC:DD:EE:FF",
        disconnect=mock.Mock(return_value=True),
        set_discoverable=mock.Mock(return_value=True),
        tap_connect=mock.Mock(return_value=True),
        is_connected=mock.Mock(return_value=False),
        get_nodes=lambda: (None, None, [], 42),
        get_profile=lambda: (42, "audio-gateway"),
        recover=mock.Mock(return_value=True),
        sleep=lambda s: None,
    )
    deps.update(over)
    return BtControl(**deps), deps


class TestMaskMac(unittest.TestCase):
    def test_masks_all_but_last_two(self):
        self.assertEqual(mask_mac("AA:BB:CC:DD:EE:FF"), "XX:XX:XX:XX:EE:FF")

    def test_none_and_garbage(self):
        self.assertIsNone(mask_mac(None))
        self.assertIsNone(mask_mac("not-a-mac"))

    def test_short_or_invalid_mac_not_exposed(self):
        for bad in ("AA:BB", "AA:BB:CC", "AA:BB:CC:DD",
                    "AA:BB:CC:DD:EE", "GG:BB:CC:DD:EE:FF",
                    "AA:BB:CC:DD:EE:FF:00", "AA:BB:CC:DD:EE:FF:"):
            self.assertIsNone(mask_mac(bad), bad)


class TestBtControl(unittest.TestCase):
    def test_status_read_only(self):
        ctl, deps = make_bt(is_connected=mock.Mock(return_value=True))
        st = ctl.status()
        self.assertTrue(st["connected"])
        self.assertEqual(st["mac_masked"], "XX:XX:XX:XX:EE:FF")
        self.assertTrue(st["card_present"])
        self.assertEqual(st["card_profile"], "audio-gateway")
        self.assertFalse(st["residual_sco_nodes"])
        deps["disconnect"].assert_not_called()
        deps["tap_connect"].assert_not_called()

    def test_disconnect_connected(self):
        ctl, deps = make_bt()
        r = ctl.disconnect()
        self.assertTrue(r["ok"])
        deps["disconnect"].assert_called_once_with("AA:BB:CC:DD:EE:FF")

    def test_disconnect_not_connected_is_noop(self):
        ctl, deps = make_bt(get_mac=lambda: None)
        r = ctl.disconnect()
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"], "not_connected")
        deps["disconnect"].assert_not_called()

    def test_connect_taps_and_waits(self):
        states = iter([False, False, True])
        ctl, deps = make_bt(is_connected=mock.Mock(
            side_effect=lambda: next(states, True)))
        r = ctl.connect()
        self.assertTrue(r["ok"])
        deps["tap_connect"].assert_called_once()
        # 発見可能化は on→off の順で必ず戻す
        calls = [c.args[0] for c in deps["set_discoverable"].call_args_list]
        self.assertEqual(calls, [True, False])

    def test_connect_already_connected(self):
        ctl, deps = make_bt(is_connected=mock.Mock(return_value=True))
        r = ctl.connect()
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"], "already_connected")
        deps["tap_connect"].assert_not_called()

    def test_connect_tap_failure_restores_discoverable(self):
        ctl, deps = make_bt(tap_connect=mock.Mock(return_value=False))
        r = ctl.connect()
        self.assertFalse(r["ok"])
        calls = [c.args[0] for c in deps["set_discoverable"].call_args_list]
        self.assertEqual(calls, [True, False])

    def test_reset_delegates_to_resetter(self):
        resetter = mock.Mock()
        resetter.reset.return_value = {"ok": True, "action": "bt_reconnect"}
        cls = mock.Mock(return_value=resetter)
        ctl, _deps = make_bt(resetter_cls=cls)
        r = ctl.reset()
        self.assertTrue(r["ok"])
        # 省略時は現在ノードから card_id/sink/source を渡す
        resetter.reset.assert_called_once_with(42, None, None)


class TestBtCli(unittest.TestCase):
    def test_status_ok(self):
        ctl, _ = make_bt()
        self.assertEqual(bt_control.main(["status", "--json"],
                                         control=ctl), 0)

    def test_state_change_requires_yes(self):
        ctl, deps = make_bt()
        rc = bt_control.main(["disconnect"], control=ctl)
        self.assertEqual(rc, 2)
        deps["disconnect"].assert_not_called()

    def test_dry_run_no_state_change(self):
        ctl, deps = make_bt()
        rc = bt_control.main(["reset", "--dry-run"], control=ctl)
        self.assertEqual(rc, 0)
        deps["disconnect"].assert_not_called()
        deps["tap_connect"].assert_not_called()


class TestScoVolumeControl(unittest.TestCase):
    def test_current_index(self):
        self.assertEqual(sco_current_index(VOLUMES_15), 15)
        self.assertIsNone(sco_current_index({}))
        self.assertIsNone(sco_current_index({"error": "x"}))

    def test_get(self):
        ctl = ScoVolumeControl(get_volumes=lambda: VOLUMES_15,
                               send_keys=mock.Mock(), sleep=lambda s: None)
        self.assertEqual(ctl.get()["current_index"], 15)

    def test_set_target_down_to_6(self):
        snapshots = iter([VOLUMES_15, VOLUMES_6])
        send = mock.Mock(return_value=[0] * 9)
        ctl = ScoVolumeControl(get_volumes=lambda: next(snapshots),
                               send_keys=send, sleep=lambda s: None)
        r = ctl.set_target(target=6)
        self.assertTrue(r["ok"])
        self.assertEqual(r["plan"], [(android.VOLUME_DOWN_KEYEVENT, 9)])
        self.assertEqual(r["presses"], 9)
        self.assertEqual(r["current_index"], 6)
        send.assert_called_once_with([(android.VOLUME_DOWN_KEYEVENT, 9)])

    def test_set_target_already_6_no_keys(self):
        send = mock.Mock(return_value=[])
        ctl = ScoVolumeControl(get_volumes=lambda: VOLUMES_6,
                               send_keys=send, sleep=lambda s: None)
        r = ctl.set_target(target=6)
        self.assertTrue(r["ok"])
        self.assertEqual(r["plan"], [])
        self.assertEqual(r["presses"], 0)

    def test_step_up(self):
        send = mock.Mock(return_value=[0])
        ctl = ScoVolumeControl(get_volumes=lambda: VOLUMES_6,
                               send_keys=send, sleep=lambda s: None)
        r = ctl.step("up", presses=1)
        self.assertEqual(r["plan"], [(android.VOLUME_UP_KEYEVENT, 1)])


class TestVolumeCli(unittest.TestCase):
    def make_ctl(self):
        send = mock.Mock(return_value=[0] * 9)
        ctl = ScoVolumeControl(
            get_volumes=mock.Mock(side_effect=[VOLUMES_15, VOLUMES_6,
                                               VOLUMES_15, VOLUMES_6]),
            send_keys=send, sleep=lambda s: None)
        return ctl, send

    def test_get_ok(self):
        ctl, _send = self.make_ctl()
        self.assertEqual(volume_control.main(["get", "--json"],
                                             control=ctl), 0)

    def test_set_requires_yes(self):
        ctl, send = self.make_ctl()
        rc = volume_control.main(["set", "--target", "6"], control=ctl,
                                 get_call_state=lambda: 2)
        self.assertEqual(rc, 2)
        send.assert_not_called()

    def test_set_dry_run_no_keys(self):
        ctl, send = self.make_ctl()
        rc = volume_control.main(["set", "--target", "6", "--dry-run"],
                                 control=ctl, get_call_state=lambda: 2)
        self.assertEqual(rc, 0)
        send.assert_not_called()

    def test_set_outside_call_aborts(self):
        ctl, send = self.make_ctl()
        rc = volume_control.main(["set", "--target", "6", "--yes"],
                                 control=ctl, get_call_state=lambda: 0)
        self.assertEqual(rc, 2)
        send.assert_not_called()

    def test_set_in_call_runs(self):
        ctl, send = self.make_ctl()
        rc = volume_control.main(["set", "--target", "6", "--yes"],
                                 control=ctl, get_call_state=lambda: 2)
        self.assertEqual(rc, 0)
        send.assert_called_once()

    def test_target_out_of_range_rejected(self):
        ctl, send = self.make_ctl()
        for target in ("-1", "16"):
            rc = volume_control.main(
                ["set", "--target", target, "--yes"],
                control=ctl, get_call_state=lambda: 2)
            self.assertEqual(rc, 2, target)
        send.assert_not_called()

    def test_negative_presses_rejected(self):
        ctl, send = self.make_ctl()
        rc = volume_control.main(
            ["up", "--presses", "-1", "--yes"],
            control=ctl, get_call_state=lambda: 2)
        self.assertEqual(rc, 2)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
