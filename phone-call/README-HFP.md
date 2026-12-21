# HFP音声経路: 検証手順案（Phase 2）

## 方式の判断
- Pi = HFP Hands-Free (HF、ヘッドセット役)、Xperia = Audio Gateway (AG)。
- 発信・切断・DTMFはADB（call.py）で行い、oFonoは通話制御に使わない。
- 現行 `51-musephone-hfp.conf` は `bluez5.hfphsp-backend = "ofono"` を設定済み
  （2026-12-20 A/B: native の transport 再生成 race 回避。oFono 2.16導入。
  backend 選択は設定ファイルのみでコード分岐なし）。
  `bluez5.roles = [ hfp_hf ]`、`enable-msbc = false`（CVSD固定）。
- headless構成では `ofono-musephone.conf` を `/etc/dbus-1/system.d/` に配置し、
  WirePlumber実行ユーザーの HandsfreeAudioAgent 登録を許可する
  （無いと Xperia発 eSCO を "Reject SCO: Agent not registered" で拒否）。
- ロールバック: backend を native に戻し wireplumber 再起動 + ofono 停止。
  出典: WirePlumber公式ドキュメント（bluez5.roles既定にhfp_hf含む、
  hfphsp-backend既定native）https://pipewire.pages.freedesktop.org/wireplumber/daemon/configuration/bluetooth.html

## 手順（Phase 2、本人のスマホ操作あり）
1. 回線が速い時に導入（pipewire一式で新規約53パッケージ、128kbpsでは重い）:
   `sudo apt install pipewire wireplumber libspa-0.2-bluetooth ofono`
2. `51-musephone-hfp.conf` を `~/.config/wireplumber/wireplumber.conf.d/` へ配置。
   `ofono-musephone.conf` を `/etc/dbus-1/system.d/` へ配置し、policy の
   user 名を WirePlumber 実行ユーザーに置換。dbus reload + ofono/wireplumber 再起動。
3. ユーザーサービス起動: `systemctl --user enable --now pipewire wireplumber`
   （headless常駐なら `loginctl enable-linger pi-user` も検討）
4. ペアリング（本人操作）: Piを discoverable にし、XperiaのBluetooth設定から
   「RaspberryPi」を選んでペアリング。通話音声プロファイルが有効か確認。
5. 疎通確認: `pw-cli ls Node` に bluez の入出力ノードが出ること。
   自分の別番号へテスト発信し、`pw-record` で相手音声が録れること、
   `pw-play` の音が相手に届くことを確認（実発信は本人の明示指示後）。

## 落とし穴
- SCOはCVSD 8kHz（mSBC有効なら16kHz）。音質は電話品質で十分だが、
  Gemini LiveへはVM側でリサンプルする。
- Pi内蔵BTはWi-Fiとアンテナ共有。テザリングWi-Fiと同時使用で
  SCOが不安定なら、USB BTドングル追加か有線TRRS分岐へ切替。
- ペアリング後、Xperia側で「通話音声」がOFFだと音が来ない。
