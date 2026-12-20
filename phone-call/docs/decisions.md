# 決定事項・実測根拠一覧 (phone-call)

コード内コメント・docstring・テストに散在する裁定理由と実測値を集約した。コード読解前の索引として使う。日付は特記なき限り 2026-12-20。数値は当時の実測・推定であり、コードの現行定数とズレがある箇所は §12 に明記。

## 1. 回線・帯域

- Pi回線は povo テザリングで 128kbps 制限の可能性。USBテザリングのみ使用 (wlan0切断でBT干渉回避)。実効約60kbps・RTT約330msが上限。
- PCM直送不可: 16kHz/16bit mono = 256kbps (上りだけで超過)。Gemini Live の入出力 (16kHz in / 24kHz out) もそのままでは流せない。
- 採用: Pi⇔VM間は Opus mono 16kbps、20msフレーム(320サンプル)、100msバッチ(5フレーム連結)、プリバッファ500ms。当初24kbps→povo実効約60kbpsの実測で16kbpsへ (SCO 8kHzに十分)。
- フレーム小分け送信はSSH/TCPオーバーヘッドで双方向合計が128kbpsを超え実時間に追いつかなかった (ジッタ実測) → 5フレーム連結で解消。
- トランスポートは TCP (12byteヘッダ: magic/ver/type/seq/ts、長さプレフィックス)。当初UDP想定だったがVM環境でUDP送信禁止を実測 (PermissionError)。受信側で300ms超の古いフレームを破棄。24kbpsではTCP再送遅延も限定的と判断。
- コーデックは libopus ctypes (VM/Pi共通、追加導入不要)。無い環境向けに PcmMockCodec 差し替え可 (帯域超過のため本番不可)。
- apt等の大型ダウンロードは回線が速い時間帯に実施。adb単体インストールでも数分以上かかる低速状態を実測。

## 2. 音声経路・BT/SCO

