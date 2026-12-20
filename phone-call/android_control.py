#!/usr/bin/env python3
"""ADB経由のAndroid UI操作 (ホーム・画面ダンプ/検証・タップ・スクショ・起動/停止)。

Pi側 (bt.py / line_dial_pi.py) とCLIの両方から使う共通モジュール
(stdlibのみ、adbコマンドのみに依存)。UI XMLの解析・検索もここに集約する。

CLIでは手動確認・スクリプトからそのまま叩ける:
  python3 android_control.py home
  python3 android_control.py shot /tmp/screen.png
  python3 android_control.py dump
  python3 android_control.py nodes
  python3 android_control.py verify "友だち" [--timeout 5]
  python3 android_control.py find "音声通話"
  python3 android_control.py tap 250 840 [--wait 2]
  python3 android_control.py keyevent 3
  python3 android_control.py launch jp.naver.line.android [--wait 3]
  python3 android_control.py force-stop jp.naver.line.android
  python3 android_control.py start-activity android.settings.BLUETOOTH_SETTINGS
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

UI_XML_PATH = "/sdcard/ui.xml"
HOME_KEYEVENT = 3


def adb(*args, timeout=30):
    """adb コマンドを実行し stdout を返す。失敗時は RuntimeError。"""
    r = subprocess.run(["adb"] + list(args), capture_output=True,
                       text=True, timeout=timeout)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        raise RuntimeError(
            f"adb failed rc={r.returncode}"
            + (f": {detail}" if detail else ""))
    return r.stdout


def _adb(adb_fn, *args, timeout=30):
    """adb_fn 注入 (テスト用) があればそれを使う。"""
    if adb_fn is not None:
        return adb_fn(*args)
    return adb(*args, timeout=timeout)


def _adb_run(adb_fn, args, timeout=30, text=True):
    """adb 実行の共通経路。adb_fn 注入時はそれを呼ぶ。

    戻り値: adb_fn 時はその戻り値、未指定時は subprocess.CompletedProcess。
    """
    if adb_fn is not None:
        return adb_fn(*args)
    kw = {"capture_output": True, "timeout": timeout}
    if text:
        kw["text"] = True
    return subprocess.run(["adb"] + list(args), **kw)


def adb_exec(*args, timeout=30, text=False):
    """adb を実行し CompletedProcess を返す (rc・バイト列が必要な経路用)。"""
    return _adb_run(None, args, timeout=timeout, text=text)


def home(sleep=None, log=None, adb_fn=None, wait_s=0.5):
    """Xperiaをホーム画面へ戻す (keyevent 3 + wait)。

    一連の動作はホーム画面から開始しホーム画面で終わる (本人恒常指示)。
    戻り値: 成功 True / 失敗 False。失敗時もログのみで例外を出さない。
    """
    sleep = sleep or time.sleep
    try:
        if adb_fn is None:
            r = adb_exec("shell", "input", "keyevent", str(HOME_KEYEVENT),
                         timeout=10, text=True)
            rc = r.returncode
        else:
            adb_fn("shell", "input", "keyevent", str(HOME_KEYEVENT))
            rc = 0
        sleep(wait_s)
        if log:
            log("go_home rc", rc)
        return rc == 0
    except Exception as e:
        if log:
            log("go_home error", e)
        return False


def send_keyevent(code, timeout=10, adb_fn=None):
    """input keyevent を送る (rc を返す)。"""
    if adb_fn is not None:
        return adb_fn("shell", "input", "keyevent", str(code))
    return adb_exec("shell", "input", "keyevent", str(code),
                    timeout=timeout).returncode


def dump_xml(adb_fn=None):
    """uiautomator dump の生XMLを取得する。"""
    _adb(adb_fn, "shell", "uiautomator", "dump", UI_XML_PATH)
    return _adb(adb_fn, "shell", "cat", UI_XML_PATH)


def parse_nodes(xml):
    """uiautomator XML を node dict のリストに変換する (bounds必須)。

    各要素: {"text", "desc", "bounds": (x1,y1,x2,y2), "resource_id"}。
    """
    nodes = []
    for node in re.findall(r"<node[^>]*>", xml or ""):
        t = re.search(r'text="([^"]*)"', node)
        d = re.search(r'content-desc="([^"]*)"', node)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
        rid = re.search(r'resource-id="([^"]*)"', node)
        if b:
            nodes.append({
                "text": t.group(1) if t else "",
                "desc": d.group(1) if d else "",
                "bounds": tuple(int(v) for v in b.groups()),
                "resource_id": rid.group(1) if rid else "",
            })
    return nodes


def dump_nodes(adb_fn=None):
    """現在画面のUIノード一覧を取得する。"""
    return parse_nodes(dump_xml(adb_fn))


def node_center(node):
    """node dict の bounds から中心座標 (x, y) を返す。境界無しは None。"""
    try:
        x1, y1, x2, y2 = node["bounds"]
    except Exception:
        return None
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap_xy(x, y, adb_fn=None, timeout=15):
    """画面座標 (x, y) をタップする。"""
    return _adb(adb_fn, "shell", "input", "tap", str(x), str(y),
                timeout=timeout)


def tap_node(node, adb_fn=None):
    """node の中心をタップする。bounds が無ければ ValueError。"""
    c = node_center(node)
    if c is None:
        raise ValueError("node has no bounds")
    return tap_xy(c[0], c[1], adb_fn=adb_fn)


def launch_app(package, wait=0, sleep=None, adb_fn=None):
    """MAIN/LAUNCHER でアプリを起動する。wait>0 なら起動後に待つ。"""
    sleep = sleep or time.sleep
    out = _adb(adb_fn, "shell", "monkey", "-p", package,
               "-c", "android.intent.category.LAUNCHER", "1")
    if wait:
        sleep(wait)
    return out


def start_activity(action, adb_fn=None, timeout=15):
    """android.settings.* 等のアクションを am start -a で開く。"""
    return _adb(adb_fn, "shell", "am", "start", "-a", action,
                timeout=timeout)


def force_stop(package, timeout=10, adb_fn=None):
    """アプリを am force-stop で強制終了する (rc を返す)。"""
    if adb_fn is not None:
        return adb_fn("shell", "am", "force-stop", str(package))
    return adb_exec("shell", "am", "force-stop", str(package),
                    timeout=timeout).returncode


def screenshot(path, timeout=30, adb_fn=None):
    """adb exec-out screencap -p のPNGバイトを path へ保存する。"""
    if adb_fn is not None:
        data = adb_fn("exec-out", "screencap", "-p")
    else:
        r = adb_exec("exec-out", "screencap", "-p", timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"screencap failed rc={r.returncode}")
        data = r.stdout
    if isinstance(data, str):
        data = data.encode()
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def find(nodes, text=None, desc_contains=None):
    """text完全一致または desc部分一致する最初のノードを返す。"""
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


def wait_for(pred, timeout=20, adb_fn=None, interval=1.0):
    """pred(nodes) が真になるまでUIダンプをポーリングする。

    戻り値: (hit, nodes)。タイムアウト時は (None, 最終ダンプ)。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        nodes = dump_nodes(adb_fn)
        hit = pred(nodes)
        if hit:
            return hit, nodes
        time.sleep(interval)
    return None, dump_nodes(adb_fn)


