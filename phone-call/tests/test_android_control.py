"""android_control (ADB UI操作・XML解析・CLI) のテスト。adbは叩かない。"""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import android_control as ac


def make_xml(items):
    """[(text, desc, bounds, rid), ...] -> uiautomator XML。"""
    out = ["<hierarchy>"]
    for item in items:
        text, desc, bounds = item[:3]
        rid = item[3] if len(item) > 3 else ""
        x1, y1, x2, y2 = bounds
        out.append(
            f'<node text="{text}" content-desc="{desc}" '
            f'resource-id="{rid}" '
            f'bounds="[{x1},{y1}][{x2},{y2}]" />')
    out.append("</hierarchy>")
    return "".join(out)


class TestParseNodes(unittest.TestCase):
    def test_parse_fields_and_bounds(self):
        xml = make_xml([
            ("本人", "desc1", (0, 100, 200, 300), "pkg:id/row"),
        ])
        nodes = ac.parse_nodes(xml)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["text"], "本人")
        self.assertEqual(nodes[0]["desc"], "desc1")
        self.assertEqual(nodes[0]["bounds"], (0, 100, 200, 300))
        self.assertEqual(nodes[0]["resource_id"], "pkg:id/row")

    def test_skips_node_without_bounds(self):
        xml = ('<hierarchy><node text="A" />'
               '<node text="B" bounds="[0,0][10,10]" /></hierarchy>')
        nodes = ac.parse_nodes(xml)
        self.assertEqual([n["text"] for n in nodes], ["B"])

    def test_empty_or_none(self):
        self.assertEqual(ac.parse_nodes(""), [])
        self.assertEqual(ac.parse_nodes(None), [])

    def test_node_center(self):
        node = {"bounds": (0, 100, 200, 300)}
        self.assertEqual(ac.node_center(node), (100, 200))
        self.assertIsNone(ac.node_center({}))


class TestFindHelpers(unittest.TestCase):
    def setUp(self):
        self.nodes = ac.parse_nodes(make_xml([
            ("友だち", "", (0, 0, 10, 10)),
            ("本人", "下の本人", (0, 100, 10, 110)),
            ("音声通話", "", (100, 120, 200, 140)),
        ]))

    def test_find_exact_and_desc_contains(self):
        self.assertEqual(ac.find(self.nodes, text="音声通話")["text"],
                         "音声通話")
        self.assertEqual(
            ac.find(self.nodes, desc_contains="本人")["text"], "本人")
        self.assertIsNone(ac.find(self.nodes, text="無い"))

    def test_find_contains_and_name_visible(self):
        self.assertEqual(
            ac.find_contains(self.nodes, ("マイク", "音声通話"))["text"],
            "音声通話")
        self.assertIsNone(ac.find_contains(self.nodes, ("マイク",)))
        self.assertEqual(
            ac.name_visible(self.nodes, "本人")["text"], "本人")
        self.assertIsNone(ac.name_visible(self.nodes, ""))
        self.assertIsNone(ac.name_visible(self.nodes, "他人"))


