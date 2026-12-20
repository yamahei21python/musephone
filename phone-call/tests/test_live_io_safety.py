"""Live送受信スレッド安全化 (A5/A6) のテスト。実ネットワークなし・高速。

- build_setup_message の contextWindowCompression
- _try_take_frame の peek->commit (タイムアウト中断後も再開可能)
- recv_json の分割受信/タイムアウト再開/複数フレーム同時到着
- ping->pong のRLock再入、closeフレーム、送受信ロック直列化
"""
import base64
import json
import os
import socket
import struct
import threading
import time
import unittest
from unittest import mock

import helpers  # noqa: F401

from gemini_live import (CONNECT_RESPONSE_MAX, RealLiveClient,
                         build_setup_message, parse_server_message)
from ws_framing import (WS_MAX_FRAME_BYTES, encode_frame, try_take_frame)

JOB = {"purpose": "在庫確認", "questions": ["120錠の在庫と値段"]}


def make_frame(opcode, payload=b"", fin=True, masked=False):
    """クライアント視点で送受信する1フレームを組み立てる。"""
    b0 = (0x80 if fin else 0) | opcode
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, (0x80 if masked else 0) | n])
    elif n < 65536:
        hdr = bytes([b0, (0x80 if masked else 0) | 126]) + struct.pack(">H", n)
    else:
        hdr = bytes([b0, (0x80 if masked else 0) | 127]) + struct.pack(">Q", n)
    if masked:
        mask = b"\x11\x22\x33\x44"
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return hdr + mask + body
    return hdr + payload


def parse_client_frame(raw):
    """クライアントが送ったマスク済み1フレーム -> (opcode, data)。"""
    b0, b1 = raw[0], raw[1]
    opcode = b0 & 0x0F
    n = b1 & 0x7F
    pos = 2
    if n == 126:
        n = struct.unpack(">H", raw[pos:pos + 2])[0]
        pos += 2
    elif n == 127:
        n = struct.unpack(">Q", raw[pos:pos + 8])[0]
        pos += 8
    mask = raw[pos:pos + 4]
    pos += 4
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(raw[pos:pos + n]))
    return opcode, data


class FakeSock:
    """recvをキューで返す偽ソケット。空なら socket.timeout。"""

    def __init__(self, chunks=None):
        self.chunks = list(chunks or [])
        self.sent = b""
        self.timeout = None
        self.recv_calls = 0

    def settimeout(self, t):
        self.timeout = t

    def gettimeout(self):
        return self.timeout

    def recv(self, n):
        self.recv_calls += 1
        if not self.chunks:
            raise socket.timeout("timed out")
        c = self.chunks.pop(0)
        if isinstance(c, Exception):
            raise c
        if len(c) > n:
            self.chunks.insert(0, c[n:])
            c = c[:n]
        return c

    def sendall(self, data):
        self.sent += data

    def close(self):
        pass


def make_client(chunks=None):
    c = RealLiveClient(JOB)
    c.sock = FakeSock(chunks)
    return c


class TestSetupContextCompression(unittest.TestCase):
    def test_default_adds_sliding_window(self):
        s = build_setup_message(JOB)["setup"]
        self.assertEqual(s["contextWindowCompression"], {"slidingWindow": {}})
        # 既存の設定は従来どおり残る
        self.assertIn("realtimeInputConfig", s)
        self.assertEqual(s["sessionResumption"], {"handle": None})

    def test_disabled_omits_key(self):
        s = build_setup_message(JOB, context_compression=False)["setup"]
        self.assertNotIn("contextWindowCompression", s)
        self.assertIn("realtimeInputConfig", s)
        self.assertIn("sessionResumption", s)

    def test_other_setup_unchanged(self):
        s = build_setup_message(JOB)["setup"]
        self.assertEqual(s["model"], "models/gemini-3.8-live")
        self.assertEqual(s["generationConfig"]["responseModalities"],
                         ["AUDIO"])


