#!/usr/bin/env python3
"""実通話モック: 店員の第一声（名乗り）が終わるまでモデル音声を破棄し、
第一声終了後に挨拶・用件へ進む会話制御の検証。

実発信なし。店員音声は Gemini TTS で合成し、Live セッションへ実時間で流す。
待機制御は二重:
  (a) システムプロンプト（名乗りが聞き取れなくても第一声終了後に挨拶と
      用件へ進む。待機中・内部判断は発話しない）
  (b) クライアント側ゲート GatedPlayer: 店員発話終了 (release) まで
      モデル音声を破棄/保留する。破棄量が 0 なら (a) だけで効いている証拠。
接続後2秒無音を流し、モデルが勝手に話さないことも確認する。
成果物: mock-call.wav (16kHz mono、実時間の間を再現) / mock-call-transcript.md
"""
import base64
import json
import os
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gemini_live import RealLiveClient, parse_server_message, resample_24k_to_16k

HERE = os.path.dirname(os.path.abspath(__file__))
CLERK_LINES = [
    "はい、サンプル薬局中央店です。",
    "少々お待ちください。……120錠は置いてないんです。80錠ならあります。933円です。",
]
JOB = {"owner": "依頼者",
       "questions": ["サンプル錠剤120錠の在庫と値段を確認する"]}


class GatedPlayer:
    """店員発話終了 (release) までモデル音声を破棄するゲート。

    実通話では release の契機は相手発話の終了検出 (VAD/文字起こし確定)。
    破棄バイト数を記録し、プロンプト側の待機が効いたか切り分ける。
    """

    def __init__(self):
        self.released = False
        self.discarded_bytes = 0
        self.played = bytearray()          # 24kHz PCM
        self.first_played_at = None

    def feed(self, pcm24: bytes, at: float):
        if not self.released:
            self.discarded_bytes += len(pcm24)
            return False
        if self.first_played_at is None:
            self.first_played_at = at
        self.played += pcm24
        return True

    def release(self):
        self.released = True

    def reset_turn(self):
        self.released = False
        self.played = bytearray()
        self.first_played_at = None


def tts_pcm16k(text: str) -> bytes:
    """Gemini TTS で店員音声を合成し 16kHz PCM にする。"""
    helper = os.environ.get("GEMINI_API_HELPER_DIR")
    if not helper:
        raise RuntimeError("GEMINI_API_HELPER_DIR is not set")
    sys.path.insert(0, helper)
    import gemini_api
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig":
                                             {"voiceName": "Kore"}}},
        },
    }
    r = gemini_api.call(
        "POST", "/models/gemini-2.5-flash-preview-tts:generateContent", body=body)
    if r.get("http") != 200:
        raise RuntimeError(f"TTS failed http={r.get('http')}: "
                           f"{json.dumps(r.get('response'))[:300]}")
    parts = r["response"]["candidates"][0]["content"]["parts"]
    pcm24 = b"".join(base64.b64decode(p["inlineData"]["data"])
                     for p in parts if p.get("inlineData"))
    return resample_24k_to_16k(pcm24)


class Receiver(threading.Thread):
    """Live からのメッセージを時刻付きで収集する。"""

    def __init__(self, client, gate, max_consecutive_errors=5,
                 error_sleep_s=0.05):
        super().__init__(daemon=True)
        self.client = client
        self.gate = gate
        self.events = []        # (t, kind, detail)
        self.transcripts = []   # (t, kind, text)
        self.stop_flag = False
        self.t0 = time.monotonic()
        self.max_consecutive_errors = max_consecutive_errors
        self.error_sleep_s = error_sleep_s

    def now(self):
        return time.monotonic() - self.t0

    def run(self):
        consecutive_errors = 0
        while not self.stop_flag:
            try:
                msg = self.client.recv_json(timeout=1)
            except Exception as e:
                if self.stop_flag:
                    return
                consecutive_errors += 1
                if consecutive_errors >= self.max_consecutive_errors:
                    self.events.append((self.now(), "recv_error", str(e)))
                    return
                if self.error_sleep_s > 0:
                    time.sleep(self.error_sleep_s)
                continue
            consecutive_errors = 0
            if msg is None:
                self.events.append((self.now(), "close", ""))
                return
            t = self.now()
            pcm, transcript, done = parse_server_message(msg)
            if pcm:
                played = self.gate.feed(pcm, t)
                self.events.append((t, "audio" if played else "audio_discarded",
                                    str(len(pcm))))
            if transcript:
                self.transcripts.append((t, transcript[0], transcript[1]))
            sc = msg.get("serverContent") or {}
            if sc.get("interrupted"):
                self.events.append((t, "interrupted", ""))
            if done:
                self.events.append((t, "turn_complete", ""))


def send_realtime(client, pcm16k: bytes, chunk_ms=100, stop_event=None):
    """実時間ペースで音声を送り、発話終了時刻 (monotonic) を返す。

    stop_event が set されたら次のチャンク前に打ち切る。
    """
    step = 16000 * 2 * chunk_ms // 1000
    start = time.monotonic()
    for i in range(0, len(pcm16k), step):
        if stop_event is not None and stop_event.is_set():
            break
        client.send_audio(pcm16k[i:i + step])
        target = start + (i + step) / (16000 * 2)
        delay = target - time.monotonic()
        if delay > 0:
            if stop_event is None:
                time.sleep(delay)
            else:
                stop_event.wait(delay)
    return time.monotonic()


def send_silence(client, seconds: float, stop_event=None):
    send_realtime(client, b"\x00\x00" * int(16000 * seconds),
                  stop_event=stop_event)


