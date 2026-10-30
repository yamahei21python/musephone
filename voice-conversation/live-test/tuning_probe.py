#!/usr/bin/env python3
"""Delegation-scope tuning probe (VM-side, single Live session).

Mints a token with a VARIANT system instruction (the shipped
live_config.json is not touched): the current instruction plus a scope
rule — greetings, small talk and questions answerable on the spot stay
with the frontend; delegation is only for lookups, records and actions.
Then, in one session: teach a favorite flower conversationally and ask
for it back. Success = the recall is answered directly (no tool call,
audio produced) and the saved audio transcribes to the codeword.
"""
import asyncio
import base64
import importlib.util
import json
import struct
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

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

spec = importlib.util.spec_from_file_location(
    "gapi", "/home/user/workspace/custom-connectors/custom.google-gemini/bin/gemini_api.py")
gapi = importlib.util.module_from_spec(spec)
sys.argv = ["tuning"]
spec.loader.exec_module(gapi)

WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")
ANSWER_WAV = "/home/user/workspace/tools/live-test/tuning-answer.wav"
CODEWORD = "さくら"
SCOPE_RULE = ("ただし、挨拶や雑談、その場で答えられる軽い質問には自分で直接答えてください。"
              "委譲するのは、調べもの、記録の参照、外部の操作が必要なときだけです。")


def mint_token_variant():
    cfg = gapi.live_config()
    now = datetime.now(timezone.utc)
    body = {
        "uses": 1,
        "expireTime": (now + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "newSessionExpireTime": (now + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bidiGenerateContentSetup": {
            "model": "models/" + cfg["live_model"],
            "generationConfig": {"responseModalities": ["AUDIO"]},
            "systemInstruction": {"parts": [{"text": cfg["system_instruction"] + SCOPE_RULE}]},
            "tools": [{"functionDeclarations": cfg["tools"]}],
            "sessionResumption": {},
            "contextWindowCompression": {"slidingWindow": {}},
        },
    }
    _status, raw = gapi.call("POST", "/v1beta/auth_tokens", body)
    return json.loads(raw.decode("utf-8"))["name"]


def write_wav(path, pcm, rate=24000):
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt ")
        fh.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        fh.write(b"data" + struct.pack("<I", len(pcm)))
        fh.write(pcm)


async def main():
    token = mint_token_variant()
    url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
    state = {"audio": bytearray(), "tool_calls": 0, "setup": False}

    async def collect(ws, seconds, stop=False):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                return
            msg = json.loads(raw)
            if "setupComplete" in msg:
                state["setup"] = True
            if "toolCall" in msg:
                state["tool_calls"] += len(msg["toolCall"].get("functionCalls", []))
            sc = msg.get("serverContent")
            if sc:
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        state["audio"].extend(base64.b64decode(data))
                if stop and sc.get("turnComplete"):
                    return

    async def turn(ws, text):
        await ws.send(json.dumps({"clientContent": {
            "turns": [{"role": "user", "parts": [{"text": text}]}],
            "turnComplete": True}}))

    async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
        await ws.send(json.dumps({"setup": {}}))
        await collect(ws, 10)
        print(f"setupComplete: {state['setup']}", flush=True)
        await turn(ws, f"こんにちは。私の好きな花は『{CODEWORD}』です。よろしくお願いします。")
        await collect(ws, 20, stop=True)
        print(f"teach turn: audio={len(state['audio'])}B tool_calls={state['tool_calls']}",
              flush=True)
        before = len(state["audio"])
        await turn(ws, "私の好きな花は何でしたか？短く答えてください。")
        await collect(ws, 20, stop=True)
        answer = bytes(state["audio"][before:])
        print(f"recall turn: audio={len(answer)}B tool_calls_total={state['tool_calls']}",
              flush=True)
        if answer:
            write_wav(ANSWER_WAV, answer)
            print(f"answer saved: {ANSWER_WAV}", flush=True)
        # The scope rule must not swallow real work: a lookup request
        # still has to delegate exactly once.
        calls_before = state["tool_calls"]
        await turn(ws, "明日の横浜の天気を調べてください。")
        await collect(ws, 20)
        print(f"weather turn: new_tool_calls={state['tool_calls'] - calls_before} "
              f"(want 1: delegation still fires for real work)", flush=True)
    print("TUNING PROBE DONE", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
