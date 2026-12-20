import json
import os
import tempfile
import unittest

import helpers  # noqa: F401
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


if __name__ == "__main__":
    unittest.main()
