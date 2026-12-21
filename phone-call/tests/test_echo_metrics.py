#!/usr/bin/env python3
"""エコー相関の時間窓時系列 (echo_metrics) の純関数テスト。"""
import math
import random
import struct
import unittest

import helpers  # noqa: F401
import echo_metrics
import report


def _pcm(samples):
    """int16 列 → PCM s16le bytes。"""
    return struct.pack(f"<{len(samples)}h", *samples)


def _oracle(user_pcm, ai_pcm, base):
    """従来 (report.py 旧実装) の ds + 走査をそのままコピーしたオラクル。"""
    def ds(pcm):
        n = len(pcm) // 2
        s = struct.unpack(f"<{n}h", pcm[:n * 2])
        return [sum(s[i:i + 4]) / 4 for i in range(0, len(s) - 3, 4)]
    user, ai = ds(user_pcm), ds(ai_pcm)
    ai_energy = math.sqrt(sum(y * y for y in ai)) or 1.0
    best, best_lag = 0.0, None
    for lag_ms in range(-500, 2001, 50):
        start = base + int(lag_ms / 1000 * 4000)
        seg = user[start:start + len(ai)]
        if len(seg) < len(ai) // 2:
            continue
        den = math.sqrt(sum(x * x for x in seg)) * ai_energy
        if not den:
            continue
        corr = sum(x * y for x, y in zip(seg, ai)) / den
        if corr > best:
            best, best_lag = corr, lag_ms
    return round(best, 3), best_lag


class _Timing:
    def __init__(self, marks):
        self.marks = marks


def _fake_orch(user_pcm, ai_pcm, first_ai_at=10.0, rec_t=9.0):
    o = object.__new__(report.Orchestrator) \
        if hasattr(report, "Orchestrator") else object.__new__(type("O", (), {}))
    o.first_ai_at = first_ai_at
    o.ai_pcm = bytearray(ai_pcm)
    o.user_pcm = bytearray(user_pcm)
    o.timing = _Timing({"recorder_started": rec_t})
    return o


class TestDownsample(unittest.TestCase):
    def test_average_and_truncate(self):
        pcm = _pcm([4, 8, 12, 16, 0, 4, 8, 12, 99])
        # 4サンプル平均 → [10.0, 6.0]、端数1サンプルは切り捨て
        self.assertEqual(echo_metrics.downsample(pcm), [10.0, 6.0])
        self.assertEqual(echo_metrics.downsample(b""), [])


class TestBestCorrelation(unittest.TestCase):
    def test_detects_known_lag(self):
        rng = random.Random(7)
        ai = [rng.uniform(-1, 1) for _ in range(2000)]
        base = 1000
        user = [0.0] * 12000
        off = base + int(0.4 * 4000)  # 遅延 400ms
        for i, y in enumerate(ai):
            user[off + i] = 0.8 * y
        corr, lag = echo_metrics.best_correlation(user, ai, base)
        self.assertEqual(lag, 400)
        self.assertAlmostEqual(corr, 1.0, places=3)

    def test_empty_inputs_skip(self):
        self.assertEqual(echo_metrics.best_correlation([], [], 0), (0.0, None))
        self.assertEqual(
            echo_metrics.best_correlation([0.0] * 100, [1.0] * 50, 0),
            (0.0, None))  # 分母0 or 領域不足は skip

    def test_negative_start_is_skipped_not_negative_sliced(self):
        # 旧実装は start<0 の slice が末尾へ回り込み、負の遅延で誤一致した
        rng = random.Random(3)
        ai = [rng.uniform(0.5, 1.0) for _ in range(1000)]
        user = [0.0] * 5000
        user[3000:4000] = ai  # 正しい遅延は 750ms (start=3000)
        corr, lag = echo_metrics.best_correlation(
            user, ai, 0, lag_ms_range=(-1000, 1000, 50))
        self.assertEqual(lag, 750)
        self.assertGreater(corr, 0.99)

    def test_start_zero_boundary_is_valid(self):
        rng = random.Random(4)
        ai = [rng.uniform(0.5, 1.0) for _ in range(1000)]
        user = [0.0] * 5000
        user[0:1000] = ai
        # base=2000 で lag=-500ms -> start=0 (境界) は評価される
        corr, lag = echo_metrics.best_correlation(
            user, ai, 2000, lag_ms_range=(-500, 0, 50))
        self.assertEqual(lag, -500)
        self.assertGreater(corr, 0.99)

    def test_matches_legacy_oracle(self):
        rng = random.Random(42)
        ai16 = [rng.randint(-20000, 20000) for _ in range(4000 * 4)]
        user16 = [rng.randint(-3000, 3000) for _ in range(16000 * 4)]
        # 合成エコーを混入させて最大値が意味を持つようにする
        ai_ds = echo_metrics.downsample(_pcm(ai16))
        copy = ai_ds[200:1400]
        off = 400 + int(0.75 * 4000)
        for i, v in enumerate(copy):
            user16[(off + i) * 4:(off + i + 1) * 4] = [int(v * 0.3)] * 4
        up, ap = _pcm(user16), _pcm(ai16)
        oc, ol = _oracle(up, ap, 400)
        corr, lag = echo_metrics.best_correlation(
            echo_metrics.downsample(up),
            echo_metrics.downsample(ap), 400)
        self.assertEqual((round(corr, 3), lag), (oc, ol))


