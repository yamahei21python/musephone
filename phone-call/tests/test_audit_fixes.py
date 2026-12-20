"""2026-12-20監査の要修正対応テスト (ネットワーク・実発信なし)。"""
import argparse
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from helpers import FakeLink, make_bridge
import gemini_live
import pi_bridge
import store_call
from jobs import JobQueue
from test_call import Orchestrator, SilenceMonitor

HERE = os.path.dirname(os.path.abspath(__file__))


class TestApprovalGuards(unittest.TestCase):
    def test_test_call_dial_requires_approved_cli(self):
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "..", "test_call.py"),
             "--dial"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--approved", r.stderr)

    def test_orchestrator_dial_requires_approved(self):
        with self.assertRaises(ValueError):
            Orchestrator(dial=True, approved=False)

    def test_bridge_dial_rejects_without_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.on_ctrl({"cmd": "auth", "token": "secret-token"})
            with mock.patch.object(pi_bridge.subprocess, "run") as run:
                b.on_ctrl({"cmd": "dial", "number": "0300000000"})
                run.assert_not_called()
            self.assertFalse(b.dialed)
            self.assertIn("dial_rejected",
                          [c.get("event") for c in b.link.ctrl])

    def test_bridge_dial_rejects_bad_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.on_ctrl({"cmd": "auth", "token": "secret-token"})
            with mock.patch.object(pi_bridge.subprocess, "run") as run:
                for bad in ("+81300000000", "123", "03-0000-0000", ""):
                    b.on_ctrl({"cmd": "dial", "number": bad,
                               "approved": True})
                run.assert_not_called()
            self.assertFalse(b.dialed)

    def test_bridge_dial_accepts_approved_valid_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.on_ctrl({"cmd": "auth", "token": "secret-token"})
            with mock.patch.object(pi_bridge.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = ""
                run.return_value.stderr = ""
                b.on_ctrl({"cmd": "dial", "number": "0300000000",
                           "approved": True})
                b.on_ctrl({"cmd": "dial", "number": "0300000000",
                           "approved": True})  # 2回目は無視
                self.assertEqual(run.call_count, 1)
            self.assertTrue(b.dialed)


class TestFailClosed(unittest.TestCase):
    def test_no_token_no_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                b = pi_bridge.Bridge(link=FakeLink(), token=None,
                                     raw_dir=tmp)
            self.assertFalse(b.authed)
            b.on_ctrl({"cmd": "auth", "token": ""})
            self.assertFalse(b.authed)
            b.on_ctrl({"cmd": "auth", "token": "anything"})
            self.assertFalse(b.authed)
            # 未認証ctrlは処理されない
            with mock.patch.object(pi_bridge.subprocess, "run") as run:
                b.on_ctrl({"cmd": "dial", "number": "0300000000",
                           "approved": True})
                run.assert_not_called()

    def test_non_ascii_token_uses_bytes_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp, token="秘密トークン")
            b.on_ctrl({"cmd": "auth", "token": "ちがう"})
            self.assertFalse(b.authed)
            self.assertFalse(b.link.ctrl[-1]["ok"])
            b.on_ctrl({"cmd": "auth", "token": "秘密トークン"})
            self.assertTrue(b.authed)
            self.assertTrue(b.link.ctrl[-1]["ok"])
            # 非ASCII入力でもascii token は fail-closed
            b2 = make_bridge(tmp, token="secret-token")
            b2.on_ctrl({"cmd": "auth", "token": "日本語トークン"})
            self.assertFalse(b2.authed)
            self.assertFalse(b2.link.ctrl[-1]["ok"])

    def test_allow_no_auth_arg_removed(self):
        # 旧SSH認証済み経路の例外は削除。allow_no_auth 引数は存在しない
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TypeError):
                make_bridge(tmp, token=None, allow_no_auth=True)

    def test_main_requires_serve(self):
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "..", "pi_bridge.py")],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--serve", r.stderr)


