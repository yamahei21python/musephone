# 監査ラウンド8 — 最終確認（2026-12-21）

- 対象 HEAD: `1998878`（ラウンド8開始時）
- 前回: `docs/audit-round7.md`
- 目的: 最終監査（死コード整理・残ハザード・結合テスト・未検証一覧の正本化・docs/CI 最終化）
- 実機未検証の正本: 本文書 §5 の U1〜U16

## 0. サマリー

| 区分 | 内容 | 状態 |
|---|---|---|
| review7 追補 | R8-1 `queue_server` sweep 0行 UPDATE のトランザクション解放、R8-2 `.gitignore` に `state.json.lock` / `.state.*.tmp` | 修正済 |
| 死コード整理 | C1〜C7（未参照シンボル削除・`write_wav` 共有化・シム再エクスポート縮小） | 修正済 |
| 残ハザード | H1〜H5（body drain timeout、ping 記録順、EventLog 終端化、unit 0600、秘密判定仕様明記） | 修正済 |
| 結合テスト | T1〜T5（bridge↔wire↔audio_relay、store↔jobs↔orch、line_call.sh、relay↔poller、mock↔queue） | 追加済 |
| ランナー | `scripts/test_all.sh` 4 suite 並列化 | 実施済 |
| CI | `setup-python` / `setup-node` / secret check / ruff 0.15.11 / `test_all.sh` | 更新済 |
| 実機未検証 | U1〜U16 | 実機未検証（未検証のまま残す） |

テスト数（開始時 → ラウンド8後、実測）:
- musephone/common 149 → 149
- dedicated-phone/phone-bridge 33 → 33
- phone-call 499（skip 5）→ 519（skip 5）
- voice-system Python 53 → 63、client checks 88 → 88
- 合計 Python 734 → 764（skip 5）

## 1. review7 追補

| ID | 内容 | 状態 |
|---|---|---|
| R8-1 | `queue_server.py sweep_expired_leases` の0行 UPDATE で暗黙トランザクションが残り書き込みロックを保持 → `conn.rollback()` 追加。回帰テストは `test_python.py` | 修正済 |
| R8-2 | `.gitignore` に `state.json.lock` / `.state.*.tmp` を追加（`check_secrets.sh` の禁止ファイル名と整合） | 修正済 |

## 2. ラウンド8 修正ログ

### 2.1 死コード・重複整理（C1〜C7）

| ID | 内容 | 対象 | 状態 |
|---|---|---|---|
| C1 | 未参照 `STATES` 削除 | `phone-call/jobs.py` | 修正済 |
| C2 | 未参照 `CALL_STATE_RINGING` 削除 | `phone-call/android.py` | 修正済 |
| C3 | 未参照 `dump_nodes()` ラッパー削除 | `phone-call/line_dial_pi.py` | 修正済 |
| C4 | 未参照 `make_codec()` 削除（稼働箇所は `OpusCodec(bitrate=16000)` 明示） | `phone-call/codec.py` | 修正済 |
| C5 | `report.write_wav` に `rate=16000` を追加し、`mock_call` の独自実装を削除して共有化 | `phone-call/report.py`, `phone-call/mock_call.py` | 修正済 |
| C6 | 未参照再エクスポート `HOME_KEYEVENT` / `_adb` / `_adb_run` 削除（`UI_XML_PATH` はテスト参照のため残置） | `phone-call/android_control.py` | 修正済 |
| C7 | 未参照再エクスポート `PI_DEFAULT_HOST` / `PI_DEFAULT_USER`、`DEFAULT_PROXY_PORT` 削除 | `phone-call/pi_ssh.py`, `phone-call/link_direct.py` | 修正済 |