class TestTryTakeFrame(unittest.TestCase):
    def test_partial_returns_none_without_consuming(self):
        c = make_client()
        full = make_frame(0x1, b'{"a":1}')
        c._buf = full[:-2]
        before = c._buf
        self.assertIsNone(c._try_take_frame())
        self.assertEqual(c._buf, before)
        c._buf = full
        fin, opcode, data = c._try_take_frame()
        self.assertTrue(fin)
        self.assertEqual(opcode, 0x1)
        self.assertEqual(data, b'{"a":1}')
        self.assertEqual(c._buf, b"")

    def test_masked_frame_unmasked(self):
        c = make_client()
        c._buf = make_frame(0x1, b"hello", masked=True)
        _, opcode, data = c._try_take_frame()
        self.assertEqual(opcode, 0x1)
        self.assertEqual(data, b"hello")

    def test_extended_length_126_partial(self):
        c = make_client()
        payload = b"x" * 300
        full = make_frame(0x1, payload)
        c._buf = full[:3]
        self.assertIsNone(c._try_take_frame())
        c._buf = full
        _, _, data = c._try_take_frame()
        self.assertEqual(data, payload)


class TestRecvJsonResume(unittest.TestCase):
    def test_split_frame_with_timeouts_then_complete(self):
        body = json.dumps({"serverContent": {"turnComplete": True}}).encode()
        frame = make_frame(0x1, body)
        sock = FakeSock([frame[:5], socket.timeout("t"), frame[5:12],
                         socket.timeout("t"), frame[12:]])
        c = RealLiveClient(JOB)
        c.sock = sock
        msg = c.recv_json(timeout=2)
        self.assertEqual(msg, {"serverContent": {"turnComplete": True}})
        self.assertEqual(sock.chunks, [])

    def test_timeout_keeps_buffer_and_next_call_resumes(self):
        body = json.dumps({"setupComplete": {}}).encode()
        frame = make_frame(0x1, body)
        sock = FakeSock([frame[:4]])
        c = RealLiveClient(JOB)
        c.sock = sock
        with self.assertRaises((socket.timeout, TimeoutError)):
            c.recv_json(timeout=0.05)
        # 途中バイトは保持されている
        self.assertEqual(c._buf, frame[:4])
        sock.chunks = [frame[4:]]
        self.assertEqual(c.recv_json(timeout=1), {"setupComplete": {}})
        self.assertEqual(c._buf, b"")

    def test_two_frames_one_chunk(self):
        f1 = make_frame(0x1, json.dumps({"a": 1}).encode())
        f2 = make_frame(0x1, json.dumps({"b": 2}).encode())
        sock = FakeSock([f1 + f2])
        c = RealLiveClient(JOB)
        c.sock = sock
        self.assertEqual(c.recv_json(timeout=1), {"a": 1})
        self.assertEqual(c.recv_json(timeout=1), {"b": 2})
        self.assertEqual(sock.recv_calls, 1)

    def test_fragmented_message_reassembled(self):
        f1 = make_frame(0x1, b'{"a":', fin=False)
        f2 = make_frame(0x0, b'1}', fin=True)
        sock = FakeSock([f1, f2])
        c = RealLiveClient(JOB)
        c.sock = sock
        self.assertEqual(c.recv_json(timeout=1), {"a": 1})

    def test_ping_replies_pong_same_thread(self):
        ping = make_frame(0x9, b"hi")
        text = make_frame(0x1, json.dumps({"ok": True}).encode())
        sock = FakeSock([ping, text])
        c = RealLiveClient(JOB)
        c.sock = sock
        # 同一スレッド再入 (ping内のpong送信) でデッドロックしない
        self.assertEqual(c.recv_json(timeout=1), {"ok": True})
        opcode, data = parse_client_frame(sock.sent)
        self.assertEqual(opcode, 0xA)
        self.assertEqual(data, b"hi")

    def test_close_frame_sets_close_info_returns_none(self):
        payload = struct.pack(">H", 1007) + b"bad setup"
        sock = FakeSock([make_frame(0x8, payload)])
        c = RealLiveClient(JOB)
        c.sock = sock
        c.ready = True
        self.assertIsNone(c.recv_json(timeout=1))
        self.assertEqual(c.close_info["code"], 1007)
        self.assertEqual(c.close_info["reason"], "bad setup")
        self.assertFalse(c.ready)

    def test_timeout_raises(self):
        sock = FakeSock([])
        c = RealLiveClient(JOB)
        c.sock = sock
        t0 = time.monotonic()
        with self.assertRaises((socket.timeout, TimeoutError)):
            c.recv_json(timeout=0.05)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.03)
        self.assertLess(elapsed, 0.5)

    def test_socket_timeout_restored_after_recv(self):
        frame = make_frame(0x1, json.dumps({"ok": True}).encode())
        sock = FakeSock([frame])
        sock.timeout = 20
        c = RealLiveClient(JOB)
        c.sock = sock
        self.assertEqual(c.recv_json(timeout=1), {"ok": True})
        self.assertEqual(sock.timeout, 20)

    def test_await_setup_counts_message_once(self):
        frame = make_frame(0x1, json.dumps({"setupComplete": {}}).encode())
        c = RealLiveClient(JOB)
        c.sock = FakeSock([frame])
        msg = c._await_setup(timeout=1)
        self.assertEqual(msg, {"setupComplete": {}})
        # recv_json の note_server_message と二重計上しない
        self.assertEqual(c.messages_received, 1)

    def test_pong_control_frame_not_treated_as_data(self):
        pong = make_frame(0xA, b"hi")
        text = make_frame(0x1, json.dumps({"ok": True}).encode())
        c = RealLiveClient(JOB)
        c.sock = FakeSock([pong, text])
        self.assertEqual(c.recv_json(timeout=1), {"ok": True})
        self.assertEqual(c._frag_payload, b"")

    def test_pong_between_fragments_ignored(self):
        f1 = make_frame(0x1, b'{"a":', fin=False)
        pong = make_frame(0xA, b"")
        f2 = make_frame(0x0, b"1}", fin=True)
        c = RealLiveClient(JOB)
        c.sock = FakeSock([f1, pong, f2])
        self.assertEqual(c.recv_json(timeout=1), {"a": 1})
        self.assertEqual(c._frag_payload, b"")