def start_silence_sender(client, seconds: float):
    """停止可能な無音送信スレッドを開始し (thread, stop_event) を返す。"""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=send_silence, args=(client, seconds),
        kwargs={"stop_event": stop_event}, daemon=True)
    thread.start()
    return thread, stop_event


def wait_turn_end(rx: Receiver, gate: GatedPlayer, since_t: float,
                  timeout=45, quiet=3.0):
    """モデル音声が始まり、quiet 秒途切れるか turnComplete で終わるまで待つ。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        times = [t for t, k, _ in rx.events if k == "audio" and t >= since_t]
        completes = [t for t, k, _ in rx.events
                     if k == "turn_complete" and t >= since_t]
        # turnComplete は音声セグメント途中で届くことがあるため、
        # 最終音声から quiet 秒の無音を必須にする (2026-12-20 実測で判明)
        if times and rx.now() - max(times) > quiet:
            return "turn_complete+quiet" if completes else "quiet"
        time.sleep(0.1)
    return "timeout"


def write_wav(path, pcm16k: bytes, rate=16000):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16k)


def main():
    clerk_pcm = [tts_pcm16k(line) for line in CLERK_LINES]
    for line, pcm in zip(CLERK_LINES, clerk_pcm):
        print(f"TTS: {line} ({len(pcm) / 32000:.2f}s)")

    gate = GatedPlayer()
    client = RealLiveClient(JOB)
    timeline = []   # (label, pcm16k) 会話 wav 用
    turns = []
    t_connect = time.monotonic()
    client.connect()
    print(f"setupComplete: {time.monotonic() - t_connect:.2f}s")
    rx = Receiver(client, gate)
    rx.start()
    silence_thread = None
    silence_stop = None
    try:
        # 待機検証: 接続後 2 秒無音を送り、モデルが勝手に話さないか見る
        send_silence(client, 2.0)
        early = [e for e in rx.events if e[1].startswith("audio")]
        print(f"待機中(接続後2秒無音)のモデル音声イベント: {len(early)}件, "
              f"破棄 {gate.discarded_bytes} bytes")
        timeline.append(("silence_wait", b"\x00\x00" * 16000 * 2))

        for idx, pcm in enumerate(clerk_pcm):
            gate.reset_turn()
            discarded_before = gate.discarded_bytes
            speech_start = rx.now()
            speech_end_abs = send_realtime(client, pcm)
            speech_end = speech_end_abs - rx.t0
            gate.release()   # 店員発話終了検出 (モックでは既知)
            # VAD のため無音を流し続けながら応答を待つ
            silence_thread, silence_stop = start_silence_sender(client, 8.0)
            try:
                how = wait_turn_end(rx, gate, since_t=speech_start)
            finally:
                silence_stop.set()
                silence_thread.join(timeout=2.0)
            first = gate.first_played_at
            latency = None if first is None else first - speech_end
            ai_pcm16 = resample_24k_to_16k(bytes(gate.played))
            turns.append({
                "clerk": CLERK_LINES[idx],
                "speech_end_t": speech_end,
                "first_audio_t": first,
                "latency_s": latency,
                "end_reason": how,
                "discarded_bytes": gate.discarded_bytes - discarded_before,
                "ai_seconds": len(ai_pcm16) / 32000,
            })
            print(f"turn{idx + 1}: 店員発話終了 t={speech_end:.2f} "
                  f"AI応答開始 t={first} 遅延={latency} 終了={how} "
                  f"破棄={turns[-1]['discarded_bytes']}B AI音声={turns[-1]['ai_seconds']:.1f}s")
            gap = max(0.0, (first or speech_end) - speech_end)
            timeline.append((f"clerk{idx + 1}", pcm))
            timeline.append((f"gap{idx + 1}",
                             b"\x00\x00" * int(16000 * min(gap, 8.0))))
            timeline.append((f"ai{idx + 1}", ai_pcm16))
            time.sleep(0.5)
    finally:
        if silence_stop is not None:
            silence_stop.set()
        if silence_thread is not None:
            silence_thread.join(timeout=2.0)
        rx.stop_flag = True
        client.close()

    interrupted = [e for e in rx.events if e[1] == "interrupted"]
    print(f"interrupted: {len(interrupted)}件")
    write_wav(os.path.join(HERE, "mock-call.wav"),
              b"".join(pcm for _, pcm in timeline))

    lines = ["# 実通話モック 文字起こし (2026-12-20)", "",
             "店員音声は Gemini TTS 合成、AI は Gemini Live 実接続。実発信なし。", ""]
    for i, turn in enumerate(turns):
        lines.append(f"## ターン{i + 1}")
        lines.append(f"- 店員（合成）: {turn['clerk']}")
        lines.append(f"- 店員発話終了→AI応答開始: "
                     f"{turn['latency_s']:.2f}秒" if turn['latency_s'] is not None
                     else "- AI応答なし")
        lines.append(f"- ゲート破棄: {turn['discarded_bytes']} bytes / "
                     f"終了判定: {turn['end_reason']}")
        lines.append("")
    lines.append("## Live 文字起こし（時刻順）")
    for t, kind, text in rx.transcripts:
        who = "店員" if kind == "inputTranscription" else "AI"
        lines.append(f"- [{t:6.2f}s] {who}: {text}")
    lines.append("")
    lines.append(f"interrupted: {len(interrupted)}件")
    with open(os.path.join(HERE, "mock-call-transcript.md"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("saved: mock-call.wav / mock-call-transcript.md")
    for t, kind, text in rx.transcripts:
        print(f"[{t:6.2f}s] {kind}: {text}")


if __name__ == "__main__":
    main()
