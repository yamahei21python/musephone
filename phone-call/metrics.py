#!/usr/bin/env python3
"""時間計測・統計集計 (VM/Pi共通、2026-12-20 計測強化)。

目的: セッション各段階の所要時間、フレーム到着ジッタ、RMS/ゲイン推移、
ターンごとの応答遅延を自動集計し、人間可読表+JSONのサマリと
セッション横断比較用インデックス (sessions-index.jsonl) を残す。

肥大防止: 分布は上限付き保持 (超過分は間引き)、推移は1秒バケット集計、
イベント種別はカウント集計。秘密・電話番号はここでは扱わない
(呼び出し側で sanitize 済みの値だけ渡す)。
"""
import json
import math
import os

from dsp import FRAME_DURATION_S


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


class Distribution:
    """上限付きサンプル保持の分布統計 (ms等の数値列)。"""

    def __init__(self, cap=20000):
        self.cap = cap
        self.vals = []
        self.count = 0
        self._stride = 1

    def add(self, v):
        if v is None or (isinstance(v, float) and not math.isfinite(v)):
            return
        self.count += 1
        if self.count % self._stride == 0:
            self.vals.append(float(v))
        if len(self.vals) >= self.cap:
            # 間引いて保持上限を守る (分布形状は概ね維持)
            self.vals = self.vals[::2]
            self._stride *= 2

    def summary(self, ndigits=1):
        if not self.vals:
            return {"count": self.count}
        s = sorted(self.vals)
        def r(x):
            return round(x, ndigits) if x is not None else None
        return {
            "count": self.count,
            "mean": r(sum(s) / len(s)),
            "p50": r(_percentile(s, 0.50)),
            "p95": r(_percentile(s, 0.95)),
            "p99": r(_percentile(s, 0.99)),
            "min": r(s[0]),
            "max": r(s[-1]),
        }


class JitterEstimator:
    """RFC3550式ジッタ推定 + 到着間隔分布 + 途切れ (gap) 検出。

    nominal_ms: フレーム公称間隔 (20ms)。gap_threshold_ms超の到着間隔を
    途切れとして数える (バッチ到着ではフレーム単位間隔が0に寄るため、
    バッチ間隔も別途記録する)。
    """

    def __init__(self, nominal_ms=20.0, gap_threshold_ms=60.0):
        self.nominal_ms = nominal_ms
        self.gap_threshold_ms = gap_threshold_ms
        self.intervals = Distribution()
        self.batch_intervals = Distribution()
        self.jitter_ms = 0.0
        self.gaps = 0
        self.max_gap_ms = 0.0
        self.frames = 0
        self.batches = 0
        self.seq_missing = 0
        self.seq_out_of_order = 0
        self._last_t = None
        self._last_batch_t = None
        self._last_seq = None

    def note_frame(self, t, seq=None):
        """t: monotonic秒。seq指定時は欠落・順序逆転も数える。"""
        self.frames += 1
        if seq is not None:
            if self._last_seq is not None:
                if seq > self._last_seq + 1:
                    self.seq_missing += seq - self._last_seq - 1
                elif seq <= self._last_seq:
                    self.seq_out_of_order += 1
            self._last_seq = seq
        if self._last_t is not None:
            interval_ms = (t - self._last_t) * 1000.0
            self.intervals.add(interval_ms)
            d = abs(interval_ms - self.nominal_ms)
            self.jitter_ms += (d - self.jitter_ms) / 16.0
            if interval_ms > self.gap_threshold_ms:
                self.gaps += 1
                self.max_gap_ms = max(self.max_gap_ms, interval_ms)
        self._last_t = t

    def note_batch(self, t):
        """バッチ (複数フレーム連結送信) の到着。"""
        self.batches += 1
        if self._last_batch_t is not None:
            self.batch_intervals.add((t - self._last_batch_t) * 1000.0)
        self._last_batch_t = t

    def summary(self):
        return {
            "frames": self.frames,
            "batches": self.batches,
            "interval_ms": self.intervals.summary(),
            "batch_interval_ms": self.batch_intervals.summary(),
            "jitter_ms": round(self.jitter_ms, 2),
            "gaps_over_60ms": self.gaps,
            "max_gap_ms": round(self.max_gap_ms, 1),
            "seq_missing": self.seq_missing,
            "seq_out_of_order": self.seq_out_of_order,
        }


