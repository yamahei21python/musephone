"""framing フレームプロトコル / FrameChannel のテスト (fake socket のみ)。"""
import json
import socket
import threading
import time
import unittest
from unittest import mock

from musephone.common import framing


class FakeSocket:
    """recv がチャンクリストを順に返し、sendall を記録するソケット。"""

    def __init__(self, chunks=()):
        self.chunks = list(chunks)
        self.sent = []

    def recv(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data):
        self.sent.append(data)


def _wire(frame):
    return framing.LEN.pack(len(frame)) + frame


def _take_wire_frame(blob):
    (n,) = framing.LEN.unpack(blob[:framing.LEN.size])
    end = framing.LEN.size + n
    return blob[framing.LEN.size:end], blob[end:]


def _drain(chunks):
    """recv_loop を EOF まで実行し (ch, audio, ctrl, closed) を返す。"""
    audio, ctrl, closed = [], [], []
    ch = framing.FrameChannel(FakeSocket(chunks), t0=0.0)
    ch.recv_loop(audio.append, ctrl.append, lambda: closed.append(1))
    return ch, audio, ctrl, closed


class FrameCodecTest(unittest.TestCase):
    def test_constants_and_header_layout(self):
        self.assertEqual(framing.MAGIC, b"MP")
        self.assertEqual(framing.VERSION, 1)
        self.assertEqual(framing.TYPE_AUDIO, 1)
        self.assertEqual(framing.TYPE_BYE, 3)
        self.assertEqual(framing.TYPE_CTRL, 10)
        self.assertEqual(framing.HEADER.size, 12)
        self.assertEqual(framing.LEN.size, 2)

    def test_pack_unpack_roundtrip(self):
        frame = framing.pack_frame(7, 1234, b"\x01\x02\x03", framing.TYPE_CTRL)
        self.assertEqual(frame[:2], b"MP")
        self.assertEqual(frame[2], 1)
        self.assertEqual(frame[3], framing.TYPE_CTRL)
        self.assertEqual(len(frame), 12 + 3)
        ftype, seq, ts, payload = framing.unpack_frame(frame)
        self.assertEqual((ftype, seq, ts, payload),
                         (framing.TYPE_CTRL, 7, 1234, b"\x01\x02\x03"))

    def test_pack_unpack_empty_payload(self):
        frame = framing.pack_frame(0, 0, b"")
        self.assertEqual(len(frame), 12)
        self.assertEqual(framing.unpack_frame(frame),
                         (framing.TYPE_AUDIO, 0, 0, b""))

    def test_seq_and_ts_wrap_32bit(self):
        ftype, seq, ts, payload = framing.unpack_frame(
            framing.pack_frame(0x100000005, 0x10000000A, b"x"))
        self.assertEqual((ftype, seq, ts, payload),
                         (framing.TYPE_AUDIO, 5, 10, b"x"))
        _, seq, ts, _ = framing.unpack_frame(framing.pack_frame(-1, -1, b""))
        self.assertEqual((seq, ts), (0xFFFFFFFF, 0xFFFFFFFF))
        _, seq, ts, _ = framing.unpack_frame(
            framing.pack_frame(0xFFFFFFFF, 0xFFFFFFFF, b""))
        self.assertEqual((seq, ts), (0xFFFFFFFF, 0xFFFFFFFF))

    def test_unpack_short_header_raises(self):
        for data in (b"", b"MP", b"\x00" * 11):
            with self.assertRaises(ValueError):
                framing.unpack_frame(data)

    def test_unpack_bad_magic_raises(self):
        frame = bytearray(framing.pack_frame(1, 2, b"p"))
        frame[0] = ord("X")
        with self.assertRaises(ValueError):
            framing.unpack_frame(bytes(frame))

    def test_unpack_bad_version_raises(self):
        frame = bytearray(framing.pack_frame(1, 2, b"p"))
        frame[2] = framing.VERSION + 1
        with self.assertRaises(ValueError):
            framing.unpack_frame(bytes(frame))


