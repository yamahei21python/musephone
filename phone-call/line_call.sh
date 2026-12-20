#!/usr/bin/env bash
# LINE音声通話をホーム画面から一括発信する（Xperia Ace III SOG08、720x1496）
# 宛先: 友だち「下の本人」（新しく追加した友だちでない方）。同名2件のため座標固定。
# 使い方: LINE_FRIEND_NAME=<名前> ./line_call.sh call     # 発信する（本人指示がある場合のみ）
#         ./line_call.sh hangup   # 通話終了してホームに戻す
# 各ステップでスクショ保存＋UIダンプのキーワード検証。失敗したらそこで止まる。
# UI操作は android_control.py (CLI) に集約し、このシェルは手順のみを持つ。
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY="${PYTHON:-python3}"
CTL="$DIR/android_control.py"
SHOT_DIR="${LINE_CALL_SHOT_DIR:-/tmp/line-call-steps}"
mkdir -p "$SHOT_DIR"
STEP=0

VERIFY_TIMEOUT="${LINE_CALL_VERIFY_TIMEOUT:-5}"

ctl() { "$PY" "$CTL" "$@"; }
shot() { STEP=$((STEP+1)); ctl shot "$SHOT_DIR/step${STEP}-$1.png" >/dev/null; }
verify() { # verify <keyword> <label> [timeout秒]
  local t="${3:-$VERIFY_TIMEOUT}"
  if ctl verify "$1" --timeout "$t" >/dev/null 2>&1; then echo "ok: $2"; else echo "NG: $2 (keyword: $1)"; shot "fail-$2"; exit 1; fi
}
tap() { ctl tap "$1" "$2" --wait "${3:-2}" >/dev/null; }

case "${1:-}" in
  call)
    if [ -z "${LINE_FRIEND_NAME:-}" ]; then
      echo "LINE_FRIEND_NAME が必要" >&2
      exit 2
    fi
    START=$(date +%s)
    ctl home --wait 1 >/dev/null
    ctl launch jp.naver.line.android --wait 3 >/dev/null
    shot friends; verify "友だち" "LINE友だち画面"
    tap 250 840 2                                             # 下の本人
    shot profile; verify "音声通話" "プロフィール画面"
    verify "$LINE_FRIEND_NAME" "本人確認"                      # 間違った友だちなら押す前に止まる
    tap 288 1205 2                                            # 音声通話
    shot dialog; verify "音声通話を開始しますか" "開始ダイアログ"
    tap 485 830 3                                             # 開始
    shot calling; verify "マイクを" "通話画面"
    echo "発信完了: $(( $(date +%s) - START ))秒、スクショ: $SHOT_DIR"
    ;;
  hangup)
    tap 360 1265 2                                            # 赤い×ボタン
    ctl force-stop jp.naver.line.android >/dev/null           # 座標が外れても確実に終了
    ctl home --wait 1 >/dev/null
    shot home
    if ctl verify "マイクを" --timeout 1 >/dev/null 2>&1; then
      echo "NG: 通話画面が残存 (マイクを 表示中)"; shot "fail-hangup"; exit 1
    fi
    echo "通話終了してホームに戻りました"
    ;;
  *)
    echo "使い方: $0 call|hangup（callは本人指示がある場合のみ）"; exit 2;;
esac
