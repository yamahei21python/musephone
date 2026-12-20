"""中継計装用の統計 (フレーム年齢・方向別スループット)。

relay_diag.py と framing.py から使う純粋クラス群。stdlib のみ。
"""
import os

from musephone.common.stats import Distribution


def env_int(name, default, lo, hi):
    """環境変数の整数を範囲内に丸めて返す。不正値は default。"""
    try:
        v = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def audio_max_age_ms():
    """送信キューで保持する音声の最大年齢。これより古いものは捨てる。"""
    return env_int("MUSEPHONE_AUDIO_MAX_AGE_MS", 1500, 200, 10000)


class ThroughputSeries:
    """1秒バケットの送受信バイト数 (audio/ctrl別)。"""

    KEYS = ("sent_audio", "sent_ctrl", "recv_audio", "recv_ctrl")

    def __init__(self, max_buckets=900):
        self.max_buckets = max_buckets
        self.buckets = {}

    def add(self, t, key, nbytes):
        if key not in self.KEYS or not nbytes:
            return
        b = int(t)
        bk = self.buckets.get(b)
        if bk is None:
            if len(self.buckets) >= self.max_buckets:
                return
            bk = {k: 0 for k in self.KEYS}
            self.buckets[b] = bk
        bk[key] += int(nbytes)

    def summary(self):
        series = []
        totals = {k: 0 for k in self.KEYS}
        peak = {k: 0 for k in self.KEYS}
        for b in sorted(self.buckets):
            bk = self.buckets[b]
            row = {"t": b}
            for k in self.KEYS:
                row[k + "_bps"] = bk[k] * 8
                totals[k] += bk[k]
                peak[k] = max(peak[k], bk[k] * 8)
            series.append(row)
        return {"series_1s": series, "total_bytes": totals,
                "peak_bps": peak}


class FrameAgeEstimator:
    """送信ts (送信側セッション相対ms) と受信到着時刻から遅延を推定。

    両側の時計・基点は異なるため絶対年齢は分からない。
    (到着ms - ts) の最小値を基準とし、そこからの超過分を
    キューイング遅延とみなす。停滞後に一括流入した古いフレームは
    超過分が大きくなる。
    """

    def __init__(self):
        self._baseline = None
        self.excess = Distribution()
        self.last_excess_ms = None
        self.max_excess_ms = 0.0

    def note(self, arrival_ms, sender_ts_ms):
        if sender_ts_ms is None:
            return None
        delta = arrival_ms - sender_ts_ms
        if self._baseline is None or delta < self._baseline:
            self._baseline = delta
        excess = max(0.0, delta - self._baseline)
        self.last_excess_ms = round(excess, 1)
        self.max_excess_ms = max(self.max_excess_ms, excess)
        self.excess.add(excess)
        return excess

    def summary(self):
        return {"queueing_delay_ms": self.excess.summary(),
                "last_excess_ms": self.last_excess_ms,
                "max_excess_ms": round(self.max_excess_ms, 1)}
