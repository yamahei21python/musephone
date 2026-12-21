"""PCM s16le の純関数群 (DSPユーティリティ)。stdlibのみ。

audio_input.py から利用される低レベル処理を集約する。
フレームは20ms (16kHz mono PCM16, 320サンプル) 前提。
"""
import math
import struct
import threading

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_DURATION_S = FRAME_MS / 1000.0
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320

# --- トーン判定 (呼出音カット) パラメータ ---
TONE_RMS_MIN = 40           # 呼出音も音量低下で小さくなるため発話閾値より下に置く
                            # (トーン判定を先に効かせ、呼出音で解放しない)
TONE_CREST_MAX = 2.6        # 純音は1.41、実測呼出音1.5〜2.3、発話2.0〜5.4
TONE_CONC_MIN = 0.45        # 実測呼出音0.45〜0.66、発話は概ね0.44以下
# ピーク周波数が決め手: 呼出音は400Hz/880Hzに固定、発話は基本周波数
# 150Hz付近や450Hz付近を変動する。150Hz集中の発話フレームを
# トーンと誤判定しないよう周波数帯で限定する。
TONE_FREQ_BANDS = ((350, 450), (800, 950))

# DFTビン (50Hz刻み、100〜2000Hz) の三角関数表。トーン判定用。
_BINS = list(range(2, 41))
_COS = {b: [math.cos(2 * math.pi * b * i / FRAME_SAMPLES)
            for i in range(FRAME_SAMPLES)] for b in _BINS}
_SIN = {b: [math.sin(2 * math.pi * b * i / FRAME_SAMPLES)
            for i in range(FRAME_SAMPLES)] for b in _BINS}
_HANN = [0.5 - 0.5 * math.cos(2 * math.pi * i / (FRAME_SAMPLES - 1))
         for i in range(FRAME_SAMPLES)]


def spectral_concentration(samples):
    """最大DFTビンの電力が全電力に占める割合 (0〜1)。純音ほど高い。"""
    if len(samples) != FRAME_SAMPLES:
        return 0.0, 0
    windowed = [s * h for s, h in zip(samples, _HANN)]
    total = sum(s * s for s in windowed)
    if total <= 0:
        return 0.0, 0
    best_power, best_bin = 0.0, 0
    for b in _BINS:
        re = sum(s * c for s, c in zip(windowed, _COS[b]))
        im = sum(s * c for s, c in zip(windowed, _SIN[b]))
        power = re * re + im * im
        if power > best_power:
            best_power, best_bin = power, b
    # Parseval: 正周波数側の電力合計 ≒ FRAME_SAMPLES * total / 2
    conc = best_power / (FRAME_SAMPLES * total / 2)
    return conc, best_bin * 50


def is_tone_frame(samples, rms):
    """呼出音等の純音フレームか。発話を誤判定しないよう複合条件。

    空 samples は False (max() の例外や誤判定を避ける)。
    """
    if not samples or rms < TONE_RMS_MIN:
        return False
    peak = max(abs(s) for s in samples)
    if peak / rms > TONE_CREST_MAX:
        return False
    conc, freq = spectral_concentration(samples)
    if conc < TONE_CONC_MIN:
        return False
    return any(lo <= freq <= hi for lo, hi in TONE_FREQ_BANDS)


def resample_24k_to_16k(pcm24: bytes) -> bytes:
    """単純な線形補間で 24kHz -> 16kHz (電話音質では十分)。"""
    n = len(pcm24) // 2
    if n == 0:
        return b""
    src = struct.unpack(f"<{n}h", pcm24[:n * 2])
    out_n = n * 2 // 3
    out = []
    for i in range(out_n):
        pos = i * 1.5
        j = int(pos)
        frac = pos - j
        a = src[j]
        b = src[j + 1] if j + 1 < n else a
        out.append(int(a + (b - a) * frac))
    return struct.pack(f"<{len(out)}h", *out)


def pcm_samples(pcm):
    """PCM s16le バイト列 -> int16サンプルのタプル。空なら()。"""
    n = len(pcm) // 2
    return struct.unpack(f"<{n}h", pcm[:n * 2]) if n else ()


def frame_rms(pcm):
    """PCM s16le (またはサンプル列) -> RMS。空なら0.0。"""
    if isinstance(pcm, (bytes, bytearray, memoryview)):
        samples = pcm_samples(pcm)
    else:
        samples = pcm
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


# デジタル無音 (全ゼロ) をLiveへ送り続けるとサーバ側から切断される
# ことを実測 (2026-12-20: 無音20秒プローブは約2秒で切断、微小ノイズ
# ±30は20秒生存。faithfulプローブの冒頭無音切断3.3秒とも一致)。
# ゲート前・EchoMute中の「無音」は微小ディザノイズ (RMS約17、
# VAD・発話判定閾値60未満) に置き換える。
_DITHER_STATE = [0x2545F491]
_DITHER_LOCK = threading.Lock()


def dither_frame(n_samples=FRAME_SAMPLES):
    """微小ディザノイズのPCMフレーム (決定的LCG、振幅±30)。

    共有状態 _DITHER_STATE の読み書きとフレーム生成を _DITHER_LOCK で
    直列化する (並行呼び出しでも系列が重複しない)。
    """
    with _DITHER_LOCK:
        x = _DITHER_STATE[0]
        out = []
        for _ in range(n_samples):
            x = (1103515245 * x + 12345) & 0x7FFFFFFF
            out.append((x >> 16) % 61 - 30)
        _DITHER_STATE[0] = x
        return struct.pack(f"<{n_samples}h", *out)
