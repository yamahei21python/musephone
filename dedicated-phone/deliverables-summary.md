# 成果物まとめ:専用Android端末のリモート操作基盤（無料リレー構成）

作成日: 2026-10-28
位置づけ: 実験プロジェクト（いわゆる「ロマン」枠）。実用のX監視は将来の公式APIルートで別途検討する。

## 1. 何を作ったか
Muse の VM から、自宅の専用 Android 端末（Xperia Ace III / au SOG08 / Android 14）を、Tailscale 経由のワイヤレス ADB で遠隔操作できる基盤。クラウド課金なし（月額0円）で、画面の読み取り・タップ・文字入力・X 検索までを実証した。

## 2. 構成
```
[専用端末 SOG08] <PHONE_IP>
   ↑ Tailscale (WireGuard) / ADB ポート 5555
[Muse VM] <VM_IP>
   - ランタイムの Tailscale プロキシ (CONNECT, port 3130)
   - 自作 TCP フォワーダ (127.0.0.1:15555 → 端末:5555)
   - adb (platform-tools v37.0.1)
   - 操作ラッパー phone.py（ガードレール内蔵）
   - 監視プログラム watchdog.py（自動再接続, systemd 常駐）
```

## 3. 成果物一覧
| 成果物 | 内容 | 置き場所（~/musephone 基準） |
|---|---|---|
| 要件定義書 v1.1 | 目的・範囲・前提条件・機能要件 F1–F15・受入基準・フェーズ計画 | dedicated-phone/requirements-v1.1.md |
| Phase 0.5 実施手順書・結果記録 | ACL 案、接続手順、実施結果、教訓、進捗 | dedicated-phone/phase05-runbook.md |
| TCP フォワーダ | adb が使えない CONNECT プロキシ越しに ADB を通す中継 | dedicated-phone/phone-bridge/forwarder.py |
| 操作ラッパー | 許可リスト・操作上限・自動停止・ログを強制する CLI | dedicated-phone/phone-bridge/phone.py |
| 監視プログラム | フォワーダ再起動＋adb 自動再接続（45 秒間隔） | dedicated-phone/phone-bridge/watchdog.py |
| 接続設定 | 端末 IP・ポート等の一元管理 | dedicated-phone/phone-bridge/config.json |
| サービス導入スクリプト | watchdog の systemd 常駐化（VM 入れ替え後の復旧用） | dedicated-phone/phone-bridge/install-service.sh |
| 共通ライブラリ | UI ツリーの解析・投稿の切り分け・スクロール収集（順位指定・広告除外）の共通部品 | dedicated-phone/phone-bridge/posts_lib.py |
| 検索ワンコマンド | キーワードから検索・収集・JSON 保存まで一括（日本語は候補確定のみ目視介助） | dedicated-phone/phone-bridge/x_search.py |
| 投稿詳細取得 | 1 件の投稿を開いて指標・返信・続きを取得（広告は拒否） | dedicated-phone/phone-bridge/post_detail.py |
| クリーンアップ | 30 日超のログ・スクショを毎週自動削除（systemd タイマー） | dedicated-phone/phone-bridge/cleanup.py |
| platform-tools | adb 本体（永続配置済み） | ~/musephone/dedicated-phone/platform-tools/ |

※実機での新パス配備は未検証（§8 の履歴パスを除く）。

