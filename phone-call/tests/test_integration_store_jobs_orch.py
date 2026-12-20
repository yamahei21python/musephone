"""store_call.cmd_dial × JobQueue × Orchestrator 契約の統合テスト。

実 adb / 実回線 / 実 Orchestrator インスタンスは使わない。
"""
import argparse
import ast
import contextlib
import inspect
import io
import os
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

import helpers  # noqa: F401
import store_call
import test_call
from conversation_control import ConversationStageTracker
from jobs import JobQueue


def _dial(q, jid, factory):
    args = argparse.Namespace(job=jid, approved=True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = store_call.cmd_dial(q, args, orchestrator_factory=factory)
    return rc, buf.getvalue()


class _BaseOrch:
    failure_reason = None

    def __init__(self, **kw):
        self.kw = kw

    def run(self):
        return 0

    def transcript_text(self):
        return "[  1.00s] user: はい"

    def conversation_established(self):
        return True

    def purpose_completed(self):
        return True


class _StagedOrch:
    """実 ConversationStageTracker を持つ fake orch。"""
    failure_reason = None
    lines = []

    def __init__(self, **kw):
        self.stage_tracker = ConversationStageTracker()
        for who, text in self.lines:
            self.stage_tracker.feed(who, text, 1.0)

    def run(self):
        return 0

    def transcript_text(self):
        return "\n".join(f"[  1.00s] {who}: {text}"
                         for who, text in self.lines)

    def conversation_established(self):
        return True

    def purpose_completed(self):
        return self.stage_tracker.purpose_completed()


class TestApprovalGate(unittest.TestCase):
    def test_unapproved_dial_exit2_then_approve_allows(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "jobs.db")
            with JobQueue(db) as q:
                jid = q.enqueue("0300000000", "在庫確認", ["在庫は?"],
                                approved=False)
                calls = []

                def factory(**kw):
                    calls.append(kw)
                    return _BaseOrch(**kw)

                rc, out = _dial(q, jid, factory)
                self.assertEqual(rc, 2)
                self.assertEqual(calls, [])
                self.assertIn("発信不可", out)
                self.assertEqual(q.get(jid)["state"], "queued")

                q.approve(jid)
                rc, out = _dial(q, jid, factory)
                self.assertEqual(rc, 0)
                self.assertEqual(len(calls), 1)
                self.assertEqual(q.get(jid)["state"], "done")


class TestConcurrentDial(unittest.TestCase):
    def test_two_threads_only_one_dials_other_exit2_done(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "jobs.db")
            with JobQueue(db) as q:
                jid = q.enqueue("0300000000", "在庫確認", ["在庫は?"],
                                approved=False)
                q.approve(jid)

            barrier = threading.Barrier(2)
            lock = threading.Lock()
            dials = []
            results = []

            class _CountingOrch(_BaseOrch):
                def __init__(self, **kw):
                    super().__init__(**kw)
                    with lock:
                        dials.append(kw)

            def worker():
                q = JobQueue(db)
                try:
                    barrier.wait()
                    rc, _out = _dial(q, jid, _CountingOrch)
                    with lock:
                        results.append(rc)
                except Exception as e:  # noqa: BLE001
                    with lock:
                        results.append(("error", repr(e)))
                finally:
                    q.close()

            with mock.patch("builtins.print"):
                threads = [threading.Thread(target=worker) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)

            self.assertEqual(len(dials), 1, results)
            self.assertEqual(sorted(results), [0, 2], results)
            with JobQueue(db) as q_check:
                job = q_check.get(jid)
                self.assertEqual(job["state"], "done")
                self.assertEqual(job["attempts"], 1)


class TestStagedOrchIntegration(unittest.TestCase):
    def _run(self, lines):
        class _Orch(_StagedOrch):
            pass
        _Orch.lines = lines
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "jobs.db")
            with JobQueue(db) as q:
                jid = q.enqueue("0300000000", "在庫確認", ["在庫は?"],
                                approved=False)
                q.approve(jid)
                rc, _out = _dial(q, jid, _Orch)
                return rc, q.get(jid)

    def test_greeting_only_fails_purpose_incomplete(self):
        rc, job = self._run([
            ("user", "もしもし"),
            ("ai", "もしもし、AIアシスタントです。"),
        ])
        self.assertEqual(rc, 1)
        self.assertEqual(job["state"], "failed")
        self.assertIn("purpose_incomplete:stage=greeting", job["error"])

    def test_purpose_completed_sequence_done(self):
        rc, job = self._run([
            ("user", "もしもし"),
            ("ai", "在庫を確認させてください。"),
            ("user", "はい、在庫ありますよ。"),
            ("ai", "120錠ですね。承知いたしました。"),
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(job["state"], "done")


class TestOrchestratorAttributeContract(unittest.TestCase):
    """実インスタンスを生成せずに属性契約を検証する。"""

    REQUIRED_METHODS = (
        "run", "save", "now", "log", "transcript_text",
        "conversation_established", "purpose_completed",
        "build_summary", "write_summary", "_echo_correlation",
    )
    REQUIRED_INIT_ATTRS = (
        "stage_tracker", "failure_reason", "transcripts", "number",
        "save_prefix", "title", "elog", "timing", "gate_released",
        "gate_discarded", "user_pcm", "ai_pcm",
    )

    def test_methods_exist_on_class(self):
        for name in self.REQUIRED_METHODS:
            self.assertTrue(hasattr(test_call.Orchestrator, name), name)

    def test_init_assigns_required_instance_attrs(self):
        src = textwrap.dedent(
            inspect.getsource(test_call.Orchestrator.__init__))
        tree = ast.parse(src)
        assigned = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and \
                    isinstance(node.value, ast.Name) and \
                    node.value.id == "self" and \
                    isinstance(node.ctx, ast.Store):
                assigned.add(node.attr)
        missing = [a for a in self.REQUIRED_INIT_ATTRS if a not in assigned]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
