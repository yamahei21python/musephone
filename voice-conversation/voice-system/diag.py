#!/usr/bin/env python3
"""Structured, self-masking diagnostics for the voice system.

設計: DESIGN.md §6（診断）

Ported from kaiwa's server/lib/logger.js. Two responsibilities:

1. ``mask_fields()`` is a *defence layer* over call sites. The rule stays
   "log metadata only" (ids, counts, byte lengths, close codes), but the
   call site that forgets is now caught here instead of shipping a token
   to the journal. Credential-shaped keys are replaced wholesale;
   oversized values (audio bodies) collapse to a length marker.

2. ``log_event()`` emits one JSON line per event. JSONL is what makes a
   phone that has been offline for a day inspectable afterwards: every
   line is greppable by ``evt`` and parseable without a schema.

Output goes to stderr because both consumers already capture it (systemd
journal for the queue, relay.log for the relay's launcher). Set
``DIAG_FILE`` to also append to a file, and ``DIAG_LEVEL`` to filter.
"""
import json
import os
import re
import sys
import time

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 100}
_LEVEL = _LEVELS.get(os.environ.get("DIAG_LEVEL", "info").lower(), 20)
_FILE = os.environ.get("DIAG_FILE") or ""

# Anything whose *name* looks like a credential is masked without asking.
# `token_name` is included on purpose: it is not the secret itself, but a
# Gemini ephemeral token name is single-use and enough to hijack a call.
MASK_KEY_RE = re.compile(
    r"^(api_?key|authorization|auth|bearer|access_token|refresh_token"
    r"|token|token_name|password|passwd|secret|cookie|device_token)$",
    re.IGNORECASE,
)

MAX_FIELD_LEN = 512       # longer than any metadata we legitimately log
MAX_LIST_ITEMS = 20


def _mask_value(value):
    if isinstance(value, (bytes, bytearray)):
        return "[BINARY %dB]" % len(value)
    if isinstance(value, str):
        return value if len(value) <= MAX_FIELD_LEN else "[OVERSIZE]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [_mask_value(v) for v in list(value)[:MAX_LIST_ITEMS]]
    if isinstance(value, dict):
        return mask_fields(value)
    return str(value)[:MAX_FIELD_LEN]


def mask_fields(fields):
    """Return a copy of ``fields`` safe to log."""
    if not isinstance(fields, dict):
        return {}
    out = {}
    for key, value in fields.items():
        name = str(key)
        if MASK_KEY_RE.match(name):
            out[name] = "[MASKED]"
        else:
            out[name] = _mask_value(value)
    return out


def log_event(evt, fields=None, level="info"):
    """Emit one JSON line. Never raises: diagnostics must not break a call."""
    if _LEVELS.get(level, 20) < _LEVEL:
        return
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "level": level,
        "evt": evt,
    }
    record.update(mask_fields(fields or {}))
    try:
        line = json.dumps(record, ensure_ascii=False)
    except (TypeError, ValueError):
        line = json.dumps({"ts": record["ts"], "level": level, "evt": evt,
                           "error": "unserialisable_fields"})
    print(line, file=sys.stderr, flush=True)
    if _FILE:
        try:
            with open(_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def client_event(evt, fields=None):
    """Record something the *browser* reported (POST /diag).

    Warn level: client-side events are rare, and when one arrives it is
    almost always the interesting line in the log.
    """
    name = str(evt).strip()[:64] or "unknown"
    log_event("client_" + name, fields, level="warn")
