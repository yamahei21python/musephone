"""dsp 純関数のテスト。"""
import struct
import unittest

import helpers
import dsp


class TestDspPure(unittest.TestCase):
    def test_pcm_samples(self):
        self.assertEqual(dsp.pcm_samples(b""), ())
        self.assertEqual(dsp.pcm_samples(struct.pack("<2h", 1, -2)), (1, -2))

    def test_frame_rms_silence_and_tone(self):
        self.assertEqual(dsp.frame_rms(b""), 0.0)
        self.assertEqual(dsp.frame_rms(b"\x00" * 640), 0.0)
        pcm = helpers.tone_pcm_seconds(0.05, freq=440, amp=10000)
        self.assertAlmostEqual(dsp.frame_rms(pcm), helpers.rms(pcm), places=6)
        self.assertGreater(dsp.frame_rms(pcm), 1000)

    def test_frame_rms_sample_sequence(self):
        self.assertAlmostEqual(dsp.frame_rms([3, 4]), 3.5355339, places=6)
        self.assertEqual(dsp.frame_rms([]), 0.0)

    def test_dither_frame_bounds(self):
        frame = dsp.dither_frame(320)
        self.assertEqual(len(frame), 320 * 2)
        samples = dsp.pcm_samples(frame)
        self.assertTrue(any(s != 0 for s in samples))
        self.assertTrue(all(-30 <= s <= 30 for s in samples))
        self.assertLess(dsp.frame_rms(frame), 60)


if __name__ == "__main__":
    unittest.main()
