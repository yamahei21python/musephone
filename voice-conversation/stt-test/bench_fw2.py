import sys
import time
import wave
import resource
import numpy as np
from faster_whisper import WhisperModel

name = sys.argv[1] if len(sys.argv) > 1 else "base"
path = sys.argv[2]
with wave.open(path) as w:
    raw = w.readframes(w.getnframes())
audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
t0 = time.time()
m = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=2)
t1 = time.time()
segs, info = m.transcribe(audio, language="ja", beam_size=1)
text = "".join(s.text for s in segs)
t2 = time.time()
segs2, _ = m.transcribe(audio, language="ja", beam_size=1)
text2 = "".join(s.text for s in segs2)
t3 = time.time()
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
print(f"model=faster-whisper-{name} load={t1-t0:.2f}s run1={t2-t1:.2f}s run2={t3-t2:.2f}s peakRSS={peak:.0f}MB")
print("TEXT1:", text)
print("TEXT2:", text2)
