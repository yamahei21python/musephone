"""中継停滞計装・古いフレーム破棄・自動判定のテスト。実通信なし。"""
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import relay_diag
import wire


class TestConfig(unittest.TestCase):
    def test_bitrate_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(relay_diag.opus_bitrate(False), 16000)
            self.assertEqual(relay_diag.opus_bitrate(True), 12000)

    def test_bitrate_env_and_clamp(self):
        with mock.patch.dict(os.environ,
                             {"MUSEPHONE_OPUS_BITRATE": "999999",
                              "MUSEPHONE_OPUS_BITRATE_EXTERNAL": "abc"}):
            self.assertEqual(relay_diag.opus_bitrate(False), 32000)
            self.assertEqual(relay_diag.opus_bitrate(True), 12000)


class TestThroughputAndLevels(unittest.TestCase):
    def test_throughput_series(self):
        t = relay_diag.ThroughputSeries()
        t.add(0.1, "sent_audio", 100)
        t.add(0.9, "sent_audio", 100)
        t.add(1.1, "recv_ctrl", 50)
        s = t.summary()
        self.assertEqual(s["total_bytes"]["sent_audio"], 200)
        self.assertEqual(s["peak_bps"]["sent_audio"], 1600)
        self.assertEqual(s["series_1s"][0]["sent_audio_bps"], 1600)

    def test_levels(self):
        lv = relay_diag.LevelStats(silence_rms=60, speech_rms=300)
        for rms in (10, 100, 500, 1000):
            lv.add(rms)
        s = lv.summary()
        self.assertEqual(s["frames"], 4)
        self.assertEqual(s["silence_ratio"], 0.25)
        self.assertEqual(s["speech_ratio"], 0.5)
        self.assertEqual(s["rms"]["max"], 1000)


class TestFrameAge(unittest.TestCase):
    def test_excess_after_stall(self):
        e = relay_diag.FrameAgeEstimator()
        # 通常: 到着 - ts = 500ms 一定
        self.assertEqual(e.note(500, 0), 0)
        self.assertEqual(e.note(600, 100), 0)
        # 停滞後一括流入: 古いフレームは超過が大きい
        self.assertGreater(e.note(10000, 200), 9000)
        # 最新フレームは超過小
        self.assertLess(e.note(10100, 9600), 100)
        self.assertGreater(e.summary()["max_excess_ms"], 9000)


