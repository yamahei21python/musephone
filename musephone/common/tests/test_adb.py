import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from musephone.common import adb


XML_SAMPLE = (
    '<hierarchy rotation="0">'
    '<node text="ホーム" content-desc="" bounds="[0,0][100,50]" '
    'resource-id="com.example:id/home" class="android.widget.Button" />'
    '<node text="" content-desc="設定アイコン" bounds="[10,20][110,120]" '
    'resource-id="com.example:id/settings" />'
    '<node text="壊れ" bounds="" class="android.widget.TextView" />'
    '<node text="座標なし" />'
    '</hierarchy>'
)


class ParseNodesTest(unittest.TestCase):
    def test_extracts_text_desc_bounds_resource_id(self):
        nodes = adb.parse_nodes(XML_SAMPLE)
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0], {
            "text": "ホーム",
            "desc": "",
            "bounds": (0, 0, 100, 50),
            "resource_id": "com.example:id/home",
        })
        self.assertEqual(nodes[1], {
            "text": "",
            "desc": "設定アイコン",
            "bounds": (10, 20, 110, 120),
            "resource_id": "com.example:id/settings",
        })

    def test_empty_or_none_xml(self):
        self.assertEqual(adb.parse_nodes(""), [])
        self.assertEqual(adb.parse_nodes(None), [])

    def test_node_without_resource_id_defaults_empty(self):
        xml = '<node text="x" bounds="[0,0][1,1]" />'
        nodes = adb.parse_nodes(xml)
        self.assertEqual(nodes[0]["resource_id"], "")
        self.assertEqual(nodes[0]["desc"], "")


class NodeCenterTapTest(unittest.TestCase):
    def test_node_center(self):
        self.assertEqual(
            adb.node_center({"bounds": (10, 20, 110, 120)}), (60, 70))

    def test_node_center_missing_bounds_none(self):
        self.assertIsNone(adb.node_center({}))
        self.assertIsNone(adb.node_center({"bounds": None}))
        self.assertIsNone(adb.node_center({"bounds": (1, 2)}))

    def test_tap_node_missing_bounds_raises_value_error(self):
        called = []
        with self.assertRaises(ValueError):
            adb.tap_node({"text": "x"}, adb_fn=lambda *a: called.append(a))
        self.assertEqual(called, [])

    def test_tap_node_uses_center_and_injects_adb(self):
        calls = []

        def fake(*args):
            calls.append(args)
            return "ok"

        node = {"bounds": (0, 0, 100, 50)}
        self.assertEqual(adb.tap_node(node, adb_fn=fake), "ok")
        self.assertEqual(calls, [("shell", "input", "tap", "50", "25")])


class HomeTest(unittest.TestCase):
    def test_home_failure_returns_false_without_raising(self):
        logs = []

        def failing(*args):
            raise RuntimeError("adb failed rc=1")

        slept = []
        self.assertFalse(
            adb.home(adb_fn=failing, sleep=slept.append,
                     log=lambda *a: logs.append(a)))
        self.assertEqual(slept, [])
        self.assertTrue(any(args and args[0] == "go_home error"
                            for args in logs))

    def test_home_subprocess_rc_nonzero_returns_false(self):
        completed = subprocess.CompletedProcess(
            ["adb"], 1, stdout="", stderr="err")
        with mock.patch.object(adb, "adb_exec", return_value=completed) as ex:
            self.assertFalse(
                adb.home(sleep=lambda s: None, wait_s=0.1))
        ex.assert_called_once_with(
            "shell", "input", "keyevent", "3", timeout=10, text=True)

    def test_home_success_returns_true(self):
        calls = []
        self.assertTrue(
            adb.home(adb_fn=lambda *a: calls.append(a),
                     sleep=lambda s: None))
        self.assertEqual(calls, [("shell", "input", "keyevent", "3")])


