#!/usr/bin/env python3
"""VM-side Route C Live session PoC (no phone involved).

Mints a constrained ephemeral token through the Gemini connector helper,
opens the constrained WebSocket endpoint, verifies setup, a Japanese
audio reply, and — if the model cooperates — the delegate_job tool_call
plus result-injection flow that the voice design is built on.

Secrets hygiene: the token value and any resumption handle are never
printed; only lengths and success flags are reported.
"""
import asyncio
import base64
import json
import struct
import subprocess
import sys
import time
import urllib.parse

import websockets
import websockets.client as _ws_client

# Measured 2026-10-29: Google's Live frontend answers the upgrade with
# "HTTP/1.1 101 Switching Protocols" but sends "Connection: close" instead
# of "Connection: Upgrade". Browsers accept this; the strict websockets
# library rejects it (InvalidUpgrade). Relax exactly that one token check
# for this probe: the remaining checks (101, Upgrade: websocket,
# Sec-WebSocket-Accept) still validate the handshake fully.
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
OUT_WAV = "/home/user/workspace/tools/live-test/last-live-reply.wav"


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"token mint failed: {proc.stderr.strip()[:200]}")
    try:
        name = json.loads(proc.stdout.strip())["token_name"]
    except (ValueError, KeyError, TypeError):
        raise SystemExit(f"unexpected helper output: {proc.stdout.strip()[:200]}")
    if not name:
        raise SystemExit("helper returned an empty token name")
    return name


def write_wav(path, pcm, rate=24000):
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt ")
        fh.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        fh.write(b"data" + struct.pack("<I", len(pcm)))
        fh.write(pcm)


class Probe:
    def __init__(self):
        self.audio = bytearray()
        self.audio_first_at = None
        self.turn_complete = False
        self.tool_calls = []
        self.acked = set()
        self.handle_seen = False
        self.setup_complete = False
        self.errors = []

    async def collect(self, ws, seconds, stop_on_turn_complete=False, auto_ack=False):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            if "setupComplete" in msg:
                self.setup_complete = True
            if "sessionResumptionUpdate" in msg:
                upd = msg["sessionResumptionUpdate"]
                if upd.get("newHandle"):
                    self.handle_seen = True
            if "toolCall" in msg:
                for fc in msg["toolCall"].get("functionCalls", []):
                    self.tool_calls.append(fc)
                    print(f"  toolCall: {fc.get('name')} args="
                          f"{json.dumps(fc.get('args', {}), ensure_ascii=False)[:160]}",
                          flush=True)
                    if auto_ack and fc.get("id") not in self.acked:
                        await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                            "id": fc.get("id"), "name": fc.get("name"),
                            "response": {"result": "受け付けました。結果が用意できたらお伝えします。"},
                        }]}}))
                        self.acked.add(fc.get("id"))
            sc = msg.get("serverContent")
            if sc:
                turn = sc.get("modelTurn") or {}
                for part in turn.get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        if self.audio_first_at is None:
                            self.audio_first_at = time.time()
                        self.audio.extend(base64.b64decode(data))
                if sc.get("turnComplete"):
                    self.turn_complete = True
                    if stop_on_turn_complete:
                        return
            if "error" in msg:
                self.errors.append(str(msg["error"])[:200])


async def send_turn(ws, text):
    await ws.send(json.dumps({
        "clientContent": {
            "turns": [{"role": "user", "parts": [{"text": text}]}],
            "turnComplete": True,
        }
    }))


async def main():
    t0 = time.time()
    token = mint_token()
    print(f"token minted ({len(token)} chars, value not shown)", flush=True)
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    probe = Probe()
    async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
        print(f"websocket open after {time.time() - t0:.1f}s", flush=True)
        await ws.send(json.dumps({"setup": {}}))
        await probe.collect(ws, 10)
        print(f"setupComplete: {probe.setup_complete}", flush=True)

        async def run_phase(label, user_text):
            """Send one user turn; ack delegations instantly (as the real
            client does), inject a canned result for each, and measure
            the spoken audio that comes back."""
            start_audio = len(probe.audio)
            calls_before = len(probe.tool_calls)
            ta = time.time()
            probe.audio_first_at = None
            await send_turn(ws, user_text)
            await probe.collect(ws, 20, auto_ack=True)
            for fc in probe.tool_calls[calls_before:]:
                instruction = (fc.get("args") or {}).get("instruction", "")
                if "天気" in instruction:
                    result = "（ジョブ結果）明日の横浜の天気は晴れ、最高気温は18度、最低気温は9度です。"
                else:
                    result = "（ジョブ結果）こんにちは、聞こえています。"
                await send_turn(ws, result)
                probe.turn_complete = False
                await probe.collect(ws, 25, stop_on_turn_complete=True, auto_ack=True)
            got = len(probe.audio) - start_audio
            ttfa = (probe.audio_first_at - ta) if probe.audio_first_at else None
            print(f"{label}: audio_bytes={got} (~{got / 48000:.1f}s) ttfa={ttfa} "
                  f"new_tool_calls={len(probe.tool_calls) - calls_before} "
                  f"handle_seen={probe.handle_seen}", flush=True)
            return got

        await run_phase("phase A (greeting)",
                        "こんにちは、聞こえますか？一言で短く返事をしてください。")
        await run_phase("phase B (weather delegation)",
                        "明日の横浜の天気を調べてください。")
        if probe.audio:
            write_wav(OUT_WAV, bytes(probe.audio))
            print(f"session audio saved: {OUT_WAV} ({len(probe.audio)} bytes pcm)", flush=True)
        if probe.errors:
            print(f"errors seen: {probe.errors}", flush=True)
    print(f"PROBE DONE in {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
