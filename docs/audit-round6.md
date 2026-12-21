# 監査ラウンド6 — 静的/純関数

> 履歴文書（当時の実測値）。最新の実機未検証一覧は `docs/audit-round8.md`。

- 実施日: 2026-12-21
- 対象 HEAD: `01a2e56`（監査開始時）→ 修正コミットは本文末尾
- 担当: 6-1〜6-5（探索5体 + 修正5体）
- 前提: ラウンド5の残ハザード一覧

## 0. サマリー

| 重大度 | 発見 | 修正 | 報告のみ |
|---|---|---|---|
| P1 | 1 | 1 | 0 |
| P2 | 21 | 21 | 0 |
| P3 | 28 | 28 | 0 |
| 合計 | 50 | 50 | 0 |

テスト数（前 → 後）: phone-call 373 → 436、musephone/common 120 → 138、
voice-system Python 28 → 39、phone-bridge 31 → 31、client 68 checks。
skip は 5 のまま（既知: 録音 fixture 4 + 実網 1）。

## 1. 探索範囲（重複なし）

| 体 | 担当ファイル群 | 重点 |
|---|---|---|
| 6-1 | `musephone/common/*` + phone-call シム | 純関数境界、状態機械、死コード、握り潰し |
| 6-2 | `test_call` / `gemini_live` / `audio_input` 等 | Live 状態機械、再接続、ゲート/AGC |
| 6-3 | `pi_bridge` / `bt` / `android` / `precheck` 等 | 例外、音量、SCO、認証 |
| 6-4 | `metrics` / `observability` / `store_call` 等 | 数値、regex、承認ガード、PII |
| 6-5 | dedicated-phone / voice-system / シェル | fail-closed、秘密、DB、シェル安全 |

## 2. 手法優先順位

1. 純関数の境界/例外/型 2. 分岐到達性・状態機械 3. 死コード・重複
4. noqa/except 握り潰し 5. secret/PII 出力経路 6. doc drift

## 3. 判定基準

- 修正可: ローカル再現可・契約明確・既存テストと矛盾なし。回帰テスト必須。
- 報告のみ: 実機/実回線依存、仕様値の判断、大規模構造変更、端末/環境依存。
- 実測チューニング値と decisions.md 記録済みの意図的挙動は変更しない。

## 4. 指摘一覧

