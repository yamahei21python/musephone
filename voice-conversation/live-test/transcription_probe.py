#!/usr/bin/env python3
"""Verify that Live tokens now carry transcription config: a spoken reply
should arrive with serverContent.outputTranscription text alongside audio."""
import asyncio
import json
import subprocess
import sys
import time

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
WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout.strip())["token_name"]


async def main():
    name = mint_token()
    url = WS_BASE + "?access_token=" + name
    out_text, in_text, audio_bytes = [], [], 0
    async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))
        deadline = time.time() + 20
        sent = False
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=3)
            except asyncio.TimeoutError:
                if sent:
                    break
                continue
            msg = json.loads(raw)
            if "setupComplete" in msg and not sent:
                await ws.send(json.dumps({"clientContent": {
                    "turns": [{"role": "user", "parts": [{"text":
                        "こんにちは。今日の東京の天気は晴れです、と声に出して言ってください。"}]}],
                    "turnComplete": True}}))
                sent = True
            sc = msg.get("serverContent") or {}
            ot = sc.get("outputTranscription") or {}
            if ot.get("text"):
                out_text.append(ot["text"])
            it = sc.get("inputTranscription") or {}
            if it.get("text"):
                in_text.append(it["text"])
            mt = sc.get("modelTurn") or {}
            for part in mt.get("parts", []):
                data = (part.get("inlineData") or {}).get("data")
                if data:
                    import base64
                    audio_bytes += len(base64.b64decode(data))
            if sc.get("turnComplete") and sent:
                break
    print(f"audio_bytes: {audio_bytes}")
    print(f"outputTranscription: {''.join(out_text)!r}")
    print(f"inputTranscription: {''.join(in_text)!r}")


if __name__ == "__main__":
    asyncio.run(main())
