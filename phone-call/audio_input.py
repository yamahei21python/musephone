#!/usr/bin/env python3
"""相手音声の入力前処理: 呼出音カット + ゲイン正規化 (VM側)。

背景 (2026-12-20 test-call4):
- 応答前の呼出音 (400Hz/880Hzトーン、RMS最大約7800) がそのまま
  Gemini Liveへ送られ、相手の第一声 (「依頼者です。」RMS約2400) の
  文字起こしが崩れた。録音再生検証では、発話区間切り出し+ピーク
  正規化×1.97で正確に認識できた。
- 対策: (1) 応答検出 (ゲート解放) 前の音声はLiveへ送らず無音を送る。
  第一声を取りこぼさないよう直近800msをリングバッファに保持し、
  解放時に発話開始直前からまとめて送る。
  (2) 解放後は適応ゲイン正規化 (AGC) で発話レベルを目標RMSへ寄せる。

フレームは20ms (16kHz mono PCM16, 320サンプル) 前提。
"""
import math
import struct
from collections import deque

FRAME_SAMPLES = 320

# --- パラメータ根拠 (test-call4-user.wav 実測) ---
# 呼出音区間: RMS 6700〜8000、クレストファクタ (peak/RMS) 約2.3、
#   スペクトル集中度 (最大ビン電力/全電力) 0.49〜0.60、ピーク400/880Hz
# 発話区間 (5.5〜6.2秒): 100ms RMS 1000〜4300、クレスト約5.5、
#   集中度0.43以下。無音区間RMSはほぼ0。
# 2026-12-20 SCO音量目標6化に伴い閾値を下げる: 音量15の発話RMS数千が
# 目標6 (約18〜22dB低下、振幅約0.09倍) では数百程度になる見込み。
# job=11 (音量1) では最大RMS151で旧閾値450に届かず会話不成立だった。
# 録音を0.09倍スケールした事前検証で、閾値180では呼出音で解放されず
# 発話で解放された。無音区間RMSはほぼ0 (job=11でも0〜3) なので
# 180でも無音誤解放の余地は小さい。
SPEECH_RMS_MIN = 60         # 発話とみなす最小RMS (無音は~0〜3)
                            # job=12 (SCO目標6) は発話フレーム中央値RMS約390、
                            # 静かな相手・子音は100未満もありうるため180から下げる。
                            # 呼出音はトーン判定+解放保留ガードで弾く
TONE_RMS_MIN = 40           # 呼出音も音量低下で小さくなるため発話閾値より下に置く
                            # (トーン判定を先に効かせ、呼出音で解放しない)
TONE_CREST_MAX = 2.6        # 純音は1.41、実測呼出音1.5〜2.3、発話2.0〜5.4
TONE_CONC_MIN = 0.45        # 実測呼出音0.45〜0.66、発話は概ね0.44以下
# ピーク周波数が決め手: 呼出音は400Hz/880Hzに固定、発話は基本周波数
# 150Hz付近や450Hz付近を変動する。150Hz集中の発話フレームを
# トーンと誤判定しないよう周波数帯で限定する。
TONE_FREQ_BANDS = ((350, 450), (800, 950))
GATE_SPEECH_FRAMES = 8      # 直近12フレーム中8フレーム発話で解放 (160ms)
GATE_WINDOW = 12
# 閾値180化で、通常音量の呼出音のうちトーン判定を外れたフレーム
# (クレスト/集中度の境界) が発話に数えられ誤解放した (test-call4
# 実録音で0.92秒に解放)。呼出音区間はトーン判定フレームが密に
# 現れるため、直近500msにトーンが3フレーム以上あれば解放を保留する。
# 応答で呼出音が止まれば500ms後に解放され、第一声は800msリング
# バッファから送られるので取りこぼさない。
GATE_TONE_WINDOW = 25       # 500ms
GATE_TONE_MAX = 3
RING_FRAMES = 40            # 800ms保持
FLUSH_PREROLL = 5           # 発話開始の100ms前から送る (子音の頭を守る)

TARGET_RMS = 4000.0         # 約-18dBFS (フレームRMS基準)
GAIN_MIN = 0.4
# SCO音量は反響回避のため目標6に固定し、不足分は内部増幅で補う
# (2026-12-20本人指摘)。job=12は発話中央値RMS約390で約10倍必要、
# より静かな相手 (RMS125) でも目標へ届くよう上限32倍 (約30dB)。
# 無音RMS~0〜3で、出力側エクスパンダも併用するためノイズ増幅は限定的。
GAIN_MAX = 32.0
GAIN_PRIME_MAX = 24.0       # 第一声から目標近辺で送るための初期ゲイン上限
GAIN_INIT = 1.5
AGC_RMS_MIN = 35            # ゲート閾値未満の静かな発話フレームでもAGCを更新する
EXPANDER_RMS = 30           # これ未満は比例減衰し、無音・微小ノイズを持ち上げない
SOFT_CLIP = 24000           # これを超えたらtanhで滑らかに圧縮
HARD_LIMIT = 31000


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


def _samples(pcm):
    n = len(pcm) // 2
    return struct.unpack(f"<{n}h", pcm[:n * 2]) if n else ()


def frame_rms(samples):
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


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
    """呼出音等の純音フレームか。発話を誤判定しないよう複合条件。"""
    if rms < TONE_RMS_MIN:
        return False
    peak = max(abs(s) for s in samples)
    if peak / rms > TONE_CREST_MAX:
        return False
    conc, freq = spectral_concentration(samples)
    if conc < TONE_CONC_MIN:
        return False
    return any(lo <= freq <= hi for lo, hi in TONE_FREQ_BANDS)


def is_speech_frame(samples, rms):
    return rms >= SPEECH_RMS_MIN and not is_tone_frame(samples, rms)


