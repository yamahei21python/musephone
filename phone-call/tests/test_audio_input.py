import os
import struct
import unittest
import wave

import helpers  # noqa: F401
from helpers import speech_like_pcm, tone_pcm
from audio_input import (GainNormalizer, InputProcessor, frame_rms,
                         is_speech_frame, is_tone_frame, _samples)

HERE = os.path.join(os.path.dirname(__file__), "..")


class TestToneDetection(unittest.TestCase):
    def test_ringback_tones(self):
        for freq in (400, 880):
            s = _samples(tone_pcm(freq))
            self.assertTrue(is_tone_frame(s, frame_rms(s)), freq)
            self.assertFalse(is_speech_frame(s, frame_rms(s)), freq)

    def test_speech_like_not_tone(self):
        s = _samples(speech_like_pcm())
        self.assertFalse(is_tone_frame(s, frame_rms(s)))
        self.assertTrue(is_speech_frame(s, frame_rms(s)))

    def test_silence_not_speech(self):
        s = _samples(b"\x00\x00" * 320)
        self.assertFalse(is_speech_frame(s, frame_rms(s)))


class TestGainNormalizer(unittest.TestCase):
    def test_quiet_speech_boosted(self):
        g = GainNormalizer()
        pcm = speech_like_pcm(amp=1200, frames=100)
        out = b"".join(g.process(pcm[i:i + 640])
                       for i in range(0, len(pcm), 640))
        in_rms = frame_rms(_samples(pcm))
        out_rms = frame_rms(_samples(out[-6400:]))
        self.assertGreater(out_rms, in_rms * 1.5)
        self.assertLess(out_rms, 4500)

    def test_loud_not_clipped(self):
        g = GainNormalizer()
        pcm = speech_like_pcm(amp=30000, frames=50)
        out = b"".join(g.process(pcm[i:i + 640])
                       for i in range(0, len(pcm), 640))
        peak = max(abs(s) for s in _samples(out))
        self.assertLessEqual(peak, 31000)

    def test_gain_frozen_on_silence(self):
        g = GainNormalizer()
        before = g.gain
        for _ in range(50):
            g.process(b"\x00\x00" * 320)
        self.assertEqual(g.gain, before)

    def test_all_zero_silence_replaced_with_dither(self):
        # ゲート解放後の無音でも全ゼロPCMは送らない (decisions §4)
        g = GainNormalizer()
        out = g.process(b"\x00\x00" * 320)
        self.assertEqual(len(out), 640)
        self.assertNotEqual(out, b"\x00\x00" * 320)
        self.assertGreater(frame_rms(_samples(out)), 0.0)
        self.assertLess(frame_rms(_samples(out)), 60)


class TestInputProcessor(unittest.TestCase):
    def test_ringtone_held_then_speech_flush(self):
        p = InputProcessor()
        # 呼出音2秒: 微小ディザが返り (デジタル無音はLive切断要因)、
        # ゲートは開かない
        ring = tone_pcm(400, frames=100)
        for i in range(0, len(ring), 640):
            out = p.process(ring[i:i + 640])
            self.assertEqual(len(out), 1)
            self.assertNotEqual(out[0], b"\x00\x00" * 320)
            self.assertLess(frame_rms(_samples(out[0])), 60)
        self.assertFalse(p.gate_released)
        # 無音0.5秒
        for _ in range(25):
            p.process(b"\x00\x00" * 320)
        self.assertFalse(p.gate_released)
        # 発話: 解放され、第一声を含む複数フレームが返る
        speech = speech_like_pcm(frames=25)
        flushed = []
        for i in range(0, len(speech), 640):
            flushed += p.process(speech[i:i + 640])
            if p.gate_released:
                break
        self.assertTrue(p.gate_released)
        self.assertGreater(len(flushed), 1)
        self.assertTrue(any(frame_rms(_samples(f)) > 450 for f in flushed))

    def test_recorded_call4_gate_at_speech(self):
        if not os.path.exists(os.path.join(HERE, "test-call4-user.wav")):
            self.skipTest("recorded fixture not included")
        # 実録音: 呼出音0〜3.3秒、無音、発話5.5〜6.2秒
        with wave.open(os.path.join(HERE, "test-call4-user.wav")) as w:
            pcm = w.readframes(w.getnframes())
        p = InputProcessor()
        released_at = None
        out = []
        for i in range(0, 8 * 32000, 640):
            out += p.process(pcm[i:i + 640])
            if p.gate_released and released_at is None:
                released_at = i / 32000
        self.assertIsNotNone(released_at)
        self.assertGreater(released_at, 5.0)   # 呼出音では解放されない
        self.assertLess(released_at, 6.5)      # 発話開始直後に解放
        # 出力の冒頭5秒は微小ディザのみ (呼出音カット)
        head = b"".join(out)[:5 * 32000]
        self.assertLess(frame_rms(_samples(head)), 60)
        self.assertGreater(frame_rms(_samples(head)), 0.0)

    def test_scaled_to_sco_target6_gate_at_speech(self):
        if not os.path.exists(os.path.join(HERE, "test-call4-user.wav")):
            self.skipTest("recorded fixture not included")
        # SCO音量目標6 (約18〜22dB低下) 相当の0.09倍スケールでも、
        # 呼出音では解放されず発話で解放される (job=11対策の事前検証)
        with wave.open(os.path.join(HERE, "test-call4-user.wav")) as w:
            pcm = w.readframes(w.getnframes())
        samples = _samples(pcm)
        scaled = struct.pack(
            f"<{len(samples)}h", *[int(x * 0.09) for x in samples])
        p = InputProcessor()
        released_at = None
        for i in range(0, 8 * 32000, 640):
            p.process(scaled[i:i + 640])
            if p.gate_released and released_at is None:
                released_at = i / 32000
                break
        self.assertIsNotNone(released_at)
        self.assertGreater(released_at, 5.0)
        self.assertLess(released_at, 6.5)

    def test_gate_released_silence_returns_dither_not_zero(self):
        p = InputProcessor()
        p.gate_released = True
        out = p.process(b"\x00\x00" * 320)
        self.assertEqual(len(out), 1)
        self.assertNotEqual(out[0], b"\x00\x00" * 320)
        self.assertLess(frame_rms(_samples(out[0])), 60)

    def test_quiet_speech_agc_boosts_to_target(self):
        # 目標6相当の小さい発話 (RMS数百) をAGCが目標近辺まで持ち上げる
        g = GainNormalizer()
        g.prime(300)
        self.assertGreater(g.gain, 4.0)  # 旧上限4倍を超えて持ち上げる
        pcm = speech_like_pcm(amp=700, frames=100)
        out = b"".join(g.process(pcm[i:i + 640])
                       for i in range(0, len(pcm), 640))
        out_rms = frame_rms(_samples(out[-6400:]))
        self.assertGreater(out_rms, 1500)