class SecondSeries:
    """RMS/ゲイン等の1秒バケット推移 (上限バケット数で肥大防止)。"""

    def __init__(self, max_buckets=900):
        self.max_buckets = max_buckets
        self.buckets = {}

    def add(self, t, rms=None, gain=None):
        b = int(t)
        if b not in self.buckets:
            if len(self.buckets) >= self.max_buckets:
                return
            self.buckets[b] = {"t": b, "n": 0, "rms_n": 0, "rms_sum": 0.0,
                               "rms_max": 0.0, "gain_min": None,
                               "gain_max": None, "gain_last": None}
        bk = self.buckets[b]
        bk["n"] += 1
        if rms is not None:
            bk["rms_n"] += 1
            bk["rms_sum"] += rms
            bk["rms_max"] = max(bk["rms_max"], rms)
        if gain is not None:
            bk["gain_min"] = gain if bk["gain_min"] is None \
                else min(bk["gain_min"], gain)
            bk["gain_max"] = gain if bk["gain_max"] is None \
                else max(bk["gain_max"], gain)
            bk["gain_last"] = gain

    def summary(self):
        out = []
        for b in sorted(self.buckets):
            bk = self.buckets[b]
            # rms_mean は RMS を観測したサンプルだけで平均する
            rms_n = bk.get("rms_n", 0)
            out.append({
                "t": bk["t"], "n": bk["n"],
                "rms_mean": (round(bk["rms_sum"] / rms_n)
                             if rms_n else None),
                "rms_max": round(bk["rms_max"]) if rms_n else None,
                "gain_min": bk["gain_min"], "gain_max": bk["gain_max"],
                "gain_last": bk["gain_last"],
            })
        return out


class TimingTracker:
    """段階マークと所要時間集計。tはセッション相対秒。"""

    # (表示名, 開始マーク, 終了マーク)
    SPANS = [
        ("cred_fetch", "session_start", "cred_fetched"),
        ("bridge_connect", "cred_fetched", "bridge_connected"),
        ("login", "bridge_connected", "login_ok"),
        ("precheck_total", "precheck_start", "precheck_end"),
        ("live_setup", "live_setup_start", "live_setup_end"),
        ("dial_to_offhook", "dial_requested", "offhook"),
        ("offhook_to_sco_nodes", "offhook", "sco_nodes_first"),
        ("offhook_to_recorder", "offhook", "recorder_started"),
        ("offhook_to_player", "offhook", "player_started"),
        ("offhook_to_gate", "offhook", "gate_released"),
        ("gate_to_first_ai", "gate_released", "first_ai_audio"),
        ("dial_to_first_ai", "dial_requested", "first_ai_audio"),
        ("call_duration", "offhook", "call_idle"),
        ("hangup_to_idle", "hangup_sent", "call_idle"),
        ("idle_to_bridge_end", "call_idle", "bridge_end"),
        ("save", "save_start", "save_end"),
        ("total", "session_start", "session_end"),
    ]

    def __init__(self):
        self.marks = {}

    def mark(self, name, t, overwrite=False):
        if overwrite or name not in self.marks:
            self.marks[name] = round(float(t), 3)
        return self.marks[name]

    def durations(self):
        out = {}
        for label, a, b in self.SPANS:
            if a in self.marks and b in self.marks:
                out[label] = round(self.marks[b] - self.marks[a], 3)
        return out

    def summary(self):
        return {"marks_s": dict(self.marks),
                "durations_s": self.durations()}


