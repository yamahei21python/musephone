#!/usr/bin/env python3
"""Shared helpers for reading X screens through phone.py dumps.

Posts are read from the UI tree (uiautomator), not from screenshots/OCR.
A post block is anchored on its @handle element: the nearest preceding
name element is the display name, the longest following text element is
the body, and numbers right after the metric labels are the metrics.
Blocks containing プロモーション are ads: never counted, never tapped.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path

# Override on a non-standard layout; default is phone.py next to this file.
# 実機での新パス配備は未検証。
PHONE = os.environ.get("PHONE_PY") or str(Path(__file__).resolve().parent / "phone.py")

UI_LABELS = {
    "返信", "リポスト", "いいねする", "インプレッション数", "ブックマーク", "共有",
    "このポストについてGrokで説明する", "ポストオプション", "画像", "動画", "GIF画像",
    "認証済み", "認証済みビジネス", "話題のツイート", "最新", "アカウント", "メディア",
    "戻る", "検索", "フィルター", "ポストする", "ホーム", "話題を検索", "Grok",
    "通知タブ", "メッセージ", "引用", "英語からの翻訳", "中国語からの翻訳", "原文を表示",
    "ミュートを解除", "フォローする", "さらに表示", "検索をクリア",
}
HANDLE = re.compile(r"^@[A-Za-z0-9_]+$")
BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


class AutoStop(Exception):
    pass

def phone(*args, timeout=120):
    r = subprocess.run(["python3", PHONE, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        if "AUTO-STOP" in msg:
            raise AutoStop(msg)
        raise RuntimeError(f"phone.py failed ({r.returncode}): {msg}")
    return r.stdout


def dump():
    out = phone("dump")
    try:
        return json.loads(out)
    except Exception:
        if isinstance(out, str) and "AUTO-STOP" in out:
            raise AutoStop(out.strip())
        return []


def center(bounds):
    m = BOUNDS.match(bounds or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap_element(el):
    c = center(el["bounds"])
    if c:
        phone("tap", str(c[0]), str(c[1]))
    return c


def find(items, text, min_y=None, max_y=None):
    out = []
    for it in items:
        if it["text"] != text:
            continue
        c = center(it["bounds"])
        if c is None:
            continue
        if min_y is not None and c[1] < min_y:
            continue
        if max_y is not None and c[1] > max_y:
            continue
        out.append(it)
    return out


def parse_posts(items):
    posts = []
    n = len(items)
    for i in range(n):
        t = items[i]["text"]
        if not HANDLE.match(t):
            continue
        name = ""
        for j in range(i - 1, max(i - 4, -1), -1):
            cand = items[j]["text"]
            if cand and cand not in UI_LABELS and not HANDLE.match(cand):
                name = cand
                break
        body = ""
        body_el = None
        metrics = {}
        promoted = False
        last_label = None
        for j in range(i + 1, min(i + 22, n)):
            tx = items[j]["text"]
            if j > i + 1 and HANDLE.match(tx):
                break
            if "プロモーション" in tx:
                promoted = True
            if tx in ("返信", "リポスト", "いいねする", "インプレッション数"):
                last_label = tx
                continue
            if last_label and re.fullmatch(r"[0-9.,KkMm万]+", tx or ""):
                metrics[last_label] = tx
                last_label = None
                continue
            if tx in UI_LABELS or tx.startswith("·"):
                continue
            if len(tx) > len(body):
                body = tx
                body_el = items[j]
        posts.append({"name": name, "handle": t, "body": body,
                      "metrics": metrics, "promoted": promoted,
                      "_body_bounds": body_el["bounds"] if body_el else None})
    return posts


def swipe(up=True):
    if up:
        phone("swipe", "360", "1150", "360", "450", "300")
    else:
        phone("swipe", "360", "450", "360", "1150", "300")
    time.sleep(2)


def collect(target, settle=True, max_scrolls=16, on_found=None):
    """Scroll the current results screen and collect `target` posts in order."""
    if settle:
        for _ in range(3):
            swipe(up=False)
    collected, seen = [], set()
    for _ in range(max_scrolls):
        for p in parse_posts(dump()):
            key = (p["handle"], p["body"][:60])
            if key in seen:
                continue
            seen.add(key)
            if p["promoted"]:
                continue
            p.pop("_body_bounds", None)
            collected.append(p)
            if on_found:
                on_found(p, len(collected))
            if len(collected) >= target:
                return collected
        swipe(up=True)
    return collected
