"""エコーミュートと通話終了検出のモックテスト（ネットワーク不要）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_call import EchoMute, Orchestrator


class TestEchoMute(unittest.TestCase):
    def test_no_mute_before_ai_speaks(self):
        m = EchoMute()
        self.assertFalse(m.should_mute(10.0))

    def test_mutes_during_playout_and_tail(self):
        m = EchoMute(tail=0.4, prebuffer=0.3)
        # t=10 に50フレーム (1秒分) がバースト到着
        for _ in range(50):
            m.note_ai_audio(10.0)
        # 再生見込み: 10.3〜11.3、テール込みで11.7までミュート
        self.assertTrue(m.should_mute(10.5))
        self.assertTrue(m.should_mute(11.6))
        self.assertFalse(m.should_mute(11.8))

    def test_new_turn_extends_mute(self):
        m = EchoMute(tail=0.4, prebuffer=0.3)
        for _ in range(10):
            m.note_ai_audio(10.0)
        self.assertFalse(m.should_mute(11.0))
        for _ in range(10):
            m.note_ai_audio(11.0)
        self.assertTrue(m.should_mute(11.4))


class TestCallEndDetection(unittest.TestCase):
    def _orch(self):
        o = Orchestrator(dial=False)
        o.events = []
        return o

    def test_idle_after_offhook_ends(self):
        o = self._orch()
        o.on_ctrl({"event": "call_state", "state": 2})
        self.assertIsNotNone(o.offhook_at)
        self.assertFalse(o.call_ended.is_set())
        o.on_ctrl({"event": "call_state", "state": 0})
        self.assertTrue(o.call_ended.is_set())

    def test_idle_before_offhook_does_not_end(self):
        o = self._orch()
        o.on_ctrl({"event": "call_state", "state": 0})
        self.assertFalse(o.call_ended.is_set())

    def test_bridge_end_ends(self):
        o = self._orch()
        o.on_ctrl({"event": "bridge_end", "stats": {}})
        self.assertTrue(o.call_ended.is_set())


if __name__ == "__main__":
    unittest.main()
