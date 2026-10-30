#!/usr/bin/env python3
"""Same-name A/B (Phase 2): mint a token with the Live voice locked to
Kore via speechConfig, have the model read the exact sentence used for
the TTS voice samples, and save the audio next to them so the user can
compare Live-Kore against TTS-Kore (and the other candidate voices).
"""
import asyncio
import base64
import importlib.util
import json
import struct
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import websockets
import websockets.client as _ws_client

_orig_parse_connection = _ws_client.parse_connection


def _lenient_parse_connection(value):
    values = _orig_parse_connection(value)
    if (any(v.lower() == "close" for v in values)
            and not any(v.lower() == "upgrade" for v in values)):
        return values + ["upgrade"]
    return values


_ws_client.parse_connection = _lenient_parse_connection

spec = importlib.util.spec_from_file_location(
    "gapi", "/home/user/workspace/custom-connectors/custom.google-gemini/bin/gemini_api.py")
gapi = importlib.util.module_from_spec(spec)
sys.argv = ["ab"]
spec.loader.exec_module(gapi)

WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")
OUT_WAV = "/home/user/workspace/voice-system/voice-samples/live-Kore.wav"
SENTENCE = "こんにちは、聞こえています。明日の横浜は晴れ、最高気温は18度、最低気温は9度です。"


def mint_token_kore():
    cfg = gapi.live_config()
    now = datetime.now(timezone.utc)
    body = {
        "uses": 1,
        "expireTime": (now + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "newSessionExpireTime": (now + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bidiGenerateContentSetup": {
            "model": "models/" + cfg["live_model"],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}},
            },
            "systemInstruction": {"parts": [{"text": cfg["system_instruction"]}]},
            "tools": [{"functionDeclarations": cfg["tools"]}],
            "sessionResumption": {},
            "contextWindowCompression": {"slidingWindow": {}},
        },
    }
    _status, raw = gapi.call("POST", "/v1beta/auth_tokens", body)
    return json.loads(raw.decode("utf-8"))["name"]


def write_wav(path, pcm, rate=24000):
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt ")
        fh.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        fh.write(b"data" + struct.pack("<I", len(pcm)))
        fh.write(pcm)


async def main():
    token = mint_token_kore()
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    audio = bytearray()
    async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))
        await ws.send(json.dumps({"clientContent": {
            "turns": [{"role": "user", "parts": [
                {"text": f"次の文をそのまま読み上げてください: {SENTENCE}"}]}],
            "turnComplete": True}}))
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            sc = msg.get("serverContent")
            if sc:
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        audio.extend(base64.b64decode(data))
                if sc.get("turnComplete"):
                    break
    write_wav(OUT_WAV, bytes(audio))
    print(f"live-Kore saved: {OUT_WAV} ({len(audio)}B pcm, ~{len(audio) / 48000:.1f}s)")


if __name__ == "__main__":
    asyncio.run(main())
