#!/usr/bin/env python3
"""Phase 1.5 自動テスト。実行: python3 -m unittest discover -s tests -v"""
import socket
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import audio_relay
import codec
import jobs
import gemini_live
import call as callmod
from helpers import tone_pcm_seconds as tone_pcm, rms


@unittest.skipUnless(codec.opus_available(), "libopus が見つからない")
class TestOpusCodec(unittest.TestCase):
    def test_roundtrip_and_bitrate(self):
        c = codec.OpusCodec()
        pcm = tone_pcm(1.0)
        frame_bytes = 0
        decoded = b""
        for i in range(50):
            chunk = pcm[i * 640:(i + 1) * 640]
            enc = c.encode(chunk)
            frame_bytes += len(enc)
            decoded += c.decode(enc)
        c.close()
        # 24kbps = 3000 byte/s。ヘッダ込みでも128kbpsに十分収まる
        self.assertLess(frame_bytes, 4000, f"1秒で{frame_bytes}byte")
        self.assertEqual(len(decoded), len(pcm))
        # トーンが残っている (無音化していない)
        self.assertGreater(rms(decoded[6400:]), rms(pcm) * 0.5)

    def test_plc(self):
        c = codec.OpusCodec()
        for i in range(5):
            c.decode(c.encode(tone_pcm(0.02)))
        plc = c.decode(None)
        c.close()
        self.assertEqual(len(plc), 640)


class TestTcpReceiverSafety(unittest.TestCase):
    def _rx(self):
        return audio_relay.TcpReceiver(
            0, codec.PcmMockCodec(), lambda pcm: None, host="127.0.0.1")

    def test_oversized_flen_closes_sockets(self):
        rx = self._rx()
        rx.start()
        s = socket.create_connection(("127.0.0.1", rx.port), timeout=5)
        try:
            s.sendall(audio_relay.LEN.pack(audio_relay.MAX_FRAME_BYTES + 1))
        finally:
            s.close()
        rx.join(timeout=3)
        self.assertFalse(rx.is_alive())
        self.assertEqual(rx.srv.fileno(), -1)

    def test_zero_flen_closes_sockets(self):
        rx = self._rx()
        rx.start()
        s = socket.create_connection(("127.0.0.1", rx.port), timeout=5)
        try:
            s.sendall(audio_relay.LEN.pack(0))
        finally:
            s.close()
        rx.join(timeout=3)
        self.assertFalse(rx.is_alive())
        self.assertEqual(rx.srv.fileno(), -1)

    def test_client_disconnect_closes_srv(self):
        rx = self._rx()
        rx.start()
        s = socket.create_connection(("127.0.0.1", rx.port), timeout=5)
        s.close()
        rx.join(timeout=3)
        self.assertFalse(rx.is_alive())
        self.assertEqual(rx.srv.fileno(), -1)

    def test_bind_failure_closes_srv(self):
        fake = mock.Mock()
        fake.bind.side_effect = OSError("in use")
        with mock.patch.object(audio_relay.socket, "socket",
                               return_value=fake):
            with self.assertRaises(OSError):
                self._rx()
        fake.close.assert_called_once()

    def test_listen_failure_closes_srv(self):
        fake = mock.Mock()
        fake.listen.side_effect = OSError("listen failed")
        with mock.patch.object(audio_relay.socket, "socket",
                               return_value=fake):
            with self.assertRaises(OSError):
                self._rx()
        fake.close.assert_called_once()


class _FakeFn:
    def __init__(self, fn):
        self.fn = fn
        self.restype = None

    def __call__(self, *args):
        return self.fn(*args)


class _FakeOpusLib:
    def __init__(self, enc=101, dec=202):
        self.opus_encoder_create = _FakeFn(lambda *a: enc)
        self.opus_decoder_create = _FakeFn(lambda *a: dec)
        self.opus_encoder_ctl = lambda *a: 0
        self.enc_destroyed = []
        self.dec_destroyed = []

    def opus_encoder_destroy(self, p):
        self.enc_destroyed.append(getattr(p, "value", p))

    def opus_decoder_destroy(self, p):
        self.dec_destroyed.append(getattr(p, "value", p))


