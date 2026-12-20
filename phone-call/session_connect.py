"""Orchestrator._run 冒頭の direct 接続処理 (ssh token取得+直結TCP)。

責務分割の現状: 接続前段のみここへ分離、出力系は report.py。
未分割: auth/precheck/Liveセッションと実通話系は Orchestrator に残す。
"""
import subprocess
import time

from link_direct import connect_direct, PI_HOST
from pi_ssh import ssh_base


def connect_to_pi(log, mark, host=PI_HOST, user=None):
    """Pi token を ssh で取得し connect_direct を15回リトライ。

    成功: (conn, token, None)
    失敗: (None, None, (kind, detail))  # 呼び出し側で log(kind, detail)
    """
    cmd = ssh_base(host=host, user=user, timeout=20, strict=False,
                   batch=False, use_proxy=True)
    try:
        r = subprocess.run(
            cmd + ["cat ~/.config/musephone/token"],
            capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        return None, None, ("token_fetch_failed",
                            f"{type(e).__name__}: {e}"[:200])
    token = r.stdout.strip()
    mark("cred_fetched")
    if r.returncode != 0 or not token:
        return None, None, ("token_fetch_failed", r.returncode)
    log("waiting_bridge_direct")
    last_err = None
    for _ in range(15):
        try:
            conn = connect_direct(host, 19001, timeout=15)
            break
        except Exception as e:
            last_err = e
            time.sleep(2)
    else:
        return None, None, ("direct_connect_failed", last_err)
    return conn, token, None
