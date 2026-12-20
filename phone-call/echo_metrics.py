"""エコー相関の純関数群 (観測用)。

PCM s16le (16kHz) を4サンプル平均でダウンサンプルし (4000Hz相当)、
AI音声と相手録音の正規化相関を遅延 -500〜2000ms で走査する。
セッション全体の最大値に加え、時間窓ごとの時系列でも診断できる。
stdlibのみ・numpy不使用。
"""
import math
import struct
from operator import mul

# 4000Hz相当のサンプルレート
RATE = 4000


def downsample(pcm, factor=4):
    """PCM s16le bytes を factor サンプル平均で間引いた float 列にする。"""
    n = len(pcm) // 2
    s = struct.unpack(f"<{n}h", pcm[:n * 2])
    return [sum(s[i:i + factor]) / factor
            for i in range(0, len(s) - factor + 1, factor)]


def _sq_prefix(seq):
    """二乗の累積和 (区間エネルギーを O(1) で引くため)。"""
    pre = [0.0] * (len(seq) + 1)
    acc = 0.0
    for i, v in enumerate(seq):
        acc += v * v
        pre[i + 1] = acc
    return pre


# 内積: math.sumprod (3.12+) があれば C 実装で高速。無ければ map(mul)。
_SUMPROD = getattr(math, "sumprod", None)


def _dot(seg, ai, fast=False):
    if fast and _SUMPROD is not None:
        n = len(seg)
        return _SUMPROD(seg, ai if len(ai) == n else ai[:n])
    return sum(map(mul, seg, ai))


def best_correlation(user, ai, base_index, lag_ms_range=(-500, 2000, 50),
                     _user_sq_prefix=None, _fast=False):
    """user/ai (ダウンサンプル済み系列) の遅延走査で最大相関を返す。

    base_index は user 側での ai 先頭位置 (サンプル)。各遅延で
    user[base+lag : base+lag+len(ai)] と ai の正規化相関を計算し、
    (best_corr, best_lag_ms) を返す。有効な遅延なしは (0.0, None)。
    負の遅延で start < 0 になる場合は評価不可として明示的に skip する
    (Python の負 slice で無関係な領域を比較しない)。
    区間エネルギーは累積和で求め、内積は C 実装で高速化する。
    """
    lo, hi, step = lag_ms_range
    n_ai = len(ai)
    if not n_ai or not user:
        return 0.0, None
    ai_energy = math.sqrt(sum(y * y for y in ai)) or 1.0
    pre = _user_sq_prefix if _user_sq_prefix is not None \
        else _sq_prefix(user)
    best, best_lag = 0.0, None
    n_user = len(user)
    min_len = n_ai // 2
    for lag_ms in range(lo, hi + 1, step):
        start = base_index + int(lag_ms / 1000 * RATE)
        if start < 0 or start >= n_user:
            continue
        e_idx = min(start + n_ai, n_user)
        seg = user[slice(start, e_idx)]
        if len(seg) < min_len or not seg:
            continue
        energy = pre[e_idx] - pre[start]
        if energy <= 0:
            continue
        den = math.sqrt(energy) * ai_energy
        if not den:
            continue
        corr = _dot(seg, ai, _fast) / den
        if corr > best:
            best, best_lag = corr, lag_ms
    return best, best_lag


def windowed_echo_correlation(user_pcm, ai_pcm, base_index, window_s=10.0,
                              lag_ms_range=(-500, 2000, 50),
                              max_windows=60):
    """時間窓ごとのエコー相関と全体最大を返す。

    user_pcm/ai_pcm は PCM s16le bytes。ai を window_s 秒ごとに区切り、
    各窓で best_correlation と同じ遅延走査を行う。
    返り値: {"windows": [{"t_s", "max_corr", "lag_ms"}, ...],
            "overall": (corr, lag_ms), "n_windows": int}
    """
    user = downsample(bytes(user_pcm))
    ai = downsample(bytes(ai_pcm))
    user_pre = _sq_prefix(user)
    wlen = max(1, int(RATE * window_s))
    windows = []
    n = 0
    for w_start in range(0, len(ai), wlen):
        if n >= max_windows:
            break
        win = ai[w_start:w_start + wlen]
        # 端数窓 (半分未満) は相手側データ不足なので skip
        if len(win) < wlen // 2:
            continue
        corr, lag = best_correlation(
            user, win, base_index + w_start, lag_ms_range,
            _user_sq_prefix=user_pre, _fast=True)
        if lag is None:
            continue
        windows.append({
            "t_s": round((base_index + w_start) / RATE, 1),
            "max_corr": round(corr, 3),
            "lag_ms": lag,
        })
        n += 1
    overall = best_correlation(user, ai, base_index, lag_ms_range,
                               _user_sq_prefix=user_pre) \
        if ai else (0.0, None)
    return {"windows": windows, "overall": overall,
            "n_windows": len(windows)}
