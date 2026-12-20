#!/usr/bin/env python3
"""Instrumented audio probe v2: waits for setupComplete, logs every
message shape the server returns, paces audio at realtime, and sends
audioStreamEnd after the utterance."""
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
    name = mint_token()
    state = {"setup": False, "in": [], "out": [], "audio": 0, "tools": 0, "keys": {}}
    async with websockets.connect(WS_BASE + "?access_token=" + name,
                                  proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))

        async def receiver():
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                for k in msg:
                    state["keys"][k] = state["keys"].get(k, 0) + 1
                if "setupComplete" in msg:
                    state["setup"] = True
                sc = msg.get("serverContent") or {}
                for k in sc:
                    state["keys"]["sc." + k] = state["keys"].get("sc." + k, 0) + 1
                it = sc.get("inputTranscription") or {}
                if it.get("text"):
                    state["in"].append(it["text"])
                ot = sc.get("outputTranscription") or {}
                if ot.get("text"):
                    state["out"].append(ot["text"])
                mt = sc.get("modelTurn") or {}
                for part in mt.get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        state["audio"] += len(base64.b64decode(data))
                tc = msg.get("toolCall") or {}
                for fc in tc.get("functionCalls", []):
                    state["tools"] += 1
                    print(f"TOOLCALL: {fc.get('name')} {fc.get('args')}", flush=True)
                    await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                        "id": fc.get("id"), "name": fc.get("name"),
                        "response": {"result": "受け付けました。"}}]}}))
                if any(k in msg for k in ("error", "goAway")):
                    print(f"NOTABLE MSG: {json.dumps(msg)[:300]}", flush=True)

        recv_task = asyncio.create_task(receiver())
        for _ in range(40):
            if state["setup"]:
                break
            await asyncio.sleep(0.25)
        print(f"setupComplete: {state['setup']}", flush=True)
        chunk = 8192
        for off in range(0, len(pcm), chunk):
            piece = pcm[off:off + chunk]
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(piece).decode(),
                "mimeType": "audio/pcm;rate=16000"}}}))
            await asyncio.sleep(0.24)
        await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
        print("audio + streamEnd sent; listening 20s...", flush=True)
        try:
            await asyncio.wait_for(recv_task, timeout=20)
        except asyncio.TimeoutError:
            recv_task.cancel()
    print(f"message keys seen: {state['keys']}")
    print(f"inputTranscription: {''.join(state['in'])!r}")
    print(f"outputTranscription: {''.join(state['out'])!r}")
    print(f"reply audio bytes: {state['audio']}, tool calls: {state['tools']}")


if __name__ == "__main__":
    asyncio.run(main())
