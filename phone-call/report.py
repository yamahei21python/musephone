"""発信オーケストレータの出力系 (summary・録音・エコー相関)。

責務分割の現状: 出力系はここへ分離済み、接続系は session_connect.py。
未分割 (実通話確認が必要なため保留): 音声入力ゲート・EchoMute・
Live再接続・ナレーション判定・無音監視は test_call.Orchestrator に残す。
"""
import json
import os
import time
import wave

import echo_metrics
from event_log import sanitize
from metrics import append_index, render_summary_markdown
import relay_diag

HERE = os.path.dirname(os.path.abspath(__file__))


def write_wav(path, pcm16k, rate=16000):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16k)


def build_summary(orch):
    """ Orchestrator の属性を読んで summary dict を組み立てる。"""
    orch.timing.mark("session_end", orch.now(), overwrite=True)
    summary = {
        "session": orch.elog.session,
        "ts": str(time.strftime("%Y-%m-%dT%H:%M:%S%z")),
        "kind": "dial" if orch.dial else "dry_run",
        "save_prefix": orch.save_prefix,
        "dial": orch.dial,
        "number_last4": orch.number[-4:] if orch.number else None,
        "conversation_established": orch.conversation_established(),
        "failure_reason": orch.failure_reason,
        "timing": orch.timing.summary(),
        "bt_reset": orch.bt_reset_info,
        "clock_sync": orch.clock_sync,
        "turns": orch.turn_tracker.summary(),
        "user_frame_arrival": orch.user_arrival.summary(),
        "ai_frame_send": orch.ai_send_stats.summary(),
        "rms_gain_series_1s": orch.rms_gain_series.summary(),
        "echo_mute": orch.echo_mute_state.summary(now=orch.now()),
        "echo_muted_frames": orch.echo_mute.muted_frames,
        "gate_discarded_bytes": orch.gate_discarded,
        "narration_filter": orch.narration_filter.stats(),
        "fallback_greeting_fires": orch.greeting_fallback.fires,
        "input": orch.input_proc.stats(),
        "live_events": dict(orch.live_event_counts),
        "live_usage": orch.live_usage,
        "live_reconnects": orch.live_reconnects,
        "live_disconnects": orch.live_disconnects,
        "conversation_stage": orch.stage_tracker.summary(),
        "purpose_completed": orch.purpose_completed(),
        "bridge_bytes_sent": orch.bridge_bytes_sent,
        "bridge_bytes_recv": orch.bridge_bytes_recv,
        "echo_correlation": orch._echo_correlation(),
        "pi_metrics": orch.pi_metrics,
        "errors": orch.errors,
        "user_frames": orch.user_frames,
        "ai_frames": orch.ai_frames,
        "bandwidth_bps": (getattr(orch, "byte_rate", None).summary()
                          if getattr(orch, "byte_rate", None) else None),
        "ping": (getattr(orch, "ping_stats", None).summary()
                 if getattr(orch, "ping_stats", None) else None),
        "tcp_stats": getattr(orch, "tcp_stats", None),
        "tcp_stats_samples": getattr(orch, "tcp_stats_samples", []),
        "live_audio_age_max_s": getattr(orch, "live_audio_age_max", None),
        # 電話/LINE比較用モードと中継計装集計 (2026-12-21)
        "mode": "line" if getattr(orch, "external", False) else "phone",
        "external": bool(getattr(orch, "external", False)),
        "opus_bitrate": getattr(orch, "opus_bitrate", None),
        "gate": {
            "released": bool(getattr(orch, "gate_released", False)),
            "released_at_s": orch.timing.marks.get("gate_released"),
            "reason": getattr(orch, "gate_reason", None),
            "answered_speech_at_s": getattr(
                orch, "answered_speech_at", None),
            "discarded_bytes": orch.gate_discarded,
        },
        "levels": {
            "user": orch.user_levels.summary()
            if getattr(orch, "user_levels", None) else None,
            "ai": orch.ai_levels.summary()
            if getattr(orch, "ai_levels", None) else None,
        },
        "relay": {
            "vm": orch.relay_summary()
            if hasattr(orch, "relay_summary") else None,
            "pi": (orch.pi_metrics or {}).get("relay")
            if isinstance(orch.pi_metrics, dict) else None,
        },
    }
    # 計測から次に直すべき箇所を自動判定 (根拠付き)
    summary["diagnosis"] = relay_diag.diagnose(summary)
    return sanitize(summary)