据え置き（削除しない判定）:
- `audio_relay.py` 本体・`BITRATE`: 本番 import は `wire.FrameChannel` 経由だが、`TcpReceiver` の stale drop / `MAX_FRAME_BYTES` / `TYPE_BYE` 終了を `test_all.py` が検証し、`decisions.md §11` / `§19` が残置を明記。
- `relay/relay.py` の `mask_fields` / `log_event` / `db`: 単体配備 `~/relay/` のため意図的複製。`test_python.py` が `mask_fields` の一致を検証。
- `call_state` 2実装（`android.py` と `call.py`）、`run_precheck` ラッパー（`pi_bridge.py` と `precheck.py`）、`r6_battery.py`（手動受入スクリプト）、`gemini_tts.write_wav`（`wav_lib` 薄ラッパ）、`wire.py` / `dsp.py` シム: 参照あり・互換維持のため据え置き。
- `line_dial_pi` の `tap` / `wait_for` / `find` / `find_contains` / `name_visible`: `main` 内使用のため残置。

### 2.2 残ハザード（H1〜H5）

| ID | 内容 | 対象 | 状態 |
|---|---|---|---|
| H1 | `relay` / `queue_server` の HTTP ハンドラに `timeout=10`。body drain 中の Timeout/OSError は 500 にせず接続 close（stalled body 回帰テスト2本） | `relay/relay.py`, `queue_server.py` | 修正済 |
| H2 | `PingTracker.note_ping` を `send_ctrl` 前に移動。送信例外時は新設 `discard_ping` で pending 除去（pong 受信済みなら減らさない）。テスト3本 | `phone-call/net_diag.py`, `phone-call/test_call.py` | 修正済 |
| H3 | `EventLog.close()` を終端化（冪等・close 後の emit は no-op・再オープンなし）。既存テスト1本は仕様変更として期待値反転（理由コメント付き） | `phone-call/event_log.py` | 修正済 |
| H4 | `install-service.sh` に `umask 077`。生成 unit は 0600、proxy 資格情報が出力されないことをテストで固定 | `voice-conversation/voice-system/install-service.sh` | 修正済 |
| H5 | 秘密キー判定規則（`_SECRET_SUFFIXES` の接尾辞一致）を docstring に明記。挙動不変＋回帰ケース追加 | `phone-call/event_log.py` | 修正済 |

### 2.3 結合テスト（T1〜T5）

| ID | ファイル | 本数 | 内容 |
|---|---|---|---|
| T1 | `phone-call/tests/test_integration_bridge_wire_audio.py` | 3 | `Link`↔`TcpReceiver` の PCM 順序、`TcpSender`↔`recv_loop` の終端、Bridge の auth fail-closed |
| T2 | `phone-call/tests/test_integration_store_jobs_orch.py` | 6 | 未承認→承認、2スレッド同時発信で1回のみ、実 `ConversationStageTracker` の failed/done、`Orchestrator` 属性契約 |
| T3 | `phone-call/tests/test_integration_line_call_sh.py` | 5 | 呼び出し順、env 未設定、verify 失敗で以降タップ0、hangup 残存検証 |
| T4 | `voice-conversation/voice-system/tests/test_integration_relay_poller.py` | 4 | relay↔vm_poller の job 連携、result 再pushなし、423 保留、acked purge / stopped ミラー |
| T5 | `voice-conversation/voice-system/tests/test_integration_mock_queue.py` | 2 | mock↔queue の prompt と customVocabulary、`/token/live` の 503/423 と `Retry-After` |

既知の乖離: queue payload の `instruction` は `gemini_live.build_system_prompt` に載らない（phone-call 側は未変更）。仕様判断は別途。

### 2.4 `scripts/test_all.sh` 並列化

- 4 suite（common / phone-bridge / phone-call / voice-system）をバックグラウンドで並列実行し、`wait` で各 PID の終了コードを回収。
- 出力は一時ディレクトリへ suite ごとに保存し、固定順（common → phone-bridge → phone-call → voice-system）でまとめて表示。
- 失敗 suite を集計して末尾に `FAILED suites:` を出し exit 1。`set -u` 維持。一時ディレクトリは trap で削除。
- 実行時間: 約17〜20秒 → 約15秒（ボトルネック voice-system 15秒）。