class ForceStopTest(unittest.TestCase):
    def test_force_stop_subprocess_full_kwargs(self):
        completed = subprocess.CompletedProcess(["adb"], 0, stdout="", stderr="")
        with mock.patch.object(
                adb.subprocess, "run", return_value=completed) as run:
            rc = adb.force_stop("com.example.app", timeout=7)
        self.assertEqual(rc, 0)
        run.assert_called_once_with(
            ["adb", "shell", "am", "force-stop", "com.example.app"],
            capture_output=True, timeout=7)

    def test_force_stop_with_injected_adb(self):
        calls = []

        def fake(*args):
            calls.append(args)
            return 0

        self.assertEqual(adb.force_stop("pkg", adb_fn=fake), 0)
        self.assertEqual(calls, [("shell", "am", "force-stop", "pkg")])


class ResolveAdbTest(unittest.TestCase):
    def test_phone_adb_wins(self):
        env = {"PHONE_ADB": "/custom/adb",
               "MUSEPHONE_PLATFORM_TOOLS": "/pt"}
        self.assertEqual(adb.resolve_adb(env=env), "/custom/adb")

    def test_platform_tools_env(self):
        env = {"MUSEPHONE_PLATFORM_TOOLS": "/opt/platform-tools"}
        self.assertEqual(
            adb.resolve_adb(env=env), "/opt/platform-tools/adb")

    def test_sibling_platform_tools_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bridge = root / "phone-bridge"
            bridge.mkdir()
            pt = root / "platform-tools"
            pt.mkdir()
            exe = pt / "adb"
            exe.write_text("")
            self.assertEqual(
                adb.resolve_adb(base_dir=str(bridge), env={}, home=str(root)),
                str(exe))

    def test_legacy_vm_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            base = root / "app"
            base.mkdir()
            legacy = root / "workspace" / "tools" / "platform-tools"
            legacy.mkdir(parents=True)
            exe = legacy / "adb"
            exe.write_text("")
            self.assertEqual(
                adb.resolve_adb(base_dir=str(base), env={}, home=str(root)),
                str(exe))

    def test_fallback_to_path_adb(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            base = root / "app"
            base.mkdir()
            self.assertEqual(
                adb.resolve_adb(base_dir=str(base), env={}, home=str(root)),
                "adb")


class ParseNodesUnescapeTest(unittest.TestCase):
    def test_attributes_are_html_unescaped(self):
        xml = (
            '<node text="A &amp; B &#x30; &lt;x&gt;" '
            'content-desc="&quot;q&quot; &amp; d" '
            'bounds="[1,2][3,4]" resource-id="id&amp;1" />'
        )
        nodes = adb.parse_nodes(xml)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0], {
            "text": "A & B 0 <x>",
            "desc": '"q" & d',
            "bounds": (1, 2, 3, 4),
            "resource_id": "id&1",
        })


class EscapeInputTextSafetyTest(unittest.TestCase):
    def test_newline_cr_tab_normalized_to_space(self):
        self.assertEqual(adb.escape_input_text("a\nb"), "a%sb")
        self.assertEqual(adb.escape_input_text("a\rb"), "a%sb")
        self.assertEqual(adb.escape_input_text("a\r\nb"), "a%sb")
        self.assertEqual(adb.escape_input_text("a\tb"), "a%sb")
        self.assertEqual(adb.escape_input_text("line1\nline2"),
                         "line1%sline2")

    def test_control_chars_and_shell_chars_do_not_split_commands(self):
        out = adb.escape_input_text("x\nreboot;halt\r\t$(id)")
        for ch in ("\n", "\r", "\t"):
            self.assertNotIn(ch, out)
        self.assertIn("\\;", out)
        self.assertNotIn("$(", out)
        self.assertEqual(out, "x%sreboot\\;halt%s%s\\$\\(id\\)")

    def test_percent_and_literal_percent_s(self):
        self.assertEqual(adb.escape_input_text("%"), "%")
        self.assertEqual(adb.escape_input_text("100%"), "100%")
        self.assertEqual(adb.escape_input_text("50% off"), "50%%soff")
        # リテラル %s は % と s を別呼び出しに分割 (input text の %s 仕様対策)
        self.assertEqual(adb.escape_input_text("%s"), "%;input text s")
        self.assertEqual(adb.escape_input_text("a%s%sb"),
                         "a%;input text s%;input text sb")
        self.assertEqual(adb.escape_input_text("100%%s"),
                         "100%%;input text s")
        self.assertNotIn("\n", adb.escape_input_text("a%\ns\nb"))


if __name__ == "__main__":
    unittest.main()
