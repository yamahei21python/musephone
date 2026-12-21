#!/usr/bin/env python3
"""Probe 3: mimic the phone's real pattern — a SHORT speech burst
(~1.2 s excerpt) followed by continuous SILENT frames at realtime pace,
NO audioStreamEnd. Question: does the server VAD close the turn and
respond, like it must during a phone call?"""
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


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout.strip())["token_name"]


async def main():
    pcm = open("/tmp/say16k.pcm", "rb").read()
    burst = pcm[:38400]  # first 1.2 s of the sample speech
    silence = b"\x00" * 8192
    name = mint_token()
    state = {"setup": False, "in": [], "out": [], "audio": 0, "keys": {}}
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

        recv_task = asyncio.create_task(receiver())
        for _ in range(40):
            if state["setup"]:
                break
            await asyncio.sleep(0.25)
        print(f"setupComplete: {state['setup']}; sending 1.2s burst + 12s silence frames", flush=True)

        async def send_frame(payload_b64):
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": payload_b64, "mimeType": "audio/pcm;rate=16000"}}}))

        for off in range(0, len(burst), 8192):
            await send_frame(base64.b64encode(burst[off:off + 8192]).decode())
            await asyncio.sleep(0.24)
        sil_b64 = base64.b64encode(silence).decode()
        for _ in range(47):  # ~12 s of silent frames
            await send_frame(sil_b64)
            await asyncio.sleep(0.24)
        print("frames done; listening 8s more...", flush=True)
        try:
            await asyncio.wait_for(recv_task, timeout=8)
        except asyncio.TimeoutError:
            recv_task.cancel()
    print(f"message keys: {state['keys']}")
    print(f"inputTranscription: {''.join(state['in'])!r}")
    print(f"outputTranscription: {''.join(state['out'])!r}")
    print(f"reply audio bytes: {state['audio']}")


if __name__ == "__main__":
    asyncio.run(main())
