#!/usr/bin/env python3
"""テスト発信オーケストレータ (VM側)。

Pi の pi_bridge.py と単一TCP接続し (既定: Tailscale直結・SSH層なし、
--transport ssh で従来の ssh -R 逆転送)、
Gemini Live セッションと音声を双方向中継する。
発信は --dial --approved 両方指定時のみ1回 (call.pyと対称の承認ガード、
2026-12-20監査)。無指定は接続確認のみで発信しない。
--transport ssh は旧方式・非推奨 (本番は direct)。
"""
import argparse
import json
import math
import os
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gemini_live import (LiveConnectionClosed, RealLiveClient,
                         connect_with_retry, mask_handle,
                         parse_server_message, resample_24k_to_16k)
from relay import OpusCodec, pack_frame, unpack_frame, LEN, FRAME_SAMPLES
from link_direct import connect_direct, PI_HOST
from event_log import EventLog, sanitize
from audio_input import InputProcessor, dither_frame
from conversation_control import (ConversationStageTracker,
                                  FALLBACK_INSTRUCTION,
                                  GreetingFallbackMonitor, NarrationFilter)
from metrics import (JitterEstimator, SecondSeries, StateTransitions,
                     TimingTracker, TurnTracker, append_index,
                     clock_offset, render_summary_markdown)

TYPE_AUDIO = 1
TYPE_CTRL = 10
HERE = os.path.dirname(os.path.abspath(__file__))
NUMBER = "09012345678"
MAX_SECONDS = 300
# 通話中Live再接続の上限。setup実測約1.3秒のため、2回試しても
# 相手を待たせるのは通常数秒。全体で15秒を超えたら諦めて切断する
# (povo通話料30秒単位・無音通話を長引かせない)。
LIVE_RECONNECT_MAX = 2
LIVE_RECONNECT_BUDGET_S = 15.0

PROMPT = """あなたは電話のテスト通話をしているAIアシスタントです。
相手はこのシステムの開発者本人で、音声の往復テストに協力しています。

絶対に守ること:
0. 相手が「もしもし」などと応答するまで、こちらからは一切発話しない。無音のまま待機する。待機中であることや内部の判断を音声で読み上げない。相手の応答が聞き取れなくても、第一声が終わったら挨拶へ進む。
1. 相手の応答が聞こえたら名乗る: 「もしもし、AIアシスタントです。これは電話代行システムのテスト通話です。」
2. 続けて、音声が聞き取りやすいか、遅延は気になるかを短く尋ねる。
3. 相手の返答を聞き、短く自然に応答する。会話は2分以内で切り上げる。
4. 相手が終了を希望したら、または用件が済んだら「ありがとうございました。テストを終了します。」と言って終える。
5. 日本語で、短く丁寧に話す。分からないことは推測で答えない。"""


class EchoMute:
    """AI発話中+テール間、相手音声をLiveへ送らない (エコー自己応答防止)。

    SCO経路ではAI音声が相手側マイク/内部経路で戻り、Liveが自分の声に
    反応する自己応答ループが実通話で確認された。AI音声フレーム送信の
    たびに時刻を記録し、最後の送信から tail 秒間は入力をミュートする。
    代償: AI発話中の相手の割り込み (バージイン) は拾えない。
    """

    def __init__(self, tail=0.4, prebuffer=0.5):
        self.tail = tail
        self.prebuffer = prebuffer  # Pi側プリバッファ分の再生遅延見込み
        self.ai_playout_end = None  # AI音声の再生終了見込み時刻
        self.muted_frames = 0

    def note_ai_audio(self, t):
        # フレームは実時間より速く届くことがあるため、再生終了見込みを
        # フレーム数×20ms で積み上げる
        start = t + self.prebuffer
        if self.ai_playout_end is None or self.ai_playout_end < start:
            self.ai_playout_end = start
        self.ai_playout_end += 0.020

    def should_mute(self, t):
        if self.ai_playout_end is not None and \
                t < self.ai_playout_end + self.tail:
            self.muted_frames += 1
            return True
        return False


