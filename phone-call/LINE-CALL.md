# LINE音声通話 発信手順（Xperia Ace III SOG08）

初回成功: 2026-12-20 23:40 JST。本人確認「かけれた！」。
用途: 通話料無料で会話テスト（数字認識・復唱・Live切断等）を回すための発信経路。
電話回線経路（SCO出現・音量キー等）の代替にはならない。

## 前提

- Xperia Ace III SOG08、画面解像度 720x1496（`adb shell wm size` で確認）。
- LINEはログイン済み。友だちに本人が2件表示される。
  発信先は**下の本人**（「新しく追加した友だち」表示のある上の方ではない）。
  同名が複数あるため、発信前に必ず上下どちらか本人確認を取ること。
  誤って他者へかけない。
- 操作はPi経由ADB。一連の動作はホーム画面で開始しホーム画面で終わる（恒常ルール）。
- 初回テストはBluetooth/AI音声接続なしの発信のみ。音声経路接続は次段階。
- 発信ガード（2026-12-20 追加）:
  - `line_call.py` は `--approved` 必須（無ければ exit 2、発信しない）。`approved=True` のハードコードは廃止。
  - 友だち名 `LINE_FRIEND_NAME`（VM環境変数、または `--friend NAME`）必須。未指定は発信前に exit 2。
  - `line_call.sh` は `LINE_FRIEND_NAME` 必須＋プロフィール名 verify。未設定なら発信しない。
  - VM → Pi の SSH リモートコマンドには `LINE_FRIEND_NAME=<quote> python3 ~/musephone/phone-call/line_dial_pi.py` の形で前置して渡す。

## 手順

1. ホーム画面に戻す。
2. LINEを起動し、「友だち」タブを開く。
   - スクショ: `xperia-now.png`（友だち画面、23:32撮影）
3. 下の本人（「新しく追加した友だち」でない方）の行をタップし、
   プロフィール画面を開く。
   - 参考座標: 友だち行タップは約 x=250, y=840（720x1496）。
     ただし友だち行の誤認で一度失敗し修正した経緯あり。
     座標固定に頼らず、タップ後はスクショ/UIダンプで
     プロフィール画面に遷移したことを確認してから次へ進む。
4. プロフィール画面下部の「音声通話」をタップする。
   タップ前にプロフィール画面に本人名が出ていることを確認（不一致なら中止）。
5. 確認ダイアログ「（本人名）と音声通話を開始しますか？」が出る。
   「開始」をタップする。
   - スクショ: `xperia-now2.png`（開始ダイアログ、23:40撮影）
   - 「開始」ボタン座標: 約 x=485, y=830（720x1496）。
     「キャンセル」は左側。押し間違えないこと。
6. 発信後画面をスクショで確認する（Pi `/tmp/xperia-call.png` に保存した実績）。
   通話画面（マイク/通話中/スピーカー/保留 のいずれか）を確認してから発信完了とする。
7. 通話終了後はホーム画面に戻す。

## ADBコマンド例（Pi上で実行）

```sh
adb shell wm size                       # 720x1496 確認
adb shell input tap 250 840             # 友だち行（要・遷移確認）
adb exec-out screencap -p > /tmp/xperia-step.png
adb shell input tap 485 830             # 開始ダイアログ「開始」
adb exec-out screencap -p > /tmp/xperia-call.png
```

スクショ取得はVM側へscpして目視確認する運用が確実
（`xperia-now.png` / `xperia-now2.png` はその実例）。

## 注意点

- 同名友だちが2件ある。上の「新しく追加した友だち」は発信先ではない。
  画面だけでは判別できない場合があるため、本人指定を毎回確認する。
- 友だち行のタップ位置を誤認すると別画面へ遷移する。
  各タップ後にスクショで画面遷移を検証してから次を押す。
- 「音声通話」タップだけでは発信されない。確認ダイアログの
  「開始」を押して初めて発信される。
