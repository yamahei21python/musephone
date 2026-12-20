#!/usr/bin/env python3
"""構造化イベントログ (JSONL)。VM/Pi共通。

各行: {"ts": ISO8601壁時計, "t_rel": セッション開始からの秒,
       "side": "vm"|"pi", "session": id, "event": 名前, "data": {...}}
秘密対策: token/auth/key等のキーは落とし、電話番号らしい文字列は
末尾4桁だけ残してマスクする。肥大防止: max_bytes超で1世代退避。
"""
import datetime
import json
import os
import re
import threading
import time

_SECRET_KEYS = ("token", "auth", "key", "secret", "password", "credential")
_PHONE_RE = re.compile(r"\b0\d{9,10}\b")
# sessionResumptionUpdateのnewHandle等、UUID形式の再開トークンを残さない
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def sanitize(obj):
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()
                if not any(s in k.lower() for s in _SECRET_KEYS)}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, str):
        obj = _UUID_RE.sub(lambda m: "***" + m.group()[-4:], obj)
        return _PHONE_RE.sub(lambda m: "***" + m.group()[-4:], obj)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return sanitize(str(obj))


class EventLog:
    def __init__(self, path, side, session=None, max_bytes=2_000_000):
        self.path = path
        self.side = side
        self.session = session or datetime.datetime.now().strftime(
            "%Y%m%d-%H%M%S")
        self.max_bytes = max_bytes
        self.t0 = time.monotonic()
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        try:
            if os.path.getsize(path) > max_bytes:
                os.replace(path, path + ".1")
        except OSError:
            pass
        self._f = open(path, "a", buffering=1)

    def emit(self, event, data=None):
        rec = {
            "ts": datetime.datetime.now(datetime.timezone.utc)
                  .astimezone().isoformat(timespec="milliseconds"),
            "t_rel": round(time.monotonic() - self.t0, 3),
            "side": self.side,
            "session": self.session,
            "event": event,
            "data": sanitize(data or {}),
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self.lock:
            try:
                if self._f.tell() > self.max_bytes:
                    self._f.close()
                    os.replace(self.path, self.path + ".1")
                    self._f = open(self.path, "a", buffering=1)
                self._f.write(line)
            except OSError:
                pass
        return rec

    def close(self):
        with self.lock:
            try:
                self._f.close()
            except Exception:
                pass