class TestDumpAndWait(unittest.TestCase):
    def test_dump_nodes_uses_adb_in_order(self):
        xml = make_xml([("開始", "", (0, 0, 10, 10))])
        calls = []

        def fake_adb(*args, **kw):
            calls.append(args)
            if args[:2] == ("shell", "cat"):
                return xml
            return ""

        nodes = ac.dump_nodes(adb_fn=fake_adb)
        self.assertEqual(nodes[0]["text"], "開始")
        self.assertEqual(calls, [
            ("shell", "uiautomator", "dump", ac.UI_XML_PATH),
            ("shell", "cat", ac.UI_XML_PATH),
        ])

    def test_wait_for_hit(self):
        xml = make_xml([("音声通話", "", (0, 0, 10, 10))])

        def fake_adb(*args, **kw):
            return xml if args[:2] == ("shell", "cat") else ""

        hit, nodes = ac.wait_for(
            lambda ns: ac.find(ns, text="音声通話"),
            timeout=5, adb_fn=fake_adb)
        self.assertIsNotNone(hit)
        self.assertEqual(len(nodes), 1)

    def test_wait_for_timeout_returns_none_and_last_nodes(self):
        xml = make_xml([("ホーム", "", (0, 0, 10, 10))])

        def fake_adb(*args, **kw):
            return xml if args[:2] == ("shell", "cat") else ""

        clock = iter([0.0, 1.0, 2.0, 3.0])
        with mock.patch.object(ac.time, "time", lambda: next(clock)), \
                mock.patch.object(ac.time, "sleep", lambda s: None):
            hit, nodes = ac.wait_for(
                lambda ns: ac.find(ns, text="無い"),
                timeout=2, adb_fn=fake_adb)
        self.assertIsNone(hit)
        self.assertEqual(nodes[0]["text"], "ホーム")

    def test_verify_immediate_and_timeout(self):
        xml = make_xml([("本人", "", (0, 0, 10, 10))])

        def fake_adb(*args, **kw):
            return xml if args[:2] == ("shell", "cat") else ""

        self.assertEqual(ac.verify("本人", adb_fn=fake_adb)["text"], "本人")
        self.assertIsNone(ac.verify("無い", adb_fn=fake_adb))


class TestActions(unittest.TestCase):
    def test_adb_nonzero_raises_with_detail(self):
        result = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="device offline")
        with mock.patch.object(ac.subprocess, "run",
                               return_value=result):
            with self.assertRaisesRegex(RuntimeError, "device offline"):
                ac.adb("shell", "echo", "x")

    def test_home_default_subprocess(self):
        logs = []
        with mock.patch.object(ac.subprocess, "run") as run:
            run.return_value.returncode = 0
            ok = ac.home(sleep=lambda s: None, log=lambda *a: logs.append(a))
        self.assertTrue(ok)
        run.assert_called_once_with(
            ["adb", "shell", "input", "keyevent", "3"],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(logs, [("go_home rc", 0)])

    def test_home_failure_returns_false(self):
        logs = []
        with mock.patch.object(ac.subprocess, "run",
                               side_effect=OSError("no adb")):
            ok = ac.home(sleep=lambda s: None, log=lambda *a: logs.append(a))
        self.assertFalse(ok)
        self.assertEqual(logs[0][0], "go_home error")

    def test_home_with_adb_fn(self):
        calls = []
        ac.home(adb_fn=lambda *a, **k: calls.append(a) or "",
                sleep=lambda s: None, wait_s=0)
        self.assertEqual(calls, [("shell", "input", "keyevent", "3")])

    def test_tap_xy_and_tap_node(self):
        calls = []

        def fake_adb(*args, **kw):
            calls.append(args)
            return ""

        ac.tap_xy(12, 34, adb_fn=fake_adb)
        node = {"bounds": (10, 20, 30, 40)}
        ac.tap_node(node, adb_fn=fake_adb)
        self.assertEqual(calls[0], ("shell", "input", "tap", "12", "34"))
        self.assertEqual(calls[1], ("shell", "input", "tap", "20", "30"))
        with self.assertRaises(ValueError):
            ac.tap_node({}, adb_fn=fake_adb)

    def test_launch_app_and_start_activity(self):
        calls = []
        sleeps = []

        def fake_adb(*args, **kw):
            calls.append(args)
            return ""

        with mock.patch.object(ac.time, "sleep", lambda s: sleeps.append(s)):
            ac.launch_app("jp.naver.line.android", wait=3,
                          adb_fn=fake_adb)
        self.assertEqual(calls[0], (
            "shell", "monkey", "-p", "jp.naver.line.android",
            "-c", "android.intent.category.LAUNCHER", "1"))
        self.assertEqual(sleeps, [3])
        calls.clear()
        ac.start_activity("android.settings.BLUETOOTH_SETTINGS",
                          adb_fn=fake_adb)
        self.assertEqual(calls[0], (
            "shell", "am", "start", "-a",
            "android.settings.BLUETOOTH_SETTINGS"))

    def test_force_stop_exact_call(self):
        with mock.patch.object(ac.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(ac.force_stop("jp.naver.line.android"), 0)
        run.assert_called_once_with(
            ["adb", "shell", "am", "force-stop", "jp.naver.line.android"],
            capture_output=True, timeout=10)

    def test_send_keyevent(self):
        calls = []

        def fake_adb(*args, **kw):
            calls.append(args)
            return 0

        self.assertEqual(ac.send_keyevent(6, adb_fn=fake_adb), 0)
        self.assertEqual(calls, [("shell", "input", "keyevent", "6")])

    def test_screenshot_writes_png(self):
        png = b"\x89PNG\r\n\x1a\nfake"
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=png, stderr=b"")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ac.subprocess, "run",
                                  return_value=done) as run:
            path = os.path.join(tmp, "sub", "shot.png")
            self.assertEqual(ac.screenshot(path), path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), png)
        run.assert_called_once_with(
            ["adb", "exec-out", "screencap", "-p"],
            capture_output=True, timeout=30)

    def test_screenshot_nonzero_raises(self):
        done = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"", stderr=b"err")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ac.subprocess, "run", return_value=done):
            with self.assertRaises(RuntimeError):
                ac.screenshot(os.path.join(tmp, "shot.png"))


