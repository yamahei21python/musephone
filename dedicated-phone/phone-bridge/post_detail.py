#!/usr/bin/env python3
"""
Open one post from the current results/timeline screen and read it in
detail.

  post_detail.py --handle @someone [--replies 3]
  post_detail.py --snippet "start of the body text"

Findings baked in (2026-10-28): on the DETAIL screen, X does not expose
the main post's body in the UI tree (verified twice), while the list
screen does expose it (possibly truncated). Replies and thread
continuations ARE in the detail tree. So this tool merges:
  - list_body: the body as seen in the list (with a truncation flag)
  - detail tree: date/views line, full metrics, replies
  - a screenshot of the detail top, whose path is returned so the
    operator can visually read the main body when the list text is cut.
Safety: refuses to open a promoted (ad) post. Returns to the list after.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import posts_lib as PL  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--handle")
    ap.add_argument("--snippet")
    ap.add_argument("--replies", type=int, default=3)
    a = ap.parse_args()
    if not a.handle and not a.snippet:
        raise SystemExit("give --handle or --snippet")

    items = PL.dump()
    posts = PL.parse_posts(items)
    target = None
    for p in posts:
        if p["promoted"]:
            continue
        if a.handle and p["handle"] == a.handle:
            target = p
            break
        if a.snippet and a.snippet in p["body"]:
            target = p
            break
    if target is None:
        for p in posts:
            if p["promoted"] and ((a.handle and p["handle"] == a.handle) or
                                  (a.snippet and a.snippet in p["body"])):
                raise SystemExit("target post is a promoted ad; refusing to open")
        raise SystemExit("target post is not visible on the current screen")
    if not target["_body_bounds"]:
        raise SystemExit("target post has no tappable body element")

    list_body = target["body"]
    truncated = ("さらに表示" in list_body) or len(list_body) >= 200

    c = PL.center(target["_body_bounds"])
    PL.phone("tap", str(c[0]), str(c[1]))
    time.sleep(4)
    detail = PL.dump()
    texts = [it["text"] for it in detail]
    if "ポスト" not in texts:
        PL.phone("key", "back")
        raise SystemExit("detail screen did not open as expected; went back")

    date_views = next((t for t in texts if re.search(r"\d+年\d+月\d+日", t)), "")
    # main metrics: pair labels/numbers only within the band right under
    # the date line (the main post's own metrics row lives there; reply
    # rows further down must not overwrite it)
    def y_of(b):
        m = PL.BOUNDS.match(b or "")
        return int(m.group(2)) if m else 0
    date_y = next((y_of(it["bounds"]) for it in detail
                   if re.search(r"\d+年\d+月\d+日", it["text"])), None)
    metrics = {}
    if date_y is not None:
        def xy(b):
            m = PL.BOUNDS.match(b or "")
            return tuple(map(int, m.groups())) if m else (0, 0, 0, 0)
        band = [it for it in detail
                if date_y <= y_of(it["bounds"]) <= date_y + 160]
        labels = [it for it in band
                  if it["text"] in ("返信", "リポスト", "いいねする", "ブックマーク")]
        for it in band:
            t = it["text"]
            if not re.fullmatch(r"[0-9.,KkMm万]+", t or ""):
                continue
            nx1, ny1, _, _ = xy(it["bounds"])
            best = None
            for lab in labels:
                lx1, ly1, lx2, _ = xy(lab["bounds"])
                if abs(ly1 - ny1) <= 45 and lx1 <= nx1:
                    if best is None or lx1 > xy(best["bounds"])[0]:
                        best = lab
            if best is not None:
                metrics[best["text"]] = t

    blocks = [b for b in PL.parse_posts(detail) if not b["promoted"]]
    replies = [{"name": b["name"], "handle": b["handle"], "body": b["body"],
                "metrics": b["metrics"]} for b in blocks[:a.replies]]

    shot = PL.phone("shot").strip()
    result = {
        "name": target["name"], "handle": target["handle"],
        "list_body": list_body, "list_body_truncated": truncated,
        "date_views": date_views, "metrics": metrics,
        "replies": replies,
        "detail_screenshot": shot,
        "note": "main body is not in the detail UI tree; if list_body_truncated, "
                "read the main body from detail_screenshot",
    }
    print(json.dumps(result, ensure_ascii=False, indent=1))
    PL.phone("key", "back")


if __name__ == "__main__":
    main()