class TestOpusCodecLifecycle(unittest.TestCase):
    def test_close_is_idempotent(self):
        lib = _FakeOpusLib()
        with mock.patch.object(codec, "resolve_opus_library",
                               return_value=lib):
            c = codec.OpusCodec()
            c.close()
            c.close()
        self.assertEqual(lib.enc_destroyed, [101])
        self.assertEqual(lib.dec_destroyed, [202])
        self.assertIsNone(c.enc)
        self.assertIsNone(c.dec)

    def test_decoder_failure_destroys_encoder(self):
        lib = _FakeOpusLib(dec=0)
        with mock.patch.object(codec, "resolve_opus_library",
                               return_value=lib):
            with self.assertRaises(RuntimeError):
                codec.OpusCodec()
        self.assertEqual(lib.enc_destroyed, [101])
        self.assertEqual(lib.dec_destroyed, [])


class TestUdpRelay(unittest.TestCase):
    def test_tcp_loopback(self):
        codec_tx, codec_rx = codec.OpusCodec(), codec.OpusCodec()
        received = []
        rx = audio_relay.TcpReceiver(0, codec_rx, received.append, host="127.0.0.1")
        rx.start()
        tx = audio_relay.TcpSender("127.0.0.1", rx.port)
        pcm = tone_pcm(1.0)
        for i in range(50):
            tx.send_audio(codec_tx.encode(pcm[i * 640:(i + 1) * 640]))
            time.sleep(0.002)
        time.sleep(0.3)
        tx.close()
        rx.join(timeout=3)
        codec_tx.close()
        codec_rx.close()
        out = b"".join(received)
        self.assertEqual(len(out), 640 * 50)
        self.assertGreater(rms(out), 1000)
        self.assertEqual(rx.stats["received"], 50)


class TestJobs(unittest.TestCase):
    def test_approval_guard(self):
        q = jobs.JobQueue()
        jid = q.enqueue("06-0000-0000", "在庫確認", ["120錠ありますか"], approved=False)
        with self.assertRaises(jobs.ApprovalRequired):
            q.transition(jid, "dialing")
        self.assertEqual(q.get(jid)["state"], "queued")  # 進んでいない
        q.approve(jid)
        q.transition(jid, "dialing")
        q.transition(jid, "talking")
        done = q.complete(jid, "店員: あります", "在庫あり")
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["summary"], "在庫あり")

    def test_invalid_transition_and_retry_limit(self):
        q = jobs.JobQueue()
        jid = q.enqueue("06-0000-0000", "確認", [], approved=True)
        with self.assertRaises(jobs.InvalidTransition):
            q.transition(jid, "talking")  # queuedから直接は不可
        for _ in range(2):
            q.transition(jid, "dialing")
            q.transition(jid, "queued")   # 不通で再試行
        with self.assertRaises(jobs.InvalidTransition):
            q.transition(jid, "dialing")  # かけ直し上限


class TestCallPy(unittest.TestCase):
    def test_number_validation(self):
        self.assertEqual(callmod.normalize("03-0000-0000"), "0300000000")
        self.assertEqual(callmod.normalize("+81 90-1234-5678"), "09012345678")
        for bad in ("+1-202-555-0100", "123", "abcd", "03000000000000"):
            self.assertIsNone(callmod.JP_NUMBER.match(callmod.normalize(bad)), bad)

    def test_dial_requires_approval(self):
        import argparse
        args = argparse.Namespace(serial=None, number="03-0000-0000",
                                  execute=True, approved=False)
        with self.assertRaises(SystemExit):
            callmod.cmd_dial(args)

    def test_watch_auto_stop(self):
        """モックadb: 常にoffhook。AUTO-STOPで切断コマンドが出ること。"""
        commands = []
        orig_run, orig_sleep = callmod.run, callmod.time.sleep
        callmod.run = lambda cmd, dry: (commands.append(cmd),
                                        "mCallState=2" if "dumpsys" in cmd else "")[1]
        fake_now = [1000.0]
        orig_time = callmod.time.time
        callmod.time.time = lambda: fake_now[0]
        callmod.time.sleep = lambda s: fake_now.__setitem__(0, fake_now[0] + 100)
        try:
            import argparse
            args = argparse.Namespace(serial=None, max_seconds=300, execute=True)
            callmod.cmd_watch(args)
        finally:
            callmod.run = orig_run
            callmod.time.sleep = orig_sleep
            callmod.time.time = orig_time
        self.assertTrue(any("keyevent" in c and "6" in c for c in commands),
                        f"切断コマンドなし: {commands}")


