"""session_connect.connect_to_pi のテスト (subprocess/socket mock)。"""
import subprocess
import unittest
from unittest import mock

import helpers  # noqa: F401
import session_connect


class TestConnectToPi(unittest.TestCase):
    def test_success_fetches_token_and_connects(self):
        marks, logs = [], []
        result = mock.Mock(returncode=0, stdout="tok123\n")
        fake_conn = object()
        with mock.patch.object(session_connect.subprocess, "run",
                               return_value=result) as run, \
                mock.patch.object(session_connect, "connect_direct",
                                  return_value=fake_conn) as cd:
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append, host="100.64.0.2", user="u")
        self.assertIs(conn, fake_conn)
        self.assertEqual(token, "tok123")
        self.assertIsNone(err)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("u@100.64.0.2", cmd)
        self.assertEqual(cmd[-1], "cat ~/.config/musephone/token")
        cd.assert_called_once_with("100.64.0.2", 19001, timeout=15)
        self.assertEqual(marks, ["cred_fetched"])
        self.assertIn("waiting_bridge_direct", logs)

    def test_token_fetch_failure(self):
        marks, logs = [], []
        result = mock.Mock(returncode=255, stdout="")
        with mock.patch.object(session_connect.subprocess, "run",
                               return_value=result), \
                mock.patch.object(session_connect, "connect_direct") as cd:
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append)
        self.assertIsNone(conn)
        self.assertIsNone(token)
        self.assertEqual(err, ("token_fetch_failed", 255))
        cd.assert_not_called()
        self.assertEqual(marks, ["cred_fetched"])

    def test_token_fetch_timeout(self):
        marks, logs = [], []
        with mock.patch.object(
                session_connect.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("ssh", 60)), \
                mock.patch.object(
                    session_connect, "connect_direct") as cd:
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append)
        self.assertIsNone(conn)
        self.assertIsNone(token)
        self.assertEqual(err[0], "token_fetch_failed")
        self.assertIn("TimeoutExpired", err[1])
        cd.assert_not_called()
        self.assertEqual(marks, [])

    def test_token_fetch_oserror(self):
        marks, logs = [], []
        with mock.patch.object(
                session_connect.subprocess, "run",
                side_effect=OSError("ssh not found")), \
                mock.patch.object(
                    session_connect, "connect_direct") as cd:
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append)
        self.assertIsNone(conn)
        self.assertIsNone(token)
        self.assertEqual(err[0], "token_fetch_failed")
        self.assertIn("OSError", err[1])
        cd.assert_not_called()
        self.assertEqual(marks, [])

    def test_retries_connect_direct(self):
        logs, marks = [], []
        result = mock.Mock(returncode=0, stdout="tok\n")
        fake_conn = object()
        with mock.patch.object(session_connect.subprocess, "run",
                               return_value=result), \
                mock.patch.object(session_connect, "connect_direct",
                                  side_effect=[OSError("refused"),
                                               fake_conn]) as cd, \
                mock.patch.object(session_connect.time, "sleep") as sleep:
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append)
        self.assertIs(conn, fake_conn)
        self.assertIsNone(err)
        self.assertEqual(cd.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_all_attempts_fail(self):
        logs, marks = [], []
        result = mock.Mock(returncode=0, stdout="tok\n")
        with mock.patch.object(session_connect.subprocess, "run",
                               return_value=result), \
                mock.patch.object(session_connect, "connect_direct",
                                  side_effect=OSError("refused")) as cd, \
                mock.patch.object(session_connect.time, "sleep"):
            conn, token, err = session_connect.connect_to_pi(
                logs.append, marks.append)
        self.assertIsNone(conn)
        self.assertIsNone(token)
        self.assertEqual(err[0], "direct_connect_failed")
        self.assertIsInstance(err[1], OSError)
        self.assertEqual(cd.call_count, 15)


if __name__ == "__main__":
    unittest.main()