class TurnTracker:
    """相手発話→AI応答のターン計測。

    相手発話はエネルギー (RMS閾値) ベースの近似。発話終了は
    最後に閾値を超えた時刻。AIターンは音声フレーム到着で数える。
    """

    def __init__(self, speech_rms=800.0, end_silence_s=0.5):
        self.speech_rms = speech_rms
        self.end_silence_s = end_silence_s
        self.turns = []
        self._user_start = None
        self._user_last = None
        self._ai_start = None
        self._ai_last = None
        self._ai_frames = 0
        self._pending_user = None  # (start, end) AI応答待ち

    def note_user_frame(self, t, rms):
        if rms > self.speech_rms:
            if self._user_start is None:
                self._user_start = t
            self._user_last = t
        elif self._user_start is not None and \
                t - self._user_last >= self.end_silence_s:
            self._close_user()

    def _close_user(self):
        if self._user_start is not None:
            self._pending_user = (self._user_start, self._user_last)
            self._user_start = None
            self._user_last = None

    def note_ai_frame(self, t):
        if self._ai_start is None:
            self._ai_start = t
            self._ai_frames = 0
            # AIが喋り始めたら相手発話は終わっているとみなす
            self._close_user()
        self._ai_last = t
        self._ai_frames += 1

    def note_turn_complete(self, t):
        self._close_user()
        if self._ai_start is not None:
            turn = {
                "ai_start_s": round(self._ai_start, 3),
                "ai_end_s": round(self._ai_last, 3),
                "ai_audio_s": round(self._ai_frames * FRAME_DURATION_S, 3),
                "turn_complete_s": round(t, 3),
            }
            if self._pending_user:
                us, ue = self._pending_user
                turn["user_start_s"] = round(us, 3)
                turn["user_end_s"] = round(ue, 3)
                turn["user_speech_s"] = round(ue - us, 3)
                turn["response_latency_s"] = round(self._ai_start - ue, 3)
                self._pending_user = None
            self.turns.append(turn)
            self._ai_start = None
            self._ai_last = None
            self._ai_frames = 0

    def summary(self):
        lat = Distribution()
        for turn in self.turns:
            if "response_latency_s" in turn:
                lat.add(turn["response_latency_s"] * 1000.0)
        return {"turns": self.turns,
                "response_latency_ms": lat.summary()}


class StateTransitions:
    """EchoMute等のON/OFF遷移と合計時間。"""

    def __init__(self, cap=500):
        self.cap = cap
        self.state = False
        self.since = None
        self.transitions = []
        self.total_on_s = 0.0
        self.on_count = 0

    def note(self, t, on):
        """遷移したら True。"""
        if on == self.state:
            return False
        if on:
            self.since = t
            self.on_count += 1
        else:
            if self.since is not None:
                self.total_on_s += t - self.since
            self.since = None
        self.state = on
        if len(self.transitions) < self.cap:
            self.transitions.append({"t_s": round(t, 3), "on": bool(on)})
        return True

    def summary(self, now=None):
        total = self.total_on_s
        if self.state and self.since is not None and now is not None:
            total += now - self.since
        return {"on_count": self.on_count,
                "total_on_s": round(total, 3),
                "transitions": self.transitions}


def clock_offset(vm_send_wall, pi_recv_wall, pi_send_wall, vm_recv_wall):
    """NTP式の時計ずれ推定。offset = Pi時計 - VM時計 (秒)。"""
    rtt = (vm_recv_wall - vm_send_wall) - (pi_send_wall - pi_recv_wall)
    offset = ((pi_recv_wall - vm_send_wall)
              + (pi_send_wall - vm_recv_wall)) / 2.0
    return {"rtt_s": round(rtt, 4), "offset_pi_minus_vm_s": round(offset, 4)}


