# phone-call 設計メモ（Phase 1〜現行構成、2026-12-20更新）

目的: Xperia Ace III SOG08（povo回線）から、AIが店舗へ在庫・価格確認の電話を
かけられる基盤を、無料ソフト＋既存機材だけで構築する。

## 構成

```
店舗 ←povo音声通話→ Xperia Ace III (SOG08)
                        ↑ Bluetooth HFP (SCO音声) / USB ADB (発信制御)
                     Raspberry Pi 4 (RaspberryPi, Debian 13)
                        ↑ Opus圧縮音声 + 制御 (Tailscale)
                     VM: Gemini Live（耳・口）+ Muse（頭脳・用件管理）
```

- 発信制御: Pi上の `call.py` がADB（USB接続）で `ACTION_CALL` を発行。
  通話状態は `dumpsys telecom` / `dumpsys telephony.registry` で監視。
- 音声経路: Androidは通常アプリに通話音声を渡さないため、Piを
  Bluetooth HFPヘッドセット役にしてSCO音声を受け渡しする（PipeWire/WirePlumber）。
- 頭脳: VM側でGemini Liveに接続。Piは音声の中継に徹する。

## 128kbps制約への対処

Piの回線はpovoテザリングで128kbps制限の可能性がある。

- PCM直送は不可: 16kHz/16bit mono = 256kbps（上りだけで超過）。
  Gemini Liveの入出力（16kHz in / 24kHz out）もそのままでは流せない。
- 対策: Pi⇔VM間はOpus mono 16kbpsで圧縮し（当初24kbps、実測で
  povo実効約60kbpsのため16kbpsへ。SCO 8kHzには十分）、VM側でPCMへ
  展開してGemini Liveへ渡す。100msバッチ送信＋プリバッファ500ms。
- 制御・文字起こしはテキストなので帯域をほぼ使わない。
- apt等の大きなダウンロードは回線が速いタイミング（自宅Wi-Fi等）に行う。
  実測（2026-12-20）: adb単体インストールでも数分以上かかる低速状態だった。

## 安全策（必須）

- 挨拶最小限: 冒頭でAIであることは名乗らず、「すみません、」程度で
  すぐ用件へ移る（本人恒常指示 2026-12-20）。相手からAIか・誰かと
  聞かれたら正直にAIアシスタントだと答える。人間を装わない。
  用件は本人の問い合わせ（在庫・価格・営業時間の確認）に限定し、
  予約・購入の権限は持たせない。
- 発信前承認: 番号・用件・質問リストを本人が承認してから発信する。
  勝手にかけない。かけ直しは1回まで、断られたら再発信しない。
- AUTO-STOP: 通話時間上限（既定5分、povo 5分かけ放題に合わせる）で自動切断。
  無音・想定外応答が続いたら切断して報告する。
- 録音・文字起こしは本人の確認用のみ。公開・目的外利用をしない。
- 秘密情報（APIキー等）はファイル・ログに書かない。環境変数か権限600のファイルで渡す。

## Phase分け

- Phase 1（今回）: 環境確認、設計、`call.py`（dry-run必須、実発信なし）、
  HFP設定案の作成。ペアリング等の本人操作が必要な所で止めて報告。
- Phase 2: BTペアリング＋HFP音声の疎通（本人スマホ操作あり）。
  自分の番号へのテスト発信で音声往復を確認。
- Phase 3: Opus中継＋Gemini Live接続、用件ジョブ（承認→発信→要約報告）の実装。
- Phase 4: 店舗への実発信（本人の明示指示・承認後）。

## 環境確認結果（2026-12-20）

- Pi: Raspberry Pi 4 Model B Rev 1.5、Debian 13 (trixie)、RAM 4GB、空き23GB。
- BlueZ 5.82、コントローラ電源ON、ペアリング済みデバイスなし。
- PipeWire/PulseAudio/oFono/adb/ffmpeg は未インストール。
  pipewire+wireplumber+libspa-0.2-bluetooth+adb で新規53パッケージ。
- Xperia SOG08 はUSB接続済み（lsusb確認）。adb認可状態はadb導入後に確認。
- ネットワーク: wlan0がXperiaテザリング（192.168.0.1）、usb0も存在。
  ping平均約59ms。ダウンロードは低速（128kbps級の可能性）。
- ユーザー pi-user は audio/sudo グループ所属、パスワードなしsudo可。

## Phase 1.5 追記（2026-12-20、VM側先行実装）

- 音声中継: TCP長さプレフィックス+12byteヘッダ(magic/ver/type/seq/ts)。
  当初UDP想定だったがVMでUDP送信が禁止されていたためTCP採用
  (24kbpsでは再送遅延も限定的、受信側で300ms超の古いフレームを破棄)。
  Opus mono 16kHz 24kbps 20msフレーム (当時。現行16kbps)、実測25.5kbps/方向。
  往復でも約61kbpsで128kbpsに収まる。コーデックはlibopus ctypes
  (VM/Pi共通、追加導入不要)、無い環境向けPCMモック差し替え可。
  ジッタバッファ+Opus PLCは実装・単体テスト済み(UDP採用時の保険)。
