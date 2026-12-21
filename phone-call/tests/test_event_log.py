import json
import os
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import event_log
from event_log import EventLog, sanitize


class TestEventLog(unittest.TestCase):
    def test_sanitize_secrets_and_phone(self):
        out = sanitize({"token": "abc", "auth_token": "x",
                        "number": "09012345678",
                        "msg": "call 09012345678 now", "n": 3})
        self.assertNotIn("token", out)
        self.assertNotIn("auth_token", out)
        self.assertEqual(out["number"], "***5678")
        self.assertNotIn("09012345678", out["msg"])
        self.assertEqual(out["n"], 3)

    def test_sanitize_separated_and_international_phone(self):
        for raw in ("090-1234-5678", "090 1234 5678",
                    "(090) 1234-5678", "+81 90-1234-5678",
                    "+819012345678", "03-1234-5678"):
            out = sanitize({"msg": f"tel {raw} end"})
            self.assertEqual(out["msg"], "tel ***5678 end", raw)

    def test_sanitize_secret_keys_normalized(self):
        data = {
            "X-Auth-Token": "a", "Cookie": "c", "Set-Cookie": "s",
            "passwd": "p", "Authorization": "Bearer x",
            "session_id": "sid", "sessionId": "sid2",
            "apiKey": "k", "PASSWORD": "pw", "note": "ok",
        }
        out = sanitize(data)
        self.assertEqual(out, {"note": "ok"})

    def test_sanitize_nested_and_list(self):
        data = {"outer": [
            {"password": "x", "msg": "call 090-1234-5678"},
            {"nested": {"cookie": "c", "keep": "v"}},
        ]}
        out = sanitize(data)
        self.assertEqual(out, {"outer": [
            {"msg": "call ***5678"},
            {"nested": {"keep": "v"}},
        ]})

    def test_jsonl_and_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ev.jsonl")
            el = EventLog(p, side="vm", session="s1", max_bytes=400)
            for i in range(20):
                el.emit("audio_stats", {"user_frames": i})
            el.close()
            self.assertTrue(os.path.exists(p + ".1"))
            lines = open(p).read().strip().splitlines()
            rec = json.loads(lines[-1])
            self.assertEqual(rec["side"], "vm")
            self.assertEqual(rec["session"], "s1")
            self.assertIn("ts", rec)
            self.assertIn("t_rel", rec)

    def test_sanitize_allows_session_author_keycode(self):
        # 部分一致で session/author/keycode を落とさない (R7-4-01)
        data = {
            "session": "20261221-000000",
            "author": "alice",
            "keycode": "KEYCODE_ENDCALL",
            "session_id": "sid",
            "sessionId": "sid2",
        }
        out = sanitize(data)
        self.assertEqual(out["session"], "20261221-000000")
        self.assertEqual(out["author"], "alice")
        self.assertEqual(out["keycode"], "KEYCODE_ENDCALL")
        self.assertNotIn("session_id", out)
        self.assertNotIn("sessionId", out)

    def test_sanitize_secret_suffix_rules(self):
        # H5: 完全一致→接尾辞。session/author/keycode は保持、*key は除去
        data = {
            "session": "20261221-000000",
            "author": "alice",
            "keycode": "KEYCODE_ENDCALL",
            "session_id": "sid",
            "sessionId": "sid2",
            "api_key": "k1",
            "access_key": "k2",
        }
        out = sanitize(data)
        self.assertEqual(set(out), {"session", "author", "keycode"})
        self.assertEqual(out["session"], "20261221-000000")
        self.assertEqual(out["author"], "alice")
        self.assertEqual(out["keycode"], "KEYCODE_ENDCALL")

    def test_sanitize_masks_mac_and_bluez_node_name(self):
        out = sanitize({
            "bluez": "bluez_output.3C_38_F4_16_85_69.1",
            "mac": "AA:BB:CC:DD:EE:FF",
        })
        self.assertNotIn("3C_38_F4_16_85_69", out["bluez"])
        self.assertNotIn("AA:BB:CC:DD:EE:FF", out["mac"])
        self.assertIn("**:**:**:**:**:", out["bluez"])
        self.assertTrue(out["bluez"].endswith("69.1"))
        self.assertTrue(out["mac"].endswith("FF"))

    def test_emit_continues_after_rotation_failure(self):
        # 回転失敗 (os.replace例外) 後も emit が落ちず継続する (R7-4-06)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ev.jsonl")
            el = EventLog(p, side="vm", session="s1", max_bytes=10)
            try:
                el.emit("a", {"n": 1})
                with mock.patch.object(event_log.os, "replace",
                                       side_effect=OSError("replace ng")):
                    el.emit("b", {"n": 2})
                # 失敗中もファイルへ書ける (再オープン保証)
                with open(p) as f:
                    lines = f.read().strip().splitlines()
                self.assertEqual(len(lines), 2)
                el.emit("c", {"n": 3})  # 失敗解消後は通常回転
                self.assertTrue(os.path.exists(p + ".1"))
                with open(p) as f:
                    tail = f.read().strip().splitlines()
                self.assertEqual(len(tail), 1)
                self.assertEqual(json.loads(tail[0])["event"], "c")
            finally:
                el.close()

    def test_emit_reopens_after_close(self):
        # H3: close() は終端。close後の emit は no-op で再オープンしない
        # (旧仕様の「emitで再オープン」から期待値を反転)。
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ev.jsonl")
            el = EventLog(p, side="vm", session="s1")
            el.emit("a", {})
            el.close()
            self.assertTrue(el._f.closed)
            el.emit("b", {})  # 例外なし・書き込まれない
            self.assertTrue(el._f.closed)  # 再オープンしない
            el.close()  # 冪等
            with open(p) as f:
                events = [json.loads(x)["event"] for x in f]
            self.assertEqual(events, ["a"])


if __name__ == "__main__":
    unittest.main()
