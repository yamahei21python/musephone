"""LINE通話経路 (Pi側) の修正テスト: 名前検証・通話画面検証・hangup・watchdog。"""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import android
import line_dial_pi
import pi_bridge


def make_xml(nodes):
    """[(text, desc, (x1, y1, x2, y2)), ...] -> uiautomator xml。"""
    out = ["<hierarchy>"]
    for text, desc, (x1, y1, x2, y2) in nodes:
        out.append(
            f'<node text="{text}" content-desc="{desc}" '
            f'bounds="[{x1},{y1}][{x2},{y2}]" />')
    out.append("</hierarchy>")
    return "".join(out)


class FakeLink:
    def __init__(self):
        self.ctrl = []

    def send_ctrl(self, obj):
        self.ctrl.append(obj)


def make_bridge(tmp, token="secret-token"):
    return pi_bridge.Bridge(link=FakeLink(), token=token, raw_dir=tmp)


class TestTargetNode(unittest.TestCase):
    def test_match_text(self):
        nodes = [{"text": "本人", "desc": "", "bounds": (0, 100, 10, 200)}]
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": "本人"}):
            self.assertEqual(line_dial_pi.target_node(nodes), nodes[0])

    def test_match_desc(self):
        nodes = [{"text": "", "desc": "本人", "bounds": (0, 100, 10, 200)}]
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": "本人"}):
            self.assertEqual(line_dial_pi.target_node(nodes), nodes[0])

    def test_excludes_recently_added(self):
        nodes = [
            {"text": "本人", "desc": "", "bounds": (0, 100, 10, 200)},
            {"text": "本人", "desc": "新しく追加", "bounds": (0, 300, 10, 400)},
            {"text": "", "desc": "本人 今日追加", "bounds": (0, 500, 10, 600)},
            {"text": "新しく追加 本人", "desc": "", "bounds": (0, 700, 10, 800)},
        ]
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": "本人"}):
            hit = line_dial_pi.target_node(nodes)
        self.assertEqual(hit["bounds"], (0, 100, 10, 200))

    def test_selects_lowest(self):
        nodes = [
            {"text": "本人", "desc": "", "bounds": (0, 100, 10, 200)},
            {"text": "本人", "desc": "", "bounds": (0, 800, 10, 900)},
            {"text": "本人", "desc": "", "bounds": (0, 400, 10, 500)},
        ]
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": "本人"}):
            hit = line_dial_pi.target_node(nodes)
        self.assertEqual(hit["bounds"], (0, 800, 10, 900))

    def test_no_match_returns_none(self):
        nodes = [{"text": "他人", "desc": "", "bounds": (0, 100, 10, 200)}]
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": "本人"}):
            self.assertIsNone(line_dial_pi.target_node(nodes))


