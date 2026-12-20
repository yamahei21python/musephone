#!/usr/bin/env python3
"""SCO音量の取得/設定の再利用モジュール + CLI。

低レベル操作は android.py (dumpsys パース・音量キー計画・キー送信) に置き、
本モジュールは「現在値取得→目標値へ合わせる→結果記録」の高レベル操作を
提供する。pi_bridge の通話中音量制御と手動運用はここを呼ぶ。

背景 (2026-12-20実測): settings書き換えは実音量に効かず、通話中の
音量キー (keyevent 24/25) だけが STREAM_BLUETOOTH_SCO を1回1段動かす。
目標値は反響対策で6 (下限1では相手音声が小さすぎて会話不成立、
15では反響あり。根拠は android.py のコメント)。

使い方 (Pi上、通話中に実行すること):
    python3 volume_control.py get [--json]
    python3 volume_control.py set --target 6 --yes
    python3 volume_control.py up --presses 1 --yes
    python3 volume_control.py down --presses 1 --yes
    python3 volume_control.py set --target 6 --dry-run

安全策:
- 状態を変える操作は --yes 必須。--dry-run 時は計画だけ表示。
- 通話外で音量キーを送ると MUSIC 音量が変わるだけなので、既定では
  call_state==2 (offhook) のときだけ実行し、それ以外は中止する。
  意図的に送る場合のみ --force。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import android


def sco_current_index(volumes):
    """volumes スナップショットから bt_sco 現在値を返す (android側へ委譲)。

    読めなければ None。
    """
    return android.sco_current_value(volumes)


class ScoVolumeControl:
    """SCO音量の高レベル操作。依存関数は注入可能 (モックテスト用)。"""

    def __init__(self, get_volumes=None, send_keys=None, sleep=time.sleep,
                 settle_s=0.5):
        self.get_volumes = get_volumes or android.android_audio_volumes
        self.send_keys = send_keys or android.send_volume_keys
        self.sleep = sleep
        self.settle_s = settle_s

    def get(self):
        """現在値スナップショット。current_index を添えて返す。"""
        volumes = self.get_volumes()
        return {"current_index": sco_current_index(volumes),
                "volumes": volumes}

    def plan(self, target=android.SCO_VOLUME_TARGET_INDEX, before=None):
        """目標値へ合わせるキー計画 [(keyevent, 回数), ...]。"""
        if before is None:
            before = self.get_volumes()
        return android.volume_key_plan(before, target=target)

    def set_target(self, target=android.SCO_VOLUME_TARGET_INDEX):
        """目標値へ合わせ、前後スナップショット付き結果 dict を返す。

        pi_bridge の volume_control 結果と同形 (sink は呼び出し側で付与)。
        """
        result = {"target_index": target}
        result["before"] = self.get_volumes()
        plan = android.volume_key_plan(result["before"], target=target)
        result["plan"] = plan
        result["presses"] = sum(n for _k, n in plan)
        result["keyevent_rcs"] = self.send_keys(plan)
        self.sleep(self.settle_s)  # AudioService反映待ち
        result["after_keyevent"] = self.get_volumes()
        result["current_index"] = sco_current_index(
            result["after_keyevent"])
        result["ok"] = result["current_index"] == target
        return result

    def step(self, direction, presses=1):
        """音量キーを presses 回送る (direction: 'up'/'down')。"""
        key = (android.VOLUME_UP_KEYEVENT if direction == "up"
               else android.VOLUME_DOWN_KEYEVENT)
        plan = [(key, presses)]
        rcs = self.send_keys(plan)
        self.sleep(self.settle_s)
        after = self.get_volumes()
        return {"action": direction, "plan": plan, "presses": presses,
                "keyevent_rcs": rcs, "after_keyevent": after,
                "current_index": sco_current_index(after)}


def main(argv=None, control=None, get_call_state=None):
    p = argparse.ArgumentParser(description="SCO音量の取得/設定")
    p.add_argument("command", choices=["get", "set", "up", "down"])
    p.add_argument("--target", type=int,
                   default=android.SCO_VOLUME_TARGET_INDEX,
                   help="set の目標値 (既定6)")
    p.add_argument("--presses", type=int, default=1,
                   help="up/down のキー回数 (既定1)")
    p.add_argument("--yes", action="store_true",
                   help="状態変更操作の実行承認")
    p.add_argument("--dry-run", action="store_true",
                   help="キーを送らず計画だけ表示")
    p.add_argument("--force", action="store_true",
                   help="通話外でも音量キーを送る (通常は不要)")
    p.add_argument("--json", action="store_true", help="JSONで出力")
    args = p.parse_args(argv)
    if not 0 <= args.target <= 15:
        print("--target は 0..15 で指定してください。", file=sys.stderr)
        return 2
    if args.presses < 0:
        print("--presses は 0 以上で指定してください。", file=sys.stderr)
        return 2
    ctl = control or ScoVolumeControl()
    call_state = get_call_state or android.call_state

    if args.command == "get":
        result = ctl.get()
    elif args.dry_run:
        if args.command == "set":
            plan = ctl.plan(target=args.target)
        else:
            key = (android.VOLUME_UP_KEYEVENT if args.command == "up"
                   else android.VOLUME_DOWN_KEYEVENT)
            plan = [(key, args.presses)]
        result = {"action": args.command, "dry_run": True, "plan": plan,
                  "detail": "no key sent"}
    elif not args.yes:
        print(f"{args.command} は音量を変更します。実行するには --yes、"
              "計画確認は --dry-run を付けてください。", file=sys.stderr)
        return 2
    elif not args.force and call_state() != android.CALL_STATE_OFFHOOK:
        print("通話中 (call_state=2) ではないため中止しました。"
              "通話外の音量キーは MUSIC 音量を変えるだけです。"
              "意図的なら --force。", file=sys.stderr)
        return 2
    elif args.command == "set":
        result = ctl.set_target(target=args.target)
    else:
        result = ctl.step(args.command, presses=args.presses)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, default=str))
    else:
        for k, v in result.items():
            print(f"{k}: {v}")
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
