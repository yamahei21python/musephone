"""store_call の失敗遷移・エラー捕捉 (talking以降の例外 / CLI終了コード2)。"""
import argparse
import contextlib
import io
import sqlite3
import unittest
from unittest import mock

import helpers  # noqa: F401
import store_call
from jobs import JobQueue


def _approved_job():
    q = JobQueue(":memory:")
    jid = q.enqueue("0300000000", "在庫確認", ["在庫はありますか"], approved=False)
    q.approve(jid)
    return q, jid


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


class TestTalkingFailureTransitions(unittest.TestCase):
    def _assert_failed(self, rc, job, needle):
        self.assertEqual(rc, 1)
        self.assertEqual(job["state"], "failed")
        self.assertIn(needle, job["error"] or "")

    def test_factory_exception_marks_failed(self):
        q, jid = _approved_job()

        def factory(**kw):
            raise RuntimeError("factory boom")
        rc, out = _dial(q, jid, factory)
        self._assert_failed(rc, q.get(jid), "factory boom")
        self.assertIn("失敗", out)

    def test_run_exception_marks_failed(self):
        q, jid = _approved_job()

        class Orch(_BaseOrch):
            def run(self):
                raise RuntimeError("run boom")
        rc, _ = _dial(q, jid, Orch)
        self._assert_failed(rc, q.get(jid), "run boom")

    def test_transcript_exception_marks_failed(self):
        q, jid = _approved_job()

        class Orch(_BaseOrch):
            def transcript_text(self):
                raise RuntimeError("transcript boom")
        rc, _ = _dial(q, jid, Orch)
        self._assert_failed(rc, q.get(jid), "transcript boom")

    def test_established_check_exception_marks_failed(self):
        q, jid = _approved_job()

        class Orch(_BaseOrch):
            def conversation_established(self):
                raise RuntimeError("established boom")
        rc, _ = _dial(q, jid, Orch)
        self._assert_failed(rc, q.get(jid), "established boom")

    def test_purpose_check_exception_marks_failed(self):
        q, jid = _approved_job()

        class Orch(_BaseOrch):
            def purpose_completed(self):
                raise RuntimeError("purpose boom")
        rc, _ = _dial(q, jid, Orch)
        self._assert_failed(rc, q.get(jid), "purpose boom")

    def test_normal_success_still_done(self):
        q, jid = _approved_job()
        rc, _ = _dial(q, jid, _BaseOrch)
        self.assertEqual(rc, 0)
        self.assertEqual(q.get(jid)["state"], "done")


class TestCliErrorCapture(unittest.TestCase):
    def test_missing_job_in_dial_returns_2(self):
        q, _ = _approved_job()
        args = argparse.Namespace(job=999, approved=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = store_call.cmd_dial(q, args,
                                     orchestrator_factory=_BaseOrch)
        self.assertEqual(rc, 2)
        self.assertIn("存在しません", buf.getvalue())

    def test_invalid_transition_in_dial_returns_2(self):
        q, jid = _approved_job()
        q.transition(jid, "dialing")
        q.transition(jid, "talking")
        q.complete(jid, "t", "s")   # done -> dialing 不可
        rc, out = _dial(q, jid, _BaseOrch)
        self.assertEqual(rc, 2)
        self.assertIn("発信不可", out)

    def test_main_key_error_returns_2(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = store_call.main(["--db", ":memory:", "show", "--job", "99"])
        self.assertEqual(rc, 2)
        self.assertIn("存在しません", buf.getvalue())

    def test_operational_error_in_dial_returns_2(self):
        q, jid = _approved_job()
        err = sqlite3.OperationalError("database is locked")
        original = q.transition

        def boom(job_id, new_state, **fields):
            if new_state == "dialing":
                raise err
            return original(job_id, new_state, **fields)
        with mock.patch.object(q, "transition", side_effect=boom):
            rc, out = _dial(q, jid, _BaseOrch)
        self.assertEqual(rc, 2)
        self.assertIn("DBエラー", out)
        self.assertEqual(q.get(jid)["state"], "queued")

    def test_main_operational_error_returns_2(self):
        buf = io.StringIO()
        with mock.patch.object(
                store_call, "cmd_show",
                side_effect=sqlite3.OperationalError("locked")), \
                contextlib.redirect_stdout(buf):
            rc = store_call.main(["--db", ":memory:", "show", "--job", "1"])
        self.assertEqual(rc, 2)
        self.assertIn("DB操作失敗", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
