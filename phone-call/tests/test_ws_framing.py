"""ws_framing (RFC6455 client 純関数) のテスト。"""
import struct
import unittest

import helpers  # noqa: F401
import ws_framing


MASK = b"\x01\x02\x03\x04"


def _xor(data, mask):
    return bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class EncodeFrameTest(unittest.TestCase):
    def test_basic_header_and_masked_payload(self):
        frame = ws_framing.encode_frame(1, b"hi", MASK)
        self.assertEqual(frame, bytes([0x81, 0x82, 1, 2, 3, 4, 0x69, 0x6B]))
        self.assertEqual(len(frame), 2 + 4 + 2)

    def test_empty_payload(self):
        frame = ws_framing.encode_frame(9, b"", MASK)
        self.assertEqual(frame, bytes([0x89, 0x80]) + MASK)
        self.assertEqual(len(frame), 6)

    def test_mask_period_and_reversible(self):
        payload = bytes(range(10))
        frame = ws_framing.encode_frame(2, payload, MASK)
        self.assertEqual(frame[:2], bytes([0x82, 0x80 | len(payload)]))
        self.assertEqual(frame[2:6], MASK)
        masked = frame[6:]
        self.assertEqual(masked, _xor(payload, MASK))
        self.assertEqual(masked[0] ^ MASK[0], payload[0])
        self.assertEqual(masked[4] ^ MASK[0], payload[4])
        self.assertEqual(masked[1] ^ MASK[1], payload[1])
        self.assertEqual(masked[5] ^ MASK[1], payload[5])
        self.assertEqual(_xor(masked, MASK), payload)

    def test_length_boundary_125(self):
        payload = b"A" * 125
        frame = ws_framing.encode_frame(1, payload, MASK)
        self.assertEqual(frame[:2], bytes([0x81, 0x80 | 125]))
        self.assertEqual(frame[2:6], MASK)
        self.assertEqual(len(frame), 2 + 4 + 125)

    def test_length_boundary_126(self):
        payload = b"B" * 126
        frame = ws_framing.encode_frame(1, payload, MASK)
        self.assertEqual(frame[:4],
                         bytes([0x81, 0x80 | 126]) + struct.pack(">H", 126))
        self.assertEqual(frame[4:8], MASK)
        self.assertEqual(len(frame), 4 + 4 + 126)
        self.assertEqual(_xor(frame[8:], MASK), payload)

    def test_length_boundary_65535(self):
        payload = b"\x00" * 65535
        frame = ws_framing.encode_frame(2, payload, MASK)
        self.assertEqual(
            frame[:8],
            bytes([0x82, 0x80 | 126]) + struct.pack(">H", 65535) + MASK)
        self.assertEqual(len(frame), 4 + 4 + 65535)

    def test_length_boundary_65536(self):
        payload = b"\x00" * 65536
        frame = ws_framing.encode_frame(2, payload, MASK)
        self.assertEqual(
            frame[:14],
            bytes([0x82, 0x80 | 127]) + struct.pack(">Q", 65536) + MASK)
        self.assertEqual(len(frame), 10 + 4 + 65536)

    def test_opcode_bits_and_input_unchanged(self):
        payload = b"xyz"
        for opcode in (0, 1, 2, 9, 10, 15):
            frame = ws_framing.encode_frame(opcode, payload, MASK)
            self.assertEqual(frame[0], 0x80 | opcode)
        self.assertEqual(payload, b"xyz")
        self.assertEqual(MASK, b"\x01\x02\x03\x04")


