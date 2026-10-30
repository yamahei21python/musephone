import wave
import numpy as np
from faster_whisper import WhisperModel

with wave.open("/home/user/workspace/tools/stt-test/full60.wav") as w:
    raw = w.readframes(w.getnframes())
audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
m = WhisperModel("base", device="cpu", compute_type="int8", cpu_threads=2)
segs, info = m.transcribe(audio, language="ja", beam_size=1)
for s in segs:
    print(f"[{s.start:6.2f} -> {s.end:6.2f}] {s.text}")
