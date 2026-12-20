#!/usr/bin/env python3
"""Pi側音声ブリッジ: SCO source/sink <-> VM (Opus/TCP) + ADB発信制御。

接続方式:
- --serve (本番): systemd user service常駐。Tailscale IPで待ち受け、
  セッションを逐次処理する。SSHセッションとは独立 (2026-12-20再テスト
  失敗の死因がSSH切断SIGHUPだったため)。tokenは
  ~/.config/musephone/token (0600) と ctrl auth で照合するまで
  他の ctrl/audio を処理しない。
- --listen: 1接続のみ待ち受け (旧方式、デバッグ用。本番は --serve)。
- 既定 (旧方式・非推奨): VMの test_call.py --transport ssh が ssh -R で
  逆転送した 127.0.0.1:19001 に接続。SSH認証済み経路のため
  --allow-no-auth を明示した場合のみ無認証を許す。--serve/--listen では
  token必須 (fail-closed、2026-12-20監査)。
フレームは relay.pack_frame 形式。TYPE_AUDIO=1 (Opus 20ms),
TYPE_CTRL=10 (JSON)。発信は VM からの ctrl dial を受けたとき1回だけ。
発信後SCOノードが現れない場合は切断して sco_timeout をVMへ報告する
(ScoWatchdog。通話中のプロファイル切替はeSCO競合を踏むため行わない)。
発信前precheckでは毎回BT完全切断→Xperia発再接続でACLを張り直す
(BtResetter、2026-12-20 eSCO競合対策)。セッション中はbtmon HCIログと
カーネルログを残し、失敗時に競合の痕跡を確認できるようにする。
"""
import argparse
from collections import namedtuple
import hmac
import json
import os
import queue
import secrets
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from relay import OpusCodec, pack_frame, unpack_frame, LEN, FRAME_SAMPLES
from event_log import EventLog, sanitize
from metrics import JitterEstimator, TimingTracker
from observability import SystemSampler

TYPE_AUDIO = 1
TYPE_CTRL = 10
# bluez_nodes() の戻り値 (sink, source, seen, card_id)
BluezNodes = namedtuple("BluezNodes", "sink source seen card_id")
NUMBER_RE = re.compile(r"^0\d{9,10}$")  # 日本国内形式のみ
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.expanduser("~/.config/musephone/token")
_LOG_PATH = os.path.join(HERE, "pi-bridge.log")
try:  # ログローテーション相当: 1MB超えたら1世代だけ退避
    if os.path.getsize(_LOG_PATH) > 1_000_000:
        os.replace(_LOG_PATH, _LOG_PATH + ".1")
except OSError:
    pass
LOG = open(_LOG_PATH, "a", buffering=1)


ELOG = None  # セッションごとに Bridge が設定する構造化ログ


def log(*a):
    msg = sanitize(time.strftime("%H:%M:%S") + " "
                   + " ".join(str(x) for x in a))
    print(msg, flush=True)
    LOG.write(msg + "\n")
    if ELOG is not None:
        ELOG.emit("log", {"msg": msg[9:]})


class Link:
    def __init__(self, host="127.0.0.1", port=19001, sock=None):
        self.sock = sock or socket.create_connection((host, port), timeout=15)
        self.sock.settimeout(None)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.seq = 0
        self.t0 = time.monotonic()
        self.send_lock = threading.Lock()

    def send(self, ftype, payload):
        ts = int((time.monotonic() - self.t0) * 1000)
        frame = pack_frame(self.seq, ts, payload, ftype)
        with self.send_lock:
            self.sock.sendall(LEN.pack(len(frame)) + frame)
            self.seq += 1

    def send_ctrl(self, obj):
        self.send(TYPE_CTRL, json.dumps(obj).encode())

    def send_batch(self, ftype, payloads):
        blob = b""
        for payload in payloads:
            ts = int((time.monotonic() - self.t0) * 1000)
            frame = pack_frame(self.seq, ts, payload, ftype)
            blob += LEN.pack(len(frame)) + frame
            self.seq += 1
        with self.send_lock:
            self.sock.sendall(blob)

    def recv_loop(self, on_audio, on_ctrl, on_close=None):
        buf = b""
        while True:
            while len(buf) < LEN.size:
                chunk = self.sock.recv(65536)
                if not chunk:
                    if on_close:
                        on_close()
                    return
                buf += chunk
            (flen,) = LEN.unpack(buf[:LEN.size])
            while len(buf) < LEN.size + flen:
                chunk = self.sock.recv(65536)
                if not chunk:
                    if on_close:
                        on_close()
                    return
                buf += chunk
            data, buf = buf[LEN.size:LEN.size + flen], buf[LEN.size + flen:]
            try:
                ftype, seq, ts, payload = unpack_frame(data)
            except ValueError:
                continue
            if ftype == TYPE_AUDIO:
                on_audio(payload)
            elif ftype == TYPE_CTRL:
                on_ctrl(json.loads(payload.decode()))


def bluez_nodes():
    """pw-dump から bluez の sink/source ノード名とcard idを返す。"""
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True,
                             timeout=3).stdout
        objs = json.loads(out)
    except Exception as e:
        log("pw-dump error", e)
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
        log("pw-dump error (card_profile)", e)
        return None, None
    for o in objs:
        info = o.get("info") or {}
        p = info.get("props") or {}
        if str(p.get("device.name", "")).startswith("bluez_card."):
            prof = (info.get("params") or {}).get("Profile") or []
            name = prof[0].get("name") if prof else None
            return o.get("id"), name
    return None, None


