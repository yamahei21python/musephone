# musephone

自宅の**専用 Android 端末**を、リモートの VM から操作するための基盤と、その端末を
「電話」として使うための**音声会話システム**。クラウドの月額課金なしで、OSS と
無料枠だけで組むことを目標にしている。

*English: a self-hosted bridge that drives a spare Android phone over ADB through a
Tailscale tailnet, plus a phone-style voice conversation system on top of it
(Gemini Live for the ears and mouth, a job queue on the VM for the brain).*

> **注意**: このリポジトリは特定の個人環境で動かした構成の記録です。IP・パス・
> 承認リンク等は `<VM_IP>` のようなプレースホルダに置換してあります。そのままでは
> 動かないので、自分の環境の値に置き換えてください。

---

## 構成

4つのサブシステムは独立して動くが、phone-call は dedicated-phone の上に乗り、voice-conversation と xperia-muse は別系統。

```
┌─ dedicated-phone/ ───────────────────────────────────────────┐
│  専用端末（Android）                                          │
│    ↑ ADB over Tailscale                                      │
│    │   adb は HTTP CONNECT を話せないので、TCP フォワーダが    │
│    │   127.0.0.1:15555 → tailnet プロキシ(3130) → 端末:5555   │
│  [VM] dedicated-phone/phone-bridge/                          │
│       phone.py / forwarder.py / watchdog.py                  │
│    ├ 画面の読み取りは OCR ではなく uiautomator dump            │
│    ├ 操作できるアプリは許可リスト制（X / 設定 / Tailscale）    │
│    └ 操作数と時間の上限で自動停止（AUTO-STOP）                 │
└──────────────────────────────────────────────────────────────┘

┌─ phone-call/ ────────────────────────────────────────────────┐
│  店舗 ←povo音声通話→ Xperia ←BT HFP(SCO)/USB ADB→ Raspberry Pi │
│    ├ Pi: pi_bridge.py 常駐（SCO録音/再生、発信、BT再接続）      │
│    └ VM: test_call.py / store_call.py / gemini_live.py         │
│         （Opus中継・Gemini Live・会話制御・ジョブ管理）         │
└──────────────────────────────────────────────────────────────┘

┌─ xperia-muse/ ───────────────────────────────────────────────┐
│  [VM] xperia_muse_input.py ──SSH──► [Pi] ──USB ADB──► Xperia │
│    ├ SENDインテントでClaudeアプリへ日本語入力・送信            │
│    └ Muse Watch常駐アプリ（画面状態＋会話通知）で返信完了検知 │
└──────────────────────────────────────────────────────────────┘

┌─ voice-conversation/ ────────────────────────────────────────┐
│  [端末ブラウザ] client.html                                   │
│    ├ 耳と口 ──────────────► Gemini Live（Google 直結）         │
│    │                         音声は VM を通らない              │
│    └ 台帳と制御 ──► [relay] ──► [queue_server] ──► [worker]    │
│                      端末          VM              VM         │
└──────────────────────────────────────────────────────────────┘
```

**なぜ二層なのか**: 通話の遅延を Google 側だけに閉じ込め、重い処理（STT・検索・
端末操作）は VM のジョブキューに逃がすため。Live の `tool_call` を受けたら即座に
「受け付けました」と返し、結果は後から `clientContent` で注入する。

---

## 中身

