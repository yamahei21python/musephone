import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BRIDGE = os.path.dirname(_HERE)
if _BRIDGE not in sys.path:
    sys.path.insert(0, _BRIDGE)

import phone  # noqa: E402


def cp(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["adb"], rc, stdout=stdout, stderr=stderr)


class PhoneTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.patches = [
            mock.patch.object(phone, "BASE", self.tmp),
            mock.patch.object(phone, "STATE", self.tmp / "state.json"),
            mock.patch.object(phone, "LOGDIR", self.tmp / "logs"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def write_state(self, **kw):
        st = {"active": True, "actions": 0, "max_actions": 30,
              "deadline": time.time() + 100}
        st.update(kw)
        phone.STATE.write_text(json.dumps(st), encoding="utf-8")
        return st

    def read_state(self):
        return json.loads(phone.STATE.read_text(encoding="utf-8"))

    def read_log(self):
        events = []
        if phone.LOGDIR.exists():
            for f in sorted(phone.LOGDIR.glob("*.jsonl")):
                for line in f.read_text(encoding="utf-8").splitlines():
                    events.append(json.loads(line))
        return events


class GuardTest(PhoneTestBase):
    def test_inactive_raises(self):
        self.write_state(active=False)
        with self.assertRaises(SystemExit) as cm:
            phone.guard("tap")
        self.assertIn("no active task session", str(cm.exception))

    def test_deadline_exceeded_auto_stops(self):
        self.write_state(deadline=time.time() - 1)
        with self.assertRaises(SystemExit) as cm:
            phone.guard("tap")
        self.assertIn("AUTO-STOP", str(cm.exception))
        self.assertFalse(self.read_state()["active"])
        log = self.read_log()
        self.assertEqual(log[-1]["event"], "auto_stop")
        self.assertEqual(log[-1]["reason"], "deadline")
        self.assertEqual(log[-1]["during"], "tap")

    def test_max_actions_auto_stops(self):
        self.write_state(actions=3, max_actions=3)
        with self.assertRaises(SystemExit) as cm:
            phone.guard("swipe")
        self.assertIn("AUTO-STOP", str(cm.exception))
        self.assertFalse(self.read_state()["active"])
        log = self.read_log()
        self.assertEqual(log[-1]["reason"], "max_actions")
        self.assertEqual(log[-1]["during"], "swipe")

    def test_active_increments_actions(self):
        self.write_state(actions=1)
        st = phone.guard("tap")
        self.assertEqual(st["actions"], 2)
        self.assertEqual(self.read_state()["actions"], 2)
        self.assertEqual(self.read_log(), [])


class AllowlistTest(PhoneTestBase):
    def test_launch_rejects_unknown_app(self):
        self.write_state()
        with mock.patch.object(phone, "target") as tgt:
            with self.assertRaises(SystemExit) as cm:
                phone.cmd_launch(argparse.Namespace(app="chrome"))
        self.assertIn("REJECTED (F12 allowlist)", str(cm.exception))
        tgt.run.assert_not_called()
        log = self.read_log()
        self.assertEqual(log[-1]["event"], "launch_rejected")
        self.assertEqual(log[-1]["app"], "chrome")

    def test_launch_allowed_calls_adb(self):
        self.write_state()
        tgt = mock.Mock()
        tgt.run.return_value = cp(stdout="Events injected: 1\n")
        with mock.patch.object(phone, "target", tgt):
            phone.cmd_launch(argparse.Namespace(app="x"))
        self.assertEqual(tgt.run.call_args.args, (
            "shell", "monkey", "-p", "com.twitter.android",
            "-c", "android.intent.category.LAUNCHER", "1"))


class StopMarkerTest(PhoneTestBase):
    def test_stop_marker_stops_session(self):
        self.write_state()
        with self.assertRaises(SystemExit) as cm:
            phone.check_stop_markers("x 購入を確定 y", "ui-dump")
        self.assertIn("AUTO-STOP", str(cm.exception))
        self.assertFalse(self.read_state()["active"])
        log = self.read_log()
        self.assertEqual(log[-1]["reason"], "stop_marker:購入を確定")
        self.assertEqual(log[-1]["where"], "ui-dump")

    def test_cmd_dump_with_marker_aborts_before_parse(self):
        self.write_state()
        tgt = mock.Mock()
        tgt.run.side_effect = [
            cp(), cp(stdout='<hierarchy><node text="CAPTCHA"/></hierarchy>')
        ]
        with mock.patch.object(phone, "target", tgt):
            with self.assertRaises(SystemExit):
                phone.cmd_dump(argparse.Namespace())
        self.assertFalse(self.read_state()["active"])

    def test_check_current_screen_markers_fresh_dumps(self):
        tgt = mock.Mock()
        tgt.run.side_effect = [cp(), cp(stdout="<hierarchy/>")]
        with mock.patch.object(phone, "target", tgt):
            phone.check_current_screen_markers(fresh=True)
        self.assertEqual(tgt.run.call_count, 2)
        self.assertEqual(tgt.run.call_args_list[1].args,
                         ("shell", "cat", "/sdcard/window_dump.xml"))


class AtomicStateTest(PhoneTestBase):
    def test_parallel_processes_do_not_lose_updates(self):
        self.write_state(actions=0, max_actions=100000,
                         deadline=time.time() + 300)
        bridge = os.path.dirname(os.path.abspath(phone.__file__))
        worker = (
            "import sys\n"
            f"sys.path.insert(0, {bridge!r})\n"
            "import phone\n"
            "phone.STATE = phone.Path(sys.argv[1])\n"
            "phone.LOGDIR = phone.Path(sys.argv[2])\n"
            "n = int(sys.argv[3])\n"
            "for _ in range(n):\n"
            "    phone.guard('tap')\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", worker,
                              str(self.tmp / "state.json"),
                              str(self.tmp / "logs"), "10"])
            for _ in range(4)
        ]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        self.assertEqual(self.read_state()["actions"], 40)
        self.assertEqual(list(self.tmp.glob(".state.*.tmp")), [])

    def test_save_state_leaves_no_temp_file_and_valid_json(self):
        self.write_state(actions=3)
        with phone.state_locked():
            st = phone.load_state()
            st["actions"] = 4
            phone.save_state(st)
        self.assertEqual(self.read_state()["actions"], 4)
        self.assertEqual(list(self.tmp.glob(".state.*.tmp")), [])


