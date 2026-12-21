#!/usr/bin/env python3
"""phone-call: ADB経由の発信制御 (Phase 1)

安全策:
- 既定は dry-run。実発信には --execute と --approved の両方が必須。
- 番号は日本の電話番号形式のみ許可。
- watch は通話時間上限 (既定300秒) で自動切断する (AUTO-STOP)。

使い方:
  call.py status
  call.py dial 06-XXXX-XXXX            # dry-run (コマンド表示のみ)
  call.py dial 06-XXXX-XXXX --execute --approved
  call.py hangup [--execute]
  call.py dtmf 1 [--execute]
  call.py watch [--max-seconds 300] [--execute]
"""
import argparse
import re
import subprocess
import sys
import time

JP_NUMBER = re.compile(r"^0\d{9,10}$")
CALL_STATES = {0: "idle", 1: "ringing", 2: "offhook"}
MAX_NONE_STREAK = 5
WATCH_GRACE_S = 60


def normalize(number: str) -> str:
    digits = re.sub(r"[\s\-()]", "", number)
    if digits.startswith("+81"):
        digits = "0" + digits[3:]
    return digits


def adb_cmd(serial, *args):
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    return cmd + list(args)


def run(cmd, dry_run):
    print("+", " ".join(cmd))
    if dry_run:
        return ""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"adb実行失敗: {e}", file=sys.stderr)
        return ""
    if out.returncode != 0:
        print(out.stderr.strip(), file=sys.stderr)
    return out.stdout


def shell(serial, *args, dry_run=False):
    return run(adb_cmd(serial, "shell", *args), dry_run)


def call_state(serial):
    """dumpsys telephony.registry から mCallState を読む。取得不可なら None。"""
    out = run(adb_cmd(serial, "shell", "dumpsys", "telephony.registry"), False)
    m = re.search(r"mCallState=(\d+)", out)
    return int(m.group(1)) if m else None


def cmd_status(args):
    out = run(adb_cmd(args.serial, "devices"), False)
    print(out.strip())
    state = call_state(args.serial)
    print("call_state:", CALL_STATES.get(state, state))


def cmd_dial(args):
    number = normalize(args.number)
    if not JP_NUMBER.match(number):
        sys.exit(f"日本の電話番号として不正: {args.number}")
    dry = not (args.execute and args.approved)
    if args.execute and not args.approved:
        sys.exit("実発信には --approved（本人の発信前承認）が必須")
    if dry:
        print("[dry-run] 実発信しません")
    shell(args.serial, "am", "start", "-a", "android.intent.action.CALL",
          "-d", f"tel:{number}", dry_run=dry)


def cmd_hangup(args):
    # KEYCODE_ENDCALL=6。効かない端末向けに telecom の代替は Phase 2 で検証。
    shell(args.serial, "input", "keyevent", "6", dry_run=not args.execute)


def cmd_dtmf(args):
    if not re.fullmatch(r"[0-9*#]", args.digit):
        sys.exit("DTMFは 0-9 * # の1文字のみ")
    keycode = {"*": 17, "#": 18}.get(args.digit, 7 + int(args.digit) if args.digit.isdigit() else None)
    # KEYCODE_0=7 ... KEYCODE_9=16, STAR=17, POUND=18
    shell(args.serial, "input", "keyevent", str(keycode), dry_run=not args.execute)


def cmd_watch(args):
    """通話状態を監視し、上限超過で切断。dry-runでは1回だけ状態表示。"""
    if not args.execute:
        state = call_state(args.serial)
        print(f"[dry-run] call_state={CALL_STATES.get(state, state)} "
              f"max_seconds={args.max_seconds}（監視・切断はしません）")
        return
    start = None
    watch_start = time.time()
    hard_deadline = watch_start + max(args.max_seconds, 0) + WATCH_GRACE_S
    none_streak = 0
    while True:
        state = call_state(args.serial)
        print(time.strftime("%H:%M:%S"), CALL_STATES.get(state, state), flush=True)
        if state is None:
            none_streak += 1
            if none_streak >= MAX_NONE_STREAK:
                print(f"状態取得失敗が{none_streak}回連続のため監視終了",
                      flush=True)
                return
        else:
            none_streak = 0
        if state == 2 and start is None:
            start = time.time()
        if state == 0 and start is not None:
            print("通話終了")
            return
        if start is not None and time.time() - start > args.max_seconds:
            print(f"AUTO-STOP: {args.max_seconds}秒超過のため切断")
            cmd_hangup(args)
            return
        if time.time() > hard_deadline:
            print("AUTO-STOP: 監視の絶対上限超過のため切断", flush=True)
            cmd_hangup(args)
            return
        time.sleep(2)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--serial", help="adbデバイスシリアル（省略時は既定）")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    d = sub.add_parser("dial")
    d.add_argument("number")
    d.add_argument("--execute", action="store_true")
    d.add_argument("--approved", action="store_true", help="本人が番号・用件を承認済み")
    h = sub.add_parser("hangup")
    h.add_argument("--execute", action="store_true")
    t = sub.add_parser("dtmf")
    t.add_argument("digit")
    t.add_argument("--execute", action="store_true")
    w = sub.add_parser("watch")
    w.add_argument("--max-seconds", type=int, default=300)
    w.add_argument("--execute", action="store_true")
    args = p.parse_args()
    {"status": cmd_status, "dial": cmd_dial, "hangup": cmd_hangup,
     "dtmf": cmd_dtmf, "watch": cmd_watch}[args.cmd](args)


if __name__ == "__main__":
    main()
