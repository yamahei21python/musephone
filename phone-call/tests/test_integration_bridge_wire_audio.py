"""Bridge ⇔ Link ⇔ wire ⇔ audio_relay の統合テスト (socketpair・fake codec)。

実機・実網を使わず、AF_UNIX socketpair 上で本番の Link / FrameChannel /
TcpSender / TcpReceiver / Bridge を配線して検証する。各待機は明示 timeout。
"""
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import audio_relay
import codec as codec_mod
import pi_bridge
import wire


class _TcpLikeSocket:
    """socketpair 端末を TCP ソケット互換に見せるラッパー。

    Link / TcpSender が呼ぶ setsockopt(TCP_NODELAY) の失敗だけを吸収する。
    """

    def __init__(self, sock):
        self._sock = sock

    def setsockopt(self, *args, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _FakeServer:
    def __init__(self, conn):
        self.conn = conn
        self.closed = False

    def accept(self):
        # TcpReceiver.run は conn.setsockopt(TCP_NODELAY) を呼ぶため包装する
        return _TcpLikeSocket(self.conn), ("127.0.0.1", 0)

    def close(self):
        self.closed = True


def _make_tcp_receiver(conn, codec, on_pcm):
    """TcpReceiver をバインドせず socketpair 接続で動かす実体を作る。"""
    rx = object.__new__(audio_relay.TcpReceiver)
    threading.Thread.__init__(rx, daemon=True)
    rx.srv = _FakeServer(conn)
    rx.codec = codec
    rx.on_pcm = on_pcm
    rx.stats = {"received": 0, "stale_dropped": 0}
    return rx


def _safe_close(*socks):
    for s in socks:
        try:
            s.close()
        except OSError:
            pass


def _shutdown_close(*socks):
    """他スレッドの blocking recv を確実に起動するため shutdown して閉じる。"""
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    _safe_close(*socks)


class _PairCase(unittest.TestCase):
    def _pair(self):
        sa, sb = socket.socketpair()
        sa.settimeout(2.0)
        sb.settimeout(2.0)
        self.addCleanup(_safe_close, sa, sb)
        return sa, sb


class TestLinkSendBatchToTcpReceiver(_PairCase):
    def test_order_pcm_and_received_count(self):
        sa, sb = self._pair()
        received = []
        codec = codec_mod.PcmMockCodec()
        rx = _make_tcp_receiver(sb, codec, received.append)
        link = pi_bridge.Link(_TcpLikeSocket(sa))
        # 20ms PCM 相当の互いに異なるバイト列 (PcmMockCodec は恒等)
        payloads = [bytes([i]) * 640 for i in range(1, 9)]
        t = threading.Thread(target=rx.run, daemon=True)
        t.start()
        try:
            link.send_batch(wire.TYPE_AUDIO, payloads)
        finally:
            _safe_close(sa)
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "TcpReceiver did not finish in 2s")
        self.assertEqual(received, payloads)
        self.assertEqual(rx.stats["received"], len(payloads))
        self.assertEqual(rx.stats["stale_dropped"], 0)


class TestTcpSenderToLinkRecvLoop(_PairCase):
    def test_order_and_bye_termination(self):
        sa, sb = self._pair()
        audio, ctrl, close_calls = [], [], []
        closed = threading.Event()

        def on_close():
            close_calls.append(1)
            closed.set()

        link = pi_bridge.Link(_TcpLikeSocket(sb))
        t = threading.Thread(
            target=link.recv_loop,
            args=(audio.append, ctrl.append, on_close), daemon=True)
        t.start()
        codec = codec_mod.PcmMockCodec()
        pcm_frames = [bytes([0x10 + i]) * 640 for i in range(6)]
        encoded = [codec.encode(p) for p in pcm_frames]
        with mock.patch.object(
                audio_relay.socket, "create_connection",
                return_value=_TcpLikeSocket(sa)):
            sender = audio_relay.TcpSender("127.0.0.1", 1)
        try:
            for frame in encoded:
                sender.send_audio(frame)
        finally:
            sender.close()  # TYPE_BYE 送信 + ソケットclose
        self.assertTrue(closed.wait(2.0), "on_close not called within 2s")
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "recv_loop did not finish in 2s")
        self.assertEqual(audio, encoded)
        self.assertEqual(ctrl, [])
        self.assertEqual(len(close_calls), 1)  # BYE/EOF で1回だけ