class TestIoLockSerialization(unittest.TestCase):
    def test_send_waits_while_lock_held(self):
        c = make_client()
        done = []

        def worker():
            c._send_frame(0x1, b"hi")
            done.append(True)

        with c._io_lock:
            t = threading.Thread(target=worker)
            t.start()
            time.sleep(0.08)
            self.assertTrue(t.is_alive())
            self.assertEqual(c.sock.sent, b"")
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(done, [True])
        self.assertTrue(c.sock.sent)

    def test_recv_waits_while_lock_held(self):
        frame = make_frame(0x1, json.dumps({"x": 9}).encode())
        c = make_client([frame])
        result = []

        def worker():
            result.append(c.recv_json(timeout=1))

        with c._io_lock:
            t = threading.Thread(target=worker)
            t.start()
            time.sleep(0.08)
            self.assertTrue(t.is_alive())
            self.assertEqual(result, [])
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [{"x": 9}])

    def test_send_frame_runs_between_recv_slices(self):
        """受信ループのタイムアウトslice中に別スレッドの送信が完了できる。"""
        c = make_client([])  # recvは常にtimeout
        sent = []

        def sender():
            time.sleep(0.02)
            c._send_frame(0x1, b"ping")
            sent.append(time.monotonic())

        t = threading.Thread(target=sender)
        t.start()
        with self.assertRaises((socket.timeout, TimeoutError)):
            c.recv_json(timeout=0.3)
        t.join(2)
        self.assertEqual(len(sent), 1)
        self.assertTrue(c.sock.sent)


class RawSock:
    def __init__(self, chunks=None):
        self.chunks = list(chunks or [])
        self.sent = b""
        self.closed = False
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t

    def gettimeout(self):
        return self.timeout

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        if not self.chunks:
            return b""
        return self.chunks.pop(0)

    def close(self):
        self.closed = True