def call_state():
    try:
        out = subprocess.run(["adb", "shell", "dumpsys", "telephony.registry"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    states = [int(x) for x in re.findall(r"mCallState=(\d+)", out)]
    return max(states) if states else None


# --- 通話中音量制御 (反響対策、2026-12-20) ---
# 本人フィードバック: 自分の声だけが反響して聞こえる (AI音声は反響なし)。
# settings DB書き換えはAudioService実音量に効かず、cmd media_session
# volumeもAppOps不具合で弾かれるため、通話中の音量キー (keyevent 25) が
# 残る手段。job=10実測 (応答なし発信): 音量キー6回で
# STREAM_BLUETOOTH_SCO bt_sco 15->9 (1回=1段)、VOICE_CALLは不変。
# つまり通話中キーはSCOストリームを操作する。SCOはMin0/Max15。
# 目標値は6にする (2026-12-20 job=11で見直し): 下限1まで下げたら
# 相手音声RMSが最大151でゲート閾値450に届かず会話不成立 (反響は
# 消えた)。音量15のjob=9では発話RMS数千 (p95約5800) で会話成立・
# 反響あり。Androidの音量カーブを1段約2〜2.5dBと推定すると、
# 15->6は約18〜22dB低下 (振幅約0.08〜0.13倍) で、発話RMSは
# 数百程度まで落ちるが、ゲート閾値を180へ下げ+AGC最大10倍
# (audio_input.py) と合わせれば第一声を拾える見込み。録音
# (test-call4/job=9) を0.09倍にスケールした事前検証でも、呼出音では
# 解放されず発話で解放された。目標5 (約0.06倍) では同検証で
# 解放されなかったため6を採用。反響が残れば5、ゲート不発なら
# 7へ段階調整する。
# 回数はbeforeスナップショットの現在値から目標値までの差分で決め、
# 現在値が目標未満 (job=11後の1等) なら音量キー上げ (keyevent 24)
# で戻す。現在値不明時は、まず下げ15回で最小0へ頭打ちさせてから
# 上げ目標値回で確定させる。
# Pi側wpctl sink 0.5はjob=10でAndroid側への同期が確認できず、AI音声を
# 相手へ小さくするだけなので外した (2026-12-20)。
VOLUME_UP_KEYEVENT = 24
VOLUME_DOWN_KEYEVENT = 25
SCO_VOLUME_TARGET_INDEX = 6
SCO_VOLUME_MAX_PRESSES = 15  # Max15->Min0 の全段数 (現在値不明時の上限)


def parse_stream_volumes(text):
    """dumpsys audio から対象ストリームの実音量を抽出する (純粋パーサ)。

    戻り値: {stream: {"min": int, "max": int,
                      "current": {device: index}, "devices": str}}
    """
    wanted = ("STREAM_VOICE_CALL", "STREAM_BLUETOOTH_SCO")
    out = {}
    current_stream = None
    for line in (text or "").splitlines():
        if line.startswith("- "):
            # "- VOLUME GROUP ..." 等の見出しでもセクションを閉じる
            # (閉じないと後続のMin/Max/Currentで上書きされる)
            current_stream = None
        m = re.match(r"- (STREAM_\w+)(?: \(aliased.*\))?:\s*$", line)
        if m:
            current_stream = m.group(1) if m.group(1) in wanted else None
            if current_stream and current_stream not in out:
                out[current_stream] = {"current": {}}
            elif current_stream:
                current_stream = None  # 2回目以降 (VOLUME GROUP等) は無視
            continue
        if current_stream is None:
            continue
        s = line.strip()
        m = re.match(r"(Min|Max):\s*(\d+)", s)
        if m:
            out[current_stream][m.group(1).lower()] = int(m.group(2))
            continue
        if s.startswith("Current:"):
            out[current_stream]["current"] = {
                dev: int(idx) for _num, dev, idx in
                re.findall(r"(\d+) \(([^)]+)\):\s*(\d+)", s)}
            continue
        if s.startswith("Devices:"):
            out[current_stream]["devices"] = s[len("Devices:"):].strip()
    return out


def android_audio_volumes(run=subprocess.run):
    """dumpsys audio の実音量スナップショット (失敗時は error)。"""
    try:
        r = run(["adb", "shell", "dumpsys", "audio"],
                capture_output=True, text=True, timeout=15)
        return parse_stream_volumes(r.stdout)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def send_volume_keys(plan, run=subprocess.run,
                     sleep=time.sleep, interval_s=0.05):
    """音量キー計画 [(keyevent, 回数), ...] を順に送る。rc のリスト。"""
    rcs = []
    total = sum(n for _k, n in plan)
    sent = 0
    for keyevent, presses in plan:
        for _ in range(presses):
            r = run(["adb", "shell", "input", "keyevent",
                     str(keyevent)],
                    capture_output=True, text=True, timeout=10)
            rcs.append(r.returncode)
            sent += 1
            if sent < total:
                sleep(interval_s)
    return rcs


def send_volume_down(presses=SCO_VOLUME_MAX_PRESSES, run=subprocess.run,
                     sleep=time.sleep, interval_s=0.05):
    """音量キー (VOLUME_DOWN) を presses 回送る。戻り値: rc のリスト。"""
    return send_volume_keys([(VOLUME_DOWN_KEYEVENT, presses)],
                            run=run, sleep=sleep, interval_s=interval_s)


def volume_key_plan(before, target=SCO_VOLUME_TARGET_INDEX):
    """beforeスナップショットから目標値targetへ合わせるキー計画。

    STREAM_BLUETOOTH_SCO bt_sco現在値が読めれば差分だけ下げる/上げる
    (現在値が目標未満なら VOLUME_UP で戻す)。読めなければ下げ15回で
    最小0へ頭打ちさせてから上げtarget回で確定させる。
    戻り値: [(keyevent, 回数), ...] (回数0の段は含めない)。
    """
    try:
        sco = (before or {}).get("STREAM_BLUETOOTH_SCO") or {}
        current = (sco.get("current") or {}).get("bt_sco")
        if current is None:
            raise ValueError("current unknown")
        diff = int(current) - target
    except Exception:
        return [(VOLUME_DOWN_KEYEVENT, SCO_VOLUME_MAX_PRESSES),
                (VOLUME_UP_KEYEVENT, target)]
    if diff > 0:
        return [(VOLUME_DOWN_KEYEVENT,
                 min(SCO_VOLUME_MAX_PRESSES, diff))]
    if diff < 0:
        return [(VOLUME_UP_KEYEVENT,
                 min(SCO_VOLUME_MAX_PRESSES, -diff))]
    return []


def volume_control_should_run(dialed, state, have_fresh_nodes, already_done):
    """音量制御の発火判定 (純粋ロジック)。

    通話中 (state==2=offhook) かつ発信後に現れたSCOノードで
    recorder/player起動済みのときだけ1回。通話外で音量キーを送ると
    MUSIC音量が下がるだけなので、条件を満たすまで送らない。
    """
    return bool(dialed and state == 2 and have_fresh_nodes
                and not already_done)


def bt_connected():
    try:
        out = subprocess.run(["bluetoothctl", "devices", "Connected"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False
    return "Device " in out


class ScoWatchdog:
    """発信後SCOノード未出現の検出 (純粋ロジック、モックテスト可能)。

    dial時刻から timeout_after 秒でノード無しなら 'timeout' を1回返す。
    ノードが揃えば以後None。以前は5秒でプロファイル切替を試行していたが、
    通話中のプロファイル切替はPipeWire native HFP backendのeSCO
    二重セットアップ競合 (bluez#2987等) を踏む方向のため廃止した
    (2026-12-20)。対策は発信前のBT完全再接続 (BtResetter) 側で行う。
    """

    def __init__(self, timeout_after=12.0):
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
        log("bt_disconnect", mac, "rc", r.returncode)
        return r.returncode == 0
    except Exception as e:
        log("bt_disconnect error", e)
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
            log("set_discoverable_pairable error", cmd, e)
            ok = False
    return ok


def _node_center(node):
    b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
    if not b:
        return None
    x1, y1, x2, y2 = (int(v) for v in b.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def parse_tap_target(xml, name="RaspberryPi"):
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
    nodes = re.findall(r"<node [^>]*>", xml or "")
    header = None
    connect_btn = None
    title_target = None
    for node in nodes:
        m = re.search(r'text="([^"]*)"', node)
        text = m.group(1) if m else ""
        rid = re.search(r'resource-id="([^"]*)"', node)
        rid = rid.group(1) if rid else ""
        if rid.endswith("entity_header_title"):
            header = text
        elif text == "接続" and rid.endswith("button2"):
            connect_btn = _node_center(node)
        elif text == name and title_target is None:
            title_target = _node_center(node)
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
    try:
        r = subprocess.run(["adb", "shell", "input", "keyevent", "3"],
                           capture_output=True, text=True, timeout=10)
        sleep(0.5)
        log("go_home rc", r.returncode)
        return r.returncode == 0
    except Exception as e:
        log("go_home error", e)
        return False


def xperia_tap_connect(name="RaspberryPi", attempts=3, sleep=time.sleep):
    """XperiaのBluetooth設定画面でPi行をタップしXperia発で接続させる。

    Pi発の bluetoothctl connect / ConnectProfile は実測で常時
    タイムアウトする (2026-12-20: 42秒でle-connection-abort、
    SDP record取得timeout)。Xperia発 (設定画面タップ) は成功した。
    そのため再接続はADB UI操作で行う。
    """
    for attempt in range(attempts):
        try:
            subprocess.run(
                ["adb", "shell", "am", "start", "-a",
                 "android.settings.BLUETOOTH_SETTINGS"],
                capture_output=True, text=True, timeout=15)
            sleep(3)
            subprocess.run(["adb", "shell", "uiautomator", "dump",
                            "/sdcard/ui.xml"],
                           capture_output=True, text=True, timeout=20)
            xml = subprocess.run(["adb", "shell", "cat", "/sdcard/ui.xml"],
                                 capture_output=True, text=True,
                                 timeout=15).stdout
        except Exception as e:
            log("xperia_tap_connect adb error", e)
            continue
        target = parse_tap_target(xml, name)
        if target is None:
            log("xperia_tap_connect: target not found, attempt", attempt)
            sleep(2)
            continue
        log("xperia_tap_connect: tap", target, "attempt", attempt)
        try:
            subprocess.run(["adb", "shell", "input", "tap",
                            str(target[0]), str(target[1])],
                           capture_output=True, text=True, timeout=15)
            return True
        except Exception as e:
            log("xperia_tap_connect tap error", e)
    return False


def recover_controller(sleep=time.sleep):
    """HCIコントローラ固着からの復旧 (serdev unbind/bind)。

    2026-12-20実測: command tx timeout連発でhci0がDOWNしpower onも
    失敗したが、hci_uart_bcmのunbind/bindでファームウェア再ロード
    され復旧した。sudo (パスワードなし) が必要。
    """
    log("recover_controller: serdev unbind/bind")
    try:
        for action in ("unbind", "bind"):
            with open(f"/tmp/.musephone-{action}", "w") as f:
                f.write("serial0-0")
            r = subprocess.run(
                ["sudo", "-n", "tee",
                 f"/sys/bus/serial/drivers/hci_uart_bcm/{action}"],
                stdin=open(f"/tmp/.musephone-{action}"),
                capture_output=True, text=True, timeout=20)
            log("recover_controller", action, "rc", r.returncode)
            sleep(3)
        sleep(5)
        r = subprocess.run(["bluetoothctl", "power", "on"],
                           capture_output=True, text=True, timeout=20)
        log("recover_controller power on rc", r.returncode)
        return r.returncode == 0
    except Exception as e:
        log("recover_controller error", e)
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
        deadline = self.clock() + self.connect_wait
        while self.clock() < deadline:
            if self.is_connected():
                return True
            self.sleep(self.poll_interval)
        return self.is_connected()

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
        self.set_discoverable(True)
        try:
            if not self.tap_connect():
                return False
            return self._wait_connected()
        finally:
            self.set_discoverable(False)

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
            log("btmon capture started:", self.btsnoop_path)
            return True
        except Exception as e:
            self.error = repr(e)
            log("btmon capture start error", e)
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
                log("btmon capture stop error", e)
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
            stats["bytes"] = os.path.getsize(self.btsnoop_path)
        except OSError:
            pass
        stats["txt_lines"] = self._decode_filtered()
        stats["kernel_lines"] = self._kernel_log()
        deleted = prune_btmon_files(self.directory, keep=10)
        if deleted:
            log("btmon prune deleted:", deleted)
        log("btmon capture stopped:", stats)
        return stats

    def _decode_filtered(self):
        if not os.path.exists(self.btsnoop_path):
            return 0
        try:
            proc = subprocess.Popen(
                ["sudo", "-n", "btmon", "-r", self.btsnoop_path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True)
            lines = filter_btmon_lines(proc.stdout)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
        except Exception as e:
            log("btmon decode error", e)
            return 0
        try:
            with open(self.txt_path, "w") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            log("btmon txt write error", e)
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
            log("kernel log error", e)
            return 0
        lines = [ln for ln in out.splitlines()
                 if "Bluetooth" in ln or "hci" in ln.lower()][-500:]
        try:
            with open(self.kernel_path, "w") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            log("kernel log write error", e)
            return 0
        return len(lines)


def wpctl_set_profile(card_id, profile):
    try:
        r = subprocess.run(["wpctl", "set-profile", str(card_id), profile],
                           capture_output=True, text=True, timeout=10)
        log("wpctl set-profile", card_id, profile, "rc", r.returncode,
            r.stderr.strip()[:200])
        return r.returncode == 0
    except Exception as e:
        log("wpctl set-profile error", e)
        return False


class Bridge:
    def __init__(self, link=None, prebuffer_frames=25, token=None,
                 allow_no_auth=False, raw_dir=None, capture_btmon=False):
        self.link = link or Link()
        self.prebuffer_frames = prebuffer_frames
        self.token = token or os.environ.get("MUSEPHONE_TOKEN") or None
        # fail-closed: token欠落/空でも無認証にはしない (2026-12-20監査)。
        # 例外はSSH認証済み旧経路で --allow-no-auth を明示した場合のみ。
        self.authed = bool(allow_no_auth)
        self.watchdog = ScoWatchdog()
        self.nodes = BluezNodes(None, None, [], None)
        self.state = None
        self._poll_stop = threading.Event()
        self.enc = OpusCodec(bitrate=16000)  # user -> VM (SCO 8kHzには十分)
        self.dec = OpusCodec(bitrate=16000)  # VM -> user
        self.play_q = queue.Queue()
        self.dialed = False
        self.stop = False
        self.rec_proc = None
        self.play_proc = None
        self.rec_source = None   # recorderが掴んでいるノード名
        self.play_sink = None    # playerが掴んでいるノード名
        # raw録音はセッションごとに別名 (上書きで前回記録を消さない)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        suffix = f"{stamp}-{os.getpid()}-{secrets.token_hex(3)}"
        raw_dir = raw_dir or HERE
        self.user_raw_path = os.path.join(raw_dir, f"session-{suffix}-user.raw")
        self.ai_raw_path = os.path.join(raw_dir, f"session-{suffix}-ai.raw")
        self.user_raw = open(self.user_raw_path, "wb")
        self.ai_raw = open(self.ai_raw_path, "wb")
        self.stats = {"user_frames": 0, "ai_frames": 0, "play_dropped": 0}
        # --- 時間計測・統計 (2026-12-20 計測強化) ---
        self.t0 = time.monotonic()
        self.timing = TimingTracker()
        self.timing.mark("session_start", 0.0)
        self.rec_arrival = JitterEstimator()   # pw-recordフレーム生産間隔
        self.ai_arrival = JitterEstimator()    # VM->Pi AIフレーム到着間隔
        self.play_underruns = 0                # 再生中キュー空で無音挿入
        self.play_prebuffer_wait_s = None
        self.play_queue_max = 0
        # 通話中音量制御 (反響対策): offhook+SCOノード確定後に1回だけ
        self.volume_control = None
        self._volume_control_done = False
        self.pi_errors = []
        global ELOG
        ELOG = EventLog(os.path.join(
            raw_dir, f"session-{suffix}-events.jsonl"), side="pi",
            session=suffix)
        self.elog = ELOG
        self.elog.emit("session_start", {"raw_suffix": suffix})
        # HCIログ記録: precheckのBT再接続から通話終了までを残し、
        # eSCO競合 (duplicate setup / unknown connection handle等) を
        # 次回失敗時に確認できるようにする。本番経路のみ有効。
        # 観測面拡充: Piシステム/BTリンク/Android/ネットワーク定期記録
        self.sampler = SystemSampler(get_mac=connected_mac)
        self.capture_btmon = capture_btmon
        self._profile_last = None
        self.btmon = BtmonCapture(raw_dir, suffix) if capture_btmon else None
        if self.btmon is not None:
            self.btmon.start()

    def now(self):
        return time.monotonic() - self.t0

    def _err(self, kind, detail):
        if len(self.pi_errors) < 200:
            self.pi_errors.append({"t_s": round(self.now(), 3),
                                   "kind": kind,
                                   "detail": sanitize(str(detail))[:300]})

    def pi_metrics(self):
        self.timing.mark("session_end", self.now(), overwrite=True)
        return {
            "stats": self.stats,
            "timing": self.timing.summary(),
            "rec_frame_interval": self.rec_arrival.summary(),
            "ai_frame_arrival": self.ai_arrival.summary(),
            "play_underruns": self.play_underruns,
            "play_prebuffer_wait_s": self.play_prebuffer_wait_s,
            "play_queue_max": self.play_queue_max,
            "volume_control": self.volume_control,
            "errors": self.pi_errors,
            "observability": self.sampler.summary(),
        }

    # ---- VM -> Pi ----
    def on_audio(self, payload):
        if not self.authed:
            return
        pcm = self.dec.decode(payload)
        self.ai_arrival.note_frame(self.now())
        self.stats["ai_frames"] += 1
        self.ai_raw.write(pcm)
        if self.play_q.qsize() > 150:  # 3秒超は古い方を捨てる
            try:
                self.play_q.get_nowait()
                self.stats["play_dropped"] += 1
            except queue.Empty:
                pass
        self.play_q.put(pcm)
        self.play_queue_max = max(self.play_queue_max, self.play_q.qsize())

    def on_ctrl(self, obj):
        cmd = obj.get("cmd")
        if cmd == "auth":
            ok = bool(self.token) and hmac.compare_digest(
                str(obj.get("token", "")), self.token)
            self.authed = ok
            log("auth", "ok" if ok else "FAILED")
            self.link.send_ctrl({"event": "auth_result", "ok": ok})
            return
        if not self.authed:
            log("ctrl before auth ignored:", cmd)
            return
        if cmd == "ping":
            # VM/Pi時計ずれ推定用。受信・送信壁時計を返す
            pi_recv = time.time()
            self.link.send_ctrl({"event": "pong",
                                 "vm_send_wall": obj.get("vm_send_wall"),
                                 "pi_recv_wall": pi_recv,
                                 "pi_send_wall": time.time()})
            return
        log("ctrl from VM:", obj)
        if cmd == "precheck":
            # 一連の動作はホーム画面から開始する (本人恒常指示)
            go_home()
            self.elog.emit("go_home", {"when": "precheck_start"})
            self.timing.mark("precheck_start", self.now())
            sink, source, seen, card_id = bluez_nodes()
            state = call_state()
            # eSCO競合対策: 通話前は毎回BT完全切断→Xperia発再接続で
            # ACLを張り直す (BtResetter)。残存ノードが無くてもSCOが
            # 開かないことがあるため残存検出時に限らない
            # (2026-12-20 store-call-3)。通話中 (state!=0) は切らない。
            # リセット失敗時は発信中止 (fail-safe)。
            reset = {"residual_before": has_sco_nodes(sink, source),
                     "action": "none", "ok": state == 0}
            if state == 0:
                reset = BtResetter(
                    connected_mac, bt_disconnect,
                    set_discoverable_pairable, xperia_tap_connect,
                    bt_connected, bluez_nodes, card_profile,
                    recover_controller).reset(card_id, sink, source)
                log("precheck bt_reset:", reset)
                self.elog.emit("bt_reset", reset)
                sink, source, seen, card_id = bluez_nodes()
            # SCO対策: 発信前にプロファイルをaudio-gatewayへ寄せる
            _, profile = card_profile()
            if card_id is not None and profile != "audio-gateway":
                log("precheck: profile", profile, "-> set audio-gateway")
                self.nodes = BluezNodes(sink, source, seen, card_id)
                self.try_profile_switch()
                _, profile = card_profile()
                sink, source, seen, card_id = bluez_nodes()
            # 反響対策の音量制御は通話開始後 (offhook+SCO確定) に行う。
            # settings値書き換えは実音量に効かないと実測で判明したため
            # precheckでの最小化処理は廃止した (2026-12-20)。
            result = {"event": "precheck_result",
                      "volume_control": "in_call_keyevent_to_target6",
                      "bt_connected": bt_connected(),
                      "card_present": card_id is not None,
                      "card_profile": profile,
                      "call_state": state,
                      "nodes": seen,
                      "bt_reset": reset,
                      "residual_nodes": has_sco_nodes(sink, source)}
            result["ok"] = bool(result["bt_connected"]
                                and result["card_present"]
                                and result["card_profile"] == "audio-gateway"
                                and result["call_state"] == 0
                                and reset["ok"]
                                and not result["residual_nodes"])
            self.timing.mark("precheck_end", self.now())
            log("precheck:", result)
            self.elog.emit("precheck", result)
            self.link.send_ctrl(result)
        elif cmd == "dial" and not self.dialed:
            # 多層防御: VM側ガードに加えPi側でも番号形式と承認を確認
            # (2026-12-20監査)。不備なら発信せず dial_rejected を返す。
            number = str(obj.get("number", ""))
            if not NUMBER_RE.match(number) or obj.get("approved") is not True:
                log("dial REJECTED (number/approved check):",
                    number[-4:] if number else "(empty)",
                    "approved=", obj.get("approved"))
                self.link.send_ctrl({"event": "dial_rejected",
                                     "reason": "number_or_approval"})
                return
            # 多層防御: precheck後に残存ノードが現れていたら発信しない
            # (nodesは0.3秒間隔ポーラーの最新値)
            sink, source, seen, _card_id = self.nodes
            if has_sco_nodes(sink, source):
                log("dial REJECTED (residual SCO nodes):", seen)
                self.elog.emit("dial_rejected_residual_nodes",
                               {"nodes": seen})
                self.link.send_ctrl({"event": "dial_rejected",
                                     "reason": "residual_sco_nodes"})
                return
            self.dialed = True
            self.timing.mark("dial_received", self.now())
            self.watchdog.start(time.monotonic())
            r = subprocess.run(
                ["adb", "shell", "am", "start", "-a",
                 "android.intent.action.CALL", "-d", f"tel:{number}"],
                capture_output=True, text=True, timeout=30)
            log("dial rc", r.returncode, r.stdout.strip()[:200],
                r.stderr.strip()[:200])
            self.timing.mark("dial_sent", self.now())
            self.elog.emit("dial_sent", {"rc": r.returncode, "number_last4": number[-4:]})
            self._android_snapshot_async("dial")
            self.link.send_ctrl({"event": "dial_sent", "rc": r.returncode})
        elif cmd == "hangup":
            self.timing.mark("hangup_received", self.now())
            self.hangup()
        elif cmd == "stop":
            self.stop = True

    def on_link_closed(self):
        # VM切断・異常終了: セッションを終わらせ、finallyの切断保証へ
        log("VM link closed")
        self.stop = True

    def ensure_hangup(self):
        """発信済みで通話が残っていれば必ず切断する (放置通話防止)。"""
        if not self.dialed:
            return
        state = call_state()
        if state != 0:
            log("ensure_hangup: call_state=", state)
            self.hangup()

    def hangup(self):
        try:
            subprocess.run(["adb", "shell", "input", "keyevent", "6"],
                           capture_output=True, timeout=10)
            log("hangup sent")
        except Exception as e:
            log("hangup error", e)

    def try_profile_switch(self):
        """precheck(idle時)のみ: 選択プロファイルをaudio-gatewayへ寄せる。

        通話中は呼ばない (eSCO競合を踏むため、2026-12-20)。
        """
        card_id = self.nodes.card_id
        if card_id is None:
            log("profile switch: no bluez card")
            return
        for profile in ("audio-gateway", "headset-audio-gateway"):
            if wpctl_set_profile(card_id, profile):
                return

    # ---- audio processes ----
    def start_recorder(self, source):
        cmd = ["pw-record", "--raw", "--rate", "16000", "--channels", "1",
               "--format", "s16", "--latency", "40ms",
               "--target", source, "-"]
        log("start recorder:", " ".join(cmd))
        self.rec_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
        self.rec_source = source
        threading.Thread(target=self._rec_loop, args=(self.rec_proc,),
                         daemon=True).start()
        threading.Thread(target=self._err_loop, args=(self.rec_proc, "rec"),
                         daemon=True).start()

    def _err_loop(self, proc, tag):
        for line in proc.stderr:
            log(tag, "stderr:", line.decode("utf-8", "replace").rstrip()[:200])

    def _rec_loop(self, proc):
        # 100msバッチ送信: 小フレーム毎のSSH/TCPオーバーヘッドで
        # 双方向合計がpovo 128kbpsを超え配送が実時間に追いつかなかった
        # (2026-12-20ジッタ実測)。5フレーム連結で解消。
        need = FRAME_SAMPLES * 2
        buf = b""
        batch = []
        while not self.stop and self.rec_proc is proc:
            chunk = proc.stdout.read(need - len(buf))
            if not chunk:
                log("recorder EOF")
                return
            buf += chunk
            if len(buf) >= need:
                frame, buf = buf[:need], buf[need:]
                self.rec_arrival.note_frame(self.now())
                self.user_raw.write(frame)
                self.stats["user_frames"] += 1
                batch.append(self.enc.encode(frame))
                if len(batch) >= 5:
                    try:
                        self.link.send_batch(TYPE_AUDIO, batch)
                    except Exception as e:
                        log("send user audio error", e)
                        self._err("send_user_audio_error", e)
                        return
                    batch = []

    def start_player(self, sink):
        cmd = ["pw-play", "--raw", "--rate", "16000", "--channels", "1",
               "--format", "s16", "--latency", "100ms",
               "--target", sink, "-"]
        log("start player:", " ".join(cmd))
        self.play_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                          stderr=subprocess.PIPE)
        self.play_sink = sink
        threading.Thread(target=self._play_loop, args=(self.play_proc,),
                         daemon=True).start()
        threading.Thread(target=self._err_loop, args=(self.play_proc, "play"),
                         daemon=True).start()

    def _play_loop(self, proc):
        silence = b"\x00" * FRAME_SAMPLES * 2
        next_t = time.monotonic()
        prebuffered = False
        started = False
        wait_start = time.monotonic()
        while not self.stop and self.play_proc is proc:
            # 初回は500msプリバッファ (ジッタ実測で最良)。アンダーラン後の再開は100msで
            # (フル再バッファは長い無音を挿入し逆効果: 2026-12-20実測)
            resume = self.prebuffer_frames if not started else 5
            if not prebuffered and self.play_q.qsize() < resume:
                pcm = silence
            else:
                if not started:
                    self.play_prebuffer_wait_s = round(
                        time.monotonic() - wait_start, 3)
                prebuffered = True
                started = True
                try:
                    pcm = self.play_q.get(timeout=0.02)
                except queue.Empty:
                    pcm = silence
                    prebuffered = False
                    self.play_underruns += 1
                    wait_start = time.monotonic()
            try:
                proc.stdin.write(pcm)
                proc.stdin.flush()
            except Exception as e:
                log("player write error", e)
                return
            next_t += 0.020
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_t = time.monotonic()

    def _stop_audio(self, kind):
        proc = self.rec_proc if kind == "rec" else self.play_proc
        if kind == "rec":
            self.rec_proc = None
            self.rec_source = None
        else:
            self.play_proc = None
            self.play_sink = None
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass

    def _sync_audio(self, sink, source):
        """ノード出現/消滅/交替にrecorder/playerを追随させる。

        発信前は起動しない (残存ノード張り付き防止)。発信後に現れた
        ノードで起動し、消えたら停止、替わったら再起動する。
        """
        action = audio_action(self.dialed, source, self.rec_source)
        if action in ("stop", "restart"):
            log("stop recorder (node gone/changed):", self.rec_source,
                "->", source)
            self.elog.emit("recorder_stopped", {"source": self.rec_source})
            self._stop_audio("rec")
        if action in ("start", "restart"):
            self.start_recorder(source)
            self.timing.mark("recorder_started", self.now())
            self.elog.emit("recorder_started", {"source": source})
            self.link.send_ctrl({"event": "recorder_started",
                                 "source": source})
        action = audio_action(self.dialed, sink, self.play_sink)
        if action in ("stop", "restart"):
            log("stop player (node gone/changed):", self.play_sink,
                "->", sink)
            self.elog.emit("player_stopped", {"sink": self.play_sink})
            self._stop_audio("play")
        if action in ("start", "restart"):
            self.start_player(sink)
            self.timing.mark("player_started", self.now())
            self.elog.emit("player_started", {"sink": sink})
            self.link.send_ctrl({"event": "player_started", "sink": sink})

    def _sampler_loop(self):
        """5秒間隔でシステム状態を記録 (CPU/メモリ/温度/BT品質/回線)。"""
        self.elog.emit("service_states",
                       {"when": "session_start",
                        "states": self.sampler.service_snapshot(
                            "session_start")})
        while not self._poll_stop.is_set():
            try:
                snap = self.sampler.sample()
                self.elog.emit("system_stats", snap)
            except Exception as e:
                self._err("sampler_error", e)
            self._poll_stop.wait(5.0)

    def _volume_control_async(self, sink):
        """通話中音量制御を別スレッドで1回だけ実行する (反響対策)。

        順序: 実音量スナップショット → 現在値から目標6へ合わせる
        回数だけ音量キー (下げる/上げる) → スナップショット。
        job=10実測でキーは
        STREAM_BLUETOOTH_SCOを1回1段下げる。wpctl sink低下はAndroidへ
        同期せずAI音声を小さくするだけだったため外した。
        """
        def _go():
            result = {"sink": sink,
                      "target_index": SCO_VOLUME_TARGET_INDEX}
            try:
                result["before"] = android_audio_volumes()
                plan = volume_key_plan(result["before"])
                result["plan"] = plan
                result["presses"] = sum(n for _k, n in plan)
                result["keyevent_rcs"] = send_volume_keys(plan)
                time.sleep(0.5)  # AudioService反映待ち
                result["after_keyevent"] = android_audio_volumes()
            except Exception as e:
                result["error"] = f"{type(e).__name__}: {e}"
                self._err("volume_control_error", e)
            self.volume_control = result
            self.timing.mark("volume_control_done", self.now())
            log("volume_control:", result)
            self.elog.emit("volume_control", result)
            try:
                self.link.send_ctrl({"event": "volume_control",
                                     "result": result})
            except Exception:
                pass
        threading.Thread(target=_go, daemon=True).start()

    def _android_snapshot_async(self, when):
        if not self.capture_btmon:
            return  # 本番経路のみ (テスト/デバッグではadbを叩かない)
        def _go():
            try:
                snap = self.sampler.android_snapshot(when)
                self.elog.emit("android_snapshot", snap)
            except Exception as e:
                self._err("android_snapshot_error", e)
        threading.Thread(target=_go, daemon=True).start()

    # ---- parallel pollers (pw-dump/adbを直列で待たない) ----
    def _node_poller(self):
        while not self._poll_stop.is_set():
            self.nodes = bluez_nodes()
            # ノード未出現時は高速、開始後は低頻度でCPU負荷を下げる
            interval = 0.3 if (not self.dialed or self.rec_proc is None
                               or self.play_proc is None) else 2.0
            if interval >= 2.0:
                _cid, profile = card_profile()
                if profile != self._profile_last:
                    self.elog.emit("bt_profile_transition",
                                   {"from": self._profile_last,
                                    "to": profile})
                    self._profile_last = profile
            self._poll_stop.wait(interval)

    def _state_poller(self):
        while not self._poll_stop.is_set():
            self.state = call_state()
            self._poll_stop.wait(1.0)

    # ---- main ----
    def run(self):
        self.nodes = bluez_nodes()
        sink, source, seen, _ = self.nodes
        log("initial bluez nodes:", seen)
        self.link.send_ctrl({"event": "ready", "sink": sink, "source": source,
                             "call_state": call_state()})
        threading.Thread(target=self.link.recv_loop,
                         args=(self.on_audio, self.on_ctrl,
                               self.on_link_closed),
                         daemon=True).start()
        threading.Thread(target=self._node_poller, daemon=True).start()
        threading.Thread(target=self._state_poller, daemon=True).start()
        threading.Thread(target=self._sampler_loop, daemon=True).start()
        last_state = None
        last_seen = None
        last_stats = 0.0
        t0 = time.monotonic()
        try:
            while not self.stop and time.monotonic() - t0 < 420:
                sink, source, seen, _ = self.nodes
                if seen != last_seen:
                    log("bluez nodes:", seen)
                    if sink and source:
                        self.timing.mark("sco_nodes_first", self.now())
                    self.elog.emit("bluez_nodes", {"nodes": seen, "sink": sink, "source": source})
                    self.link.send_ctrl({"event": "nodes", "nodes": seen,
                                         "sink": sink, "source": source})
                    last_seen = seen
                self._sync_audio(sink, source)
                state = self.state
                if state != last_state and state is not None:
                    if state == 2:
                        self.timing.mark("offhook", self.now())
                        self._android_snapshot_async("offhook")
                    elif state == 0 and last_state == 2:
                        self.timing.mark("call_idle", self.now())
                    log("call_state:", state)
                    self.elog.emit("call_state", {"state": state})
                    self.link.send_ctrl({"event": "call_state",
                                         "state": state})
                    last_state = state
                # ノード存在だけでは満足しない: 発信後にrecorder/playerが
                # そのノードで起動していること (残存ノード対策)
                have_fresh = bool(sink and source
                                  and self.play_sink == sink
                                  and self.rec_source == source)
                if volume_control_should_run(
                        self.dialed, state, have_fresh,
                        self._volume_control_done):
                    self._volume_control_done = True
                    self.timing.mark("volume_control_start", self.now())
                    self._volume_control_async(sink)
                action = self.watchdog.update(time.monotonic(), have_fresh)
                if action == "timeout":
                    log("SCO nodes timeout: hanging up, reporting")
                    self.elog.emit("sco_watchdog_timeout_hangup", {"nodes": seen, "call_state": state, "stats": self.stats})
                    self.link.send_ctrl({"event": "sco_timeout",
                                         "nodes": seen,
                                         "call_state": state})
                    self.hangup()
                    break
                if time.monotonic() - last_stats >= 5.0:
                    last_stats = time.monotonic()
                    self.elog.emit("audio_stats", {
                        "stats": self.stats, "call_state": state,
                        "sink": sink, "source": source,
                        "rec_interval": self.rec_arrival.summary(),
                        "ai_arrival": self.ai_arrival.summary(),
                        "play_underruns": self.play_underruns,
                        "play_queue": self.play_q.qsize(),
                        "play_queue_max": self.play_queue_max})
                time.sleep(0.1)
        finally:
            self._poll_stop.set()
            try:
                self.elog.emit("service_states",
                               {"when": "session_end",
                                "states": self.sampler.service_snapshot(
                                    "session_end")})
            except Exception:
                pass
            self.ensure_hangup()
            # 一連の動作はホーム画面で終わる (本人恒常指示)。
            # 通話終了後・dry-run終了後・異常終了時も必ず戻す。
            go_home()
            self.elog.emit("go_home", {"when": "session_end"})
            log("bridge ending, stats:", self.stats)
            pi_metrics = self.pi_metrics()
            self.elog.emit("session_end", {"stats": self.stats,
                                           "dialed": self.dialed,
                                           "pi_metrics": pi_metrics})
            try:
                self.link.send_ctrl({"event": "bridge_end",
                                     "stats": self.stats,
                                     "pi_metrics": pi_metrics})
            except Exception:
                pass
            time.sleep(0.5)
            if self.btmon is not None:
                btmon_stats = self.btmon.stop()
                self.elog.emit("btmon_capture", btmon_stats)
            for p in (self.rec_proc, self.play_proc):
                if p:
                    p.terminate()
            for f in (self.user_raw, self.ai_raw):
                try:
                    f.close()
                except Exception:
                    pass
            try:
                self.link.sock.close()
            except Exception:
                pass


def load_token():
    token = os.environ.get("MUSEPHONE_TOKEN")
    if token:
        return token
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true",
                    help="常駐: Tailscale IPで待ち受けセッションを逐次処理 "
                         "(systemd user service用)")
    ap.add_argument("--listen", action="store_true",
                    help="Tailscale IPで待ち受け1接続のみ (デバッグ用)")
    ap.add_argument("--bind", default=None,
                    help="待ち受けアドレス (既定: tailscale ip -4)")
    ap.add_argument("--port", type=int, default=19001)
    ap.add_argument("--prebuffer-ms", type=int, default=500)
    ap.add_argument("--allow-no-auth", action="store_true",
                    help="旧SSH逆転送経路専用 (SSH認証済み前提)。"
                         "--serve/--listen では使用不可")
    a = ap.parse_args()
    # SSH切断等のSIGHUPで死なない (2026-12-20再テスト失敗の死因対策)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    prebuffer = max(0, a.prebuffer_ms // 20)
    if a.allow_no_auth and (a.serve or a.listen):
        ap.error("--allow-no-auth は --serve/--listen では使えない "
                 "(token必須・fail-closed)")
    if a.serve or a.listen:
        bind = a.bind
        if not bind:
            bind = subprocess.run(["tailscale", "ip", "-4"],
                                  capture_output=True, text=True,
                                  timeout=15).stdout.strip().splitlines()[0]
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((bind, a.port))  # Tailscale網内のみ。0.0.0.0には出さない
        srv.listen(1)
        log(f"listening on {bind}:{a.port} "
            f"({'serve' if a.serve else 'listen'}, no SSH)")
        while True:
            if not a.serve:
                srv.settimeout(180)
            conn, peer = srv.accept()
            log("direct connection from", peer)
            try:
                Bridge(link=Link(sock=conn), prebuffer_frames=prebuffer,
                       token=load_token(), capture_btmon=True).run()
            except Exception as e:
                log("session error:", repr(e))
            if not a.serve:
                break
        srv.close()
    else:
        Bridge(prebuffer_frames=prebuffer, token=load_token(),
               allow_no_auth=a.allow_no_auth, capture_btmon=True).run()


if __name__ == "__main__":
    main()