def write_summary(orch):
    """計測サマリ (JSON+Markdown表) と比較用インデックスを書く。

    dry-run・早期失敗でも必ず残す (run()のfinallyから呼ぶ)。
    成功後に _summary_written を立てる (失敗時は再試行可)。
    """
    if getattr(orch, "_summary_written", False):
        return
    try:
        summary = build_summary(orch)
        stamp = orch.elog.session
        for name in (f"{orch.save_prefix}-summary-{stamp}",
                     f"{orch.save_prefix}-summary"):
            with open(os.path.join(HERE, f"{name}.json"), "w") as f:
                json.dump(summary, f, ensure_ascii=False, indent=1)
            with open(os.path.join(HERE, f"{name}.md"), "w") as f:
                f.write(render_summary_markdown(summary))
        append_index(os.path.join(HERE, "sessions-index.jsonl"),
                     summary)
        orch.elog.emit("summary_written", {
            "durations_s": summary["timing"]["durations_s"]})
        print(f"[summary] {orch.save_prefix}-summary-{stamp}.md / "
              f"sessions-index.jsonl", flush=True)
        orch._summary_written = True
    except Exception as e:
        print(f"[summary] write failed: {e}", flush=True)
        try:
            orch.elog.emit("summary_write_failed", {"error": str(e)})
        except Exception:
            pass
    finally:
        orch.elog.close()


def echo_correlation(orch):
    """相手録音にAI音声の戻りが混入していないかの相関 (要約用)。

    AI初回音声以降の相手音声とAI音声を、遅延-0.5〜2.0秒で
    相関を取り最大値を返す。job=6実測は最大0.06で混入なし。
    """
    if orch.first_ai_at is None or not orch.ai_pcm or \
            not orch.user_pcm:
        return None
    try:
        # 相手録音の開始はrecorder_started相当。first_ai_atとの
        # 差を概算オフセットとし、前後を走査する。
        rec_t = orch.timing.marks.get("recorder_started", 0.0)
        base = int((orch.first_ai_at - rec_t) * 4000)
        res = echo_metrics.windowed_echo_correlation(
            bytes(orch.user_pcm), bytes(orch.ai_pcm), base)
        best, best_lag = res["overall"]
        return {"max_corr": round(best, 3), "lag_ms": best_lag,
                "windows": res["windows"],
                "n_windows": res["n_windows"]}
    except Exception:
        return None


def save(orch):
    orch.timing.mark("save_start", orch.now())
    write_wav(os.path.join(HERE, f"{orch.save_prefix}-user.wav"),
              bytes(orch.user_pcm))
    write_wav(os.path.join(HERE, f"{orch.save_prefix}-ai.wav"),
              bytes(orch.ai_pcm))
    lines = [f"# {orch.title}", "",
             f"- 宛先: 末尾{orch.number[-4:] if orch.number else '不明'}",
             f"- offhook: {orch.offhook_at}",
             f"- 相手発話検出: {orch.answered_speech_at}",
             f"- AI初回音声: {orch.first_ai_at}",
             f"- ゲート破棄: {orch.gate_discarded} bytes",
             f"- ゲート解放: {orch.gate_released}",
             f"- 会話成立: {orch.conversation_established()}",
             f"- 失敗理由: {orch.failure_reason}",
             f"- 相手音声: {len(orch.user_pcm) / 32000:.1f}秒 / "
             f"AI音声: {len(orch.ai_pcm) / 32000:.1f}秒", "",
             "## 文字起こし"]
    for t, who, text in orch.transcripts:
        lines.append(f"- [{t:7.2f}s] {who}: {text}")
    lines += ["", "## イベント"]
    for t, kind, detail in orch.events:
        lines.append(f"- [{t:7.2f}s] {kind} {detail}")
    content = sanitize("\n".join(lines) + "\n")
    with open(os.path.join(HERE, f"{orch.save_prefix}-transcript.md"),
              "w") as f:
        f.write(content)
    orch.timing.mark("save_end", orch.now())
    orch.log("saved", f"{orch.save_prefix}-user.wav / "
                      f"{orch.save_prefix}-ai.wav / "
                      f"{orch.save_prefix}-transcript.md")
    orch.elog.emit("session_end", {
        "user_frames": orch.user_frames, "ai_frames": orch.ai_frames,
        "offhook_at": orch.offhook_at,
        "first_ai_at": orch.first_ai_at,
        "gate_discarded": orch.gate_discarded,
        "durations_s": orch.timing.durations()})
    # elogはwrite_summary (run finally) の後で閉じるためここでは閉じない
