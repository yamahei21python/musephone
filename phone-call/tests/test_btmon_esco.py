import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
from pi_bridge import (BtmonCapture, filter_btmon_lines, parse_tap_target,
                       prune_btmon_files)

UI_XML = (
    '<hierarchy>'
    '<node text="MBA" bounds="[135,700][300,760]" />'
    '<node text="RaspberryPi" bounds="[135,885][364,937]" />'
    '<node text="SOUNDPEATS POP Clip" bounds="[135,1000][500,1060]" />'
    '</hierarchy>'
)


DETAIL_XML = (
    '<hierarchy>'
    '<node text="RaspberryPi" '
    'resource-id="com.android.settings:id/entity_header_title" '
    'bounds="[243,540][477,592]" />'
    '<node text="削除" resource-id="com.android.settings:id/button1" '
    'bounds="[30,637][359,805]" />'
    '<node text="接続" resource-id="com.android.settings:id/button2" '
    'bounds="[361,637][690,805]" />'
    '</hierarchy>'
)


class TestParseTapTarget(unittest.TestCase):
    def test_found(self):
        self.assertEqual(parse_tap_target(UI_XML), (249, 911))

    def test_not_found(self):
        self.assertIsNone(parse_tap_target(UI_XML, "NoSuchDevice"))
        self.assertIsNone(parse_tap_target(""))
        self.assertIsNone(parse_tap_target(None))

    def test_detail_page_taps_connect_button(self):
        # 詳細画面ではタイトル(360,566)ではなく接続ボタン中心
        self.assertEqual(parse_tap_target(DETAIL_XML), (525, 721))

    def test_detail_page_other_device(self):
        xml = DETAIL_XML.replace("RaspberryPi", "SOUNDPEATS POP Clip")
        self.assertIsNone(parse_tap_target(xml))

    def test_detail_page_no_connect_button(self):
        # 接続中詳細画面 (切断ボタン) ではタップしない
        xml = DETAIL_XML.replace('text="接続"', 'text="切断"')
        self.assertIsNone(parse_tap_target(xml))


class TestFilterBtmonLines(unittest.TestCase):
    def test_keywords(self):
        lines = [
            "> HCI Event: Connect Complete (0x03)\n",
            "  SCO packet for unknown connection handle\n",
            "  ACL Data RX: Handle 256 flags 0x02 dlen 27\n",
            "> HCI Command: Setup Synchronous Connection (0x04|0x0028)\n",
            "  Status: Connection Rejected due to Limited Resources\n",
        ]
        out = filter_btmon_lines(lines)
        self.assertEqual(len(out), 4)
        self.assertNotIn("ACL Data", "\n".join(out))

    def test_cap(self):
        lines = ["SCO line\n"] * 10
        self.assertEqual(len(filter_btmon_lines(lines, cap=3)), 3)


class TestPruneBtmonFiles(unittest.TestCase):
    def test_keep_newest(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(5):
                stem = f"session-20261220-20000{i}-btmon"
                for suffix in (".btsnoop", ".txt"):
                    path = os.path.join(d, stem + suffix)
                    with open(path, "w") as f:
                        f.write("x")
                    os.utime(path, (time.time() + i, time.time() + i))
                kpath = os.path.join(
                    d, f"session-20261220-20000{i}-kernel.log")
                with open(kpath, "w") as f:
                    f.write("x")
            deleted = prune_btmon_files(d, keep=2)
            remaining = sorted(os.listdir(d))
            self.assertEqual(len(remaining), 6)  # 2組 x 3ファイル
            self.assertTrue(all("200003" in n or "200004" in n
                                for n in remaining))
            self.assertEqual(len(deleted), 9)

    def test_missing_dir(self):
        self.assertEqual(prune_btmon_files("/nonexistent-dir-xyz"), [])


class _FakeStdout:
    def __init__(self, lines):
        self.lines = lines
        self.closed = False

    def __iter__(self):
        return iter(self.lines)

    def close(self):
        self.closed = True


class TestDecodeFilteredCleanup(unittest.TestCase):
    def _run(self, wait_side_effect):
        with tempfile.TemporaryDirectory() as d:
            cap = BtmonCapture(d, "suffix")
            with open(cap.btsnoop_path, "w") as f:
                f.write("x")
            stdout = _FakeStdout(["SCO packet\n"])
            proc = mock.Mock()
            proc.stdout = stdout
            proc.wait.side_effect = wait_side_effect
            with mock.patch.object(subprocess, "Popen", return_value=proc):
                n = cap._decode_filtered()
            return proc, stdout, n

    def test_terminate_wait_and_close(self):
        proc, stdout, n = self._run([0])
        self.assertEqual(n, 1)
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()
        proc.wait.assert_called_once_with(timeout=10)
        self.assertTrue(stdout.closed)

    def test_wait_timeout_kills_and_closes(self):
        proc, stdout, _ = self._run(
            [subprocess.TimeoutExpired("btmon", 10), 0])
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)
        self.assertTrue(stdout.closed)

    def test_filter_error_still_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            cap = BtmonCapture(d, "suffix")
            with open(cap.btsnoop_path, "w") as f:
                f.write("x")
            stdout = _FakeStdout([])
            proc = mock.Mock()
            proc.stdout = stdout
            with mock.patch.object(subprocess, "Popen", return_value=proc), \
                    mock.patch("bt.filter_btmon_lines",
                               side_effect=RuntimeError("boom")):
                self.assertEqual(cap._decode_filtered(), 0)
            proc.terminate.assert_called_once()
            self.assertTrue(stdout.closed)


class TestBtmonCaptureStop(unittest.TestCase):
    def test_chown_timeout_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            cap = BtmonCapture(d, "suffix")
            with mock.patch.object(
                    subprocess, "run",
                    side_effect=subprocess.TimeoutExpired("sudo", 10)):
                stats = cap.stop()
            self.assertEqual(stats["bytes"], 0)
            self.assertIn("error", stats)
            self.assertIn("txt_lines", stats)

    def test_bridge_cleanup_survives_btmon_error(self):
        import pi_bridge
        with tempfile.TemporaryDirectory() as tmp:
            b = helpers.make_bridge(tmp)
            b.link.sock = mock.Mock()
            b.btmon = mock.Mock()
            b.btmon.stop.side_effect = subprocess.TimeoutExpired("btmon", 10)
            b.enc, b.dec = mock.Mock(), mock.Mock()
            with mock.patch.object(pi_bridge, "go_home") as go_home, \
                    mock.patch.object(pi_bridge.time, "sleep"), \
                    mock.patch.object(b, "ensure_hangup"), \
                    mock.patch.object(b, "_call_end_snapshot_async"):
                b._cleanup()
            go_home.assert_called_once()
            b.btmon.stop.assert_called_once()
            b.enc.close.assert_called_once()
            b.dec.close.assert_called_once()
            b.link.sock.close.assert_called_once()
            self.assertTrue(b.user_raw.closed)
            self.assertTrue(b.ai_raw.closed)
            self.assertTrue(any(e["kind"] == "btmon_stop_error"
                                for e in b.pi_errors))


if __name__ == "__main__":
    unittest.main()
