"""jobs.JobQueue の並行遷移・close/context manager テスト。"""
import os
import sqlite3
import tempfile
import threading
import unittest

import helpers  # noqa: F401
from jobs import InvalidTransition, JobQueue


class TestTransitionConcurrency(unittest.TestCase):
    def test_parallel_transition_only_one_succeeds(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "jobs.db")
            with JobQueue(path) as q0:
                jid = q0.enqueue("0300000000", "在庫確認", ["在庫"],
                                 approved=True)
            barrier = threading.Barrier(2)
            results = []
            lock = threading.Lock()

            def worker():
                q = JobQueue(path)
                try:
                    barrier.wait()
                    try:
                        job = q.transition(jid, "dialing")
                        with lock:
                            results.append(("ok", job["state"]))
                    except InvalidTransition as e:
                        with lock:
                            results.append(("invalid", str(e)))
                except Exception as e:  # noqa: BLE001
                    with lock:
                        results.append(("error", repr(e)))
                finally:
                    q.close()

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            oks = [r for r in results if r[0] == "ok"]
            self.assertEqual(len(oks), 1, results)
            self.assertEqual(oks[0][1], "dialing")
            with JobQueue(path) as q_check:
                self.assertEqual(q_check.get(jid)["state"], "dialing")
                self.assertEqual(q_check.get(jid)["attempts"], 1)

    def test_busy_timeout_is_set(self):
        q = JobQueue(":memory:")
        try:
            timeout = q.db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout, 5000)
        finally:
            q.close()


class TestCloseAndContextManager(unittest.TestCase):
    def test_close_and_context_manager(self):
        with JobQueue(":memory:") as q:
            jid = q.enqueue("0300000000", "確認", ["質問"], approved=True)
            self.assertTrue(jid)
        with self.assertRaises(sqlite3.ProgrammingError):
            q.get(jid)
        q.close()  # 二重closeでも例外なし

    def test_context_manager_on_error_closes(self):
        with self.assertRaises(RuntimeError):
            with JobQueue(":memory:") as q:
                raise RuntimeError("boom")
        with self.assertRaises(sqlite3.ProgrammingError):
            q.get(1)


if __name__ == "__main__":
    unittest.main()
