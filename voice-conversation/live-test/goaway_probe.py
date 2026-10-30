#!/usr/bin/env python3
"""GoAway watch (Phase 1.5): hold one Live session open with a short
turn every 90 seconds, log every server message type with elapsed
time, and when goAway arrives, reconnect immediately with the saved
handle and a fresh token (the production renewal flow), verify
setupComplete plus one spoken reply, then exit. Hard cap 16 minutes.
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
WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")
CAP_SEC = 16 * 60


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"token mint failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout.strip())["token_name"]


async def connect(setup):
    token = mint_token()
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    ws = await websockets.connect(url, proxy=True, open_timeout=30)
    await ws.send(json.dumps({"setup": setup}))
    return ws


async def main():
    t0 = time.time()

    def log(msg):
        print(f"[{time.time() - t0:7.1f}s] {msg}", flush=True)

    handle = None
    ws = await connect({})
    log("session open")
    next_ping = time.time() + 5
    goaway_at = None
    acked = set()
    while time.time() - t0 < CAP_SEC:
        timeout = max(1.0, min(20.0, next_ping - time.time()))
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        except asyncio.TimeoutError:
            raw = None
        except Exception as exc:
            # Abnormal close (v1 died here on a 1011 with no goAway):
            # the production client reconnects on ANY disconnect, so
            # fall through to the same renewal path.
            log(f"connection ended abnormally: {type(exc).__name__}: {str(exc)[:140]}")
            break
        if raw is not None:
            msg = json.loads(raw)
            kinds = [k for k in msg.keys()]
            upd = msg.get("sessionResumptionUpdate")
            if upd and upd.get("newHandle"):
                handle = upd["newHandle"]
            if "toolCall" in msg:
                # v1 never acked and the session later died with 1011;
                # F12 forbids holding tool calls unanswered. Ack at once.
                for fc in msg["toolCall"].get("functionCalls", []):
                    if fc.get("id") not in acked:
                        acked.add(fc.get("id"))
                        await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                            "id": fc.get("id"), "name": fc.get("name"),
                            "response": {"result": "受け付けました。結果が用意できたらお伝えします。"},
                        }]}}))
                        log(f"toolCall acked: {fc.get('name')}")
            if "goAway" in msg:
                goaway_at = time.time() - t0
                log(f"goAway received: {json.dumps(msg['goAway'])[:120]}")
                break
            log(f"msg: {kinds}")
        if time.time() >= next_ping:
            await ws.send(json.dumps({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": "テスト"}]}],
                "turnComplete": True}}))
            log("ping turn sent")
            next_ping = time.time() + 90
    if goaway_at is None:
        log(f"session ended without goAway (see above); handle={'yes' if handle else 'none'}; "
            "attempting renewal anyway")
    await ws.close()
    ws = await connect({"sessionResumption": {"handle": handle}} if handle else {})
    log("reconnected with handle; waiting for setupComplete")
    setup_ok = False
    audio = 0
    deadline = time.time() + 30
    await ws.send(json.dumps({"clientContent": {
        "turns": [{"role": "user", "parts": [{"text": "こんにちは、聞こえますか？"}]}],
        "turnComplete": True}}))
    while time.time() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
        except asyncio.TimeoutError:
            break
        msg = json.loads(raw)
        if "setupComplete" in msg:
            setup_ok = True
        sc = msg.get("serverContent")
        if sc:
            for part in (sc.get("modelTurn") or {}).get("parts", []):
                data = (part.get("inlineData") or {}).get("data")
                if data:
                    audio += len(base64.b64decode(data))
            if sc.get("turnComplete"):
                break
    log(f"renewal: setupComplete={setup_ok} audio_bytes={audio}")
    await ws.close()
    log("GOAWAY PROBE DONE")


if __name__ == "__main__":
    asyncio.run(main())
