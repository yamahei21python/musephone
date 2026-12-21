# phone-call — AI電話代行（店舗への確認電話）

専用Android端末の回線から、AIが店舗へ在庫・価格などの確認電話をかける
ための基盤。無料ソフトと既存機材だけで構築する。

## 構成

```
店舗 ←音声通話→ Android端末
                    ↑ Bluetooth HFP (SCO音声) / USB ADB (発信制御)
                 Raspberry Pi (PipeWire/WirePlumber, pi_bridge.py常駐)
                    ↑ Opus圧縮音声 + 制御 (TCP, token認証)
                 サーバ側: Gemini Live（耳・口）+ ジョブ管理（頭脳）
```

- Androidは通常アプリに通話音声を渡さないため、PiをBluetooth HFP
  ヘッドセット役にしてSCO音声を受け渡しする。
- Pi⇔サーバ間はOpus mono 16kbps、100msバッチ送信、プリバッファ500ms。
  低速回線（128kbps級）でも通話できるよう帯域を抑えている。
- 発信制御はADBの `ACTION_CALL`。通話状態はdumpsysで監視する。
- 詳細は [DESIGN.md](DESIGN.md)、HFP設定は [README-HFP.md](README-HFP.md)。

## 主なモジュール

| ファイル | 役割 |
|---|---|
| `store_call.py` | 店舗発信の入口（ジョブ登録→承認→発信→結果保存） |
| `test_call.py` | 通話オーケストレータ（中継・Live接続・会話制御・計測） |
| `session_connect.py` | 接続前段（SSHでPi token取得→Tailscale直結TCPへリトライ接続） |
| `report.py` | 出力系（summary・録音wav書き出し・エコー相関） |
| `mock_call.py` | 実発信なしの実通話モック（TTS店員音声・GatedPlayer検証） |
| `pi_bridge.py` | Pi側ブリッジ常駐（SCO録音/再生、発信、音量制御、BT再接続） |
| `gemini_live.py` | Gemini Live接続、台本プロンプト、想定語彙、再接続 |
| `audio_input.py` | 呼出音カット、ゲート判定、AGC（内部増幅） |
| `dsp.py` | PCM純関数（フレーム定数、RMS、トーン判定、24k→16kリサンプル、微小ディザ） |
| `call_monitors.py` | 通話しきい値モニタ（EchoMute / SilenceMonitor / ScoSilenceMonitor の純ロジック） |
| `ws_framing.py` | WebSocket フレーミング純関数（RFC6455 client、フレーム解析/生成） |
| `conversation_control.py` | 待機ナレーション破棄、挨拶フォールバック |
| `audio_relay.py` | TCP transport（TcpSender/TcpReceiver）。フレーミング実体は `musephone/common/framing.py` |
| `wire.py` | Pi⇔VMフレーミング送受信（FrameChannel、100msバッチ） |
| `codec.py` | Opusコーデック（libopus ctypes + PCMモック、ライブラリ自動解決） |
| `link_direct.py` | Tailscale直結TCP（プロキシCONNECT経由） |
| `jobs.py` | 承認ガード付きジョブキュー（SQLite） |
| `metrics.py` / `event_log.py` / `observability.py` | 計測サマリ、構造化ログ、観測（通話終了理由 DisconnectCause・電波状態） |
| `net_diag.py` | ネットワーク診断（`ss -ti` のTCP統計、秒次帯域、定期pingのRTT/loss） |
| `relay_diag.py` | 中継停滞計装（TCP_INFO/DERP経路/キュー/スループット）とsummary自動判定 |
| `echo_metrics.py` | エコー相関の時系列計算（ダウンサンプル、窓別相関、最大相関） |
| `call.py` | ADB発信制御CLI（dry-run既定） |
| `bt.py` | BlueZ/Xperia ADB低レベル操作、BtResetter、btmon記録 |
| `bt_control.py` | BT接続/切断/状態確認/リセットの高レベル操作 + CLI（再利用モジュール） |
| `android.py` | call_state、通話中音量キーの低レベル操作（dumpsysパース・計画） |
| `volume_control.py` | SCO音量の取得/設定の高レベル操作 + CLI（再利用モジュール） |
| `precheck.py` | 発信前precheck（BTリセットは `bt_control` 経由） |
| `line_call.py` | LINE通話テストの入口（`--approved` と `LINE_FRIEND_NAME` 必須、external 発信フック） |
| `line_dial_pi.py` | Pi側LINE発信のADB UI操作（名前一致・プロフィール/通話画面検証） |
| `android_control.py` | ADB UI操作の共通モジュール＋CLI（ホーム・画面ダンプ/検証・タップ・スクショ・起動/停止） |
| `pi_ssh.py` | Pi向けSSHコマンドの組み立て（`session_connect` / `line_call` 共通） |
| `line_call.sh` | LINE発信/終了のシェル一括操作（`LINE_FRIEND_NAME` 必須、UI操作は `android_control.py` CLI） |
| `51-musephone-hfp.conf` / `50-bluez-no-seat.conf` / `ofono-musephone.conf` | WirePlumber HFP設定（backend=ofono・CVSD固定）・headless bluez monitor有効化・oFono D-Bus policy |
| `musephone-bridge.service` | Pi側 `pi_bridge.py --serve` の systemd user service |
| `LINE-CALL.md` | LINE音声通話の発信手順・安全ガード・未検証点 |
| `docs/decisions.md` | 決定事項・実測根拠の索引（コード読解前の参照用） |