def verify(keyword, timeout=0, adb_fn=None):
    """現在画面に keyword を含むノードがあれば返す (timeout>0なら待つ)。"""
    if timeout and timeout > 0:
        hit, _ = wait_for(lambda ns: find_contains(ns, (keyword,)),
                          timeout=timeout, adb_fn=adb_fn)
        return hit
    return find_contains(dump_nodes(adb_fn), (keyword,))


def build_parser():
    p = argparse.ArgumentParser(description="ADB Android UI制御CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("home", help="ホーム画面へ戻す")
    h.add_argument("--wait", type=float, default=0.5)
    k = sub.add_parser("keyevent", help="input keyevent を送る")
    k.add_argument("code", type=int)
    t = sub.add_parser("tap", help="座標をタップする")
    t.add_argument("x", type=int)
    t.add_argument("y", type=int)
    t.add_argument("--wait", type=float, default=0.0)
    s = sub.add_parser("shot", help="スクリーンショットを保存する")
    s.add_argument("path")
    sub.add_parser("dump", help="uiautomator XMLを表示する")
    sub.add_parser("nodes", help="UIノードをJSONで表示する")
    f = sub.add_parser("find", help="ノードを検索してJSON表示")
    f.add_argument("text")
    v = sub.add_parser("verify", help="画面にキーワードがあるか検証")
    v.add_argument("keyword")
    v.add_argument("--timeout", type=float, default=0.0)
    la = sub.add_parser("launch", help="アプリを起動する")
    la.add_argument("package")
    la.add_argument("--wait", type=float, default=0.0)
    fs = sub.add_parser("force-stop", help="アプリを強制終了する")
    fs.add_argument("package")
    sa = sub.add_parser("start-activity", help="アクションを開始する")
    sa.add_argument("action")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "home":
            ok = home(wait_s=args.wait)
            print("ok: home" if ok else "NG: home")
            return 0 if ok else 1
        if args.cmd == "keyevent":
            rc = send_keyevent(args.code)
            return 0 if rc == 0 else 1
        if args.cmd == "tap":
            tap_xy(args.x, args.y)
            if args.wait:
                time.sleep(args.wait)
            print(f"tapped {args.x} {args.y}")
            return 0
        if args.cmd == "shot":
            path = screenshot(args.path)
            print(path)
            return 0
        if args.cmd == "dump":
            print(dump_xml())
            return 0
        if args.cmd == "nodes":
            print(json.dumps(dump_nodes(), ensure_ascii=False))
            return 0
        if args.cmd == "find":
            nodes = dump_nodes()
            hit = find(nodes, text=args.text) \
                or find(nodes, desc_contains=args.text)
            if hit is None:
                print("not found", file=sys.stderr)
                return 1
            print(json.dumps(hit, ensure_ascii=False))
            return 0
        if args.cmd == "verify":
            hit = verify(args.keyword, timeout=args.timeout)
            print(f"ok: {args.keyword}" if hit else f"NG: {args.keyword}")
            return 0 if hit else 1
        if args.cmd == "launch":
            launch_app(args.package, wait=args.wait)
            print(f"launched {args.package}")
            return 0
        if args.cmd == "force-stop":
            rc = force_stop(args.package)
            print(f"force-stopped {args.package}")
            return 0 if rc == 0 else 1
        if args.cmd == "start-activity":
            start_activity(args.action)
            return 0
    except Exception as e:
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