class FrameChannelSendTest(unittest.TestCase):
    def test_init_defaults_and_t0(self):
        with mock.patch.object(framing.time, "monotonic", return_value=42.0):
            ch = framing.FrameChannel(FakeSocket())
        self.assertEqual(ch.t0, 42.0)
        self.assertEqual(ch.seq, 0)
        self.assertEqual(ch.sent_bytes, 0)
        self.assertEqual(ch.recv_bytes, 0)
        self.assertIsNone(ch.last_seq)

    def test_init_explicit_t0_skips_monotonic(self):
        with mock.patch.object(framing.time, "monotonic",
                               side_effect=AssertionError("called")):
            ch = framing.FrameChannel(FakeSocket(), t0=5.0)
        self.assertEqual(ch.t0, 5.0)

    def test_ts_uses_monotonic(self):
        ch = framing.FrameChannel(FakeSocket(), t0=10.0)
        with mock.patch.object(framing.time, "monotonic", return_value=10.25):
            self.assertEqual(ch._ts(), 250)
        with mock.patch.object(framing.time, "monotonic", return_value=10.0):
            self.assertEqual(ch._ts(), 0)

    def test_send_one_frame(self):
        sock = FakeSocket()
        ch = framing.FrameChannel(sock, t0=0.0)
        with mock.patch.object(framing.time, "monotonic", return_value=1.5):
            ch.send(framing.TYPE_AUDIO, b"ab")
        self.assertEqual(len(sock.sent), 1)
        frame = framing.pack_frame(0, 1500, b"ab", framing.TYPE_AUDIO)
        self.assertEqual(sock.sent[0], framing.LEN.pack(len(frame)) + frame)
        self.assertEqual(ch.seq, 1)
        self.assertEqual(ch.sent_bytes, 2 + 12 + 2)

    def test_send_seq_monotonic_and_sent_bytes(self):
        sock = FakeSocket()
        ch = framing.FrameChannel(sock, t0=0.0)
        with mock.patch.object(framing.time, "monotonic", return_value=1.0):
            ch.send(framing.TYPE_AUDIO, b"a")
            ch.send(framing.TYPE_AUDIO, b"bb")
            ch.send(framing.TYPE_AUDIO, b"ccc")
        self.assertEqual(ch.seq, 3)
        self.assertEqual(len(sock.sent), 3)
        blob = b"".join(sock.sent)
        self.assertEqual(ch.sent_bytes, len(blob))
        seqs = []
        ts_list = []
        sizes = []
        for _ in range(3):
            frame, blob = _take_wire_frame(blob)
            _, seq, ts, _ = framing.unpack_frame(frame)
            seqs.append(seq)
            ts_list.append(ts)
            sizes.append(len(frame))
        self.assertEqual(blob, b"")
        self.assertEqual(seqs, [0, 1, 2])
        self.assertEqual(ts_list, [1000, 1000, 1000])
        self.assertEqual(sizes, [13, 14, 15])

    def test_send_ctrl_encodes_json(self):
        sock = FakeSocket()
        ch = framing.FrameChannel(sock, t0=0.0)
        obj = {"type": "hello", "n": 3}
        with mock.patch.object(framing.time, "monotonic", return_value=2.0):
            ch.send_ctrl(obj)
        frame, rest = _take_wire_frame(sock.sent[0])
        self.assertEqual(rest, b"")
        ftype, seq, ts, payload = framing.unpack_frame(frame)
        self.assertEqual((ftype, seq, ts), (framing.TYPE_CTRL, 0, 2000))
        self.assertEqual(json.loads(payload.decode()), obj)
        self.assertEqual(ch.seq, 1)

    def test_send_batch_single_sendall_and_ts_per_frame(self):
        sock = FakeSocket()
        ch = framing.FrameChannel(sock, t0=0.0)
        with mock.patch.object(framing.time, "monotonic",
                               side_effect=iter(range(1, 100))):
            ch.send_batch(framing.TYPE_CTRL, [b"a", b"bb", b"ccc"])
        self.assertEqual(len(sock.sent), 1)
        self.assertEqual(ch.sent_bytes, len(sock.sent[0]))
        self.assertEqual(ch.seq, 3)
        blob = sock.sent[0]
        parsed = []
        for _ in range(3):
            frame, blob = _take_wire_frame(blob)
            parsed.append(framing.unpack_frame(frame))
        self.assertEqual(blob, b"")
        self.assertEqual(parsed, [
            (framing.TYPE_CTRL, 0, 1000, b"a"),
            (framing.TYPE_CTRL, 1, 2000, b"bb"),
            (framing.TYPE_CTRL, 2, 3000, b"ccc"),
        ])

    def test_send_then_batch_seq_continues(self):
        sock = FakeSocket()
        ch = framing.FrameChannel(sock, t0=0.0)
        with mock.patch.object(framing.time, "monotonic", return_value=1.0):
            ch.send(framing.TYPE_AUDIO, b"0")
            ch.send_batch(framing.TYPE_AUDIO, [b"1", b"2"])
        frame, _ = _take_wire_frame(sock.sent[0])
        self.assertEqual(framing.unpack_frame(frame)[1], 0)
        frames = []
        blob = sock.sent[1]
        for _ in range(2):
            frame, blob = _take_wire_frame(blob)
            frames.append(framing.unpack_frame(frame))
        self.assertEqual([f[1] for f in frames], [1, 2])
        self.assertEqual([f[3] for f in frames], [b"1", b"2"])
        self.assertEqual(ch.seq, 3)

    def test_attach_tunes_socket_with_configured_sndbuf(self):
        sock = mock.Mock()
        ch = framing.FrameChannel(None, t0=0.0, sndbuf_bytes=12345)
        ch.attach(sock)
        sock.setsockopt.assert_called_once_with(
            socket.SOL_SOCKET, socket.SO_SNDBUF, 12345)

    def test_attach_default_sndbuf_is_constant(self):
        sock = mock.Mock()
        ch = framing.FrameChannel(None, t0=0.0)
        ch.attach(sock)
        sock.setsockopt.assert_called_once_with(
            socket.SOL_SOCKET, socket.SO_SNDBUF, framing.SNDBUF_BYTES)