class TestBridgeWithRealLink(_PairCase):
    def _wait_ctrl(self, cond, ctrl, n, timeout):
        deadline = time.monotonic() + timeout
        with cond:
            while len(ctrl) < n:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                cond.wait(rem)
            return True

    def test_unauthed_then_auth_ping_then_bad_auth_fail_closed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sa, sb = self._pair()
        pi_link = pi_bridge.Link(_TcpLikeSocket(sa))
        bridge = pi_bridge.Bridge(
            link=pi_link, token="secret-token", raw_dir=tmp.name)
        self.addCleanup(bridge.user_raw.close)
        self.addCleanup(bridge.ai_raw.close)
        self.addCleanup(bridge.elog.close)

        vm_ch = wire.FrameChannel(sb)
        ctrl = []
        cond = threading.Condition()
        vm_closed = threading.Event()
        remote_audio = []

        def on_ctrl(obj):
            with cond:
                ctrl.append(obj)
                cond.notify_all()

        vm_thread = threading.Thread(
            target=vm_ch.recv_loop,
            args=(remote_audio.append, on_ctrl, vm_closed.set), daemon=True)
        vm_thread.start()
        pi_thread = threading.Thread(
            target=pi_link.recv_loop,
            args=(bridge.on_audio, bridge.on_ctrl,
                  bridge.on_link_closed), daemon=True)
        pi_thread.start()

        try:
            # 1. 未auth ping は無反応
            vm_ch.send_ctrl({"cmd": "ping", "vm_send_wall": 100.0})
            self.assertFalse(self._wait_ctrl(cond, ctrl, 1, 0.2))
            self.assertEqual(ctrl, [])

            # 2. 正auth → auth_result ok=True、authed
            vm_ch.send_ctrl({"cmd": "auth", "token": "secret-token"})
            self.assertTrue(self._wait_ctrl(cond, ctrl, 1, 1.0))
            self.assertEqual(ctrl[0], {"event": "auth_result", "ok": True})
            self.assertTrue(bridge.authed)

            # 3. ping → pong (vm_send_wall と壁時計2値を返す)
            vm_ch.send_ctrl({"cmd": "ping", "vm_send_wall": 123.5})
            self.assertTrue(self._wait_ctrl(cond, ctrl, 2, 1.0))
            pong = ctrl[1]
            self.assertEqual(pong.get("event"), "pong")
            self.assertEqual(pong.get("vm_send_wall"), 123.5)
            self.assertIsInstance(pong.get("pi_recv_wall"), float)
            self.assertIsInstance(pong.get("pi_send_wall"), float)
            self.assertGreaterEqual(pong["pi_send_wall"],
                                    pong["pi_recv_wall"])

            # 4. 不正auth → ok=False で fail-closed、以後の ping は無反応
            vm_ch.send_ctrl({"cmd": "auth", "token": "wrong-token"})
            self.assertTrue(self._wait_ctrl(cond, ctrl, 3, 1.0))
            self.assertEqual(ctrl[2], {"event": "auth_result", "ok": False})
            self.assertFalse(bridge.authed)
            vm_ch.send_ctrl({"cmd": "ping", "vm_send_wall": 200.0})
            self.assertFalse(self._wait_ctrl(cond, ctrl, 4, 0.2))
            self.assertEqual(len(ctrl), 3)
        finally:
            _shutdown_close(sb, sa)
            pi_thread.join(timeout=1.0)
            vm_thread.join(timeout=1.0)
            self.assertFalse(pi_thread.is_alive())
            self.assertFalse(vm_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
