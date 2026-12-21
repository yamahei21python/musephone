#!/usr/bin/env python3
"""テスト発信オーケストレータ (VM側)。

Pi の pi_bridge.py と単一TCP接続し (Tailscale直結・SSH層なし)、
Gemini Live セッションと音声を双方向中継する。
発信は --dial --approved 両方指定時のみ1回 (call.pyと対称の承認ガード、
2026-12-20監査)。無指定は接続確認のみで発信しない。

責務分割の現状: 出力系 (summary/録音/エコー相関) は report.py、
接続前段 (ssh token取得+direct接続) は session_connect.py へ分離済み。
未分割 (実通話確認が必要なため保留): 音声入力ゲート・EchoMute・
Live再接続・ナレーション判定・無音監視。
"""
import argparse
import os
import re
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gemini_live import (RealLiveClient,
                         connect_with_retry, mask_handle,
                         parse_server_message, resample_24k_to_16k)
from codec import OpusCodec
from dsp import FRAME_DURATION_S, FRAME_SAMPLES
from wire import BATCH_FRAMES, FrameChannel
from event_log import EventLog, sanitize
from audio_input import InputProcessor, dither_frame
from dsp import frame_rms
from conversation_control import (ConversationStageTracker,
                                  FALLBACK_INSTRUCTION,
                                  GreetingFallbackMonitor, NarrationFilter)
from metrics import (JitterEstimator, SecondSeries, StateTransitions,
                     TimingTracker, TurnTracker, clock_offset)
from session_connect import connect_to_pi
from link_direct import PI_HOST
from net_diag import ByteRateTracker, PingTracker, run_ss_ti
from call_monitors import EchoMute, SilenceMonitor, ScoSilenceMonitor
import relay_diag
import report

HERE = os.path.dirname(os.path.abspath(__file__))
NUMBER = "09012345678"
# bluezノード名に含まれるMACをログ/ctrl出力前にマスクする (末尾2オクテットのみ残す)
_BLUEZ_NODE_MAC_RE = re.compile(
    r"(bluez_(?:input|output|card)\.)((?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2})")


def mask_bluez_node_names(obj):
    if isinstance(obj, str):
        def _repl(m):
            parts = m.group(2).replace("_", ":").split(":")
            masked = ":".join(["XX"] * (len(parts) - 2) + parts[-2:])
            return m.group(1) + masked.replace(":", "_")
        return _BLUEZ_NODE_MAC_RE.sub(_repl, obj)
    if isinstance(obj, tuple):
        return tuple(mask_bluez_node_names(v) for v in obj)
    if isinstance(obj, list):
        return [mask_bluez_node_names(v) for v in obj]
    if isinstance(obj, dict):
        return {k: mask_bluez_node_names(v) for k, v in obj.items()}
    return obj
MAX_SECONDS = 300
# 通話中Live再接続の上限。setup実測約1.3秒のため、2回試しても
# 相手を待たせるのは通常数秒。全体で15秒を超えたら諦めて切断する
# (povo通話料30秒単位・無音通話を長引かせない)。
LIVE_RECONNECT_MAX = 2
LIVE_RECONNECT_BUDGET_S = 15.0
LIVE_RECONNECT_CONNECT_TIMEOUT_S = 10.0
_EXPECT_UNSET = object()
# 再接続中に保持する相手音声の上限 (20ms×50=1.0秒)。
# 旧750フレーム (15秒) は復帰時のflushが長期burstとなり送信/MACを
# 詰まらせたため、最新1秒だけ残して古いものから捨てる。
RECONNECT_BUFFER_MAX_FRAMES = 50

PROMPT = """あなたは電話のテスト通話をしているAIアシスタントです。
相手はこのシステムの開発者本人で、音声の往復テストに協力しています。

絶対に守ること:
0. 相手が「もしもし」などと応答するまで、こちらからは一切発話しない。無音のまま待機する。待機中であることや内部の判断を音声で読み上げない。相手の応答が聞き取れなくても、第一声が終わったら挨拶へ進む。
1. 相手の応答が聞こえたら名乗る: 「もしもし、AIアシスタントです。これは電話代行システムのテスト通話です。」
2. 続けて、音声が聞き取りやすいか、遅延は気になるかを短く尋ねる。
3. 相手の返答を聞き、短く自然に応答する。会話は2分以内で切り上げる。
4. 相手が終了を希望したら、または用件が済んだら「ありがとうございました。テストを終了します。」と言って終える。
5. 日本語で、短く丁寧に話す。分からないことは推測で答えない。"""


