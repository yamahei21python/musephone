"""PCM s16le の純関数群 (DSPユーティリティ)。stdlibのみ。

audio_input.py から利用される低レベル処理を集約する。
フレームは20ms (16kHz mono PCM16, 320サンプル) 前提。
"""
import math
import struct

FRAME_SAMPLES = 320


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


def dither_frame(n_samples=FRAME_SAMPLES):
    """微小ディザノイズのPCMフレーム (決定的LCG、振幅±30)。"""
    x = _DITHER_STATE[0]
    out = []
    for _ in range(n_samples):
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        out.append((x >> 16) % 61 - 30)
    _DITHER_STATE[0] = x
    return struct.pack(f"<{n_samples}h", *out)
