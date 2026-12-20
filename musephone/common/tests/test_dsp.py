"""dsp 純関数群のテスト (stdlib のみ、決定的入力)。"""
import math
import struct
import sys
import threading
import unittest

from musephone.common import dsp


def _tone(freq, amp, n=320, sr=16000):
    return [int(round(amp * math.sin(2 * math.pi * freq * i / sr)))
            for i in range(n)]


def _noise(seed, count=320):
    """振幅 ±6000 の決定的 LCG 雑音サンプル。"""
    x = seed
    out = []
    for _ in range(count):
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        out.append((x >> 16) % 12001 - 6000)
    return out


class DspConstantsTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(dsp.SAMPLE_RATE, 16000)
        self.assertEqual(dsp.FRAME_MS, 20)
        self.assertEqual(dsp.FRAME_SAMPLES, 320)
        self.assertEqual(dsp.FRAME_SAMPLES,
                         dsp.SAMPLE_RATE * dsp.FRAME_MS // 1000)
        self.assertEqual(dsp.TONE_FREQ_BANDS, ((350, 450), (800, 950)))
        self.assertEqual(dsp.TONE_RMS_MIN, 40)
        self.assertEqual(dsp.TONE_CREST_MAX, 2.6)
        self.assertEqual(dsp.TONE_CONC_MIN, 0.45)


class SpectralConcentrationTest(unittest.TestCase):
    def test_wrong_length_returns_zero(self):
        self.assertEqual(dsp.spectral_concentration([]), (0.0, 0))
        self.assertEqual(dsp.spectral_concentration([1] * 319), (0.0, 0))
        self.assertEqual(dsp.spectral_concentration([1] * 321), (0.0, 0))

    def test_all_zero_returns_zero(self):
        self.assertEqual(dsp.spectral_concentration([0] * 320), (0.0, 0))

    def test_pure_400hz(self):
        conc, freq = dsp.spectral_concentration(_tone(400, 3000))
        self.assertEqual(freq, 400)
        self.assertAlmostEqual(conc, 0.6646, places=3)
        self.assertGreater(conc, dsp.TONE_CONC_MIN)

    def test_pure_880hz(self):
        conc, freq = dsp.spectral_concentration(_tone(880, 3000))
        self.assertEqual(freq, 900)
        self.assertAlmostEqual(conc, 0.5402, places=3)
        self.assertGreater(conc, dsp.TONE_CONC_MIN)

    def test_lcg_noise_low_concentration(self):
        conc, freq = dsp.spectral_concentration(_noise(12345))
        self.assertEqual(freq, 250)
        self.assertAlmostEqual(conc, 0.0159, places=3)
        self.assertLess(conc, 0.1)


class IsToneFrameTest(unittest.TestCase):
    def test_inband_pure_tones_true(self):
        for freq in (400, 880):
            samples = _tone(freq, 3000)
            self.assertTrue(dsp.is_tone_frame(samples, dsp.frame_rms(samples)),
                            msg=freq)

    def test_out_of_band_tones_false(self):
        for freq in (150, 1000):
            samples = _tone(freq, 3000)
            self.assertFalse(dsp.is_tone_frame(samples, dsp.frame_rms(samples)),
                             msg=freq)

    def test_tiny_amplitude_and_zero_false(self):
        small = _tone(400, 20)
        self.assertLess(dsp.frame_rms(small), dsp.TONE_RMS_MIN)
        self.assertFalse(dsp.is_tone_frame(small, dsp.frame_rms(small)))
        self.assertFalse(dsp.is_tone_frame([0] * 320, 0.0))

    def test_impulse_false(self):
        samples = [3000] + [0] * 319
        rms = dsp.frame_rms(samples)
        self.assertGreater(max(abs(s) for s in samples) / rms,
                           dsp.TONE_CREST_MAX)
        self.assertFalse(dsp.is_tone_frame(samples, rms))

    def test_noise_false(self):
        samples = _noise(12345)
        self.assertFalse(dsp.is_tone_frame(samples, dsp.frame_rms(samples)))

    def test_rms_threshold_boundary(self):
        samples = _tone(400, 41)
        self.assertTrue(dsp.is_tone_frame(samples, 40))
        self.assertFalse(dsp.is_tone_frame(samples, 39))

    def test_empty_samples_false(self):
        self.assertFalse(dsp.is_tone_frame([], 1000))
        self.assertFalse(dsp.is_tone_frame((), 1000))
        self.assertFalse(dsp.is_tone_frame([], 0))


class ResampleTest(unittest.TestCase):
    def test_empty_one_byte_one_sample(self):
        self.assertEqual(dsp.resample_24k_to_16k(b""), b"")
        self.assertEqual(dsp.resample_24k_to_16k(b"\x01"), b"")
        self.assertEqual(dsp.resample_24k_to_16k(struct.pack("<h", 123)), b"")

    def test_odd_trailing_byte_ignored(self):
        pcm = struct.pack("<2h", 100, 200) + b"\xff"
        self.assertEqual(dsp.resample_24k_to_16k(pcm),
                         struct.pack("<1h", 100))

    def test_linear_interpolation_3_samples(self):
        pcm = struct.pack("<3h", 0, 100, 200)
        self.assertEqual(dsp.resample_24k_to_16k(pcm),
                         struct.pack("<2h", 0, 150))

    def test_linear_interpolation_6_samples(self):
        src = [0, 300, 600, 900, 1200, 1500]
        pcm = struct.pack("<6h", *src)
        self.assertEqual(dsp.resample_24k_to_16k(pcm),
                         struct.pack("<4h", 0, 450, 900, 1350))

    def test_480_to_320_length_and_constant(self):
        pcm = struct.pack("<480h", *([1000] * 480))
        out = dsp.resample_24k_to_16k(pcm)
        self.assertEqual(len(out), 640)
        self.assertEqual(dsp.pcm_samples(out), (1000,) * 320)


class PcmHelpersTest(unittest.TestCase):
    def test_pcm_samples(self):
        self.assertEqual(dsp.pcm_samples(b""), ())
        self.assertEqual(dsp.pcm_samples(b"\x01"), ())
        self.assertEqual(
            dsp.pcm_samples(struct.pack("<3h", 1, -2, 32767) + b"\x00"),
            (1, -2, 32767))

    def test_frame_rms_empty_and_silence(self):
        self.assertEqual(dsp.frame_rms(b""), 0.0)
        self.assertEqual(dsp.frame_rms(b"\x00"), 0.0)
        self.assertEqual(dsp.frame_rms(b"\x00" * 640), 0.0)

    def test_frame_rms_bytes_and_sample_sequence(self):
        pcm = struct.pack("<2h", 3, 4)
        expected = math.sqrt(12.5)
        self.assertAlmostEqual(dsp.frame_rms(pcm), expected, places=9)
        self.assertAlmostEqual(dsp.frame_rms((3, 4)), expected, places=9)
        self.assertAlmostEqual(dsp.frame_rms([-10, -10]), 10.0, places=9)
        self.assertAlmostEqual(dsp.frame_rms(struct.pack("<h", 100)),
                               100.0, places=9)

    def test_frame_rms_bytearray_and_memoryview(self):
        pcm = struct.pack("<2h", 3, 4)
        self.assertAlmostEqual(dsp.frame_rms(bytearray(pcm)),
                               math.sqrt(12.5), places=9)
        self.assertAlmostEqual(dsp.frame_rms(memoryview(pcm)),
                               math.sqrt(12.5), places=9)


class DitherFrameTest(unittest.TestCase):
    def setUp(self):
        self._saved = dsp._DITHER_STATE[0]

    def tearDown(self):
        dsp._DITHER_STATE[0] = self._saved

    def test_default_length_bounds_and_nonzero(self):
        try:
            frame = dsp.dither_frame()
        finally:
            dsp._DITHER_STATE[0] = self._saved
        self.assertEqual(len(frame), 320 * 2)
        samples = dsp.pcm_samples(frame)
        self.assertEqual(len(samples), 320)
        self.assertTrue(any(s != 0 for s in samples))
        self.assertTrue(all(-30 <= s <= 30 for s in samples))
        self.assertLess(dsp.frame_rms(frame), 60)

    def test_deterministic_sequence_and_state_advance(self):
        dsp._DITHER_STATE[0] = 0x2545F491
        try:
            first = dsp.dither_frame(16)
            second = dsp.dither_frame(8)
            state_after = dsp._DITHER_STATE[0]
        finally:
            dsp._DITHER_STATE[0] = self._saved

        x = 0x2545F491
        expected = []
        for _ in range(24):
            x = (1103515245 * x + 12345) & 0x7FFFFFFF
            expected.append((x >> 16) % 61 - 30)
        self.assertEqual(dsp.pcm_samples(first), tuple(expected[:16]))
        self.assertEqual(dsp.pcm_samples(second), tuple(expected[16:]))
        self.assertEqual(state_after, x)

    def test_zero_samples_returns_empty_and_keeps_state(self):
        dsp._DITHER_STATE[0] = 12345
        try:
            frame = dsp.dither_frame(0)
            state_after = dsp._DITHER_STATE[0]
        finally:
            dsp._DITHER_STATE[0] = self._saved
        self.assertEqual(frame, b"")
        self.assertEqual(state_after, 12345)


class DitherFrameConcurrencyTest(unittest.TestCase):
    def test_concurrent_calls_keep_sequential_sequence(self):
        saved_state = dsp._DITHER_STATE[0]
        saved_interval = sys.getswitchinterval()
        try:
            dsp._DITHER_STATE[0] = 0x2545F491
            expected = [dsp.dither_frame(32) for _ in range(80)]
            dsp._DITHER_STATE[0] = 0x2545F491
            sys.setswitchinterval(1e-6)
            results = [[] for _ in range(4)]
            barrier = threading.Barrier(5)

            def worker(idx):
                barrier.wait()
                for _ in range(20):
                    results[idx].append(dsp.dither_frame(32))

            threads = [threading.Thread(target=worker, args=(i,))
                       for i in range(4)]
            for t in threads:
                t.start()
            barrier.wait()
            for t in threads:
                t.join(5)
            combined = [f for r in results for f in r]
            self.assertEqual(len(combined), 80)
            self.assertEqual(sorted(combined), sorted(expected))
        finally:
            dsp._DITHER_STATE[0] = saved_state
            sys.setswitchinterval(saved_interval)


if __name__ == "__main__":
    unittest.main()