class TestCli(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = ac.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_verify_found_and_missing(self):
        nodes = ac.parse_nodes(make_xml([
            ("音声通話", "", (0, 0, 10, 10)),
        ]))
        with mock.patch.object(ac, "dump_nodes", return_value=nodes):
            rc, out, _ = self._run(["verify", "音声通話"])
            self.assertEqual(rc, 0)
            self.assertIn("ok: 音声通話", out)
            rc, out, _ = self._run(["verify", "無い"])
            self.assertEqual(rc, 1)
            self.assertIn("NG: 無い", out)

    def test_nodes_json_output(self):
        nodes = ac.parse_nodes(make_xml([("開始", "", (0, 0, 10, 10))]))
        with mock.patch.object(ac, "dump_nodes", return_value=nodes):
            rc, out, _ = self._run(["nodes"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data[0]["text"], "開始")

    def test_find_outputs_json_or_fails(self):
        nodes = ac.parse_nodes(make_xml([("開始", "", (0, 0, 10, 10))]))
        with mock.patch.object(ac, "dump_nodes", return_value=nodes):
            rc, out, _ = self._run(["find", "開始"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["text"], "開始")
            rc, out, err = self._run(["find", "無い"])
            self.assertEqual(rc, 1)
            self.assertIn("not found", err)

    def test_tap_cli_with_wait(self):
        with mock.patch.object(ac, "tap_xy") as tap, \
                mock.patch.object(ac.time, "sleep") as sl:
            rc, out, _ = self._run(["tap", "10", "20", "--wait", "2"])
        self.assertEqual(rc, 0)
        tap.assert_called_once_with(10, 20)
        sl.assert_called_once_with(2.0)
        self.assertIn("tapped 10 20", out)

    def test_shot_cli(self):
        with mock.patch.object(ac, "screenshot", return_value="/tmp/a.png"):
            rc, out, _ = self._run(["shot", "/tmp/a.png"])
        self.assertEqual(rc, 0)
        self.assertIn("/tmp/a.png", out)

    def test_error_returns_1(self):
        with mock.patch.object(ac, "dump_nodes",
                               side_effect=RuntimeError("adb down")):
            rc, _, err = self._run(["verify", "x"])
        self.assertEqual(rc, 1)
        self.assertIn("adb down", err)


if __name__ == "__main__":
    unittest.main()
