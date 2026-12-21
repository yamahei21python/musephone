#!/usr/bin/env python3
"""XperiaのMuseアプリへ日本語テキストを流し込む (コピペ相当)。

方式 (2026-12-21実証): VMで文章を作り、Pi経由ADBで
ACTION_SEND + EXTRA_TEXT インテントを com.facebook.aura へ送ると
入力欄にそのまま入る。adb input text はASCII専用、ADBKeyboardは
Playプロテクトでブロックされるため、この方式が正解。

使い方:
  xperia_muse_input.py "日本語の文章"            # 入力欄へ入れるだけ (送信しない)
  xperia_muse_input.py "文章" --send             # 入れて送信ボタンまで押す
  xperia_muse_input.py "文章" --wait-complete 300 # 送信し、返信が全部返るまで待って表示
                                                  # (Pi側でポーリング、出力は返信のみ)
  echo "文章" | xperia_muse_input.py - --send    # stdinから
  xperia_muse_input.py "文章" --dry-run          # 実行せず手順だけ表示
  xperia_muse_input.py --clear                   # 入力欄を空にする

環境変数: XPERIA_PI_HOST / XPERIA_PI_USER / XPERIA_SSH_KEY / XPERIA_SSH_PROXY
"""
import argparse
import base64
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

# 接続先は環境変数で指定する (例: XPERIA_PI_HOST=<PI_TAILNET_IP>)
PI_HOST = os.environ.get("XPERIA_PI_HOST", "")
PI_USER = os.environ.get("XPERIA_PI_USER", "")
SSH_KEY = os.environ.get("XPERIA_SSH_KEY",
                         os.path.expanduser("~/.ssh/id_ed25519"))
# tailnetへ直接SSHできない環境向けの任意プロキシ (未設定なら直接接続)
SSH_PROXY = os.environ.get("XPERIA_SSH_PROXY", "")
MUSE_PACKAGE = "com.facebook.aura"
SEND_BUTTON_DESC = "メッセージを送信"


def ssh(remote_cmd, timeout=90, stdin=None):
    """PiへSSHしてコマンド実行。stdoutを返す。失敗時は例外。"""
    if not PI_HOST or not PI_USER:
        raise RuntimeError(
            "XPERIA_PI_HOST / XPERIA_PI_USER を環境変数で指定してください")
    cmd = ["ssh", "-o", "ConnectTimeout=20"]
    if SSH_PROXY:
        cmd += ["-o", f"ProxyCommand={SSH_PROXY} %h %p"]
    cmd += ["-i", SSH_KEY, f"{PI_USER}@{PI_HOST}", remote_cmd]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       input=stdin)
    if r.returncode != 0:
        raise RuntimeError(
            f"ssh失敗 rc={r.returncode}: {r.stderr.strip()[-300:]}")
    return r.stdout


def dump_ui():
    """XperiaのUIツリーを取得してノード一覧を返す。"""
    out = ssh(
        "adb shell uiautomator dump /sdcard/window_dump.xml >/dev/null 2>&1; "
        "adb exec-out cat /sdcard/window_dump.xml")
    start = out.find("<?xml")
    if start < 0:
        raise RuntimeError("UIダンプ取得失敗")
    root = ET.fromstring(out[start:])
    return list(root.iter("node"))


def node_center(bounds):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def fill_text(text):
    """SENDインテントで入力欄へテキストを入れる (既存内容は置換される)。"""
    b64 = base64.b64encode(text.encode()).decode()
    ssh(
        f"TEXT=$(echo {b64} | base64 -d); "
        f"adb shell \"am start -a android.intent.action.SEND -t text/plain "
        f"-p {MUSE_PACKAGE} --es android.intent.extra.TEXT '$TEXT'\" "
        f">/dev/null; sleep 3")