## 3. ゲート実測（ラウンド8後）

| ゲート | 結果 |
|---|---|
| `ruff check .` | All checks passed（ruff 0.15.11） |
| `sh scripts/check_secrets.sh` | exit 0 |
| `sh -n scripts/test_all.sh` | OK |
| `.github/workflows/test.yml` YAML parse | OK |
| `sh scripts/test_all.sh` | 全 suite PASS（common 149 / phone-bridge 33 / phone-call 519 skip 5 / voice Python 63 / client 88 checks） |

## 4. 残ハザード

- queue payload `instruction` と `build_system_prompt` の対応（T5 で乖離を確認、phone-call 側未変更）。
- round7 構造改革候補は継続: Live ライフサイクル単一状態機械、AudioProcessManager、サニタイザ単一化、SQLite contextmanager 統一、HTTP ボディ境界検証の共通化。
- 実機・実網依存は §5 の U1〜U16。すべて実機未検証。

## 5. 実機未検証一覧（正本 U1〜U16）

方針: 旧 U1〜U8 は ID 維持。U2 に旧 U7 の Live 計装を統合、旧 U7 は Pi 録音自己修復へ限定、U8 は voice client 実機到達・Live・`/diag` まで拡張。新規 U9〜U16 を追加。削除なし。全項目 **実機未検証**。