def render_summary_markdown(summary):
    """サマリdict -> 人間可読Markdown表。"""
    lines = [f"# 計測サマリ {summary.get('session', '')}", ""]
    lines.append(f"- 種別: {summary.get('kind')} / モード: "
                 f"{summary.get('mode')} / prefix: "
                 f"{summary.get('save_prefix')}")
    lines.append(f"- 発信: {summary.get('dial')} / 会話成立: "
                 f"{summary.get('conversation_established')} / "
                 f"失敗理由: {summary.get('failure_reason')}")
    cs = summary.get("clock_sync") or {}
    if cs:
        lines.append(f"- 時計ずれ (Pi-VM): {cs.get('offset_pi_minus_vm_s')}s "
                     f"/ RTT: {cs.get('rtt_s')}s")
    lines += ["", "## 段階別所要時間", "", "| 段階 | 秒 |", "|---|---:|"]
    for k, v in (summary.get("timing", {}).get("durations_s") or {}).items():
        lines.append(f"| {k} | {v} |")
    bt = summary.get("bt_reset") or {}
    if bt:
        lines.append(f"| bt_reset (Pi報告) | {bt.get('duration_s')} |")
    lines += ["", "## マーク (セッション相対秒)", "",
              "| マーク | t |", "|---|---:|"]
    for k, v in (summary.get("timing", {}).get("marks_s") or {}).items():
        lines.append(f"| {k} | {v} |")
    lines += ["", "## ターン", "",
              "| # | 相手発話 | AI開始 | 応答遅延s | AI音声s |",
              "|---:|---|---:|---:|---:|"]
    for i, turn in enumerate(summary.get("turns", {}).get("turns", []), 1):
        user = ""
        if "user_start_s" in turn:
            user = f"{turn['user_start_s']}〜{turn['user_end_s']}"
        lines.append(f"| {i} | {user} | {turn.get('ai_start_s')} | "
                     f"{turn.get('response_latency_s')} | "
                     f"{turn.get('ai_audio_s')} |")
    lines += ["", "## フレーム統計", ""]
    for name in ("user_frame_arrival", "ai_frame_send"):
        st = summary.get(name) or {}
        if st:
            lines.append(f"- {name}: frames={st.get('frames')} "
                         f"jitter_ms={st.get('jitter_ms')} "
                         f"gaps>60ms={st.get('gaps_over_60ms')} "
                         f"max_gap_ms={st.get('max_gap_ms')} "
                         f"interval={st.get('interval_ms')} "
                         f"batch_interval={st.get('batch_interval_ms')}")
    stage = summary.get("conversation_stage") or {}
    if stage:
        lines += ["", f"## 会話段階: {stage.get('stage')} / "
                      f"目的完了: {summary.get('purpose_completed')} / "
                      f"遷移: {stage.get('transitions')}"]
    if summary.get("live_disconnects") or summary.get("live_reconnects"):
        lines += ["", f"## Live切断/再接続: "
                      f"disconnects={summary.get('live_disconnects')} "
                      f"reconnects={summary.get('live_reconnects')}"]
    if summary.get("live_usage"):
        lines += ["", f"## Live使用量: "
                      f"{json.dumps(summary['live_usage'], ensure_ascii=False)}"]
    if summary.get("echo_correlation"):
        lines += ["", f"## エコー相関: {summary['echo_correlation']}"]
    pi = summary.get("pi_metrics") or {}
    if pi:
        lines += ["", "## Pi側", ""]
        for k in ("stats", "play_underruns", "play_queue_max",
                  "volume_control",
                  "rec_frame_interval", "ai_frame_arrival",
                  "timing", "errors", "observability"):
            if k in pi:
                lines.append(f"- {k}: {json.dumps(pi[k], ensure_ascii=False)}")
    em = summary.get("echo_mute") or {}
    if em:
        lines += ["", f"## EchoMute: on_count={em.get('on_count')} "
                      f"total_on_s={em.get('total_on_s')}"]
    le = summary.get("live_events") or {}
    if le:
        lines += ["", f"## Liveイベント種別カウント: "
                      f"{json.dumps(le, ensure_ascii=False)}"]
    diag = summary.get("diagnosis") or {}
    if diag:
        lines += ["", "## 判定 (次に直すべき箇所)", "",
                  f"**{diag.get('headline')}**", "",
                  "| 領域 | 判定 | 根拠 | 次手 |",
                  "|---|---|---|---|"]
        for v in diag.get("verdicts", []):
            ev = "; ".join(str(e) for e in v.get("evidence", []))
            lines.append(f"| {v.get('area')} | {v.get('status')} | "
                         f"{ev} | {v.get('next_action')} |")
    relay = summary.get("relay") or {}
    if relay:
        lines += ["", "## 中継計装", ""]
        for side in ("vm", "pi"):
            r = relay.get(side) or {}
            if not r:
                continue
            q = r.get("queue") or {}
            tcp = r.get("tcp") or {}
            lines.append(
                f"- {side}: opus={r.get('opus_bitrate')} "
                f"queue_dropped_oldest={q.get('dropped_oldest')} "
                f"dropped_stale={q.get('dropped_stale')} "
                f"max_depth={q.get('max_depth')} "
                f"send_block_ms={((r.get('send') or {}).get('block_ms'))} "
                f"recv_queueing_ms={((r.get('recv_age') or {}).get('queueing_delay_ms'))} "
                f"tcp_rtt_ms={tcp.get('rtt_ms')} "
                f"retrans_rate={tcp.get('retrans_rate')} "
                f"stalls={((r.get('stalls') or {}).get('stall_count'))} "
                f"stale_recv_dropped={r.get('stale_recv_dropped')}")
            thr = (r.get("throughput") or {}).get("peak_bps")
            if thr:
                lines.append(f"  - peak_bps: {thr}")
        pi_path = ((relay.get("pi") or {}).get("path") or {})
        if pi_path:
            lines.append(f"- path: derp_ratio={pi_path.get('derp_ratio')} "
                         f"transitions={pi_path.get('transitions')}")
    levels = summary.get("levels") or {}
    if levels:
        lines += ["", f"## 音声レベル: {json.dumps(levels, ensure_ascii=False)}"]
    gate = summary.get("gate") or {}
    if gate:
        lines += ["", f"## ゲート: {json.dumps(gate, ensure_ascii=False)}"]
    err = summary.get("errors") or []
    if err:
        lines += ["", "## エラー", ""]
        for e in err[:50]:
            lines.append(f"- [{e.get('t_s')}s] {e.get('kind')}: "
                         f"{e.get('detail')}")
    return "\n".join(lines) + "\n"