class SilenceMonitor:
    """保留・無音の待ち時間上限 (純粋ロジック、モックテスト可能)。

    根拠: 店舗の保留は通常30〜60秒程度で戻る。povo通話料は30秒22円で
    無音のまま待つほど課金され、AUTO-STOPは5分。よって相手無音45秒で
    一度だけ声かけ (nudge)、75秒で丁寧に終了して切断する (hangup)。
    応答前 (呼び出し中・無言応答) は発信から90秒で切断する
    (携帯網の呼び出しは通常60秒前後で留守電/圏外案内に移るため)。
    """

    def __init__(self, nudge_after=45.0, hangup_after=75.0,
                 no_answer_after=90.0):
        self.nudge_after = nudge_after
        self.hangup_after = hangup_after
        self.no_answer_after = no_answer_after
        self.dial_at = None
        self.answered = False
        self.silence_start = None
        self.nudged = False

    def start(self, now):
        self.dial_at = now

    def note_answered(self, now):
        self.answered = True
        self.silence_start = now
        self.nudged = False

    def note_user_speech(self, now):
        if self.answered:
            self.silence_start = now
            self.nudged = False

    def note_ai_turn_done(self, now):
        # AIが言い終えた時点から相手の応答待ちを数える。
        # ただしnudge後のAI発話では数え直さない (無音75秒上限を守る)。
        if self.answered and not self.nudged:
            self.silence_start = now

    def update(self, now):
        if self.dial_at is None:
            return None
        if not self.answered:
            if now - self.dial_at >= self.no_answer_after:
                return "hangup_no_answer"
            return None
        if self.silence_start is None:
            return None
        silent = now - self.silence_start
        if silent >= self.hangup_after:
            return "hangup_silence"
        if silent >= self.nudge_after and not self.nudged:
            self.nudged = True
            return "nudge"
        return None


class ScoSilenceMonitor:
    """SCO無音の早期切断 (純粋ロジック、モックテスト可能)。

    根拠: 成功した4回目は発信1.6秒後にSCOノードが出現し呼出音が
    入った。6回目は残存ノードで呼出音すら入らずRMS 0〜1の完全無音
    のまま26秒続いた。offhook後10秒間、相手RMSピークがほぼ0
    (<20。呼出音・発話・環境音はいずれもこれを大きく超える) で
    ゲートも解放されなければ、SCOリンク不成立とみなして切断する。
    povo通話料は30秒単位なので、10秒で切れば1単位で済む。
    """

    def __init__(self, timeout=10.0, rms_threshold=20.0):
        self.timeout = timeout
        self.rms_threshold = rms_threshold
        self.offhook_at = None
        self.max_rms = 0.0
        self.fired = False

    def start(self, now):
        if self.offhook_at is None:
            self.offhook_at = now

    def note_frame(self, rms):
        if rms > self.max_rms:
            self.max_rms = rms

    def update(self, now, gate_released):
        if self.offhook_at is None or self.fired or gate_released:
            return None
        if self.max_rms >= self.rms_threshold:
            return None  # 呼出音/発話が入っている = SCOは生きている
        if now - self.offhook_at >= self.timeout:
            self.fired = True
            return "sco_silence"
        return None


def write_wav(path, pcm16k):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm16k)


