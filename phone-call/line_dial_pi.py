#!/usr/bin/env python3
"""Pi側でLINE音声通話を開始するADB UI操作。

友だち一覧の下の方（「新しく追加した友だち」でない方、同名が複数いる場合）のプロフィールから
音声通話をタップする。ホーム画面から開始する。
"""
import os
import re
import subprocess
import sys
import time


def adb(*args, timeout=30):
    r = subprocess.run(["adb"] + list(args), capture_output=True,
                       text=True, timeout=timeout)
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


def wait_for(pred, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        nodes = dump_nodes()
        hit = pred(nodes)
        if hit:
            return hit, nodes
        time.sleep(1)
    return None, dump_nodes()


def target_node(nodes):
    name = os.environ.get("LINE_FRIEND_NAME", "")
    cands = [n for n in nodes
             if name and name in n["desc"] and "新しく" not in n["desc"]
             and "今日追加" not in n["desc"]]
    if not cands:
        return None
    return max(cands, key=lambda n: n["bounds"][1])


def main():
    adb("shell", "input", "keyevent", "3")  # HOME
    time.sleep(1)
    adb("shell", "monkey", "-p", "jp.naver.line.android",
        "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(4)
    # 既に友だち一覧にいれば直接対象へ。いなければホーム→友だち行。
    hit, nodes = wait_for(target_node, timeout=6)
    if hit is None:
        # 座標フォールバック: ホームタブ→友だち行 (実機720x1496で確認済み)
        adb("shell", "input", "tap", "72", "1400")
        time.sleep(3)
        adb("shell", "input", "tap", "400", "300")
        hit, nodes = wait_for(target_node, timeout=25)
        if hit is None:
            print("ERROR target friend not found",
                  [n["text"] or n["desc"] for n in nodes][:30], flush=True)
            return 1
    print("target bounds", hit["bounds"], flush=True)
    tap(hit)
    btn, _ = wait_for(lambda ns: find(ns, text="音声通話"), timeout=20)
    if btn is None:
        print("ERROR voice call button not found", flush=True)
        return 1
    tap(btn)
    start, _ = wait_for(lambda ns: find(ns, text="開始"), timeout=10)
    if start is None:
        print("ERROR start dialog not found", flush=True)
        return 1
    tap(start)
    print("LINE_VOICE_CALL_TAPPED", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
