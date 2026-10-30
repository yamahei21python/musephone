#!/usr/bin/env python3
"""Route B helpers for the voice backend (run with the stt-test venv python).

Usage:
  voice_worker.py stt <wavfile>     -> {"text": ..., "elapsed_sec": ...}
  voice_worker.py aizuchi <text>    -> {"class": ..., "prob": ..., "completeness": ...}
  voice_worker.py serve             -> JSON lines: one request in, one reply out

`serve` is what the queue uses. It keeps the models loaded for the life of
the process instead of reloading them per utterance, which was the bulk of
Route B's latency (8.0 s for a 14 s clip, roughly half of it cold load).

STT: faster-whisper base (int8, CPU) — the benchmarked default.
Aizuchi: sakasegawa/modernbert-ja-70m-aizuchi (ONNX int8), same loading
pattern as ~/workspace/tools/stt-test/aizuchi.py.
"""
import json
import os
import re
import sys
import time
import unicodedata
import wave

import numpy as np

_STT_MODEL = None
_AIZUCHI = None


def stt_model():
    global _STT_MODEL
    if _STT_MODEL is None:
        from faster_whisper import WhisperModel
        _STT_MODEL = WhisperModel(os.environ.get("VOICE_STT_MODEL", "base"),
                                  device="cpu", compute_type="int8", cpu_threads=2)
    return _STT_MODEL


def aizuchi_bundle():
    global _AIZUCHI
    if _AIZUCHI is None:
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        repo = "sakasegawa/modernbert-ja-70m-aizuchi"
        session = ort.InferenceSession(hf_hub_download(repo, "aizuchi.int8.onnx"))
        tok = Tokenizer.from_file(hf_hub_download(repo, "tokenizer.json"))
        tok.enable_truncation(64, strategy="only_first")
        with open(hf_hub_download(repo, "labels.json"), encoding="utf-8") as fh:
            classes = json.load(fh)["classes"]
        _AIZUCHI = (session, tok, classes)
    return _AIZUCHI


def stt_result(path):
    with wave.open(path) as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"expected 16-bit WAV, got sampwidth={w.getsampwidth()}")
        channels = w.getnchannels()
        raw = w.readframes(w.getnframes())
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels == 2:
        audio = audio.reshape(-1, 2).mean(axis=1)
    model = stt_model()
    t0 = time.time()
    segs, _info = model.transcribe(audio, language="ja", beam_size=1)
    text = "".join(s.text for s in segs).strip()
    return {"text": text, "elapsed_sec": round(time.time() - t0, 2)}


def aizuchi_result(text):
    session, tok, classes = aizuchi_bundle()
    punct = re.compile(r"[\s、。,.?？!！…・「」『』()（）]")
    norm = punct.sub("", unicodedata.normalize("NFKC", text))
    enc = tok.encode(norm)
    feed = {"input_ids": np.array([enc.ids], dtype=np.int64),
            "attention_mask": np.array([enc.attention_mask], dtype=np.int64)}
    lg, comp = session.run(None, feed)
    p = np.exp(lg[0] - lg[0].max())
    p /= p.sum()
    return {
        "class": classes[int(p.argmax())],
        "prob": round(float(p.max()), 2),
        "completeness": round(float(1 / (1 + np.exp(-comp[0]))), 2),
    }


def serve():
    """One JSON request per line in, one JSON reply per line out.

    Errors are reported as {"error": ...} rather than raised: the queue
    needs a reply for every request, and a bad file must not take the
    warm models down with it.
    """
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req.get("cmd")
            if cmd == "stt":
                out = stt_result(req["path"])
            elif cmd == "aizuchi":
                out = aizuchi_result(req["text"])
            elif cmd == "ping":
                out = {"pong": True}
            else:
                out = {"error": f"unknown cmd {cmd!r}"}
        except Exception as exc:  # noqa: BLE001 - report, never die
            out = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "stt":
        print(json.dumps(stt_result(sys.argv[2]), ensure_ascii=False))
    elif len(sys.argv) >= 3 and sys.argv[1] == "aizuchi":
        print(json.dumps(aizuchi_result(sys.argv[2]), ensure_ascii=False))
    elif len(sys.argv) >= 2 and sys.argv[1] == "serve":
        serve()
    else:
        print(json.dumps({"error": "usage: voice_worker.py stt <wav> | aizuchi <text> | serve"}))
        sys.exit(1)
