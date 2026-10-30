# -*- coding: utf-8 -*-
"""Rough character error rate (CER) vs best-effort reference transcripts.
Normalization: remove spaces and punctuation before comparison.
References are human best-effort from the video context (see report notes)."""
import re


def lev(a, b):
    m, n = len(a), len(b)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev, dp[0] = dp[0], i
        for j in range(1, n + 1):
            cur = dp[j]
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + (a[i - 1] != b[j - 1]))
            prev = cur
    return dp[n]


def norm(s):
    return re.sub(r"[\s、。，．・…「」『』!！?？]", "", s)


REF_A = "今日の横浜の生麦の天気を教えて調べてみますね調べてくるね少し待ってて"
REF_B = "横浜の生麦今夜は快晴で雨の心配な"  # audible portion (clip cuts off mid-word)

OUT = {
    "clipA": {
        "fw-base": "今日のニオコハマがお生むぎの天気をして調べてみますね調べてくるね少し待ってて",
        "sensevoice": "あれば今日の横浜の生麦ぎの天気を教えて調べてみますね調べてくるね少し待ってて",
        "reazon-int8": "少し待ってて",
        "reazon-fp32": "少し待ってて",
    },
    "clipB": {
        "fw-base": "はい、待ってるの横浜の生むぎ今夜は海星で雨のし",
        "sensevoice": "はまってるよ横浜の生麦今夜は快晴で雨の",
        "reazon-int8": "はい今夜は快晴で雨の心配",
        "reazon-fp32": "はい今夜は快晴で雨の心配な",
    },
}

for clip, ref in (("clipA", REF_A), ("clipB", REF_B)):
    r = norm(ref)
    print(f"--- {clip} (ref {len(r)} chars) ---")
    for name, hyp in OUT[clip].items():
        if clip == "clipB":
            # score the content span only: the leading interjection in the
            # audio is genuinely ambiguous; align from the first content word.
            if "横浜" in hyp:
                hyp = hyp[hyp.index("横浜"):]
            else:
                hyp = re.sub(r"^はい", "", hyp)
        h = norm(hyp)
        print(f"{name:14s} CER={lev(r, h)/len(r)*100:5.1f}%  hyp={h}")
