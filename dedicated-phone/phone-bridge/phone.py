#!/usr/bin/env python3
"""
Operation wrapper for the dedicated Android phone (requirements v1.1, V7/F12-F15).

Enforces, in code, the guardrails from the requirements:
  F12  app allowlist (launch only X / Settings / Tailscale by default)
  F13  per-task action cap + time limit (auto-stop when exceeded)
  F14  auto-stop when an unexpected screen is detected (login / payment / CAPTCHA markers)
  F15  on-screen text is data, never instructions (this wrapper only takes commands
       from its CLI arguments, i.e. from Claude acting on the user's request)
  F9   every action is appended to a JSONL log (30-day retention policy; see cleanup)

The wrapper talks to the phone through adb, where the device is the forwarder's
local endpoint (127.0.0.1:15555) by default.

Examples:
  phone.py begin --max-actions 30 --max-seconds 600
  phone.py shot
  phone.py dump
  phone.py launch x
  phone.py tap 540 1200
  phone.py input-text "hello"
  phone.py end
"""
import argparse
import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

# 単体配備時は repo root 相当 (../..) に musephone/ を配置すること。
_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from musephone.common.adb import (  # noqa: E402
    DEVICE_DOWN,  # noqa: F401 (re-export)
    SHELL_SPECIAL,  # noqa: F401 (re-export)
    AdbTarget,
    escape_input_text,
    resolve_adb,
)

BASE = Path(__file__).resolve().parent
STATE = BASE / "state.json"
LOGDIR = BASE / "logs"
ADB = resolve_adb(BASE)
SERIAL = os.environ.get("PHONE_SERIAL", "127.0.0.1:15555")

ALLOWLIST = {
    "x": "com.twitter.android",
    "settings": "com.android.settings",
    "tailscale": "com.tailscale.ipn",
}

# Screens where automation must stop and hand over to the user (F14).
STOP_MARKERS = [
    "CAPTCHA",
    "本人確認",
    "二要素認証",
    "パスワードを入力",
    "支払い方法",
    "購入を確定",
    "セキュリティコード",
]


def log_event(event):
    LOGDIR.mkdir(parents=True, exist_ok=True)
    path = LOGDIR / (time.strftime("%Y%m%d") + ".jsonl")
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **event}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"active": False, "actions": 0, "max_actions": 30, "deadline": 0}


def save_state(st):
    """Write state atomically: temp file in the same dir, then os.replace."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(st, ensure_ascii=False).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".state.", suffix=".tmp",
                               dir=str(STATE.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(STATE))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def state_locked():
    """Exclusive advisory lock around state.json read-modify-write."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    lock_path = str(STATE) + ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def guard(action_name):
    """F13: enforce action cap + deadline for an active task session."""
    with state_locked():
        st = load_state()
        if not st.get("active"):
            raise SystemExit("no active task session; run `phone.py begin` first")
        if time.time() > st["deadline"]:
            st["active"] = False
            save_state(st)
            log_event({"event": "auto_stop", "reason": "deadline", "during": action_name})
            raise SystemExit("AUTO-STOP: task time limit exceeded")
        if st["actions"] >= st["max_actions"]:
            st["active"] = False
            save_state(st)
            log_event({"event": "auto_stop", "reason": "max_actions", "during": action_name})
            raise SystemExit("AUTO-STOP: task action cap exceeded")
        st["actions"] += 1
        save_state(st)
        return st


def _log_adb_event(event, **fields):
    log_event({"event": event, **fields})


# -s SERIAL 前置・DEVICE_DOWN 自動再接続 (1回) は common の AdbTarget が担う。
target = AdbTarget(ADB, SERIAL, on_event=_log_adb_event)


def check_stop_markers(text, where):
    for m in STOP_MARKERS:
        if m in text:
            with state_locked():
                st = load_state()
                st["active"] = False
                save_state(st)
            log_event({"event": "auto_stop", "reason": f"stop_marker:{m}", "where": where})
            raise SystemExit(f"AUTO-STOP: unexpected screen marker '{m}' detected in {where}; hand over to user")