| パス | 内容 |
|---|---|
| `musephone/` | 共通層（`common/adb.py` = ADB UI操作、`common/dsp.py`、`common/framing.py` = Pi⇔VM フレーミング、`common/ssh.py`、`common/tunnel.py`）。phone-call 側の旧名モジュールは後方互換シム |
| `dedicated-phone/phone-bridge/` | ADB 越しの端末操作。`phone.py`（操作）、`forwarder.py`（CONNECT 中継）、`watchdog.py`（監視）、`posts_lib.py` / `x_search.py`（X の収集）。配備先: `~/musephone/dedicated-phone/phone-bridge/`（実機未検証） |
| `phone-call/` | 専用端末を「電話」として使う音声会話システム。`README.md` にモジュール構成・セットアップ、`DESIGN.md` に設計、`docs/decisions.md` に実測根拠。代表モジュール: `test_call.py` / `store_call.py` / `pi_bridge.py` / `bt_control.py` / `volume_control.py` / `android_control.py` / `precheck.py` / `pi_ssh.py` |
| `xperia-muse/` | Xperia上のClaudeアプリ操作。`xperia_muse_input.py`（SENDインテント入力・送信・返信完了検知）、`muse-watch/`（Accessibility＋通知リスナーの常駐アプリ）。詳細は `xperia-muse/README.md` |
| `scripts/` | `test_all.sh`（全 suite 並列実行）、`check_secrets.sh`（秘密値・禁止ファイル検査） |
| `voice-conversation/voice-system/` | 音声会話の本体。`queue_server.py`（台帳）、`relay/relay.py`（端末側の中継）、`relay/vm_poller.py`（VM側ポーラ）、`client.html`（通話クライアント）、`voice_worker.py`（STT＋相槌）、`token_keeper.py`（Liveトークン補充）、`diag.py`（構造化ログ・マスク）、`retry.py`（バックオフ） |
| `docs/audit-round8.md` | 実機未検証一覧 U1〜U16 の正本、ラウンド8 の修正ログ・ゲート実測（`audit-round6.md` / `audit-round7.md` は履歴文書） |
| `voice-conversation/live-test/` | Gemini Live の挙動を確かめた使い捨てプローブ群。設計判断の根拠がここにある |
| `voice-conversation/stt-test/` | STT のベンチマーク |
| `REVIEW-20261030.md` | 全ファイル精読による棚卸し。バグ 22 件・不要ファイル 14 件・改善提案 15 件と、その対応結果 |
| `voice-conversation/voice-system/DESIGN.md` | § 番号つき設計。各ソース冒頭から `DESIGN.md §3.2` のように逆参照している |

---

## 動かす（概要）

```sh
# 1. 端末側（Termux）: 中継サーバを置く
curl -sO <VM のキュー>/pub/setup.sh && BASE=<VM のキュー> bash setup.sh

# 2. VM 側: 台帳サービス
cd voice-conversation/voice-system
echo "$(openssl rand -hex 32)" > .auth_token && chmod 600 .auth_token
bash install-service.sh          # voice-queue.service (既定 :8765)

# 3. テスト（ネットワーク・実機不要）
./tests/run-tests.sh
```

`live_config.json` にモデル ID・システム指示・ツール定義を置く（コードに直書きしない）。
Gemini の API キーは環境変数 `GEMINI_API_KEY` か `.gemini_key`（600 権限）から読む。

配備物の生成は `./sync-pub.sh`。`pub/` の 3 ファイルは生成物なので追跡していない。

音声クリップ（`clips/*.wav`）は `python3 generate_clips.py` で再生成する。リポジトリには
含めていない。

---

## テスト

全 suite をまとめて実行する（4 suite 並列、ネットワーク・実機不要）。

```sh
sh scripts/test_all.sh
```

実測件数（ラウンド8後）: musephone/common 149 / phone-bridge 33 /
phone-call 519（skip 5: 録音 fixture 4 + 実網 1）/ voice-system Python 63 +
client checks 88（合計 Python 764）。client checks は `node` 必須
（無い環境では skip）。最新のゲート実測は `docs/audit-round8.md` を参照。

phone-call だけ実行する場合:

```sh
cd phone-call && python3 -m unittest discover -s tests -q
```

---

## このリポジトリに含めていないもの

- 資格情報（`.auth_token` / `.gemini_key` / `.token` / `.env`）と SQLite の実データ
- 生成された音声ファイル（`*.wav`）
- プロジェクト管理（Jira チケット）、調査メモ、下書き

## セキュリティ上の前提

- ADB は端末の全権。tailnet 内に限定し、第三者と共有しないこと
- 台帳サービスは全エンドポイントで Bearer 認証。公開は `/health` / `/client` と `/pub/*` の明示 allowlist（`setup.sh` / `relay.py` / `relay-run.sh` / `client.html`）のみ
- 中継はトークン未設定時に全保護エンドポイントを拒否する（fail-closed）。公開は `/health` / `/client` と localhost 限定の `/setup/token/<hex>`（トークン未設定時のみ）
- 実機未検証（token 権限・公開エンドポイント）は `docs/audit-round8.md` U12 を参照
- 診断ログは資格情報らしいキーを書く前にマスクする（`diag.py`）
- コミット時の秘密値混入検査: `git config core.hooksPath .githooks`（`.githooks/pre-commit` が `scripts/check_secrets.sh` を実行）

## ライセンス

ライセンスは付与していません（All rights reserved）。参照・学習のため公開しています。
再利用したい場合は issue で連絡してください。
