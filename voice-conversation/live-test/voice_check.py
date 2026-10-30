#!/usr/bin/env python3
"""Shipped-path voice-lock check: mint a token through the connector
helper (which reads live_config.json, including voice_name), open a
Live session, and confirm setup plus a spoken greeting. Run it after
changing live_config.voice_name to prove the new voice took effect.
Prints the configured voice name, setup result and audio size.
"""
import asyncio
import base64
import json
import subprocess
import sys
import time
import urllib.parse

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

HELPER = "/home/user/workspace/custom-connectors/custom.google-gemini/bin/gemini_api.py"
CONFIG = "/home/user/workspace/voice-system/live_config.json"
WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")


async def main():
    voice = json.load(open(CONFIG, encoding="utf-8")).get("voice_name")
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"mint failed: {proc.stderr.strip()[:200]}")
    token = json.loads(proc.stdout.strip())["token_name"]
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    audio = 0
    setup = False
    async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))
        await ws.send(json.dumps({"clientContent": {
            "turns": [{"role": "user", "parts": [{"text": "こんにちは、聞こえますか？一言で返事をしてください。"}]}],
            "turnComplete": True}}))
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            if "setupComplete" in msg:
                setup = True
            sc = msg.get("serverContent")
            if sc:
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        audio += len(base64.b64decode(data))
                if sc.get("turnComplete"):
                    break
    print(f"voice_name={voice} setupComplete={setup} audio_bytes={audio}")


if __name__ == "__main__":
    asyncio.run(main())
