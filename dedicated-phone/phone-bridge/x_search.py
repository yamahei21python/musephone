#!/usr/bin/env python3
"""
One-command X search for the dedicated phone.

  x_search.py start KEYWORD [--count 10] [--tab top|latest]
  x_search.py submit        (after the kanji candidate has been tapped)

Why two phases for Japanese keywords: the romaji is typed automatically
(pykakasi converts kanji/kana to Hepburn romaji), but picking the exact
kanji from Gboard's candidate strip needs eyes — the strip is not in the
UI tree. `start` therefore ends by taking a screenshot; the operator
(Muse) reads it, taps the right candidate, then runs `submit`.
ASCII keywords are submitted and collected in a single `start` run.

Results are written as JSON under
~/workspace/research/x-automation/searches/ and printed as a summary.
View-only: this tool never likes, follows, or posts.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import posts_lib as PL  # noqa: E402

STATE = BASE / "search_state.json"
OUTDIR = Path.home() / "workspace/research/x-automation/searches"
VENV_PY = BASE / "venv/bin/python"


def romaji_of(text):
    code = (
        "import pykakasi,sys;"
        "k=pykakasi.kakasi();"
        "print(''.join(c['hepburn'] for c in k.convert(sys.argv[1])))"
    )
    r = subprocess.run([str(VENV_PY), "-c", code, text], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def save_state(st):
    STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def load_state():
    return json.loads(STATE.read_text(encoding="utf-8"))


def go_to_search_box():
    PL.phone("launch", "x")
    time.sleep(3)
    items = PL.dump()
    tabs = PL.find(items, "話題を検索", min_y=1300)
    if not tabs:
        raise SystemExit("could not find the search tab in the bottom nav; aborting")
    PL.tap_element(tabs[0])
    time.sleep(3)
    items = PL.dump()
    if not PL.find(items, "トレンド", max_y=300):
        raise SystemExit("explore screen did not open as expected; aborting")
    # search box: fixed position at the top (verified on this device)
    PL.phone("tap", "368", "113")
    time.sleep(2)


def submit_and_collect(st):
    keyword = st["keyword"]
    items = PL.dump()
    # tap the plain-text suggestion row equal to the keyword
    rows = [it for it in items if it["text"] == keyword]
    if rows:
        c = PL.center(rows[0]["bounds"])
        PL.phone("tap", "300", str(c[1]))
    else:
        raise SystemExit(f"suggestion row for '{keyword}' not found; current field state unknown, aborting")
    time.sleep(5)
    if st.get("tab") == "latest":
        items = PL.dump()
        tabs = PL.find(items, "最新", max_y=350)
        if tabs:
            PL.tap_element(tabs[0])
            time.sleep(4)
    results = PL.collect(st["count"], settle=True)
    OUTDIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    out = OUTDIR / f"{ts}-{keyword}.json"
    out.write_text(json.dumps(
        {"keyword": keyword, "tab": st.get("tab", "top"),
         "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
         "posts": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    PL.phone("end")
    print(f"saved {len(results)} posts -> {out}")
    for i, p in enumerate(results, 1):
        m = p["metrics"]
        print(f"#{i} {p['name']} {p['handle']} いいね{m.get('いいねする','-')} 表示{m.get('インプレッション数','-')}")
        print("   " + p["body"][:110].replace("\n", " / "))


def end_session_quietly():
    """Never leave a task session active after an abort: the next run would
    inherit a stale action budget and deadline from state.json."""
    try:
        PL.phone("end")
    except Exception:
        pass


def cmd_start(a):
    keyword = a.keyword
    is_japanese = any(ord(c) > 0x2000 for c in keyword)
    cap = 30 + a.count * 4
    PL.phone("begin", "--max-actions", str(cap), "--max-seconds", str(300 + a.count * 60))
    try:
        go_to_search_box()
        if is_japanese:
            romaji = romaji_of(keyword)
            if not romaji:
                raise SystemExit("romaji conversion failed")
            PL.phone("input-text", romaji)
            time.sleep(3)
            shot = PL.phone("shot").strip()
            save_state({"phase": "candidate", "keyword": keyword, "romaji": romaji,
                        "count": a.count, "tab": a.tab})
            print(f"romaji '{romaji}' typed for '{keyword}'.")
            print(f"SCREENSHOT: {shot}")
            print("Next: read the screenshot, tap the exact candidate for the keyword, then run: x_search.py submit")
            return  # session stays open for the submit phase
        PL.phone("input-text", keyword)
        time.sleep(3)
        submit_and_collect({"keyword": keyword, "count": a.count, "tab": a.tab})
    except BaseException:
        end_session_quietly()
        raise


def cmd_submit(a):
    st = load_state()
    if st.get("phase") != "candidate":
        raise SystemExit("no pending candidate phase in state")
    try:
        items = PL.dump()
        field = [it for it in items if it["text"] == st["keyword"]]
        if not field:
            raise SystemExit(f"keyword '{st['keyword']}' is not in the search field yet; candidate not selected?")
        st["phase"] = "done"
        save_state(st)
        submit_and_collect(st)
    except BaseException:
        end_session_quietly()
        raise


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start")
    p.add_argument("keyword")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--tab", choices=["top", "latest"], default="top")
    p.set_defaults(fn=cmd_start)
    p = sub.add_parser("submit")
    p.set_defaults(fn=cmd_submit)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