def append_index(path, summary, max_bytes=1_000_000):
    """セッション横断比較用に1行JSONを追記 (肥大時は1世代退避)。"""
    timing = summary.get("timing", {}).get("durations_s", {})
    turns = summary.get("turns", {})
    row = {
        "session": summary.get("session"),
        "ts": summary.get("ts"),
        "kind": summary.get("kind"),
        "save_prefix": summary.get("save_prefix"),
        "dial": summary.get("dial"),
        "conversation_established":
            summary.get("conversation_established"),
        "failure_reason": summary.get("failure_reason"),
        "durations_s": timing,
        "bt_reset_s": (summary.get("bt_reset") or {}).get("duration_s"),
        "response_latency_ms": turns.get("response_latency_ms"),
        "user_jitter_ms": (summary.get("user_frame_arrival") or {})
        .get("jitter_ms"),
        "user_gaps": (summary.get("user_frame_arrival") or {})
        .get("gaps_over_60ms"),
        "clock_offset_s": (summary.get("clock_sync") or {})
        .get("offset_pi_minus_vm_s"),
        "clock_rtt_s": (summary.get("clock_sync") or {}).get("rtt_s"),
        "purpose_completed": summary.get("purpose_completed"),
        "conversation_stage": (summary.get("conversation_stage")
                               or {}).get("stage"),
        "live_reconnects": summary.get("live_reconnects"),
        "live_disconnects": len(summary.get("live_disconnects") or []),
        "echo_max_corr": (summary.get("echo_correlation")
                          or {}).get("max_corr"),
        "mode": summary.get("mode"),
        "diagnosis_primary": ((summary.get("diagnosis") or {})
                              .get("primary_next_fix") or {}).get("area"),
        "relay_queue_dropped": sum(
            ((summary.get("relay") or {}).get(side) or {})
            .get("queue", {}).get("dropped_oldest", 0)
            + ((summary.get("relay") or {}).get(side) or {})
            .get("queue", {}).get("dropped_stale", 0)
            for side in ("vm", "pi")),
        "relay_max_queueing_ms": max(
            [(((summary.get("relay") or {}).get(side) or {})
              .get("recv_age") or {}).get("max_excess_ms") or 0
             for side in ("vm", "pi")] or [0]),
        "ping_rtt_max_ms": ((summary.get("ping") or {})
                            .get("rtt_ms") or {}).get("max"),
    }
    try:
        if os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(path, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row