class GainNormalizer:
    """適応ゲイン正規化 (AGC)。

    - 発話らしいフレーム (RMS>=SPEECH_RMS_MIN) でのみゲインを更新し、無音では凍結
      (無音でゲインが暴れてノイズを持ち上げるのを防ぐ)。
    - 下げる方向は速く (クリッピング回避)、上げる方向は遅く
      (音量のうねり防止)。1フレームあたりの変化量に上限を付ける。
    - 出力はソフトクリップで上限を保証する。
    """

    def __init__(self, target_rms=TARGET_RMS, gain_init=GAIN_INIT):
        self.target_rms = target_rms
        self.gain = gain_init
        self.rms_smooth = None

    def prime(self, rms):
        """ゲート解放時、バッファ内発話RMSから初期ゲインを決める。"""
        if rms > 0:
            self.gain = max(1.0, min(GAIN_PRIME_MAX, self.target_rms / rms))
            self.rms_smooth = rms
        return self.gain

    def process(self, pcm):
        samples = _samples(pcm)
        if not samples:
            return pcm
        rms = frame_rms(samples)
        if rms >= AGC_RMS_MIN:
            if self.rms_smooth is None:
                self.rms_smooth = rms
            else:
                # 大きい音には速く追随 (クリッピング回避)、
                # 小さい音への追随は緩やかに (ゲインのうねり防止)
                alpha = 0.35 if rms > self.rms_smooth else 0.12
                self.rms_smooth = (1 - alpha) * self.rms_smooth + alpha * rms
            desired = max(GAIN_MIN, min(GAIN_MAX,
                                        self.target_rms / self.rms_smooth))
            # 変化速度制限は倍率基準: 上げ+4%/frame (約+0.34dB、
            # 8→24倍を発話約0.6秒で到達)、下げ-10%/frameで速く逃がす。
            # 旧+0.02/frame絶対値では高ゲイン域で目標到達が数秒遅れた。
            if desired > self.gain:
                self.gain = min(desired, self.gain * 1.04)
            else:
                self.gain = max(desired, self.gain * 0.90)
        g = self.gain
        if rms < EXPANDER_RMS:
            # 無音・微小ノイズは比例減衰 (高ゲイン時のヒス・エコー増幅防止)。
            # 発話の尾はRMS30以上で通常ゲインのまま通る
            g *= rms / EXPANDER_RMS
        out = []
        for s in samples:
            v = s * g
            if v > SOFT_CLIP:
                v = SOFT_CLIP + (HARD_LIMIT - SOFT_CLIP) * math.tanh(
                    (v - SOFT_CLIP) / (HARD_LIMIT - SOFT_CLIP))
            elif v < -SOFT_CLIP:
                v = -SOFT_CLIP + (HARD_LIMIT - SOFT_CLIP) * math.tanh(
                    (v + SOFT_CLIP) / (HARD_LIMIT - SOFT_CLIP))
            out.append(int(max(-HARD_LIMIT, min(HARD_LIMIT, v))))
        return struct.pack(f"<{len(out)}h", *out)


class InputProcessor:
    """呼出音カット + ゲイン正規化を束ねる状態機械。

    process(pcm) -> Liveへ送るべきPCMのリスト (空なら送らない)。
    ゲート解放前は無音フレームを返し、解放フレームで
    [バッファ内の発話開始直前〜現在] を正規化してまとめて返す。
    解放後は正規化したフレームをそのまま返す。
    """

    def __init__(self):
        self.gate_released = False
        self.ring = deque(maxlen=RING_FRAMES)  # (pcm, is_speech, rms)
        self.recent_speech = deque(maxlen=GATE_WINDOW)
        self.recent_tone = deque(maxlen=GATE_TONE_WINDOW)
        self.normalizer = GainNormalizer()
        self.held_frames = 0       # 送らなかった (無音化した) フレーム数
        self.tone_frames = 0
        self.flushed_frames = 0

    def process(self, pcm):
        samples = _samples(pcm)
        rms = frame_rms(samples)
        if self.gate_released:
            return [self.normalizer.process(pcm)]
        tone = is_tone_frame(samples, rms)
        speech = rms >= SPEECH_RMS_MIN and not tone
        if tone:
            self.tone_frames += 1
        self.ring.append((pcm, speech, rms))
        self.recent_speech.append(speech)
        self.recent_tone.append(tone)
        if (sum(self.recent_speech) >= GATE_SPEECH_FRAMES
                and sum(self.recent_tone) < GATE_TONE_MAX):
            return self._release()
        self.held_frames += 1
        return [dither_frame(len(pcm) // 2)]

    def _release(self):
        self.gate_released = True
        frames = list(self.ring)
        # 発話開始位置: 直近の連続発話の先頭を探す
        first = len(frames) - 1
        while first > 0 and (frames[first - 1][1]
                             or frames[first - 1][2] >= SPEECH_RMS_MIN / 2):
            first -= 1
        start = max(0, first - FLUSH_PREROLL)
        speech_rms = sorted(r for _p, sp, r in frames[start:] if sp)
        if speech_rms:
            # 二乗平均は大きいフレームに引かれて初期ゲインが不足するため、
            # 中央値でprimeし、第一声の静かな部分も目標近辺で送る
            self.normalizer.prime(speech_rms[len(speech_rms) // 2])
        out = [self.normalizer.process(p) for p, _sp, _r in frames[start:]]
        self.flushed_frames = len(out)
        self.ring.clear()
        return out

    def stats(self):
        return {"gate_released": self.gate_released,
                "held_frames": self.held_frames,
                "tone_frames": self.tone_frames,
                "flushed_frames": self.flushed_frames,
                "gain": round(self.normalizer.gain, 2)}