class TestWindowed(unittest.TestCase):
    def test_multiple_windows_and_middle_peak(self):
        rng = random.Random(1)
        wlen = 4000  # 1.0秒窓
        n = wlen * 3
        ai = [rng.uniform(-1, 1) for _ in range(n)]
        base = 0
        user = [rng.uniform(-0.01, 0.01) for _ in range(30000)]
        # 中央窓 (w_start=4000) のコピーを lag=400ms で混入
        off = base + wlen + int(0.4 * 4000)
        for i in range(wlen):
            user[off + i] = 0.9 * ai[wlen + i]

        def expand(seq):
            out = []
            for v in seq:
                x = int(max(-1.0, min(1.0, v)) * 20000)
                out.extend([x] * 4)
            return _pcm(out)

        res = echo_metrics.windowed_echo_correlation(
            expand(user), expand(ai), base, window_s=1.0)
        self.assertEqual(res["n_windows"], 3)
        self.assertEqual([w["t_s"] for w in res["windows"]],
                         [0.0, 1.0, 2.0])
        mid = res["windows"][1]
        self.assertEqual(mid["lag_ms"], 400)
        self.assertGreater(mid["max_corr"], 0.99)
        self.assertLess(res["windows"][0]["max_corr"],
                        mid["max_corr"])

    def test_short_tail_window_skipped(self):
        ai = [0.5] * (4000 + 100)  # 2窓目は端数100のみ → skip
        user = [0.1 + 0.001 * (i % 7) for i in range(20000)]

        def expand(seq):
            out = []
            for v in seq:
                x = int(v * 20000)
                out.extend([x] * 4)
            return _pcm(out)

        res = echo_metrics.windowed_echo_correlation(
            expand(user), expand(ai), 0, window_s=1.0)
        self.assertEqual(res["n_windows"], 1)
        # 全窓同じ定数でも overall は第1窓の lag で一致
        self.assertEqual(len(res["overall"]), 2)

    def test_max_windows_cap(self):
        ai = [0.5] * 4000 * 5
        user = [0.1] * 20000

        def expand(seq):
            return _pcm([int(v * 20000) for v in seq for _ in range(4)])

        res = echo_metrics.windowed_echo_correlation(
            expand(user), expand(ai), 0, window_s=1.0, max_windows=2)
        self.assertEqual(res["n_windows"], 2)


class TestReportEchoCorrelation(unittest.TestCase):
    def test_returns_windows_and_matches_legacy(self):
        rng = random.Random(9)
        ai16 = [rng.randint(-15000, 15000) for _ in range(16000 * 10)]
        user16 = [rng.randint(-500, 500) for _ in range(16000 * 12)]
        ai_ds = echo_metrics.downsample(_pcm(ai16))
        base = 4000
        off = base + int(0.6 * 4000)
        for i, v in enumerate(ai_ds[24000:27000]):
            user16[(off + i) * 4:(off + i + 1) * 4] = [int(v * 0.5)] * 4
        up, ap = _pcm(user16), _pcm(ai16)
        orch = _fake_orch(up, ap, first_ai_at=10.0, rec_t=9.0)
        # base = int((10.0 - 9.0) * 4000) = 4000
        got = report.echo_correlation(orch)
        oc, ol = _oracle(up, ap, 4000)
        self.assertEqual(got["max_corr"], oc)
        self.assertEqual(got["lag_ms"], ol)
        self.assertIsInstance(got["windows"], list)
        self.assertEqual(got["n_windows"], len(got["windows"]))
        self.assertGreaterEqual(got["n_windows"], 1)
        for w in got["windows"]:
            self.assertEqual(set(w), {"t_s", "max_corr", "lag_ms"})

    def test_none_when_no_data(self):
        self.assertIsNone(report.echo_correlation(
            _fake_orch(b"", b"")))
        o = _fake_orch(b"\x01\x00", b"\x01\x00")
        o.first_ai_at = None
        self.assertIsNone(report.echo_correlation(o))

    def test_none_on_exception(self):
        o = _fake_orch(b"\x00\x01", b"\x00\x01")
        o.timing = _Timing(None)  # .get で TypeError
        self.assertIsNone(report.echo_correlation(o))


if __name__ == "__main__":
    unittest.main()
