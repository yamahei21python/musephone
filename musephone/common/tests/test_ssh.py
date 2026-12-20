import os
import unittest
from unittest import mock

from musephone.common import ssh

_ENV_KEYS = (
    "MUSEPHONE_PI_HOST",
    "MUSEPHONE_PI_USER",
    "MUSEPHONE_SSH_KEY",
    "MUSEPHONE_SSH_PROXY",
)


class _env:
    """指定キーを削除した上で overrides を設定する env パッチ。"""

    def __init__(self, **overrides):
        self.overrides = overrides

    def __enter__(self):
        self.saved = {k: os.environ.pop(k, None) for k in _ENV_KEYS}
        os.environ.update(self.overrides)
        return os.environ

    def __exit__(self, *exc):
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in self.saved.items():
            if v is not None:
                os.environ[k] = v


class SshBaseDefaultsTest(unittest.TestCase):
    def test_default_host_and_user(self):
        with _env():
            cmd = ssh.ssh_base()
        self.assertEqual(cmd[0], "ssh")
        self.assertEqual(cmd[-1], "pi-user@100.64.0.1")

    def test_identity_key_expanded_and_batchmode(self):
        with _env():
            cmd = ssh.ssh_base()
        self.assertIn("-i", cmd)
        key = cmd[cmd.index("-i") + 1]
        self.assertEqual(key, os.path.expanduser("~/.ssh/id_ed25519"))
        self.assertFalse(key.startswith("~"))
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=no", cmd)

    def test_custom_identity_key_tilde_expanded(self):
        with _env(MUSEPHONE_SSH_KEY="~/keys/test id"):
            cmd = ssh.ssh_base()
        key = cmd[cmd.index("-i") + 1]
        self.assertEqual(key, os.path.expanduser("~/keys/test id"))
        self.assertFalse(key.startswith("~"))

    def test_strict_false_omits_strict_host_key_checking(self):
        with _env():
            cmd = ssh.ssh_base(strict=False)
        self.assertNotIn("StrictHostKeyChecking=no", cmd)
        self.assertFalse(any("StrictHostKeyChecking" in x for x in cmd))

    def test_explicit_host_user_override(self):
        with _env(MUSEPHONE_PI_HOST="envhost", MUSEPHONE_PI_USER="envuser"):
            cmd = ssh.ssh_base(host="h1", user="u1")
        self.assertEqual(cmd[-1], "u1@h1")


class SshBaseEnvTest(unittest.TestCase):
    def test_env_overrides_host_user_key(self):
        with _env(MUSEPHONE_PI_HOST="192.168.0.5",
                  MUSEPHONE_PI_USER="alice",
                  MUSEPHONE_SSH_KEY="/tmp/custom_key"):
            cmd = ssh.ssh_base()
        self.assertEqual(cmd[-1], "alice@192.168.0.5")
        self.assertEqual(cmd[cmd.index("-i") + 1], "/tmp/custom_key")

    def test_proxy_command_inserted_at_front(self):
        proxy = "nc proxy.local 8080"
        with _env(MUSEPHONE_SSH_PROXY=proxy):
            cmd = ssh.ssh_base()
        self.assertEqual(cmd[1], "-o")
        self.assertEqual(cmd[2], f"ProxyCommand={proxy} %h %p")
        self.assertLess(cmd.index("-o"), cmd.index("-i"))

    def test_use_proxy_false_disables_proxy_command(self):
        with _env(MUSEPHONE_SSH_PROXY="nc proxy.local 8080"):
            cmd = ssh.ssh_base(use_proxy=False)
        self.assertFalse(any("ProxyCommand" in x for x in cmd))

    def test_no_proxy_env_has_no_proxy_command(self):
        with _env():
            cmd = ssh.ssh_base()
        self.assertFalse(any("ProxyCommand" in x for x in cmd))


if __name__ == "__main__":
    unittest.main()
