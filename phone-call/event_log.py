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

# 秘密キー判定は (1) 正規化キーの完全一致 (_SECRET_EXACT) →
# (2) 正規化キーの接尾辞一致 (_SECRET_SUFFIXES) の順で行う。
# 部分一致にしないのは author / keycode 等の無関係なキーを落とさないため。
# session 単体は許可: ログの相関に必要なセッション識別子で、値は
# mask_phone_uuid / sanitize でマスクされる。session_id / sessionId は
# 正規化後 "sessionid" 終端となり接尾辞 "sessionid" で除去される。
# *key (api_key / access_key / key 等) は完全一致 "key" または接尾辞
# "key" で除去する。
_SECRET_SUFFIXES = ("token", "auth", "secret", "password", "passwd", "pwd",
                    "credential", "cookie", "sessionid", "apikey", "key")
_SECRET_EXACT = {"key", "authorization"}
# 国内10〜11桁 (0始まり) と国際表記 (+81)。区切り文字を許容する
_PHONE_RE = re.compile(
    r"(?<![\d+])(?:"
    r"\(?\+?81(?:[\s\-().]*\d){9,10}"
    r"|\(?0(?:[\s\-().]*\d){9,10}"
    r")(?!\d)")
# sessionResumptionUpdateのnewHandle等、UUID形式の再開トークンを残さない
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
# MAC (colon区切り、bluezノード名のunderscore区切りにも対応)
_MAC_RE = re.compile(
    r"(?i)(?<![0-9a-f])([0-9a-f]{2}([:_])[0-9a-f]{2}"
    r"(?:\2[0-9a-f]{2}){4})(?![0-9a-f])")


def _norm_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _is_secret_key(key):
    """キーが秘密情報か判定する。

    判定規則:
      1. 正規化キー (小文字英数字のみ) が _SECRET_EXACT に完全一致 → 除去
         (key, authorization)。
      2. 正規化キーが _SECRET_SUFFIXES のいずれかで終わる → 除去
         (token/auth/secret/password/passwd/pwd/credential/cookie/
          sessionid/apikey/key)。*key は api_key・access_key 等すべて
          "key" 終端で除去される。
      3. 上記以外は保持。session 単体は許可 (セッション相関に必要な
         識別子で、値は mask_phone_uuid / sanitize でマスク処理)。
    """
    nk = _norm_key(key)
    if not nk:
        return False
    return nk in _SECRET_EXACT or any(nk.endswith(s) for s in _SECRET_SUFFIXES)


def _mask_phone(m):
    digits = re.sub(r"\D", "", m.group())
    return "***" + digits[-4:]


def _mask_mac(m):
    mac = m.group(1).upper()
    return "**:**:**:**:**:" + mac[-2:]


def mask_phone_uuid(text):
    text = _UUID_RE.sub(lambda m: "***" + m.group()[-4:], text)
    return _PHONE_RE.sub(_mask_phone, text)


def mask_text(text):
    return mask_phone_uuid(_MAC_RE.sub(_mask_mac, text))


def sanitize(obj):
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()
                if not _is_secret_key(k)}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, str):
        return mask_text(obj)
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
        self._closed = False
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        try:
            if os.path.getsize(path) > max_bytes:
                os.replace(path, path + ".1")
        except OSError:
            pass
        self._f = open(path, "a", buffering=1)

    def _ensure_open(self):
        if self._closed:
            return
        if self._f is None or self._f.closed:
            self._f = open(self.path, "a", buffering=1)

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
            if self._closed:
                return rec  # 終端後は no-op (再オープンしない)
            try:
                self._ensure_open()
                if self._f.tell() > self.max_bytes:
                    try:
                        self._f.close()
                        os.replace(self.path, self.path + ".1")
                    except (OSError, ValueError):
                        pass
                    # 回転失敗後も続行できるよう必ず再オープン
                    try:
                        self._ensure_open()
                    except OSError:
                        pass
                self._ensure_open()
                self._f.write(line)
            except (OSError, ValueError):
                try:
                    self._ensure_open()
                    self._f.write(line)
                except (OSError, ValueError):
                    pass
        return rec

    def close(self):
        """終端処理 (冪等)。以降の emit は no-op で再オープンしない。"""
        with self.lock:
            self._closed = True
            try:
                self._f.close()
            except Exception:
                pass
