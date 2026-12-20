"""Pi向けSSHコマンド組み立て (pi_ssh) のテスト。"""
import os
import unittest
from unittest import mock

import helpers  # noqa: F401
import pi_ssh


class TestSshBase(unittest.TestCase):
    def _env(self, extra=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("MUSEPHONE_SSH_PROXY", "MUSEPHONE_PI_HOST",
                            "MUSEPHONE_PI_USER", "MUSEPHONE_SSH_KEY")}
        env.update(extra or {})
        return mock.patch.dict(os.environ, env, clear=True)

    def test_line_call_style_options(self):
        with self._env():
            cmd = pi_ssh.ssh_base(timeout=25, strict=True,
                                  batch=True, use_proxy=True)
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("ConnectTimeout=25", cmd)
        self.assertIn(os.path.expanduser("~/.ssh/id_ed25519"), cmd)
        self.assertTrue(any(c.startswith("UserKnownHostsFile=")
                            for c in cmd))
        self.assertIn("StrictHostKeyChecking=no", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[-1], "pi-user@100.64.0.1")

    def test_session_connect_style_omits_strict_and_batch(self):
        with self._env():
            cmd = pi_ssh.ssh_base(timeout=20, strict=False,
                                  batch=False, use_proxy=False)
        self.assertIn("ConnectTimeout=20", cmd)
        self.assertNotIn("StrictHostKeyChecking=no", cmd)
        self.assertNotIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[-1], "pi-user@100.64.0.1")

    def test_proxy_and_env_host_user(self):
        with self._env({"MUSEPHONE_SSH_PROXY": "nc 10.0.0.1 3130",
                        "MUSEPHONE_PI_HOST": "10.0.0.5",
                        "MUSEPHONE_PI_USER": "foo"}):
            cmd = pi_ssh.ssh_base()
        self.assertEqual(cmd[1:3],
                         ["-o", "ProxyCommand=nc 10.0.0.1 3130 %h %p"])
        self.assertEqual(cmd[-1], "foo@10.0.0.5")

    def test_explicit_host_user_and_no_proxy(self):
        with self._env({"MUSEPHONE_SSH_PROXY": "nc %h %p"}):
            cmd = pi_ssh.ssh_base(host="1.2.3.4", user="bar",
                                  use_proxy=False)
        self.assertEqual(cmd[-1], "bar@1.2.3.4")
        self.assertFalse(any("ProxyCommand" in c for c in cmd))

    def test_key_env_and_session_connect_proxy(self):
        with self._env({"MUSEPHONE_SSH_KEY": "~/.ssh/custom_key",
                        "MUSEPHONE_SSH_PROXY": "nc 10.0.0.1 3130"}):
            cmd = pi_ssh.ssh_base(timeout=20, strict=False,
                                  batch=False, use_proxy=True)
        self.assertIn(os.path.expanduser("~/.ssh/custom_key"), cmd)
        self.assertEqual(cmd[1:3],
                         ["-o", "ProxyCommand=nc 10.0.0.1 3130 %h %p"])
        self.assertNotIn("StrictHostKeyChecking=no", cmd)
        self.assertNotIn("BatchMode=yes", cmd)


if __name__ == "__main__":
    unittest.main()
