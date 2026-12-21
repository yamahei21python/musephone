#!/usr/bin/env python3
"""Pi側音声ブリッジ: SCO source/sink <-> VM (Opus/TCP) + ADB発信制御。

接続方式:
- --serve (本番・必須): systemd user service常駐。Tailscale IPで待ち受け、
  セッションを逐次処理する。SSHセッションとは独立 (2026-12-20再テスト
  失敗の死因がSSH切断SIGHUPだったため)。tokenは
  ~/.config/musephone/token (0600) と ctrl auth で照合するまで
  他の ctrl/audio を処理しない (token必須・fail-closed、2026-12-20監査)。
フレームは audio_relay.pack_frame 形式。TYPE_AUDIO=1 (Opus 20ms),
TYPE_CTRL=10 (JSON)。発信は VM からの ctrl dial を受けたとき1回だけ。
発信後SCOノードが現れない場合は切断して sco_timeout をVMへ報告する
(ScoWatchdog。通話中のプロファイル切替はeSCO競合を踏むため行わない)。
発信前precheckでは毎回BT完全切断→Xperia発再接続でACLを張り直す
(BtResetter、2026-12-20 eSCO競合対策)。セッション中はbtmon HCIログと
カーネルログを残し、失敗時に競合の痕跡を確認できるようにする。

責務分割 (挙動不変リファクタ):
- bt.py: BlueZ/Xperia ADB操作・BtResetter/ScoWatchdog・btmon記録
- bt_control.py: BT接続/切断/状態確認/リセットの高レベル操作 + CLI
- android.py: call_state と通話中音量制御 (音量キー計画)
- volume_control.py: SCO音量の取得/設定の高レベル操作 + CLI
- precheck.py: 発信前precheck手順 (BT再接続・プロファイル寄せ・result)
- pi_bridge.py: セッション配線役 (Link/Bridge/録音再生ループ/main)
"""
import argparse
import hmac
import os
import queue
import secrets
import re
import signal
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from codec import OpusCodec
from dsp import FRAME_SAMPLES, FRAME_MS, FRAME_DURATION_S
from wire import FrameChannel, BATCH_FRAMES
from event_log import EventLog, sanitize
from metrics import JitterEstimator, TimingTracker
from observability import SystemSampler
import relay_diag
from dsp import frame_rms
import bt
import volume_control as _volume_control
import android as _android
import precheck as _precheck
from bt import (  # noqa: F401 (再エクスポート)
    BluezNodes, bluez_nodes, card_profile,
    bt_connected, connected_mac,
    bt_disconnect, set_discoverable_pairable, recover_controller,
    _node_center, parse_tap_target, xperia_tap_connect, go_home,
    ScoWatchdog, BtResetter, audio_action, has_sco_nodes,
    SCO_WATCHDOG_TIMEOUT_S,
    BTMON_KEYWORDS, filter_btmon_lines, prune_btmon_files, BtmonCapture,
    mask_node_name, mask_bluez,
)
from android import (  # noqa: F401 (再エクスポート)
    VOLUME_UP_KEYEVENT, VOLUME_DOWN_KEYEVENT, SCO_VOLUME_TARGET_INDEX,
    SCO_VOLUME_MAX_PRESSES, parse_stream_volumes, android_audio_volumes,
    send_volume_keys, send_volume_down, volume_key_plan,
    volume_control_should_run, call_state,
)

NUMBER_RE = re.compile(r"^0\d{9,10}$")  # 日本国内形式のみ
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.expanduser("~/.config/musephone/token")
# 録音プロセス予期しないEOF時の自己修復 (BT SCO瞬断など)
REC_RESTART_MAX = 3
REC_RESTART_BACKOFF_S = 0.3
PW_BASE_ARGS = ("--raw", "--rate", "16000", "--channels", "1", "--format", "s16")
FRAME_BYTES = FRAME_SAMPLES * 2
EXTERNAL_WATCHDOG_INITIAL_S = 120.0
EXTERNAL_WATCHDOG_AFTER_DONE_S = 45.0
PLAY_QUEUE_MAX_FRAMES = 150
PLAY_RESUME_FRAMES = 5
PREBUFFER_FRAMES_DEFAULT = 25
SESSION_MAX_S = 420
_LOG_PATH = os.path.join(HERE, "pi-bridge.log")
try:  # ログローテーション相当: 1MB超えたら1世代だけ退避
    if os.path.getsize(_LOG_PATH) > 1_000_000:
        os.replace(_LOG_PATH, _LOG_PATH + ".1")
except OSError:
    pass
LOG = open(_LOG_PATH, "a", buffering=1)