### シムとレイアウト

`android_control.py` / `pi_ssh.py` / `link_direct.py` / `wire.py` /
`dsp.py` は後方互換シム。実体はリポジトリルートの `musephone/common/*`
（`adb.py` / `ssh.py` / `tunnel.py` / `framing.py` / `dsp.py`）。シムが repo root を
`sys.path` に追加するため、`musephone/` が `phone-call/` と同居している必要がある。
`android_control.py` の CLI、`audio_relay.py` の TCP transport、`wire.py` の `BATCH_FRAMES` は
`phone-call/` 側に残る。

## BT・音量の手動操作（スクリプト化済み）

毎回手順を考え直さず、Pi上でCLIから実行する。状態を変える操作は
`--yes` 必須、`--dry-run` は計画表示のみで状態を変えない。

```sh
cd phone-call
# Bluetooth: 状態確認 / 接続 (Xperia発タップ) / 切断 / 完全リセット
python3 bt_control.py status [--json]
python3 bt_control.py connect --yes [--name NAME]   # NAME既定は MUSEPHONE_BT_DEVICE_NAME
python3 bt_control.py disconnect --yes
python3 bt_control.py reset --yes                   # precheckと同じ切断→再接続

# SCO音量: 取得 / 目標値へ設定 (既定6) / 上下
python3 volume_control.py get [--json]
python3 volume_control.py set --target 6 --yes      # 通話中のみ実行される
python3 volume_control.py up --presses 1 --yes
python3 volume_control.py down --presses 1 --yes
```

- 音量キーは通話中 (`call_state=2`) だけ `STREAM_BLUETOOTH_SCO` を
  1回1段動かす。通話外では MUSIC 音量が変わるだけなのでCLIは既定で
  中止する (`--force` で意図的に送る場合のみ例外)。
- 目標値6の根拠は `android.py` のコメント (反響対策、2026-12-20実測)。
- モジュールとしても使える: `bt_control.BtControl` /
  `volume_control.ScoVolumeControl` (依存関数注入可能、モックテスト済み)。
  precheck のBTリセットと pi_bridge の通話中音量制御はこの経由。

## 観測・ログ

- VM側 `{prefix}-events.jsonl` に構造化イベントを残す（`telephony`、`call_end_snapshot`、`tcp_stats`、`ping_summary` 等）。
- Pi側 `session-*-events.jsonl` に `telephony`、`call_end_snapshot` を残す。`pi_metrics` には `telephony`・`call_end_snapshots` が入る。
- 計測サマリ（`{prefix}-summary.json` / `.md`）には `bandwidth_bps`、`ping`、`tcp_stats`、`tcp_stats_samples`、`echo_correlation`（`max_corr`・`lag_ms`・窓別 `windows`・`n_windows`）が入る。
- 交換間隔: telephony 15秒、tcp_stats 10秒、ping 5秒、アプリ帯域 0.5秒 tick。

### 中継停滞計装と判定 (2026-12-21)