class TestMainFlow(unittest.TestCase):
    def _run_main(self, xmls, name="本人"):
        """line_dial_pi.main を fake adb / fake time で実行。"""
        seq = list(xmls)
        adb_calls = []
        clock = {"t": 0.0}

        def fake_adb(*args, **kw):
            adb_calls.append(args)
            if args[:2] == ("shell", "cat"):
                return seq.pop(0) if len(seq) > 1 else seq[0]
            return ""

        def fake_time():
            return clock["t"]

        def fake_sleep(s):
            clock["t"] += 1000.0  # 1回のsleepでdeadline超過 (ループ1周で終了)

        env = {} if name is None else {"LINE_FRIEND_NAME": name}
        out = []
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(line_dial_pi, "adb", fake_adb), \
                mock.patch.object(line_dial_pi.time, "time", fake_time), \
                mock.patch.object(line_dial_pi.time, "sleep", fake_sleep), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: out.append(
                               " ".join(str(x) for x in a))):
            if name is None:
                os.environ.pop("LINE_FRIEND_NAME", None)
            rc = line_dial_pi.main()
        return rc, out, adb_calls

    def test_missing_name_returns_2_without_adb(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(line_dial_pi, "adb") as adb_mock, \
                mock.patch("sys.stderr"):
            os.environ.pop("LINE_FRIEND_NAME", None)
            rc = line_dial_pi.main()
        self.assertEqual(rc, 2)
        adb_mock.assert_not_called()

    def test_success_flow_prints_tapped(self):
        friends = make_xml([
            ("本人", "", (0, 100, 100, 200)),
            ("本人", "新しく追加", (0, 900, 100, 1000)),
        ])
        profile = make_xml([
            ("本人", "", (0, 50, 100, 100)),
            ("音声通話", "", (100, 1200, 300, 1250)),
        ])
        dialog = make_xml([("開始", "", (400, 800, 500, 860))])
        calling = make_xml([("マイクをミュート", "", (0, 0, 100, 50))])
        rc, out, _ = self._run_main(
            [friends, profile, profile, dialog, calling])
        self.assertEqual(rc, 0)
        self.assertIn("LINE_VOICE_CALL_TAPPED", out)

    def test_profile_name_mismatch_returns_1(self):
        friends = make_xml([("本人", "", (0, 100, 100, 200))])
        wrong = make_xml([
            ("他人", "", (0, 50, 100, 100)),
            ("音声通話", "", (100, 1200, 300, 1250)),
        ])
        rc, out, _ = self._run_main([friends, wrong])
        self.assertEqual(rc, 1)
        self.assertFalse(any("LINE_VOICE_CALL_TAPPED" in s for s in out))
        self.assertTrue(any("friend name not on profile" in s for s in out))

    def test_call_screen_missing_returns_1(self):
        friends = make_xml([("本人", "", (0, 100, 100, 200))])
        profile = make_xml([
            ("本人", "", (0, 50, 100, 100)),
            ("音声通話", "", (100, 1200, 300, 1250)),
        ])
        dialog = make_xml([("開始", "", (400, 800, 500, 860))])
        not_call = make_xml([("ホーム", "", (0, 0, 100, 50))])
        rc, out, _ = self._run_main(
            [friends, profile, profile, dialog, not_call])
        self.assertEqual(rc, 1)
        self.assertFalse(any("LINE_VOICE_CALL_TAPPED" in s for s in out))
        self.assertTrue(any("call screen not shown" in s for s in out))


class TestHangupLine(unittest.TestCase):
    def test_hangup_line_runs_force_stop(self):
        logs = []
        with mock.patch.object(android.subprocess, "run") as run:
            android.hangup_line(log=lambda *a: logs.append(a))
        run.assert_called_once_with(
            ["adb", "shell", "am", "force-stop", "jp.naver.line.android"],
            capture_output=True, timeout=10)
        self.assertTrue(any("line hangup sent" in str(x) for x in logs))


class TestBridgeLine(unittest.TestCase):
    def test_hangup_external_uses_hangup_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.external = True
            b.dialed = True
            with mock.patch.object(pi_bridge._android, "hangup_line") as hl, \
                    mock.patch.object(pi_bridge._android, "hangup") as h:
                b.hangup()
            hl.assert_called_once()
            h.assert_not_called()

    def test_hangup_non_external_uses_keyevent_hangup(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            with mock.patch.object(pi_bridge._android, "hangup_line") as hl, \
                    mock.patch.object(pi_bridge._android, "hangup") as h:
                b.hangup()
            h.assert_called_once()
            hl.assert_not_called()

    def test_ensure_hangup_external_ignores_call_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.external = True
            b.dialed = True
            with mock.patch.object(pi_bridge, "call_state",
                                   return_value=0) as cs, \
                    mock.patch.object(b, "hangup") as hg:
                b.ensure_hangup()
            cs.assert_not_called()
            hg.assert_called_once()

    def test_external_watchdog_two_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.on_ctrl({"cmd": "auth", "token": "secret-token"})
            b.on_ctrl({"cmd": "arm_external", "approved": True})
            self.assertTrue(b.external)
            self.assertEqual(b.watchdog.timeout_after, 120.0)
            b.watchdog.dial_at = 1.0
            with mock.patch.object(b.elog, "emit") as emit:
                b.on_ctrl({"cmd": "external_dial_done"})
            self.assertEqual(b.watchdog.timeout_after, 45.0)
            self.assertNotEqual(b.watchdog.dial_at, 1.0)
            emit.assert_any_call("external_dial_done", {})
            self.assertIn("external_dial_done", b.timing.marks)

    def test_external_dial_done_ignored_when_not_external(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.on_ctrl({"cmd": "auth", "token": "secret-token"})
            before = b.watchdog.timeout_after
            b.on_ctrl({"cmd": "external_dial_done"})
            self.assertEqual(b.watchdog.timeout_after, before)
            self.assertIsNone(b.watchdog.dial_at)


if __name__ == "__main__":
    unittest.main()
