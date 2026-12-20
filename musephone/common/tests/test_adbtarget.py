import subprocess
import threading
import time
import unittest
from unittest import mock

from musephone.common import adb


def cp(args=("adb",), rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(args), rc, stdout=stdout, stderr=stderr)


class AdbTargetRunTest(unittest.TestCase):
    def test_serial_prefix_order(self):
        t = adb.AdbTarget("adbpath", "127.0.0.1:15555")
        with mock.patch.object(adb.subprocess, "run", return_value=cp(stdout="ok\n")) as m:
            r = t.run("shell", "echo", "ok")
        self.assertEqual(
            m.call_args.args[0],
            ["adbpath", "-s", "127.0.0.1:15555", "shell", "echo", "ok"])
        self.assertTrue(m.call_args.kwargs["capture_output"])
        self.assertTrue(m.call_args.kwargs["text"])
        self.assertEqual(m.call_args.kwargs["timeout"], 30)
        self.assertEqual(r.stdout, "ok\n")

    def test_serial_none_omits_s_flag(self):
        t = adb.AdbTarget("adbpath", None)
        with mock.patch.object(adb.subprocess, "run", return_value=cp()) as m:
            t.run("devices")
        self.assertEqual(m.call_args.args[0], ["adbpath", "devices"])

    def test_use_serial_false_omits_s_flag(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run", return_value=cp()) as m:
            t.run("devices", use_serial=False)
        self.assertEqual(m.call_args.args[0], ["adbpath", "devices"])

    def test_run_returns_rc_and_stderr_and_bytes(self):
        t = adb.AdbTarget("adbpath", "SER")
        want = cp(rc=2, stdout=b"\x89PNG", stderr=b"boom")
        with mock.patch.object(adb.subprocess, "run", return_value=want) as m:
            r = t.run("exec-out", "screencap", "-p", timeout=180, text=False)
        self.assertIs(r, want)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stderr, b"boom")
        self.assertNotIn("text", m.call_args.kwargs)
        self.assertEqual(m.call_args.kwargs["timeout"], 180)

    def test_call_returns_stdout(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run", return_value=cp(stdout="device\n")):
            self.assertEqual(t("get-state"), "device\n")

    def test_call_nonzero_raises_runtime_error(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run",
                               return_value=cp(rc=1, stderr="no device\n")):
            with self.assertRaises(RuntimeError) as cm:
                t("get-state")
        self.assertIn("rc=1", str(cm.exception))
        self.assertIn("no device", str(cm.exception))

    def test_call_nonzero_without_detail(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run", return_value=cp(rc=3)):
            with self.assertRaises(RuntimeError) as cm:
                t("get-state")
        self.assertEqual(str(cm.exception), "adb failed rc=3")

    def test_dump_xml_accepts_target_as_adb_fn(self):
        t = adb.AdbTarget("adbpath", "SER")
        xml = '<hierarchy><node text="a" bounds="[0,0][1,1]" /></hierarchy>'
        with mock.patch.object(adb.subprocess, "run",
                               side_effect=[cp(stdout=""), cp(stdout=xml)]):
            self.assertEqual(adb.dump_xml(adb_fn=t), xml)
        nodes = []
        with mock.patch.object(adb.subprocess, "run",
                               side_effect=[cp(stdout=""), cp(stdout=xml)]):
            nodes = adb.dump_nodes(adb_fn=t)
        self.assertEqual(nodes[0]["text"], "a")


class AdbTargetConnectTest(unittest.TestCase):
    def test_connect_uses_connect_timeout_and_no_s(self):
        t = adb.AdbTarget("adbpath", "SER", connect_timeout=7)
        with mock.patch.object(adb.subprocess, "run",
                               return_value=cp(stdout="connected")) as m:
            t.connect()
        self.assertEqual(m.call_args.args[0], ["adbpath", "connect", "SER"])
        self.assertEqual(m.call_args.kwargs["timeout"], 7)

    def test_connect_explicit_timeout(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run", return_value=cp()) as m:
            t.connect(timeout=5)
        self.assertEqual(m.call_args.kwargs["timeout"], 5)

    def test_disconnect(self):
        t = adb.AdbTarget("adbpath", "SER")
        with mock.patch.object(adb.subprocess, "run", return_value=cp()) as m:
            t.disconnect()
        self.assertEqual(m.call_args.args[0], ["adbpath", "disconnect", "SER"])
        self.assertEqual(m.call_args.kwargs["timeout"], 20)


class AdbTargetAutoReconnectTest(unittest.TestCase):
    def test_device_down_reconnects_and_retries_once(self):
        t = adb.AdbTarget("adbpath", "SER")
        reconnects = []
        events = []
        t.reconnect = lambda: reconnects.append(1)
        t.on_event = lambda name, **kw: events.append((name, kw))
        down = cp(rc=1, stderr="adb: device 'SER' not found\n")
        ok = cp(stdout="ok\n")
        with mock.patch.object(adb.subprocess, "run", side_effect=[down, ok]) as m, \
                mock.patch.object(adb.time, "sleep") as slp:
            r = t.run("shell", "echo", "ok")
        self.assertIs(r, ok)
        self.assertEqual(m.call_count, 2)
        self.assertEqual(reconnects, [1])
        self.assertEqual(events, [("auto_reconnect", {"during": "shell"})])
        slp.assert_called_once_with(2)

    def test_retry_only_once_even_if_still_down(self):
        t = adb.AdbTarget("adbpath", "SER")
        t.reconnect = lambda: None
        down = cp(rc=1, stderr="error: device offline\n")
        with mock.patch.object(adb.subprocess, "run", side_effect=[down, down]) as m, \
                mock.patch.object(adb.time, "sleep"):
            r = t.run("shell", "echo", "ok")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(m.call_count, 2)

    def test_retry_false_disables_reconnect(self):
        t = adb.AdbTarget("adbpath", "SER")
        reconnects = []
        events = []
        t.reconnect = lambda: reconnects.append(1)
        t.on_event = lambda name, **kw: events.append((name, kw))
        down = cp(rc=1, stderr="no devices/emulators found\n")
        with mock.patch.object(adb.subprocess, "run", return_value=down) as m:
            r = t.run("devices", retry=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(m.call_count, 1)
        self.assertEqual(reconnects, [])
        self.assertEqual(events, [])

    def test_non_device_down_stderr_does_not_reconnect(self):
        t = adb.AdbTarget("adbpath", "SER")
        reconnects = []
        t.reconnect = lambda: reconnects.append(1)
        err = cp(rc=1, stderr="error: something else failed\n")
        with mock.patch.object(adb.subprocess, "run", return_value=err) as m:
            r = t.run("shell", "cat", "/sdcard/x.xml")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(m.call_count, 1)
        self.assertEqual(reconnects, [])

    def test_stdout_offline_word_does_not_reconnect(self):
        t = adb.AdbTarget("adbpath", "SER")
        reconnects = []
        t.reconnect = lambda: reconnects.append(1)
        bad = cp(rc=1, stdout="offline mode\n", stderr="")
        with mock.patch.object(adb.subprocess, "run", return_value=bad):
            t.run("shell", "cat", "/sdcard/ui.xml")
        self.assertEqual(reconnects, [])

    def test_bytes_stderr_device_down_reconnects(self):
        t = adb.AdbTarget("adbpath", "SER")
        reconnects = []
        t.reconnect = lambda: reconnects.append(1)
        down = cp(rc=1, stdout=b"", stderr=b"error: device offline\n")
        ok = cp(rc=0, stdout=b"\x89PNG", stderr=b"")
        with mock.patch.object(adb.subprocess, "run", side_effect=[down, ok]) as m, \
                mock.patch.object(adb.time, "sleep"):
            r = t.run("exec-out", "screencap", "-p", text=False)
        self.assertEqual(r.stdout, b"\x89PNG")
        self.assertEqual(m.call_count, 2)
        self.assertEqual(reconnects, [1])

    def test_default_reconnect_calls_connect(self):
        t = adb.AdbTarget("adbpath", "SER")
        down = cp(rc=1, stderr="error: device offline\n")
        ok = cp(stdout="ok\n")
        connect_cp = cp(stdout="connected to SER")
        with mock.patch.object(adb.subprocess, "run",
                               side_effect=[down, connect_cp, ok]) as m, \
                mock.patch.object(adb.time, "sleep"):
            r = t.run("get-state")
        self.assertIs(r, ok)
        cmds = [c.args[0] for c in m.call_args_list]
        self.assertEqual(cmds, [
            ["adbpath", "-s", "SER", "get-state"],
            ["adbpath", "connect", "SER"],
            ["adbpath", "-s", "SER", "get-state"],
        ])


class AdbTargetSingleFlightReconnectTest(unittest.TestCase):
    """R7-1-06: 2スレッド同時 DEVICE_DOWN でも reconnect は1回。"""

    def test_concurrent_device_down_reconnects_once(self):
        t = adb.AdbTarget("adbpath", "SER", retry_delay=0)
        reconnects = []
        lock = threading.Lock()

        def reconnect():
            time.sleep(0.1)
            with lock:
                reconnects.append(1)

        t.reconnect = reconnect
        calls = []
        barrier = threading.Barrier(2)

        def fake_run(cmd, **kw):
            with lock:
                calls.append(cmd)
                n = len(calls)
            if n <= 2:
                return cp(rc=1, stderr="error: device offline\n")
            return cp(stdout="ok\n")

        results = []
        errors = []

        def worker():
            try:
                barrier.wait(2)
                results.append(t.run("shell", "echo", "ok"))
            except Exception as e:  # pragma: no cover
                errors.append(e)

        with mock.patch.object(adb.subprocess, "run", side_effect=fake_run):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(reconnects), 1)
        self.assertEqual([r.returncode for r in results], [0, 0])
        self.assertEqual(len(calls), 4)


class AdbTargetRetryDelayTest(unittest.TestCase):
    def _run_down(self, target):
        down = cp(rc=1, stderr="error: device offline\n")
        ok = cp(stdout="ok\n")
        with mock.patch.object(adb.subprocess, "run", side_effect=[down, ok]), \
                mock.patch.object(adb.time, "sleep") as slp:
            target.run("shell", "echo", "ok")
        return slp

    def test_retry_delay_05_sleeps_05(self):
        t = adb.AdbTarget("adbpath", "SER", retry_delay=0.5)
        t.reconnect = lambda: None
        slp = self._run_down(t)
        slp.assert_called_once_with(0.5)

    def test_retry_delay_zero_skips_sleep(self):
        t = adb.AdbTarget("adbpath", "SER", retry_delay=0)
        t.reconnect = lambda: None
        slp = self._run_down(t)
        slp.assert_not_called()

    def test_no_serial_connect_disconnect_return_none_without_subprocess(self):
        t = adb.AdbTarget("adb", None)
        with mock.patch.object(adb.subprocess, "run") as m:
            self.assertIsNone(t.connect())
            self.assertIsNone(t.disconnect())
        m.assert_not_called()

    def test_positional_five_args_compatible(self):
        def rec():
            return None

        def ev(name, **kw):
            return None

        t = adb.AdbTarget("adbpath", "SER", rec, ev, 7)
        self.assertEqual(t.adb_path, "adbpath")
        self.assertEqual(t.serial, "SER")
        self.assertIs(t.reconnect, rec)
        self.assertIs(t.on_event, ev)
        self.assertEqual(t.connect_timeout, 7)
        self.assertEqual(t.retry_delay, 2.0)


class EscapeAndRegexTest(unittest.TestCase):
    def test_escape_input_text(self):
        self.assertEqual(adb.escape_input_text("hello world"),
                         "hello%sworld")
        self.assertEqual(adb.escape_input_text("a&b$(c);"),
                         "a\\&b\\$\\(c\\)\\;")

    def test_shell_special_nonempty(self):
        self.assertIn(";", adb.SHELL_SPECIAL)
        self.assertIn("\\", adb.SHELL_SPECIAL)
        self.assertNotIn("a", adb.SHELL_SPECIAL)

    def test_device_down_regex(self):
        for s in (
            "adb: device '127.0.0.1:15555' not found",
            "error: device offline",
            "adb: device offline",
            "no devices/emulators found",
            "x\nadb: error: device offline\n",
        ):
            self.assertTrue(adb.DEVICE_DOWN.search(s), s)
        for s in (
            "",
            "offline mode in UI dump",
            "error: closed",
        ):
            self.assertFalse(adb.DEVICE_DOWN.search(s), s)


if __name__ == "__main__":
    unittest.main()