class EscapeAndRegexTest(unittest.TestCase):
    def test_escape_input_text(self):
        self.assertEqual(phone.escape_input_text("hi there"), "hi%sthere")
        self.assertEqual(phone.escape_input_text("a&b|c"), "a\\&b\\|c")
        self.assertEqual(phone.escape_input_text(""), "")

    def test_shell_special_has_shell_chars(self):
        for ch in "\\\"'`$&|;<>()*?[]{}~!#":
            self.assertIn(ch, phone.SHELL_SPECIAL)

    def test_device_down_matches_adb_errors(self):
        self.assertTrue(phone.DEVICE_DOWN.search(
            "adb: device '127.0.0.1:15555' not found"))
        self.assertTrue(phone.DEVICE_DOWN.search("error: device offline"))
        self.assertTrue(phone.DEVICE_DOWN.search("no devices/emulators found"))

    def test_device_down_ignores_dump_text(self):
        self.assertIsNone(phone.DEVICE_DOWN.search("post says offline"))


class ShotTest(PhoneTestBase):
    def test_shot_bytes_path(self):
        self.write_state()
        payload = b"\x89PNG\r\n\x1a\nDATA"
        tgt = mock.Mock()
        tgt.run.return_value = cp(stdout=payload)
        with mock.patch.object(phone, "target", tgt):
            phone.cmd_shot(argparse.Namespace())
        self.assertEqual(tgt.run.call_args.args,
                         ("exec-out", "screencap", "-p"))
        self.assertEqual(tgt.run.call_args.kwargs, {"timeout": 180, "text": False})
        out = self.tmp / "last_shot.png"
        self.assertEqual(out.read_bytes(), payload)
        log = self.read_log()
        self.assertEqual(log[-1], {**log[-1], "event": "shot",
                                   "bytes": len(payload)})

    def test_shot_failure_raises_system_exit(self):
        self.write_state()
        tgt = mock.Mock()
        tgt.run.return_value = cp(rc=1, stdout=b"", stderr=b"device offline")
        with mock.patch.object(phone, "target", tgt):
            with self.assertRaises(SystemExit) as cm:
                phone.cmd_shot(argparse.Namespace())
        self.assertIn("screencap failed", str(cm.exception))
        self.assertFalse((self.tmp / "last_shot.png").exists())

    def test_shot_guarded_when_inactive(self):
        self.write_state(active=False)
        tgt = mock.Mock()
        with mock.patch.object(phone, "target", tgt):
            with self.assertRaises(SystemExit):
                phone.cmd_shot(argparse.Namespace())
        tgt.run.assert_not_called()


class AutoReconnectTest(PhoneTestBase):
    def test_phone_target_reconnects_once_and_logs(self):
        down = cp(rc=1, stdout="", stderr="adb: device '127.0.0.1:15555' not found")
        connect_ok = cp(stdout="connected to 127.0.0.1:15555")
        ok = cp(stdout="device\n")
        with mock.patch("musephone.common.adb.subprocess.run",
                        side_effect=[down, connect_ok, ok]) as m, \
                mock.patch("musephone.common.adb.time.sleep") as slp:
            r = phone.target.run("get-state")
        self.assertEqual(r.stdout, "device\n")
        cmds = [c.args[0] for c in m.call_args_list]
        self.assertEqual(cmds[0], [phone.ADB, "-s", phone.SERIAL, "get-state"])
        self.assertEqual(cmds[1], [phone.ADB, "connect", phone.SERIAL])
        self.assertEqual(cmds[2], [phone.ADB, "-s", phone.SERIAL, "get-state"])
        slp.assert_called_once_with(2)
        events = [e for e in self.read_log() if e["event"] == "auto_reconnect"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["during"], "get-state")

    def test_phone_target_retry_false_no_reconnect(self):
        down = cp(rc=1, stdout="", stderr="error: device offline")
        with mock.patch("musephone.common.adb.subprocess.run",
                        return_value=down) as m:
            r = phone.target.run("devices", use_serial=False, retry=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(m.call_count, 1)
        self.assertEqual([e for e in self.read_log()
                          if e["event"] == "auto_reconnect"], [])

    def test_cmd_status_prints_state_and_session(self):
        self.write_state()
        tgt = mock.Mock()
        tgt.run.return_value = cp(stdout="device\n")
        with mock.patch.object(phone, "target", tgt), \
                mock.patch("builtins.print") as p:
            phone.cmd_status(argparse.Namespace())
        self.assertEqual(tgt.run.call_args.args, ("get-state",))
        printed = " ".join(str(c.args[0]) for c in p.call_args_list)
        self.assertIn("device", printed)
        self.assertIn("session", printed)


if __name__ == "__main__":
    unittest.main()
