"""Pi向けSSHコマンドの組み立て (session_connect / line_call 共通)。

オプションの重複を避けるためここに集約する。秘密情報は扱わない。
"""
import os

PI_DEFAULT_USER = "pi-user"
PI_DEFAULT_HOST = "100.64.0.1"


def ssh_base(host=None, user=None, timeout=25, strict=True,
             batch=True, use_proxy=True):
    """Pi接続用の ssh コマンド (ホスト名まで) を返す。

    strict: StrictHostKeyChecking=no を付ける。
    batch: BatchMode=yes (パスワードプロンプトでハングしない)。
    use_proxy: MUSEPHONE_SSH_PROXY があれば ProxyCommand を挿入。
    """
    if host is None:
        host = os.environ.get("MUSEPHONE_PI_HOST", PI_DEFAULT_HOST)
    if user is None:
        user = os.environ.get("MUSEPHONE_PI_USER", PI_DEFAULT_USER)
    cmd = [
        "ssh",
        "-o", f"ConnectTimeout={timeout}",
        "-i", os.path.expanduser(
            os.environ.get("MUSEPHONE_SSH_KEY", "~/.ssh/id_ed25519")),
        # sshはpasswd側ホームのknown_hostsを見るため明示
        # (実行ユーザとHOMEがずれるとホストキー照合に失敗する)
        "-o", "UserKnownHostsFile="
        + os.path.expanduser("~/.ssh/known_hosts"),
    ]
    if strict:
        cmd += ["-o", "StrictHostKeyChecking=no"]
    if batch:
        cmd += ["-o", "BatchMode=yes"]
    proxy = os.environ.get("MUSEPHONE_SSH_PROXY") if use_proxy else None
    if proxy:
        cmd[1:1] = ["-o", f"ProxyCommand={proxy} %h %p"]
    cmd.append(f"{user}@{host}")
    return cmd