def verify_filled(text):
    """入力欄の内容が期待通りか確認し、送信ボタンの座標を返す。"""
    nodes = dump_ui()
    edit = next((n for n in nodes if "EditText" in n.get("class", "")), None)
    actual = edit.get("text") if edit is not None else None
    if actual != text:
        raise RuntimeError(f"入力欄の内容が不一致: {actual!r} != {text!r}")
    btn = next((n for n in nodes
                if n.get("content-desc") == SEND_BUTTON_DESC), None)
    return node_center(btn.get("bounds")) if btn is not None else None


def visible_texts(nodes):
    items = []
    for n in nodes:
        t = (n.get("text") or "").strip()
        m = re.match(r"\[(\d+),(\d+)\]", n.get("bounds", "") or "")
        if t and m:
            items.append((int(m.group(2)), t))
    return [t for _, t in sorted(items)]


# Pi側で実行する完了検知ポーラー。生成中は「生成を停止」ボタンが出る
# (2026-12-21実測)。サブエージェント等の複数フェーズでは一度消えて再出現
# するため、ボタン不在+テキスト不変がstable秒続いたら完了と判定する。
# ポーリングはPi内で完結し、SSHは1本、出力は最終返信のJSONのみ。
REMOTE_WAIT = r"""
import base64, json, re, subprocess, sys, time
from collections import Counter
import xml.etree.ElementTree as ET
x, y, sent_b64, timeout, stable, marker_b64 = sys.argv[1:7]
marker = "" if marker_b64 == "-" else base64.b64decode(marker_b64).decode()
sent = base64.b64decode(sent_b64).decode()
timeout, stable = float(timeout), float(stable)

STATE_PATH = "/sdcard/Android/data/jp.yamahei.musewatch/files/state.json"

def dump():
    subprocess.run("adb shell uiautomator dump /sdcard/window_dump.xml "
                   ">/dev/null 2>&1", shell=True)
    out = subprocess.run("adb exec-out cat /sdcard/window_dump.xml",
                         shell=True, capture_output=True, text=True).stdout
    return list(ET.fromstring(out[out.find("<?xml"):]).iter("node"))

def watch_state():
    # Muse Watchアプリのstate.jsonを読む。無ければNone。
    out = subprocess.run(f"adb shell cat {STATE_PATH}",
                         shell=True, capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except Exception:
        return None

def texts(nodes):
    items = []
    for n in nodes:
        t = (n.get("text") or "").strip()
        m = re.match(r"\[(\d+),(\d+)\]", n.get("bounds", "") or "")
        if t and m:
            items.append((int(m.group(2)), t))
    return [t for _, t in sorted(items)]

def notif_texts():
    out = subprocess.run(
        "adb shell cat /sdcard/Android/data/jp.yamahei.musewatch/files/"
        "notifications.jsonl 2>/dev/null",
        shell=True, capture_output=True, text=True).stdout
    res = []
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("channel") == "aura_conversations" and d.get("text"):
            res.append(d["text"])
    return res

_ws = watch_state()
baseline = Counter(_ws["texts"]) if _ws else Counter(texts(dump()))
notif_base = len(notif_texts())
subprocess.run(f"adb shell input tap {x} {y}", shell=True)
time.sleep(1)
# 通知は前面だと抑制されるためホームへ回す (2026-12-21実測で通知取得成功)
subprocess.run("adb shell input keyevent HOME", shell=True)
t0 = time.time()
last_sig, last_change = None, time.time()
stop_since = None      # 生成を停止ボタンが消えた時刻
phases, was_generating = 0, False
reply = []
while time.time() - t0 < timeout:
    time.sleep(2)
    ws = watch_state()
    if ws is not None:
        descs = set(ws.get("descs", []))
        generating = bool(ws.get("generating") or ws.get("spinner"))
        nodes = None
    else:
        nodes = dump()
        descs = {n.get("content-desc") or "" for n in nodes}
    # くるくる: アバター位置に90x90の空Viewが3枚重なる (2026-12-21実測)。
    # サブエージェント作業中など「生成を停止」が無い間も出る想定。
    from collections import defaultdict
    rows = defaultdict(int)
    for n in (nodes or []):
        mm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                      n.get("bounds", "") or "")
        if mm and not (n.get("content-desc") or "") \
                and not (n.get("text") or ""):
            x1, y1, x2, y2 = map(int, mm.groups())
            if x2 - x1 == 90 and y2 - y1 == 90 and x1 < 200 and y1 > 200:
                rows[y1] += 1
    if nodes is not None:
        spinner = any(c >= 3 for c in rows.values())
        generating = "生成を停止" in descs or spinner
    nt = notif_texts()[notif_base:]
    if nt:
        generating = False  # 通知到着後はstate.jsonが古いまま固まるため
    if generating and not was_generating:
        phases += 1
    was_generating = generating
    if generating:
        stop_since = None
    elif stop_since is None:
        stop_since = time.time()
    # baselineはCounter: 前回と同じ文面の返信でも件数差で新規と判定できる
    cur_texts = ws["texts"] if ws is not None else texts(nodes)
    excess = Counter(cur_texts) - baseline
    reply = [t for t in cur_texts
             if excess[t] > 0 and t != sent and t != "メッセージ"
             and not re.fullmatch(r"[\d: 午前午後]+", t)]
    # 重複表示分は1件に畳む
    reply = list(dict.fromkeys(reply))
    # 通知経由の返信があればそちらを正とする (背景でも届く)
    if nt:
        reply = list(dict.fromkeys(nt))
    sig = tuple(reply)
    if sig != last_sig:
        last_sig, last_change = sig, time.time()
    # 承認・許可待ちカードが出たら完了ではなく要対応として返す
    if any(any(k in d for k in ("承認", "許可", "拒否")) for d in descs):
        print(json.dumps({"state": "needs_attention", "reply": reply,
                          "phases": phases,
                          "elapsed": round(time.time() - t0)},
                         ensure_ascii=False))
        sys.exit(0)
    # 完了: 返信あり + 生成停止ボタンがstable秒不在 + テキストstable秒不変
    # (サブエージェント等の複数フェーズでは停止ボタンが一度消えて再出現する
    #  ため、不在が続くことを条件にする。2026-12-21実測: フェーズ間隔約4.5秒)
    # 中間報告らしい返信 (了解、調べてるよ 等) は安定待ちを延ばす。
    # サブエージェント作業中はUIが完全に待機状態になるため。
    need = stable
    if reply and re.search(r"(調べて|確認し|待って|やって|進め|見てる|探し)",
                           reply[-1]) and len(reply[-1]) < 40:
        need = max(stable, 90)
    if marker:
        need = 3  # マーカーが来れば短い安定で完了
    if (reply and not generating and stop_since
            and time.time() - stop_since >= need
            and time.time() - last_change >= need
            and (not marker or any(marker in t for t in reply))):
        print(json.dumps({"state": "complete", "reply": reply,
                          "phases": phases,
                          "elapsed": round(time.time() - t0)},
                         ensure_ascii=False))
        sys.exit(0)
print(json.dumps({"state": "timeout", "reply": reply, "phases": phases},
                 ensure_ascii=False))
sys.exit(1)
"""


