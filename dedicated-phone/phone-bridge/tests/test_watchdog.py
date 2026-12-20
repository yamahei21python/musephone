import os
import subprocess
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BRIDGE = os.path.dirname(_HERE)
if _BRIDGE not in sys.path:
    sys.path.insert(0, _BRIDGE)

import watchdog  # noqa: E402


def cp(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["adb"], rc, stdout=stdout, stderr=stderr)


class DeviceStateTest(unittest.TestCase):
    def _call(self, fake):
        with mock.patch.object(watchdog, "target", fake):
            return watchdog.device_state()

    def test_device(self):
        fake = mock.Mock()
        fake.run.return_value = cp(
            stdout=f"List of devices attached\n{watchdog.SERIAL}\tdevice\n")
        self.assertEqual(self._call(fake), "device")
        fake.run.assert_called_once_with(
            "devices", timeout=20, use_serial=False, retry=False)

    def test_offline(self):
        fake = mock.Mock()
        fake.run.return_value = cp(stdout=f"{watchdog.SERIAL}\toffline\n")
        self.assertEqual(self._call(fake), "offline")

    def test_unauthorized(self):
        fake = mock.Mock()
        fake.run.return_value = cp(stdout=f"{watchdog.SERIAL}\tunauthorized\n")
        self.assertEqual(self._call(fake), "unauthorized")

    def test_absent(self):
        fake = mock.Mock()
        fake.run.return_value = cp(
            stdout="List of devices attached\n999.9.9.9:5555\tdevice\n")
        self.assertEqual(self._call(fake), "absent")

    def test_unknown_when_no_state_column(self):
        fake = mock.Mock()
        fake.run.return_value = cp(stdout=f"{watchdog.SERIAL}\n")
        self.assertEqual(self._call(fake), "unknown")

    def test_exception_returns_error_string(self):
        fake = mock.Mock()
        fake.run.side_effect = OSError("adb missing")
        out = self._call(fake)
        self.assertTrue(out.startswith("error:"))
        self.assertIn("adb missing", out)


class ProbeTest(unittest.TestCase):
    def test_ok(self):
        fake = mock.Mock()
        fake.run.return_value = cp(stdout="ok\n")
        with mock.patch.object(watchdog, "target", fake):
            self.assertTrue(watchdog.probe())
        fake.run.assert_called_once_with(
            "shell", "echo", "ok", timeout=25, retry=False)

    def test_not_ok(self):
        fake = mock.Mock()
        fake.run.return_value = cp(stdout="\n")
        with mock.patch.object(watchdog, "target", fake):
            self.assertFalse(watchdog.probe())

    def test_exception_returns_false(self):
        fake = mock.Mock()
        fake.run.side_effect = RuntimeError("boom")
        with mock.patch.object(watchdog, "target", fake):
            self.assertFalse(watchdog.probe())


class ReconnectTest(unittest.TestCase):
    def test_disconnect_then_connect(self):
        fake = mock.Mock()
        fake.connect.return_value = cp(
            stdout="connected to 127.0.0.1:15555\n", stderr="")
        with mock.patch.object(watchdog, "target", fake):
            out = watchdog.reconnect()
        self.assertEqual(out, "connected to 127.0.0.1:15555")
        fake.disconnect.assert_called_once_with(timeout=20)
        fake.connect.assert_called_once_with(timeout=60)

    def test_disconnect_exception_still_connects(self):
        fake = mock.Mock()
        fake.disconnect.side_effect = RuntimeError("disconnect failed")
        fake.connect.return_value = cp(stdout="connected", stderr="\n")
        with mock.patch.object(watchdog, "target", fake):
            out = watchdog.reconnect()
        self.assertEqual(out, "connected")
        fake.connect.assert_called_once_with(timeout=60)

    def test_connect_exception_returns_error_string(self):
        fake = mock.Mock()
        fake.disconnect.return_value = cp()
        fake.connect.side_effect = RuntimeError("connect failed")
        with mock.patch.object(watchdog, "target", fake):
            out = watchdog.reconnect()
        self.assertEqual(out, "connect error: connect failed")


if __name__ == "__main__":
    unittest.main()