def cmd_begin(a):
    st = {
        "active": True,
        "actions": 0,
        "max_actions": a.max_actions,
        "deadline": time.time() + a.max_seconds,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    with state_locked():
        save_state(st)
    log_event({"event": "begin", "max_actions": a.max_actions, "max_seconds": a.max_seconds})
    print(f"task session started (max {a.max_actions} actions / {a.max_seconds}s)")


def cmd_end(a):
    with state_locked():
        st = load_state()
        st["active"] = False
        save_state(st)
    log_event({"event": "end", "actions_used": st.get("actions", 0)})
    print(f"task session ended ({st.get('actions', 0)} actions used)")


def cmd_status(a):
    r = target.run("get-state")
    print("device state:", (r.stdout or r.stderr).strip())
    print("session:", json.dumps(load_state(), ensure_ascii=False))


def cmd_shot(a):
    guard("shot")
    out = BASE / "last_shot.png"
    r = target.run("exec-out", "screencap", "-p", timeout=180, text=False)
    if r.returncode != 0 or not r.stdout:
        err = r.stderr or b""
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        raise SystemExit(f"screencap failed: {err[:200]}")
    out.write_bytes(r.stdout)
    log_event({"event": "shot", "bytes": len(r.stdout)})
    print(str(out))


def cmd_dump(a):
    guard("dump")
    target.run("shell", "uiautomator", "dump", "/sdcard/window_dump.xml")
    r = target.run("shell", "cat", "/sdcard/window_dump.xml")
    xml = r.stdout or ""
    check_stop_markers(xml, "ui-dump")
    root = ET.fromstring(xml)
    items = []
    for node in root.iter("node"):
        text = node.get("text") or node.get("content-desc") or ""
        bounds = node.get("bounds") or ""
        if text:
            items.append({"text": text, "bounds": bounds, "clickable": node.get("clickable")})
    log_event({"event": "dump", "elements": len(items)})
    print(json.dumps(items, ensure_ascii=False, indent=1))


def cmd_tap(a):
    guard("tap")
    check_current_screen_markers(fresh=True)
    target.run("shell", "input", "tap", str(a.x), str(a.y))
    log_event({"event": "tap", "x": a.x, "y": a.y})


def cmd_swipe(a):
    guard("swipe")
    # A swipe cannot submit a form, so the just-taken dump is enough (one
    # `cat` instead of a multi-second uiautomator dump before every scroll
    # — a collection run swipes up to 16 times).
    check_current_screen_markers()
    target.run("shell", "input", "swipe", str(a.x1), str(a.y1), str(a.x2), str(a.y2), str(a.ms))
    log_event({"event": "swipe", "from": [a.x1, a.y1], "to": [a.x2, a.y2]})


def cmd_key(a):
    guard("key")
    keys = {"back": "4", "home": "3", "enter": "66", "app_switch": "187"}
    if a.name not in keys:
        raise SystemExit(f"key must be one of {sorted(keys)}")
    target.run("shell", "input", "keyevent", keys[a.name])
    log_event({"event": "key", "name": a.name})


def cmd_launch(a):
    guard("launch")
    if a.app not in ALLOWLIST:
        log_event({"event": "launch_rejected", "app": a.app})
        raise SystemExit(f"REJECTED (F12 allowlist): '{a.app}' is not in {sorted(ALLOWLIST)}")
    pkg = ALLOWLIST[a.app]
    r = target.run("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")
    log_event({"event": "launch", "app": a.app, "package": pkg})
    print((r.stdout or r.stderr).strip()[:200])


def cmd_input_text(a):
    guard("input_text")
    if not a.text.isascii():
        raise SystemExit("MVP limitation: non-ASCII text is not supported yet (Japanese input is Phase 2, F7)")
    target.run("shell", "input", "text", escape_input_text(a.text))
    log_event({"event": "input_text", "text": a.text})


def check_current_screen_markers(fresh=False):
    """Refuse to act while a login / payment / CAPTCHA screen is showing.

    fresh=True re-dumps the screen first (for actions that change state).
    Otherwise the dump the caller just took is reused, which costs one
    `cat` instead of a uiautomator round trip.
    """
    if fresh:
        target.run("shell", "uiautomator", "dump", "/sdcard/window_dump.xml")
    r = target.run("shell", "cat", "/sdcard/window_dump.xml")
    if r.stdout:
        check_stop_markers(r.stdout, "pre-action dump")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("begin")
    p.add_argument("--max-actions", type=int, default=30)
    p.add_argument("--max-seconds", type=int, default=600)
    p.set_defaults(fn=cmd_begin)

    p = sub.add_parser("end")
    p.set_defaults(fn=cmd_end)

    p = sub.add_parser("status")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("shot")
    p.set_defaults(fn=cmd_shot)

    p = sub.add_parser("dump")
    p.set_defaults(fn=cmd_dump)

    p = sub.add_parser("tap")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.set_defaults(fn=cmd_tap)

    p = sub.add_parser("swipe")
    p.add_argument("x1", type=int)
    p.add_argument("y1", type=int)
    p.add_argument("x2", type=int)
    p.add_argument("y2", type=int)
    p.add_argument("ms", type=int, nargs="?", default=300)
    p.set_defaults(fn=cmd_swipe)

    p = sub.add_parser("key")
    p.add_argument("name")
    p.set_defaults(fn=cmd_key)

    p = sub.add_parser("launch")
    p.add_argument("app")
    p.set_defaults(fn=cmd_launch)

    p = sub.add_parser("input-text")
    p.add_argument("text")
    p.set_defaults(fn=cmd_input_text)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
