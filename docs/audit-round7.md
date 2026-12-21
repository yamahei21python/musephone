# 監査ラウンド7 — 並行・リソース・例外・秘密

> 履歴文書（当時の実測値）。最新の実機未検証一覧は `docs/audit-round8.md`。

- 実施日: 2026-12-21
- 対象 HEAD: `9eb36b9`（監査開始時）→ 修正コミットは本文末尾
- 担当: 7-1〜7-5（探索5体 + 修正5体）
- 前回: `docs/audit-round6.md`

## 0. サマリー

| 重大度 | 発見 | 修正 | 報告のみ |
|---|---|---|---|
| P1 | 0 | 0 | 0 |
| P2 | 16 | 16 | 0 |
| P3 | 30 | 30 | 0 |
| 合計 | 46 | 46 | 0 |

テスト数（前 → 後）: phone-call 436 → 499、musephone/common 138 → 149、
phone-bridge 31 → 33、voice-system Python 41 → 53、client 68 → 88 checks。
skip は 5 のまま。

## 1. 探索範囲

ラウンド6と同じ5分割（common/シム、Live/音声、bridge/BT、観測/ジョブ、他サブシステム/シェル）。

## 2. 手法優先順位

1. 認証/秘密の入出力経路 2. 並行性（ロック順序・競合・世代） 3. リソース解放（fd/socket/thread/Popen）
4. 例外経路（握り潰し・未捕捉・finally） 5. 境界入力 6. doc drift

## 3. 指摘一覧（要約）

| ID | 重大度 | ファイル | 内容 | 状態 |
|---|---|---|---|---|
| R7-1-01 | P2 | tunnel.py | 例外メッセージに HTTPS_PROXY の認証情報が漏出 | 修正済 |
| R7-1-02 | P2 | framing.py | コールバック例外で `on_close` 未通知・受信ループ孤立 | 修正済 |
| R7-2-01 | P2 | test_call.py | 旧 client の切断通知が新セッションを巻き込む（goAway窓） | 修正済 |
| R7-2-02 | P2 | test_call.py | 接続中に終了処理→終了後も新 Live を採用し得る | 修正済 |
| R7-2-03 | P2 | test_call.py | 再接続フラグの無条件 False が世代競合で新規を消す | 修正済 |
| R7-2-04 | P2 | test_call.py | NarrationFilter と `_play_ai_pcm` のスレッド共有 | 修正済 |
| R7-3-01 | P2 | pi_bridge.py | 失敗 pw-play を terminate しない | 修正済 |
| R7-3-02 | P2 | pi_bridge.py | dial の TimeoutExpired で受信スレッド死亡・stop 不成立 | 修正済 |
| R7-3-03 | P2 | pi_bridge.py | player の check-then-clear に排他なし | 修正済 |
| R7-3-04 | P2 | pi_bridge.py | `_cleanup` が stop/join 前に codec/ファイル close（UAF余地） | 修正済 |
| R7-4-01 | P2 | event_log.py | `sanitize` の部分一致が session 等を過剰削除 | 修正済 |
| R7-4-02 | P2 | observability.py | 区切り/国際電話・UUID のマスク漏れ | 修正済 |
| R7-4-03 | P2 | jobs.py | `transition` の SELECT→UPDATE 競合で二重発信 | 修正済 |
| R7-5-01 | P2 | queue_server.py | 負の Content-Length で `read(-1)` ブロック | 修正済 |
| R7-5-02 | P2 | queue_server.py | lease sweep が完了済みジョブを上書き | 修正済 |
| R7-5-03 | P2 | relay/relay.py | `BEGIN IMMEDIATE` 後の例外で rollback/close 欠落 | 修正済 |

P3 30件（各担当の R7-N-03〜10 等）も全件修正済み。内訳は各エージェント報告のとおり:
未使用/過剰 noqa、非dict CTRL、setsockopt 失敗、ヘッダ上限、再接続シングルフライト、
TLS raw socket、pong/decode 例外隔離、MAC マスク、終了時 close、複数 inlineData、ext64 上限、
btmon 後始末、recorder 送信失敗、token 権限、bind 失敗、JobQueue close、report の number=None、
回転失敗、call CLI、ping 登録/prune、summary フラグ、mock_call ビジーループ、
cancel 原子性、token_keeper 無限 mint、chunked/GET body、client.html 録音、HTTPS_PROXY 空、
token 作成権限、state.json 原子化。

## 4. 修正ログ

- commit: 本文書と同じコミット
- 回帰テスト必須（P2）。既存テストの削除・弱体化なし。
- ゲート: `ruff check .` 0 / `check_secrets.sh` exit 0 / `scripts/test_all.sh` 全 suite PASS /
  `compileall` OK / `bash -n` OK

## 5. 残ハザード

- `test_call.py` の `PingTracker.note_ping` 呼び順（送信前）は呼び出し側の変更が必要で未修正。
- 実機未検証 U1〜U8 は `docs/audit-round6.md` から継続。
- 構造改革候補: Live ライフサイクル状態機械、AudioProcessManager、サニタイザ単一化、
  SQLite contextmanager 統一、HTTP ボディ境界検証の共通化。
