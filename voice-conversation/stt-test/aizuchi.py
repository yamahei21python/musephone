import json
import re
import unicodedata
import time
import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer
repo = "sakasegawa/modernbert-ja-70m-aizuchi"
t0=time.time()
session = ort.InferenceSession(hf_hub_download(repo, "aizuchi.int8.onnx"))
tok = Tokenizer.from_file(hf_hub_download(repo, "tokenizer.json"))
tok.enable_truncation(64, strategy="only_first")
classes = json.load(open(hf_hub_download(repo, "labels.json")))["classes"]
PUNCT = re.compile(r"[\s、。,.?？!！…・「」『』()（）]")
def norm(s): return PUNCT.sub("", unicodedata.normalize("NFKC", s))
def classify(text, prev=None):
    text = norm(text)
    enc = tok.encode(norm(prev), text) if prev else tok.encode(text)
    feed = {"input_ids": np.array([enc.ids], dtype=np.int64), "attention_mask": np.array([enc.attention_mask], dtype=np.int64)}
    lg, comp = session.run(None, feed)
    p = np.exp(lg[0]-lg[0].max())
    p/=p.sum()
    return classes[int(p.argmax())], round(float(p.max()),2), round(float(1/(1+np.exp(-comp[0]))),2)
print("load", round(time.time()-t0,1), "s")
for t in ["今日の横浜の生麦の天気を教えて", "こんばんは", "今日の予定を確認して", "それじゃなくてもう一つのほう", "あのさ、さっきの話なんだけど"]:
    s=time.time()
    print(t, "->", classify(t), f"{(time.time()-s)*1000:.0f}ms")
