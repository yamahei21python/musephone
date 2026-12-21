# 音声会話システム 実装・運用ノート

要件定義: ~/workspace/research/voice-conversation/requirements-v1.4.md
設計（§ 番号つき・コードから逆参照される）: `DESIGN.md`
実装日: 2026-10-29（Phase 0 完了、Phase 0.5 の VM 側まで実装）

## 構成（VM 側、実装済み）
- `queue_server.py` — バックエンド一式（Python 標準ライブラリのみ、SQLite 永続化）
  - systemd システムサービス `voice-queue.service`（ポート 8765、再起動時は `install-service.sh` を再実行）
  - ジョブキュー: queued → claimed → done/failed/cancelled、クライアントジョブIDで重複排除（R1/R2/N7）
  - 結果は永続保存し、未読は ACK されるまで再取得可能（R1）
  - claimed のリース切れ（既定180秒）は再キュー、上限3回で failed（R2）
  - 全 API に端末トークン（Bearer）必須、公開は /health・/client と /pub/* の明示 allowlist（R3）。relay は /health・/client と localhost 限定・未設定時のみの /setup/token/<hex> を公開。トークンは `.auth_token`（600権限、値はログ・画面に出さない）
  - セッション開始/終了: 終了時は R4 のキュー側手順（待ちジョブ取消、実行中へ取消要求、新規投入とトークン発行を拒否、未読結果は保持）
  - `POST /token/live` — Gemini Live 用 Ephemeral token を制約ロック付き（モデル・指示・ツール固定、G6）で発行。キー未設定時は 503 を返す
  - `GET /client` — スマホ用 Web クライアント（下記）
- `voice_worker.py` — Route B の STT＋相槌分類。`serve` モードで常駐し、モデルはプロセス寿命で1回だけロードする（発話ごとの再ロードが Route B の遅延 8.0 秒の主因だった）。落ちたら次のリクエストで自動再起動する
- `token_keeper.py` — Live トークンの補充サービス。relay の `/token/state` で残数を確認し、目標数（既定2）まで `POST /token/live` → relay `/sync/token` を繰り返す。キュー停止中（423）や 429/5xx では `Retry-After` に従って待つ（`retry.py`）
- `diag.py` — 構造化ログ。1行 JSON を stderr（systemd journal / relay.log）へ出し、資格情報らしいキーは書く前にマスクする。`DIAG_LEVEL` / `DIAG_FILE` で制御
- `retry.py` — `Retry-After`（秒・HTTP-date 両対応）と 1→2→4→8 秒のバックオフ。純粋関数なのでテスト済み
- `wav_lib.py` — PCM→WAV。44バイトヘッダの直書きが各所に散っていたのを1本化（`gemini_tts.py` が使用）
- `POST /diag` — クライアント診断の受け口（queue と relay の両方）。通話が切れた理由を後から追う唯一の手段（`DESIGN.md §6`）
- `tests/` — `./tests/run-tests.sh` で Python 63 件＋クライアント純粋部 88 checks を実行。ネットワーク・実機不要（client checks は `node` 必須、無い環境では skip）。結合テスト T4/T5 を含む。実機未検証は `docs/audit-round8.md` U8/U12/U13 を参照
- `client.html` — スマホ用 Web クライアント。通話開始/終了ボタン、状態表示（待機/接続中/通話中/作業中（件数）/停止中/未読結果あり、F5）、テキストでのジョブ投入（音声接続までの代替）、未読結果の表示と ACK。初回のみ端末トークンを入力し端末内に保存
- フック `voice-job-queue`（5秒間隔）: キューに queued があればワーカー（Muse）を起床させ、claim→実行→結果登録まで行う。キュー側の停止フラグが実質のゲート（停止中は起床しない）

## Phase 0 実測（2026-10-29）
- ダミージョブ往復: 投入→claim 12.9秒、claim→完了 約9秒、合計 21.9秒で結果が永続保存された
- N2 の目標（着手まで10秒以内）には 2.9 秒届かなかった。内訳はフック間隔（最大5秒）＋ワーカー起動（約8秒）で、起動側が支配的。本番では受付発話で待ちを埋める設計（F2）のため実用上の問題は小さいが、実測値として記録する
- 単体テスト合格: 認証拒否（401）、重複投入の排除、二重 ACK の拒否、停止時の投入拒否（423）、リース切れ復旧（再キュー／上限で failed）、セッション終了時の未読保持

## 第2弾で実装したもの（2026-10-29、ユーザーの「どんどん実装して全部」を受けて）
- 経路Cクライアント（client.html）: Live WebSocket 接続（制約付きエンドポイント＋ ephemeral token）、マイク送信（16 kHz PCM）、音声再生（24 kHz）、tool_call のジョブ中継と即時応答、結果の clientContent 注入（成功時のみ ACK、R1）、GoAway/切断時の sessionResumption handle による再接続、割り込み時の再生停止。前端セレクタは通話中は無効化（F11）。JS の構文検証済み。実接続の検証だけがキー待ち
- 経路B（実装＋実測済み）: `POST /voice/utterance`（WAV受け取り→ faster-whisper base で STT → modernbert 相槌分類 → 分類に応じて即時フィラーを返し、ジョブを投入）。実音声 clipA.wav（14秒）での実測: 全体 8.0 秒（モデルのコールドロードが支配的。STT 自体は 3.8 秒）、転写は base の既知の弱点どおり固有名詞が弱い（横浜→ニオコハマ）、分類は work（確率0.99・完全度1.0）で正解、フィラー「はい、確認しますね」を返しジョブ投入まで成立。クライアント側は押して話す録音→WAV送信→フィラーを speechSynthesis で即発話→結果を読み上げて ACK、まで実装済み。クリップがあれば speechSynthesis よりクリップを優先する仕組みも入っている
- TTS クリップ生成（F15）: `gemini_tts.py`（単体合成）と `generate_clips.py`（全ラインを1リクエストに一括→ ffmpeg の無音検出で分割→ manifest.json 出力。区間数とライン数が合わなければ推測せず中止）。`--dry-run` で計画確認済み（10ライン・1リクエスト）。実生成はキー待ち
- ハマりどころ: systemd サービスは root で動くため、HF のモデルキャッシュ（/home/user/.cache/huggingface）とプロキシ環境変数をユニットに明示している（install-service.sh に焼き込み済み）

## 追加検証で判明した重要事項（2026-10-29 第4弾）: スマホ→VM の直接到達はできない
- Muse の VM の Tailscale クライアントは**外向き専用**（着信を受け付けず、serve/funnel も不可。コネクタ公式ドキュメントで確認）。したがって Xperia から http://<VM_IP>:8765/client を直接開くことはできない。これまでの README と口頭説明の前提が誤っていた
- 対策（2026-10-29 の比較調査を受けた結論）: 実験段階は **Cloudflare Quick Tunnel**（アカウント・ドメイン不要、警告ページなし。ただし URL は毎回変わり、公式の位置づけはテスト/開発用）。日常利用の候補は (1) **スマホ側ホスト型リレー**（Termux 等の小さなサーバを VM が Tailscale 経由でポーリング。完全無料・公開露出ゼロ・localhost URL 固定だが、Termux 常駐性の一晩ソークテストが前提）、(2) **Cloudflare Named Tunnel + 独自ドメイン**（固定 URL で最も手間が少ないが、独自ドメインが実質必須で公開露出があるため Access + 端末トークンの二重化が前提）。詳細は ~/workspace/research_notes/phone-vm-rendezvous-tunnel-options-20261029-0820/report.md

## 追加検証の結果（2026-10-29 第4弾）
- 経路Bの完全ループ成立: 実音声の発話 → STT（誤認識混じり）→ ジョブ → ワーカー実行 → 結果保存。ワーカーは「ニオコハマ…お生むぎ」を横浜・生麦と文脈修復して天気を調べ、読み上げ向きの結果を返した（投入→claim 20.7 秒、全体 34.9 秒。ワーカー起動時間には 13〜21 秒のばらつきがある）
- 耐久性: サービスを kill -9 しても systemd が自動再起動し、未読結果3件が欠けずに残った（R1 の永続性）
- リース復旧（実API）: claim 後にリースを切らすと自動で queued に戻り、再 claim して完了まで通った（R2）
- 停止中はフックが起きないこと（silent）を確認
- セキュリティ: 誤トークンは 401、クリップのパス traversal は 404（DB は漏れない）、巨大ボディは 400、サービスログにトークン文字列は含まれない
- バグ修正: /jobs が不正なボディでも空ジョブを作っていた → task ジョブは payload.instruction（空でない文字列）を必須にし 400 を返すよう検証を追加
- クライアントの HTML と JS の ID 参照は全て一致

## 未実装・キー待ち
- Gemini API キー: ユーザーが Secure Vault 経由で登録中。登録後、キーをこのサービスのキー置き場（`.gemini_key`）へ安全に連携し、`/token/live` の実呼び出し（モデル文字列の実機確認を含む、P1）とクリップ実生成を行う
- 実機（Xperia）からの到達と Live 実接続（Phase 0.5）: 上記のトンネル整備が前提
- 経路A（Qwen）: 任意モジュール（U1 未決定）のため未着手

## リファクタリング・バグ修正（2026-10-29 第3弾）
- claim の競合バグ: 従来は「状態を読んでから更新」のため、2つのワーカーが同じジョブを同時に claim できる余地があった。条件付き UPDATE（state='queued' の時だけ更新し、更新行数で成否判定）に変えて原子的化した。並行 claim テストで 200 が1つ・409 が1つになることを確認
- complete の前提を厳格化: claim 済みからのみ完了登録できるようにした（未 claim の完了は 409）
- SQLite の同時書き込み対策: WAL モードと busy_timeout を有効化（フック・クライアント・音声投入が同時に触るため）
- 停止処理の重複を共通化: /session/stop と /control/stop で別々に書いていた R4 手順を apply_stop() に一本化
- 例外時に接続がぶら下がる問題: ハンドラ全体を包み、内部エラーは 500 を返して接続を閉じるようにした
- クライアント: (a) 経路Cの setup でトークンにロック済みのモデル等を再送していたのをやめ、再開ハンドルのみにした（制約付きエンドポイントの作法に合わせた） (b) 経路Bの「押して話す」が、指がボタン外で離れる/割り込みが入ると録音状態のまま固まるバグを修正（ポインタキャプチャ＋キャンセル処理、マイク取得失敗時の復帰） (c) Live 再接続が二重に走る余地をフラグで防止
- 回帰テスト: 認証拒否・重複排除・未 claim 完了の拒否・並行 claim・結果の ACK・トークン 503・経路B実音声（clipB でも成立）・Python/JS 構文、すべて合格

## 公開トンネル（2026-10-29 セットアップ済み）
- 当初予定の Cloudflare Quick Tunnel はこの VM では使えなかった: cloudflared はプロキシを経由せず直接ダイヤルするが、この VM は直接の外向き通信が遮断され、HTTP プロキシ経由でしか出られない（実測で確認）
- 代替として **Serveo（SSH トンネル）** を採用: SSH は ProxyCommand＋socat でプロキシを通せる。systemd サービス `voice-tunnel.service`（再配置時は `install-tunnel.sh`）で常駐し、自動再接続する
- 注意点（実測）: Serveo の匿名利用では固定サブドメインは使えない（鍵の登録が必要）。URL は接続ごとに変わるため、現在の URL は `./current-url.sh` で取得する。BatchMode=yes だと Serveo の匿名認証が通らない（外してある）。ブラウザ UA での確認では警告ページは出ずクライアント画面が直接返ったが、実機の初回アクセスで出る可能性は残る
- セキュリティ: 公開 URL からでも全 API に端末トークン必須（401 を公開経由で確認済み）。URL とトークンを知らない限り中身には触れない
- スマホ側の初回設定: クライアントは URL フラグメント（#トークン）での受け取りに対応済み（フラグメントはサーバーへ送られない。読み取り後に URL から消去する）

## スマホ側中継（relay、2026-10-29 テスト中）
- 構成: Xperia の Termux 上で `relay/relay.py`（ポート 18765）がクライアント画面とジョブストアを持ち、VM 側の `relay/vm_poller.py` がフォワーダ（127.0.0.1:18765 → 端末:18765）越しに同期する。同期の往復（中継→キュー→Claude作業→結果→中継）は VM 上のテスト中継で実証済み
- relay v2 の変更点: 起動・異常を relay.log に残す（無言で死なない）、DB に busy_timeout、/health に version/uptime/token_set、トークン初期設定エンドポイント `GET /setup/token/<hex>`（トークン未設定時のみ・127.0.0.1 からのみ有効。adb の文字入力は `>` 等の記号が壊れるため、記号なし URL で設定する仕組み）
- 起動は `relay/relay-run.sh`（落ちたら自動再起動する監督ループ）を setup.sh が setsid で切り離して起動する。setup.sh は `${BASE}`（トンネルの現在 URL）を環境変数で受け取る: `curl -sO <URL>/pub/setup.sh && BASE=<URL> bash setup.sh`。URL はトンネル再接続で変わるため、setup.sh 内に固定値を埋めないこと
- Serveo トンネルは systemd 上 active のまま 502 を返す「半死」状態になることがある（実測）。その場合は `systemctl restart voice-tunnel.service` で復旧し、URL が変わる
- 端末側の常駐対策（適用済み）: com.termux を電池最適化の除外リストに追加、phantom process monitor を無効化。termux-wake-lock は Termux:API 未導入のため未適用（ソーク結果次第で追加）
- ソークテスト: `relay/soak.sh` が 5 分ごとに /health、1 時間ごとに 1 MB 取得を `relay/soak.log` に記録（2026-10-29 18:20 開始）

## コード品質ラウンド（2026-10-29 夕方、全ファイル精読×3ラウンド）
- キュー: JSON 本文の検証を一本化（1 MB 上限、不正・非オブジェクト本文は 400）。同時二重投入の競合（片方が 500 になる余地）を修正。未 claim ジョブへの fail を 409 に厳格化。keep-alive のプロトコルバグを修正: エラー即答の経路が本文を読み残し、次のリクエストを壊していた → 本文を先に読み切る方式にし、1本の接続で一連の流れが通ることを実測
- 中継: 未読結果の返却形式をキューと統一（従来はクライアントが結果を表示できず例外になっていた）。/session/start は 201、stop は未読件数を返す。/sync/result は冪等化（再送は 200）。例外時は 500＋ログに残す。認証比較を定数時間比較に統一
- ポーラー: 結果の push 記録はキューの ACK 成功後にのみ行う（失敗時は次周期で再送）。非 JSON 応答でも落ちない
- クライアント: Live 再接続時のマイク資源リークを修正。api() は通信失敗で例外を投げず status 0 を返す（画面が「接続中」で固まらない）。トークンのフラグメント受け取りは16進形式のみ受理
- 配備スクリプト: setup.sh は BASE（トンネル URL）を必須化（初期値の古い URL は失効済みだった）。中継の停止パターンが実際の起動形式と一致せず v2 入替時に旧版が残るバグを配備前に修正
- 静的チェック: SQL は全てパラメータ化済み、未使用 import なし（全ファイル）
- 注意: トークン設定後の中継では、ソーク等の /blob 取得に Authorization ヘッダーが必要になる（/health は公開のまま）。実行中の soak.sh は書き換えるとソーク自体を壊す恐れがあるため未編集
- 第4ラウンド（Live 解禁後）: Gemini ヘルパー（gemini_api.py）の未使用 import 2件を除去し、base64 の import を先頭へ。tts の引数境界（値なしオプション）と応答ガード（候補なしでもクリーンなエラーに）を追加。Live プローブ（tools/live-test/live_probe.py）は ack の記録を送信成功後に移動し、トークン取得の出力検証を追加。トークン発行ボディがヘルパーとキューで完全一致していることも確認済み。live_config.json の「モデル文字列は未確認」という古いコメントを実測済みに更新。プローブの実接続での再実行は今回見送り（静的検証のみ）

## 運用メモ
- 声の変更: `live_config.json` の `voice_name` を書き換える（Live の声は token 発行時に speechConfig で同名ロックされる。両発行経路とも同じ設定を読む）。あわせて相槌クリップを `python3 generate_clips.py` で再生成する。変更の実証済み（Kore⇔Aoede の往復を本番経路で確認、2026-10-29）
- サービス再起動: `systemctl restart voice-queue.service`
- 状態確認: `curl -H "Authorization: Bearer $(cat .auth_token)" http://127.0.0.1:8765/status`
- VM 再配置で systemd ユニットが消えたら `bash install-service.sh`
- モデル ID などの設定は `live_config.json`（F14: コードに直書きしない）
- `pub/` は**ビルド生成物**。中継・クライアントを変更したら `bash sync-pub.sh` を実行する（`relay/relay.py` `relay/relay-run.sh` `client.html` を `pub/` へ複製し、queue の `/pub/` 許可リストと突き合わせて検証する）。`pub/` を直接編集しないこと: 以前ここが本体と乖離し、端末が修正前の relay を取得し続けた
- トークン補充: `bash install-token-keeper.sh` で `voice-token-keeper.service` を導入（120 秒ごとに残数を確認、目標 2）。手動補充は不要になった
- ログ: `VOICE_QUEUE_LOG=all|writes|off`（既定 `writes` = POST など書き込み系と全エラー。5 秒ポーラの GET でジャーナルを埋めないため）
- パスの上書き: `VOICE_STT_PY`（ワーカーの python）`VOICE_WORKER`（ポーラ用）`PHONE_PY` `VOICE_TOKEN_FILE`。既定値は VM のレイアウトのまま
- テスト: `./tests/run-tests.sh`（Python 63 件 + クライアント純粋部 88 checks。ネットワーク・実機不要、`node` 無し時は client skip）。`client.html` の `BEGIN PURE` / `END PURE` の間は DOM に触れない純粋コードで、テストはその範囲を**配備物から直接読み出して**実行する。境界を壊すとテストが落ちる
- 診断ログ: `DIAG_LEVEL=debug|info|warn|error|off`（既定 info）、`DIAG_FILE` で journal に加えてファイルにも追記。クライアントの通話イベントは `POST /diag` で relay の `relay.log` に入る。切れた通話はまず `client_live_close` の `code` を見る（1000=こちらから切断 / 1006=網断 / 1011=サーバ都合）
