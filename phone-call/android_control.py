#!/usr/bin/env python3
"""ADB経由のAndroid UI操作 (ホーム・画面ダンプ/検証・タップ・スクショ・起動/停止)。

Pi側 (bt.py / line_dial_pi.py) とCLIの両方から使う共通モジュール
(stdlibのみ、adbコマンドのみに依存)。UI XMLの解析・検索もここに集約する。
実体は musephone.common.adb。CLIのみこのファイル。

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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from musephone.common import adb as _adb_mod
from musephone.common.adb import (
    UI_XML_PATH,
    HOME_KEYEVENT,
    _adb,
    _adb_run,
    adb,
    adb_exec,
    home,
    send_keyevent,
    dump_xml,
    parse_nodes,
    dump_nodes,
    node_center,
    find,
    find_contains,
    name_visible,
    wait_for,
    verify,
    tap_xy,
    tap_node,
    launch_app,
    start_activity,
    force_stop,
    screenshot,
)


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


if __name__ != "__main__":
    # テストの mock.patch.object(android_control, ...) が実体側へ効くよう、
    # モジュール実体を musephone.common.adb に寄せる (CLI関数はそこへ複製)。
    import types

    _ns = _adb_mod.__dict__
    _ns["argparse"] = argparse
    _ns["json"] = json
    _ns["sys"] = sys
    for _name in ("build_parser", "main"):
        _fn = globals()[_name]
        _copy = types.FunctionType(
            _fn.__code__, _ns, _fn.__name__, _fn.__defaults__, _fn.__closure__)
        _copy.__kwdefaults__ = _fn.__kwdefaults__
        setattr(_adb_mod, _name, _copy)
    sys.modules[__name__] = _adb_mod

if __name__ == "__main__":
    sys.exit(main())
