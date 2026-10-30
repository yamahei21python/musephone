#!/usr/bin/env python3
"""Session-resumption probe for Route C (VM-side, no phone).

Session 1: connect with a fresh constrained token, teach the model a
codeword, capture the sessionResumption handle (value never printed).
Session 2: connect with a NEW token plus the saved handle, ask for the
codeword back. The reply audio is saved for an STT check: if the spoken
answer contains the codeword, context survived the reconnect.

Tool calls are acked immediately in both sessions; in session 2 nothing
is injected, so a correct codeword can only come from session memory.
"""
import asyncio
import base64
import json
import os
import struct
import subprocess
import sys
import time
import urllib.parse

import websockets
import websockets.client as _ws_client

# Google's 101 response carries "Connection: close"; relax that one
# check (measured 2026-10-29, same as live_probe.py).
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
ANSWER_WAV = "/home/user/workspace/tools/live-test/resume-answer.wav"
CODEWORD = "さくら"


def _mint_token_default():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"token mint failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout.strip())["token_name"]


# TUNED=1: use the delegation-scope variant instruction (tuning_probe),
# which keeps fact recall in the frontend so context retention across
# the reconnect becomes observable in the spoken answer.
if os.environ.get("TUNED"):
    from tuning_probe import mint_token_variant as mint_token
else:
    mint_token = _mint_token_default


def write_wav(path, pcm, rate=24000):
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt ")
        fh.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        fh.write(b"data" + struct.pack("<I", len(pcm)))
        fh.write(pcm)


class Session:
    def __init__(self):
        self.audio = bytearray()
        self.handle = None
        self.setup_complete = False
        self.tool_calls = 0
        self.acked = set()

    async def collect(self, ws, seconds, stop_on_turn_complete=False, inject=None):
        deadline = time.time() + seconds
        turn_done = False
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            if "setupComplete" in msg:
                self.setup_complete = True
            upd = msg.get("sessionResumptionUpdate")
            if upd and upd.get("newHandle"):
                self.handle = upd["newHandle"]
            if "toolCall" in msg:
                for fc in msg["toolCall"].get("functionCalls", []):
                    self.tool_calls += 1
                    if fc.get("id") not in self.acked:
                        self.acked.add(fc.get("id"))
                        await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                            "id": fc.get("id"), "name": fc.get("name"),
                            "response": {"result": "受け付けました。結果が用意できたらお伝えします。"},
                        }]}}))
                        if inject:
                            await send_turn(ws, inject)
            sc = msg.get("serverContent")
            if sc:
                turn = sc.get("modelTurn") or {}
                for part in turn.get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        self.audio.extend(base64.b64decode(data))
                if sc.get("turnComplete"):
                    turn_done = True
                    if stop_on_turn_complete:
                        return True
        return turn_done


async def send_turn(ws, text):
    await ws.send(json.dumps({
        "clientContent": {
            "turns": [{"role": "user", "parts": [{"text": text}]}],
            "turnComplete": True,
        }
    }))


async def connect(setup):
    token = mint_token()
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    ws = await websockets.connect(url, proxy=True, open_timeout=30)
    await ws.send(json.dumps({"setup": setup}))
    return ws


async def main():
    s1 = Session()
    ws = await connect({})
    await s1.collect(ws, 10)
    print(f"session1 setupComplete: {s1.setup_complete}", flush=True)
    await send_turn(ws, f"こんにちは。私の好きな花は『{CODEWORD}』です。よろしくお願いします。")
    await s1.collect(ws, 20, stop_on_turn_complete=True,
                     inject="（ジョブ結果）好きな花を記録しました。")
    print(f"session1: audio={len(s1.audio)}B tool_calls={s1.tool_calls} "
          f"handle={'yes len=' + str(len(s1.handle)) if s1.handle else 'NONE'}", flush=True)
    handle = s1.handle
    await ws.close()
    if not handle:
        print("RESUME TEST ABORTED: no handle issued", flush=True)
        return

    await asyncio.sleep(2)
    s2 = Session()
    ws = await connect({"sessionResumption": {"handle": handle}})
    await s2.collect(ws, 10)
    print(f"session2 setupComplete (with handle): {s2.setup_complete}", flush=True)
    await send_turn(ws, "私の好きな花は何でしたか？短く答えてください。")
    done = await s2.collect(ws, 25, stop_on_turn_complete=True)
    print(f"session2: audio={len(s2.audio)}B tool_calls={s2.tool_calls} turn_complete={done}",
          flush=True)
    if s2.audio:
        write_wav(ANSWER_WAV, bytes(s2.audio))
        print(f"answer audio saved: {ANSWER_WAV}", flush=True)
    await ws.close()
    print("RESUME PROBE DONE", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