ELOG = None  # セッションごとに Bridge が設定する構造化ログ


def log(*a):
    raw = (time.strftime("%H:%M:%S") + " "
           + " ".join(str(x) for x in a))
    msg = sanitize(mask_bluez(raw))
    print(msg, flush=True)
    LOG.write(msg + "\n")
    if ELOG is not None:
        ELOG.emit("log", {"msg": msg[9:]})


bt.set_log(log)  # bt.py から呼び出し時に pi_bridge.log を使う


class Link:
    """Pi⇔VM リンク。送受信は wire.FrameChannel に委譲する。"""

    def __init__(self, sock):
        self.sock = sock
        self.sock.settimeout(None)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.channel = FrameChannel(self.sock)

    def send_ctrl(self, obj):
        self.channel.send_ctrl(obj)

    def send_batch(self, ftype, payloads):
        self.channel.send_batch(ftype, payloads)

    def queue_audio_batch(self, payloads):
        return self.channel.queue_audio_batch(payloads)

    def relay_stats(self):
        return self.channel.stats()

    def recv_loop(self, on_audio, on_ctrl, on_close=None):
        self.channel.recv_loop(on_audio, on_ctrl, on_close)


def run_precheck(bridge):
    """発信前precheck の入口。go_home 後に precheck.run_precheck を実行。

    deps として pi_bridge の globals() を渡す
    (テストの mock.patch.object(pi_bridge, "call_state", ...) を有効に保つ)。
    """
    # 一連の動作はホーム画面から開始する (本人恒常指示)
    go_home()
    bridge.elog.emit("go_home", {"when": "precheck_start"})
    _precheck.run_precheck(bridge, globals())


