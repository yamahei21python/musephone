"""Bluetooth / BlueZ / Xperia ADB UI 操作と btmon 記録。

pi_bridge.py から分離した BT 責務モジュール (stdlib のみ)。
ログは pi_bridge.set_log() 相当で注入された関数 (_log) を呼び出し時に使う。
"""
from collections import namedtuple
import json
import os
import re
import subprocess
import time

import android_control


_LOG_FN = None


def set_log(fn):
    """pi_bridge.log を注入する (循環import回避のため呼び出し側が設定)。"""
    global _LOG_FN
    _LOG_FN = fn


def _log(*a):
    if _LOG_FN is not None:
        _LOG_FN(*a)


# bluez_nodes() の戻り値 (sink, source, seen, card_id)
BluezNodes = namedtuple("BluezNodes", "sink source seen card_id")

_NODE_MAC_RE = re.compile(
    r"(bluez_(?:input|output|card)\.)((?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2})")


def mask_node_name(name):
    """bluezノード名に含まれるMACを末尾2オクテットだけ残してマスクする。"""
    if not isinstance(name, str):
        return name

    def _repl(m):
        mac = m.group(2).replace("_", ":")
        parts = mac.split(":")
        masked = ":".join(["XX"] * (len(parts) - 2) + parts[-2:])
        return m.group(1) + masked.replace(":", "_")
    return _NODE_MAC_RE.sub(_repl, name)


def mask_bluez(obj):
    """log/elog/ctrl 出力用にbluezノード名のMACを再帰的にマスクする。"""
    if isinstance(obj, str):
        return mask_node_name(obj)
    if isinstance(obj, tuple):
        return tuple(mask_bluez(v) for v in obj)
    if isinstance(obj, list):
        return [mask_bluez(v) for v in obj]
    if isinstance(obj, dict):
        return {k: mask_bluez(v) for k, v in obj.items()}
    return obj


def bluez_nodes():
    """pw-dump から bluez の sink/source ノード名とcard idを返す。"""
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True,
                             timeout=3).stdout
        objs = json.loads(out)
    except Exception as e:
        _log("pw-dump error", e)
        return BluezNodes(None, None, [], None)
    sink = source = None
    card_id = None
    seen = []
    for o in objs:
        p = (o.get("info") or {}).get("props") or {}
        dev = p.get("device.name", "")
        if dev.startswith("bluez_card."):
            card_id = o.get("id")
        name = p.get("node.name", "")
        if not name.startswith("bluez_"):
            continue
        seen.append((name, p.get("media.class", ""),
                     p.get("api.bluez5.profile", "")))
        if name.startswith("bluez_output"):
            sink = name
        elif name.startswith("bluez_input"):
            source = name
    return BluezNodes(sink, source, seen, card_id)


def card_profile():
    """bluez card の選択中プロファイル名 (params.Profile) を返す。

    idle時は bluez5.profile prop が "off" でも、選択プロファイルが
    audio-gateway なら通話時SCOでノードが生成される想定
    (2026-12-20 SCO深掘り)。間接指標としてprecheckで確認する。
    """
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True,
                             timeout=3).stdout
        objs = json.loads(out)
    except Exception as e:
        _log("pw-dump error (card_profile)", e)
        return None, None
    for o in objs:
        info = o.get("info") or {}
        p = info.get("props") or {}
        if str(p.get("device.name", "")).startswith("bluez_card."):
            prof = (info.get("params") or {}).get("Profile") or []
            name = prof[0].get("name") if prof else None
            return o.get("id"), name
    return None, None


def wpctl_set_profile(card_id, profile):
    try:
        r = subprocess.run(["wpctl", "set-profile", str(card_id), profile],
                           capture_output=True, text=True, timeout=10)
        _log("wpctl set-profile", card_id, profile, "rc", r.returncode,
             r.stderr.strip()[:200])
        return r.returncode == 0
    except Exception as e:
        _log("wpctl set-profile error", e)
        return False


