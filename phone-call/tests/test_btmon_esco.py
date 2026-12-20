import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pi_bridge import filter_btmon_lines, parse_tap_target, prune_btmon_files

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


if __name__ == "__main__":
    unittest.main()