class FrameChannelRecvTest(unittest.TestCase):
    def test_init_last_seq_none(self):
        ch = framing.FrameChannel(FakeSocket(), t0=0.0)
        self.assertIsNone(ch.last_seq)

    def test_split_chunks_reassemble_audio_and_ctrl(self):
        audio_frame = framing.pack_frame(5, 10, b"\x01\x02\x03",
                                         framing.TYPE_AUDIO)
        ctrl_frame = framing.pack_frame(6, 20, b'{"x": 1}',
                                        framing.TYPE_CTRL)
        raw = _wire(audio_frame) + _wire(ctrl_frame)
        chunks = [raw[i:i + 1] for i in range(len(raw))]
        ch, audio, ctrl, closed = _drain(chunks)
        self.assertEqual(audio, [b"\x01\x02\x03"])
        self.assertEqual(ctrl, [{"x": 1}])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 5)
        self.assertEqual(ch.recv_bytes, len(raw))

    def test_multiple_frames_in_one_chunk(self):
        frames = [
            framing.pack_frame(0, 100, b"\x00", framing.TYPE_AUDIO),
            framing.pack_frame(1, 101, b"\x01", framing.TYPE_AUDIO),
            framing.pack_frame(2, 102, b'{"k": 2}', framing.TYPE_CTRL),
        ]
        raw = b"".join(_wire(f) for f in frames)
        ch, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [b"\x00", b"\x01"])
        self.assertEqual(ctrl, [{"k": 2}])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 1)
        self.assertEqual(ch.recv_bytes, len(raw))

    def test_audio_payload_and_ctrl_dict_dispatch(self):
        raw = (_wire(framing.pack_frame(0, 0, b"PAY", framing.TYPE_AUDIO))
               + _wire(framing.pack_frame(1, 0, b'{"a": [1, 2]}',
                                         framing.TYPE_CTRL)))
        _, audio, ctrl, _ = _drain([raw])
        self.assertIsInstance(audio[0], bytes)
        self.assertEqual(audio[0], b"PAY")
        self.assertEqual(ctrl, [{"a": [1, 2]}])

    def test_ctrl_non_dict_json_skipped_and_continues(self):
        for payload in (b"[]", b"1", b'"s"', b"[1, 2]"):
            with self.subTest(payload=payload):
                raw = b"".join(_wire(f) for f in (
                    framing.pack_frame(0, 0, payload, framing.TYPE_CTRL),
                    framing.pack_frame(1, 0, b'{"ok": 1}', framing.TYPE_CTRL),
                    framing.pack_frame(2, 0, b"a", framing.TYPE_AUDIO),
                ))
                _, audio, ctrl, closed = _drain([raw])
                self.assertEqual(ctrl, [{"ok": 1}])
                self.assertEqual(audio, [b"a"])
                self.assertEqual(closed, [1])

    def test_callback_exceptions_close_once_and_propagate(self):
        raw = b"".join(_wire(f) for f in (
            framing.pack_frame(0, 0, b"a", framing.TYPE_AUDIO),
            framing.pack_frame(1, 0, b'{"x": 1}', framing.TYPE_CTRL),
        ))
        for which in ("audio", "ctrl"):
            with self.subTest(which=which):
                closed = []

                def boom(_):
                    raise RuntimeError("cb failure")

                ch = framing.FrameChannel(FakeSocket([raw]), t0=0.0)
                with self.assertRaises(RuntimeError):
                    if which == "audio":
                        ch.recv_loop(boom, lambda o: None,
                                     lambda: closed.append(1))
                    else:
                        ch.recv_loop(lambda p: None, boom,
                                     lambda: closed.append(1))
                self.assertEqual(closed, [1])

    def test_eof_calls_on_close_once(self):
        _, audio, ctrl, closed = _drain([])
        self.assertEqual(closed, [1])
        self.assertEqual(audio, [])
        self.assertEqual(ctrl, [])

    def test_eof_mid_length_prefix_calls_on_close(self):
        _, audio, ctrl, closed = _drain([b"\x00"])
        self.assertEqual(closed, [1])
        self.assertEqual(audio, [])
        self.assertEqual(ctrl, [])

    def test_eof_mid_frame_calls_on_close(self):
        chunk = framing.LEN.pack(20) + b"\x00" * 3
        ch, audio, ctrl, closed = _drain([chunk])
        self.assertEqual(closed, [1])
        self.assertEqual(audio, [])
        self.assertEqual(ctrl, [])
        self.assertEqual(ch.recv_bytes, 0)

    def test_on_close_optional_none(self):
        ch = framing.FrameChannel(FakeSocket([]), t0=0.0)
        ch.recv_loop(lambda p: None, lambda o: None)
        ch2 = framing.FrameChannel(
            FakeSocket([framing.LEN.pack(20) + b"\x01"]), t0=0.0)
        ch2.recv_loop(lambda p: None, lambda o: None)

    def test_skip_bad_magic_frame(self):
        bad = bytearray(framing.pack_frame(1, 0, b"bad"))
        bad[0] = ord("X")
        good = framing.pack_frame(9, 0, b"ok", framing.TYPE_AUDIO)
        raw = _wire(bytes(bad)) + _wire(good)
        ch, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [b"ok"])
        self.assertEqual(ctrl, [])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 9)

    def test_skip_bad_version_frame(self):
        bad = bytearray(framing.pack_frame(1, 0, b"bad"))
        bad[2] = 9
        good = framing.pack_frame(2, 0, b"ok", framing.TYPE_AUDIO)
        raw = _wire(bytes(bad)) + _wire(good)
        _, audio, _, closed = _drain([raw])
        self.assertEqual(audio, [b"ok"])
        self.assertEqual(closed, [1])

    def test_skip_short_inner_frame(self):
        raw = _wire(b"12345") + _wire(
            framing.pack_frame(3, 0, b"ok", framing.TYPE_AUDIO))
        ch, audio, _, closed = _drain([raw])
        self.assertEqual(audio, [b"ok"])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.recv_bytes, len(raw))

    def test_skip_invalid_ctrl_json_and_unicode(self):
        bad_json = framing.pack_frame(1, 0, b"{bad", framing.TYPE_CTRL)
        bad_utf8 = framing.pack_frame(2, 0, b"\xff\xfe", framing.TYPE_CTRL)
        good = framing.pack_frame(3, 0, b'{"ok": true}', framing.TYPE_CTRL)
        raw = b"".join(_wire(f) for f in (bad_json, bad_utf8, good))
        _, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [])
        self.assertEqual(ctrl, [{"ok": True}])
        self.assertEqual(closed, [1])

    def test_unknown_type_and_bye_ignored(self):
        unknown = framing.pack_frame(1, 0, b"data", 99)
        bye = framing.pack_frame(2, 0, b"", framing.TYPE_BYE)
        audio_frame = framing.pack_frame(7, 0, b"a", framing.TYPE_AUDIO)
        raw = _wire(unknown) + _wire(bye) + _wire(audio_frame)
        ch, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [b"a"])
        self.assertEqual(ctrl, [])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 7)
        self.assertEqual(ch.recv_bytes, len(raw))

    def test_last_seq_updated_by_audio_only(self):
        ctrl1 = framing.pack_frame(9, 0, b'{"n": 0}', framing.TYPE_CTRL)
        a1 = framing.pack_frame(4, 0, b"a1", framing.TYPE_AUDIO)
        a2 = framing.pack_frame(5, 0, b"a2", framing.TYPE_AUDIO)
        ctrl2 = framing.pack_frame(10, 0, b'{"n": 1}', framing.TYPE_CTRL)
        raw = b"".join(_wire(f) for f in (ctrl1, a1, a2, ctrl2))

        audio_seen, ctrl_seen, last_at_close = [], [], []
        ch = framing.FrameChannel(FakeSocket([raw]), t0=0.0)

        def on_audio(payload):
            audio_seen.append((payload, ch.last_seq))

        def on_ctrl(obj):
            ctrl_seen.append((obj, ch.last_seq))

        def on_close():
            last_at_close.append(ch.last_seq)

        ch.recv_loop(on_audio, on_ctrl, on_close)
        self.assertEqual(audio_seen, [(b"a1", 4), (b"a2", 5)])
        self.assertEqual(ctrl_seen, [({"n": 0}, None), ({"n": 1}, 5)])
        self.assertEqual(last_at_close, [5])
        self.assertEqual(ch.last_seq, 5)

    def test_recv_bytes_counts_invalid_frames_too(self):
        bad_magic = bytearray(framing.pack_frame(1, 0, b"bad"))
        bad_magic[0] = ord("X")
        frames = [
            bytes(bad_magic),
            b"123",
            framing.pack_frame(2, 0, b"a", framing.TYPE_AUDIO),
            framing.pack_frame(3, 0, b"{bad", framing.TYPE_CTRL),
        ]
        raw = b"".join(_wire(f) for f in frames)
        ch, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [b"a"])
        self.assertEqual(ctrl, [])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.recv_bytes, len(raw))