def try_profile_switch(nodes):
    """precheck(idle時)のみ: 選択プロファイルをaudio-gatewayへ寄せる。

    通話中は呼ばない (eSCO競合を踏むため、2026-12-20)。
    """
    card_id = nodes.card_id
    if card_id is None:
        _log("profile switch: no bluez card")
        return
    for profile in ("audio-gateway", "headset-audio-gateway"):
        if wpctl_set_profile(card_id, profile):
            return


def bt_connected():
    try:
        out = subprocess.run(["bluetoothctl", "devices", "Connected"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False
    return "Device " in out


SCO_WATCHDOG_TIMEOUT_S = 12.0


class ScoWatchdog:
    """発信後SCOノード未出現の検出 (純粋ロジック、モックテスト可能)。

    dial時刻から timeout_after 秒でノード無しなら 'timeout' を1回返す。
    ノードが揃えば以後None。以前は5秒でプロファイル切替を試行していたが、
    通話中のプロファイル切替はPipeWire native HFP backendのeSCO
    二重セットアップ競合 (bluez#2987等) を踏む方向のため廃止した
    (2026-12-20)。対策は発信前のBT完全再接続 (BtResetter) 側で行う。
    """

    def __init__(self, timeout_after=SCO_WATCHDOG_TIMEOUT_S):
        self.timeout_after = timeout_after
        self.dial_at = None
        self.timed_out = False
        self.satisfied = False

    def start(self, now):
        self.dial_at = now

    def update(self, now, have_nodes):
        if self.dial_at is None or self.satisfied or self.timed_out:
            return None
        if have_nodes:
            self.satisfied = True
            return None
        if now - self.dial_at >= self.timeout_after:
            self.timed_out = True
            return "timeout"
        return None


def has_sco_nodes(sink, source):
    return bool(sink or source)


def audio_action(dialed, node, running_target):
    """recorder/player の起動判定 (純粋ロジック)。

    発信前は起動しない (残存ノードに張り付いて実SCOリンクが開かない
    事故、2026-12-20 store-call-2)。発信後に現れたノードで起動し、
    ノードが消えたら停止、別ノードに替わったら再起動する。
    """
    if not dialed or not node:
        return "stop" if running_target else None
    if running_target is None:
        return "start"
    if running_target != node:
        return "restart"
    return None


def connected_mac():
    try:
        out = subprocess.run(["bluetoothctl", "devices", "Connected"],
                             capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return None
    m = re.search(r"Device ([0-9A-Fa-f:]{17})", out)
    return m.group(1) if m else None


def bt_disconnect(mac):
    try:
        r = subprocess.run(["bluetoothctl", "disconnect", mac],
                           capture_output=True, text=True, timeout=15)
        _log("bt_disconnect", mac, "rc", r.returncode)
        return r.returncode == 0
    except Exception as e:
        _log("bt_disconnect error", e)
        return False


def set_discoverable_pairable(on):
    """Xperia発再接続のためPiを発見可能・ペアリング可能にする/戻す。"""
    val = "on" if on else "off"
    ok = True
    for cmd in (["bluetoothctl", "discoverable", val],
                ["bluetoothctl", "pairable", val]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=10)
            ok = ok and r.returncode == 0
        except Exception as e:
            _log("set_discoverable_pairable error", cmd, e)
            ok = False
    return ok


def bt_device_name(name=None):
    """BTデバイス名 (引数 > MUSEPHONE_BT_DEVICE_NAME > RaspberryPi)。"""
    return name or os.environ.get("MUSEPHONE_BT_DEVICE_NAME", "RaspberryPi")


def _node_center(node):
    """旧 import 互換。中心座標の計算は android_control に委譲する。"""
    if isinstance(node, str):
        parsed = android_control.parse_nodes(node)
        if len(parsed) != 1:
            return None
        node = parsed[0]
    return android_control.node_center(node)


def wait_connected(is_connected, sleep=time.sleep, clock=time.monotonic,
                   connect_wait=30.0, poll_interval=0.5):
    """is_connected() が True になるまで待つ。成功/最終状態でbool。"""
    deadline = clock() + connect_wait
    while clock() < deadline:
        if is_connected():
            return True
        sleep(poll_interval)
    return bool(is_connected())


def reconnect_via_tap(set_discoverable, tap_connect, wait):
    """発見可能化→タップ→接続待ち。成功でTrue。発見可能化は必ず戻す。"""
    set_discoverable(True)
    try:
        if not tap_connect():
            return False
        return wait()
    finally:
        set_discoverable(False)


def parse_tap_target(xml, name=None):
    """uiautomator dump XMLから接続タップ座標を返す。純粋関数。

    一覧画面では対象デバイス名ノードの中心を返す (行右端の歯車
    アイコンを避ける)。デバイス詳細画面 (entity_header_title) では
    タイトルはタップ不可のため「接続」ボタンの中心を返す
    (2026-12-20実測: 詳細画面に留まったままタイトルをタップし続け
    BT再接続が2回失敗した。am start BLUETOOTH_SETTINGS では
    バックスタックが戻らず詳細画面が残る)。
    詳細画面が別デバイスのものなら誤接続防止のためNone。
    見つからなければNone。
    """
    name = bt_device_name(name)
    nodes = android_control.parse_nodes(xml)
    header = None
    connect_btn = None
    title_target = None
    for node in nodes:
        text = node["text"]
        rid = node["resource_id"]
        if rid.endswith("entity_header_title"):
            header = text
        elif text == "接続" and rid.endswith("button2"):
            connect_btn = android_control.node_center(node)
        elif text == name and title_target is None:
            title_target = android_control.node_center(node)
    if header is not None:
        if header != name:
            return None
        return connect_btn
    return title_target


def go_home(sleep=time.sleep):
    """Xperiaをホーム画面へ戻す (本人恒常指示 2026-12-20)。

    一連の動作 (precheck/BT再接続/発信/通話終了) はホーム画面から
    開始してホーム画面で終わる。途中で設定画面等へ遷移しても、
    次回開始時にホームから始まることを担保する。
    """
    return android_control.home(sleep=sleep, log=_log)


def xperia_tap_connect(name=None, attempts=3, sleep=time.sleep):
    """XperiaのBluetooth設定画面でPi行をタップしXperia発で接続させる。

    Pi発の bluetoothctl connect / ConnectProfile は実測で常時
    タイムアウトする (2026-12-20: 42秒でle-connection-abort、
    SDP record取得timeout)。Xperia発 (設定画面タップ) は成功した。
    そのため再接続はADB UI操作で行う。
    """
    name = bt_device_name(name)
    for attempt in range(attempts):
        try:
            android_control.start_activity(
                "android.settings.BLUETOOTH_SETTINGS")
            sleep(3)
            xml = android_control.dump_xml()
        except Exception as e:
            _log("xperia_tap_connect adb error", e)
            continue
        target = parse_tap_target(xml, name)
        if target is None:
            _log("xperia_tap_connect: target not found, attempt", attempt)
            sleep(2)
            continue
        _log("xperia_tap_connect: tap", target, "attempt", attempt)
        try:
            android_control.tap_xy(target[0], target[1])
            return True
        except Exception as e:
            _log("xperia_tap_connect tap error", e)
    return False


def recover_controller(sleep=time.sleep):
    """HCIコントローラ固着からの復旧 (serdev unbind/bind)。

    2026-12-20実測: command tx timeout連発でhci0がDOWNしpower onも
    失敗したが、hci_uart_bcmのunbind/bindでファームウェア再ロード
    され復旧した。sudo (パスワードなし) が必要。
    """
    _log("recover_controller: serdev unbind/bind")
    try:
        for action in ("unbind", "bind"):
            r = subprocess.run(
                ["sudo", "-n", "tee",
                 f"/sys/bus/serial/drivers/hci_uart_bcm/{action}"],
                input="serial0-0",
                capture_output=True, text=True, timeout=20)
            _log("recover_controller", action, "rc", r.returncode)
            sleep(3)
        sleep(5)
        r = subprocess.run(["bluetoothctl", "power", "on"],
                           capture_output=True, text=True, timeout=20)
        _log("recover_controller power on rc", r.returncode)
        return r.returncode == 0
    except Exception as e:
        _log("recover_controller error", e)
        return False


class BtResetter:
    """発信前のBT完全切断→Xperia発再接続 (注入可能・モックテスト可能)。

    eSCO二重セットアップ競合 (bluez#2987等) ではACLを切るまで
    回復せず、残存ノードが無くてもSCOが開かないことがある
    (2026-12-20 store-call-3: クリーン状態から発信しても未出現。
    成功した4回目は接続直後の初回通話)。そのため残存検出時だけでなく
    毎回precheckでACLを張り直し「接続直後の初回通話」条件を作る。
    プロファイル切替サイクルは競合を踏む方向のため使わない。
    再接続はPi発が常時失敗するためXperia発タップで行う。
    失敗したら ok=False で発信を中止させる (fail-safe)。
    """

    def __init__(self, get_mac, disconnect, set_discoverable, tap_connect,
                 is_connected, get_nodes, get_profile, recover,
                 sleep=time.sleep, clock=time.monotonic,
                 connect_wait=30.0, card_wait=15.0, poll_interval=0.5):
        self.get_mac = get_mac
        self.disconnect = disconnect
        self.set_discoverable = set_discoverable
        self.tap_connect = tap_connect
        self.is_connected = is_connected
        self.get_nodes = get_nodes
        self.get_profile = get_profile
        self.recover = recover
        self.sleep = sleep
        self.clock = clock
        self.connect_wait = connect_wait
        self.card_wait = card_wait
        self.poll_interval = poll_interval

    def _wait_connected(self):
        return wait_connected(self.is_connected, self.sleep, self.clock,
                              self.connect_wait, self.poll_interval)

    def _wait_card_clean(self):
        """card出現+残存SCOノード無しを待つ。(sink,source,card_id,ok)"""
        deadline = self.clock() + self.card_wait
        sink = source = card_id = None
        while True:
            sink, source, _seen, card_id = self.get_nodes()
            if card_id is not None and not has_sco_nodes(sink, source):
                return sink, source, card_id, True
            if self.clock() >= deadline:
                return sink, source, card_id, False
            self.sleep(self.poll_interval)

    def _cycle(self):
        """切断→発見可能化→Xperia発タップ→接続待ち。成功でTrue。"""
        mac = self.get_mac()
        if mac:
            self.disconnect(mac)
            self.sleep(2)
        return reconnect_via_tap(
            self.set_discoverable, self.tap_connect, self._wait_connected)

    def reset(self, card_id, sink, source):
        t0 = self.clock()
        result = {"residual_before": has_sco_nodes(sink, source),
                  "action": "bt_reconnect", "ok": False,
                  "recovered_controller": False,
                  "sink": sink, "source": source, "card_id": card_id}
        connected = self._cycle()
        if not connected:
            # コントローラ固着の可能性: serdev再ロードして1回だけ再試行
            result["recovered_controller"] = True
            if self.recover():
                connected = self._cycle()
        if connected:
            sink, source, card_id, clean = self._wait_card_clean()
            _cid, profile = self.get_profile()
            result.update(ok=bool(clean), sink=sink, source=source,
                          card_id=card_id, card_profile=profile)
        result["duration_s"] = round(self.clock() - t0, 2)
        return result


# ---- btmon / カーネルログ記録 (eSCO競合の痕跡確認用) ----

BTMON_KEYWORDS = ("SCO", "Synchronous", "unknown connection",
                  "Disconnect", "Connection Complete", "Reject",
                  "Error", "status", "HCI Command", "HCI Event")


def filter_btmon_lines(lines, keywords=BTMON_KEYWORDS, cap=2000):
    """btmonデコード出力から競合確認に要る行だけ残す (純粋関数)。"""
    out = []
    for line in lines:
        if any(k in line for k in keywords):
            out.append(line.rstrip("\n"))
            if len(out) >= cap:
                break
    return out


def prune_btmon_files(directory, keep=10):
    """session-*-btmon.btsnoop を新しい順に keep 件残し古い組を消す。

    対応する -btmon.txt / -kernel.log も一緒に消す。削除した
    ファイル名リストを返す (純粋寄り、モックテスト可能)。
    """
    try:
        names = [n for n in os.listdir(directory)
                 if n.startswith("session-") and n.endswith("-btmon.btsnoop")]
    except OSError:
        return []
    names.sort(key=lambda n: os.path.getmtime(os.path.join(directory, n)),
               reverse=True)
    deleted = []
    for name in names[keep:]:
        stem = name[:-len("-btmon.btsnoop")]
        for suffix in ("-btmon.btsnoop", "-btmon.txt", "-kernel.log"):
            path = os.path.join(directory, stem + suffix)
            try:
                os.remove(path)
                deleted.append(stem + suffix)
            except OSError:
                pass
    return deleted


class BtmonCapture:
    """セッション中のHCIログ (btmon -w) とカーネルログを残す。

    btmonはroot権限が要る (一般ユーザーは bind channel 不可を実測)。
    sudo -n (パスワードなし) で起動し、終了時に所有権を戻す。
    btsnoopにはSCO音声パケットも含まれるため、保持は直近10セッション
    に制限する (prune_btmon_files)。
    """

    def __init__(self, directory, suffix):
        self.directory = directory
        self.btsnoop_path = os.path.join(
            directory, f"session-{suffix}-btmon.btsnoop")
        self.txt_path = os.path.join(
            directory, f"session-{suffix}-btmon.txt")
        self.kernel_path = os.path.join(
            directory, f"session-{suffix}-kernel.log")
        self.proc = None
        self.started_at = None
        self.error = None

    def start(self):
        self.started_at = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.proc = subprocess.Popen(
                ["sudo", "-n", "btmon", "-w", self.btsnoop_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _log("btmon capture started:", self.btsnoop_path)
            return True
        except Exception as e:
            self.error = repr(e)
            _log("btmon capture start error", e)
            return False

    def stop(self):
        stats = {"btsnoop": os.path.basename(self.btsnoop_path),
                 "bytes": 0, "txt_lines": 0, "kernel_lines": 0,
                 "error": self.error}
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception as e:
                _log("btmon capture stop error", e)
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        try:
            subprocess.run(["sudo", "-n", "chown",
                            f"{os.getuid()}:{os.getgid()}",
                            self.btsnoop_path],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            _log("btmon chown error", e)
        try:
            stats["bytes"] = os.path.getsize(self.btsnoop_path)
        except OSError:
            pass
        stats["txt_lines"] = self._decode_filtered()
        stats["kernel_lines"] = self._kernel_log()
        deleted = prune_btmon_files(self.directory, keep=10)
        if deleted:
            _log("btmon prune deleted:", deleted)
        _log("btmon capture stopped:", stats)
        return stats

    def _decode_filtered(self):
        if not os.path.exists(self.btsnoop_path):
            return 0
        try:
            proc = subprocess.Popen(
                ["sudo", "-n", "btmon", "-r", self.btsnoop_path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True)
            try:
                lines = filter_btmon_lines(proc.stdout)
            finally:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        pass
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except Exception:
                    pass
        except Exception as e:
            _log("btmon decode error", e)
            return 0
        try:
            with open(self.txt_path, "w") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            _log("btmon txt write error", e)
            return 0
        return len(lines)

    def _kernel_log(self):
        if not self.started_at:
            return 0
        try:
            out = subprocess.run(
                ["journalctl", "-k", "--since", self.started_at,
                 "--no-pager"],
                capture_output=True, text=True, timeout=20).stdout
        except Exception as e:
            _log("kernel log error", e)
            return 0
        lines = [ln for ln in out.splitlines()
                 if "Bluetooth" in ln or "hci" in ln.lower()][-500:]
        try:
            with open(self.kernel_path, "w") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            _log("kernel log write error", e)
            return 0
        return len(lines)