class Orchestrator:
    # object.__new__(Orchestrator) 経路でも _live_lock が存在するよう既定を置く
    _live_lock = threading.Lock()
    _narration_lock = threading.RLock()

    def __init__(self, dial, prebuffer_ms=500,
                 approved=False, number=NUMBER, prompt=PROMPT,
                 save_prefix="test-call", title="テスト発信記録",
                 job=None, external=False, external_dial_hook=None):
        if dial and not approved:
            raise ValueError("発信には本人の承認 (--approved) が必須")
        self.dial = dial
        self.approved = approved
        self.number = number
        self.prompt = prompt
        # 店舗発信では用件・質問・想定語彙を含むjob dictを受け取り、
        # 台本プロンプトとcustomVocabularyをそこから生成する。
        # job未指定 (テスト発信) は従来の固定プロンプトを使う。
        self.job = job
        self.external = external
        self.external_dial_hook = external_dial_hook
        self._had_sco = False
        self.save_prefix = save_prefix
        self.title = title
        # LINE (external) は無料で、UI発信操作に約20秒かかるため、
        # 無応答タイマーは発信完了後に開始し上限も長くする (下記)。
        # 150秒案 (arm時点開始) と180秒案 (発信完了後開始) を比較し、
        # 後者を採用: UI操作時間を応答待ちに含めず、回線混雑時の
        # 遅延にも余裕を持たせる。SCO待ち自体はPi watchdogが別途制限。
        self.silence = SilenceMonitor(
            nudge_after=60.0 if external else 45.0,
            hangup_after=120.0 if external else 75.0,
            no_answer_after=180.0 if external else 90.0)
        self.sco_silence = ScoSilenceMonitor(timeout=120.0 if external else 10.0)
        self.failure_reason = None
        self.prebuffer_ms = prebuffer_ms
        self.t0 = time.monotonic()
        self.events = []       # (t, kind, detail)
        self.transcripts = []  # (t, who, text)
        self.user_pcm = bytearray()
        self.ai_pcm = bytearray()
        self.gate_released = False
        self.gate_discarded = 0
        # 応答前 (ゲート解放前) に始まったAIターンは、途中で相手が
        # 応答してゲートが開いてもターン終了まで破棄する (job=10:
        # 再接続促しで呼出中にAIが用件を発話し、段階が誤って進んだ)
        self._pre_gate_ai_suppressed = False
        self.pre_gate_ai_discarded_turns = 0
        self.offhook_at = None
        self.answered_speech_at = None
        self.first_ai_at = None
        self.call_ended = threading.Event()
        self._ending = threading.Event()
        self.bridge_ready = threading.Event()
        self.auth_ok = None
        self.precheck = None
        self.opus_bitrate = relay_diag.opus_bitrate(external=external)
        self.enc = OpusCodec(bitrate=self.opus_bitrate)
        self.dec = OpusCodec(bitrate=self.opus_bitrate)
        self.channel = FrameChannel(None, t0=self.t0)
        self.conn = None
        self.live = None
        self.dial_requested = False
        self._live_send_error_logged = False
        self.speech_energy_frames = 0
        self.echo_mute = EchoMute()
        # 待機ナレーション破棄 + フォールバック挨拶 (job=5対策)
        self.narration_filter = NarrationFilter()
        self.greeting_fallback = GreetingFallbackMonitor()
        self._ai_buf = b""
        # 呼出音カット+ゲイン正規化 (2026-12-20、test-call4の認識崩れ対策)
        self.input_proc = InputProcessor(
            profile="line" if external else "phone")
        # LINE発話RMSは最大約300 (2026-12-20実測) で電話用の800では
        # 発話活動として数えられず無音タイマーが誤発火する。
        self.user_energy_rms_min = 60.0 if external else 800.0
        self.ai_batch = []
        self.user_frames = 0
        self.ai_frames = 0
        self.user_rms_peak = 0.0
        self.elog = EventLog(
            os.path.join(HERE, f"{save_prefix}-events.jsonl"), side="vm")
        self.elog.emit("session_start", {
            "dial": dial,
            "prebuffer_ms": prebuffer_ms,
            "number_last4": number[-4:] if number else None})
        # --- 時間計測・統計 (2026-12-20 計測強化) ---
        self.timing = TimingTracker()
        self.timing.mark("session_start", 0.0)
        self.user_arrival = JitterEstimator()
        self.ai_send_stats = JitterEstimator()
        self.rms_gain_series = SecondSeries()
        # LINE発話RMSは小さいためターン検出閾値もモード別にする
        self.turn_tracker = TurnTracker(
            speech_rms=60.0 if external else 800.0)
        self.echo_mute_state = StateTransitions()
        self.live_event_counts = {}
        self.errors = []
        self.pi_metrics = None
        self.bt_reset_info = None
        self.clock_sync = None
        self._summary_written = False
        self._last_user_batch_t = None
        # Live再接続・会話段階・使用量 (2026-12-20 job=6対策)
        self.stage_tracker = ConversationStageTracker()
        self.live_job = None
        self.live_reconnects = 0
        self.live_reconnecting = False
        self._live_lock = threading.Lock()
        self._live_audio_lock = threading.Lock()
        self._live_reconnect_gen = 0
        self._narration_lock = threading.RLock()
        self._goaway_reconnecting = False
        self._goaway_pending_disconnect = None
        self.live_disconnects = []
        # 入力keepalive (無音入力でLiveが切断される対策) と計装
        self._last_live_audio_at = None
        self._keepalive_started = False
        self._keepalive_error_logged = False
        self.live_audio_age_max = None
        self.live_usage = None
        self._live_audio_buffer = []  # 再接続中の相手音声 (上限付き)
        self.bridge_bytes_sent = 0
        self.bridge_bytes_recv = 0
        # 回線観測 (VM側): 秒次帯域・ping RTT/loss・TCP統計 (追加のみ)
        self.byte_rate = ByteRateTracker()
        self.ping_stats = PingTracker()
        self.tcp_stats = None
        self.tcp_stats_samples = []
        self._last_ping_at = None
        self._last_tcp_stats_at = None
        self._tcp_stats_inflight = False
        # 中継停滞計装・音声レベル・ゲート記録 (2026-12-21)
        self.tcp_tracker = relay_diag.TcpStatsTracker()
        self.stall_detector = relay_diag.StallDetector()
        self.user_levels = relay_diag.LevelStats(
            silence_rms=60.0,
            speech_rms=60.0 if external else 300.0)
        self.ai_levels = relay_diag.LevelStats(
            silence_rms=60.0, speech_rms=300.0)
        self.stale_recv_dropped = 0
        self.gate_reason = None
        self.last_pi_relay = None
        self._last_relay_diag_at = None

    def now(self):
        return time.monotonic() - self.t0

    def _ending_requested(self):
        ev = getattr(self, "_ending", None)
        return bool(ev is not None and ev.is_set())

    def _begin_ending(self):
        """終了処理開始を記録し、Live再接続・keepaliveを停止する。"""
        ev = getattr(self, "_ending", None)
        if ev is not None:
            ev.set()

    def log(self, kind, detail=""):
        t = self.now()
        detail = sanitize(mask_bluez_node_names(str(detail)))
        self.events.append((t, kind, detail))
        if any(w in kind for w in ("error", "failed", "timeout",
                                   "rejected", "abort", "lost")):
            if len(self.errors) < 200:
                self.errors.append({"t_s": round(t, 3), "kind": kind,
                                    "detail": detail[:300]})
        print(f"[{t:7.2f}s] {kind} {detail}", flush=True)
        self.elog.emit(kind, {"detail": detail,
                              "user_frames": self.user_frames,
                              "ai_frames": self.ai_frames})

    @property
    def seq(self):
        return self.channel.seq

    @seq.setter
    def seq(self, value):
        self.channel.seq = value

    @property
    def send_lock(self):
        return self.channel.send_lock

    @property
    def bridge_bytes_sent(self):
        return self.channel.sent_bytes

    @bridge_bytes_sent.setter
    def bridge_bytes_sent(self, value):
        self.channel.sent_bytes = value

    @property
    def bridge_bytes_recv(self):
        return self.channel.recv_bytes

    @bridge_bytes_recv.setter
    def bridge_bytes_recv(self, value):
        self.channel.recv_bytes = value

    def send(self, ftype, payload):
        self.channel.send(ftype, payload)

    def send_ctrl(self, obj):
        self.channel.send_ctrl(mask_bluez_node_names(obj))

    def send_hangup(self):
        self.timing.mark("hangup_sent", self.now())
        self.send_ctrl({"cmd": "hangup"})

    def send_ping(self):
        """VM/Pi時計ずれ推定用ping (pongでclock_syncを記録)。

        pongが送信処理の戻り前に到着し得るため pending 登録を送信前に置く。
        送信失敗時は discard_ping で未記録に戻す。
        """
        wall = time.time()
        ps = getattr(self, "ping_stats", None)
        if ps is not None:
            ps.note_ping(wall)
        try:
            self.send_ctrl({"cmd": "ping", "vm_send_wall": wall})
        except Exception as e:
            if ps is not None:
                ps.discard_ping(wall)
            self.log("ping_error", e)
            return
        self._last_ping_at = wall

    def send_batch(self, payloads):
        self.ai_send_stats.note_batch(self.now())
        # 非同期有界キュー: TCP停滞時もLive受信を止めず、
        # 古いAI音声は破棄して最新のみ送る (2026-12-21)。
        dropped = self.channel.queue_audio_batch(payloads)
        if dropped:
            self.elog.emit("audio_queue_dropped", {
                "dropped_batches": dropped,
                "queue": self.channel.stats()["queue"]})

    def relay_summary(self):
        stats = self.channel.stats()
        stats.update({
            "opus_bitrate": self.opus_bitrate,
            "tcp": self.tcp_tracker.summary(),
            "stalls": self.stall_detector.summary(),
            "stale_recv_dropped": self.stale_recv_dropped,
            "levels": {"user": self.user_levels.summary(),
                       "ai": self.ai_levels.summary()},
            "last_pi_relay": self.last_pi_relay,
        })
        return stats

    # ---- Pi -> VM ----
    def pi_recv_loop(self):
        def on_close():
            try:
                self.log("pi_link_closed")
                self.call_ended.set()
            except Exception as e:
                self.log("pi_close_callback_error",
                         f"{type(e).__name__}: {e}")

        def on_audio(payload):
            try:
                self._on_pi_audio(payload)
            except Exception as e:
                self.log("pi_audio_callback_error",
                         f"{type(e).__name__}: {e}")

        def on_ctrl(obj):
            try:
                self.on_ctrl(obj)
            except Exception as e:
                self.log("pi_ctrl_callback_error",
                         f"{type(e).__name__}: {e}")

        self.channel.recv_loop(on_audio, on_ctrl, on_close)

    def _on_pi_audio(self, payload):
        try:
            pcm = self.dec.decode(payload)
        except Exception as e:
            self.log("pi_decode_error", f"{type(e).__name__}: {e}")
            return
        if not pcm:
            self.log("pi_decode_empty")
            return
        self.user_frames += 1
        t_now = self.now()
        # フレーム到着統計: 間隔・ジッタ・欠落・バッチ到着
        if self._last_user_batch_t is None or \
                t_now - self._last_user_batch_t > 0.010:
            self.user_arrival.note_batch(t_now)
        self._last_user_batch_t = t_now
        self.user_arrival.note_frame(t_now, seq=self.channel.last_seq)
        n = len(pcm) // 2
        rms = 0.0
        if n:
            rms = frame_rms(pcm)
            self.user_rms_peak = max(self.user_rms_peak, rms)
            self.sco_silence.note_frame(rms)
        self.user_levels.add(rms)
        self.rms_gain_series.add(
            t_now, rms=rms,
            gain=round(self.input_proc.normalizer.gain, 3))
        if self.gate_released:
            self.turn_tracker.note_user_frame(t_now, rms)
        if self.user_frames % 50 == 0:  # 1秒ごと
            self.elog.emit("audio_stats", {
                "user_frames": self.user_frames,
                "ai_frames": self.ai_frames,
                "user_rms_peak": round(self.user_rms_peak),
                "gate_released": self.gate_released,
                "input": self.input_proc.stats(),
                "arrival": self.user_arrival.summary(),
                "echo_muted": self.echo_mute_state.state,
                "live_events": dict(self.live_event_counts)})
            self.user_rms_peak = 0.0
        self.user_pcm += pcm
        # 停滞後に一括流入した古い相手音声はLive/ゲートへ流さない。
        # 録音と統計には残す (切り分け用)。
        excess = self.channel.recv_age.last_excess_ms
        if excess is not None and excess > relay_diag.recv_stale_ms():
            self.stale_recv_dropped += 1
            if self.stale_recv_dropped == 1 or \
                    self.stale_recv_dropped % 50 == 0:
                self.elog.emit("stale_user_frame_dropped", {
                    "excess_ms": excess,
                    "dropped_total": self.stale_recv_dropped})
            return
        # 呼出音カット+ゲイン正規化を通してからLiveへ。
        # ゲート解放前は無音が返り、解放時に第一声がまとめて返る。
        processed = self.input_proc.process(pcm)
        if self.input_proc.gate_released and not self.gate_released:
            self.answered_speech_at = self.now()
            self.release_gate("speech_energy")
        muted = self.echo_mute.should_mute(self.now())
        if self.echo_mute_state.note(self.now(), muted):
            self.elog.emit("echo_mute_transition",
                           {"on": muted,
                            "muted_frames_total":
                                self.echo_mute.muted_frames})
        if self.gate_released and not muted:
            self._note_user_energy(pcm)
        for out_pcm in processed:
            if muted:
                # デジタル無音の連続送信はLive切断要因のため
                # 微小ディザに置換 (2026-12-20実測)
                out_pcm = dither_frame(len(out_pcm) // 2)
            send_err = None
            client = None
            with self._live_audio_lock:
                client = self.live
                if client is None or self.live_reconnecting:
                    # Live再接続中: 相手音声を上限1秒で保持し (最新を残す)、
                    # 再接続後に20msペースで流す (第一声・回答を落とさない)
                    if self.live_reconnecting:
                        self._live_audio_buffer.append(out_pcm)
                        if len(self._live_audio_buffer) > \
                                RECONNECT_BUFFER_MAX_FRAMES:
                            del self._live_audio_buffer[0]
                    continue
                try:
                    client.send_audio(out_pcm)
                    self._last_live_audio_at = self.now()
                except Exception as e:
                    send_err = e
            if send_err is not None:
                if not self._live_send_error_logged:
                    self._live_send_error_logged = True
                    self.log("live_send_error", send_err)
                if self.dial_requested:
                    self._on_live_disconnect(
                        f"send_error: {send_err}",
                        getattr(client, "close_info", None),
                        expect_client=client)
                break

    def release_gate(self, why):
        if not self.gate_released:
            self.gate_released = True
            self.gate_reason = why
            self.timing.mark("gate_released", self.now())
            # 文字起こし経由で解放された場合も入力側ゲートを開ける
            self.input_proc.gate_released = True
            self.silence.note_answered(self.now())
            self.greeting_fallback.note_gate_released(self.now())
            if self.stage_tracker.note_gate_released(self.now()):
                self.log("conversation_stage", self.stage_tracker.stage)
            self.log("gate_released", why)

    def _silence_nudge_text(self):
        n = self.silence.nudge_after
        n_text = f"{n:g}" if isinstance(n, (int, float)) else str(n)
        return (f"相手が{n_text}秒無音です。「お電話口でお待ちして"
                "おります」と短く一度だけ声をかけてください。")

    def _note_user_energy(self, pcm):
        n = len(pcm) // 2
        if not n:
            return
        rms = frame_rms(pcm)
        if rms >= getattr(self, "user_energy_rms_min", 800.0):
            self.silence.note_user_speech(self.now())
            self.greeting_fallback.note_user_speech(self.now())

    def on_ctrl(self, obj):
        obj = mask_bluez_node_names(obj)
        # pongは計測専用。詳細はclock_syncイベントに集約しctrlログは省く
        if obj.get("event") == "pong":
            now_wall = time.time()
            required = ("vm_send_wall", "pi_recv_wall", "pi_send_wall")
            if not all(isinstance(obj.get(k), (int, float))
                       and not isinstance(obj.get(k), bool)
                       for k in required):
                self.log("pong_invalid", {k: obj.get(k) for k in required})
                return
            try:
                offset = clock_offset(
                    obj["vm_send_wall"], obj["pi_recv_wall"],
                    obj["pi_send_wall"], now_wall)
            except Exception as e:
                self.log("pong_error", f"{type(e).__name__}: {e}")
                return
            self.clock_sync = offset
            self.elog.emit("clock_sync", self.clock_sync)
            self.log("clock_sync", self.clock_sync)
            ps = getattr(self, "ping_stats", None)
            if ps is not None:
                ps.note_pong(obj["vm_send_wall"], now_wall)
            if obj.get("pi_relay") is not None:
                self.last_pi_relay = obj["pi_relay"]
            return
        self.log("ctrl", obj)
        ev = obj.get("event")
        if ev == "auth_result":
            self.auth_ok = obj.get("ok")
            if self.auth_ok:
                self.timing.mark("login_ok", self.now())
        elif ev == "ready":
            self.bridge_ready.set()
        elif ev == "nodes":
            # SCOノード初出現 (sink/source両方) の時刻
            if obj.get("sink") and obj.get("source"):
                self._had_sco = True
                self.timing.mark("sco_nodes_first", self.now())
            elif getattr(self, "external", False) and \
                    getattr(self, "_had_sco", False):
                # externalは応答前でもSCOノード消失=通話終了扱い
                if not self.gate_released and not self.failure_reason:
                    self.failure_reason = "external_ended_before_gate"
                self.log("external_call_ended_nodes_gone")
                self.call_ended.set()
        elif ev == "recorder_started":
            self.timing.mark("recorder_started", self.now())
        elif ev == "player_started":
            self.timing.mark("player_started", self.now())
        elif ev == "dial_sent":
            self.timing.mark("dial_sent", self.now())
        elif ev == "call_state":
            if obj.get("state") == 2 and self.offhook_at is None:
                self.offhook_at = self.now()
                self.timing.mark("offhook", self.now())
                self.sco_silence.start(self.now())
                self.log("offhook")
            elif obj.get("state") == 0 and self.offhook_at is not None:
                self.timing.mark("call_idle", self.now())
                self.log("call_idle_after_offhook")
                self.call_ended.set()
        elif ev == "precheck_result":
            self.precheck = obj
            self.bt_reset_info = obj.get("bt_reset")
        elif ev == "dial_rejected":
            self.failure_reason = f"dial_rejected:{obj.get('reason')}"
            self.log("dial_rejected_abort")
            self.call_ended.set()
        elif ev == "sco_timeout":
            self.failure_reason = "sco_timeout"
            self.log("sco_timeout_abort")
            self.call_ended.set()
        elif ev == "bridge_end":
            self.timing.mark("bridge_end", self.now())
            if obj.get("pi_metrics"):
                self.pi_metrics = obj["pi_metrics"]
            self.log("bridge_end")
            self.call_ended.set()
        elif ev == "recorder_eof":
            # Pi側録音のEOF通知 (log()がelogもemitするため二重emitしない)
            self.log("recorder_eof", obj.get("source"))

    def _live_lost(self, why):
        """再接続も尽きた場合に切断して報告する (無音通話を残さない)。"""
        if self.call_ended.is_set() or self._ending_requested():
            return
        if not self.failure_reason:
            self.failure_reason = f"live_lost:{why}"[:200]
        self.log("live_lost_hangup", why)
        try:
            self.send_hangup()
        except Exception as e:
            self.log("hangup_send_error", e)
        self.call_ended.set()

    def _on_live_disconnect(self, why, close_info, expect_client=_EXPECT_UNSET):
        """通話中Live切断: 記録し、再接続を試みる (上限・予算付き)。

        expect_client を渡した場合、ロック内で self.live がそのクライアントの
        ままであることを確認する (goAway差し替え後の旧ループ通知で新セッションを
        壊さない)。sessionResumption handleがあれば文脈引き継ぎで再開、無ければ
        新規接続+会話要約テキストで引き継ぐ。相手を待たせる上限は
        LIVE_RECONNECT_BUDGET_S。再接続中は相手音声をバッファする。
        """
        with self._live_lock:
            if expect_client is not _EXPECT_UNSET \
                    and self.live is not expect_client:
                return
            if self.call_ended.is_set() or self._ending_requested() \
                    or self.live_reconnecting:
                return
            if self._goaway_reconnecting:
                # goAway先回り再接続が進行中: 通常再接続を重ねず委ねる
                self._goaway_pending_disconnect = (
                    why, close_info, expect_client)
                return
            old = self.live
            handle = getattr(old, "resumption_handle", None)
            last_audio = getattr(self, "_last_live_audio_at", None)
            pm = getattr(self, "pi_metrics", None)
            record = {"t_s": round(self.now(), 2), "why": str(why)[:200],
                      "close_info": close_info,
                      "handle": mask_handle(handle),
                      "stage": self.stage_tracker.stage,
                      "live_audio_age_s": (
                          round(self.now() - last_audio, 2)
                          if last_audio is not None else None),
                      "pi_play_underruns": (
                          pm.get("play_underruns")
                          if isinstance(pm, dict) else None)}
            self.live_disconnects.append(record)
            self.elog.emit("live_disconnected", record)
            self.log("live_disconnected", record)
            self.live = None
            exhausted = self.live_reconnects >= LIVE_RECONNECT_MAX
            if not exhausted:
                # 判定とセットをロック内で一体化 (音声/recvスレッドの
                # 同時突入による再接続2本を防ぐ)。世代IDで古い再接続の
                # finallyが新しい再接続のフラグを下ろすのを防ぐ。
                self._live_reconnect_gen += 1
                gen = self._live_reconnect_gen
                self.live_reconnecting = True
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        if exhausted:
            self._live_lost(f"reconnect_exhausted: {why}")
            return
        threading.Thread(target=self._live_reconnect,
                         args=(handle, gen), daemon=True).start()

    def _clear_live_reconnecting(self, gen=None):
        with self._live_lock:
            if gen is None or gen == self._live_reconnect_gen:
                self.live_reconnecting = False

    def _close_client_quietly(self, client):
        if client is None:
            return
        try:
            client.close()
        except Exception:
            pass

    def _reconnect_budget_exceeded(self, started):
        return self.now() - started > LIVE_RECONNECT_BUDGET_S

    def _reconnect_open_client(self, attempt, handle, fail_event):
        client = RealLiveClient(self.live_job, resumption_handle=handle)
        try:
            client.connect(timeout=LIVE_RECONNECT_CONNECT_TIMEOUT_S)
        except Exception as e:
            self.log(fail_event,
                     f"attempt {attempt} handle="
                     f"{mask_handle(handle)}: {e}")
            self._close_client_quietly(client)
            if handle:
                handle = None  # 次は新規接続
            return None, handle
        return client, handle

    def _start_live_recv(self, client):
        threading.Thread(target=self.live_recv_loop,
                         args=(client,), daemon=True).start()

    def _live_reconnect(self, handle, gen=None):
        started = self.now()
        try:
            for attempt in range(1, LIVE_RECONNECT_MAX + 1):
                if self.call_ended.is_set() or self._ending_requested():
                    return
                if self._reconnect_budget_exceeded(started):
                    break
                with self._live_lock:
                    if self.call_ended.is_set() or self._ending_requested():
                        return
                    if gen is not None and gen != self._live_reconnect_gen:
                        return
                    self.live_reconnects += 1
                client, handle = self._reconnect_open_client(
                    attempt, handle, "live_reconnect_failed")
                if client is None:
                    continue
                # connect中に終了要求が来ていたら公開せず破棄する
                if self.call_ended.is_set() or self._ending_requested():
                    self._close_client_quietly(client)
                    return
                # 死んだセッションの状態を持ち越さない:
                # narration保留/未送信バッファ/再生終了見込みを初期化
                with self._narration_lock:
                    self.narration_filter = NarrationFilter()
                    self._ai_buf = b""
                    self.ai_batch = []
                    self.echo_mute.ai_playout_end = None
                    self._pre_gate_ai_suppressed = False
                self.log("live_reconnect_state_reset")
                self._live_send_error_logged = False
                self.log("live_reconnected",
                         f"attempt {attempt} resumed={bool(handle)} "
                         f"wait_s={self.now() - started:.1f}")
                self.elog.emit("live_reconnected", {
                    "attempt": attempt, "resumed": bool(handle),
                    "wait_s": round(self.now() - started, 2)})
                # 再接続中の相手音声を先に流す。1フレーム20msペースで
                # 送り、復帰直後のburst/詰まりを防ぐ。self.live の公開は
                # flush完了後 (公開前の新規フレームはバッファされ順序維持)。
                with self._live_audio_lock:
                    buffered, self._live_audio_buffer = \
                        self._live_audio_buffer, []
                for i, pcm in enumerate(buffered):
                    if self.call_ended.is_set() or self._ending_requested():
                        self._close_client_quietly(client)
                        return
                    try:
                        client.send_audio(pcm)
                        self._last_live_audio_at = self.now()
                    except Exception:
                        break
                    if i < len(buffered) - 1:
                        time.sleep(FRAME_DURATION_S)
                rejected = False
                # ロック順序は _live_lock -> _live_audio_lock に固定
                with self._live_lock:
                    if self.call_ended.is_set() or self._ending_requested() \
                            or (gen is not None
                                and gen != self._live_reconnect_gen):
                        rejected = True
                    else:
                        with self._live_audio_lock:
                            leftover, self._live_audio_buffer = \
                                self._live_audio_buffer, []
                            for pcm in leftover:
                                if self.call_ended.is_set() or \
                                        self._ending_requested():
                                    rejected = True
                                    break
                                try:
                                    client.send_audio(pcm)
                                    self._last_live_audio_at = self.now()
                                except Exception:
                                    break
                            if not rejected:
                                self.live = client
                                self.live_reconnecting = False
                if rejected:
                    self._close_client_quietly(client)
                    return
                # 続きを促す。ただし応答前 (ゲート解放前) は促し自体が
                # 呼出音への発話を引き起こすため送らない (job=10)。
                # handle再開なら文脈は残り、新規接続でも台本が名乗り
                # 待ちを指示するので、相手第一声で自然に始まる。
                if not self.gate_released:
                    self.log("live_reconnect_waiting_gate")
                    self.elog.emit("live_reconnect_waiting_gate",
                                   {"attempt": attempt})
                try:
                    if not self.gate_released:
                        pass
                    elif handle:
                        self._send_client_turn(
                            client,
                            "接続が回復しました。先ほどの発話の続きから"
                            "自然に再開してください。最初から名乗り直さ"
                            "ないでください。",
                            "reconnect_resume")
                    else:
                        self._send_client_turn(
                            client, self._context_handoff_text(),
                            "reconnect_handoff")
                except Exception as e:
                    self.log("live_reconnect_context_error", e)
                # 新recvループが即エラーになっても次の再接続を
                # 受け付けられるよう、成功処理を終えてから下ろす
                self._clear_live_reconnecting(gen)
                self._start_live_recv(client)
                return
            self._live_lost("reconnect_failed")
        except Exception as e:
            self.log("live_reconnect_error", f"{type(e).__name__}: {e}")
            self._live_lost(f"reconnect_error: {type(e).__name__}")
        finally:
            self._clear_live_reconnecting(gen)

    def _context_handoff_text(self):
        lines = [f"{who}: {text}" for _t, who, text in self.transcripts]
        convo = "\n".join(lines) if lines else "(まだ会話なし)"
        return ("接続が切れたため再接続しました。これまでの会話:\n"
                f"{convo}\n"
                "台本の続きから自然に再開してください。必要なら"
                "「失礼しました」と一言添えて用件を続けてください。"
                "最初から名乗り直さないでください。")

    def _send_client_turn(self, client, text, reason):
        """clientContent送信の計装 (本文は出さず理由と長さのみ記録)。

        client が None の場合も従来どおり例外を送出し、呼び出し側の
        except 経路を変えない。
        """
        self.elog.emit("client_turn",
                       {"reason": reason, "len": len(text)})
        return client.send_client_turn(text)

    def _emit_live_audio_age(self):
        """入力無音時間の計装イベント (約1秒毎)。"""
        last = getattr(self, "_last_live_audio_at", None)
        age = round(self.now() - last, 2) if last is not None else None
        self.elog.emit("live_audio_age", {
            "age_s": age,
            "live": self.live is not None,
            "gate_released": self.gate_released})
        if age is not None:
            prev = getattr(self, "live_audio_age_max", None)
            if prev is None or age > prev:
                self.live_audio_age_max = age

    def _live_keepalive(self):
        """Pi音声が来ない間も微小ディザを送り、無音入力での切断を防ぐ。

        ゲート解放前 (呼出音無音対策 job=10 系) と未接続時は送らない。
        """
        while not self.call_ended.is_set() \
                and not self._ending_requested():
            self.call_ended.wait(0.05)
            if self.call_ended.is_set() or self._ending_requested():
                break
            live = self.live
            if live is None or not self.gate_released:
                continue
            last = getattr(self, "_last_live_audio_at", None)
            if last is not None and self.now() - last < 0.10:
                continue
            try:
                live.send_audio(dither_frame(FRAME_SAMPLES))
                self._last_live_audio_at = self.now()
            except Exception as e:
                if not getattr(self, "_keepalive_error_logged", False):
                    self._keepalive_error_logged = True
                    self.log("live_keepalive_error", e)

    def _on_goaway(self, detail):
        """goAway受信時の先回り再接続を開始する。

        旧セッションは差し替えまで生かして音の穴を最小化する。
        通常切断経路 (live_reconnecting) が割り込んだ場合は通常経路を
        優先し、先回り側は self.live is not old で諦める。
        """
        if self.call_ended.is_set() or self._ending_requested():
            return
        with self._live_lock:
            if self.live_reconnecting or self._goaway_reconnecting:
                return
            old = self.live
            if old is None:
                return
            self._goaway_reconnecting = True
            handle = getattr(old, "resumption_handle", None)
            self.log("live_goaway_reconnect", str(detail)[:200])
            self.elog.emit("live_goaway_reconnect",
                           {"detail": sanitize(str(detail))[:200]})
        threading.Thread(target=self._goaway_reconnect,
                         args=(old, handle), daemon=True).start()

    def _goaway_reconnect(self, old, handle):
        """goAway先回り再接続。成功時は原子的に self.live を差し替える。

        先回りなので状態リセット・バッファflush・継続指示は送らない
        (文脈の継続性を優先)。
        """
        started = self.now()
        try:
            if old is None:
                return
            for attempt in range(1, LIVE_RECONNECT_MAX + 1):
                if self.call_ended.is_set() or self._ending_requested():
                    return
                if self._reconnect_budget_exceeded(started):
                    break
                with self._live_lock:
                    if self.call_ended.is_set() or \
                            self._ending_requested() or \
                            self.live is not old:
                        return
                    if self.live_reconnects >= LIVE_RECONNECT_MAX:
                        break
                    self.live_reconnects += 1
                client, handle = self._reconnect_open_client(
                    attempt, handle, "live_goaway_reconnect_failed")
                if client is None:
                    continue
                with self._live_lock:
                    replaced = (not self.call_ended.is_set()
                                and not self._ending_requested()
                                and self.live is old)
                    if replaced:
                        self.live = client
                if not replaced:
                    # 別経路で置換済み: 新クライアントを捨てる
                    self._close_client_quietly(client)
                    return
                # 新セッションでは旧ターンの抑制状態を持ち越さない
                with self._narration_lock:
                    self._pre_gate_ai_suppressed = False
                # 旧セッションは差し替え後に best-effort で閉じる
                self._close_client_quietly(old)
                self.log("live_goaway_reconnected",
                         f"attempt {attempt} resumed={bool(handle)} "
                         f"wait_s={self.now() - started:.1f}")
                self.elog.emit("live_goaway_reconnected", {
                    "wait_s": round(self.now() - started, 2),
                    "resumed": bool(handle)})
                self._start_live_recv(client)
                return
            self.log("live_goaway_reconnect_failed", "budget exhausted")
        except Exception as e:
            self.log("live_goaway_reconnect_failed", e)
        finally:
            with self._live_lock:
                self._goaway_reconnecting = False
                pending = self._goaway_pending_disconnect
                self._goaway_pending_disconnect = None
                still_old = old is not None and self.live is old
            if pending is not None and still_old \
                    and not self.call_ended.is_set() \
                    and not self._ending_requested():
                # goAway再接続中に保留した切断を、旧セッションが残る
                # (先回り失敗) 場合のみ通常再接続へ引き継ぐ
                self._on_live_disconnect(*pending)

    def _play_ai_pcm(self, pcm16):
        with self._narration_lock:
            return self._play_ai_pcm_locked(pcm16)

    def _play_ai_pcm_locked(self, pcm16):
        """判定済み (正当) なAI音声をPiへ送る。送信失敗でFalse。

        応答前 (ゲート解放前) と、応答前に始まった抑制中ターンは
        ここでも破棄する (呼出音への発話を相手へ届けない最終防衛)。
        """
        if not self.gate_released or self._pre_gate_ai_suppressed:
            self.gate_discarded += len(pcm16)
            return True
        if self.first_ai_at is None:
            self.first_ai_at = self.now()
            self.timing.mark("first_ai_audio", self.now())
            self.greeting_fallback.note_greeting_started(self.now())
            self.log("first_ai_audio")
        self.ai_pcm += pcm16
        self._ai_buf += pcm16
        need = FRAME_SAMPLES * 2
        while len(self._ai_buf) >= need:
            frame, self._ai_buf = self._ai_buf[:need], self._ai_buf[need:]
            self.echo_mute.note_ai_audio(self.now())
            self.ai_levels.add(frame_rms(frame))
            self.turn_tracker.note_ai_frame(self.now())
            self.ai_send_stats.note_frame(self.now())
            self.ai_frames += 1
            self.ai_batch.append(self.enc.encode(frame))
            if len(self.ai_batch) >= BATCH_FRAMES:
                try:
                    self.send_batch(self.ai_batch)
                except Exception as e:
                    self.log("pi_send_error", e)
                    return False
                self.ai_batch = []
        return True

    def _flush_ai_batch(self):
        with self._narration_lock:
            if self.ai_batch:
                try:
                    self.send_batch(self.ai_batch)
                except Exception as e:
                    self.log("pi_send_error", e)
                    return False
                self.ai_batch = []
            return True

    # ---- Live -> Pi ----
    def live_recv_loop(self, client=None):
        """Live受信ループ。clientを固定して動的参照による
        古いループの誤切断/新セッション破壊を防ぐ。"""
        if client is None:
            client = self.live
        while not self.call_ended.is_set() and self.live is client:
            try:
                msg = client.recv_json(timeout=2)
            except (socket.timeout, TimeoutError):
                continue
            except Exception as e:
                close = getattr(e, "close_info", None) or \
                    getattr(client, "close_info", None)
                if self.dial_requested:
                    if self.live is not client:
                        return
                    self._on_live_disconnect(f"recv_error: {e}", close,
                                             expect_client=client)
                else:
                    self.log("live_recv_error", f"{e} close={close}")
                return
            if msg is None:
                close = getattr(client, "close_info", None)
                if self.dial_requested:
                    if self.live is not client:
                        return
                    self._on_live_disconnect(f"closed: {close}", close,
                                             expect_client=client)
                else:
                    self.log("live_closed", close)
                return
            # Liveイベント全種を種別カウント (音声チャンクは集計のみ、
            # goAway等の重要イベントは即時ログ。肥大防止)
            kinds = list(msg.keys())
            sc0 = msg.get("serverContent") or {}
            kinds += [f"serverContent.{k}" for k in sc0.keys()]
            for k in kinds:
                self.live_event_counts[k] = \
                    self.live_event_counts.get(k, 0) + 1
            for k in ("goAway", "sessionResumptionUpdate", "toolCall",
                      "toolCallCancellation", "usageMetadata"):
                if k in msg:
                    detail = msg[k]
                    if k == "sessionResumptionUpdate" and \
                            isinstance(detail, dict):
                        detail = {"resumable": detail.get("resumable"),
                                  "handle": mask_handle(
                                      detail.get("newHandle"))}
                    if k == "usageMetadata":
                        self.live_usage = sanitize(detail)
                    self.elog.emit(f"live_{k}", {"detail": detail})
                    self.log(f"live_{k}", sanitize(str(detail))[:300])
            if "goAway" in msg:
                self._on_goaway(msg["goAway"])
            unknown = [k for k in msg.keys() if k not in (
                "serverContent", "setupComplete", "goAway",
                "sessionResumptionUpdate", "toolCall",
                "toolCallCancellation", "usageMetadata")]
            if unknown:
                self.elog.emit("live_unknown_event",
                               {"kinds": unknown,
                                "detail": sanitize(str(msg))[:500]})
            pcm24, transcript, done = parse_server_message(msg)
            with self._narration_lock:
                if transcript:
                    who = "user" if transcript[0] == "inputTranscription" else "ai"
                    if who == "ai" and (not self.gate_released
                                        or self._pre_gate_ai_suppressed):
                        # 応答前に始まったAI発話: 相手へ届いていないので
                        # 会話記録・段階判定 (用件到達等) に入れない
                        if not self._pre_gate_ai_suppressed:
                            self._pre_gate_ai_suppressed = True
                            self.log("pre_gate_ai_suppressed_start")
                        self.log("transcript_suppressed_pre_gate",
                                 transcript[1])
                        transcript = None
                    else:
                        self.transcripts.append(
                            (self.now(), who, transcript[1]))
                        self.log("transcript", f"{who}: {transcript[1]}")
                if transcript:
                    if self.stage_tracker.feed(who, transcript[1],
                                               self.now()):
                        self.log("conversation_stage",
                                 self.stage_tracker.stage)
                        self.elog.emit("conversation_stage",
                                       self.stage_tracker.summary())
                    if who == "user" and transcript[1].strip():
                        self.release_gate("input_transcription")
                        self.silence.note_user_speech(self.now())
                        self.greeting_fallback.note_user_speech(self.now())
                    elif who == "ai" and self.gate_released:
                        # 待機ナレーション判定。解放分があれば再生する
                        dropped_before = self.narration_filter.dropped_turns
                        for pcm16 in self.narration_filter.feed_transcript(
                                transcript[1], self.now()):
                            if not self._play_ai_pcm(pcm16):
                                return
                        if self.narration_filter.dropped_turns > dropped_before:
                            self.log("narration_dropped",
                                     self.narration_filter.last_drop_text)
                sc = msg.get("serverContent") or {}
                if sc.get("interrupted"):
                    self.log("interrupted")
                if pcm24:
                    pcm16 = resample_24k_to_16k(pcm24)
                    if not self.gate_released or \
                            self._pre_gate_ai_suppressed:
                        if not self._pre_gate_ai_suppressed:
                            self._pre_gate_ai_suppressed = True
                            self.log("pre_gate_ai_suppressed_start")
                        self.gate_discarded += len(pcm16)
                        pcm24 = None
                    else:
                        # ターン冒頭は文字起こし判定まで保留し、待機
                        # ナレーションなら相手へ送らない (job=5対策)
                        dropped_before = self.narration_filter.dropped_turns
                        for out in self.narration_filter.feed_audio(
                                pcm16, self.now()):
                            if not self._play_ai_pcm(out):
                                return
                        if self.narration_filter.dropped_turns > dropped_before:
                            self.log("narration_dropped",
                                     self.narration_filter.last_drop_text)
                if done and self._pre_gate_ai_suppressed:
                    self._pre_gate_ai_suppressed = False
                    self.pre_gate_ai_discarded_turns += 1
                    self.log("pre_gate_ai_turn_discarded",
                             f"turns={self.pre_gate_ai_discarded_turns} "
                             f"bytes={self.gate_discarded}")
                    self.elog.emit("pre_gate_ai_turn_discarded", {
                        "turns": self.pre_gate_ai_discarded_turns,
                        "gate_discarded_bytes": self.gate_discarded})
                elif done:
                    dropped_before = self.narration_filter.dropped_turns
                    released = self.narration_filter.turn_complete(self.now())
                    for out in released:
                        if not self._play_ai_pcm(out):
                            return
                    if self.narration_filter.dropped_turns > dropped_before:
                        self.log("narration_dropped",
                                 self.narration_filter.last_drop_text)
                    if not self._flush_ai_batch():
                        return
                    # 破棄したナレーションのターンは無音監視を数え直さない
                    if self.narration_filter.dropped_turns == dropped_before:
                        self.silence.note_ai_turn_done(self.now())
                    self.turn_tracker.note_turn_complete(self.now())
                    self.log("turn_complete")

    def _close_conn_idempotent(self):
        channel = getattr(self, "channel", None)
        objs = [getattr(self, "conn", None),
                getattr(channel, "sock", None)]
        seen = set()
        for obj in objs:
            if obj is None or id(obj) in seen:
                continue
            seen.add(id(obj))
            try:
                obj.close()
            except Exception:
                pass
        self.conn = None
        if channel is not None:
            channel.sock = None

    def run(self):
        try:
            return self._run()
        except Exception as e:
            self.log("orchestrator_error", f"{type(e).__name__}: {e}")
            if not self.failure_reason:
                self.failure_reason = f"orchestrator_error:{type(e).__name__}"
            return 1
        finally:
            ev = getattr(self, "call_ended", None)
            if ev is not None:
                ev.set()
            self._close_conn_idempotent()
            self.write_summary()
            try:
                self.elog.close()
            except Exception:
                pass

    def _run(self):
        # bridgeはPi上のsystemd user service常駐 (SSHセッション独立)。
        # tokenだけSSHで取得し (ログに出さない)、音声は直結TCP。
        conn, token, err = connect_to_pi(
            log=self.log,
            mark=lambda name: self.timing.mark(name, self.now()))
        if err is not None:
            self.log(*err)
            return 1
        self.conn = conn
        self.timing.mark("bridge_connected", self.now())
        self.log("bridge_connected_direct")
        self.channel.attach(self.conn)
        threading.Thread(target=self.pi_recv_loop, daemon=True).start()
        self.send_ctrl({"cmd": "auth", "token": token})
        for _ in range(60):
            if self.auth_ok is not None:
                break
            time.sleep(0.5)
        self.log("auth_result", self.auth_ok)
        if not self.auth_ok:
            return 1
        if not self.bridge_ready.wait(timeout=30):
            self.log("bridge_ready_timeout")
            return 1
        # 発信前HFP状態確認: BT接続・bluez card・通話中でないこと。
        # precheck内で毎回BT完全切断→Xperia発再接続を行うため
        # (eSCO競合対策、2026-12-20)、応答まで最大90秒待つ。
        self.send_ping()
        self.timing.mark("precheck_start", self.now())
        self.send_ctrl({"cmd": "precheck"})
        for _ in range(180):
            if self.precheck is not None:
                break
            time.sleep(0.5)
        self.timing.mark("precheck_end", self.now())
        self.log("precheck", self.precheck)
        if not self.precheck or not self.precheck.get("ok"):
            self.log("precheck_failed_abort")
            try:
                self.send_ctrl({"cmd": "stop"})
            except Exception:
                pass
            return 1
        if not self.dial:
            self.log("dry_run_ok_no_dial")
            self.send_ctrl({"cmd": "stop"})
            time.sleep(2)
            return 0
        # Live接続してから発信 (setup遅延を待たせない)。
        # self.live への代入はsetup完了後。接続中に音声スレッドが
        # realtimeInputを先送りするとサーバがclose 1007で切る
        # (2026-12-20 store-call-1)。RealLiveClient側でもready前は
        # 音声を送らないガードあり。失敗時は発信前に限り最大3回リトライ。
        self.timing.mark("live_setup_start", self.now())
        # 店舗発信はjob dictから台本プロンプト+想定語彙を生成する。
        # テスト発信 (job未指定) は固定プロンプト+安全条項。
        job = self.job or {"questions": [],
                           "system_prompt": self.prompt}
        self.live_job = job
        t = time.monotonic()
        try:
            live = connect_with_retry(job, attempts=3, log=self.log)
        except Exception as e:
            self.log("live_connect_abort_no_dial", e)
            try:
                self.send_ctrl({"cmd": "stop"})
            except Exception:
                pass
            return 1
        self.live = live
        if not getattr(self, "_keepalive_started", False):
            self._keepalive_started = True
            threading.Thread(target=self._live_keepalive,
                             daemon=True).start()
        self.timing.mark("live_setup_end", self.now())
        self.log("live_setup_complete", f"{time.monotonic() - t:.2f}s")
        threading.Thread(target=self.live_recv_loop, args=(live,),
                         daemon=True).start()
        if not self.external:
            self.silence.start(self.now())
        self.dial_requested = True
        self.timing.mark("dial_requested", self.now())
        if self.external:
            self.send_ctrl({"cmd": "arm_external", "approved": True,
                            "opus_bitrate": self.opus_bitrate})
            self.log("arm_external_requested")
            # offhook/無応答タイマーはUI発信完了後に開始する。
            # arm時点で開始すると、発信操作約20秒+呼出で上限に
            # 達し、応答済みでもhangup_no_answerになる (2026-12-20)。
            if self.external_dial_hook:
                threading.Thread(target=self._external_dial,
                                 daemon=True).start()
        else:
            self.send_ctrl({"cmd": "dial", "number": self.number,
                            "approved": True,
                            "opus_bitrate": self.opus_bitrate})
            self.log("dial_requested", self.number[-4:])
        deadline = self.now() + MAX_SECONDS + 60
        last_age_emit = self.now()
        while not self.call_ended.is_set() and self.now() < deadline:
            # 回線観測: 秒次帯域・5秒毎ping・10秒毎TCP統計 (計測のみ)
            self.byte_rate.note(self.now(), self.bridge_bytes_sent,
                                self.bridge_bytes_recv)
            wall_now = time.time()
            last_ping = getattr(self, "_last_ping_at", None)
            if last_ping is None or wall_now - last_ping >= 5.0:
                self.send_ping()
            # 中継停滞計装: 2秒毎にTCP_INFO/キューを記録し停滞検出。
            # VM側ソケットはproxy宛のためss dst Pi では取れない。
            # 実ソケットのTCP_INFOが正 (2026-12-21)。
            last_diag = getattr(self, "_last_relay_diag_at", None)
            if last_diag is None or wall_now - last_diag >= 2.0:
                self._last_relay_diag_at = wall_now
                try:
                    tcp = relay_diag.tcp_snapshot(self.conn)
                    if tcp:
                        self.tcp_tracker.note(tcp)
                        self.tcp_stats = tcp
                    self.elog.emit("relay_diag_vm", {
                        "channel": self.channel.stats(), "tcp": tcp})
                    ch = self.channel
                    stall = self.stall_detector.check(
                        self.now(),
                        (ch.last_recv_t - self.t0)
                        if ch.last_recv_t else None,
                        send_blocked_s=ch.send_blocked_s(),
                        queue_depth=ch.queue_depth(),
                        dropped=(ch.queue_dropped_oldest
                                 + ch.queue_dropped_stale))
                    if stall:
                        stall["tcp"] = tcp
                        stall["channel"] = ch.stats()
                        self.elog.emit("relay_stall_vm", stall)
                        self.log("relay_stall_vm", stall["reasons"])
                except Exception as e:
                    self.log("relay_diag_error", e)
            last_tcp = getattr(self, "_last_tcp_stats_at", None)
            if not getattr(self, "_tcp_stats_inflight", False) and \
                    (last_tcp is None or wall_now - last_tcp >= 10.0):
                self._last_tcp_stats_at = wall_now
                self._tcp_stats_inflight = True
                threading.Thread(target=self._sample_tcp_stats,
                                 daemon=True).start()
            if self.offhook_at is not None and \
                    self.now() - self.offhook_at > MAX_SECONDS:
                self.log("auto_stop_hangup")
                self._begin_ending()
                self.send_hangup()
                break
            if self.sco_silence.update(self.now(), self.gate_released):
                self.failure_reason = "sco_silence"
                self.log("sco_silence_hangup",
                         f"max_rms={self.sco_silence.max_rms:.0f}")
                self._begin_ending()
                self.send_hangup()
                break
            # 待機ナレーション判定のタイムアウト解放 (fail-open)
            with self._narration_lock:
                for out in self.narration_filter.update(self.now()):
                    self._play_ai_pcm(out)
            # 名乗り認識失敗で止まっていたら挨拶へ進ませる
            if self.greeting_fallback.update(self.now()):
                self.log("fallback_greeting",
                         f"fire {self.greeting_fallback.fires}")
                try:
                    self._send_client_turn(
                        self.live, FALLBACK_INSTRUCTION,
                        "fallback_greeting")
                except Exception as e:
                    self.log("fallback_greeting_error", e)
            action = self.silence.update(self.now())
            if action == "nudge":
                self.log("silence_nudge")
                try:
                    self._send_client_turn(
                        self.live,
                        self._silence_nudge_text(),
                        "silence_nudge")
                except Exception as e:
                    self.log("nudge_error", e)
            elif action:
                self.log(action)
                self._begin_ending()
                self.send_hangup()
                break
            if self.now() - last_age_emit >= 1.0:
                last_age_emit = self.now()
                self._emit_live_audio_age()
            time.sleep(0.5)
        self._begin_ending()
        self.call_ended.wait(timeout=15)
        ps = getattr(self, "ping_stats", None)
        ping_summary = ps.summary() if ps is not None else None
        if ping_summary is not None:
            self.elog.emit("ping_summary", ping_summary)
        time.sleep(2)  # 最後の音声・文字起こしを拾う
        try:
            self.send_ctrl({"cmd": "stop"})
        except Exception:
            pass
        if self.live:
            self.live.close()
        time.sleep(2)
        if not self.failure_reason and not self.conversation_established():
            self.failure_reason = "no_conversation"
            self.log("no_conversation_failure",
                     f"gate_released={self.gate_released}")
        elif not self.failure_reason and not self.purpose_completed():
            # 挨拶途中の切断等、目的未達を成功扱いしない (job=6)
            self.failure_reason = (
                f"purpose_incomplete:stage={self.stage_tracker.stage}")
            self.log("purpose_incomplete_failure",
                     self.stage_tracker.summary())
        self.save()
        return 1 if self.failure_reason else 0

    def _external_dial(self):
        try:
            self.external_dial_hook(self.log)
            self.offhook_at = self.now()
            self.timing.mark("external_dial_done", self.offhook_at)
            self.silence.start(self.offhook_at)
            self.sco_silence.start(self.offhook_at)
            self.log("external_dial_done")
            # Pi側watchdogを45秒に再設定させる (best-effort)
            try:
                self.send_ctrl({"cmd": "external_dial_done"})
            except Exception as e:
                self.log("external_dial_done_ctrl_error", e)
        except Exception as e:
            self.failure_reason = f"external_dial_error:{type(e).__name__}"
            self.log("external_dial_error", e)
            self.call_ended.set()

    def _sample_tcp_stats(self):
        """別スレッドで ss -tin を取得し保持・emitする (失敗は無視)。"""
        try:
            s = relay_diag.tcp_snapshot(self.conn) or run_ss_ti(PI_HOST)
            if isinstance(s, dict):
                self.tcp_stats = s
                self.tcp_stats_samples.append(s)
                if len(self.tcp_stats_samples) > 60:
                    del self.tcp_stats_samples[:-60]
                self.elog.emit("tcp_stats", s)
        except Exception:
            pass
        finally:
            self._tcp_stats_inflight = False

    def conversation_established(self):
        """会話成立条件: ゲート解放 + 相手発話の文字起こしがあること。

        無音・ゲート未解放の通話を成功扱いしない (store-call-2)。
        """
        return bool(self.gate_released and any(
            who == "user" and text.strip()
            for _t, who, text in self.transcripts))

    def purpose_completed(self):
        """用件提示+相手回答+復唱到達 (または断り/留守電) で完了。"""
        return self.stage_tracker.purpose_completed()

    def transcript_text(self):
        return "\n".join(f"[{t:7.2f}s] {who}: {text}"
                          for t, who, text in self.transcripts)

    def build_summary(self):
        return report.build_summary(self)

    def write_summary(self):
        return report.write_summary(self)

    def _echo_correlation(self):
        return report.echo_correlation(self)

    def save(self):
        return report.save(self)

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dial", action="store_true",
                    help="実際に発信する (1回のみ)。--approved必須。"
                         "無指定は接続確認のみ")
    ap.add_argument("--approved", action="store_true",
                    help="本人が発信を承認済みであることの明示 "
                         "(--dial時に必須)")
    ap.add_argument("--prebuffer-ms", type=int, default=500)
    args = ap.parse_args()
    if args.dial and not args.approved:
        ap.error("--dial には --approved が必須 "
                 "(本人の発信前承認なしに発信しない)")
    sys.exit(Orchestrator(dial=args.dial, approved=args.approved,
                          prebuffer_ms=args.prebuffer_ms).run())