class Bridge:
    def __init__(self, link, prebuffer_frames=PREBUFFER_FRAMES_DEFAULT, token=None,
                 raw_dir=None, capture_btmon=False):
        self._rec_restart_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._recv_thread = None
        self._rec_thread = None
        self._play_thread = None
        self.link = link
        self.prebuffer_frames = prebuffer_frames
        self.token = token or os.environ.get("MUSEPHONE_TOKEN") or None
        # fail-closed: token欠落/空でも無認証にはしない (2026-12-20監査)。
        self.authed = False
        self.watchdog = ScoWatchdog()
        self.nodes = BluezNodes(None, None, [], None)
        self.state = None
        self._poll_stop = threading.Event()
        self.opus_bitrate = relay_diag.opus_bitrate(external=False)
        self.enc = OpusCodec(bitrate=self.opus_bitrate)  # user -> VM
        self.dec = OpusCodec(bitrate=self.opus_bitrate)  # VM -> user
        # 中継停滞計装 (2026-12-21)
        self.tcp_tracker = relay_diag.TcpStatsTracker()
        self.path_tracker = relay_diag.PathTracker()
        self.stall_detector = relay_diag.StallDetector()
        self.user_levels = relay_diag.LevelStats(
            silence_rms=60.0, speech_rms=300.0)
        self.ai_levels = relay_diag.LevelStats(
            silence_rms=60.0, speech_rms=300.0)
        self.stale_recv_dropped = 0
        self.route_info = None
        self.play_q = queue.Queue()
        self.dialed = False
        self.external = False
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
        self._call_end_reported = False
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
            "telephony": self.sampler.telephony,
            "call_end_snapshots": self.sampler.call_end_snapshots,
            "relay": self.relay_summary(),
        }

    def relay_summary(self):
        stats = {}
        try:
            stats = self.link.relay_stats()
        except Exception:
            pass
        stats.update({
            "opus_bitrate": self.opus_bitrate,
            "tcp": self.tcp_tracker.summary(),
            "path": self.path_tracker.summary(),
            "route": self.route_info,
            "stalls": self.stall_detector.summary(),
            "stale_recv_dropped": self.stale_recv_dropped,
            "levels": {"user": self.user_levels.summary(),
                       "ai": self.ai_levels.summary()},
        })
        return stats

    def relay_snapshot(self):
        """停滞切り分け用スナップショット (TCP/キュー/経路)。"""
        snap = {"t_s": round(self.now(), 3)}
        try:
            snap["channel"] = self.link.relay_stats()
        except Exception as e:
            snap["channel_error"] = type(e).__name__
        tcp = relay_diag.tcp_snapshot(getattr(self.link, "sock", None))
        if tcp:
            self.tcp_tracker.note(tcp)
            snap["tcp"] = tcp
        return snap

    # ---- VM -> Pi ----
    def on_audio(self, payload):
        if not self.authed:
            return
        # 停滞後に一括流入した古いAI音声は再生しない (最新のみ)。
        excess = self.link.channel.recv_age.last_excess_ms
        if excess is not None and excess > relay_diag.recv_stale_ms():
            self.stale_recv_dropped += 1
            if self.stale_recv_dropped == 1 or \
                    self.stale_recv_dropped % 50 == 0:
                self.elog.emit("stale_ai_frame_dropped", {
                    "excess_ms": excess,
                    "dropped_total": self.stale_recv_dropped})
            return
        pcm = self.dec.decode(payload)
        self.ai_levels.add(frame_rms(pcm))
        self.ai_arrival.note_frame(self.now())
        self.stats["ai_frames"] += 1
        self.ai_raw.write(pcm)
        if self.play_q.qsize() > PLAY_QUEUE_MAX_FRAMES:  # 3秒超は古い方を捨てる
            try:
                self.play_q.get_nowait()
                self.stats["play_dropped"] += 1
            except queue.Empty:
                pass
        self.play_q.put(pcm)
        self.play_queue_max = max(self.play_queue_max, self.play_q.qsize())

    def _reject_residual_nodes(self, record=False):
        """多層防御: precheck後に残存ノードが現れていたら発信しない。

        nodesは0.3秒間隔ポーラーの最新値。拒否した場合 True を返す。
        record=True のときだけ log と dial_rejected_residual_nodes を残す。
        """
        sink, source, seen, _card_id = self.nodes
        if not has_sco_nodes(sink, source):
            return False
        if record:
            log("dial REJECTED (residual SCO nodes):", seen)
            self.elog.emit("dial_rejected_residual_nodes",
                           {"nodes": mask_bluez(seen)})
        self.link.send_ctrl({"event": "dial_rejected",
                             "reason": "residual_sco_nodes"})
        return True

    def _begin_dial(self, external=False):
        """発信開始の共通手順。external時のみ初期待ち120秒に設定。"""
        self.dialed = True
        self.external = external
        if external:
            # ADB UI操作 (LINE起動・友だち検索・プロフィール・開始) の最大所要を
            # 吸収するため120秒。external_dial_done 受信後に45秒へ短縮して再計測。
            self.watchdog.timeout_after = EXTERNAL_WATCHDOG_INITIAL_S
        self.timing.mark("dial_received", self.now())
        self.watchdog.start(time.monotonic())

    def on_ctrl(self, obj):
        cmd = obj.get("cmd")
        if cmd == "auth":
            # bytes比較: 非ASCII token の str compare_digest は TypeError
            supplied = str(obj.get("token", "")).encode("utf-8", "replace")
            expected = str(self.token or "").encode("utf-8")
            ok = bool(self.token) and hmac.compare_digest(supplied, expected)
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
            snap = self.relay_snapshot()
            self.link.send_ctrl({"event": "pong",
                                 "vm_send_wall": obj.get("vm_send_wall"),
                                 "pi_recv_wall": pi_recv,
                                 "pi_send_wall": time.time(),
                                 "pi_relay": {
                                     "queue": (snap.get("channel") or {})
                                     .get("queue"),
                                     "tcp": snap.get("tcp"),
                                     "stalls": len(
                                         self.stall_detector.stalls)}})
            return
        log("ctrl from VM:", obj)
        if cmd in ("dial", "arm_external") and obj.get("opus_bitrate"):
            try:
                self.opus_bitrate = self.enc.set_bitrate(
                    int(obj["opus_bitrate"]))
                self.dec.set_bitrate(self.opus_bitrate)
                self.elog.emit("opus_bitrate", {
                    "bitrate": self.opus_bitrate, "cmd": cmd})
            except Exception as e:
                self._err("opus_bitrate_error", e)
        if cmd == "precheck":
            run_precheck(self)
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
            if self._reject_residual_nodes(record=True):
                return
            try:
                r = subprocess.run(
                    ["adb", "shell", "am", "start", "-a",
                     "android.intent.action.CALL", "-d", f"tel:{number}"],
                    capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired as e:
                log("dial timeout", e)
                self._err("dial_timeout", e)
                self.elog.emit("dial_failed", {"reason": "timeout"})
                self.link.send_ctrl({"event": "dial_rejected",
                                     "reason": "adb_timeout"})
                return
            except OSError as e:
                log("dial error", e)
                self._err("dial_error", e)
                self.elog.emit("dial_failed", {"reason": "oserror"})
                self.link.send_ctrl({"event": "dial_rejected",
                                     "reason": "adb_error"})
                return
            self._begin_dial()
            log("dial rc", r.returncode, r.stdout.strip()[:200],
                r.stderr.strip()[:200])
            self.timing.mark("dial_sent", self.now())
            self.elog.emit("dial_sent", {"rc": r.returncode, "number_last4": number[-4:]})
            _android.android_snapshot_async(self, "dial")
            self.link.send_ctrl({"event": "dial_sent", "rc": r.returncode})
        elif cmd == "arm_external" and not self.dialed:
            # LINE等、電話回線以外の通話を外部から開始するモード。
            # 発信自体はVM側がADB UI操作で行い、bridgeはSCOノード出現に
            # recorder/playerを追随させるだけ。承認必須・残存ノード時は拒否。
            if obj.get("approved") is not True:
                self.link.send_ctrl({"event": "dial_rejected",
                                     "reason": "approval"})
                return
            if self._reject_residual_nodes():
                return
            self._begin_dial(external=True)
            self.timing.mark("dial_sent", self.now())
            self.elog.emit("arm_external", {})
            self.link.send_ctrl({"event": "dial_sent", "rc": 0,
                                 "external": True})
        elif cmd == "external_dial_done":
            # VM側の外部発信UI操作が完了した通知。SCOノード待ち45秒を
            # dial完了後から計測し直す (external で未dialedなら無視)。
            if self.external and self.dialed:
                self.watchdog.timeout_after = EXTERNAL_WATCHDOG_AFTER_DONE_S
                self.watchdog.start(time.monotonic())
                self.timing.mark("external_dial_done", self.now())
                self.elog.emit("external_dial_done", {})
                log("external dial done: watchdog 45s")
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
        """発信済みで通話が残っていれば必ず切断する (放置通話防止)。

        external (LINE VoIP等) は mCallState=0 のままなので call_state() に
        頼らず、dialed なら必ず hangup する。
        """
        if self.external:
            if self.dialed:
                self.hangup()
            return
        _android.ensure_hangup(self.dialed, call_state, self.hangup, log=log)

    def hangup(self):
        if self.external:
            _android.hangup_line(log=log)
        else:
            _android.hangup(log=log)

    def try_profile_switch(self):
        """実体は bt.try_profile_switch (precheck用)。"""
        bt.try_profile_switch(self.nodes)

    # ---- audio processes ----
    def start_recorder(self, source):
        cmd = ["pw-record", *PW_BASE_ARGS, "--latency", "40ms",
               "--target", source, "-"]
        log("start recorder:", " ".join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        self.rec_proc = proc
        self.rec_source = source
        t = threading.Thread(target=self._rec_loop, args=(proc,),
                             daemon=True)
        self._rec_thread = t
        t.start()
        threading.Thread(target=self._err_loop, args=(proc, "rec"),
                         daemon=True).start()

    def _err_loop(self, proc, tag):
        try:
            for line in proc.stderr:
                log(tag, "stderr:",
                    line.decode("utf-8", "replace").rstrip()[:200])
        except Exception:
            pass

    def _rec_loop(self, proc):
        # 100msバッチ送信: 小フレーム毎のSSH/TCPオーバーヘッドで
        # 双方向合計がpovo 128kbpsを超え配送が実時間に追いつかなかった
        # (2026-12-20ジッタ実測)。5フレーム連結で解消。
        need = FRAME_BYTES
        buf = b""
        batch = []
        while not self.stop and self.rec_proc is proc:
            chunk = proc.stdout.read(need - len(buf))
            if not chunk:
                log("recorder EOF")
                if self.stop or self.rec_proc is not proc:
                    return
                self._on_recorder_eof(proc)
                return
            buf += chunk
            if len(buf) >= need:
                frame, buf = buf[:need], buf[need:]
                self.rec_arrival.note_frame(self.now())
                self.user_levels.add(frame_rms(frame))
                self.user_raw.write(frame)
                self.stats["user_frames"] += 1
                batch.append(self.enc.encode(frame))
                if len(batch) >= BATCH_FRAMES:
                    # 非同期有界キュー: TCP停滞時も録音を止めず、
                    # 古い音声は破棄して最新のみ送る (2026-12-21)。
                    try:
                        dropped = self.link.queue_audio_batch(batch)
                    except Exception as e:
                        log("send user audio error", e)
                        self._err("send_user_audio_error", e)
                        self._on_recorder_send_failure(proc, e)
                        return
                    if dropped:
                        self.elog.emit("audio_queue_dropped", {
                            "dropped_batches": dropped,
                            "queue": self.link.channel.stats()["queue"]})
                    batch = []

    def _on_recorder_send_failure(self, proc, err):
        """send_batch失敗時: recorder状態をクリアし停止・VMへ通知する。"""
        with self._rec_restart_lock:
            if self.rec_proc is not proc:
                return
            source = self.rec_source
            self.rec_proc = None
            self.rec_source = None
        self._terminate_proc(proc)
        if source is None:
            return
        try:
            self.elog.emit("recorder_failed",
                           {"source": mask_bluez(source),
                            "reason": "send_failed"})
        except Exception as e:
            log("emit recorder_failed error", e)
            self._err("emit_recorder_failed_error", e)
        try:
            self.link.send_ctrl({"event": "recorder_failed",
                                 "source": mask_bluez(source),
                                 "reason": "send_failed"})
        except Exception as e:
            log("send recorder_failed error", e)
            self._err("send_recorder_failed_error", e)

    def _on_recorder_eof(self, proc):
        """録音プロセスの予期しないEOFを通知し再起動を試みる。

        BT SCO瞬断でpw-recordが死んだ場合の復旧。終了中/置換済み/
        source消滅時は何もしない (_sync_audioの停止経路と競合しない)。
        """
        with self._rec_restart_lock:
            # 同時EOFによる二重再起動防止 (ロック内で再確認)
            if self.stop or self.rec_proc is not proc:
                return
            source = self.rec_source
            if source is None:
                return
            try:
                self.elog.emit("recorder_eof",
                               {"source": mask_bluez(source)})
            except Exception as e:
                log("emit recorder_eof error", e)
                self._err("emit_recorder_eof_error", e)
            try:
                self.link.send_ctrl({"event": "recorder_eof",
                                     "source": mask_bluez(source)})
            except Exception as e:
                log("send recorder_eof error", e)
                self._err("send_recorder_eof_error", e)
            self.rec_proc = None
            for attempt in range(REC_RESTART_MAX):
                if self.stop or self.rec_source != source:
                    return
                try:
                    self.start_recorder(source)
                except Exception as e:
                    log("recorder restart failed", attempt + 1, e)
                    self._err("recorder_restart_error", e)
                    if attempt + 1 < REC_RESTART_MAX:
                        time.sleep(REC_RESTART_BACKOFF_S)
                    continue
                self.elog.emit("recorder_restarted",
                               {"source": mask_bluez(source)})
                log("recorder restarted", source)
                return
            # 再起動失敗確定: source を手放し、停止/失敗を通知
            if self.rec_source == source:
                self.rec_source = None
            try:
                self.elog.emit("recorder_failed",
                               {"source": mask_bluez(source),
                                "reason": "restart_failed"})
            except Exception as e:
                log("emit recorder_failed error", e)
                self._err("emit_recorder_failed_error", e)
            try:
                self.link.send_ctrl({"event": "recorder_failed",
                                     "source": mask_bluez(source),
                                     "reason": "restart_failed"})
            except Exception as e:
                log("send recorder_failed error", e)
                self._err("send_recorder_failed_error", e)

    def start_player(self, sink):
        cmd = ["pw-play", *PW_BASE_ARGS, "--latency", "100ms",
               "--target", sink, "-"]
        log("start player:", " ".join(cmd))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        with self._play_lock:
            self.play_proc = proc
            self.play_sink = sink
        t = threading.Thread(target=self._play_loop, args=(proc,),
                             daemon=True)
        self._play_thread = t
        t.start()
        threading.Thread(target=self._err_loop, args=(proc, "play"),
                         daemon=True).start()

    def _play_loop(self, proc):
        silence = b"\x00" * FRAME_BYTES
        next_t = time.monotonic()
        prebuffered = False
        started = False
        wait_start = time.monotonic()
        while not self.stop and self.play_proc is proc:
            # 初回は500msプリバッファ (ジッタ実測で最良)。アンダーラン後の再開は100msで
            # (フル再バッファは長い無音を挿入し逆効果: 2026-12-20実測)
            resume = self.prebuffer_frames if not started else PLAY_RESUME_FRAMES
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
                self._on_player_error(proc, e)
                return
            next_t += FRAME_DURATION_S
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_t = time.monotonic()

    def _terminate_proc(self, proc, timeout=2.0):
        """音声プロセスを terminate→wait(timeout)→kill で止めパイプを閉じる。"""
        if proc is None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=timeout)
            except Exception:
                pass
        for name in ("stdin", "stderr"):
            stream = getattr(proc, name, None)
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:
                pass

    def _on_player_error(self, proc, err):
        """再生プロセス書き込み失敗を通知し、次回syncで再起動できるようクリア。

        recorder の _on_recorder_eof と同様に sink/proc を手放し
        player_eof を elog と ctrl で通知する。失敗procは必ず止める。
        """
        log("player write error", err)
        self._err("player_write_error", err)
        with self._play_lock:
            if self.stop or self.play_proc is not proc:
                stale = True
                sink = None
            else:
                stale = False
                sink = self.play_sink
                self.play_proc = None
                self.play_sink = None
        self._terminate_proc(proc)
        if stale or sink is None:
            return
        try:
            self.elog.emit("player_eof", {"sink": mask_bluez(sink)})
        except Exception as e:
            log("emit player_eof error", e)
            self._err("emit_player_eof_error", e)
        try:
            self.link.send_ctrl({"event": "player_eof",
                                 "sink": mask_bluez(sink)})
        except Exception as e:
            log("send player_eof error", e)
            self._err("send_player_eof_error", e)

    def _stop_audio(self, kind):
        if kind == "rec":
            # _on_recorder_eof の再起動ループと排他 (start直前の再確認を保証)
            with self._rec_restart_lock:
                proc = self.rec_proc
                self.rec_proc = None
                self.rec_source = None
        else:
            with self._play_lock:
                proc = self.play_proc
                self.play_proc = None
                self.play_sink = None
        self._terminate_proc(proc)

    def _sync_one(self, kind, node, running, start_fn):
        """recorder/player の1系統をノード状態へ追随させる。"""
        label = "recorder" if kind == "rec" else "player"
        key = "source" if kind == "rec" else "sink"
        action = audio_action(self.dialed, node, running)
        if action in ("stop", "restart"):
            log(f"stop {label} (node gone/changed):", running, "->", node)
            self.elog.emit(f"{label}_stopped",
                           {key: mask_bluez(running)})
            self._stop_audio(kind)
        if action in ("start", "restart"):
            start_fn(node)
            self.timing.mark(f"{label}_started", self.now())
            self.elog.emit(f"{label}_started", {key: mask_bluez(node)})
            self.link.send_ctrl({"event": f"{label}_started",
                                 key: mask_bluez(node)})

    def _have_fresh_nodes(self, sink, source):
        """発信後にrecorder/playerがそのノードで稼働中か (プロセス生存も確認)。"""
        return bool(sink and source
                    and self.rec_proc is not None
                    and self.play_proc is not None
                    and self.play_sink == sink
                    and self.rec_source == source)

    def _sync_audio(self, sink, source):
        """ノード出現/消滅/交替にrecorder/playerを追随させる。

        発信前は起動しない (残存ノード張り付き防止)。発信後に現れた
        ノードで起動し、消えたら停止、替わったら再起動する。
        """
        self._sync_one("rec", source, self.rec_source, self.start_recorder)
        self._sync_one("play", sink, self.play_sink, self.start_player)

    def _sampler_loop(self):
        """5秒間隔でシステム状態を記録 (CPU/メモリ/温度/BT品質/回線)。"""
        self.elog.emit("service_states",
                       {"when": "session_start",
                        "states": self.sampler.service_snapshot(
                            "session_start")})
        tick = 0
        while not self._poll_stop.is_set():
            try:
                snap = self.sampler.sample()
                self.elog.emit("system_stats", snap)
            except Exception as e:
                self._err("sampler_error", e)
            tick += 1
            # 中継停滞計装: 5秒毎にTCP/キュー/スループットを記録。
            # 停滞検出時は即時イベント+経路スナップショット。
            try:
                snap = self.relay_snapshot()
                self.elog.emit("relay_diag_pi", snap)
                ch = self.link.channel
                stall = self.stall_detector.check(
                    self.now(),
                    (ch.last_recv_t - self.t0)
                    if ch.last_recv_t else None,
                    send_blocked_s=ch.send_blocked_s(),
                    queue_depth=ch.queue_depth(),
                    dropped=(ch.queue_dropped_oldest
                             + ch.queue_dropped_stale)) \
                    if self.dialed else None
                if stall:
                    stall["snapshot"] = snap
                    stall["path"] = relay_diag.tailscale_status()
                    stall["route"] = relay_diag.route_snapshot()
                    self.elog.emit("relay_stall_pi", stall)
                    log("relay stall detected:", stall["reasons"])
            except Exception as e:
                self._err("relay_diag_error", e)
            if tick % 3 == 0:  # 15秒毎に経路(DERP/直結)と電波状態を記録
                try:
                    status = relay_diag.tailscale_status()
                    tr = self.path_tracker.note(self.now(), status)
                    if status:
                        self.elog.emit("path_state", status)
                    if tr:
                        self.elog.emit("path_transition", tr)
                        log("path transition:", tr)
                    self.route_info = relay_diag.route_snapshot()
                except Exception as e:
                    self._err("path_diag_error", e)
                try:
                    tsnap = self.sampler.telephony_snapshot()
                    if tsnap:
                        self.elog.emit("telephony", tsnap)
                except Exception as e:
                    self._err("telephony_error", e)
            self._poll_stop.wait(5.0)

    def _call_end_snapshot_async(self, when):
        """通話終了理由の手がかりを別スレッドで1回だけ記録する。"""
        if not self.capture_btmon:
            return  # 本番経路のみ (テスト/デバッグではadbを叩かない)
        if self._call_end_reported:
            return
        self._call_end_reported = True

        def _go():
            try:
                snap = self.sampler.call_end_snapshot(when)
                self.elog.emit("call_end_snapshot", snap)
            except Exception as e:
                self._err("call_end_snapshot_error", e)
        threading.Thread(target=_go, daemon=True).start()

    def _volume_control_async(self, sink):
        """通話中音量制御を別スレッドで1回だけ実行する (反響対策)。

        順序: 実音量スナップショット → 現在値から目標6へ合わせる
        回数だけ音量キー (下げる/上げる) → スナップショット。
        job=10実測でキーは
        STREAM_BLUETOOTH_SCOを1回1段下げる。wpctl sink低下はAndroidへ
        同期せずAI音声を小さくするだけだったため外した。
        """
        def _go():
            result = {"sink": mask_bluez(sink),
                      "target_index": SCO_VOLUME_TARGET_INDEX}
            try:
                # 高レベル操作は volume_control モジュールに集約
                # (取得→計画→キー送信→反映待ち→再取得)。
                # 依存関数はモジュール属性経由で解決し、テストの
                # patch が効くようにする。
                ctl = _volume_control.ScoVolumeControl(
                    get_volumes=android_audio_volumes,
                    send_keys=send_volume_keys)
                result.update(ctl.set_target(
                    target=SCO_VOLUME_TARGET_INDEX))
                result["sink"] = mask_bluez(sink)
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
        try:
            self.route_info = relay_diag.route_snapshot()
            status = relay_diag.tailscale_status()
            self.path_tracker.note(self.now(), status)
            self.elog.emit("path_state_initial", {
                "path": status, "route": self.route_info,
                "opus_bitrate": self.opus_bitrate})
        except Exception as e:
            self._err("path_diag_error", e)
        self.link.send_ctrl({"event": "ready",
                             "sink": mask_bluez(sink),
                             "source": mask_bluez(source),
                             "call_state": call_state()})
        self._recv_thread = threading.Thread(
            target=self.link.recv_loop,
            args=(self.on_audio, self.on_ctrl, self.on_link_closed),
            daemon=True)
        self._recv_thread.start()
        threading.Thread(target=self._node_poller, daemon=True).start()
        threading.Thread(target=self._state_poller, daemon=True).start()
        threading.Thread(target=self._sampler_loop, daemon=True).start()
        last_state = None
        last_seen = None
        last_stats = 0.0
        t0 = time.monotonic()
        try:
            while not self.stop and time.monotonic() - t0 < SESSION_MAX_S:
                sink, source, seen, _ = self.nodes
                if seen != last_seen:
                    log("bluez nodes:", seen)
                    if sink and source:
                        self.timing.mark("sco_nodes_first", self.now())
                    seen_out = mask_bluez(seen)
                    sink_out = mask_bluez(sink)
                    source_out = mask_bluez(source)
                    self.elog.emit("bluez_nodes",
                                   {"nodes": seen_out, "sink": sink_out,
                                    "source": source_out})
                    self.link.send_ctrl({"event": "nodes",
                                         "nodes": seen_out,
                                         "sink": sink_out,
                                         "source": source_out})
                    last_seen = seen
                self._sync_audio(sink, source)
                state = self.state
                if state != last_state and state is not None:
                    if state == _android.CALL_STATE_OFFHOOK:
                        self.timing.mark("offhook", self.now())
                        _android.android_snapshot_async(self, "offhook")
                    elif (state == _android.CALL_STATE_IDLE
                          and last_state == _android.CALL_STATE_OFFHOOK):
                        self.timing.mark("call_idle", self.now())
                        self._call_end_snapshot_async("call_idle")
                    log("call_state:", state)
                    self.elog.emit("call_state", {"state": state})
                    self.link.send_ctrl({"event": "call_state",
                                         "state": state})
                    last_state = state
                # ノード存在だけでは満足しない: 発信後にrecorder/playerが
                # そのノードで起動していること (残存ノード対策)
                have_fresh = self._have_fresh_nodes(sink, source)
                if volume_control_should_run(
                        self.dialed,
                        _android.CALL_STATE_OFFHOOK if self.external else state,
                        have_fresh, self._volume_control_done):
                    self._volume_control_done = True
                    self.timing.mark("volume_control_start", self.now())
                    self._volume_control_async(sink)
                action = self.watchdog.update(time.monotonic(), have_fresh)
                if action == "timeout":
                    log("SCO nodes timeout: hanging up, reporting")
                    seen_out = mask_bluez(seen)
                    self.elog.emit("sco_watchdog_timeout_hangup",
                                   {"nodes": seen_out,
                                    "call_state": state, "stats": self.stats})
                    self.link.send_ctrl({"event": "sco_timeout",
                                         "nodes": seen_out,
                                         "call_state": state})
                    self.hangup()
                    break
                if time.monotonic() - last_stats >= 5.0:
                    last_stats = time.monotonic()
                    self.elog.emit("audio_stats", {
                        "stats": self.stats, "call_state": state,
                        "sink": mask_bluez(sink),
                        "source": mask_bluez(source),
                        "rec_interval": self.rec_arrival.summary(),
                        "ai_arrival": self.ai_arrival.summary(),
                        "play_underruns": self.play_underruns,
                        "play_queue": self.play_q.qsize(),
                        "play_queue_max": self.play_queue_max})
                time.sleep(0.1)
        finally:
            self._cleanup()

    def _join_threads(self, timeout=1.0):
        """recv/play/rec スレッドを短timeoutでjoinする。"""
        cur = threading.current_thread()
        for t in (self._recv_thread, self._play_thread, self._rec_thread):
            if t is None or t is cur:
                continue
            try:
                t.join(timeout=timeout)
            except Exception:
                pass

    def _cleanup(self):
        global ELOG
        self.stop = True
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
        self._call_end_snapshot_async("session_end")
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
        # btmon停止失敗でも後続のプロセス/ファイル/ソケットの
        # クリーンアップは必ず走らせる。
        try:
            if self.btmon is not None:
                btmon_stats = self.btmon.stop()
                self.elog.emit("btmon_capture", btmon_stats)
        except Exception as e:
            self._err("btmon_stop_error", e)
        self._stop_audio("rec")
        self._stop_audio("play")
        self._join_threads()
        for c in (self.enc, self.dec):
            try:
                c.close()
            except Exception:
                pass
        try:
            self.link.channel.stop_sender()
        except Exception:
            pass
        try:
            self.link.sock.close()
        except Exception:
            pass
        for f in (self.user_raw, self.ai_raw):
            try:
                f.close()
            except Exception:
                pass
        if ELOG is self.elog:
            ELOG = None
        try:
            self.elog.close()
        except Exception:
            pass


def load_token():
    token = os.environ.get("MUSEPHONE_TOKEN")
    if token:
        return token
    try:
        with open(TOKEN_FILE) as f:
            st = os.fstat(f.fileno())
            if st.st_mode & 0o077:
                log("token file permissions too open (require 0600):",
                    TOKEN_FILE)
                return None
            return f.read().strip() or None
    except (OSError, TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true",
                    help="常駐: Tailscale IPで待ち受けセッションを逐次処理 "
                         "(必須・systemd user service用)")
    ap.add_argument("--bind", default=None,
                    help="待ち受けアドレス (既定: tailscale ip -4)")
    ap.add_argument("--port", type=int, default=19001)
    ap.add_argument("--prebuffer-ms", type=int, default=PREBUFFER_FRAMES_DEFAULT * FRAME_MS)
    a = ap.parse_args()
    if not a.serve:
        ap.error("--serve が必要")
    # SSH切断等のSIGHUPで死なない (2026-12-20再テスト失敗の死因対策)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    prebuffer = max(0, a.prebuffer_ms // FRAME_MS)
    bind = a.bind
    if not bind:
        bind = subprocess.run(["tailscale", "ip", "-4"],
                              capture_output=True, text=True,
                              timeout=15).stdout.strip().splitlines()[0]
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind, a.port))  # Tailscale網内のみ。0.0.0.0には出さない
    srv.listen(1)
    log(f"listening on {bind}:{a.port} (serve, no SSH)")
    while True:
        conn, peer = srv.accept()
        log("direct connection from", peer)
        try:
            Bridge(link=Link(sock=conn), prebuffer_frames=prebuffer,
                   token=load_token(), capture_btmon=True).run()
        except Exception as e:
            log("session error:", repr(e))
    srv.close()


if __name__ == "__main__":
    main()