- Gemini Live: システムプロンプト(AI名乗り・用件限定・予約権限なし・
  5分上限)、setup/音声メッセージ構築、応答パース、24k->16k変換、
  AUTO-STOP管理を実装。ただし2026-12-20時点でこのキーで使える
  モデル一覧50件にLive系が無く、実接続は未検証(モックで配線検証。
  後の節で実接続検証済みと訂正)。
  テキスト生成経路は同キーで200確認済み。
- ジョブキュー: SQLite、queued->dialing->talking->done/failed。
  未承認ジョブはdialing不可(例外)、かけ直し1回まで、結果保存。
- テスト: tests/test_all.py 13件全通過。詳細は docs/decisions.md。

## 現行構成（2026-12-20、テスト発信・安定化・監査対応後）

- 経路: 店舗 ←povo→ Xperia ←BT HFP(SCO)→ Pi (PipeWire/WirePlumber、
  seat-monitoring無効化でヘッドレスでもbluez monitor起動)
  ←Tailscale直結TCP (SSH層なし、token認証)→ VM
  (Gemini Live gemini-3.8-live/thinking指定なし、VAD silence 500ms)。
  Pi回線はUSBテザリングのみ (wlan0切断でBT干渉回避)、実効約60kbps・
  RTT約330msが上限。
- 音声: Opus 16kbps、100msバッチ、プリバッファ500ms、EchoMute
  (AI発話中+テールは相手音声をLiveへ送らない)。
- bridge常駐: Pi側 `pi_bridge.py --serve` をsystemd user service
  (linger有効、Restart=on-failure) で常駐。SSH切断で死なない。
  tokenは `~/.config/musephone/token` (0600)、欠落時はfail-closed。
- 安全装置 (多層防御):
  - VM側: `--dial --approved` 両方必須 (test_call.py)、店舗入口
    store_call.py はjobs.py承認ガード+CLI --approvedの二重確認。
    未承認ジョブは発信段階に進めない。
  - Pi側: dial時に番号形式 (^0\d{9,10}$) と approved を再確認。
  - SCO watchdog: 発信後ノード無しのまま12秒で自動切断+報告
    (ScoWatchdog timeout=12秒。通話中のプロファイル切替はeSCO競合を
    踏むため廃止、切替はprecheck時のみ)。発信前precheck
    (BT完全再接続・card・call_state=0)。
  - 切断保証: セッション終了・VM切断・異常時に通話が残っていれば
    bridgeが必ず切断する。
  - 無音上限: 応答後45秒無音で一度声かけ、75秒で終了・切断。
    応答なし90秒で切断。AUTO-STOP 5分。
  - プロンプト安全条項 (AI名乗り・確認のみ・予約/購入権限なし・
    復唱・断られたら即終了・再発信/かけ直しなし) は差し替え時も
    強制付加される。
- 店舗入口: store_call.py enqueue (未承認登録) → approve (本人承認)
  → dial --approved。結果はjobs.dbに文字起こし保存、録音wav/記録md残置。
- 旧経路 (--transport ssh、pi_bridge --listen/既定逆転送、--allow-no-auth)
  および UDP/JitterBuffer は削除済み。現行は Tailscale直結TCP + token認証
  + pi_bridge.py --serve 常駐のみ (audio_relay.py BITRATE=16000)。
- 状態: テスト発信で通話・音声往復成立 (初回ブチブチ、対策後再テストは
  bridge死亡で無音→常駐化で対策済み)。店舗実発信の前に、対策後構成での
  再テスト発信1回による実音質・エコー・終了検出の確認が残る。

## 追記（2026-12-20夜、反響・応答前発話対策）

- 通話中音量制御: 発信後SCOノード起動時に音量キーを、
  dumpsys audioのSTREAM_BLUETOOTH_SCO bt_sco現在値から目標6へ
  合わせる回数だけ送る (job=10実測: 下げ6回で15->9、1回=1段、
  VOICE_CALL不変。現在値が目標未満なら上げkeyevent 24で戻し、
  現在値不明時は下げ15回で最小0へ頭打ち→上げ6回で確定)。
  目標6の根拠: 下限1のjob=11では相手RMS最大151でゲート不発・
  会話不成立 (反響は消えた)、音量15のjob=9では発話RMS数千で
  会話成立・反響あり。1段約2〜2.5dB推定で15->6は約18〜22dB低下。
  合わせてゲート閾値を450->180->60へ下げ (現行 SPEECH_RMS_MIN=60)、
  AGC上限を4->10->32倍へ引き上げた (audio_input.py: GAIN_MAX=32.0、
  第一声の初期ゲイン上限 GAIN_PRIME_MAX=24.0。呼出音誤解放対策に
  直近500msのトーン密度ガード追加)。Pi側wpctl sink低下はAndroidへ同期せず
  AI音声を小さくするだけだったため廃止。
- 応答前発話抑制: ゲート解放前のLive再接続では継続指示を送らない。
  応答前に始まったAIターンは途中でゲートが開いてもターン終了まで
  破棄し、会話記録・段階判定に入れない (job=10対策)。
