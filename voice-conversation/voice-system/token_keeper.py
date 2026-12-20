#!/usr/bin/env python3
"""Keeps the phone relay's Gemini Live token mailbox stocked.

The relay cannot mint tokens (it has no API key), and every Live
(re)connect consumes one, so an empty mailbox silently drops the client to
jobs-only mode. Until now an operator had to deposit tokens by hand.

This service tops the mailbox up to --target and idles otherwise:

  queue  POST /token/live   -> {"token_name": "auth_tokens/..."}
  relay  GET  /token/state  -> {"count": n}      (non-consuming probe)
  relay  POST /sync/token   -> stores it (cap 5, 25 min TTL)

Usage:
  token_keeper.py [--interval 120] [--target 2] [--once]
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

import retry

BASE = os.path.dirname(os.path.abspath(__file__))
QUEUE = os.environ.get("QUEUE_URL", "http://127.0.0.1:8765")
RELAY = os.environ.get("RELAY_URL", "http://127.0.0.1:18765")
TOKEN_PATH = os.path.join(BASE, ".auth_token")
MAILBOX_CAPACITY = 5   # the relay's FIFO cap; targeting more can never succeed
MINT_PAUSE = 0.2       # pause between mints when topping up several tokens


def device_token():
    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


TOKEN = device_token()


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} token-keeper: {msg}", flush=True)


def call(base, method, path, body=None, timeout=25):
    """Return (status, payload, retry_after_seconds).

    retry_after is None when the server did not send a Retry-After
    header, so the caller can fall back to exponential backoff.
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, _json(r.read()), _hint(r.headers)
    except urllib.error.HTTPError as e:
        try:
            payload = _json(e.read())
        except ValueError:
            payload = {}
        return e.code, payload, _hint(e.headers)
    except OSError as e:
        return None, {"error": str(e)}, None


def _json(raw):
    return json.loads(raw.decode() or "{}")


def _hint(headers):
    try:
        return retry.retry_after_seconds(headers.get("Retry-After"))
    except (AttributeError, TypeError):
        return None


def stock_level():
    """Tokens currently usable, or None when the relay cannot report it."""
    code, data, _ = call(RELAY, "GET", "/token/state")
    if code == 200 and isinstance(data.get("count"), int):
        return data["count"]
    return None


def _hint_headers(hint):
    class _H:
        def get(self, name):
            if name == "Retry-After" and hint is not None:
                return str(hint)
            return None
    return _H()


def top_up(attempt=0):
    """Mint one token into the relay mailbox. Returns (ok, wait_seconds).

    wait_seconds is set when the queue asked us to slow down; the caller
    sleeps that long instead of its normal interval. ``attempt`` feeds the
    exponential backoff when the server sends no Retry-After header.
    """
    code, data, hint = call(QUEUE, "POST", "/token/live")
    if code == 423:
        log("queue is stopped; not minting")
        return False, hint or 120.0
    if code in retry.RETRYABLE_STATUS:
        wait = retry.wait_for(code, _hint_headers(hint), attempt=attempt)
        log(f"queue busy ({code}); backing off {wait:.0f}s")
        return False, wait
    if code != 200 or not data.get("token_name"):
        log(f"mint failed: {code} {data}")
        return False, None
    rcode, rdata, _ = call(RELAY, "POST", "/sync/token",
                           {"token_name": data["token_name"]})
    if rcode != 200:
        log(f"relay refused the token: {rcode} {rdata}")
        return False, None
    log(f"stocked one token (relay stack: {rdata.get('stack', '?')})")
    return True, None


def arg(name, default):
    if name in sys.argv:
        return sys.argv[sys.argv.index(name) + 1]
    return default


def main():
    once = "--once" in sys.argv
    interval = float(arg("--interval", 120))
    target = max(0, min(int(arg("--target", 2)), MAILBOX_CAPACITY))
    if not TOKEN:
        raise SystemExit(f"device token not found: {TOKEN_PATH}")
    log(f"started (queue={QUEUE}, relay={RELAY}, interval={interval}s, target={target})")
    attempt = 0
    while True:
        wait = interval
        try:
            level = stock_level()
            if level is None:
                # Older relay without /token/state: mint blind and let the
                # relay's own cap + 25 min TTL bound the stack.
                ok, wait = top_up(attempt)
                attempt = 0 if ok else attempt + 1
            elif level < target:
                log(f"mailbox low ({level}/{target})")
                # Bounded top-up: at most the missing slots (capacity was
                # clamped above), and stop as soon as the reported count
                # does not grow — a stale/legacy /token/state must not turn
                # this into an endless mint loop.
                budget = max(0, target - level)
                while level is not None and level < target and budget > 0:
                    ok, hint = top_up(attempt)
                    if not ok:
                        # Honour the server's Retry-After instead of
                        # knocking again on the next fixed tick.
                        wait = hint if hint is not None else interval
                        attempt = attempt + 1 if hint is not None else 0
                        break
                    attempt = 0
                    budget -= 1
                    new_level = stock_level()
                    if new_level is None or new_level <= level:
                        if new_level is not None:
                            log(f"mailbox did not grow ({level} -> {new_level}); stopping this cycle")
                        level = new_level
                        break
                    level = new_level
                    if level < target and budget > 0:
                        time.sleep(MINT_PAUSE)
        except Exception as e:  # a bad cycle must not kill the service
            log(f"cycle error: {e}")
        if once:
            return
        time.sleep(wait if wait is not None else interval)


if __name__ == "__main__":
    main()