LINEテストで約195秒間 Pi→VM が実質停止し一括流入する停滞があり、
帯域飽和ではない形だったため、停滞箇所を特定できる計装を入れた。

- 音声送信は有界キュー (既定保持1.5秒) 経由の非同期送信。
  TCP停滞時も録音/Liveスレッドはブロックせず、古い音声バッチは
  破棄して最新のみ送る。受信側も相対キューイング遅延2秒超の
  フレームを破棄する (録音・統計には残す)。
- Opusは電話16kbps / LINE既定12kbps (`MUSEPHONE_OPUS_BITRATE` /
  `MUSEPHONE_OPUS_BITRATE_EXTERNAL` で変更可)。停滞は帯域起因で
  なかったため大幅な低ビットレート化はせず、LINEのみ保険で12kbps。
- 記録項目 (電話/LINE共通スキーマ、summaryの `mode` で比較):
  方向別スループット1秒時系列 (audio/ctrl別)、ping RTT分布、
  TCP_INFO (rtt/cwnd/unacked/retrans・再送率)、カーネル未送信量、
  送信キュー滞留・破棄数・sendallブロック時間、受信キューイング
  遅延分布、DERP/直結と切替イベント、デフォルトIF、Pi CPU/温度、
  BTリンク品質/RSSI、SCOフレーム間隔分布、Live応答遅延分布、
  ゲート解放時刻・理由、相手/AI音声レベル分布。
- イベント: VM `relay_diag_vm` (2秒毎) / `relay_stall_vm`、
  Pi `relay_diag_pi` (5秒毎) / `relay_stall_pi` / `path_state` (15秒毎) /
  `path_transition`。停滞検出時はその場のTCP・経路・ルートを残す。
- summary末尾に `diagnosis` (判定セクション): 回線/経路・TCP/BT・Pi/
  Live/ゲート・音声レベルの各領域を culprit/suspect/ok/unknown で
  根拠付き提示し、`primary_next_fix` に次に直すべき箇所を1つ出す。
  Markdownサマリにも判定表が出る。sessions-indexにも
  mode・判定主因・破棄数・最大キューイング遅延が入る。
- 肥大防止: `call_end_snapshots` 上限10件、`tcp_stats_samples` 上限60件。
- 番号は末尾4桁のみ、Telecom dump の生文字列は保存しない（既存 sanitize 方針）。

## 安全ルール

- 発信前に番号・用件・質問を依頼者が承認する。承認なしでは発信できない
  （ジョブキューとCLIの二重ガード、Pi側でも番号と承認を再確認）。
- 冒頭の挨拶は最小限（例:「すみません、」）ですぐ用件へ移る。
  AIであることや依頼者の名前は冒頭で名乗らない。ただし相手から
  AIか・誰かと聞かれたら、正直に「AIアシスタントです」とだけ答え、
  依頼者の名前は聞かれても出さない。人間を装わない。
- 用件は確認のみ。予約・取り置き・購入の権限は持たせない。
- 回答は復唱して確認する。相手が言っていないことを補わない。
- 相手が断ったら謝って即終了し、再発信・かけ直しをしない。
- 通話上限5分（AUTO-STOP）。無音が続けば声かけ1回で終了する。
- 端末操作の一連の動作はホーム画面から開始し、ホーム画面で終了する。
- 録音・文字起こし・ログは依頼者の確認用のみ。公開しない。
- 秘密（APIキー、token）はファイル・ログに書かない。環境変数か
  権限600のファイルで渡す。ログでは秘密キーと電話番号をマスクする。

## セットアップ概要

1. Piに pipewire / wireplumber / libspa-0.2-bluetooth / adb を導入し、
   `51-musephone-hfp.conf` と `50-bluez-no-seat.conf` を
   `~/.config/wireplumber/wireplumber.conf.d/` へ配置する。
2. Android端末とPiをBluetoothペアリングし、通話音声プロファイルを
   有効にする。端末はUSBでPiへ接続し、ADB認可を済ませる。
3. Pi側に `~/.config/musephone/token`（権限600）を作成し、
   `musephone-bridge.service` をsystemd user serviceとして有効化する
   （unit は `%h/musephone/phone-call` = リポジトリルートの `phone-call` を前提。実機での新パス配備は未検証: `docs/audit-round8.md` U6）。
