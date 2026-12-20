import sys
import time
import resource

path = sys.argv[1]
precision = sys.argv[2] if len(sys.argv) > 2 else "int8"

from reazonspeech.k2.asr import load_model, transcribe, audio_from_path  # noqa: E402

t0 = time.time()
model = load_model(device="cpu", precision=precision, language="ja")
t1 = time.time()
audio = audio_from_path(path)


def run():
    ret = transcribe(model, audio)
    return ret.text


t2 = time.time()
text1 = run()
t3 = time.time()
text2 = run()
t4 = time.time()
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
print(f"model=ReazonSpeech-k2-v2({precision}) load={t1-t0:.2f}s run1={t3-t2:.2f}s run2={t4-t3:.2f}s peakRSS={peak:.0f}MB")
print("TEXT1:", text1)
print("TEXT2:", text2)
