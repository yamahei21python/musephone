#!/usr/bin/env python3
"""Pi側でLINE音声通話を開始するADB UI操作。

友だち一覧の下の方（「新しく追加した友だち」でない方、同名が複数いる場合）の
プロフィールから音声通話をタップする。ホーム画面から開始する。

環境変数 LINE_FRIEND_NAME が必須（未設定なら adb を叩かず exit 2）。
誤発信防止のため、プロフィール画面に対象名が表示されていること、および
「開始」後に通話画面（マイク/通話中/スピーカー/保留）が表示されることを検証する。
通話画面検証まで通った時だけ stdout に LINE_VOICE_CALL_TAPPED を出す。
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


def find_contains(nodes, keywords):
    """text/desc のいずれかに keywords のいずれかを含むノードを返す。"""
    for n in nodes:
        for kw in keywords:
            if kw in n["text"] or kw in n["desc"]:
                return n
    return None


def name_visible(nodes, name):
    """text/desc のいずれかに name を含むノードを返す (無ければ None)。"""
    if not name:
        return None
    for n in nodes:
        if name in n["text"] or name in n["desc"]:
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
             if name and (name in n["text"] or name in n["desc"])
             and "新しく" not in n["text"] and "新しく" not in n["desc"]
             and "今日追加" not in n["text"] and "今日追加" not in n["desc"]]
    if not cands:
        return None
    return max(cands, key=lambda n: n["bounds"][1])


CALL_SCREEN_KEYWORDS = ("マイク", "通話中", "スピーカー", "保留")


def main():
    name = os.environ.get("LINE_FRIEND_NAME", "")
    if not name:
        print("ERROR LINE_FRIEND_NAME not set", file=sys.stderr, flush=True)
        return 2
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
    # 誤発信防止: プロフィール画面に対象名が表示されていることを確認
    prof, _ = wait_for(lambda ns: name_visible(ns, name), timeout=20)
    if prof is None:
        print("ERROR friend name not on profile", flush=True)
        return 1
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
    # 通話画面検証: 通話画面が現れた時だけ tapped を出す
    screen, _ = wait_for(
        lambda ns: find_contains(ns, CALL_SCREEN_KEYWORDS), timeout=8)
    if screen is None:
        print("ERROR call screen not shown", flush=True)
        return 1
    print("LINE_VOICE_CALL_TAPPED", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
