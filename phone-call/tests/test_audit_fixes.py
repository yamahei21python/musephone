"""2026-12-20監査の要修正対応テスト (ネットワーク・実発信なし)。"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from helpers import FakeLink, make_bridge
import bt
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


class TestDialFailure(unittest.TestCase):
    def _dial(self, side_effect):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = make_bridge(tmp.name)
        self.addCleanup(b.user_raw.close)
        self.addCleanup(b.ai_raw.close)
        self.addCleanup(b.elog.close)
        b.on_ctrl({"cmd": "auth", "token": "secret-token"})
        with mock.patch.object(pi_bridge.subprocess, "run",
                               side_effect=side_effect):
            b.on_ctrl({"cmd": "dial", "number": "0300000000",
                       "approved": True})
        return b

    def test_dial_timeout_sends_failure_ctrl(self):
        b = self._dial(subprocess.TimeoutExpired("adb", 30))
        self.assertFalse(b.dialed)
        self.assertIsNone(b.watchdog.dial_at)
        self.assertIn({"event": "dial_rejected", "reason": "adb_timeout"},
                      b.link.ctrl)
        self.assertNotIn("dial_received", b.timing.marks)
        events = [e["event"] for e in _read_events(b)]
        self.assertIn("dial_failed", events)

    def test_dial_oserror_sends_failure_ctrl(self):
        b = self._dial(OSError("no adb"))
        self.assertFalse(b.dialed)
        self.assertIsNone(b.watchdog.dial_at)
        self.assertIn({"event": "dial_rejected", "reason": "adb_error"},
                      b.link.ctrl)
        self.assertNotIn("dial_received", b.timing.marks)
        events = [e["event"] for e in _read_events(b)]
        self.assertIn("dial_failed", events)


class TestLoadTokenPermissions(unittest.TestCase):
    def _write(self, mode):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "token")
        with open(path, "w") as f:
            f.write("secret-token")
        os.chmod(path, mode)
        return path

    def test_open_permissions_fails_closed(self):
        path = self._write(0o644)
        with mock.patch.object(pi_bridge, "TOKEN_FILE", path), \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(pi_bridge, "log") as log:
            os.environ.pop("MUSEPHONE_TOKEN", None)
            self.assertIsNone(pi_bridge.load_token())
            log.assert_called()

    def test_0600_token_loaded(self):
        path = self._write(0o600)
        with mock.patch.object(pi_bridge, "TOKEN_FILE", path), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSEPHONE_TOKEN", None)
            self.assertEqual(pi_bridge.load_token(), "secret-token")

    def test_env_token_bypasses_file(self):
        with mock.patch.object(pi_bridge, "TOKEN_FILE", "/nonexistent"), \
                mock.patch.dict(os.environ, {"MUSEPHONE_TOKEN": "envtok"}):
            self.assertEqual(pi_bridge.load_token(), "envtok")


class TestBluezMacMasking(unittest.TestCase):
    RAW = "3C_38_F4_16_85_69"
    SINK = "bluez_output.3C_38_F4_16_85_69.1"
    SOURCE = "bluez_input.3C_38_F4_16_85_69.0"

    def test_mask_node_name(self):
        self.assertEqual(bt.mask_node_name(self.SINK),
                         "bluez_output.XX_XX_XX_XX_85_69.1")
        self.assertEqual(bt.mask_node_name(self.SOURCE),
                         "bluez_input.XX_XX_XX_XX_85_69.0")
        self.assertEqual(bt.mask_node_name("bluez_input.X.0"),
                         "bluez_input.X.0")
        self.assertIsNone(bt.mask_node_name(None))

    def test_bridge_ctrl_elog_mask_mac(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = make_bridge(tmp.name)
        self.addCleanup(b.user_raw.close)
        self.addCleanup(b.ai_raw.close)
        self.addCleanup(b.elog.close)
        seen = [(self.SINK, "Audio/Sink", "audio-gateway"),
                (self.SOURCE, "Audio/Source", "audio-gateway")]
        b.nodes = pi_bridge.BluezNodes(self.SINK, self.SOURCE, seen, None)
        b.dialed = True
        b._reject_residual_nodes(record=True)
        b._sync_one("play", self.SINK, None, lambda node: None)
        b._sync_one("rec", self.SOURCE, None, lambda node: None)
        ctrl_dump = json.dumps(b.link.ctrl, ensure_ascii=False)
        self.assertNotIn(self.RAW, ctrl_dump)
        self.assertIn("XX_XX_XX_XX_85_69", ctrl_dump)
        with open(b.elog.path, encoding="utf-8") as f:
            elog_dump = f.read()
        self.assertNotIn(self.RAW, elog_dump)
        self.assertIn("XX_XX_XX_XX_85_69", elog_dump)


class TestCleanup(unittest.TestCase):
    def test_cleanup_sets_stop_joins_then_closes_and_elog(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = make_bridge(tmp.name)
        order = []

        class FakeThread:
            def __init__(self, name):
                self.name = name
                self.timeouts = []

            def join(self, timeout=None):
                self.timeouts.append(timeout)
                order.append(("join", self.name))
        b._recv_thread = FakeThread("recv")
        b._play_thread = FakeThread("play")
        b._rec_thread = FakeThread("rec")
        b.enc = mock.Mock()
        b.enc.close.side_effect = lambda: order.append(("close", "enc"))
        b.dec = mock.Mock()
        b.dec.close.side_effect = lambda: order.append(("close", "dec"))
        b.link.sock = mock.Mock()
        with mock.patch.object(pi_bridge, "go_home"), \
                mock.patch.object(pi_bridge.time, "sleep"), \
                mock.patch.object(b, "ensure_hangup"), \
                mock.patch.object(b, "_call_end_snapshot_async"):
            b._cleanup()
        self.assertTrue(b.stop)
        for t in (b._recv_thread, b._play_thread, b._rec_thread):
            self.assertEqual(len(t.timeouts), 1)
            self.assertLessEqual(t.timeouts[0], 2.0)
        join_idx = [i for i, x in enumerate(order) if x[0] == "join"]
        close_idx = [i for i, x in enumerate(order) if x == ("close", "enc")]
        self.assertTrue(join_idx and close_idx)
        self.assertLess(max(join_idx), close_idx[0])
        self.assertTrue(b.elog._f.closed)
        self.assertIsNone(pi_bridge.ELOG)


def _read_events(b):
    out = []
    with open(b.elog.path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


if __name__ == "__main__":
    unittest.main()