- LINE通話の音声がBluetooth SCO経由でPiに取れるかは未検証
  （Android VoIP標準ではSCO想定）。AI音声接続時に確認する。
  乗らない場合はSCOノード未出現で watchdog timeout になる。実機確認待ち。
- 発信は本人の明示指示がある場合のみ。テストでも再発信は勝手にしない。
- 座標固定より UI 検証優先:
  - 友だち一致は `text`/`desc` 両方で照合。
  - プロフィール画面に本人名が出ていることを確認してから「音声通話」を押す（不一致なら return 1）。
  - 「開始」タップ後、通話画面（マイク / 通話中 / スピーカー / 保留 のいずれか）を確認してから `LINE_VOICE_CALL_TAPPED` を出力（出なければ return 1）。
  - `LINE_FRIEND_NAME` 空なら adb を叩かず return 2。
- hangup は LINE では `force-stop` 方式:
  - LINE VoIP は telephony の `mCallState` に乗らず `keyevent 6` も効かない。
  - Pi `Bridge.hangup()` は external 時に `android.hangup_line()` = `adb shell am force-stop jp.naver.line.android`。
  - `Bridge.ensure_hangup()` は external では `call_state` を見ずに `dialed` なら必ず hangup を呼ぶ。
  - `line_call.sh` の hangup も×タップ後に `adb shell am force-stop jp.naver.line.android` を追加。
- watchdog 2段階:
  - `arm_external` 時点の `ScoWatchdog.timeout_after` は 120秒（ADB UI操作を吸収）。
  - VM の external dial hook 成功後に `{"cmd": "external_dial_done"}` ctrl を送り、Pi は watchdog を `timeout_after=45.0` に再設定し `dial_at` を再スタート（SCOノード待ち45秒を dial 完了後から計測）。timing mark `external_dial_done`。
- 無応答・終了検知:
  - VM `Orchestrator` の `SilenceMonitor.no_answer_after` は external 時 180秒（発信UI完了後から計測、通常 90秒のまま）。
  - SCO ノードが一度出た後に消えたら、external では `gate_released` 前でも通話終了扱い（`external_call_ended_nodes_gone`）。応答前なら `failure_reason="external_ended_before_gate"`。

## 関連

- 経緯・判定は `docs/decisions.md` の §16（LINE通話経路の安全ガードと切断対策）の項。
- oFono D-Bus修正（HandsfreeAudioAgent登録許可）適用済み・dry-run成功も
  `docs/decisions.md` の「2026-12-20 oFono backend + D-Bus policy」の項に記録。

## スクリプト（2026-12-20 23:43 JST 作成、同日 安全ガード改訂）

対象: VM/Pi `<repo root>/phone-call/`（例: `~/musephone/phone-call/`）。実機での新パス配備は未検証。

### line_call.py（VM側・会話テスト付き発信の入口）

```sh
LINE_FRIEND_NAME="本人名" python3 line_call.py --approved
# または
python3 line_call.py --approved --friend "本人名"
```

- `--approved` 必須（無いと exit 2、発信しない）。`approved=True` ハードコードは廃止。
- `LINE_FRIEND_NAME`（VM環境変数）または `--friend NAME` 必須。未指定は発信前に exit 2。
- VM → Pi の SSH リモートコマンドに `LINE_FRIEND_NAME=<quote> python3 ~/musephone/phone-call/line_dial_pi.py` の形で前置して渡す。
- SSH オプションは `pi_ssh.ssh_base(timeout=25, strict=True, batch=True)`:
  `-i` は `MUSEPHONE_SSH_KEY`（既定 `~/.ssh/id_ed25519`）、`UserKnownHostsFile`、
  `StrictHostKeyChecking=no`、`BatchMode=yes`、`ConnectTimeout=25`。ProxyCommand は `MUSEPHONE_SSH_PROXY` で挿入。
  （`session_connect` 側は `timeout=20, strict=False, batch=False` で共通化前の条件）
- external dial hook 成功後に `{"cmd": "external_dial_done"}` ctrl を送る。

### line_dial_pi.py（Pi側・ADB UI操作）

