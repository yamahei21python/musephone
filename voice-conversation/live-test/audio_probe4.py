#!/usr/bin/env python3
"""Probe 4: replay the PHONE's own tee'd frames (fetched from the relay)
through a fresh Live session, exactly as probe 2/3 do. If Live answers
these frames from the VM, the frames are fine and the phone session is
at fault; if Live ignores them too, the frames carry a defect."""
import asyncio
import base64
import json
import subprocess
import sys
import urllib.request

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


def fetch_phone_frames():
    token = open("/home/user/workspace/voice-system/.auth_token").read().strip()
    req = urllib.request.Request("http://127.0.0.1:18765/debug/pcm")
    req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


async def main():
    pcm = fetch_phone_frames()
    print(f"phone frames: {len(pcm)} bytes = {len(pcm)/32000:.1f}s of audio", flush=True)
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
        print(f"setupComplete: {state['setup']}; replaying phone frames", flush=True)
        # Same frame size and pacing as the client/probe 3.
        for off in range(0, len(pcm), 8192):
            chunk = pcm[off:off + 8192]
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(chunk).decode(),
                "mimeType": "audio/pcm;rate=16000"}}}))
            await asyncio.sleep(0.24)
        # A few seconds of trailing silence frames, then listen.
        sil = base64.b64encode(b"\x00" * 8192).decode()
        for _ in range(12):
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": sil, "mimeType": "audio/pcm;rate=16000"}}}))
            await asyncio.sleep(0.24)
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