if __name__ == "__main__":
    unittest.main()


class TestInternalBoost(unittest.TestCase):
    """SCO目標6固定+内部増幅強化 (2026-12-20 job=12対策)。"""

    def _scaled(self, name, scale):
        with wave.open(os.path.join(HERE, name)) as w:
            pcm = w.readframes(w.getnframes())
        samples = _samples(pcm)
        return struct.pack(f"<{len(samples)}h",
                           *[int(x * scale) for x in samples])

    def test_job12_quarter_volume_gate_and_boost(self):
        if not os.path.exists(os.path.join(HERE, "store-call-12-user.wav")):
            self.skipTest("recorded fixture not included")
        # job=12録音の1/4音量でもゲート解放し、出力発話RMSが
        # 認識可能な水準 (中央値1500超) まで持ち上がる
        pcm = self._scaled("store-call-12-user.wav", 0.25)
        p = InputProcessor()
        out = []
        for i in range(0, len(pcm) - 639, 640):
            out += p.process(pcm[i:i + 640])
        self.assertTrue(p.gate_released)
        out_rms = sorted(r for r in
                         (frame_rms(_samples(f)) for f in out) if r >= 500)
        self.assertTrue(out_rms)
        self.assertGreater(out_rms[len(out_rms) // 2], 1500)
        self.assertGreater(p.normalizer.gain, 10.0)  # 旧上限10倍超

    def test_prime_high_gain_for_quiet_first_voice(self):
        g = GainNormalizer()
        g.prime(150)  # 静かな第一声
        self.assertGreater(g.gain, 10.0)

    def test_silence_not_amplified_by_expander(self):
        g = GainNormalizer()
        g.gain = 32.0
        # RMS約10の微小ノイズは比例減衰され、大きくならない
        pcm = speech_like_pcm(amp=30, frames=10)
        out = b"".join(g.process(pcm[i:i + 640])
                       for i in range(0, len(pcm), 640))
        self.assertLess(frame_rms(_samples(out)), 200)

class TestLineGateProfile(unittest.TestCase):
    """LINE向けゲート (2026-12-20 line-call実測)。"""

    def test_line_recording_releases_at_speech_not_ringtone(self):
        path = os.path.join(HERE, "line-call-user.wav")
        if not os.path.exists(path):
            self.skipTest("recorded fixture not included")
        with wave.open(path) as w:
            pcm = w.readframes(w.getnframes())
        for profile, lo, hi in (("line", 200, 290), ("phone", 330, 360)):
            p = InputProcessor(profile=profile)
            released = None
            for i in range(0, len(pcm) - 639, 640):
                p.process(pcm[i:i + 640])
                if p.gate_released:
                    released = i // 640
                    break
            self.assertIsNotNone(released, profile)
            self.assertGreater(released, lo, profile)  # 呼出中は解放しない
            self.assertLess(released, hi, profile)
