#!/usr/bin/env python3
"""Delete phone-bridge logs and working screenshots older than 30 days
(the retention period provisionally agreed with the user on 2026-10-28).
Search result JSONs are research outputs and are NOT touched."""
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
RETENTION_DAYS = 30
now = time.time()
limit = RETENTION_DAYS * 86400

targets = []
logs = BASE / "logs"
if logs.exists():
    targets += list(logs.glob("*.jsonl"))
    targets += list(logs.glob("watchdog-*.log"))
targets += [p for p in BASE.glob("*.png")]

deleted = []
for p in targets:
    try:
        if now - p.stat().st_mtime > limit:
            p.unlink()
            deleted.append(str(p))
    except FileNotFoundError:
        pass

msg = f"cleanup: deleted {len(deleted)} file(s) older than {RETENTION_DAYS} days"
print(msg)
for d in deleted:
    print("  -", d)