class TestGeminiLive(unittest.TestCase):
    JOB = {"owner": "依頼者", "questions": ["サンプル120錠の在庫と値段"]}

    def test_system_prompt_safety(self):
        p = gemini_live.build_system_prompt(self.JOB)
        for kw in ("AIアシスタントです", "挨拶は最小限",
                   "権限がない", "再発信しない", "5分以内"):
            self.assertIn(kw, p)

    def test_setup_and_audio_message(self):
        setup = gemini_live.build_setup_message(self.JOB)
        self.assertEqual(setup["setup"]["generationConfig"]["responseModalities"],
                         ["AUDIO"])
        msg = gemini_live.build_audio_message(b"\x00" * 640)
        self.assertEqual(msg["realtimeInput"]["audio"]["mimeType"],
                         "audio/pcm;rate=16000")

    def test_parse_and_resample(self):
        import base64
        pcm24 = tone_pcm(0.3, rate=24000)
        msg = {"serverContent": {
            "modelTurn": {"parts": [{"inlineData": {
                "data": base64.b64encode(pcm24).decode()}}]},
            "outputTranscription": {"text": "はい"},
            "turnComplete": True}}
        pcm, transcript, done = gemini_live.parse_server_message(msg)
        self.assertEqual(pcm, pcm24)
        self.assertEqual(transcript, ("outputTranscription", "はい"))
        self.assertTrue(done)
        pcm16 = gemini_live.resample_24k_to_16k(pcm24)
        self.assertAlmostEqual(len(pcm16), len(pcm24) * 2 // 3, delta=4)
        self.assertGreater(rms(pcm16), 1000)

    def test_auto_stop(self):
        now = [0.0]
        mock = gemini_live.MockLiveClient(self.JOB)
        ctl = gemini_live.SessionController(mock, max_seconds=300,
                                            clock=lambda: now[0])
        ctl.start()
        self.assertTrue(ctl.feed_audio(b"\x00" * 640))
        now[0] = 301.0
        self.assertFalse(ctl.feed_audio(b"\x00" * 640))
        self.assertIn("AUTO-STOP", ctl.stopped_reason)


class TestE2EMockCall(unittest.TestCase):
    def test_pseudo_call_roundtrip(self):
        """疑似通話: 音声->Opus->TCP中継->モックGemini->応答音声->Opus->UDP->復号"""
        job = {"owner": "依頼者", "questions": ["在庫確認"]}
        mock = gemini_live.MockLiveClient(job)
        ctl = gemini_live.SessionController(mock)
        ctl.start()

        # 上り: 店舗側音声 (1秒トーン) を中継してVMで受ける
        codec_tx, codec_rx = codec.OpusCodec(), codec.OpusCodec()
        uplink = []
        rx = audio_relay.TcpReceiver(0, codec_rx, uplink.append, host="127.0.0.1")
        rx.start()
        tx = audio_relay.TcpSender("127.0.0.1", rx.port)
        pcm = tone_pcm(1.0)
        for i in range(50):
            tx.send_audio(codec_tx.encode(pcm[i * 640:(i + 1) * 640]))
            time.sleep(0.002)
        time.sleep(0.3)
        tx.close()
        rx.join(timeout=3)
        uplink_pcm = b"".join(uplink)
        self.assertGreater(rms(uplink_pcm), 1000)

        # Gemini (モック) へ投入し応答を得る
        self.assertTrue(ctl.feed_audio(uplink_pcm))
        pcm24, text, done = mock.recv_response()
        self.assertTrue(done)
        pcm16 = gemini_live.resample_24k_to_16k(pcm24)

        # 下り: 応答をOpus中継で店舗側へ戻す
        codec_tx2, codec_rx2 = codec.OpusCodec(), codec.OpusCodec()
        downlink = []
        rx2 = audio_relay.TcpReceiver(0, codec_rx2, downlink.append, host="127.0.0.1")
        rx2.start()
        tx2 = audio_relay.TcpSender("127.0.0.1", rx2.port)
        frames = len(pcm16) // 640
        for i in range(frames):
            tx2.send_audio(codec_tx2.encode(pcm16[i * 640:(i + 1) * 640]))
            time.sleep(0.002)
        time.sleep(0.3)
        tx2.close()
        rx2.join(timeout=3)
        for c in (codec_tx, codec_rx, codec_tx2, codec_rx2):
            c.close()
        down_pcm = b"".join(downlink)
        self.assertGreater(rms(down_pcm), 500)
        self.assertIn("在庫", text)


if __name__ == "__main__":
    unittest.main()
