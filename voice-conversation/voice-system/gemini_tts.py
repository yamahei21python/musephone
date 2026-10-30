#!/usr/bin/env python3
"""Gemini TTS helper (requirements v1.3, D5/F15).

Usage:
  gemini_tts.py "<text>" <out.wav> [voice_name]

Reads the API key from env GEMINI_API_KEY or ./.gemini_key, the model ID
and default voice from live_config.json. Output audio is 24 kHz mono WAV.
Exits with a clear message when the key is not configured.
"""
import base64
import json
import os
import sys
import urllib.request

import wav_lib

BASE = os.path.dirname(os.path.abspath(__file__))


def api_key():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(os.path.join(BASE, ".gemini_key"), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def write_wav(path, pcm, rate=24000):
    """Kept as a thin wrapper so callers keep their signature."""
    with open(path, "wb") as fh:
        fh.write(wav_lib.pcm_to_wav(pcm, rate))


def synthesize(text, voice_name):
    key = api_key()
    if not key:
        raise SystemExit("gemini api key not configured (.gemini_key or GEMINI_API_KEY)")
    with open(os.path.join(BASE, "live_config.json"), "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    model = cfg["tts_model"]
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}
            },
        },
    }
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = data["candidates"][0]["content"]["parts"]
    for part in parts:
        if "inlineData" in part:
            return base64.b64decode(part["inlineData"]["data"])
    raise SystemExit("no audio in TTS response")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit('usage: gemini_tts.py "<text>" <out.wav> [voice_name]')
    with open(os.path.join(BASE, "live_config.json"), "r", encoding="utf-8") as fh:
        default_voice = json.load(fh).get("voice_name") or "Kore"
    voice = sys.argv[3] if len(sys.argv) > 3 else default_voice
    pcm = synthesize(sys.argv[1], voice)
    write_wav(sys.argv[2], pcm)
    print(f"wrote {sys.argv[2]} ({len(pcm)} bytes pcm, voice={voice})")
