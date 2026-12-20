#!/usr/bin/env python3
"""LINE通話テスト入口。

電話回線ではなくLINE音声通話で会話側を検証する。発信はADB UI操作で
友だち（下の方＝「新しく追加した友だち」でない方）のプロフィールから
音声通話をタップする。音声はBluetooth SCO経由でpi_bridgeへ流れる想定。
"""
import os
import re
import subprocess
import sys
import time

from test_call import Orchestrator

_pi_user = os.environ.get("MUSEPHONE_PI_USER", "pi-user")
_pi_host = os.environ.get("MUSEPHONE_PI_HOST", "100.64.0.1")
SSH = ["ssh", "-o", "ConnectTimeout=25",
       "-o", "StrictHostKeyChecking=no",
       f"{_pi_user}@{_pi_host}"]
_proxy = os.environ.get("MUSEPHONE_SSH_PROXY")
if _proxy:
    SSH[1:1] = ["-o", f"ProxyCommand={_proxy} %h %p"]


def adb(*args, timeout=30):
    cmd = "adb " + " ".join(args)
    r = subprocess.run(SSH + [cmd], capture_output=True, text=True,
                       timeout=timeout)
    return r.stdout


def dump_nodes():
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
    x = adb("shell", "cat", "/sdcard/ui.xml")
    nodes = []
    for node in re.findall(r"<node[^>]*>", x):
        t = re.search(r'text="([^"]*)"', node)
        d = re.search(r'content-desc="([^"]*)"', node)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
        if b:
            nodes.append({
                "text": t.group(1) if t else "",
                "desc": d.group(1) if d else "",
                "bounds": tuple(int(v) for v in b.groups()),
                "clickable": 'clickable="true"' in node,
            })
    return nodes


def tap(node):
    x1, y1, x2, y2 = node["bounds"]
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def find(nodes, text=None, desc_contains=None):
    for n in nodes:
        if text is not None and n["text"] == text:
            return n
        if desc_contains and desc_contains in n["desc"]:
            return n
    return None


def line_dial(log):
    r = subprocess.run(
        SSH + ["python3 ~/musephone-call/line_dial_pi.py"],
        capture_output=True, text=True, timeout=180)
    log("line_dial_pi", (r.stdout + r.stderr).strip()[-300:])
    if r.returncode != 0 or "LINE_VOICE_CALL_TAPPED" not in r.stdout:
        raise RuntimeError("line dial pi failed")


def main():
    job = {
        "store_name": os.environ.get("LINE_TEST_STORE", "テスト店舗"),
        "purpose": "レスタミンコーワ糖衣錠120錠の在庫と値段の確認",
        "questions": [
            "レスタミンコーワ糖衣錠120錠の在庫はありますか。値段も教えてください。",
        ],
        "vocabulary": ["レスタミンコーワ糖衣錠", "120錠"],
    }
    orch = Orchestrator(
        dial=True, approved=True, job=job, external=True,
        external_dial_hook=line_dial,
        save_prefix="line-call", title="LINE通話テスト記録")
    return orch.run()


if __name__ == "__main__":
    sys.exit(main())
