"""tests 共通ヘルパー: プロジェクトルートの sys.path 追加と PCM 生成。"""
import math
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def tone_pcm(freq=400, amp=9000, frames=1):
    out = []
    for f in range(frames):
        for i in range(320):
            t = (f * 320 + i) / 16000
            out.append(int(amp * math.sin(2 * math.pi * freq * t)))
    return struct.pack(f"<{len(out)}h", *out)


def tone_pcm_seconds(seconds=1.0, freq=440, rate=16000, amp=10000):
    n = int(seconds * rate)
    return struct.pack(f"<{n}h",
                       *[int(amp * math.sin(2 * math.pi * freq * i / rate))
                         for i in range(n)])


def rms(pcm):
    n = len(pcm) // 2
    if n == 0:
        return 0
    s = struct.unpack(f"<{n}h", pcm[:n * 2])
    return math.sqrt(sum(x * x for x in s) / n)


def speech_like_pcm(amp=3000, frames=1):
    # 基本周波数150Hz+倍音の合成 (発話様、集中度は低め)
    out = []
    for f in range(frames):
        for i in range(320):
            t = (f * 320 + i) / 16000
            v = (math.sin(2 * math.pi * 150 * t)
                 + 0.6 * math.sin(2 * math.pi * 450 * t)
                 + 0.4 * math.sin(2 * math.pi * 900 * t)
                 + 0.3 * math.sin(2 * math.pi * 1200 * t))
            out.append(int(amp * v / 2.3))
    return struct.pack(f"<{len(out)}h", *out)
