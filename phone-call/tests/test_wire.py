"""wire.FrameChannel の送受信テスト (socketpair、実ネットワークなし)。"""
import json
import socket
import threading
import time
import unittest

import helpers  # noqa: F401
import wire
from wire import LEN, pack_frame, unpack_frame


class TestFrameChannel(unittest.TestCase):
    def setUp(self):
        self.sa, self.sb = socket.socketpair()
        self.sa.settimeout(2)
        self.sb.settimeout(2)
        self.addCleanup(self._close)

    def _close(self):
        for s in (self.sa, self.sb):
            try:
                s.close()
            except OSError:
                pass

    def _start_recv(self, ch, audio, ctrl, closed):
        t = threading.Thread(
            target=ch.recv_loop,
            args=(audio.append, ctrl.append,
                  lambda: closed.append(True)), daemon=True)
        t.start()
        return t

    def test_send_audio_and_ctrl_roundtrip(self):
        tx = wire.FrameChannel(self.sa, t0=time.monotonic() - 1.0)
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        tx.send(wire.TYPE_AUDIO, b"\x01\x02")
        tx.send(wire.TYPE_AUDIO, b"\x03\x04")
        tx.send_ctrl({"event": "ping", "n": 1})
        self.assertEqual(tx.seq, 3)
        self.assertGreater(tx.sent_bytes, 0)
        self.sa.close()
        t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertEqual(audio, [b"\x01\x02", b"\x03\x04"])
        self.assertEqual(ctrl, [{"event": "ping", "n": 1}])
        self.assertTrue(closed)
        self.assertEqual(rx.recv_bytes, tx.sent_bytes)

    def test_send_batch_order_and_seq(self):
        tx = wire.FrameChannel(self.sa)
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        payloads = [b"a", b"b", b"c", b"d", b"e"]
        tx.send_batch(wire.TYPE_AUDIO, payloads)
        tx.send_ctrl({"event": "done"})
        self.assertEqual(tx.seq, len(payloads) + 1)
        self.sa.close()
        t.join(timeout=2)
        self.assertEqual(audio, payloads)
        self.assertEqual(ctrl, [{"event": "done"}])
        self.assertTrue(closed)

    def test_batch_frame_timestamps_per_frame(self):
        # tsが各フレームで現時刻 (単一値コピーでない)
        tx = wire.FrameChannel(self.sa, t0=time.monotonic())
        tx.send_batch(wire.TYPE_AUDIO, [b"x", b"y"])
        tx.send(wire.TYPE_AUDIO, b"z")
        raw = b""
        self.sb.settimeout(0.5)
        try:
            while True:
                c = self.sb.recv(65536)
                if not c:
                    break
                raw += c
        except socket.timeout:
            pass
        frames = []
        while raw:
            (flen,) = LEN.unpack(raw[:LEN.size])
            data = raw[LEN.size:LEN.size + flen]
            raw = raw[LEN.size + flen:]
            frames.append(unpack_frame(data))
        self.assertEqual([f[1] for f in frames], [0, 1, 2])
        self.assertTrue(all(f[2] >= 0 for f in frames))

    def test_on_close_called_on_disconnect(self):
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        self.sa.close()
        t.join(timeout=2)
        self.assertTrue(closed)
        self.assertEqual(audio, [])
        self.assertEqual(ctrl, [])

    def test_invalid_frame_and_bad_json_skipped(self):
        tx = wire.FrameChannel(self.sa)
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        # 正常音声
        f1 = pack_frame(0, 0, b"ok", wire.TYPE_AUDIO)
        # 不正フレーム (bad magic)
        bad = b"XX" + pack_frame(1, 0, b"ng", wire.TYPE_AUDIO)[2:]
        # 不正JSON ctrl
        bad_json = pack_frame(2, 0, b"{not json", wire.TYPE_CTRL)
        # 正常ctrl
        good_ctrl = pack_frame(3, 0, json.dumps({"event": "ok"}).encode(),
                               wire.TYPE_CTRL)
        for fr in (f1, bad, bad_json, good_ctrl):
            self.sa.sendall(LEN.pack(len(fr)) + fr)
        self.sa.close()
        t.join(timeout=2)
        self.assertEqual(audio, [b"ok"])
        self.assertEqual(ctrl, [{"event": "ok"}])
        self.assertTrue(closed)
        _ = tx

    def test_type_bye_reexported(self):
        from musephone.common import framing
        self.assertIs(wire.TYPE_BYE, framing.TYPE_BYE)
        self.assertEqual(wire.TYPE_BYE, 3)

    def test_type_bye_frame_ignored_by_recv(self):
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        bye = pack_frame(1, 0, b"", wire.TYPE_BYE)
        audio_frame = pack_frame(2, 0, b"ok", wire.TYPE_AUDIO)
        self.sa.sendall(LEN.pack(len(bye)) + bye
                        + LEN.pack(len(audio_frame)) + audio_frame)
        self.sa.close()
        t.join(timeout=2)
        self.assertEqual(audio, [b"ok"])
        self.assertEqual(ctrl, [])
        self.assertTrue(closed)
        self.assertEqual(rx.last_seq, 2)

    def test_non_dict_ctrl_skipped(self):
        # 正常JSONだがdictでない ctrl は捨てる (on_ctrlの .get で落ちない)。
        rx = wire.FrameChannel(self.sb)
        audio, ctrl, closed = [], [], []
        t = self._start_recv(rx, audio, ctrl, closed)
        bad = pack_frame(0, 0, json.dumps([1, 2]).encode(), wire.TYPE_CTRL)
        good = pack_frame(1, 0, json.dumps({"event": "ok"}).encode(),
                          wire.TYPE_CTRL)
        self.sa.sendall(LEN.pack(len(bad)) + bad + LEN.pack(len(good)) + good)
        self.sa.close()
        t.join(timeout=2)
        self.assertEqual(ctrl, [{"event": "ok"}])
        self.assertTrue(closed)

    def test_on_close_once_on_recv_oserror(self):
        # recv の OSError (接続リセット等) でも on_close を1回呼んで終了。
        class _ErrSocket:
            def recv(self, _n):
                raise ConnectionResetError("reset")
        closed = []
        wire.FrameChannel(_ErrSocket()).recv_loop(
            [].append, [].append, lambda: closed.append(True))
        self.assertEqual(closed, [True])


if __name__ == "__main__":
    unittest.main()
