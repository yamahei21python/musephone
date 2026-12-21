#!/usr/bin/env python3
"""Bluetooth 接続/切断/状態確認/リセットの再利用モジュール + CLI。

低レベル操作は bt.py (BlueZ/Xperia ADB UI/BtResetter) に置き、本モジュールは
それらを組み合わせた高レベル操作だけを提供する。precheck / 手動運用 /
将来のスクリプトはここを呼ぶ (毎回手順を考え直さないため)。

使い方 (Pi上):
    python3 bt_control.py status [--json]
    python3 bt_control.py connect --yes [--name NAME]
    python3 bt_control.py disconnect --yes
    python3 bt_control.py reset --yes [--name NAME]
    python3 bt_control.py connect --dry-run   # 状態を変えず計画だけ表示

安全策:
- 状態を変える操作 (connect/disconnect/reset) は --yes 必須。
  --dry-run 時は一切操作しない。
- デバイス名は --name か環境変数 MUSEPHONE_BT_DEVICE_NAME。
- status は読み取りのみ。MACアドレスはマスクして出す。
- 再接続は Pi 発 connect が常時失敗するため Xperia 発タップ方式
  (bt.xperia_tap_connect、2026-12-20実測)。
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt


MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


def mask_mac(mac):
    """MACアドレスを末尾2オクテットだけ残してマスクする (純粋関数)。

    短い/不正な形式は None (全露出させない)。
    """
    if not isinstance(mac, str) or not MAC_RE.match(mac):
        return None
    parts = mac.split(":")
    return ":".join(["XX"] * (len(parts) - 2) + parts[-2:])


class BtControl:
    """BT高レベル操作。依存関数は注入可能 (モックテスト用)。

    既定は bt.py の実関数。precheck のようにテストが pi_bridge 側を
    patch する経路では、deps 経由の関数を渡して使う。
    """

    def __init__(self, get_mac=None, disconnect=None, set_discoverable=None,
                 tap_connect=None, is_connected=None, get_nodes=None,
                 get_profile=None, recover=None, resetter_cls=None,
                 sleep=time.sleep, clock=time.monotonic,
                 connect_wait=30.0, poll_interval=0.5):
        self.get_mac = get_mac or bt.connected_mac
        self.disconnect_fn = disconnect or bt.bt_disconnect
        self.set_discoverable = set_discoverable or bt.set_discoverable_pairable
        self.tap_connect = tap_connect or bt.xperia_tap_connect
        self.is_connected = is_connected or bt.bt_connected
        self.get_nodes = get_nodes or bt.bluez_nodes
        self.get_profile = get_profile or bt.card_profile
        self.recover = recover or bt.recover_controller
        self.resetter_cls = resetter_cls or bt.BtResetter
        self.sleep = sleep
        self.clock = clock
        self.connect_wait = connect_wait
        self.poll_interval = poll_interval

    def status(self):
        """読み取りのみの状態スナップショット (dict)。"""
        sink, source, seen, card_id = self.get_nodes()
        _cid, profile = self.get_profile()
        return {
            "connected": bool(self.is_connected()),
            "mac_masked": mask_mac(self.get_mac()),
            "card_present": card_id is not None,
            "card_profile": profile,
            "sink": sink,
            "source": source,
            "residual_sco_nodes": bt.has_sco_nodes(sink, source),
            "nodes": seen,
        }

    def disconnect(self):
        """接続中デバイスを切断する。未接続なら no-op で ok。"""
        mac = self.get_mac()
        if not mac:
            return {"action": "disconnect", "ok": True,
                    "detail": "not_connected"}
        ok = bool(self.disconnect_fn(mac))
        return {"action": "disconnect", "ok": ok,
                "mac_masked": mask_mac(mac)}

    def _wait_connected(self):
        return bt.wait_connected(self.is_connected, self.sleep, self.clock,
                                 self.connect_wait, self.poll_interval)

    def connect(self, name=None):
        """Xperia発タップで再接続する (発見可能化→タップ→接続待ち)。"""
        if self.is_connected():
            return {"action": "connect", "ok": True,
                    "detail": "already_connected"}
        tap = (lambda: self.tap_connect(name)) if name else self.tap_connect
        ok = bt.reconnect_via_tap(self.set_discoverable, tap,
                                  self._wait_connected)
        return {"action": "connect", "ok": bool(ok)}

    def reset(self, card_id=None, sink=None, source=None, name=None):
        """完全切断→Xperia発再接続 (precheck と同じ BtResetter 経路)。

        card_id/sink/source 省略時は現在値から取得する。
        name 指定時はそのデバイス名をタップ対象にする。
        """
        if card_id is None and sink is None and source is None:
            sink, source, _seen, card_id = self.get_nodes()
        tap = (lambda: self.tap_connect(name)) if name else self.tap_connect
        return self.resetter_cls(
            self.get_mac, self.disconnect_fn, self.set_discoverable,
            tap, self.is_connected, self.get_nodes,
            self.get_profile, self.recover,
            sleep=self.sleep, clock=self.clock,
            connect_wait=self.connect_wait,
            poll_interval=self.poll_interval).reset(card_id, sink, source)


def main(argv=None, control=None):
    p = argparse.ArgumentParser(description="Bluetooth接続/切断/状態確認")
    p.add_argument("command",
                   choices=["status", "connect", "disconnect", "reset"])
    p.add_argument("--name", default=None,
                   help="BTデバイス名 (既定: MUSEPHONE_BT_DEVICE_NAME)")
    p.add_argument("--yes", action="store_true",
                   help="状態変更操作の実行承認 (connect/disconnect/reset)")
    p.add_argument("--dry-run", action="store_true",
                   help="状態を変えず計画だけ表示")
    p.add_argument("--json", action="store_true", help="JSONで出力")
    args = p.parse_args(argv)
    ctl = control or BtControl()

    if args.command == "status":
        result = ctl.status()
    elif args.dry_run:
        result = {"action": args.command, "dry_run": True,
                  "name": args.name or os.environ.get(
                      "MUSEPHONE_BT_DEVICE_NAME", "(default)"),
                  "detail": "no state change"}
    elif not args.yes:
        print(f"{args.command} は状態を変更します。実行するには --yes、"
              "計画確認は --dry-run を付けてください。", file=sys.stderr)
        return 2
    elif args.command == "connect":
        result = ctl.connect(name=args.name)
    elif args.command == "disconnect":
        result = ctl.disconnect()
    else:
        result = ctl.reset(name=args.name)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, default=str))
    else:
        for k, v in result.items():
            print(f"{k}: {v}")
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
