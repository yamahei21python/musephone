# xperia-muse

常駐Android端末（Xperia）上のMuseアプリ（`com.facebook.aura`）へ、VMから
日本語テキストを送り、返信が全部返るまで待って受け取るためのサブシステム。

```
[VM] xperia_muse_input.py
  │  SSH (tailnet)
[Raspberry Pi] ── USB ADB ── [Xperia]
                               ├ Museアプリ (com.facebook.aura)
                               └ Muse Watch (常駐アプリ)
                                   ├ AccessibilityService → state.json
                                   └ NotificationListenerService → notifications.jsonl
```

## 仕組み

- **日本語入力**: `adb input text` はASCII専用で、ADBKeyboardはPlayプロテクトで
  ブロックされる。代わりに `ACTION_SEND` + `EXTRA_TEXT` インテントをMuseアプリへ
  送ると、入力欄にそのまま入る（コピペ相当）。
- **送信**: 送信ボタン（content-desc「メッセージを送信」）をUIツリーから探してタップ。
- **完了検知**: 送信後にホーム画面へ回し、Muse Watchが拾う会話通知
  （`aura_conversations` チャンネル）で返信到着を検知する。通知はアプリが前面だと
  抑制されるため、背景に回すのが要点。背景・画面消灯でも届く。
  あわせてAccessibilityServiceが画面状態（「生成を停止」ボタン、くるくる、
  返信テキスト）を `state.json` に書き出し、補助信号として使う。
- **中間報告の扱い**: サブエージェントを使うと「了解、調べてるよ。」のような
  中間報告のあと、沈黙を挟んで最終返信が来る。沈黙の長さは読めないため、
  中間報告らしい文面のときは安定待ちを90秒に延ばす。
- ポーリングはPi側で完結し、VMへ返るのは最終返信だけ（トークン節約）。

Muse Watchは権限なし・外部送信なし。監視対象はMuseアプリのみ。

## セットアップ

### 1. Muse Watchのビルドと導入

JDK 17 と Android SDK（platforms;android-34、build-tools;34.0.0）が必要。
Gradleは使わず aapt2 + javac + d8 + apksigner の手動ビルド。

```sh
cd muse-watch
ANDROID_TOOLCHAIN=<JDKとSDKのある場所> ./build.sh   # musewatch.apk ができる
adb install -r musewatch.apk
```

`ANDROID_TOOLCHAIN` 配下は `jdk/` と `sdk/` を想定。debug keystoreは
初回ビルド時に生成される（リポジトリには含めない）。

### 2. サービス有効化（adb経由）

```sh
# AccessibilityService
adb shell settings put secure enabled_accessibility_services \
  jp.yamahei.musewatch/jp.yamahei.musewatch.MuseWatchService
adb shell settings put secure accessibility_enabled 1

# NotificationListenerService（既存の値に追記すること）
CUR=$(adb shell settings get secure enabled_notification_listeners | tr -d '\r')
adb shell settings put secure enabled_notification_listeners \
  "$CUR:jp.yamahei.musewatch/jp.yamahei.musewatch.MuseNotificationListener"

# Museアプリの通知をONにする
adb shell pm grant com.facebook.aura android.permission.POST_NOTIFICATIONS
adb shell cmd appops set --uid com.facebook.aura POST_NOTIFICATION allow
```

### 3. 環境変数

| 変数 | 意味 |
|---|---|
| `XPERIA_PI_HOST` | Piのtailnetアドレス（必須） |
| `XPERIA_PI_USER` | PiのSSHユーザー（必須） |
| `XPERIA_SSH_KEY` | SSH鍵パス（既定 `~/.ssh/id_ed25519`） |
| `XPERIA_SSH_PROXY` | tailnetへ直接SSHできない環境向けプロキシ（任意） |

## 使い方

```sh
python3 xperia_muse_input.py "日本語の文章"              # 入力欄へ入れるだけ
python3 xperia_muse_input.py "文章" --send               # 入れて送信
python3 xperia_muse_input.py "文章" --wait-complete 300  # 送信し返信完了まで待つ
echo "文章" | python3 xperia_muse_input.py - --send      # stdinから
python3 xperia_muse_input.py --clear                     # 入力欄を空にする
python3 xperia_muse_input.py "文章" --dry-run            # 手順だけ表示
```

`--wait-complete` は `--stable SEC`（安定待ち秒数）、`--marker TEXT` /
`--auto-marker`（返信末尾マーカーで完了判定）も使える。ただしマーカーは
相手が付け忘れることがあるため既定にはしていない。

## 限界

- ロック画面では送信操作ができない。常駐運用では充電中の画面消灯無効化か
  ロックなしが安定する（返信検知自体はロック中でも通知で動く）。
- 中間報告から最終返信までの間隔は文面からの推測で、完全ではない。
- MuseアプリのUI文言（「生成を停止」「メッセージを送信」）に依存する。