class FrameChannelConcurrencyTest(unittest.TestCase):
    def _blocking_socket(self):
        entered = threading.Event()
        release = threading.Event()
        sock = FakeSocket()
        orig_sendall = sock.sendall
        calls = []

        def sendall(data):
            calls.append(data)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(2))
            orig_sendall(data)

        sock.sendall = sendall
        return sock, entered, release

    def test_concurrent_send_serializes_seq_and_frame_generation(self):
        sock, entered, release = self._blocking_socket()
        ch = framing.FrameChannel(sock, t0=0.0)
        packed = []
        orig_pack = framing.pack_frame

        def counting_pack(seq, *a, **kw):
            packed.append(seq)
            return orig_pack(seq, *a, **kw)

        errors = []

        def worker(payload):
            try:
                ch.send(framing.TYPE_AUDIO, payload)
            except Exception as e:  # pragma: no cover
                errors.append(e)

        with mock.patch.object(framing, "pack_frame", counting_pack):
            with mock.patch.object(framing.time, "monotonic", return_value=1.0):
                t1 = threading.Thread(target=worker, args=(b"a",))
                t1.start()
                self.assertTrue(entered.wait(2))
                t2 = threading.Thread(target=worker, args=(b"b",))
                t2.start()
                time.sleep(0.05)
                # 1本目がsendall中は2本目はseq採番/フレーム生成に入らない
                self.assertEqual(len(packed), 1)
                release.set()
                t1.join(2)
                t2.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(packed), [0, 1])
        self.assertEqual(ch.seq, 2)
        self.assertEqual(len(sock.sent), 2)
        frames = []
        for blob in sock.sent:
            frame, rest = _take_wire_frame(blob)
            self.assertEqual(rest, b"")
            frames.append(framing.unpack_frame(frame))
        self.assertEqual(sorted(f[1] for f in frames), [0, 1])
        self.assertEqual([f[3] for f in frames], [b"a", b"b"])

    def test_concurrent_send_batch_serialized_with_send(self):
        sock, entered, release = self._blocking_socket()
        ch = framing.FrameChannel(sock, t0=0.0)
        packed = []
        orig_pack = framing.pack_frame

        def counting_pack(seq, *a, **kw):
            packed.append(seq)
            return orig_pack(seq, *a, **kw)

        errors = []

        def worker(fn, *args):
            try:
                fn(*args)
            except Exception as e:  # pragma: no cover
                errors.append(e)

        with mock.patch.object(framing, "pack_frame", counting_pack):
            with mock.patch.object(framing.time, "monotonic", return_value=1.0):
                t1 = threading.Thread(
                    target=worker, args=(ch.send, framing.TYPE_AUDIO, b"0"))
                t1.start()
                self.assertTrue(entered.wait(2))
                t2 = threading.Thread(
                    target=worker,
                    args=(ch.send_batch, framing.TYPE_AUDIO, [b"1", b"2"]))
                t2.start()
                time.sleep(0.05)
                self.assertEqual(len(packed), 1)
                release.set()
                t1.join(2)
                t2.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(packed), [0, 1, 2])
        self.assertEqual(ch.seq, 3)
        self.assertEqual(ch.sent_bytes, sum(len(b) for b in sock.sent))
        seqs = []
        for blob in sock.sent:
            blob = blob
            while blob:
                frame, blob = _take_wire_frame(blob)
                seqs.append(framing.unpack_frame(frame)[1])
        self.assertEqual(sorted(seqs), [0, 1, 2])


