#!/usr/bin/env python3
"""Probe 6: replay a PCM file under different activity-detection modes.

MODE=vad-high : token carries automaticActivityDetection with HIGH
                start/end sensitivity (default VAD otherwise ignores
                the phone's call audio entirely).
MODE=manual   : token disables automatic detection; the probe sends
                activityStart before the audio and activityEnd after,
                the documented workaround when "audio is accepted but
                produces no speech events".

Env: PCM_FILE (raw s16le 16 kHz), MODE.
"""
import asyncio
import base64
import json
import os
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
MODE = os.environ.get("MODE", "vad-high")
PCM_FILE = os.environ["PCM_FILE"]

EXTRA = {
    "vad-high": {"realtimeInputConfig": {"automaticActivityDetection": {
        "disabled": False,
        "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
        "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
        "prefixPaddingMs": 200,
        "silenceDurationMs": 500}}},
    "manual": {"realtimeInputConfig": {"automaticActivityDetection": {
        "disabled": True}}},
    # No env override: the manual-mode config must come from
    # live_config.json via the token issuers (the production path).
    "manual-config": {},
}


def mint_token():
    env = dict(os.environ, GEMINI_LIVE_EXTRA_SETUP=json.dumps(EXTRA[MODE]))
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60, env=env)
    return json.loads(proc.stdout.strip())["token_name"]


async def main():
    pcm = open(PCM_FILE, "rb").read()
    print(f"mode={MODE} file={PCM_FILE} ({len(pcm)/32000:.1f}s)", flush=True)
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
                tc = msg.get("toolCall") or {}
                for fc in tc.get("functionCalls", []):
                    state["keys"]["tool:" + fc.get("name", "?")] = 1

        recv_task = asyncio.create_task(receiver())
        for _ in range(40):
            if state["setup"]:
                break
            await asyncio.sleep(0.25)
        print(f"setupComplete: {state['setup']}", flush=True)
        if MODE.startswith("manual"):
            await ws.send(json.dumps({"realtimeInput": {"activityStart": {}}}))
        for off in range(0, len(pcm), 8192):
            chunk = pcm[off:off + 8192]
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(chunk).decode(),
                "mimeType": "audio/pcm;rate=16000"}}}))
            await asyncio.sleep(0.24)
        if MODE.startswith("manual"):
            await ws.send(json.dumps({"realtimeInput": {"activityEnd": {}}}))
        else:
            sil = base64.b64encode(b"\x00" * 8192).decode()
            for _ in range(12):
                await ws.send(json.dumps({"realtimeInput": {"audio": {
                    "data": sil, "mimeType": "audio/pcm;rate=16000"}}}))
                await asyncio.sleep(0.24)
        try:
            await asyncio.wait_for(recv_task, timeout=10)
        except asyncio.TimeoutError:
            recv_task.cancel()
    print(f"message keys: {state['keys']}")
    print(f"inputTranscription: {''.join(state['in'])!r}")
    print(f"outputTranscription: {''.join(state['out'])!r}")
    print(f"reply audio bytes: {state['audio']}")


if __name__ == "__main__":
    asyncio.run(main())