class TestTcpInfo(unittest.TestCase):
    def test_parse(self):
        # linux/tcp.h struct tcp_info の実レイアウト (先頭 __u8 x8)。
        raw = bytearray(256)
        raw[0] = 1
        struct.pack_into("=I", raw, 8, 201000)   # rto_us
        struct.pack_into("=I", raw, 24, 3)       # unacked
        struct.pack_into("=I", raw, 36, 1)       # retrans
        struct.pack_into("=I", raw, 68, 150000)  # rtt_us
        struct.pack_into("=I", raw, 72, 20000)   # rttvar_us
        # snd_ssthresh は無限大相当 2147483647 が入る。rtt と取り違えると
        # rtt_ms=2147483.65 の異常値になる (2026-12-21 回帰)。
        struct.pack_into("=I", raw, 76, 2147483647)
        struct.pack_into("=I", raw, 80, 10)      # snd_cwnd
        struct.pack_into("=I", raw, 100, 5)      # total_retrans
        struct.pack_into("=Q", raw, 120, 123456)  # bytes_acked
        struct.pack_into("=I", raw, 148, 120000)  # min_rtt_us
        struct.pack_into("=I", raw, 152, 90)     # data_segs_in
        struct.pack_into("=I", raw, 156, 100)    # data_segs_out
        struct.pack_into("=Q", raw, 160, 987654)  # delivery_rate_bps
        d = relay_diag.parse_tcp_info(bytes(raw))
        self.assertEqual(d["rtt_ms"], 150.0)
        self.assertEqual(d["rttvar_ms"], 20.0)
        self.assertEqual(d["snd_ssthresh"], 2147483647)
        self.assertEqual(d["snd_cwnd"], 10)
        self.assertEqual(d["unacked"], 3)
        self.assertEqual(d["retrans"], 1)
        self.assertEqual(d["total_retrans"], 5)
        self.assertEqual(d["bytes_acked"], 123456)
        self.assertEqual(d["min_rtt_us"], 120000)
        self.assertEqual(d["data_segs_in"], 90)
        self.assertEqual(d["data_segs_out"], 100)
        self.assertEqual(d["delivery_rate_bps"], 987654)

    def test_tracker_retrans_rate(self):
        tr = relay_diag.TcpStatsTracker()
        tr.note({"rtt_ms": 100, "total_retrans": 0, "data_segs_out": 0})
        tr.note({"rtt_ms": 300, "total_retrans": 5, "data_segs_out": 100})
        self.assertEqual(tr.retrans_rate(), 0.05)
        self.assertEqual(tr.summary()["rtt_ms"]["max"], 300)

    def test_snapshot_socketpair(self):
        a, b = socket.socketpair()
        try:
            snap = relay_diag.tcp_snapshot(a)
            self.assertIsInstance(snap, dict)
            self.assertIn("sendq_bytes", snap)
        finally:
            a.close()
            b.close()
        self.assertIsNone(relay_diag.tcp_snapshot(None))

    def test_snapshot_real_tcp_loopback(self):
        # 実TCPソケットで rtt_ms が異常値 (2147483.65) にならないこと。
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            cli = socket.create_connection(srv.getsockname(), timeout=5)
            conn, _ = srv.accept()
            try:
                cli.sendall(b"x" * 1000)
                conn.recv(1000)
                snap = relay_diag.tcp_snapshot(cli)
                if snap.get("rtt_ms") is None:
                    # macOS の TCP_INFO は Linux と構造が違い RTT を取れない
                    self.skipTest("TCP_INFO rtt unavailable on this platform")
                self.assertIsNotNone(snap.get("rtt_ms"))
                self.assertLess(snap["rtt_ms"], 1000)
                self.assertGreater(snap.get("snd_mss", 0), 0)
                self.assertGreater(snap.get("snd_cwnd", 0), 0)
            finally:
                cli.close()
                conn.close()
        finally:
            srv.close()


class TestPath(unittest.TestCase):
    STATUS = json.dumps({
        "BackendState": "Running",
        "Self": {"Relay": "sfo"},
        "Peer": {
            "key1": {"Relay": "sfo", "Active": True, "Online": True,
                     "TxBytes": 1000, "RxBytes": 2000,
                     "CurAddr": "", "HostName": "secret-host",
                     "TailscaleIPs": ["100.0.0.1"]},
            "key2": {"Relay": "", "Active": False, "Online": True,
                     "TxBytes": 10, "RxBytes": 10, "CurAddr": "1.2.3.4:1"},
        }})

    def test_parse_masks_identity(self):
        s = relay_diag.parse_tailscale_status(self.STATUS)
        self.assertEqual(s["active_path"], "derp")
        self.assertEqual(s["active_relay"], "sfo")
        text = json.dumps(s)
        self.assertNotIn("secret-host", text)
        self.assertNotIn("100.0.0.1", text)
        self.assertNotIn("1.2.3.4", text)

    def test_transitions(self):
        tr = relay_diag.PathTracker()
        derp = relay_diag.parse_tailscale_status(self.STATUS)
        self.assertIsNone(tr.note(0, derp))
        direct = dict(derp, active_path="direct_or_unknown",
                      active_relay=None)
        change = tr.note(10, direct)
        self.assertEqual(change["from"]["path"], "derp")
        self.assertEqual(tr.summary()["derp_ratio"], 0.5)


class TestStallDetector(unittest.TestCase):
    def test_recv_gap_and_cooldown(self):
        d = relay_diag.StallDetector(recv_gap_s=2.0, cooldown_s=10.0)
        self.assertIsNone(d.check(10.0, last_recv_t=9.0))
        stall = d.check(12.0, last_recv_t=9.0)
        self.assertIn("recv_gap", stall["reasons"])
        self.assertIsNone(d.check(13.0, last_recv_t=9.0))  # cooldown
        self.assertIsNotNone(d.check(23.0, last_recv_t=9.0))


