"""数値分布の集計 (上限付きサンプル保持)。

metrics.py / relay_diag.py / framing.py から使う共通の純関数群。
stdlib のみ。
"""
import math


def percentile(sorted_vals, q):
    """ソート済み列の q 分位 (線形補間)。空なら None。"""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


# 旧 private 名の互換 (metrics._percentile を参照する外部コード向け)
_percentile = percentile


class Distribution:
    """上限付きサンプル保持の分布統計 (ms等の数値列)。"""

    def __init__(self, cap=20000):
        self.cap = cap
        self.vals = []
        self.count = 0
        self._stride = 1

    def add(self, v):
        if v is None or (isinstance(v, float) and not math.isfinite(v)):
            return
        self.count += 1
        if self.count % self._stride == 0:
            self.vals.append(float(v))
        if len(self.vals) >= self.cap:
            # 間引いて保持上限を守る (分布形状は概ね維持)
            self.vals = self.vals[::2]
            self._stride *= 2

    def summary(self, ndigits=1):
        if not self.vals:
            return {"count": self.count}
        s = sorted(self.vals)

        def r(x):
            return round(x, ndigits) if x is not None else None
        return {
            "count": self.count,
            "mean": r(sum(s) / len(s)),
            "p50": r(percentile(s, 0.50)),
            "p95": r(percentile(s, 0.95)),
            "p99": r(percentile(s, 0.99)),
            "min": r(s[0]),
            "max": r(s[-1]),
        }
