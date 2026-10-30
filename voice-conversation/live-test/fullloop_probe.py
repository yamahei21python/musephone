#!/usr/bin/env python3
"""Phase 1 full-loop proof (VM-side, phone client replaced by this script).

Live session (shipped config) -> user asks for a weather lookup ->
delegate_job fires -> ack instantly -> job POSTed to the real queue ->
the real Muse hook worker executes it -> result polled from
/results/unread -> injected into the Live session -> model speaks it ->
result ACKed -> session stopped. Timings printed at each hop.

Concurrency: exactly one receiver task pumps messages into an
asyncio.Queue; every phase consumes from that queue (two concurrent
recv() calls on one connection are an error in the websockets library).
"""
import asyncio
import base64
import http.client
import json
import struct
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
TOKEN_FILE = "/home/user/workspace/voice-system/.auth_token"
WS_BASE = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService."
           "BidiGenerateContentConstrained")
OUT_WAV = "/home/user/workspace/tools/live-test/fullloop.wav"


def mint_token():
    proc = subprocess.run([sys.executable, HELPER, "live-token"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"token mint failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout.strip())["token_name"]


def write_wav(path, pcm, rate=24000):
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt ")
        fh.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        fh.write(b"data" + struct.pack("<I", len(pcm)))
        fh.write(pcm)


class Queue:
    def __init__(self):
        self.token = open(TOKEN_FILE).read().strip()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=15)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + self.token}
        if data:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode() or "{}")


async def main():
    q = Queue()
    t_start = time.time()

    def log(msg):
        print(f"[{time.time() - t_start:6.1f}s] {msg}", flush=True)

    status, _ = q.call("POST", "/session/start", {})
    log(f"queue session/start -> {status}")
    job_id = None
    result_id = None
    try:
        token = mint_token()
        url = WS_BASE + "?access_token=" + urllib.parse.quote(token, safe="")
        audio = bytearray()
        first_audio_at = None
        injected_at = None
        async with websockets.connect(url, proxy=True, open_timeout=30) as ws:
            inbox = asyncio.Queue()

            async def pump():
                try:
                    while True:
                        inbox.put_nowait(await ws.recv())
                except Exception:
                    inbox.put_nowait(None)

            pump_task = asyncio.ensure_future(pump())

            async def next_msg(timeout):
                try:
                    raw = await asyncio.wait_for(inbox.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    return "timeout"
                if raw is None:
                    return "closed"
                return json.loads(raw)

            def absorb(msg):
                nonlocal first_audio_at
                sc = msg.get("serverContent") if isinstance(msg, dict) else None
                if sc:
                    for part in (sc.get("modelTurn") or {}).get("parts", []):
                        data = (part.get("inlineData") or {}).get("data")
                        if data:
                            if first_audio_at is None and injected_at is not None:
                                first_audio_at = time.time()
                            audio.extend(base64.b64decode(data))
                    return bool(sc.get("turnComplete"))
                return False

            await ws.send(json.dumps({"setup": {}}))
            await ws.send(json.dumps({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": "明日の横浜の天気を調べてください。"}]}],
                "turnComplete": True}}))
            log("user turn sent (weather lookup)")

            result_text = None
            deadline = time.time() + 300
            while time.time() < deadline and result_text is None:
                msg = await next_msg(3)
                if msg == "closed":
                    log("websocket closed while waiting")
                    break
                if isinstance(msg, dict):
                    if "toolCall" in msg:
                        for fc in msg["toolCall"].get("functionCalls", []):
                            if fc.get("name") != "delegate_job":
                                continue
                            instruction = (fc.get("args") or {}).get("instruction", "")
                            log(f"delegate_job received: {instruction[:60]}")
                            await ws.send(json.dumps({"toolResponse": {"functionResponses": [{
                                "id": fc.get("id"), "name": "delegate_job",
                                "response": {"result": "受け付けました。結果が用意できたらお伝えします。"},
                            }]}}))
                            st, created = q.call("POST", "/jobs", {
                                "client_job_id": fc.get("id"),
                                "kind": "task",
                                "payload": {"instruction": instruction},
                            })
                            job_id = (created.get("job") or {}).get("id")
                            log(f"job submitted -> {st} job_id={job_id}")
                    absorb(msg)
                if job_id and result_text is None:
                    st, unread = q.call("GET", "/results/unread")
                    for entry in unread.get("results", []):
                        if entry.get("id") == job_id or entry.get("job_id") == job_id:
                            res = entry.get("result") or {}
                            result_text = res.get("text") if isinstance(res, dict) else str(res)
                            result_id = entry.get("result_id") or entry.get("id")
                            log(f"worker result ready ({len(result_text or '')} chars): "
                                f"{(result_text or '')[:80]}")
            if result_text is None:
                log("TIMEOUT waiting for the worker result")
                pump_task.cancel()
                return
            injected_at = time.time()
            await ws.send(json.dumps({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": f"（ジョブ結果）{result_text}"}]}],
                "turnComplete": True}}))
            log("result injected into the Live session")
            end = time.time() + 40
            while time.time() < end:
                msg = await next_msg(max(1, end - time.time()))
                if msg in ("timeout", "closed"):
                    break
                if absorb(msg):
                    break
            ttfa = (first_audio_at - injected_at) if first_audio_at else None
            log(f"spoken result: {len(audio)}B audio total, injection->first-audio={ttfa}")
            if audio:
                write_wav(OUT_WAV, bytes(audio))
                log(f"audio saved: {OUT_WAV}")
            if result_id:
                st, _ = q.call("POST", f"/results/{result_id}/ack", {})
                log(f"result ack -> {st}")
            pump_task.cancel()
    finally:
        status, body = q.call("POST", "/session/stop", {"reason": "fullloop_done"})
        log(f"queue session/stop -> {status} {json.dumps(body, ensure_ascii=False)[:120]}")
    log("FULLLOOP DONE")


if __name__ == "__main__":
    asyncio.run(main())
