# voice-system 設計（§ 番号つき）

各ソースの冒頭コメントは、この文書の節番号を引用する（例: `DESIGN.md §3.2 入力`）。
コードを読むときに「なぜそうなっているか」へ最短で戻れるようにするための仕組みで、
kaiwa の `docs/design-live.md` から借りた運用。

- 対象: `voice-conversation/voice-system/`
- 前提: 要件は `../requirements-v1.4.md`、棚卸しと経緯は `../../REVIEW-20261030.md`

---

## §1 構成（二層）

```
[電話機ブラウザ]  client.html
   ├ 音声の耳と口 ──────────────► Gemini Live (Google 直結)
   │                               ephemeral token で認証、音声は VM を通らない
   └ 台帳と制御 ──► [relay] ──► [queue_server] ──► [voice_worker]
                    電話機          VM               VM (常駐)
```

- **耳と口**はブラウザと Google の間で完結する。VM は帯域を使わない
- **頭脳**は VM のジョブキュー。`delegate_job` で非同期に委譲し、結果は後から注入する
- 2層に分けた理由: 通話の遅延を Google 側だけに閉じ込め、重い処理を VM に逃がすため

## §2 経路

| 経路 | 内容 | 使うとき |
|---|---|---|
| C（既定） | Gemini Live 双方向音声 | 通常の通話 |
| B | 押して話す → WAV 送信 → VM の STT + 相槌 | Live が不調なときの退避 |

`live_config.json` のトークン制約でモデル・指示・ツールを固定するため、クライアントは
`setup` にモデルを書かない（書くと拒否される）。

## §3 クライアント（`client.html`）

1ファイルで完結させる。`setup.sh` が1本ダウンロードし、relay が1本配る。それ以外に
同期すべき成果物を作らないための制約で、AudioWorklet も blob URL で内蔵している。

### §3.1 状態機械（`CallStateMachine`）

`IDLE → CONNECTING → LISTENING ⇄ SPEAKING`、切断時は `RECONNECTING`。

- 非法遷移は **例外ではなく警告**。電話機では例外＝通話断なので、無視して記録する
- `blocked` が唯一の重要な規則: **利用者が切った後は何も勝手に再接続しない**
- 以前は `live.closing` 真偽値が接続・切断・再接続・onclose の4箇所で正しくある必要があり、
  「2回目の通話で再接続しない」不具合の原因だった。状態を1箇所に集約して解消した

### §3.2 音声入力

2実装、契約は同一（16kHz Int16 のチャンクを `live.sendQueue` に積む）。

| 実装 | チャンク | 特徴 |
|---|---|---|
| AudioWorklet（既定） | 100ms 固定 | 音声スレッドで線形補間リサンプル。メインスレッドの詰まりに影響されない |
| ScriptProcessor（退避） | 256ms | `audioWorklet` が無い場合のみ。WS 処理とスレッドを奪い合う |

端末固有の知見（変更しないこと）: **NS は子音を壊すので off、AEC は off にすると無音、AGC は on**。

### §3.3 音声出力（`StreamPlayer`）

- `nextTime` 方式で前チャンクの終端に次を接続（隙間なし）。初回のみ 50ms 先行
- `flush()` は **onended を外してから stop** する。これをやらないと割り込みが
  「話し終わり」と区別できない
- `onplaystart` / `onitemended` / `onallended` を発火。状態機械と口パクはこれを見る

### §3.4 発話区間（手動 VAD）

サーバ側 VAD はこの端末の通話音声では発火しない（HIGH 感度でも）。よって
`activityStart` / `activityEnd` をクライアントから送る。

- 閾値は **サンプル数**で持つ（0.5s プリロール / 1.3s 無音で終了 / 15s 上限）
- フレーム数で持つと、チャンク長を変えた瞬間に上限が黙って変わる（256ms×58 ≒ 15s が
  100ms×58 ≒ 5.8s になる）。実際に worklet 化のとき問題になった
- 再生中は発話区間を開かない（エコーガード）

## §4 台帳（`queue_server.py`）

SQLite（WAL）。状態は `queued → claimed → done / failed / cancelled`。

- リース期限切れは再キュー、`MAX_ATTEMPTS` 超過で failed（R2）
- `client_job_id` で重複排除、結果 ACK は冪等（2回目は 404）
- 結果は配信と独立に永続化し、ACK まで何度でも取り直せる（R1）
- 認証は全エンドポイントで Bearer。`/health` と `/client` のみ例外（R3）。
  ただし `/pub/*` は端末の初回配備用ブートストラップ（`setup.sh` / `relay.py` /
  `relay-run.sh` / `client.html` の明示許可リスト）に限り**未認証で公開**する。
  機密を含まないファイルだけを配るための例外で、それ以外の `pub/` は 404。

## §5 中継（`relay/relay.py`）

電話機（Termux）で動く。VM の Tailscale は egress 専用なので、**VM から電話機へ引く**。

- トークン未設定時は全保護エンドポイントが 401（fail-closed）
- `/setup/token/<hex>` は 127.0.0.1 からのみ・トークン未設定時のみ（初回配備用）
- Live トークンのメールボックスは FIFO 上限5・25分 TTL。`/token/state` は**消費しない**残数確認
- `queue_stopped` は VM ポーラが `POST /sync/state` で鏡写しにする

`relay.py` は単体ファイルとして `~/relay/` に配られるため、兄弟モジュールを import しない。
`diag.py` のマスク処理を意図的に複製しているのはそのため（`tests/test_python.py` が
両者の一致を検査する）。

## §6 診断（`POST /diag`）

電話機には後から読めるコンソールが無い。通話が切れた理由を残す唯一の手段がこれ。

```json
{"evt": "live_close", "fields": {"code": 1006, "reason": "...", "wasClean": false, "ms": 4321}}
```

- relay は `relay.log` に1行 JSON で追記、queue は stderr（journal）に出す
- **資格情報らしいキーは書く前にマスク**する（`token` / `token_name` / `api_key` / ...）。
  診断経路が漏洩経路になってはいけないので、クライアント側でも送らないがサーバ側でも潰す
- `keepalive: true` で送る。関心のあるイベントは「ページが閉じる瞬間」に起きるため

記録するイベント: `live_open` / `setup_complete` / `live_close` / `live_error` /
`interrupted` / `go_away` / `reconnect_start` / `reconnect_refused` / `connect_refused` /
`hangup` / `mic_start` / `mic_failed` / `worklet_failed` / `token_unavailable` /
`job_delegated` / `illegal_transition`

## §7 運用

| 目的 | コマンド |
|---|---|
| テスト | `./tests/run-tests.sh` |
| 配備物の同期 | `./sync-pub.sh`（`pub/` を再生成し `cmp` で検証） |
| サービス導入 | `install-service.sh` / `install-poller.sh` / `install-token-keeper.sh` |
| 端末の再配備 | Termux で `curl -sO <URL>/pub/setup.sh && BASE=<URL> bash setup.sh` |

環境変数: `VOICE_QUEUE_PORT` / `VOICE_QUEUE_HOST` / `VOICE_QUEUE_LOG`(all|writes|off) /
`VOICE_STT_PY` / `VOICE_TOKEN_FILE` / `DIAG_LEVEL` / `DIAG_FILE` / `PHONE_PY`。

デプロイ後に確認する順序:
1. `GET /health` が relay なら `version: 3`（`/diag` 対応の目印）
2. 通話を1回かけ、`relay.log` に `client_live_open` と `client_mic_start` が出る
3. 切って `client_live_close` の `code` を見る（1000=自分で閉じた / 1006=網が切った）