class TryTakeFrameTest(unittest.TestCase):
    def test_empty_and_one_byte_none(self):
        self.assertIsNone(ws_framing.try_take_frame(b""))
        self.assertIsNone(ws_framing.try_take_frame(b"\x81"))

    def test_partial_prefixes_of_masked_frame_none(self):
        frame = ws_framing.encode_frame(1, b"hello", MASK)
        for n in range(len(frame)):
            self.assertIsNone(ws_framing.try_take_frame(frame[:n]),
                              msg=f"prefix={n}")

    def test_unmasked_roundtrip(self):
        raw = bytes([0x81, 0x02]) + b"ab"
        self.assertEqual(ws_framing.try_take_frame(raw),
                         ((True, 1, b"ab"), b""))

    def test_masked_roundtrip_various_lengths(self):
        payloads = [b"", b"x", b"hello world", bytes(range(256)), b"Z" * 130]
        for payload in payloads:
            frame = ws_framing.encode_frame(2, payload, MASK)
            self.assertEqual(ws_framing.try_take_frame(frame),
                             ((True, 2, payload), b""),
                             msg=len(payload))

    def test_two_frames_concatenated(self):
        first = bytes([0x81, 0x02]) + b"ab"
        second = bytes([0x81, 0x03]) + b"xyz"
        buf = first + second
        res1 = ws_framing.try_take_frame(buf)
        self.assertEqual(res1, ((True, 1, b"ab"), second))
        self.assertEqual(ws_framing.try_take_frame(res1[1]),
                         ((True, 1, b"xyz"), b""))

    def test_fin_false(self):
        raw = bytes([0x01, 0x02]) + b"ab"
        res = ws_framing.try_take_frame(raw)
        self.assertEqual(res, ((False, 1, b"ab"), b""))

    def test_ping_empty_unmasked(self):
        res = ws_framing.try_take_frame(bytes([0x89, 0x00]))
        self.assertEqual(res, ((True, 9, b""), b""))

    def test_ext16_payload_and_partial_header(self):
        payload = b"E" * 300
        hdr = bytes([0x81, 126]) + struct.pack(">H", 300)
        raw = hdr + payload
        self.assertEqual(ws_framing.try_take_frame(raw),
                         ((True, 1, payload), b""))
        for n in range(len(raw)):
            self.assertIsNone(ws_framing.try_take_frame(raw[:n]),
                              msg=f"prefix={n}")

    def test_ext16_zero_payload(self):
        raw = bytes([0x89, 126]) + struct.pack(">H", 0)
        self.assertEqual(ws_framing.try_take_frame(raw),
                         ((True, 9, b""), b""))

    def test_ext64_unmasked_65536(self):
        payload = b"\x00" * 65536
        raw = (bytes([0x82, 127]) + struct.pack(">Q", 65536) + payload)
        res = ws_framing.try_take_frame(raw)
        self.assertEqual(res, ((True, 2, payload), b""))
        self.assertIsNone(ws_framing.try_take_frame(raw[:9]))

    def test_ext64_masked_short_payload(self):
        payload = b"tiny"
        mask = bytes([0xAA, 0xBB, 0xCC, 0xDD])
        raw = (bytes([0x81, 0x80 | 127]) + struct.pack(">Q", len(payload))
               + mask + _xor(payload, mask))
        self.assertEqual(ws_framing.try_take_frame(raw),
                         ((True, 1, payload), b""))
        self.assertIsNone(ws_framing.try_take_frame(raw[:9]))
        self.assertIsNone(ws_framing.try_take_frame(raw[:10]))

    def test_zero_length_masked(self):
        raw = bytes([0x81, 0x80]) + MASK
        self.assertEqual(ws_framing.try_take_frame(raw),
                         ((True, 1, b""), b""))
        for n in range(len(raw)):
            self.assertIsNone(ws_framing.try_take_frame(raw[:n]),
                              msg=f"prefix={n}")

    def test_masked_missing_mask_bytes_none(self):
        self.assertIsNone(ws_framing.try_take_frame(bytes([0x81, 0x82])))
        self.assertIsNone(ws_framing.try_take_frame(
            bytes([0x81, 0x82, 1, 2, 3])))

    def test_input_not_destructive_bytearray(self):
        raw = bytearray(ws_framing.encode_frame(1, b"abc", MASK)
                        + bytes([0x82, 0x01]) + b"z")
        snapshot = bytes(raw)
        res = ws_framing.try_take_frame(raw)
        self.assertEqual(bytes(raw), snapshot)
        self.assertEqual(res, ((True, 1, b"abc"), bytes([0x82, 0x01]) + b"z"))


if __name__ == "__main__":
    unittest.main()