- `LINE_FRIEND_NAME` 空なら adb を叩かず return 2。
- 友だち一致は `text`/`desc` 両方。プロフィール画面に本人名が出ていることを確認してから「音声通話」を押す（不一致なら return 1）。
- 「開始」タップ後、通話画面（マイク / 通話中 / スピーカー / 保留 のいずれか）を確認してから `LINE_VOICE_CALL_TAPPED` を出力（出なければ return 1）。

### android_control.py（Pi側・ADB UI共通＋CLI）

ホーム・UIダンプ/検証・タップ・スクショ・アプリ起動/停止を共通化。
`line_dial_pi.py` / `bt.py` / `android.py` / `line_call.sh` から利用。

```sh
python3 android_control.py home
python3 android_control.py shot /tmp/screen.png
python3 android_control.py dump                 # uiautomator XML
python3 android_control.py nodes                # ノードJSON
python3 android_control.py verify "友だち" [--timeout 5]
python3 android_control.py find "音声通話"
python3 android_control.py tap 250 840 [--wait 2]
python3 android_control.py keyevent 3
python3 android_control.py launch jp.naver.line.android [--wait 3]
python3 android_control.py force-stop jp.naver.line.android
python3 android_control.py start-activity android.settings.BLUETOOTH_SETTINGS
```

- `verify` は終了コード 0/1。`shot` は保存先パスを出力。失敗時は stderr＋exit 1。
- Pythonからは `home` / `dump_nodes` / `wait_for` / `tap_node` / `screenshot` / `launch_app` / `force_stop` / `send_keyevent` 等を呼ぶ。`adb_fn` 注入でテスト可能。

### line_call.sh（シェル一括操作）

```sh
LINE_FRIEND_NAME="本人名" ./line_call.sh call     # 発信（本人指示がある場合のみ）
LINE_FRIEND_NAME="本人名" ./line_call.sh hangup   # 終了してホームに戻す
```

- `set -eu`。`LINE_FRIEND_NAME` 必須＋プロフィール名 verify。未設定なら発信しない。
- ホーム→LINE→友だち→本人行→音声通話→開始 を一括実行。各ステップでスクショ保存（Pi `/tmp/line-call-steps/`）＋UIダンプ検証、失敗したらその場で止まる。
- 座標固定より UI 検証優先（テキスト/desc 一致＋本人名確認＋通話画面確認）。
- hangup は×タップ後に `am force-stop jp.naver.line.android` を追加（LINE VoIP は telephony の `mCallState` に乗らず `keyevent 6` も効かないため）。
- UI操作（`home`/`launch`/`shot`/`verify`/`tap`/`force-stop`）は同ディレクトリの `android_control.py` CLI を呼ぶ（`PYTHON` で python 指定可）。

### タイムアウト・終了検知（会話テスト時）

- watchdog 2段階: `arm_external` 時点 120秒（ADB UI操作を吸収）→ `external_dial_done` 受信で 45秒に再設定し `dial_at` 再スタート（SCOノード待ち45秒を dial 完了後から計測）。
- 無応答: external 時 `no_answer_after=180秒`（発信UI完了後から計測、通常 90秒）。
- SCO ノードが一度出た後に消えたら、external では `gate_released` 前でも通話終了扱い。応答前なら `failure_reason="external_ended_before_gate"`。
- 未検証: LINE 音声が Bluetooth SCO に乗るか（Android の VoIP ルート次第）。乗らない場合は SCOノード未出現で watchdog timeout。実機確認待ち。

## LINEゲート・発話検知 (2026-12-20 実測)

- `InputProcessor(profile="line")`: ゲート閾値60維持、必要数6/12。
  呼出メロディで誤解放せず、応答発話で解放する (電話用は8/12)。
- external発話活動RMS閾値は60 (電話用800)。LINE発話RMS最大約300のため。
- 無応答タイマーはUI発信完了後 (`external_dial_done`) から開始し上限180秒。
  nudge60秒、無音切断120秒 (電話用は45/75秒)。
