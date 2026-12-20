#!/usr/bin/env python3
"""LINE通話テスト入口。

電話回線ではなくLINE音声通話で会話側を検証する。発信はADB UI操作で
友だち（下の方＝「新しく追加した友だち」でない方）のプロフィールから
音声通話をタップする。音声はBluetooth SCO経由でpi_bridgeへ流れる想定。

使い方:
    LINE_FRIEND_NAME=<友だち名> python3 line_call.py --approved

--approved は本人の明示指示がある場合のみ付ける。
--friend NAME を指定した場合は LINE_FRIEND_NAME より優先。
"""
import argparse
import os
import shlex
import subprocess
import sys

from test_call import Orchestrator
from pi_ssh import ssh_base

DEFAULT_REMOTE_DIR = "~/musephone/phone-call"
SSH_TIMEOUT = 180


def _remote_dir():
    """リモート配置ディレクトリを遅延解決する。"""
    return os.environ.get("MUSEPHONE_PI_DIR", DEFAULT_REMOTE_DIR)


def _ssh_cmd():
    """SSHコマンドを遅延生成する (import時の環境変数評価を避ける)。"""
    return ssh_base(timeout=25, strict=True, batch=True, use_proxy=True)


def _quote_remote_path(path):
    """リモートシェル用にパスを引用する (先頭~/は展開のため保持)。"""
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def line_dial(log):
    name = os.environ.get("LINE_FRIEND_NAME", "")
    if not name:
        raise RuntimeError("LINE_FRIEND_NAME 未設定")
    remote_script = _quote_remote_path(
        _remote_dir().rstrip("/") + "/line_dial_pi.py")
    remote = (
        f"LINE_FRIEND_NAME={shlex.quote(name)} "
        f"python3 {remote_script}")
    r = subprocess.run(
        _ssh_cmd() + [remote],
        capture_output=True, text=True, timeout=SSH_TIMEOUT)
    log("line_dial_pi", (r.stdout + r.stderr).strip()[-300:])
    if r.returncode != 0 or "LINE_VOICE_CALL_TAPPED" not in r.stdout:
        raise RuntimeError("line dial pi failed")


def build_parser():
    p = argparse.ArgumentParser(description="LINE音声通話テスト発信")
    p.add_argument("--approved", action="store_true",
                   help="発信の承認 (本人の明示指示がある場合のみ)")
    p.add_argument("--friend", default=None,
                   help="LINE友だち名 (LINE_FRIEND_NAME より優先)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.approved:
        print("発信には --approved が必要 (本人の明示指示がある場合のみ)",
              file=sys.stderr)
        return 2
    name = args.friend if args.friend is not None \
        else os.environ.get("LINE_FRIEND_NAME", "")
    if not name.strip():
        print("LINE_FRIEND_NAME が必要 (--friend か環境変数で指定)",
              file=sys.stderr)
        return 2
    os.environ["LINE_FRIEND_NAME"] = name
    job = {
        "store_name": os.environ.get("LINE_TEST_STORE", "テスト店舗"),
        "purpose": "レスタミンコーワ糖衣錠120錠の在庫と値段の確認",
        "questions": [
            "レスタミンコーワ糖衣錠120錠の在庫はありますか。値段も教えてください。",
        ],
        "vocabulary": ["レスタミンコーワ糖衣錠", "120錠"],
    }
    orch = Orchestrator(
        dial=True, approved=args.approved, job=job, external=True,
        external_dial_hook=line_dial,
        save_prefix="line-call", title="LINE通話テスト記録")
    return orch.run()


if __name__ == "__main__":
    sys.exit(main())