## 4. 実証済みの結果（2026-10-28 実施）
- ✅ Tailscale 越しの ADB ペアリング成功（同一 LAN の踏み台は不要と確認）
- ✅ 接続確立（adb devices で device 状態）、端末情報 SOG08 / Android 14 を取得
- ✅ スクリーンショット取得し、内容の説明が実画面と一致（ユーザーが目視確認）
- ✅ キー入力・座標タップ・スワイプによる画面遷移
- ✅ ラッパー経由のアプリ起動（設定・X）と UI ツリー読み取り
- ✅ X キーワード検索を通しで実行（英字 "Takamatsu" と日本語「高松」の両方）
- ✅ 日本語入力: Gboard のローマ字変換＋候補タップ方式を確立（アプリ追加・設定変更なし）
- ✅ ポート 5555 固定（接続中に `adb tcpip 5555`、Termux 不要。再起動で解除）
- ✅ 自動再接続: 切断テスト・フォワーダ強制終了テストの両方で自動復旧を確認
- ✅ ガードレール: 許可リスト外アプリの起動拒否、操作回数上限での自動停止、操作ログ記録
- ✅ 順位指定の投稿取得: 検索結果を先頭から数えて「10番目の投稿」の内容（本文・投稿者・指標）を取得（UIツリー収集方式、広告は除外）
- ✅ 検索のワンコマンド化: キーワード「うどん」で検索→上位 5 件収集→JSON 保存までを一括実行
- ✅ 投稿の詳細取得: 2.1M 表示の投稿を開き、日付・指標・続きの返信スレッドを取得
- ✅ ログ・スクショの自動削除: 30 日超を毎週自動削除するタイマーを稼働開始

## 5. 安全設計（ガードレール）
- 既定は閲覧・検索のみ。投稿・送信などの対外操作は毎回ユーザーの承認が必要
- 操作対象アプリは許可リスト制（X / 設定 / Tailscale のみ）
- 1 タスクあたりの操作回数と時間に上限、超過時は自動停止
- ログイン・本人確認・支払い等の画面を検出したら自動停止してユーザーに引き継ぎ
- CAPTCHA・二要素認証は自動で突破しない
- ユーザーはいつでも Tailscale 切断やワイヤレスデバッグ OFF で即時停止できる
- ADB は公開インターネットに出さず、tailnet 内のみ

## 6. 判明した制約
- 転送帯域が細い（約 8 KB/s）。画面確認はテキスト（UI ツリー）中心、スクショは必要時のみ。改善対応は後回し中
- ADB Keyboard の導入は不可だった（旧版は Android 14 の低 targetSdk ブロック、新版 debug ビルドは Play Protect 検証でブロック）。日本語入力は Gboard 方式で代替済み
- 端末を再起動するとポート固定が外れ、端末側での再開操作が必要
- VM 入れ替え時は systemd ユニットの再導入が必要（install-service.sh で 1 コマンド）
- X の詳細画面では本文が UI ツリーに出ない（返信や指標は出る）。全文取得は「一覧の本文＋詳細の指標・返信＋詳細スクショ」の統合で対応
- 画面オフ（スリープ）でも接続と生存確認は機能するが、端末の PIN ロックがかかっている間はアプリ操作ができない（実測済み）。PIN 入力はユーザーの担当という設計のため、無人運用には画面ロックを「なし／スワイプのみ」へ変更するのが前提（未実施）

## 7. 残作業
- 再起動テスト（復旧手順の実地確認）
- Tailscale ACL の適用（VM からは ADB ポートのみ許可）※管理コンソール操作
- 運用アカウントの最終決定（現在は通常アカウントでテスト中。要件上は専用アカウント推奨）
- 帯域改善の検討（後回し中）

## 8. 関連資料・その他の成果物（調査フェーズほか）
| 資料 | 内容 | 置き場所 |
|---|---|---|
| 経路調査レポート | スマホ操作の 8 つの経路比較、Mobilerun 等のフレームワーク調査、X 自動化のルール整理 | dedicated-phone/README.md |
| 無料リレー計画メモ | VM を中継ハブにする構成の初期設計（本実装の原型） | dedicated-phone/free-relay-plan.md |
| 無料 X データ取得の調査 | 公式 API・FxTwitter/VxTwitter・twscrape 等の可否を実測したメモ | research/x-free/README.md |
| Jira 形式チケット集 | 要件を Jira 形式に変換した 20 チケット（Epic＋19件、ローカルのみ・未公開） | research/x-automation/jira/jira-tickets.md、jira-import.csv |
| 検索結果サンプル | x_search の出力 JSON（キーワード「うどん」上位 5 件） | research/x-automation/searches/ |
| 一括 ZIP | 上記の文書・スクリプト類をまとめた配布用パッケージ（platform-tools 本体と venv は再取得可能なため除く） | research/x-automation/deliverables-20261028.zip |
