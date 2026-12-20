import contextlib
import io
import os
import shlex
import subprocess
import unittest
from unittest import mock

import helpers  # noqa: F401
import line_call
from test_call import Orchestrator


class TestLineDial(unittest.TestCase):
    def _run(self, stdout="", stderr="", returncode=0, name="山田 太郎"):
        logs = []
        done = subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr)
        with mock.patch.dict(os.environ, {"LINE_FRIEND_NAME": name}):
            with mock.patch.object(line_call.subprocess, "run",
                                   return_value=done) as run:
                line_call.line_dial(lambda k, d="": logs.append((k, d)))
        return run, logs

    def test_remote_command_prefixes_quoted_friend_name(self):
        name = "山田 太郎 (テスト)"
        run, logs = self._run(stdout="LINE_VOICE_CALL_TAPPED\n", name=name)
        cmd = run.call_args[0][0]
        expected = (
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            "python3 ~/musephone/phone-call/line_dial_pi.py")
        self.assertEqual(cmd[-1], expected)
        self.assertIn("LINE_FRIEND_NAME='山田 太郎 (テスト)'", cmd[-1])
        self.assertEqual(run.call_args[1]["timeout"], 180)
        self.assertEqual(logs[0][0], "line_dial_pi")

    def test_remote_dir_env_override(self):
        name = "山田 太郎"
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="LINE_VOICE_CALL_TAPPED\n",
            stderr="")
        env = {"LINE_FRIEND_NAME": name,
               "MUSEPHONE_PI_DIR": "/opt/musephone/phone-call"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(line_call.subprocess, "run",
                                   return_value=done) as run:
                line_call.line_dial(lambda k, d="": None)
        cmd = run.call_args[0][0]
        self.assertEqual(
            cmd[-1],
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            "python3 /opt/musephone/phone-call/line_dial_pi.py")

    def test_remote_dir_resolved_lazily_per_call(self):
        name = "山田 太郎"
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="LINE_VOICE_CALL_TAPPED\n",
            stderr="")
        base_env = {"LINE_FRIEND_NAME": name}
        with mock.patch.object(line_call.subprocess, "run",
                               return_value=done) as run:
            with mock.patch.dict(os.environ, base_env, clear=True):
                line_call.line_dial(lambda k, d="": None)
            with mock.patch.dict(
                    os.environ,
                    dict(base_env,
                         MUSEPHONE_PI_DIR="/opt/musephone/phone-call"),
                    clear=True):
                line_call.line_dial(lambda k, d="": None)
            with mock.patch.dict(os.environ, base_env, clear=True):
                line_call.line_dial(lambda k, d="": None)
        cmds = [c[0][0][-1] for c in run.call_args_list]
        self.assertEqual(cmds, [
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            "python3 ~/musephone/phone-call/line_dial_pi.py",
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            "python3 /opt/musephone/phone-call/line_dial_pi.py",
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            "python3 ~/musephone/phone-call/line_dial_pi.py",
        ])

    def test_remote_dir_with_spaces_is_quoted(self):
        name = "山田 太郎"
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="LINE_VOICE_CALL_TAPPED\n",
            stderr="")
        env = {"LINE_FRIEND_NAME": name,
               "MUSEPHONE_PI_DIR": "/opt/my phone/phone-call"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(line_call.subprocess, "run",
                                   return_value=done) as run:
                line_call.line_dial(lambda k, d="": None)
        cmd = run.call_args[0][0]
        script = "/opt/my phone/phone-call/line_dial_pi.py"
        self.assertEqual(
            cmd[-1],
            f"LINE_FRIEND_NAME={shlex.quote(name)} "
            f"python3 {shlex.quote(script)}")
        self.assertIn(script, shlex.split(cmd[-1]))

    def test_ssh_options_include_identity_and_batch_mode(self):
        run, _ = self._run(stdout="LINE_VOICE_CALL_TAPPED\n")
        cmd = run.call_args[0][0]
        self.assertIn("-i", cmd)
        self.assertIn(os.path.expanduser("~/.ssh/id_ed25519"), cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=no", cmd)
        self.assertIn("-o", cmd)
        self.assertTrue(any(
            c.startswith("UserKnownHostsFile=") for c in cmd))

    def test_missing_tapped_marker_raises(self):
        with self.assertRaises(RuntimeError):
            self._run(stdout="something else\n", returncode=0)

    def test_nonzero_returncode_raises(self):
        with self.assertRaises(RuntimeError):
            self._run(stdout="LINE_VOICE_CALL_TAPPED\n", returncode=1)

    def test_missing_friend_name_raises(self):
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="LINE_VOICE_CALL_TAPPED\n",
            stderr="")
        env = {k: v for k, v in os.environ.items()
               if k != "LINE_FRIEND_NAME"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(line_call.subprocess, "run",
                                   return_value=done) as run:
                with self.assertRaises(RuntimeError):
                    line_call.line_dial(lambda k, d="": None)
        run.assert_not_called()


class TestMainArgs(unittest.TestCase):
    def _main(self, argv, env):
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            if "LINE_FRIEND_NAME" not in env:
                os.environ.pop("LINE_FRIEND_NAME", None)
            with mock.patch.object(line_call, "Orchestrator") as orch:
                orch.return_value.run.return_value = 0
                with contextlib.redirect_stderr(err):
                    rc = line_call.main(argv)
        return rc, orch, err.getvalue()

    def test_requires_approved(self):
        rc, orch, err = self._main([], {"LINE_FRIEND_NAME": "山田"})
        self.assertEqual(rc, 2)
        self.assertIn("--approved", err)
        orch.assert_not_called()

    def test_requires_friend_name(self):
        rc, orch, err = self._main(["--approved"], {})
        self.assertEqual(rc, 2)
        self.assertIn("LINE_FRIEND_NAME", err)
        orch.assert_not_called()

    def test_friend_option_overrides_env(self):
        with mock.patch.dict(os.environ,
                             {"LINE_FRIEND_NAME": "別の人"}):
            with mock.patch.object(line_call, "Orchestrator") as orch:
                orch.return_value.run.return_value = 0
                rc = line_call.main(["--approved", "--friend", "井上 花子"])
                self.assertEqual(rc, 0)
                orch.assert_called_once()
                kw = orch.call_args[1]
                self.assertTrue(kw["approved"])
                self.assertTrue(kw["dial"])
                self.assertTrue(kw["external"])
                self.assertEqual(kw["save_prefix"], "line-call")
                self.assertEqual(
                    os.environ.get("LINE_FRIEND_NAME"), "井上 花子")


class TestExternalOrchestrator(unittest.TestCase):
    def _orch(self, external=True):
        return Orchestrator(
            dial=True, approved=True, external=external,
            external_dial_hook=lambda log: None,
            save_prefix="tmp-line-call-test")

    def test_silence_no_answer_after_external_180(self):
        o = self._orch(external=True)
        self.assertEqual(o.silence.no_answer_after, 180.0)
        o2 = self._orch(external=False)
        self.assertEqual(o2.silence.no_answer_after, 90.0)

    def test_nodes_gone_before_gate_sets_failure(self):
        o = self._orch()
        o._had_sco = True
        o.gate_released = False
        o.on_ctrl({"event": "nodes"})
        self.assertTrue(o.call_ended.is_set())
        self.assertEqual(o.failure_reason, "external_ended_before_gate")
        kinds = [e[1] for e in o.events]
        self.assertIn("external_call_ended_nodes_gone", kinds)

    def test_nodes_gone_after_gate_no_failure(self):
        o = self._orch()
        o._had_sco = True
        o.gate_released = True
        o.on_ctrl({"event": "nodes"})
        self.assertTrue(o.call_ended.is_set())
        self.assertIsNone(o.failure_reason)

    def test_external_dial_sends_ctrl_done(self):
        o = self._orch()
        ctrls = []
        o.send_ctrl = lambda obj: ctrls.append(obj)
        o._external_dial()
        self.assertIn({"cmd": "external_dial_done"}, ctrls)
        self.assertIsNone(o.failure_reason)
        kinds = [e[1] for e in o.events]
        self.assertIn("external_dial_done", kinds)

    def test_external_dial_failure_unchanged(self):
        def fail(log):
            raise RuntimeError("boom")
        o = Orchestrator(
            dial=True, approved=True, external=True,
            external_dial_hook=fail, save_prefix="tmp-line-call-test")
        ctrls = []
        o.send_ctrl = lambda obj: ctrls.append(obj)
        o._external_dial()
        self.assertTrue(o.failure_reason.startswith("external_dial_error"))
        self.assertTrue(o.call_ended.is_set())
        self.assertNotIn({"cmd": "external_dial_done"}, ctrls)

    def test_external_dial_ctrl_error_logged(self):
        o = self._orch()

        def broken(obj):
            raise OSError("closed")
        o.send_ctrl = broken
        o._external_dial()
        self.assertIsNone(o.failure_reason)
        kinds = [e[1] for e in o.events]
        self.assertIn("external_dial_done_ctrl_error", kinds)


if __name__ == "__main__":
    unittest.main()