def wait_complete(center, text, timeout, stable=10, marker=''):
    """送信タップから返信完了までPi側で待ち、結果dictを返す。

    ポーラーはPi側でdetach実行し結果をファイルに書く。SSHは起動1回+
    結果確認の短い呼び出しのみで、回線断(broken pipe)でも再試行できる。
    """
    import json
    b64 = base64.b64encode(text.encode()).decode()
    marker_b64 = base64.b64encode(marker.encode()).decode() or "-"
    tag = f"{int(time.time())}_{os.getpid()}"
    result_path = f"/tmp/xmi_result_{tag}.json"
    ssh(f"cat > /tmp/xmi_wait.py; "
        f"nohup python3 /tmp/xmi_wait.py {center[0]} {center[1]} {b64} "
        f"{timeout} {stable} {marker_b64} > {result_path} 2>/tmp/xmi_err.log & echo ok",
        stdin=REMOTE_WAIT)
    deadline = time.time() + timeout + 30
    while time.time() < deadline:
        time.sleep(10)
        try:
            out = ssh(f"cat {result_path} 2>/dev/null", timeout=40)
        except Exception:
            continue  # 回線断は再試行。ポーラーはPi側で生きている
        if out.strip():
            result = json.loads(out.strip().splitlines()[-1])
            if result.get("state") == "timeout":
                raise RuntimeError(
                    f"完了検知タイムアウト({timeout}秒) "
                    f"途中経過: {result['reply']}")
            return result
    raise RuntimeError(f"完了検知タイムアウト({timeout}秒) 結果ファイルなし")