| ID | 重大度 | ファイル | 内容 | 状態 |
|---|---|---|---|---|
| R6-5-01 | P1 | queue_server.py | 空 `.auth_token` で `Bearer ` 1ヘッダが認証通過 | 修正済 |
| R6-1-01 | P2 | framing.py | `send`/`send_batch` の seq 採番がロック外で重複し得る | 修正済 |
| R6-1-02 | P2 | adb.py | `escape_input_text` が改行・タブ・`%` 未処理 | 修正済 |
| R6-1-03 | P2 | tunnel.py | CONNECT 中の例外で socket 未 close | 修正済 |
| R6-2-01 | P2 | test_call.py | 再接続時に `_pre_gate_ai_suppressed` 未リセット | 修正済 |
| R6-2-02 | P2 | test_call.py | goAway 再接続中の切断で通常再接続が枯渇→通話終了 | 修正済 |
| R6-2-03 | P2 | test_call.py | 正常終了経路で再接続スレッドが起動し得る | 修正済 |
| R6-2-04 | P2 | audio_input.py | ゲート解放後の全ゼロ PCM を Live へ送信 | 修正済 |
| R6-3-01 | P2 | pi_bridge.py | recorder 再起動失敗後も `rec_source` 残存 | 修正済 |
| R6-3-02 | P2 | pi_bridge.py | player 例外後に `play_sink` 残存 | 修正済 |
| R6-3-03 | P2 | precheck.py | 通話中でも BT profile を切替 | 修正済 |
| R6-3-04 | P2 | pi_bridge.py | 非ASCII token で `compare_digest` が TypeError | 修正済 |
| R6-4-01 | P2 | observability.py | 通話時間の単位推定が epoch 秒で破綻 | 修正済 |
| R6-4-02 | P2 | observability.py | MAC・電話番号が summary へ流出 | 修正済 |
| R6-4-03 | P2 | event_log.py | `sanitize` が区切り電話・cookie 等を漏洩 | 修正済 |
| R6-4-04 | P2 | echo_metrics.py | 負の遅延を評価できず相関を取こぼす | 修正済 |
| R6-4-05 | P2 | store_call.py | `talking` 後の例外で状態固定 | 修正済 |
| R6-5-02 | P2 | queue_server.py | 401 時の未読ボディで keep-alive desync | 修正済 |
| R6-5-03 | P2 | relay/relay.py | 同上 | 修正済 |
| R6-5-04 | P2 | relay/relay.py | `mask_fields` が nested を平文出力 | 修正済 |
| R6-5-05 | P2 | relay/relay.py | token RMW が非トランザクション | 修正済 |
| R6-5-06 | P2 | pub/setup.sh | `curl -O` が 404 本文を配置 | 修正済 |
| R6-1-04〜10 | P3 | common/phone-call | unquote 非対称の明記、recv_loop OSError、空 tone、不正ポート、TYPE_BYE、XML unescape、dither 共有状態 | 修正済 |
| R6-2-05〜10 | P3 | Live/音声 | setup 二重計上、PONG 処理、nudge 文言、語彙/doc drift、TimeoutExpired、送信順序 | 修正済 |
| R6-3-05〜10 | P3 | bridge/BT | btmon/Opus 解放、音量計画、TcpReceiver、mask_mac、再起動ロック | 修正済 |
| R6-4-06〜10 | P3 | 観測/ジョブ | CLI 例外、RMS 平均、report sanitize、無音スレッド、パス quote | 修正済 |
| R6-5-07〜10 | P3 | 他サブシステム | `.token` 検出、条件付き UPDATE、backoff、doc drift | 修正済 |

## 5. 修正ログ

- commit: 本文書と同じコミット
- 回帰テストは各指摘の担当モジュールの `tests/` へ追加（既存テストは削除・弱体化なし）
- ゲート: `ruff check .` 0 / `sh scripts/check_secrets.sh` exit 0 /
  `sh scripts/test_all.sh` 全 suite PASS / `compileall` OK / `bash -n` OK
- レビュー追補 (監査修正コミットのレビューで発見): `queue_server.py` / `relay.py` の
  認証も非ASCII `Authorization` ヘッダで `compare_digest` が TypeError → 500 に
  なっていたため bytes 比較へ統一。回帰テスト2件を追加
  (voice-system Python 39 → 41)。

## 6. 残ハザード（次ラウンドへ）

- 構造改革候補: Live セッションライフサイクルの単一状態機械化、音声送信前加工ラッパ、
  HTTP ボディ処理の共通化、`mask_fields`/`log_event`/`db` の単一ソース化、
  ジョブ実行ライフサイクルの原子化、秘密/PII 出口の共通サニタイザ。
- ラウンド7（並行/リソース/例外/秘密）で再訪する。

## 7. 実機未検証一覧（引き継ぎ）

| ID | 項目 | 確認方法 |
|---|---|---|
| U1 | oFono backend で実通話 SCO 出現 | 実機通話 + SCO ノード確認 |
| U2 | 実回線 Live 再接続 | 実網テスト (`MUSEPHONE_LIVE_TEST=1`) |
| U3 | 店舗実発信の音質/エコー/終了検出 | 実発信 |
| U4 | 音量目標6の実回線調整 | 実通話 |
| U5 | LINE 音声が BT SCO に乗るか | 実機 LINE 通話 |
| U6 | 新パス配備 `~/musephone/phone-call` | VM/Pi で `ls`・unit 確認 |
| U7 | 実通話の切断/goaway/recorder_eof/audio_age | 実通話ログ |
| U8 | AudioWorklet 実機 / `/diag` | 端末ブラウザ |