class RecvErrorTest(unittest.TestCase):
    class ErrorSocket:
        def __init__(self, chunks=(), exc=OSError("boom")):
            self.chunks = list(chunks)
            self.exc = exc

        def recv(self, n):
            if self.chunks:
                return self.chunks.pop(0)
            raise self.exc

    def test_recv_oserror_calls_on_close_once_and_returns(self):
        for exc in (OSError("boom"), TimeoutError("timeout")):
            with self.subTest(exc=type(exc).__name__):
                closed = []
                ch = framing.FrameChannel(self.ErrorSocket(exc=exc), t0=0.0)
                ch.recv_loop(lambda p: None, lambda o: None,
                             lambda: closed.append(1))
                self.assertEqual(closed, [1])

    def test_recv_oserror_after_audio_frame_still_closes_once(self):
        frame = framing.pack_frame(4, 0, b"a", framing.TYPE_AUDIO)
        audio, closed = [], []
        ch = framing.FrameChannel(
            self.ErrorSocket([_wire(frame)]), t0=0.0)
        ch.recv_loop(audio.append, lambda o: None, lambda: closed.append(1))
        self.assertEqual(audio, [b"a"])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 4)

    def test_type_bye_ignored_and_last_seq_only_audio(self):
        raw = (_wire(framing.pack_frame(4, 0, b"a", framing.TYPE_AUDIO))
               + _wire(framing.pack_frame(9, 0, b"", framing.TYPE_BYE)))
        ch, audio, ctrl, closed = _drain([raw])
        self.assertEqual(audio, [b"a"])
        self.assertEqual(ctrl, [])
        self.assertEqual(closed, [1])
        self.assertEqual(ch.last_seq, 4)


if __name__ == "__main__":
    unittest.main()
