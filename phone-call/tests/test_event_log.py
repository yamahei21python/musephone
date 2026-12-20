import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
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
