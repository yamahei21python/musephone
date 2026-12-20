"""Live setup競合 (store-call-1) の回帰テスト。実ネットワークなし。"""
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gemini_live
from gemini_live import RealLiveClient, connect_with_retry

JOB = {"owner": "依頼者", "questions": [], "system_prompt": "テスト"}


class TestSetupGuard(unittest.TestCase):
    def test_send_audio_before_setup_dropped(self):
        c = RealLiveClient(JOB)
        self.assertFalse(c.ready)
        # sock=None でも例外にならず、送らずにFalse
        self.assertFalse(c.send_audio(b"\x00\x00" * 320))

    def test_send_json_before_setup_raises(self):
        c = RealLiveClient(JOB)
        with self.assertRaises(ConnectionError):
            c.send_text("hello")

    def test_close_frame_captured(self):
        c = RealLiveClient(JOB)
        reason = b"First message in the stream must be a setup message"
        payload = struct.pack(">H", 1007) + reason
        c._buf = bytes([0x88, len(payload)]) + payload
        self.assertIsNone(c._recv_frame())
        self.assertEqual(c.close_info["code"], 1007)
        self.assertIn("setup message", c.close_info["reason"])
        self.assertFalse(c.ready)


class FakeClient:
    def __init__(self, fail_times, counter):
        self.fail_times = fail_times
        self.counter = counter
        self.closed = False

    def connect(self):
        self.counter[0] += 1
        if self.counter[0] <= self.fail_times:
            raise ConnectionError("setup not completed: null close=1007")
        return {"setupComplete": {}}

    def close(self):
        self.closed = True


class TestConnectRetry(unittest.TestCase):
    def test_retry_then_success(self):
        counter = [0]
        client = connect_with_retry(
            JOB, attempts=3, backoff=(0, 0), sleep=lambda s: None,
            client_factory=lambda: FakeClient(2, counter))
        self.assertEqual(counter[0], 3)
        self.assertIsNotNone(client)

    def test_retry_exhausted(self):
        counter = [0]
        with self.assertRaises(ConnectionError):
            connect_with_retry(
                JOB, attempts=3, backoff=(0, 0), sleep=lambda s: None,
                client_factory=lambda: FakeClient(99, counter))
        self.assertEqual(counter[0], 3)


class TestLiveLostHangup(unittest.TestCase):
    def test_live_lost_after_dial_hangs_up(self):
        from test_call import Orchestrator
        o = Orchestrator(dial=False, save_prefix="test-call")
        sent = []
        o.send_ctrl = lambda obj: sent.append(obj)
        o.dial_requested = True
        o._live_lost("closed: test")
        self.assertEqual(sent, [{"cmd": "hangup"}])
        self.assertTrue(o.call_ended.is_set())
        # 二重呼び出しで再送しない
        o._live_lost("again")
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