class TestHangupGuarantee(unittest.TestCase):
    def test_ensure_hangup_when_call_remains(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            b.dialed = True
            with mock.patch.object(pi_bridge, "call_state", return_value=2), \
                    mock.patch.object(b, "hangup") as hangup:
                b.ensure_hangup()
                hangup.assert_called_once()

    def test_no_hangup_when_idle_or_not_dialed(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            with mock.patch.object(b, "hangup") as hangup:
                b.ensure_hangup()  # 未発信
                b.dialed = True
                with mock.patch.object(pi_bridge, "call_state",
                                       return_value=0):
                    b.ensure_hangup()  # 通話終了済み
                hangup.assert_not_called()

    def test_link_closed_stops_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_bridge(tmp)
            self.assertFalse(b.stop)
            b.on_link_closed()
            self.assertTrue(b.stop)


class TestRawRecordingNames(unittest.TestCase):
    def test_unique_per_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            b1 = make_bridge(tmp)
            b2 = make_bridge(tmp)
            self.assertNotEqual(b1.user_raw_path, b2.user_raw_path)
            self.assertNotEqual(b1.ai_raw_path, b2.ai_raw_path)
            for b in (b1, b2):
                b.user_raw.close()
                b.ai_raw.close()


class TestSafetyClausesForced(unittest.TestCase):
    def test_custom_prompt_still_has_safety(self):
        p = gemini_live.build_system_prompt(
            {"system_prompt": "自由なプロンプト"})
        for kw in ("AIアシスタントです", "挨拶は最小限",
                   "復唱", "再発信しない", "権限がない"):
            self.assertIn(kw, p)
        self.assertIn("自由なプロンプト", p)

    def test_store_prompt_clauses(self):
        job = {"purpose": "在庫確認", "questions": ["120錠の在庫と値段"]}
        p = store_call.build_store_prompt(job)
        for kw in ("AIアシスタントです", "すぐ用件",
                   "復唱", "即座に終了", "再発信しない", "かけ直しもしない",
                   "120錠の在庫と値段", "店舗名を名乗る"):
            self.assertIn(kw, p)


class TestSilenceMonitor(unittest.TestCase):
    def test_no_answer_hangup(self):
        m = SilenceMonitor()
        m.start(0.0)
        self.assertIsNone(m.update(89.0))
        self.assertEqual(m.update(90.0), "hangup_no_answer")

    def test_nudge_then_hangup(self):
        m = SilenceMonitor()
        m.start(0.0)
        m.note_answered(10.0)
        m.note_ai_turn_done(20.0)
        self.assertIsNone(m.update(64.0))
        self.assertEqual(m.update(65.0), "nudge")
        m.note_ai_turn_done(67.0)  # nudge発話で数え直さない
        self.assertIsNone(m.update(94.0))
        self.assertEqual(m.update(95.0), "hangup_silence")

    def test_user_speech_resets(self):
        m = SilenceMonitor()
        m.start(0.0)
        m.note_answered(10.0)
        self.assertEqual(m.update(55.0), "nudge")
        m.note_user_speech(60.0)
        self.assertIsNone(m.update(100.0))
        self.assertEqual(m.update(105.0), "nudge")


class TestStoreEntry(unittest.TestCase):
    def _queue_with_job(self):
        q = JobQueue(":memory:")
        job_id = q.enqueue("0300000000", "在庫確認",
                           ["120錠の在庫と値段"], approved=False)
        return q, job_id

    def test_unapproved_cannot_dial(self):
        q, job_id = self._queue_with_job()
        called = []
        args = argparse.Namespace(job=job_id, approved=True)
        rc = store_call.cmd_dial(
            q, args, orchestrator_factory=lambda **kw: called.append(kw))
        self.assertEqual(rc, 2)
        self.assertEqual(called, [])  # 発信段階に進んでいない
        self.assertEqual(q.get(job_id)["state"], "queued")

    def test_dial_requires_cli_approved(self):
        q, job_id = self._queue_with_job()
        q.approve(job_id)
        args = argparse.Namespace(job=job_id, approved=False)
        rc = store_call.cmd_dial(q, args,
                                 orchestrator_factory=lambda **kw: None)
        self.assertEqual(rc, 2)
        self.assertEqual(q.get(job_id)["state"], "queued")

    def test_approved_dial_completes_with_mock(self):
        q, job_id = self._queue_with_job()
        q.approve(job_id)

        class FakeOrch:
            def __init__(self, **kw):
                assert kw["dial"] and kw["approved"]
                assert kw["number"] == "0300000000"
                # 台本プロンプトはjob dictから生成される (2026-12-20)
                assert "AIアシスタントです" in \
                    gemini_live.build_system_prompt(kw["job"])

            def run(self):
                return 0

            def transcript_text(self):
                return "[  1.00s] user: はい、あります。"

        args = argparse.Namespace(job=job_id, approved=True)
        rc = store_call.cmd_dial(q, args, orchestrator_factory=FakeOrch)
        self.assertEqual(rc, 0)
        job = q.get(job_id)
        self.assertEqual(job["state"], "done")
        self.assertIn("あります", job["transcript"])
        self.assertEqual(job["attempts"], 1)

    def test_enqueue_rejects_bad_number(self):
        q = JobQueue(":memory:")
        args = argparse.Namespace(number="+81300000000", purpose="x",
                                  question=["y"])
        self.assertEqual(store_call.cmd_enqueue(q, args), 2)


if __name__ == "__main__":
    unittest.main()
