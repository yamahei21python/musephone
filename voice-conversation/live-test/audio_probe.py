#!/usr/bin/env python3
"""Isolation probe: stream real speech audio to Gemini Live using the
EXACT message shape the phone client uses:
  {"realtimeInput": {"audio": {"data": b64, "mimeType": "audio/pcm;rate=16000"}}}
Question under test: does the server hear it (inputTranscription /
toolCall / spoken reply), or is this shape silently ignored?
"""
import asyncio
import base64
import json
import subprocess
import sys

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
PCM_PATH = "/tmp/say16k.pcm"


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout.strip())["token_name"]


async def main():
    pcm = open(PCM_PATH, "rb").read()
    print(f"audio: {len(pcm)} bytes = {len(pcm)/32000:.1f}s at 16kHz", flush=True)
    name = mint_token()
    in_text, out_text, audio_bytes, tool_calls = [], [], 0, []
    async with websockets.connect(WS_BASE + "?access_token=" + name,
                                  proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))

        async def receiver():
            nonlocal audio_bytes
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                sc = msg.get("serverContent") or {}
                it = sc.get("inputTranscription") or {}
                if it.get("text"):
                    in_text.append(it["text"])
                ot = sc.get("outputTranscription") or {}
                if ot.get("text"):
                    out_text.append(ot["text"])
                mt = sc.get("modelTurn") or {}
                for part in mt.get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        audio_bytes += len(base64.b64decode(data))
                tc = msg.get("toolCall") or {}
                for fc in tc.get("functionCalls", []):
                    tool_calls.append(fc)
                    print(f"TOOLCALL: {fc.get('name')} args={fc.get('args')}", flush=True)
                    await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                        "id": fc.get("id"), "name": fc.get("name"),
                        "response": {"result": "受け付けました。結果が用意できたらお伝えします。"}}]}}))

        recv_task = asyncio.create_task(receiver())
        # Wait for setupComplete to be consumed by receiver, then stream.
        await asyncio.sleep(2)
        chunk = 8192  # 4096 samples @16k = 256 ms, the client's buffer size
        for off in range(0, len(pcm), chunk):
            piece = pcm[off:off + chunk]
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(piece).decode(),
                "mimeType": "audio/pcm;rate=16000"}}}))
            await asyncio.sleep(0.1)
        print("audio sent; listening 25s...", flush=True)
        try:
            await asyncio.wait_for(recv_task, timeout=25)
        except asyncio.TimeoutError:
            recv_task.cancel()
    print(f"inputTranscription: {''.join(in_text)!r}")
    print(f"outputTranscription: {''.join(out_text)!r}")
    print(f"reply audio bytes: {audio_bytes}")
    print(f"tool calls: {len(tool_calls)}")


if __name__ == "__main__":
    asyncio.run(main())
