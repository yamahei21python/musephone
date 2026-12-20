import sys
import time
import re
import resource
import torch

torch.set_num_threads(2)
path = sys.argv[1]
from funasr import AutoModel  # noqa: E402

t0 = time.time()
model = AutoModel(model="FunAudioLLM/SenseVoiceSmall", hub="hf", device="cpu", disable_update=True)
t1 = time.time()


def run():
    res = model.generate(
        input=path,
        cache={},
        language="ja",
        use_itn=True,
        batch_size_s=60,
    )
    text = res[0]["text"]
    text = re.sub(r"<\|[^|]*\|>", "", text)
    return text


t2 = time.time()
text1 = run()
t3 = time.time()
text2 = run()
t4 = time.time()
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
print(f"model=SenseVoiceSmall load={t1-t0:.2f}s(includes import {t2-t1:.2f}s gap) run1={t3-t2:.2f}s run2={t4-t3:.2f}s peakRSS={peak:.0f}MB")
print("TEXT1:", text1)
print("TEXT2:", text2)