class TestAudioQueueDrop(unittest.TestCase):
    def setUp(self):
        self.sa, self.sb = socket.socketpair()
        self.addCleanup(self.sa.close)
        self.addCleanup(self.sb.close)

    def test_queue_drops_oldest_when_blocked(self):
        # 受信側が読まない + 送信バッファ小で sendall をブロックさせる
        self.sa.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
        ch = wire.FrameChannel(self.sa, max_audio_age_ms=500)
        payload = [b"x" * 400] * 5
        for _ in range(30):
            ch.queue_audio_batch(payload)
        time.sleep(0.3)
        stats = ch.stats()
        self.assertGreater(
            stats["queue"]["dropped_oldest"]
            + stats["queue"]["dropped_stale"], 0)
        self.assertLessEqual(stats["queue"]["depth"], 5)
        ch.stop_sender()

    def test_queue_delivers_latest(self):
        ch = wire.FrameChannel(self.sa, max_audio_age_ms=1500)
        rx = wire.FrameChannel(self.sb)
        audio, ctrl = [], []
        t = threading.Thread(target=rx.recv_loop,
                             args=(audio.append, ctrl.append),
                             daemon=True)
        t.start()
        ch.queue_audio_batch([b"a", b"b"])
        ch.queue_audio_batch([b"c"])
        deadline = time.time() + 2
        while len(audio) < 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(audio, [b"a", b"b", b"c"])
        self.assertEqual(ch.stats()["sent_frames"][str(wire.TYPE_AUDIO)], 3)
        ch.stop_sender()
        self.sa.close()
        t.join(timeout=2)

    def test_ctrl_bypasses_audio_queue(self):
        ch = wire.FrameChannel(self.sa, max_audio_age_ms=1500)
        ch.send_ctrl({"event": "ping"})
        self.sb.settimeout(2)
        data = self.sb.recv(65536)
        self.assertIn(b"ping", data)
        ch.stop_sender()


class TestDiagnose(unittest.TestCase):
    def test_relay_culprit(self):
        summary = {
            "mode": "line", "user_frames": 1210,
            "gate": {"released": False},
            "ping": {"rtt_ms": {"max": 188600}},
            "relay": {
                "vm": {"queue": {"dropped_oldest": 0,
                                  "dropped_stale": 0},
                       "recv_age": {"max_excess_ms": 195000},
                       "tcp": {"retrans_rate": 0.001},
                       "stalls": {"stall_count": 3}},
                "pi": {"queue": {"dropped_oldest": 100,
                                  "dropped_stale": 50},
                       "send": {"block_ms": {"max": 60000}},
                       "tcp": {"retrans_rate": 0.05},
                       "path": {"derp_ratio": 1.0, "transitions": []},
                       "route": {"default_dev": "usb0"}},
            },
            "pi_metrics": {"observability": {"series": {}}},
        }
        d = relay_diag.diagnose(summary)
        self.assertEqual(d["mode"], "line")
        self.assertEqual(d["primary_next_fix"]["area"], "経路/TCP")
        gate = [v for v in d["verdicts"]
                if v["area"] == "ゲート/音声レベル"][0]
        # ゲート未解放は中継停滞の結果として suspect に留める
        self.assertEqual(gate["status"], "suspect")

    def test_healthy(self):
        summary = {
            "mode": "phone", "user_frames": 100,
            "conversation_established": True,
            "gate": {"released": True, "released_at_s": 12.0,
                     "reason": "speech_energy"},
            "ping": {"rtt_ms": {"max": 400}},
            "relay": {"vm": {"queue": {}, "tcp": {}},
                      "pi": {"queue": {}, "tcp": {}, "path": {},
                             "route": {"default_dev": "usb0"}}},
            "pi_metrics": {"observability": {"series": {}},
                           "rec_frame_interval": {"max_gap_ms": 40}},
            "live_events": {"serverContent": 10},
        }
        d = relay_diag.diagnose(summary)
        self.assertIsNone(d["primary_next_fix"])

    def test_gate_culprit_without_relay_stall(self):
        summary = {
            "mode": "phone", "user_frames": 500,
            "gate": {"released": False},
            "levels": {"user": {"rms": {"p50": 50, "max": 200}}},
            "relay": {"vm": {"queue": {}, "tcp": {}},
                      "pi": {"queue": {}, "tcp": {}, "path": {},
                             "route": {"default_dev": "usb0"}}},
            "pi_metrics": {"observability": {"series": {}}},
        }
        d = relay_diag.diagnose(summary)
        self.assertEqual(d["primary_next_fix"]["area"],
                         "ゲート/音声レベル")


if __name__ == "__main__":
    unittest.main()
