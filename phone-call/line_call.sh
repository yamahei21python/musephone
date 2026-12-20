#!/usr/bin/env bash
# LINE音声通話をホーム画面から一括発信する（Xperia Ace III SOG08、720x1496）
# 宛先: 友だち「下の本人」（新しく追加した友だちでない方）。同名2件のため座標固定。
# 使い方: LINE_FRIEND_NAME=<名前> ./line_call.sh call     # 発信する（本人指示がある場合のみ）
#         ./line_call.sh hangup   # 通話終了してホームに戻す
# 各ステップでスクショ保存＋UIダンプのキーワード検証。失敗したらそこで止まる。
set -eu
SHOT_DIR="${LINE_CALL_SHOT_DIR:-/tmp/line-call-steps}"
mkdir -p "$SHOT_DIR"
STEP=0

shot() { STEP=$((STEP+1)); adb exec-out screencap -p > "$SHOT_DIR/step${STEP}-$1.png"; }
ui_text() { adb shell uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; adb shell cat /sdcard/ui.xml; }
verify() { # verify <keyword> <label>
  if ui_text | grep -q "$1"; then echo "ok: $2"; else echo "NG: $2 (keyword: $1)"; shot "fail-$2"; exit 1; fi
}
tap() { adb shell input tap "$1" "$2"; sleep "${3:-2}"; }

case "${1:-}" in
  call)
    if [ -z "${LINE_FRIEND_NAME:-}" ]; then
      echo "LINE_FRIEND_NAME が必要" >&2
      exit 2
    fi
    START=$(date +%s)
    adb shell input keyevent 3; sleep 1                       # ホーム
    adb shell monkey -p jp.naver.line.android -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1; sleep 3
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
    adb shell am force-stop jp.naver.line.android             # 座標が外れても確実に終了
    adb shell input keyevent 3; sleep 1                       # ホーム
    shot home
    echo "通話終了してホームに戻しました"
    ;;
  *)
    echo "使い方: $0 call|hangup（callは本人指示がある場合のみ）"; exit 2;;
esac