class TestOpenTlsSafety(unittest.TestCase):
    def _open_with_proxy(self, raw, wrap=None):
        ctx = mock.Mock()
        if wrap is None:
            ctx.wrap_socket.return_value = "tls-sock"
        else:
            ctx.wrap_socket.side_effect = wrap
        with mock.patch.dict(os.environ, {"https_proxy": "http://p:8080"}):
            with mock.patch("gemini_live.socket.create_connection",
                            return_value=raw) as cc, \
                    mock.patch("gemini_live.ssl.create_default_context",
                               return_value=ctx):
                c = RealLiveClient(JOB)
                res = c._open_tls(5)
        return c, res, cc

    def test_proxy_success_closes_raw_socket(self):
        raw = RawSock([b"HTTP/1.1 200 OK\r\n\r\n"])
        c, res, _cc = self._open_with_proxy(raw)
        self.assertEqual(res, "tls-sock")
        self.assertTrue(raw.closed)
        self.assertEqual(c._buf, b"")

    def test_proxy_non_200_closes_raw(self):
        raw = RawSock([b"HTTP/1.1 502 Bad\r\n\r\n"])
        with self.assertRaises(ConnectionError):
            self._open_with_proxy(raw)
        self.assertTrue(raw.closed)

    def test_proxy_unexpected_remainder_closes_raw(self):
        raw = RawSock([b"HTTP/1.1 200 OK\r\n\r\nextra"])
        with self.assertRaises(ConnectionError):
            self._open_with_proxy(raw)
        self.assertTrue(raw.closed)

    def test_proxy_oversize_response_rejected_and_closes_raw(self):
        raw = RawSock([b"HTTP/1.1 200 OK\r\nX: " +
                       b"a" * (CONNECT_RESPONSE_MAX + 1)])
        with self.assertRaises(ConnectionError):
            self._open_with_proxy(raw)
        self.assertTrue(raw.closed)

    def test_wrap_failure_closes_raw(self):
        raw = RawSock([b"HTTP/1.1 200 OK\r\n\r\n"])

        def boom(*a, **kw):
            raise OSError("tls fail")

        with self.assertRaises(OSError):
            self._open_with_proxy(raw, wrap=boom)
        self.assertTrue(raw.closed)


class TestParseServerMessage(unittest.TestCase):
    def test_multiple_inline_data_concatenated(self):
        p1, p2 = b"\x01\x02", b"\x03\x04"
        msg = {"serverContent": {
            "modelTurn": {"parts": [
                {"inlineData": {"data": base64.b64encode(p1).decode()}},
                {"text": "ignored"},
                {"inlineData": {"data": base64.b64encode(p2).decode()}},
            ]},
            "outputTranscription": {"text": "はい"},
            "turnComplete": True}}
        pcm, transcript, done = parse_server_message(msg)
        self.assertEqual(pcm, p1 + p2)
        self.assertEqual(transcript, ("outputTranscription", "はい"))
        self.assertTrue(done)

    def test_single_chunk_and_transcript_contract_unchanged(self):
        p1 = b"\x05\x06"
        msg = {"serverContent": {
            "modelTurn": {"parts": [{"inlineData": {
                "data": base64.b64encode(p1).decode()}}]},
            "inputTranscription": {"text": "もしもし"}}}
        pcm, transcript, done = parse_server_message(msg)
        self.assertEqual(pcm, p1)
        self.assertEqual(transcript, ("inputTranscription", "もしもし"))
        self.assertFalse(done)
        pcm_none, transcript_none, done_none = parse_server_message({})
        self.assertIsNone(pcm_none)
        self.assertIsNone(transcript_none)
        self.assertFalse(done_none)


class TestWsFrameLimit(unittest.TestCase):
    def test_ext64_over_limit_raises_value_error(self):
        hdr = bytes([0x81, 127]) + struct.pack(">Q",
                                               WS_MAX_FRAME_BYTES + 1)
        with self.assertRaises(ValueError):
            try_take_frame(hdr)

    def test_ext64_at_limit_is_waits_for_payload(self):
        hdr = bytes([0x81, 127]) + struct.pack(">Q", WS_MAX_FRAME_BYTES)
        self.assertIsNone(try_take_frame(hdr))

    def test_encode_over_limit_raises_value_error(self):
        with self.assertRaises(ValueError):
            encode_frame(0x1, b"\x00" * (WS_MAX_FRAME_BYTES + 1),
                         b"\x01\x02\x03\x04")


if __name__ == "__main__":
    unittest.main()