| ID | 項目 | 確認方法 | 必要環境 | 更新先 |
|---|---|---|---|---|
| U1 | oFono backend で実通話 SCO 出現 | 実発信後に `wpctl status` / `pactl list short sinks` / `btmon` / `journalctl -u bluetooth`。`sco-src` 出現と bridge recorder 起動確認 | Xperia + Pi（ofono + D-Bus policy 投入済み）+ 実回線 | `decisions.md §12`、本文書 U1 |
| U2 | 実回線 Live 再接続・goAway・audio_age | 実通話ログで `live_disconnected` / `live_goaway_reconnected` / `live_audio_age` / `live_audio_age_max` / `tcp_closed_without_close_frame` を確認。再接続前後の音声連続性確認 | VM + Pi + 実回線 + `GEMINI_API_KEY` + `HTTPS_PROXY` | `decisions.md §15` 未確認欄、本文書 U2 |
| U3 | 店舗実発信の音質・エコー・終了検出 | `store_call.py` 承認フローで実発信。`report.py` summary の `echo_correlation` / 終了理由 / 録音を確認 | 実回線 + 店舗 + VM + Pi | `decisions.md §12`、本文書 U3 |
| U4 | 音量目標6の実回線調整 | 実通話中に `volume_control.py get` / `set --target 6 --yes`。`dumpsys audio` と反響を確認。必要なら5/7へ段階調整 | 実通話中 Pi + Xperia ADB | `decisions.md §3` / `§12`、本文書 U4 |
| U5 | LINE 音声が BT SCO に乗るか | `LINE_FRIEND_NAME=... python3 line_call.py --approved`。SCO ノード出現・`recorder_eof`・watchdog timeout を確認 | Xperia LINE + Pi BT + VM | `decisions.md §16`、`phone-call/LINE-CALL.md` 未検証欄、本文書 U5 |
| U6 | 新パス配備 `~/musephone/...` | VM/Pi で `ls -d ~/musephone/phone-call ~/musephone/dedicated-phone/phone-bridge`、`systemctl --user status musephone-bridge`、`systemctl status phone-bridge`。unit の `WorkingDirectory` / `ExecStart` 確認 | VM/Pi 新規 clone 環境、systemd | `decisions.md §18` / `§20` / `§21`、`README.md`、本文書 U6 |
| U7 | Pi recorder EOF・自己修復 | 実通話中に recorder を落とす / BT 音声断。`recorder_eof` → `recorder_restarted`（最大3回）と通話継続確認 | Pi + SCO 音声デバイス | `decisions.md §15`、本文書 U7 |
| U8 | 経路C 実機ブラウザ: AudioWorklet / Live 到達 / `/diag` | Android Chrome で通話開始。relay/queue ログの `mic_start.mode`（worklet/scriptprocessor）・`client_live_close`・`POST /diag` 到達確認 | Xperia Chrome + 公開トンネル + relay/queue | `decisions.md §15`、`voice-system/README.md`、本文書 U8 |
| U9 | `state.json` flock・原子更新運用 | 実配備先 FS で 4 並列 `phone.py` 操作。`state.json` の `actions` 欠落なし、`.state.*.tmp` 残存なし、`state.json.lock` 0600。`test_phone.py` の並列テストはローカル済み | VM/Pi 実 FS（flock 有効、NFS 不可） | `decisions.md §22`、本文書 U9 |
| U10 | `AdbTarget` 自動再接続 | 実機/forwarder を落とし `phone.py shot` または `watchdog.py` 実行。`auto_reconnect` 1回、再接続後リトライ成功、`DEVICE_DOWN` 以外で再接続しないこと確認 | 実機 + forwarder + Pi/VM ADB | `decisions.md §17` / `§21`、本文書 U10 |
| U11 | `resolve_adb` 実機解決順 | 配備先で `PHONE_ADB` / `MUSEPHONE_PLATFORM_TOOLS` / 兄弟 `platform-tools/adb` / 旧 `~/workspace/...` / PATH の実解決確認。unit の `Environment=MUSEPHONE_PLATFORM_TOOLS` 確認 | VM/Pi 新パス配備、systemd | `decisions.md §21`、`dedicated-phone/phase05-runbook.md`、本文書 U11 |
| U12 | token 権限・配備 | `stat -c '%a %U:%G' .auth_token .gemini_key ~/.config/musephone/token ~/relay/.token`。relay `/setup/token/<hex>` が localhost かつ未設定時のみ有効、作成後 0600 確認 | VM / Pi / Xperia Termux | `decisions.md §10` / `§16`、`README.md` セキュリティ欄、本文書 U12 |
| U13 | `client.html` PTT 実機 | Android Chrome 経路Bで押下/スライド/キャンセル/長押し。マイク権限、`pointerdown/up/cancel`、16k録音、`/voice/utterance` 応答・フィラー確認 | Xperia Chrome + relay + queue + STT | `decisions.md` クライアント節、`voice-system/README.md`、本文書 U13 |
| U14 | SQLite 並行書込・ロック解放 | VM で `vm_poller` / worker / client 同時実行。`queue.db` で `database is locked` なし、sweep 0行 UPDATE 後に `in_transaction=0`、relay `BEGIN IMMEDIATE` 例外時 rollback。`test_python.py` の review7 テストはローカル済み | VM SQLite（WAL + busy_timeout） | `decisions.md §9`、本文書 U14 |
| U15 | PII・秘密マスク実ログ | 実通話後 `*-events.jsonl` / relay.log / queue journal を検査。電話番号末尾4桁以外、MAC、UUID、Bearer、`HTTPS_PROXY` 認証情報、token が無いこと確認 | 実通話・実ログ | `decisions.md §10` / `§12`、本文書 U15 |
| U16 | ping RTT/loss と `ss -ti` 実測 | 実通話 summary の `ping` / `tcp_stats` 確認。`note_ping` の呼び順は H2 で送信前へ修正済み。RTT 異常時は送信後記録へ再検討 | 実回線 + `ss` 利用可能 VM | `decisions.md §10`、本文書 U16 |

## 6. 参照注記

- `docs/audit-round6.md` / `docs/audit-round7.md` は当時の実測値・指摘一覧を保持する履歴文書。過去値は書き換えない。
- 最新のテスト件数・ゲート実測・実機未検証一覧は本文書を参照。
- `phone-call/docs/decisions.md §22` にラウンド6/7/8 の監査修正概要と参照を集約。