def main():
    p = argparse.ArgumentParser(description="Xperia Museへ日本語入力")
    p.add_argument("text", nargs="?", default="",
                   help="入力する文章 ('-'でstdin)")
    p.add_argument("--clear", action="store_true", help="入力欄を空にする")
    p.add_argument("--send", action="store_true", help="送信ボタンまで押す")
    p.add_argument("--wait-complete", "--wait-reply", type=int, metavar="SEC",
                   dest="wait_complete",
                   help="送信し、返信が全部返るまで最大SEC秒待って表示")
    p.add_argument("--marker", default="",
                   help="この文字列を含む返信が来るまで完了としない")
    p.add_argument("--auto-marker", action="store_true",
                   help="文章末尾に完了マーカー指示を付け、【完了】を待つ")
    p.add_argument("--stable", type=int, default=10, metavar="SEC",
                   help="生成停止ボタン不在+テキスト不変がSEC秒続けば完了 (既定10)")
    p.add_argument("--dry-run", action="store_true", help="実行せず手順を表示")
    args = p.parse_args()

    if args.clear:
        try:
            nodes = dump_ui()
            edit = next((n for n in nodes
                         if "EditText" in n.get("class", "")), None)
            center = node_center(edit.get("bounds")) if edit is not None else None
            if center is None:
                raise RuntimeError("入力欄が見つからない")
            # タップして全選択 (Ctrl+A) → 削除
            ssh(f"adb shell input tap {center[0]} {center[1]}; sleep 1; "
                f"adb shell input keycombination 113 29; sleep 1; "
                f"adb shell input keyevent 67; sleep 1")
            nodes = dump_ui()
            edit = next((n for n in nodes
                         if "EditText" in n.get("class", "")), None)
            actual = edit.get("text") if edit is not None else None
            if actual:
                raise RuntimeError(f"消去できていない: {actual!r}")
            print("入力欄クリアOK")
            return 0
        except Exception as e:
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
            return 1

    text = sys.stdin.read().strip() if args.text == "-" else args.text
    if args.auto_marker and text:
        args.marker = "【完了】"
        text = text + "（最後に【完了】と書いて）"
    if not text:
        print("ERROR: 文章が空", file=sys.stderr)
        return 2
    do_send = args.send or args.wait_complete is not None

    if args.dry_run:
        print(f"[dry-run] Pi({PI_USER}@{PI_HOST})経由ADBで "
              f"{MUSE_PACKAGE} へSENDインテント: {text!r}")
        print(f"[dry-run] 送信: {'する' if do_send else 'しない'}"
              + (f" / 完了待ち最大{args.wait_complete}秒"
                 if args.wait_complete else ""))
        return 0

    try:
        fill_text(text)
        center = verify_filled(text)
        print(f"入力OK: {text}")
        if not do_send:
            print("(送信していません。--sendで送信)")
            return 0
        if center is None:
            raise RuntimeError("送信ボタンが見つからない")
        if not args.wait_complete:
            ssh(f"adb shell input tap {center[0]} {center[1]}")
            print("送信OK")
            return 0
        result = wait_complete(center, text, args.wait_complete,
                               stable=args.stable, marker=args.marker)
        print(f"送信OK / {result['state']} {result['elapsed']}秒 "
              f"(生成{result['phases']}フェーズ)")
        for t in result["reply"]:
            print(f"返信: {t}")
        return 0
    except Exception as e:
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