- Androidは通常アプリに通話音声を渡さないため、Androidを Audio Gateway (AG)、Piを Bluetooth HFP Hands-Free (HF) ヘッドセット役にして SCO音声を取得。PipeWire/WirePlumber、bluez5.roles既定に hfp_hf 含む、hfphsp-backend既定 native。ATコマンドは最小限、発信・切断・DTMFはADB。
- 現行設定 `51-musephone-hfp.conf` は `bluez5.hfphsp-backend = "ofono"` を採用 (2026-12-20、native の transport 再生成 race 回避。backend 選択は設定ファイルのみでコード分岐なし)。headless 用に `ofono-musephone.conf` を `/etc/dbus-1/system.d/` へ配置し HandsfreeAudioAgent 登録を許可。ロールバックは backend=native + wireplumber再起動 + ofono停止。
- `seat-monitoring` 無効化 (50-bluez-no-seat.conf) でヘッドレスでも bluez monitor 起動。
- precheckの順序: go_home → bluezノード/call_state取得 → 状態0なら毎回BT完全切断→Xperia発再接続 (BtResetter) → 必要ならプロファイルを audio-gateway へ → 検証。
- BtResetter の理由: eSCO二重セットアップ競合 (bluez#2987等) はACLを切るまで回復せず、残存ノードが無くてもSCOが開かない (store-call-3: クリーン状態から発信しても未出現、成功した4回目は接続直後の初回通話)。残存検出時だけでなく毎回ACLを張り直し「接続直後の初回通話」条件を作る。
- Pi発の `bluetoothctl connect` / `ConnectProfile` は実測で常時タイムアウト (42秒で le-connection-abort、SDP record timeout)。再接続はXperia側 Bluetooth設定画面をADB UI操作 (uiautomator dump + tap) で行う。詳細画面ではタイトルではなく「接続」ボタン中心をタップ (詳細画面でタイトル連打し再接続2回失敗の実測)。別デバイス詳細画面なら誤接続防止で None。再接続待ち connect_wait=30s、card待ち card_wait=15s、poll 0.5s、切断後2秒待機。discoverable/pairableは成功有無に関わらず必ずoffへ戻す。
- コントローラ固着: command tx timeout連発で hci0 が DOWN、power on も失敗。hci_uart_bcm の serdev unbind/bind でファームウェア再ロードし復旧 (sudo -n)。接続失敗時に1回だけ復旧して再試行。
- 通話中のプロファイル切替を廃止: 通話中切替は eSCO二重セットアップ競合を踏む方向。プロファイル切替は precheck (idle時) のみ、audio-gateway → headset-audio-gateway の順に試行。
- ScoWatchdog: 発信後ノードが揃わないまま12秒で timeout (切断+VMへ sco_timeout 報告)。旧5秒プロファイル切替は廃止。ノード揃えば以後発火しない。
- 発信後に現れたノードでのみ recorder/player を起動。発信前は起動しない (残存ノードに張り付き実SCOが開かない store-call-2)。ノード消滅で停止、別ノードへ交替で再起動。
- dial時のPi側多層防御: 番号形式 `^0\d{9,10}$` と approved=True を再確認 (不備は dial_rejected reason=number_or_approval)。precheck後に残存SCOノードがあれば発信拒否 (dial_rejected reason=residual_sco_nodes)。
- 切断保証: ensure_hangup が発信済みかつ call_state!=0 なら必ず切断。VM切断・異常終了時も finally で実行。
- go_home (keyevent 3): 一連の動作 (precheck/BT再接続/発信/終了) をホーム画面から開始しホーム画面で終える本人恒常指示。precheck開始時とセッション終了時に実行。
- --serve 常駐: systemd user service、SIGHUP無視。SSH切断SIGHUPで bridge が死んだ再テスト失敗の対策。token は `~/.config/musephone/token` (0600)、欠落/空は fail-closed。--serve/--listen で --allow-no-auth は拒否。

## 3. 音量制御 (反響対策)

- 本人フィードバック: 自分の声だけ反響 (AI音声は反響なし)。
- settings値書き換えは AudioService 実音量に効かないと実測 (VOICE_CALL 7/7・BT_SCO 15/15のまま) → precheckの音量最小化処理は廃止。
- `cmd media_session volume` も AppOps 不具合で不可。
- 残る手段は通話中音量キー (keyevent 25=下げ / 24=上げ)。job=10実測: キー6回で STREAM_BLUETOOTH_SCO bt_sco 15→9 (1回=1段)、VOICE_CALL不変。1段約2〜2.5dB推定。SCOは Min0/Max15。
- Pi側 wpctl sink 0.5 は job=10 で Android 側への同期を確認できず、AI音声を相手へ小さくするだけだったため廃止。
- 発火条件: 発信済み + call_state==2 (offhook) + 発信後に起動した新ノードで recorder/player 稼働中 + 未実行、の1回だけ。通話外で送ると MUSIC 音量が下がるだけなので送らない。
- 目標値 6 の根拠:
  - job=9 (音量15): 発話RMS数千 (p95約5800)、会話成立・反響あり。
  - job=11 (下限1まで下げ): 相手音声RMS最大151でゲート閾値450に届かず会話不成立 (反響は消えた)。
  - 1段約2〜2.5dB推定で 15→6 は約18〜22dB低下 (振幅約0.08〜0.13倍)。発話RMSは数百程度に落ちるが、ゲート閾値180化 + AGC強化で第一声を拾える見込み。
  - test-call4/job=9 録音を0.09倍にスケールした事前検証: 呼出音では解放されず発話で解放。目標5 (約0.06倍) では解放されなかったため6を採用。反響が残れば5、ゲート不発なら7へ段階調整。
- 実音量の現在値 (dumpsys audio の STREAM_BLUETOOTH_SCO bt_sco) から差分だけ送る。15→6は下げ9回、9→6は下げ3回。目標未満 (job=11後の1等) は上げて戻す (1→6は上げ5回)。現在値不明時は下げ15回で最小0へ頭打ち→上げ6回で確定。
- 音量制御結果は before/plan/presses/keyevent_rcs/after_keyevent を記録し volume_control イベントでVMへ通知。

## 4. 音声入力処理 (audio_input.py)

実測根拠は test-call4-user.wav (test-call4) と job=11/12。

- 問題: 応答前の呼出音 (400Hz/880Hzトーン、RMS最大約7800) が Live に送られ、相手の第一声 (「依頼者です。」RMS約2400) の文字起こしが崩れた。録音再生検証では発話区間切り出し+ピーク正規化×1.97で正確に認識。
- 実測 (test-call4-user.wav):
  - 呼出音区間: RMS 6700〜8000、クレストファクタ (peak/RMS) 約2.3、スペクトル集中度 (最大ビン電力/全電力) 0.49〜0.60、ピーク400/880Hz。別表記で呼出音のクレスト実測1.5〜2.3、集中度0.45〜0.66。
  - 発話区間 (5.5〜6.2秒): 100ms RMS 1000〜4300、クレスト約5.5 (別表記2.0〜5.4)、集中度0.43以下 (発話は概ね0.44以下)。
  - 無音区間RMSはほぼ0 (job=11でも0〜3)。
- ゲート閾値: SPEECH_RMS_MIN=60 (旧450→180→60)。job=12 (SCO目標6) は発話フレーム中央値RMS約390、静かな相手・子音は100未満もありうるため60へ。無音誤解放余地は小さい。
- 呼出音判定 is_tone_frame: TONE_RMS_MIN=40、TONE_CREST_MAX=2.6 (純音1.41、呼出音実測1.5〜2.3、発話2.0〜5.4)、TONE_CONC_MIN=0.45 (呼出音実測0.45〜0.66、発話概ね0.44以下)、TONE_FREQ_BANDS=350〜450Hz / 800〜950Hz (呼出音は400/880固定、発話は150Hz付近等を変動。150Hz集中の発話を誤判定しないため帯域限定)。DFTビン50Hz刻み100〜2000Hz、Hann窓。
- ゲート解放: GATE_SPEECH_FRAMES=8 / GATE_WINDOW=12 (直近12フレーム中8=160ms発話)。
- トーン密度ガード: 閾値180化でトーン判定境界の呼出音フレームが発話扱いされ誤解放 (test-call4実録音で0.92秒で解放)。直近 GATE_TONE_WINDOW=25フレーム (500ms) にトーンが GATE_TONE_MAX=3 以上あれば解放保留。呼出音停止後500msで解放され第一声はリングバッファから送る。
- リングバッファ: RING_FRAMES=40 (800ms)、解放時に発話開始の FLUSH_PREROLL=5 (100ms) 前から正規化してまとめて返す。バッファ発話RMSの中央値で初期ゲイン prime (二乗平均は大フレームに引かれ初期ゲイン不足のため)。
- ゲート前・EchoMute中の出力はデジタル無音ではなく微小ディザ (決定的LCG、振幅±30、RMS約17、発話判定閾値60未満) に置換。
  - 根拠: 全ゼロ無音を送り続けると Live 切断を実測 (無音20秒プローブは約2秒で切断、微小ノイズ±30は20秒生存、faithfulプローブ冒頭無音切断3.3秒とも一致)。
- AGC (GainNormalizer):
  - TARGET_RMS=4000 (約-18dBFS)、GAIN_MIN=0.4、GAIN_MAX=32 (約30dB)、GAIN_PRIME_MAX=24、GAIN_INIT=1.5、AGC_RMS_MIN=35 (ゲート閾値未満でもAGC更新)、EXPANDER_RMS=30 (未満は比例減衰、無音・微小ノイズの増幅防止。発話の尾はRMS30以上で通常ゲイン)。
  - job=12 は発話中央値RMS約390で約10倍必要。より静かな相手 (RMS125) でも目標へ届くよう上限32倍。旧記述に「上限4→10倍」があるが現行は32。
  - 平滑化: 大きい音へは速く追随 alpha=0.35、小さい音へは緩やか alpha=0.12。
  - 変化率: 上げ +4%/frame (約+0.34dB、8→24倍を発話約0.6秒で到達)、下げ -10%/frame。旧+0.02/frame絶対値では高ゲイン域の目標到達が数秒遅れた。
  - ソフトクリップ SOFT_CLIP=24000 (超はtanhで圧縮)、HARD_LIMIT=31000、出力は±31000へクランプ。
- 出力側エクスパンダ併用でノイズ増幅は限定的。

## 5. 会話制御 (conversation_control.py / test_call.py)

### 待機ナレーション破棄 (job=5)
- 背景: store-call-5 / job=5。相手名乗りが「ここからファイルに」と崩れ、AIが店舗名を認識できず「名乗るまで待機します」等の内部状態を音声で読み上げ続け用件提示に進めなかった。
- 3層対策: プロンプト台本+想定語彙 / NarrationFilter / GreetingFallbackMonitor。
- NarrationFilter: ターン冒頭のAI音声を保留し、出力文字起こしで narration 判定ならターンごと破棄。音声と文字起こしの到着順は前後する (job=5実測: 1ターン目は音声が文字起こしより0.78秒先行、2・3ターン目は文字起こしが先行) ため判定付くまでバッファ。hold_timeout=1.2秒で判定不能なら解放 (fail-open、無音通話防止)。保留はターン冒頭のみ。
- NARRATION_MARKERS: 待機します/待機中/待機して/無音で待/無音のまま/名乗るまで/名乗りがない/名乗りが聞き取れ/相手が店舗/相手が名乗/店舗名を名乗/内部状態/システムプロンプト/指示に従/ルールに従/引き続き無音/まだ店舗/明確な名乗り。「お待ちしております」は正当な声かけなので除外。
- LEGIT_MARKERS: AIアシスタントです/お忙しいところ/すみません/もしもし/お電話口/ありがとうござい/承知いたし/確認させて/確認のお電話/失礼いたし/かしこまり。
- 判定: narration が legit より先、または括弧書き独白「（…）」「(…)」で開始 → narration。マーカーなしで8文字以上の通常発話は legit 解放。

### 挨拶フォールバック (GreetingFallbackMonitor)
- 根拠: 正常時は相手発話終了から約0.8〜1.4秒でAI挨拶開始 (遅延実験・job=5実測)。
- 条件: ゲート解放から7.0秒、かつ相手の最終発話活動から4.0秒経過しても正当AI発話が解放されない → fallback_greeting 指示を1回。相手が長く話している間は期限延長。指示後も始まらなければ8.0秒後にもう1回だけ (max_fires=2)。
- FALLBACK_INSTRUCTION: 名乗り認識有無に関わらず今すぐ挨拶と用件、待機・内部判断は発話しない。

### EchoMute
- SCO経路でAI音声が相手側マイク/内部経路で戻り Live が自己応答するループを実通話で確認。
- AI音声フレーム送信のたびに時刻を記録し、最後の送信から tail=0.4秒は相手音声を Live へ送らずディザに置換。再生見込みはフレーム数×20ms + prebuffer=0.5秒 (Piプリバッファ分) で積み上げ。
- 代償: AI発話中の相手割り込み (バージイン) は拾えない。

### 無音・上限監視
- SilenceMonitor:
  - 根拠: 店舗の保留は通常30〜60秒程度で戻る。povo通話料は30秒22円 (30秒単位) で無音待機は課金、AUTO-STOPは5分。
  - 相手発話・AI発話後に無音45秒 (nudge_after) で一度だけ声かけ (「お電話口でお待ちしております」)。nudge後のAI発話では数え直さない (75秒上限を守る)。
  - 無音75秒 (hangup_after) で終了・切断。応答前は発信から90秒 (no_answer_after) で切断 (携帯網呼び出しは通常60秒前後で留守電/圏外案内へ)。
- ScoSilenceMonitor: offhook後10秒間、相手RMSピークがほぼ0 (<20。呼出音・発話・環境音はいずれも大きく超える) かつゲート未解放なら SCOリンク不成立とみなし切断。
  - 根拠: 成功した4回目は発信1.6秒後にSCOノード出現し呼出音が入った。6回目は残存ノードで呼出音すら入らずRMS 0〜1の完全無音が26秒続いた。povo 30秒単位なので10秒で切れば1単位。
- AUTO-STOP: MAX_SECONDS=300秒 (5分、povo 5分かけ放題に合わせる)。test_call の監視ループと gemini_live.SessionController の両方で上限。
- ゲート解放契機: 入力側 InputProcessor の解放、または user 文字起こし到着。解放時に silence/greeting/stage を更新。
- 応答前発話抑制 (_pre_gate_ai_suppressed): job=10 (応答なし発信) で呼出中に Live 切断→再接続時の継続指示でAIが呼出音に用件を発話。音声はゲートで破棄されたが会話段階が purpose へ誤って進んだ。
  - 対策1: ゲート解放前の再接続では継続指示を送らない (live_reconnect_waiting_gate)。
  - 対策2: 応答前に始まったAIターンは途中でゲートが開いてもターン終了まで破棄し、会話記録・段階判定 (文字起こし・音声) に入れない。_play_ai_pcm でも最終防衛として破棄。ターン完了時に pre_gate_ai_turn_discarded を記録。
- ディザ置換: ゲート前・EchoMute中の「無音」を微小ディザに置換 (§4参照)。デジタル無音連続送信で Live 切断される問題への対策。

## 6. 会話段階・完了判定 (ConversationStageTracker / store_call.py)

- 背景: job=6 で挨拶途中に Live 切断しても「会話成立」で done になった。
- 段階: waiting → greeting → purpose → awaiting_answer → answer → repeat → closing / declined / voicemail。
- PURPOSE_MARKERS: 在庫/値段/価格/お値段/教えていただけ/確認させて/聞き取りやすい/遅延は気になり。
- REPEAT_MARKERS: ですね/承知いたし/かしこまり/分かりました/わかりました。
- CLOSING_MARKERS: ありがとうございました/失礼いたします/失礼します/テストを終了。
- DECLINE_MARKERS: お断り/対応できません/対応いたしかね/AIとは/AIとの通話は/お答えできません。
- VOICEMAIL_MARKERS: 留守番電話/留守電/メッセージをどうぞ/発信音の後/おかけ直しください。
- 完了判定 purpose_completed: 相手が declined / voicemail (正当な結末)、または purpose_at・answer_at・repeat_at が全て立つ (用件提示+相手回答+復唱到達)。
- 会話成立判定: ゲート解放済み、かつ user 文字起こしが1件以上あること。無音・ゲート未解放は成立扱いしない (store-call-2)。
- store_call.py の失敗名:
  - 会話不成立: error `no_conversation: {failure_reason|no_conversation}`
  - 目的未達: `purpose_incomplete:stage={stage}` (挨拶途中切断等を成功扱いしない job=6)
  - orchestrator例外: `orchestrator error: {e}`
  - orchestrator rc≠0: `orchestrator rc={rc} {failure_reason}`
- Orchestrator の failure_reason 名: dial_rejected:{reason} / sco_timeout / sco_silence / live_lost:{why} / no_conversation / purpose_incomplete:stage=... / orchestrator_error:{型名} / live_lost:reconnect_exhausted / live_lost:reconnect_failed。
- 要約 (summary) は文字起こしの user 発話抜粋。判断・要約確定は Muse 側の責務。

## 7. Gemini Live (gemini_live.py / test_call.py)

- モデル: `models/gemini-3.8-live`。thinking指定なし (DEFAULT_THINKING=None)。3.8-live は thinkingLevel 非対応で setup 1007 拒否を実測。
- 選定経緯 (2026-12-20 遅延実験):
  - 旧 native-audio は応答遅延2.5〜4.0秒、新世代Liveは約0.8秒。
  - gemini-3.1-flash-live-preview は数値文字起こし完全一致+復唱実施で最良だったが、当初本人判断で gemini-4-live + thinking=low を採用。
  - gemini-4-live は実通話 job=6/7/8 で3回連続 Live 切断、再現プローブでも切断頻発。本人指示で 3.8-live へ変更。
  - 3.8-live: 実通話パターン再現で切断なし完走、遅延0.73/0.79秒、数字認識・復唱正確、customVocabulary実効。
- 言語既定 ja-JP: 言語未指定だと相手の日本語発話がスペイン語様に誤認された (test-call4)。input/outputAudioTranscription の languageCodes と speechConfig.languageCode に指定 (ヒントであり厳密固定ではない)。
- VAD: silenceDurationMs=500、startOfSpeechSensitivity/endOfSpeechSensitivity=HIGH、prefixPaddingMs=20、disabled=False。言い淀みで割り込まない実測。
- customVocabulary: ジョブの purpose/questions/vocabulary から店舗名・商品名を抽出し最大100語 (抽出は100件上限、公式推奨100語以下、API最大1000語)。3.8-live で実効性確認。
- sessionResumption: setup に `sessionResumption: {handle: 最新handle or None}`。sessionResumptionUpdate は resumable=True かつ newHandle 非空のときだけ上書き (公式仕様)。handle は終了後2時間有効。ログは末尾4文字にマスク。
- 発信前接続: connect_with_retry (attempts=3、backoff 2/4秒)。発信後はリトライせず切断時hangup (呼び直さない)。
- setup完了まで音声を送らない: 発信前にSCOノードが残っていると音声フレームが流れ続け、setupより先に realtimeInput を送ってサーバが close 1007 "First message in the stream must be a setup message" で切断 (store-call-1、setup_probe race2で再現)。RealLiveClient.ready ガード + send_audio が False。send_json は ready 前例外。
- setup実測約1.3秒。通話中Live再接続上限 LIVE_RECONNECT_MAX=2回、全体予算 LIVE_RECONNECT_BUDGET_S=15秒 (povo 30秒単位・無音通話を長引かせない)。予算超過・失敗尽きは live_lost で切断報告。
- 再接続: 旧ハンドル保持していれば resumption handle で再開 (失敗時は handle を捨て次回は新規接続+会話文脈テキスト)。handle無しは transcripts から `_context_handoff_text` を送る。
- 再接続前ゲート未解放時は継続指示を送らない (job=10対策、§5)。
- 再接続中の相手音声は `_live_audio_buffer` に最大750フレーム保持し再接続後に先に流す。
- 再接続後の継続指示: handle再開は「接続が回復しました。先ほどの発話の続きから自然に再開…最初から名乗り直さない」。新規は会話履歴+台本続き。ゲート解放済みのみ。
- 24kHz出力は VM側で線形補間リサンプルして16kHzへ。
- 安全条項 SAFETY_CLAUSES: system_prompt 差し替え時も必ず末尾に強制付加。
  - AI名乗りは冒頭でしない (挨拶最小限、例「すみません、」)。AIか・誰かと聞かれたら「AIアシスタントです」とだけ答え依頼者名は出さない。人間を装わない。
  - 確認のみ、予約・取り置き・購入・個人情報開示の権限なし。
  - 回答は復唱確認、相手が言っていないこと (税込/税別等) を補わない。
  - 断られたら謝って即終了、再発信・かけ直ししない。
  - 留守番電話・自動音声案内は用件を残さず終了。
  - 通話は5分以内 (MAX_CALL_SECONDS=300)。

## 8. 安全ガード・承認フロー

- 承認多層ガード:
  1. VM CLI: test_call.py は `--dial` と `--approved` 両方必須 (`--dial` 単独は rc=2)。Orchestrator(dial=True, approved=False) は ValueError。store_call dial は CLI `--approved` 必須。
  2. DB: jobs.py は approved=False のジョブを dialing に進めない (ApprovalRequired例外)。enqueue は既定 approved=False。approve で approved=1。
  3. Pi側: dial ctrl で NUMBER_RE (`^0\d{9,10}$`) と approved is True を再確認、不備は dial_rejected。precheck後の残存SCOノードでも拒否。
- 番号正規化: call.py は空白・ハイフン・括弧除去、+81 は 0 に置換、JP_NUMBER=`^0\d{9,10}$`。実発信は `--execute` と `--approved` 両方必須 (既定dry-run)。
- かけ直し: jobs.MAX_ATTEMPTS=2 (初回+1回)。attempts>=2 で dialing 遷移不可。各回とも承認必須。断られたら再発信しない (プロンプト条項)。
- 用件限定: 在庫・価格・営業時間等の確認のみ。予約・購入権限なし。
- 録音・文字起こしは本人確認用のみ、公開・目的外利用しない。
- 秘密は環境変数か0600ファイル。token は HMAC比較、ログ・APIキーはヘッダ/環境変数のみ。

## 9. ジョブ・入口・保存物

- jobs.py: SQLite。状態 queued/dialing/talking/done/failed。
  - 遷移: queued→dialing/failed、dialing→talking/failed/queued (queued戻し=再試行)、talking→done/failed、done/failed は終端。
  - カラム: id, destination, purpose, questions(JSON), approved, state, attempts, transcript, summary, error, created_at, updated_at, vocabulary(JSON、後付けALTER)。
  - 未承認ジョブは dialing 不可。attempts上限2。
- store_call.py フロー:
  1. enqueue: `--number --purpose --question ... [--store] [--vocab]`。番号形式検証、質問最低1、未承認で登録。想定語彙表示。
  2. approve --job ID: 本人承認。
  3. show --job ID: ジョブ・生成プロンプト・文字起こし表示。
  4. dial --job ID --approved: CLI承認+DB承認の両方。dialing→talking遷移後 Orchestrator 実行。完了時 done、会話不成立/目的未達/rc≠0は failed。
- Orchestrator (test_call.py) 実行フロー:
  - direct 経路: SSHで token 取得 (`~/.config/musephone/token`)、bridge direct (Tor プロキシCONNECT経由) へ接続、auth、ready待ち、ping(clock sync)、precheck要求/待機、dial要求。Live接続成功後に dial (setup遅延を相手に待たせない)。監視ループ 0.5秒。終了時 stop ctrl、Live close、save、summary。
  - 保存物:
    - `jobs.db` (store_call)
    - `{prefix}-user.wav` / `{prefix}-ai.wav` (16kHz mono PCM16)
    - `{prefix}-transcript.md` (見出し・宛先末尾4・計測値・文字起こし・イベント)
    - `{prefix}-summary.json` / `{prefix}-summary-{stamp}.json` と .md (計測サマリ)
    - `sessions-index.jsonl` (セッション横断1行JSON、1MB超で.1退避)
    - `{prefix}-events.jsonl` (VM側 EventLog)
    - Pi側: `session-{stamp}-{pid}-{rand}-events.jsonl`、`session-*-user.raw` / `session-*-ai.raw`、`session-*-btmon.btsnoop/.txt`、`session-*-kernel.log`、`pi-bridge.log` (1MBローテーション)
  - prefix は既定 test-call、店舗は store-call-{job_id}。

## 10. 計測・観測・ログ

- TimingTracker マーク/スパン: cred_fetch、bridge_connect、login、precheck_total、live_setup、dial_to_offhook、offhook_to_sco_nodes、offhook_to_recorder、offhook_to_player、offhook_to_gate、gate_to_first_ai、dial_to_first_ai、call_duration、hangup_to_idle、idle_to_bridge_end、save、total。Pi側も session_start/dial_received/dial_sent/offhook/call_idle/hangup_received/sco_nodes_first 等。
- JitterEstimator: RFC3550式 (jitter += (|interval-20ms| - jitter)/16)、到着間隔・バッチ間隔の分布 (mean/p50/p95/p99/min/max)、60ms超gap数、seq欠落・順序逆転。
- Distribution: cap=20000、超過時は半分へ間引き stride二倍。SecondSeries: 1秒バケット最大900。TurnTracker: 発話RMS>800、発話終了0.5秒無音、応答遅延ms分布。StateTransitions: 遷移最大500件。append_index は1MB超で退避。
- 観測 (observability.py SystemSampler): 5秒間隔。CPU (/proc/stat)、MemAvailable/Total、thermal_zone0温度、load1、usb0/wlan0/eth0 rx/tx差分、Tcp RetransSegs差分、hcitool lq/rssi (MACは接続中デバイスのみ)。service_states: pipewire/wireplumber/musephone-bridge の is-active (開始/終了時)。android_snapshot: dumpsys telecom の音声ルート、bluetooth_manager のHFP状態 (最大20件保持)。本番経路 (capture_btmon) のみadb実行。集計は min/max/avg/last のみ。
- btmon: 本番セッション中 `sudo -n btmon -w` でHCIログ保存、停止時にデコードフィルタ (SCO/Synchronous/unknown connection/Disconnect/Connection Complete/Reject/Error/status/HCI Command/HCI Event、最大2000行) とカーネルログ (Bluetooth/hci 関連、直近500行) を残す。btmonはroot権限必要 (一般ユーザーはbind不可を実測)。btsnoopにSCO音声が含まれるため保持は直近10セッション (prune_btmon_files が btsnoop/txt/kernel.log を一括削除)。
- raw音声はセッションごとに別名 (stamp-pid-乱数3byte) で上書きしない。
- 計測: Piシステム/ノード間隔/音量制御/before-after dumpsys。VM側: フレーム到着統計・1秒ごと audio_stats、EchoMute遷移、Live切断スナップショット (接続秒数・受信数・最終メッセージ種別・goAway・resumable・handleマスク)、echo_correlation (job=6実測 最大0.06で混入なし)。clock_sync は ping/pong のNTP式オフセット・RTT。
- 構造化ログ EventLog: JSONL 各行 `{ts(ISO8601), t_rel, side(vm|pi), session, event, data}`。2MB超で1世代 `.1` 退避。ログ肥大防止のため種別カウント/集計。
- sanitize: キー名に token/auth/key/secret/password/credential を含む辞書項目を除去。文字列は UUID形式 (resumption handle等) を `***末尾4`、電話番号 `\b0\d{9,10}\b` を `***末尾4` にマスク。数値・bool・Noneは保持。
- テスト: ネットワーク・実機・実発信なしのモックテスト群。録音フィクスチャ未同梱の一部はskip。

## 11. 旧経路 (削除済み)

- 旧経路は削除済み (2026-12-20 時点の残置を削除): `test_call.py --transport ssh`、`pi_bridge.py --listen` / 既定逆転送、`--allow-no-auth`、`UdpSender` / `UdpReceiver` / `JitterBuffer`。
- 現行は Tailscale直結TCP + token認証 + `pi_bridge.py --serve` 常駐のみ。`--serve` で token 必須 (fail-closed)。
- `audio_relay.py` の TCP は本番採用 (MAX_FRAME_AGE_MS=300)、`BITRATE=16000` 化済み。`codec.py` 切り出し時の既定 `BITRATE=24000` は残置だが、稼働箇所 (`test_call.py` / `pi_bridge.py`) は `OpusCodec(bitrate=16000)` を明示。
- link_direct.py: VMはtailnet非参加、runtimeプロキシの HTTP CONNECT (port 3130 = Tailscale) のみ。UDP/ICMP不通を実測。SSH逆転送は CONNECT→SSH→逆転送TCPの二重包装、直結は1枚少ない。プロキシ認証情報は環境変数から読みログ・保存しない。token取得のみSSH (`cat ~/.config/musephone/token`)。

## 12. 未検証・残課題・記述ズレ

- DESIGN.md 記載の未確認: 店舗実発信の前に「対策後構成での再テスト発信1回による実音質・エコー・終了検出の確認」が残る。テスト発信は初回ブチブチ→対策後再テストは bridge 死亡で無音→常駐化で対策、の経緯。
- 目標音量6は事前検証 (0.09倍スケール) ベース。実回線で反響が残れば5、ゲート不発なら7へ段階調整する前提。
- 実回線での Live 再接続の完全検証はテスト発信・モック中心 (実通話切断後の再接続テストが残課題)。
- ofono は採用済み (2026-12-20、`51-musephone-hfp.conf` で backend=ofono、`ofono-musephone.conf` の D-Bus policy 適用済み)。実通話での SCO 出現は未確認。
- コード内記述のズレ (コード値が正)。以下は docs/docstring 修正で解消済み (履歴として残す):
  - [解消済み] DESIGN.md「AGC上限を4->10倍へ上げた」および pi_bridge.py 音量コメント「AGC最大10倍」は旧値。現行 audio_input.GAIN_MAX=32.0 (GAIN_PRIME_MAX=24.0)。→ DESIGN.md は 4->10->32倍へ修正済。
  - [解消済み] DESIGN.md「SCO watchdog: 発信後5秒ノード無しでプロファイル切替試行、12秒で自動切断」は旧仕様。現行 ScoWatchdog は切替を廃止し12秒 timeout のみ (precheck時のみ profile switch)。→ DESIGN.md 修正済。
  - [解消済み] audio_relay.py docstring/既定 BITRATE=24000 は旧記述。稼働コードは 16000 明示。→ audio_relay.py は BITRATE=16000 化済 (codec.py の既定24000は残置、§11参照)。
  - [解消済み] audio_input.py 冒頭 docstring「ゲート解放前は無音を返す」は旧記述。現行は微小ディザ返却。→ audio_input.py docstring 修正済。
  - [解消済み] mock_call.py docstring の「相手が店舗名を名乗るまで待機」は旧プロンプト。現行は「名乗りが聞き取れなくても第一声が終わったら挨拶と用件へ進む」。→ mock_call.py docstring 修正済。
  - [解消済み] DESIGN.md の Phase 1.5 節 (2026-12-20時点) は「Live系モデル無し・実接続未検証」とあるが、同ファイル後段に実接続検証済みと訂正あり。gemini_live.py も訂正記載。→ DESIGN.md に「後の節で実接続検証済みと訂正」注記追加済。

## 13. 出典表

| 節 | 出典 (ファイル・関数/節) |
|---|---|
| 1 回線・帯域 | DESIGN.md「128kbps制約への対処」「Phase 1.5 追記」「現行構成」; audio_relay.py 冒頭 docstring・`TcpSender`・`TcpReceiver`; `musephone.common.framing` `pack_frame`・`unpack_frame`; pi_bridge.py 冒頭 docstring・`Bridge.__init__`・`Link.send_batch`; link_direct.py 冒頭 docstring・`connect_direct` |
| 2 音声経路・BT/SCO | DESIGN.md「構成」「現行構成」; README-HFP.md「方式の判断」「手順」「落とし穴」; pi_bridge.py 冒頭 docstring・`Bridge.__init__`・`Bridge.on_ctrl`・`Bridge.ensure_hangup`・`Bridge.hangup`・`Bridge.start_recorder`・`Bridge._on_recorder_eof`・`Bridge.start_player`・`Bridge._sync_audio`・`Bridge._sampler_loop`・`Bridge._node_poller`・`Bridge._state_poller`・`Bridge.run`・`main`; test_call.py `Orchestrator` (`SilenceMonitor` / `ScoSilenceMonitor`); tests/test_sco_residual.py `TestBtResetter`・`TestScoSilenceMonitor`; tests/test_sco_watchdog.py `TestScoWatchdog`; tests/test_go_home.py `TestGoHome` |
| 3 音量制御 | pi_bridge.py `Bridge.pi_metrics`・`Bridge.on_ctrl`・`Bridge._volume_control_async`・`Bridge._sync_audio`; DESIGN.md「追記（2026-12-20夜、反響・応答前発話対策）」; tests/test_volume_control.py `TestParseStreamVolumes`・`TestVolumeKeyPlan`・`TestSendVolumeKeys`・`TestWpctlSinkRemoved`・`TestSettingsMinimizationRemoved` |
| 4 音声入力 | audio_input.py 冒頭 docstring・定数群 (`SPEECH_RMS_MIN` / `GATE_*` / `RING_FRAMES` / `TARGET_RMS` / `SOFT_CLIP`)・`is_speech_frame`・`GainNormalizer`・`InputProcessor`; dsp.py 定数群 (`TONE_*`)・`spectral_concentration`・`is_tone_frame`; DESIGN.md「追記（2026-12-20夜、反響・応答前発話対策）」; tests/test_audio_input.py `TestInputProcessor`・`TestInternalBoost` |
| 5 会話制御 | conversation_control.py `classify_turn_text`・`NarrationFilter`・`GreetingFallbackMonitor`; test_call.py `EchoMute`・`SilenceMonitor`・`ScoSilenceMonitor`・`Orchestrator._on_pi_audio`・`Orchestrator._live_lost`・`Orchestrator._live_reconnect`・`Orchestrator._send_client_turn`・`Orchestrator._live_keepalive`・`Orchestrator._goaway_reconnect`・`Orchestrator.live_recv_loop`・`Orchestrator._run`; DESIGN.md「追記（2026-12-20夜、反響・応答前発話対策）」; tests/test_pre_gate_suppression.py `TestPreGateTurnSuppression`・`TestReconnectBeforeGate`; tests/test_echo_mute.py `TestEchoMute` |
| 6 会話段階 | conversation_control.py `ConversationStageTracker`; store_call.py 冒頭 docstring・`cmd_dial`; test_call.py `Orchestrator.conversation_established`・`Orchestrator.purpose_completed`・`Orchestrator._run`; tests/test_live_reconnect.py `TestStageTracker` |
| 7 Gemini Live | gemini_live.py 冒頭 docstring・`extract_vocabulary`・`build_system_prompt`・`build_setup_message`・`build_audio_message`・`parse_server_message`・`resample_24k_to_16k`・`RealLiveClient`・`connect_with_retry`・`SessionController`; test_call.py `Orchestrator._on_pi_audio`・`Orchestrator._live_lost`・`Orchestrator._live_reconnect`・`Orchestrator._goaway_reconnect`・`Orchestrator.live_recv_loop`; DESIGN.md「Phase 1.5 追記」; tests/test_model38_echo.py `TestDefaultModel`; tests/test_live_setup_race.py `TestSetupGuard`; tests/test_live_reconnect.py `TestResumptionSetup` |
| 8 安全ガード | gemini_live.py `SAFETY_CLAUSES`・`build_system_prompt`・`RealLiveClient`; test_call.py `Orchestrator.__init__`・`Orchestrator.run`・`Orchestrator._run`; pi_bridge.py `Bridge.on_ctrl` (dial guard); jobs.py 冒頭 docstring・`JobQueue.transition`; store_call.py 冒頭 docstring・`cmd_dial`; call.py 冒頭 docstring・`normalize`・`cmd_dial`; DESIGN.md「安全策（必須）」 |
| 9 ジョブ・保存物 | jobs.py `JobQueue`; store_call.py `cmd_enqueue`・`cmd_approve`・`cmd_show`・`cmd_dial`・`main`; test_call.py `Orchestrator.__init__`・`Orchestrator.live_recv_loop`・`Orchestrator._run`; event_log.py `EventLog`・`sanitize`; pi_bridge.py `Bridge.run`・`load_token`・`main`; README.md「BT・音量の手動操作（スクリプト化済み）」 |
| 10 計測・観測 | metrics.py `Distribution`・`JitterEstimator`・`SecondSeries`・`TimingTracker`・`TurnTracker`・`StateTransitions`・`render_summary_markdown`・`append_index`; observability.py `parse_*` 群・`SeriesStats`・`SystemSampler`; pi_bridge.py `Bridge._sampler_loop`・`Bridge.pi_metrics`・`Bridge._call_end_snapshot_async`・`Bridge.run`; test_call.py `Orchestrator.send_ping`・`Orchestrator.on_ctrl`・`Orchestrator._sample_tcp_stats`・`Orchestrator._run`; event_log.py `EventLog`・`sanitize`; DESIGN.md「現行構成」 |
| 11 旧経路 | audio_relay.py 冒頭 docstring・`TcpSender`・`TcpReceiver`; `musephone.common.framing` `pack_frame`・`unpack_frame`; link_direct.py 冒頭 docstring・`connect_direct`; DESIGN.md「現行構成」(旧経路コードは削除済み) |
| 12 未検証・残課題 | DESIGN.md「環境確認結果」「Phase 1.5 追記」「現行構成」; pi_bridge.py `Bridge.__init__`; audio_relay.py 冒頭 docstring・`TcpSender`; audio_input.py 冒頭 docstring・定数群; mock_call.py 冒頭 docstring; gemini_live.py 冒頭 docstring |

## 14. 観測面の拡張 (2026-12-20)

通話の「なぜ切れたか・どこが詰まったか」を後から切り分けるための観測追加。計測の土台は §10。

- DisconnectCause: `observability.parse_telecom_end(text)` が `dumpsys telecom` から `{"states": [], "disconnect_causes": [], "call_duration": ..., "audio_route": ...}` を抽出。誰が/なぜ切ったのかを残すため。
- 電波状態: `observability.parse_telephony_signal(text)` が `dumpsys telephony.registry` から `level` / `asu` / `dbm` / `network_type` / `call_state` を抽出。電波起因の途切れ切り分け。
- `SystemSampler.telephony_snapshot()` (`_sampler_loop` から15秒毎) → elog イベント `telephony`、系列 `signal_level` / `signal_asu`。
- `SystemSampler.call_end_snapshot(when)` → `dumpsys telecom` を parse し elog イベント `call_end_snapshot` (`when` = `call_idle` / `session_end`)。上限10件。
- Pi-side `pi_metrics` キー追加: `telephony`、`call_end_snapshots`。
- TCP詰まり: `net_diag.parse_ss_ti(text)` / `net_diag.run_ss_ti(host)` が `ss -tin` から `rtt_ms` / `rttvar_ms` / `cwnd` / `retrans` / `bytes_acked` / `bytes_received` / `unacked` を抽出。VM側TCP詰まりの切り分け。`ss` が無い環境は None。
- 秒次帯域: `net_diag.ByteRateTracker` が累計バイトから送受信の bps を集計。128kbps上限への余裕確認。
- RTT/loss: `net_diag.PingTracker` が既存 pong 機構を定期 ping (5秒毎) に拡張し、RTT分布 (`min`/`max`/`avg`/`p50`/`p95`) と loss (`sent`/`received`/`lost`/`loss_pct`) を集計。
- Orchestrator (`test_call.py`): メインループで 0.5秒毎に帯域記録、5秒毎に `send_ping`、10秒毎に別スレッドで `run_ss_ti` → elog イベント `tcp_stats` (上限60件を summary へ)、終了時 elog `ping_summary`。
- `report.build_summary` 追加キー: `bandwidth_bps`、`ping`、`tcp_stats`、`tcp_stats_samples`。
- エコー時系列: `echo_metrics.downsample` / `best_correlation` / `windowed_echo_correlation`。`report.echo_correlation` の返り値が `{"max_corr", "lag_ms", "windows": [...], "n_windows"}` に拡張 (`max_corr`/`lag_ms` は従来と同一値、`windows` は10秒窓ごとの `{"t_s", "max_corr", "lag_ms"}`)。反響が出た局面の特定用。
- サンプリング間隔: telephony 15秒、tcp_stats 10秒、ping 5秒、アプリ帯域 0.5秒 tick。
- 上限・肥大防止: `call_end_snapshots` 10件、`tcp_stats_samples` 60件、エコー `windows` は上限あり (上限値はコード参照)。
- 秘密・個人情報: 既存 sanitize 方針 (§10) に従う。番号は末尾4桁のみ、Telecom dump の生文字列は保存しない。
- 未解決・注意: `dumpsys` 形式は端末依存。パーサは寛容 regex＋None 許容。`ss` が無い環境では `ss -ti` 系は None。
- 出典: `observability.py` (`parse_telecom_end`, `parse_telephony_signal`, `SystemSampler.telephony_snapshot`, `SystemSampler.call_end_snapshot`)、`pi_bridge.py` (`pi_metrics`)、`net_diag.py` (`parse_ss_ti`, `run_ss_ti`, `ByteRateTracker`, `PingTracker`)、`test_call.py` (Orchestrator)、`report.py` (`build_summary`, `echo_correlation`)、`echo_metrics.py` (`downsample`, `best_correlation`, `windowed_echo_correlation`)。

## 15. Live切断・再接続の対策 (2026-12-20)

「Liveが繰り返し切れる」「切れた瞬間に音が途切れる」への対策。前者は再発原因、後者は再接続中に再生バッファが無い構造。

- 入力枯渇対策 (最有力原因):
  - VM: `Orchestrator._live_keepalive` — 0.05秒ループ、gate解放後かつ `live` ありで、最終Live音声送信から0.10秒超えたら `dither_frame(FRAME_SAMPLES)` を送る。`_last_live_audio_at` は Pi音声送信・flush・keepalive で更新。
  - Pi: `Bridge._rec_loop` の EOF で `_on_recorder_eof(proc)` — `recorder_eof` を elog と ctrl で通知し、`start_recorder` を最大3回 (0.3秒 backoff) 試行。`stop` / proc置換済み / `rec_source is None` は対象外。成功で `recorder_restarted`。
- `_on_live_disconnect` の競合: `Orchestrator._live_lock` (クラス既定 Lock) 内でガード判定と `live_reconnecting=True` を先立てし1本に直列化。`live_reconnecting` は再接続成功処理 (flush・継続指示) の後、新 recv スレッド起動前に下ろす (起動直後のエラーで再接続不能にならないため)。
- 受信ループのクライアント固定: `live_recv_loop(client=None)` は `self.live is client` の間だけ回し、別セッションに差し替わった古いループは何もしない。
- SSLソケットの同時送受信防止: `RealLiveClient._io_lock` (RLock。`_recv_frame` の ping→pong 再入のため) で送信と受信スライスを直列化。`_try_take_frame` は `_buf` を全フレーム到着まで消費しない peek→commit 方式で、タイムアウト後もフレーム境界を失わない。`recv_json` は 0.05秒スライスでロックを解放しつつ deadline まで待つ。
- 再接続時の再生の乱れ防止:
  - 再接続中バッファ上限 `RECONNECT_BUFFER_MAX_FRAMES=50` (最新1秒を保持)。
  - flush は 20ms ペース送信 (burst を作らない)。
  - 再接続成功直後に `narration_filter` を再生成、`_ai_buf`/`ai_batch` クリア、`echo_mute.ai_playout_end=None` (死んだセッションの状態を持ち越さない)。
- goAway 先回り再接続: `live_recv_loop` が `goAway` を受けたら `_on_goaway` → `_goaway_reconnect`。旧セッションを維持したまま新セッションを確立し、`_live_lock` 内で `self.live is old` を確認して原子的に差し替え、その後で旧を close。状態リセット・flush・`send_client_turn` はしない (継続性優先)。通常の切断経路が先に割り込んだ場合は `self.live is not old` で先回り側が撤退する。
- コンテキスト窓: `build_setup_message(..., context_compression=True)` で `contextWindowCompression={"slidingWindow": {}}` を setup に付与。
- 切り分け計装:
  - `client_turn` イベント (`reason`: reconnect_resume / reconnect_handoff / fallback_greeting / silence_nudge、`len` のみ、本文なし)
  - `live_audio_age` イベント (約1秒毎、`age_s` / `live` / `gate_released`)、最大値 `live_audio_age_max` → summary キー `live_audio_age_max_s`
  - `_on_live_disconnect` の record に `live_audio_age_s` / `pi_play_underruns` を追加
  - Pi からの ctrl `recorder_eof` を VM 側 `on_ctrl` がログ
- 切り分け手順 (`*-events.jsonl` の `live_disconnected`):
  - `close_info.kind == ws_close_frame`: `code` 1007 → プロトコル違反 (clientContent 混在 / setup不正)、1011 → サーバ内部、1000/1001 → 正常終了系。
  - `tcp_closed_without_close_frame`: 直前の `goaway` 有無、`connected_s` が 60/120/300 付近 → サーバ時間上限、`live_audio_age_s` 大 or 直前 `audio_stats` の `user_frames` 増分0 → 入力枯渇。
- 未確認: 上記は自動テスト (単体) で検証済みで、実回線の店員役テストでは未確認。実通話で `live_disconnected` / `live_goaway_reconnected` / `recorder_eof` / `live_audio_age` を確認する。

## 2026-12-20 oFono backend + D-Bus policy / LINE通話テスト経路
- HFP backendを native → ofono へ切替 (51-musephone-hfp.conf)。
  理由: PipeWire native の transport 再生成 race 回避。
  ロールバックは backend=native + wireplumber再起動 + ofono停止。
- oFono実通話で SCO が開かなかった原因を特定: Xperia(AG)発 eSCO を
  oFono が "Reject SCO: Agent not registered" で拒否。headless構成
  (seat-monitoring無効) では WirePlumber実行ユーザーが D-Bus system
  policy の at_console 扱いにならず HandsfreeAudioAgent 登録が
  AccessDenied になる。対策として ofono-musephone.conf を
  /etc/dbus-1/system.d/ に配置し send_destination=org.ofono /
  send_interface=org.ofono.HandsfreeAudioAgent を許可。dry-run成功、
  実通話SCO出現は未確認。
- LINE音声通話を会話側デバッグ経路として追加 (LINE-CALL.md)。
  電話回線を使わず無料で会話制御・数字認識・Live切断を検証できる。
  発信は ADB UI操作 (line_call.sh / line_dial_pi.py)、音声は
  Bluetooth SCO 経由で bridge へ。bridge には外部開始モード
  (arm_external) を追加し、発信自体はVM側、bridgeはSCOノード出現に
  recorder/player を追随させるだけにした。承認必須・残存ノード時は拒否。
- report.py の import wave 欠落を修正 (録音書き出し NameError)。

## 16. LINE通話経路の安全ガードと切断対策 (2026-12-20)

LINE発信経路の誤発信防止・放置通話防止・watchdog/終了検知の修正。§15 の切り分け (Live切断) と併用。出典は関数名のみ (実装は並列修正中のため行番号なし)。

- 発信の安全ガード:
  - `line_call.py` は `--approved` 必須 (無いと exit 2、発信しない)。`approved=True` ハードコード廃止。
  - 友だち名 `LINE_FRIEND_NAME` (VM環境変数、または `--friend NAME`) 必須。未指定は発信前に exit 2。
  - VM → Pi の SSH リモートコマンドに `LINE_FRIEND_NAME=<quote> python3 ~/musephone/phone-call/line_dial_pi.py` の形で前置して渡す。
  - `line_call.py` の SSH オプションは `pi_ssh.ssh_base(timeout=25, strict=True, batch=True)` (`-i` は `MUSEPHONE_SSH_KEY` 既定 `~/.ssh/id_ed25519`, `UserKnownHostsFile`, `StrictHostKeyChecking=no`, `BatchMode=yes`, ConnectTimeout=25、ProxyCommand は `MUSEPHONE_SSH_PROXY` で挿入)。`session_connect` は `timeout=20, strict=False, batch=False`。
  - `line_dial_pi.py`: `LINE_FRIEND_NAME` 空なら adb を叩かず return 2。友だち一致は `text`/`desc` 両方。プロフィール画面に本人名が出ていることを確認してから「音声通話」を押す (不一致なら return 1)。「開始」タップ後、通話画面 (マイク/通話中/スピーカー/保留 のいずれか) を確認してから `LINE_VOICE_CALL_TAPPED` を出力 (出なければ return 1)。
  - `line_call.sh`: `set -eu`、`LINE_FRIEND_NAME` 必須＋プロフィール名 verify、hangup は×タップ後に `adb shell am force-stop jp.naver.line.android` を追加。
  - 方針: 座標固定より UI 検証優先 (テキスト/desc 一致＋本人名確認＋通話画面確認)。
- hangup (放置通話対策):
  - LINE VoIP は telephony の `mCallState` に乗らず `keyevent 6` も効かない。
  - Pi `Bridge.hangup()` は external 時に `android.hangup_line()` = `adb shell am force-stop jp.naver.line.android` を使う。
  - `Bridge.ensure_hangup()` は external では `call_state` を見ずに `dialed` なら必ず hangup を呼ぶ。
- watchdog 2段階化:
  - `arm_external` 時点の `ScoWatchdog.timeout_after` は 120秒 (ADB UI操作を吸収)。
  - VM の external dial hook 成功後に `{"cmd": "external_dial_done"}` ctrl を送り、Pi はこれで watchdog を `timeout_after=45.0` に再設定し `dial_at` を再スタート (SCOノード待ち45秒を dial 完了後から計測)。timing mark `external_dial_done`。
- external の終了検知と無応答:
  - VM `Orchestrator` の `SilenceMonitor.no_answer_after` は external 時 180秒 (発信UI完了後から計測、通常 90秒のまま)。150秒案は arm 時点開始で UI 操作約20秒を含み応答済みでも `hangup_no_answer` になる実測があったため不採用。
  - SCO ノードが一度出た後に消えたら、external では `gate_released` 前でも通話終了扱い (`external_call_ended_nodes_gone`)。応答前なら `failure_reason="external_ended_before_gate"`。
- 未検証のまま残る点: LINE 音声が Bluetooth SCO に乗るか (Android の VoIP ルート次第)。乗らない場合は SCOノード未出現で watchdog timeout になる。実機確認待ち。
- 出典: `line_call.py` (`main`, `line_dial`)、`line_dial_pi.py` (`target_node`, `main`)、`line_call.sh` (`call`/`hangup`)、`android.py` (`hangup_line`, `ensure_hangup`)、`pi_bridge.py` (`Bridge.hangup`, `Bridge.ensure_hangup`, `arm_external`, `external_dial_done` 処理)、`test_call.py` (`SilenceMonitor`, `Orchestrator._external_dial`, `Orchestrator.on_ctrl`, `ScoWatchdog`)、`session_connect.py` (SSHオプション)。

## 17. ADB UI操作・SSHコマンドの共通化 (2026-12-21)

再利用のため ADB UI操作と SSH 組み立てを独立モジュールへ切り出した。挙動・既存ログ文言は不変 (純粋な再配置＋CLI追加)。

- `android_control.py` (新規): Android UI操作の共通モジュール＋CLI。
  - ホーム (`home`、keyevent 3)、キー送信 (`send_keyevent`)、タップ (`tap_xy`/`tap_node`)、
    スクショ (`screenshot` = `adb exec-out screencap -p` をPNG保存)、
    アプリ起動 (`launch_app` = monkey LAUNCHER)、停止 (`force_stop` = `am force-stop`)、
    アクション開始 (`start_activity` = `am start -a`)。
  - UI XML パース/検索を集約: `dump_xml` / `dump_nodes` / `parse_nodes` (text/desc/bounds/resource_id) /
    `node_center` / `find` / `find_contains` / `name_visible` / `wait_for` / `verify`。
  - `adb_fn` 引数でテスト時に adb を注入可能。CLIは `home|keyevent|tap|shot|dump|nodes|find|verify|launch|force-stop|start-activity`。
- 既存コードの置き換え:
  - `line_dial_pi.py`: UI操作・待機・検索を `android_control` へ委譲 (`adb`/`time` の注入互換は維持)。
  - `bt.py`: `go_home` は `android_control.home` へ委譲、`xperia_tap_connect` は `start_activity`/`dump_xml`/`tap_xy` を利用、
    `parse_tap_target` は `android_control.parse_nodes` を利用。
  - `android.py`: `hangup` は `send_keyevent(6)`、`hangup_line` は `force_stop("jp.naver.line.android")` へ委譲。
  - `line_call.sh`: UI操作を `android_control.py` CLI に委譲 (ホーム/起動/スクショ/検証/タップ/force-stop)。
- `pi_ssh.py` (新規): Pi向けSSHオプション組み立て (`ssh_base`) を `session_connect.py` と `line_call.py` で共有。
  `MUSEPHONE_SSH_KEY` (既定 `~/.ssh/id_ed25519`) と `MUSEPHONE_SSH_PROXY` を両者で共通に反映。
  `session_connect` は `ConnectTimeout=20`・strict/batchなし、`line_call` は `ConnectTimeout=25`・strict/batchあり。
  `bt.py` の `MUSEPHONE_BT_DEVICE_NAME` 既定デバイス名も維持。
- テスト: `tests/test_android_control.py` (26本)、`tests/test_pi_ssh.py` (5本)。既存テストは `adb`/`subprocess` patch 互換を維持。
- 意図的に残した別系統: `call.py` は dry-run 既定の独立した電話発信CLI (serial指定・承認フロー) のため `android_control` へ統合しない。
- 出典: `android_control.py` (`main`, `home`, `parse_nodes`, `dump_nodes`, `wait_for`, `tap_node`, `screenshot`, `launch_app`, `force_stop`, `send_keyevent`)、`pi_ssh.py` (`ssh_base`)、`line_dial_pi.py`、`bt.py` (`go_home`, `xperia_tap_connect`, `parse_tap_target`)、`android.py` (`hangup`, `hangup_line`)、`line_call.sh`、`session_connect.py`、`line_call.py`。

## 18. musephone/common 集約と配備レイアウト (2026-12-21)

- 共通ロジックを `musephone/common/` に集約 (`adb.py` / `dsp.py` / `framing.py` / `ssh.py` / `tunnel.py`)。
  `phone-call/` 側の旧モジュール (`android_control.py` の実体は adb、`dsp.py`、`wire.py`、`pi_ssh.py`、`link_direct.py`) は
  repo root を `sys.path` に追加する後方互換シムとして残す。`android_control.py` の CLI、`audio_relay.py` の TCP transport
  (framing 実体は `musephone/common/framing.py`)、`wire.py` の `BATCH_FRAMES` は `phone-call/` 側に残る。
- 配備レイアウトを `<repo root>/phone-call` に統一 (repo root 例: `~/musephone`)。
  `musephone-bridge.service` は `WorkingDirectory=%h/musephone/phone-call`、
  `ExecStart=/usr/bin/python3 %h/musephone/phone-call/pi_bridge.py --serve --port 19001 --prebuffer-ms 500`。
  `LINE-CALL.md` のパス表記も `~/musephone/phone-call/` に揃えた。ただし実機での新パス配備は未検証
  (`line_call.py` の `_remote_dir()` は `MUSEPHONE_PI_DIR` 環境変数、既定 `~/musephone/phone-call`)。
- 秘密値混入防止: `scripts/check_secrets.sh` + `.githooks/pre-commit`。有効化は `git config core.hooksPath .githooks`。
  staged/tracked の実値パターン (`sk-` / `AIza` / `ghp_` / `BEGIN ... PRIVATE KEY` / `Authorization: Bearer`) と
  禁止ファイル名を検査し、秘密値本体は出力せずパスと行番号のみ表示、違反時 exit 1。
- lint: `ruff.toml` (`E4`/`E7`/`E9`/`F`、シムの再エクスポート・`import *`・`E402` を例外)。CI は `secret check` → `ruff==0.15.11` (`ruff check .`) → `scripts/test_all.sh` の順。`setup-python` 3.12 / `setup-node` 22 で client suite も実行。
- 出典: `musephone/common/`、`phone-call/*.py` シム群、`scripts/check_secrets.sh`、`.githooks/pre-commit`、`ruff.toml`、`.github/workflows/test.yml`、`phone-call/musephone-bridge.service`、`phone-call/LINE-CALL.md`。

## 19. モジュール名・構成の整理 (2026-12-21)

- 旧プロジェクト名を `phone-call` に統一 (`DESIGN.md` 見出し、`call.py` docstring)。
- TCP transport (`TcpSender` / `TcpReceiver`) は `audio_relay.py`、フレーミング実体 (`pack_frame` / `unpack_frame`) は `musephone/common/framing.py` に統一。
- 後方互換シム一覧から旧中継モジュールを削除 (シムは `android_control.py` / `pi_ssh.py` / `link_direct.py` / `wire.py` / `dsp.py` のみ)。`audio_relay.py` の TCP transport は `phone-call/` 側に残る。
- 出典: `phone-call/README.md`、`phone-call/DESIGN.md`、`phone-call/call.py`、`phone-call/audio_relay.py`、`musephone/common/framing.py`。

## 20. 旧 REMOTE_DIR・配備パス表記の更新 (2026-12-21)

- Pi 配備先の旧表記を `~/musephone/phone-call` に統一 (§16 の SSH リモートコマンド表記、§18)。
- `line_call.py` の旧 `REMOTE_DIR` 定数は `_remote_dir()` 遅延解決へ変更 (`MUSEPHONE_PI_DIR` 環境変数、既定 `~/musephone/phone-call`、§18 の注記を更新)。
- 出典: `phone-call/line_call.py` (`_remote_dir` / `DEFAULT_REMOTE_DIR`)、`phone-call/docs/decisions.md` §16/§18。

## 21. R5 の変更 (2026-12-21)

- `FRAME_DURATION_S` を `musephone/common/dsp.py` へ移動。
- `resolve_adb` の優先順位を明文化。
- `dedicated-phone` の `install-service.sh` / `posts_lib.py` を位置基準化。
- 実機での新パス配備は未検証。

## 22. 監査ラウンド6/7/8 の修正概要と最終状態 (2026-12-21)

- 監査記録: `docs/audit-round6.md`（静的/純関数、P1 1 / P2 21 / P3 28）、`docs/audit-round7.md`（並行・リソース・例外・秘密、P2 16 / P3 30）、`docs/audit-round8.md`（最終確認・review7 追補・死コード C1〜C7・残ハザード H1〜H5・結合テスト T1〜T5・ゲート実測）。
- 主要修正:
  - 認証 fail-closed: 空 `.auth_token` 拒否、非 ASCII `Authorization` ヘッダは bytes 比較、`/pub/*` は明示 allowlist のみ、relay `/setup/token/<hex>` は localhost かつ token 未設定時のみ。
  - HTTP: 401/413 時の未読ボディ drain と keep-alive desync 修正、負の Content-Length 拒否、ハンドラ `timeout=10` で body drain 停止時は接続 close。
  - Live/音声: 再接続世代管理・goAway 窓の旧切断通知隔離・終了後再接続抑止、`NarrationFilter` 共有排他、受信ループ終了保証、再接続前 `_pre_gate_ai_suppressed` リセット、PONG/例外隔離。
  - Pi/BT: 録音/再生ノード残存の後始末、`Popen` 後始末、dial TimeoutExpired での受信スレッド生存、SCO residual 発信拒否、`btmon`/Opus 解放、音量計画。
  - 観測/秘密: `sanitize` / `observability` の電話・UUID・MAC・Bearer・`HTTPS_PROXY` 認証情報マスク、`EventLog.close()` の終端化、`PingTracker.note_ping` を送信前記録＋`discard_ping`。
  - DB/配備: `BEGIN IMMEDIATE`＋条件付き UPDATE＋rollback で jobs/queue/relay の原子性、sweep 0行 UPDATE のロック解放、`state.json` flock＋原子更新、token 0600、`install-service.sh` の `umask 077`（生成 unit 0600）、`.gitignore` に `state.json.lock` / `.state.*.tmp`。
  - 共通化: `musephone/common/` 集約（adb/dsp/framing/ssh/tunnel）、`resolve_adb` 優先順位、`report.write_wav` 共有（`rate=16000`）、シム再エクスポート縮小。
- テスト・ゲート実測（ラウンド8後）: musephone/common 149 / phone-bridge 33 / phone-call 519（skip 5）/ voice-system Python 63 / client 88 checks、`ruff check .` 0、`check_secrets.sh` exit 0、`test_all.sh` 全 PASS（4 suite 並列）。
- 実機未検証は `docs/audit-round8.md` の U1〜U16 を正本とする（U9 `state.json` flock 実 FS、U10 `AdbTarget` 再接続、U11 `resolve_adb`、U12 token 権限、U13 client PTT、U14 SQLite 並行、U15 PII マスク実ログ、U16 ping/`ss -ti` を含む）。全項目「実機未検証」。
- 残ハザード: queue payload `instruction` と `gemini_live.build_system_prompt` の対応（未変更）、round7 の構造改革候補（Live 状態機械、AudioProcessManager、サニタイザ単一化、SQLite contextmanager、HTTP ボディ境界共通化）。
- 出典: `docs/audit-round6.md`、`docs/audit-round7.md`、`docs/audit-round8.md`、`.github/workflows/test.yml`、`scripts/test_all.sh`、`scripts/check_secrets.sh`、`musephone/common/`、`phone-call/*.py`、`voice-conversation/voice-system/`、`dedicated-phone/phone-bridge/`。

## 23. CONNECTプロキシポートの分離 (2026-12-21)

- 回帰: 共通層集約後、`musephone/common/tunnel.py` の `connect_direct()` が
  `HTTPS_PROXY` のURLポートをそのまま使うようになり、egress用3128へ
  CONNECTして `direct_connect_failed` でdry-runが失敗した (実機3回再現)。
  forwarder側は3130明示指定のため影響なし。Gemini Liveは3128が正しいため
  `HTTPS_PROXY` 自体の書き換えは不適切。
- 修正: `connect_direct()` はURLからホストと認証情報だけを使い、ポートは
  `tailscale_proxy_port()` (既定3130、`MUSEPHONE_PROXY_PORT` で上書き可、
  不正値はRuntimeError) を使う。URLポート表記自体が壊れている場合は従来
  どおりエラー。`open_tunnel()` の既定は汎用のまま (forwarderは3130明示)。
- 出典: `musephone/common/tunnel.py` (`connect_direct` / `tailscale_proxy_port`)、
  `musephone/common/tests/test_tunnel.py` (`TailscaleProxyPortTest`)、
  `phone-call/musephone.env.example`、`phone-call/README.md`。