4. サーバ側で環境変数を設定する:
   - `GEMINI_API_KEY`: Gemini APIキー
   - `HTTPS_PROXY`: VM→Pi直結TCP（`link_direct.py`）が必須で読むruntimeプロキシURL
     （`https_proxy` でも可。ホストと認証情報だけを使い、CONNECT先ポートは
     Tailscale用の3130。URLのportはegress用3128のことがあり使わない）。
     `gemini_live.py` はegress用としてそのまま参照
   - `MUSEPHONE_PROXY_PORT`: Tailscale用CONNECTプロキシポートの上書き（任意。既定3130）
   - `MUSEPHONE_PI_HOST`: Piの到達可能アドレス
   - `MUSEPHONE_PI_USER`: PiのSSHユーザー名（token取得用）
   - `MUSEPHONE_SSH_KEY`: Pi接続SSHの秘密鍵パス（任意。既定 `~/.ssh/id_ed25519`）
   - `MUSEPHONE_SSH_PROXY`: SSH ProxyCommand（任意。設定時のみ `ssh_base` が挿入）
   - `MUSEPHONE_OPUS_LIB`: libopusのパス（任意。省略時は自動解決）
   - `MUSEPHONE_TOKEN`: Pi側 `pi_bridge.py` が環境変数でtokenを渡す場合に使用
     （未設定なら `~/.config/musephone/token`。VM側はSSHでそのファイルを読む）
   - `MUSEPHONE_BT_DEVICE_NAME`: Pi側BTデバイス名（任意。既定 `RaspberryPi`）
   - `LINE_FRIEND_NAME`: LINE発信先の友だち名（`line_call.py` / `line_call.sh` で必須）
   - `LINE_TEST_STORE`: LINE通話テストの店舗名（任意。既定 `テスト店舗`）
   - `MUSEPHONE_GEMINI_SURROGATE`: surrogate認証経路を使う運用環境のみ `1`
5. libopus が必要（`codec.py`）。Linux は `libopus.so.0`（例: `libopus0`）、
   macOS は互換ライブラリ（`brew install opus` 等、`libopus.0.dylib`）を
   自動解決する。見つからない場合のみ `MUSEPHONE_OPUS_LIB` で明示指定する。

## テスト

ネットワーク・実機不要のモックテスト（実録音フィクスチャを使う
一部テストは、録音を含めていないためskipされる）:

```sh
cd phone-call
python3 -m unittest discover -s tests
```

実測（ラウンド8後）: `Ran 519 tests` / `OK (skipped=5)`。
skip 内訳は録音フィクスチャ 4 + 実網 1。最新のゲート実測は `docs/audit-round8.md` を参照。

## 運用 (GH正本・クローン方式)

GitHub `feature/phone-call` を正本とし、VM/Piともクローンから取得して使う。
ローカルで直接コードを育てない。修正はGHへpushしてから各機で取得する。

1. GHを更新する (修正をcommit/push。秘密・個人情報・録音・ログは入れない)。
2. VM/Piでクローンまたは `git pull` する（リポジトリルートは `~/musephone` の想定）。
   ```sh
   git clone -b feature/phone-call <repo-url> musephone
   cd musephone/phone-call
   ```
3. 設定する: `musephone.env.example` を `musephone.env` (git管理外) に
   コピーして実値を入れ、`source musephone.env` する。
   秘密 (APIキー/token) は書かず、環境変数か権限600ファイルで渡す。
4. テストとdry-runで確認する。
   ```sh
   python3 -m unittest discover -s tests
   ```
   dry-runは発信なしでprecheck/BT再接続まで確認する経路を使う。
5. 発信は承認必須。店舗発信はジョブ承認、LINE発信は `--approved` と
   `LINE_FRIEND_NAME` の両方が無いと発信しない。再発信は勝手にしない。

LINE無応答上限は external 時180秒 (発信UI完了後から計測) を採用した。
150秒案はarm時点開始でUI操作約20秒を含むため、応答済みでも
`hangup_no_answer` になる実測があった。LINEは無料であり、
SCO待ちはPi watchdog (120秒→dial完了後45秒) が別途制限する。