class Orchestrator:
    def __init__(self, dial, transport="direct", prebuffer_ms=500,
                 approved=False, number=NUMBER, prompt=PROMPT,
                 save_prefix="test-call", title="テスト発信記録",
                 job=None):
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
        self.save_prefix = save_prefix
        self.title = title
        self.silence = SilenceMonitor()
        self.sco_silence = ScoSilenceMonitor()
        self.failure_reason = None
        self.transport = transport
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
        self.bridge_ready = threading.Event()
        self.auth_ok = None
        self.precheck = None
        self.enc = OpusCodec(bitrate=16000)
        self.dec = OpusCodec(bitrate=16000)
        self.send_lock = threading.Lock()
        self.seq = 0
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
        self.input_proc = InputProcessor()
        self.ai_batch = []
        self.user_frames = 0
        self.ai_frames = 0
        self.user_rms_peak = 0.0
        self.elog = EventLog(
            os.path.join(HERE, f"{save_prefix}-events.jsonl"), side="vm")
        self.elog.emit("session_start", {
            "dial": dial, "transport": transport,
            "prebuffer_ms": prebuffer_ms,
            "number_last4": number[-4:] if number else None})
        # --- 時間計測・統計 (2026-12-20 計測強化) ---
        self.timing = TimingTracker()
        self.timing.mark("session_start", 0.0)
        self.user_arrival = JitterEstimator()
        self.ai_send_stats = JitterEstimator()
        self.rms_gain_series = SecondSeries()
        self.turn_tracker = TurnTracker()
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
        self.live_disconnects = []
        self.live_usage = None
        self._live_audio_buffer = []  # 再接続中の相手音声 (上限付き)
        self.bridge_bytes_sent = 0
        self.bridge_bytes_recv = 0

    def now(self):
        return time.monotonic() - self.t0

    def log(self, kind, detail=""):
        t = self.now()
        detail = sanitize(str(detail))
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

    def send(self, ftype, payload):
        ts = int(self.now() * 1000)
        frame = pack_frame(self.seq, ts, payload, ftype)
        with self.send_lock:
            self.conn.sendall(LEN.pack(len(frame)) + frame)
            self.bridge_bytes_sent += LEN.size + len(frame)
            self.seq += 1

    def send_ctrl(self, obj):
        self.send(TYPE_CTRL, json.dumps(obj).encode())

    def send_hangup(self):
        self.timing.mark("hangup_sent", self.now())
        self.send_ctrl({"cmd": "hangup"})

    def send_ping(self):
        """VM/Pi時計ずれ推定用ping (pongでclock_syncを記録)。"""
        try:
            self.send_ctrl({"cmd": "ping", "vm_send_wall": time.time()})
        except Exception as e:
            self.log("ping_error", e)

    def send_batch(self, payloads):
        self.ai_send_stats.note_batch(self.now())
        blob = b""
        for payload in payloads:
            ts = int(self.now() * 1000)
            frame = pack_frame(self.seq, ts, payload, TYPE_AUDIO)
            blob += LEN.pack(len(frame)) + frame
            self.seq += 1
        with self.send_lock:
            self.conn.sendall(blob)
            self.bridge_bytes_sent += len(blob)

    # ---- Pi -> VM ----
    def pi_recv_loop(self):
        buf = b""
        while True:
            while len(buf) < LEN.size:
                chunk = self.conn.recv(65536)
                if not chunk:
                    self.log("pi_link_closed")
                    self.call_ended.set()
                    return
                buf += chunk
            (flen,) = LEN.unpack(buf[:LEN.size])
            while len(buf) < LEN.size + flen:
                chunk = self.conn.recv(65536)
                if not chunk:
                    self.log("pi_link_closed")
                    self.call_ended.set()
                    return
                buf += chunk
            data, buf = buf[LEN.size:LEN.size + flen], buf[LEN.size + flen:]
            self.bridge_bytes_recv += LEN.size + flen
            try:
                ftype, seq, ts, payload = unpack_frame(data)
            except ValueError:
                continue
            if ftype == TYPE_AUDIO:
                pcm = self.dec.decode(payload)
                self.user_frames += 1
                t_now = self.now()
                # フレーム到着統計: 間隔・ジッタ・欠落・バッチ到着
                if self._last_user_batch_t is None or \
                        t_now - self._last_user_batch_t > 0.010:
                    self.user_arrival.note_batch(t_now)
                self._last_user_batch_t = t_now
                self.user_arrival.note_frame(t_now, seq=seq)
                n = len(pcm) // 2
                rms = 0.0
                if n:
                    s = struct.unpack(f"<{n}h", pcm[:n * 2])
                    rms = math.sqrt(sum(x * x for x in s) / n)
                    self.user_rms_peak = max(self.user_rms_peak, rms)
                    self.sco_silence.note_frame(rms)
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
                    if self.live is None:
                        # Live再接続中: 相手音声を上限付きで保持し、
                        # 再接続後にまとめて送る (第一声・回答を落とさない)
                        if self.live_reconnecting and \
                                len(self._live_audio_buffer) < 750:
                            self._live_audio_buffer.append(out_pcm)
                        continue
                    try:
                        self.live.send_audio(out_pcm)
                    except Exception as e:
                        if not self._live_send_error_logged:
                            self._live_send_error_logged = True
                            self.log("live_send_error", e)
                        if self.dial_requested:
                            self._on_live_disconnect(
                                f"send_error: {e}",
                                getattr(self.live, "close_info", None))
                        break
            elif ftype == TYPE_CTRL:
                self.on_ctrl(json.loads(payload.decode()))

    def release_gate(self, why):
        if not self.gate_released:
            self.gate_released = True
            self.timing.mark("gate_released", self.now())
            # 文字起こし経由で解放された場合も入力側ゲートを開ける
            self.input_proc.gate_released = True
            self.silence.note_answered(self.now())
            self.greeting_fallback.note_gate_released(self.now())
            if self.stage_tracker.note_gate_released(self.now()):
                self.log("conversation_stage", self.stage_tracker.stage)
            self.log("gate_released", why)

    def _note_user_energy(self, pcm):
        n = len(pcm) // 2
        if not n:
            return
        samples = struct.unpack(f"<{n}h", pcm[:n * 2])
        rms = math.sqrt(sum(x * x for x in samples) / n)
        if rms > 800:
            self.silence.note_user_speech(self.now())
            self.greeting_fallback.note_user_speech(self.now())

    def on_ctrl(self, obj):
        # pongは計測専用。詳細はclock_syncイベントに集約しctrlログは省く
        if obj.get("event") == "pong":
            self.clock_sync = clock_offset(
                obj["vm_send_wall"], obj["pi_recv_wall"],
                obj["pi_send_wall"], time.time())
            self.elog.emit("clock_sync", self.clock_sync)
            self.log("clock_sync", self.clock_sync)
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
                self.timing.mark("sco_nodes_first", self.now())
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

    def _live_lost(self, why):
        """再接続も尽きた場合に切断して報告する (無音通話を残さない)。"""
        if self.call_ended.is_set():
            return
        if not self.failure_reason:
            self.failure_reason = f"live_lost:{why}"[:200]
        self.log("live_lost_hangup", why)
        try:
            self.send_hangup()
        except Exception as e:
            self.log("hangup_send_error", e)
        self.call_ended.set()

    def _on_live_disconnect(self, why, close_info):
        """通話中Live切断: 記録し、再接続を試みる (上限・予算付き)。

        sessionResumption handleがあれば文脈引き継ぎで再開、無ければ
        新規接続+会話要約テキストで引き継ぐ。相手を待たせる上限は
        LIVE_RECONNECT_BUDGET_S。再接続中は相手音声をバッファする。
        """
        if self.call_ended.is_set() or self.live_reconnecting:
            return
        old = self.live
        handle = getattr(old, "resumption_handle", None)
        record = {"t_s": round(self.now(), 2), "why": str(why)[:200],
                  "close_info": close_info,
                  "handle": mask_handle(handle),
                  "stage": self.stage_tracker.stage}
        self.live_disconnects.append(record)
        self.elog.emit("live_disconnected", record)
        self.log("live_disconnected", record)
        self.live = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        if self.live_reconnects >= LIVE_RECONNECT_MAX:
            self._live_lost(f"reconnect_exhausted: {why}")
            return
        self.live_reconnecting = True
        threading.Thread(target=self._live_reconnect,
                         args=(handle,), daemon=True).start()

    def _live_reconnect(self, handle):
        started = self.now()
        try:
            for attempt in range(1, LIVE_RECONNECT_MAX + 1):
                if self.call_ended.is_set():
                    return
                if self.now() - started > LIVE_RECONNECT_BUDGET_S:
                    break
                self.live_reconnects += 1
                client = RealLiveClient(self.live_job,
                                        resumption_handle=handle)
                try:
                    client.connect(timeout=10)
                except Exception as e:
                    self.log("live_reconnect_failed",
                             f"attempt {attempt} handle="
                             f"{mask_handle(handle)}: {e}")
                    try:
                        client.close()
                    except Exception:
                        pass
                    if handle:
                        handle = None  # 次は新規接続+文脈引き継ぎ
                    continue
                self.live = client
                self._live_send_error_logged = False
                self.log("live_reconnected",
                         f"attempt {attempt} resumed={bool(handle)} "
                         f"wait_s={self.now() - started:.1f}")
                self.elog.emit("live_reconnected", {
                    "attempt": attempt, "resumed": bool(handle),
                    "wait_s": round(self.now() - started, 2)})
                # 再接続中の相手音声を先に流す
                buffered, self._live_audio_buffer = \
                    self._live_audio_buffer, []
                for pcm in buffered:
                    try:
                        client.send_audio(pcm)
                    except Exception:
                        break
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
                        client.send_client_turn(
                            "接続が回復しました。先ほどの発話の続きから"
                            "自然に再開してください。最初から名乗り直さ"
                            "ないでください。")
                    else:
                        client.send_client_turn(self._context_handoff_text())
                except Exception as e:
                    self.log("live_reconnect_context_error", e)
                threading.Thread(target=self.live_recv_loop,
                                 daemon=True).start()
                return
            self._live_lost("reconnect_failed")
        finally:
            self.live_reconnecting = False

    def _context_handoff_text(self):
        lines = [f"{who}: {text}" for _t, who, text in self.transcripts]
        convo = "\n".join(lines) if lines else "(まだ会話なし)"
        return ("接続が切れたため再接続しました。これまでの会話:\n"
                f"{convo}\n"
                "台本の続きから自然に再開してください。必要なら"
                "「失礼しました」と一言添えて用件を続けてください。"
                "最初から名乗り直さないでください。")

    def _play_ai_pcm(self, pcm16):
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
            self.turn_tracker.note_ai_frame(self.now())
            self.ai_send_stats.note_frame(self.now())
            self.ai_frames += 1
            self.ai_batch.append(self.enc.encode(frame))
            if len(self.ai_batch) >= 5:
                try:
                    self.send_batch(self.ai_batch)
                except Exception as e:
                    self.log("pi_send_error", e)
                    return False
                self.ai_batch = []
        return True

    def _flush_ai_batch(self):
        if self.ai_batch:
            try:
                self.send_batch(self.ai_batch)
            except Exception as e:
                self.log("pi_send_error", e)
                return False
            self.ai_batch = []
        return True

    # ---- Live -> Pi ----
    def live_recv_loop(self):
        while not self.call_ended.is_set():
            try:
                msg = self.live.recv_json(timeout=2)
            except (socket.timeout, TimeoutError):
                continue
            except Exception as e:
                close = getattr(e, "close_info", None) or \
                    getattr(self.live, "close_info", None)
                if self.dial_requested:
                    self._on_live_disconnect(f"recv_error: {e}", close)
                else:
                    self.log("live_recv_error", f"{e} close={close}")
                return
            if msg is None:
                close = getattr(self.live, "close_info", None)
                if self.dial_requested:
                    self._on_live_disconnect(f"closed: {close}", close)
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
            unknown = [k for k in msg.keys() if k not in (
                "serverContent", "setupComplete", "goAway",
                "sessionResumptionUpdate", "toolCall",
                "toolCallCancellation", "usageMetadata")]
            if unknown:
                self.elog.emit("live_unknown_event",
                               {"kinds": unknown,
                                "detail": sanitize(str(msg))[:500]})
            pcm24, transcript, done = parse_server_message(msg)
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

    def run(self):
        try:
            return self._run()
        except Exception as e:
            self.log("orchestrator_error", f"{type(e).__name__}: {e}")
            if not self.failure_reason:
                self.failure_reason = f"orchestrator_error:{type(e).__name__}"
            return 1
        finally:
            self.write_summary()

    def _run(self):
        if self.transport == "direct":
            # bridgeはPi上のsystemd user service常駐 (SSHセッション独立)。
            # tokenだけSSHで取得し (ログに出さない)、音声は直結TCP。
            # 旧方式 (SSH前景でbridge起動) はSSH切断SIGHUPでbridgeが
            # 死ぬ事故があったため廃止 (2026-12-20)。
            ssh = None
            r = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=20",
                 "-i", os.path.expanduser("~/.ssh/id_ed25519"),
                 # sshはpasswd側ホームのknown_hostsを見るため明示
                 # (実行ユーザとHOMEがずれるとホストキー照合に失敗する)
                 "-o", "UserKnownHostsFile="
                 + os.path.expanduser("~/.ssh/known_hosts"),
                 f"{os.environ.get('MUSEPHONE_PI_USER', 'pi-user')}@{PI_HOST}",
                 "cat ~/.config/musephone/token"],
                capture_output=True, text=True, timeout=60)
            token = r.stdout.strip()
            self.timing.mark("cred_fetched", self.now())
            if r.returncode != 0 or not token:
                self.log("token_fetch_failed", r.returncode)
                return 1
            self.log("waiting_bridge_direct")
            last_err = None
            for _ in range(15):
                try:
                    self.conn = connect_direct(PI_HOST, 19001, timeout=15)
                    break
                except Exception as e:
                    last_err = e
                    time.sleep(2)
            else:
                self.log("direct_connect_failed", last_err)
                return 1
            self.timing.mark("bridge_connected", self.now())
            self.log("bridge_connected_direct")
        else:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 19001))
            srv.listen(1)
            srv.settimeout(120)
            ssh = subprocess.Popen(
                ["ssh", "-o", "ConnectTimeout=20",
                 "-i", os.path.expanduser("~/.ssh/id_ed25519"),
                 # sshはpasswd側ホームのknown_hostsを見るため明示
                 # (実行ユーザとHOMEがずれるとホストキー照合に失敗する)
                 "-o", "UserKnownHostsFile="
                 + os.path.expanduser("~/.ssh/known_hosts"),
                 "-R", "19001:127.0.0.1:19001",
                 f"{os.environ.get('MUSEPHONE_PI_USER', 'pi-user')}@{PI_HOST}",
                 # 旧方式・非推奨: SSH認証済み経路のため無認証を明示許可
                 "cd ~/musephone-call && python3 pi_bridge.py "
                 f"--allow-no-auth --prebuffer-ms {self.prebuffer_ms}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            threading.Thread(target=self._ssh_log, args=(ssh,),
                             daemon=True).start()
            self.log("waiting_bridge_ssh")
            self.conn, _ = srv.accept()
            self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.timing.mark("bridge_connected", self.now())
            self.log("bridge_connected_ssh")
            token = None
        threading.Thread(target=self.pi_recv_loop, daemon=True).start()
        if token:
            self.send_ctrl({"cmd": "auth", "token": token})
            for _ in range(60):
                if self.auth_ok is not None:
                    break
                time.sleep(0.5)
            self.log("auth_result", self.auth_ok)
            if not self.auth_ok:
                if ssh: ssh.terminate()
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
            if ssh: ssh.terminate()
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
            if ssh: ssh.terminate()
            return 1
        self.live = live
        self.timing.mark("live_setup_end", self.now())
        self.log("live_setup_complete", f"{time.monotonic() - t:.2f}s")
        threading.Thread(target=self.live_recv_loop, daemon=True).start()
        self.silence.start(self.now())
        self.dial_requested = True
        self.timing.mark("dial_requested", self.now())
        self.send_ctrl({"cmd": "dial", "number": self.number,
                        "approved": True})
        self.log("dial_requested", self.number[-4:])
        deadline = self.now() + MAX_SECONDS + 60
        while not self.call_ended.is_set() and self.now() < deadline:
            if self.offhook_at is not None and \
                    self.now() - self.offhook_at > MAX_SECONDS:
                self.log("auto_stop_hangup")
                self.send_hangup()
                break
            if self.sco_silence.update(self.now(), self.gate_released):
                self.failure_reason = "sco_silence"
                self.log("sco_silence_hangup",
                         f"max_rms={self.sco_silence.max_rms:.0f}")
                self.send_hangup()
                break
            # 待機ナレーション判定のタイムアウト解放 (fail-open)
            for out in self.narration_filter.update(self.now()):
                self._play_ai_pcm(out)
            # 名乗り認識失敗で止まっていたら挨拶へ進ませる
            if self.greeting_fallback.update(self.now()):
                self.log("fallback_greeting",
                         f"fire {self.greeting_fallback.fires}")
                try:
                    self.live.send_client_turn(FALLBACK_INSTRUCTION)
                except Exception as e:
                    self.log("fallback_greeting_error", e)
            action = self.silence.update(self.now())
            if action == "nudge":
                self.log("silence_nudge")
                try:
                    self.live.send_client_turn(
                        "相手が45秒無音です。「お電話口でお待ちして"
                        "おります」と短く一度だけ声をかけてください。")
                except Exception as e:
                    self.log("nudge_error", e)
            elif action:
                self.log(action)
                self.send_hangup()
                break
            time.sleep(0.5)
        self.call_ended.wait(timeout=15)
        time.sleep(2)  # 最後の音声・文字起こしを拾う
        try:
            self.send_ctrl({"cmd": "stop"})
        except Exception:
            pass
        if self.live:
            self.live.close()
        time.sleep(2)
        if ssh: ssh.terminate()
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

    def _ssh_log(self, ssh):
        for line in ssh.stdout:
            print("PI:", line.rstrip(), flush=True)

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
        self.timing.mark("session_end", self.now(), overwrite=True)
        return sanitize({
            "session": self.elog.session,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "kind": "dial" if self.dial else "dry_run",
            "save_prefix": self.save_prefix,
            "dial": self.dial,
            "number_last4": self.number[-4:] if self.number else None,
            "conversation_established": self.conversation_established(),
            "failure_reason": self.failure_reason,
            "timing": self.timing.summary(),
            "bt_reset": self.bt_reset_info,
            "clock_sync": self.clock_sync,
            "turns": self.turn_tracker.summary(),
            "user_frame_arrival": self.user_arrival.summary(),
            "ai_frame_send": self.ai_send_stats.summary(),
            "rms_gain_series_1s": self.rms_gain_series.summary(),
            "echo_mute": self.echo_mute_state.summary(now=self.now()),
            "echo_muted_frames": self.echo_mute.muted_frames,
            "gate_discarded_bytes": self.gate_discarded,
            "narration_filter": self.narration_filter.stats(),
            "fallback_greeting_fires": self.greeting_fallback.fires,
            "input": self.input_proc.stats(),
            "live_events": dict(self.live_event_counts),
            "live_usage": self.live_usage,
            "live_reconnects": self.live_reconnects,
            "live_disconnects": self.live_disconnects,
            "conversation_stage": self.stage_tracker.summary(),
            "purpose_completed": self.purpose_completed(),
            "bridge_bytes_sent": self.bridge_bytes_sent,
            "bridge_bytes_recv": self.bridge_bytes_recv,
            "echo_correlation": self._echo_correlation(),
            "pi_metrics": self.pi_metrics,
            "errors": self.errors,
            "user_frames": self.user_frames,
            "ai_frames": self.ai_frames,
        })

    def write_summary(self):
        """計測サマリ (JSON+Markdown表) と比較用インデックスを書く。

        dry-run・早期失敗でも必ず残す (run()のfinallyから呼ぶ)。
        """
        if self._summary_written:
            return
        self._summary_written = True
        try:
            summary = self.build_summary()
            stamp = self.elog.session
            for name in (f"{self.save_prefix}-summary-{stamp}",
                         f"{self.save_prefix}-summary"):
                with open(os.path.join(HERE, f"{name}.json"), "w") as f:
                    json.dump(summary, f, ensure_ascii=False, indent=1)
                with open(os.path.join(HERE, f"{name}.md"), "w") as f:
                    f.write(render_summary_markdown(summary))
            append_index(os.path.join(HERE, "sessions-index.jsonl"),
                         summary)
            self.elog.emit("summary_written", {
                "durations_s": summary["timing"]["durations_s"]})
            print(f"[summary] {self.save_prefix}-summary-{stamp}.md / "
                  f"sessions-index.jsonl", flush=True)
        except Exception as e:
            print(f"[summary] write failed: {e}", flush=True)
        finally:
            self.elog.close()

    def _echo_correlation(self):
        """相手録音にAI音声の戻りが混入していないかの相関 (要約用)。

        AI初回音声以降の相手音声とAI音声を、遅延-0.5〜2.0秒で
        相関を取り最大値を返す。job=6実測は最大0.06で混入なし。
        """
        if self.first_ai_at is None or not self.ai_pcm or \
                not self.user_pcm:
            return None
        try:
            def ds(pcm):
                n = len(pcm) // 2
                s = struct.unpack(f"<{n}h", pcm[:n * 2])
                return [sum(s[i:i + 4]) / 4
                        for i in range(0, len(s) - 3, 4)]
            user, ai = ds(bytes(self.user_pcm)), ds(bytes(self.ai_pcm))
            # 相手録音の開始はrecorder_started相当。first_ai_atとの
            # 差を概算オフセットとし、前後を走査する。
            rec_t = self.timing.marks.get("recorder_started", 0.0)
            base = int((self.first_ai_at - rec_t) * 4000)
            ai_energy = math.sqrt(sum(y * y for y in ai)) or 1.0
            best, best_lag = 0.0, None
            for lag_ms in range(-500, 2001, 50):
                start = base + int(lag_ms / 1000 * 4000)
                seg = user[start:start + len(ai)]
                if len(seg) < len(ai) // 2:
                    continue
                den = math.sqrt(sum(x * x for x in seg)) * ai_energy
                if not den:
                    continue
                corr = sum(x * y for x, y in zip(seg, ai)) / den
                if corr > best:
                    best, best_lag = corr, lag_ms
            return {"max_corr": round(best, 3), "lag_ms": best_lag}
        except Exception:
            return None

    def save(self):
        self.timing.mark("save_start", self.now())
        write_wav(os.path.join(HERE, f"{self.save_prefix}-user.wav"),
                  bytes(self.user_pcm))
        write_wav(os.path.join(HERE, f"{self.save_prefix}-ai.wav"),
                  bytes(self.ai_pcm))
        lines = [f"# {self.title}", "",
                 f"- 宛先: 末尾{self.number[-4:]}",
                 f"- offhook: {self.offhook_at}",
                 f"- 相手発話検出: {self.answered_speech_at}",
                 f"- AI初回音声: {self.first_ai_at}",
                 f"- ゲート破棄: {self.gate_discarded} bytes",
                 f"- ゲート解放: {self.gate_released}",
                 f"- 会話成立: {self.conversation_established()}",
                 f"- 失敗理由: {self.failure_reason}",
                 f"- 相手音声: {len(self.user_pcm) / 32000:.1f}秒 / "
                 f"AI音声: {len(self.ai_pcm) / 32000:.1f}秒", "",
                 "## 文字起こし"]
        for t, who, text in self.transcripts:
            lines.append(f"- [{t:7.2f}s] {who}: {text}")
        lines += ["", "## イベント"]
        for t, kind, detail in self.events:
            lines.append(f"- [{t:7.2f}s] {kind} {detail}")
        with open(os.path.join(HERE, f"{self.save_prefix}-transcript.md"),
                  "w") as f:
            f.write("\n".join(lines) + "\n")
        self.timing.mark("save_end", self.now())
        self.log("saved", f"{self.save_prefix}-user.wav / "
                           f"{self.save_prefix}-ai.wav / "
                           f"{self.save_prefix}-transcript.md")
        self.elog.emit("session_end", {
            "user_frames": self.user_frames, "ai_frames": self.ai_frames,
            "offhook_at": self.offhook_at,
            "first_ai_at": self.first_ai_at,
            "gate_discarded": self.gate_discarded,
            "durations_s": self.timing.durations()})
        # elogはwrite_summary (run finally) の後で閉じるためここでは閉じない


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dial", action="store_true",
                    help="実際に発信する (1回のみ)。--approved必須。"
                         "無指定は接続確認のみ")
    ap.add_argument("--approved", action="store_true",
                    help="本人が発信を承認済みであることの明示 "
                         "(--dial時に必須)")
    ap.add_argument("--transport", choices=["direct", "ssh"],
                    default="direct",
                    help="direct=Tailscale直結(SSH層なし・本番) / "
                         "ssh=従来逆転送 (旧方式・非推奨)")
    ap.add_argument("--prebuffer-ms", type=int, default=500)
    args = ap.parse_args()
    if args.dial and not args.approved:
        ap.error("--dial には --approved が必須 "
                 "(本人の発信前承認なしに発信しない)")
    sys.exit(Orchestrator(dial=args.dial, approved=args.approved,
                          transport=args.transport,
                          prebuffer_ms=args.prebuffer_ms).run())
