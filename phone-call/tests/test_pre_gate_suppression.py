"""応答前AI発話の抑制テスト (job=10対策)。実ネットワークなし。

job=10 (応答なし発信): 呼出中にLive切断→再接続時の継続指示でAIが
呼出音に対して用件を発話した。音声自体はゲートで破棄され相手には
届かなかったが、会話段階がpurposeへ誤って進み、モデル側も「用件を
言った」前提になった。対策:
  1. 応答前 (ゲート解放前) の再接続では継続指示を送らない。
  2. 応答前に始まったAIターンは、途中でゲートが開いてもターン終了
     まで破棄し、会話記録・段階判定に入れない。
"""
import base64
import os
import struct
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import test_call

JOB = {"store": "サンプル薬局中央店",
       "purpose": "サンプル錠剤120錠の在庫と値段確認",
       "questions": ["在庫と値段を教えてください"]}


def ai_msg(text=None, pcm_samples=4800, done=False):
    sc = {}
    if pcm_samples:
        pcm24 = struct.pack(f"<{pcm_samples}h", *([1000] * pcm_samples))
        sc["modelTurn"] = {"parts": [{"inlineData": {
            "data": base64.b64encode(pcm24).decode()}}]}
    if text:
        sc["outputTranscription"] = {"text": text}
    if done:
        sc["turnComplete"] = True
    return {"serverContent": sc}


class FakeLive:
    def __init__(self, msgs=()):
        self.msgs = list(msgs)
        self.sent_audio = []
        self.sent_turns = []
        self.resumption_handle = None
        self.close_info = None

    def connect(self, timeout=20):
        return {"setupComplete": {}}

    def send_audio(self, pcm):
        self.sent_audio.append(pcm)
        return True

    def send_client_turn(self, text):
        self.sent_turns.append(text)

    def recv_json(self, timeout=None):
        if self.msgs:
            return self.msgs.pop(0)
        time.sleep(0.02)
        raise TimeoutError

    def close(self):
        pass


def make_orch(prefix):
    orch = test_call.Orchestrator(dial=False, save_prefix=prefix)
    orch.live_job = JOB
    orch.dial_requested = True
    sent = []
    orch.send_batch = lambda batch: sent.append(list(batch))
    return orch, sent


def run_recv(orch, msgs):
    orch.live = FakeLive(msgs)
    t = threading.Thread(target=orch.live_recv_loop, daemon=True)
    t.start()
    deadline = time.time() + 5
    while orch.live.msgs and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.15)  # 最終メッセージ処理待ち
    orch.call_ended.set()
    t.join(timeout=3)


class TestPreGateTurnSuppression(unittest.TestCase):
    def test_pre_gate_turn_discarded_even_if_gate_opens_mid_turn(self):
        orch, sent = make_orch("test-pregate")
        try:
            # 応答前にAIターン開始し、途中で相手応答 (ゲート解放) が
            # あっても、そのターンの残りは届かない
            orch.live = FakeLive([
                ai_msg("すみません、サンプル錠剤120錠の在庫")])
            t = threading.Thread(target=orch.live_recv_loop, daemon=True)
            t.start()
            deadline = time.time() + 5
            while orch.live.msgs and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.15)
            orch.release_gate("speech_energy")
            orch.live.msgs.append(
                ai_msg("と値段を教えていただけますか?", done=True))
            deadline = time.time() + 5
            while orch.live.msgs and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.15)
            orch.call_ended.set()
            t.join(timeout=3)
            self.assertEqual(orch.ai_frames, 0)
            self.assertEqual(sent, [])
            self.assertEqual(orch.transcripts, [])
            self.assertNotEqual(orch.stage_tracker.stage, "purpose")
            self.assertEqual(orch.pre_gate_ai_discarded_turns, 1)
            self.assertGreater(orch.gate_discarded, 0)
            self.assertFalse(orch._pre_gate_ai_suppressed)

            # ゲート解放後の通常ターンは届く
            orch.call_ended.clear()
            run_recv(orch, [
                ai_msg("すみません、サンプル錠剤120錠の"
                       "在庫とお値段を教えていただけますか?"),
                ai_msg(None, pcm_samples=4800, done=True),
            ])
            self.assertGreater(orch.ai_frames, 0)
            self.assertTrue(any(who == "ai"
                                for _t, who, _x in orch.transcripts))
        finally:
            orch.call_ended.set()
            orch.elog.close()

    def test_play_ai_pcm_guard_before_gate(self):
        orch, sent = make_orch("test-pregate-guard")
        try:
            self.assertTrue(orch._play_ai_pcm(b"\x00\x00" * 3200))
            self.assertEqual(orch.ai_frames, 0)
            self.assertEqual(sent, [])
            self.assertEqual(orch.gate_discarded, 6400)
        finally:
            orch.elog.close()


class TestReconnectBeforeGate(unittest.TestCase):
    def test_no_context_turn_before_gate(self):
        orch, _sent = make_orch("test-pregate-reconnect")
        created = []

        def factory(job, resumption_handle=None):
            c = FakeLive()
            c.resumption_handle = resumption_handle
            created.append(c)
            return c

        old = FakeLive()
        old.resumption_handle = "handle-1234"
        orch.live = old
        try:
            with mock.patch.object(test_call, "RealLiveClient", factory):
                orch._on_live_disconnect(
                    "recv_error: connection closed by server", None)
                deadline = time.time() + 5
                while time.time() < deadline:
                    if orch.live is not None and \
                            not orch.live_reconnecting:
                        break
                    time.sleep(0.02)
            self.assertIsNotNone(orch.live)
            self.assertEqual(created[0].sent_turns, [])
            self.assertEqual(orch.live_reconnects, 1)
        finally:
            orch.call_ended.set()
            orch.elog.close()


if __name__ == "__main__":
    unittest.main()
