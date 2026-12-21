#!/usr/bin/env python3
"""回線観測 (net_diag + Orchestrator計測追加) のモックテスト。実通信なし。"""
import os
import subprocess
import unittest
from unittest import mock

import helpers  # noqa: F401

import net_diag
import test_call

SS_SAMPLE = (
    "State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
    "ESTAB 0 0 100.64.0.1:19001 100.64.0.2:54321\n"
    "\t cubic wscale:7,7 rto:204 rtt:0.5/0.25 ato:40 mss:1448 cwnd:10"
    " bytes_sent:1234 bytes_acked:1200 bytes_received:5678"
    " segs_out:10 segs_in:20 unacked:2 retrans:1/3 minrtt:0.4\n"
    "ESTAB 0 0 100.64.0.1:19001 100.64.0.2:54322\n"
    "\t cubic rtt:9.9/1.1 cwnd:99 retrans:7/9\n"
)


class TestParseSsTi(unittest.TestCase):
    def test_sample(self):
        d = net_diag.parse_ss_ti(SS_SAMPLE)
        self.assertEqual(d["rtt_ms"], 0.5)
        self.assertEqual(d["rttvar_ms"], 0.25)
        self.assertEqual(d["cwnd"], 10)
        self.assertEqual(d["retrans"], 1)  # 1つめのソケットのA
        self.assertEqual(d["bytes_acked"], 1200)
        self.assertEqual(d["bytes_received"], 5678)
        self.assertEqual(d["unacked"], 2)
        self.assertIsNone(d["sendq"])

    def test_no_match_and_empty(self):
        self.assertIsNone(net_diag.parse_ss_ti(""))
        self.assertIsNone(net_diag.parse_ss_ti("   \n"))
        self.assertIsNone(net_diag.parse_ss_ti(
            "State Recv-Q Send-Q Local Peer\nESTAB 0 0 a b\n"))


class TestRunSsTi(unittest.TestCase):
    def _res(self, out):
        return mock.Mock(stdout=out)

    def test_ok(self):
        with mock.patch.object(net_diag.subprocess, "run",
                               return_value=self._res(SS_SAMPLE)) as r:
            d = net_diag.run_ss_ti("100.64.0.1")
        self.assertEqual(d["cwnd"], 10)
        self.assertEqual(r.call_args[0][0],
                         ["ss", "-tin", "dst", "100.64.0.1"])

    def test_not_found(self):
        with mock.patch.object(net_diag.subprocess, "run",
                               side_effect=FileNotFoundError):
            self.assertIsNone(net_diag.run_ss_ti("100.64.0.1"))

    def test_timeout(self):
        with mock.patch.object(
                net_diag.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(["ss"], 3)):
            self.assertIsNone(net_diag.run_ss_ti("100.64.0.1"))

    def test_empty_output(self):
        with mock.patch.object(net_diag.subprocess, "run",
                               return_value=self._res("")):
            self.assertIsNone(net_diag.run_ss_ti("100.64.0.1"))


class TestByteRateTracker(unittest.TestCase):
    def test_delta_and_summary(self):
        b = net_diag.ByteRateTracker()
        b.note(0.0, 0, 0)
        b.note(1.0, 1000, 500)
        b.note(1.1, 5000, 6000)   # <0.25s 無視
        b.note(2.0, 3000, 1000)   # sent 2000/s, recv 500/s
        b.note(3.0, 2500, 400)    # 負差分は0扱い
        s = b.summary()
        self.assertEqual(s["sent_bps"]["n"], 3)
        self.assertEqual(s["sent_bps"]["max"], 2000.0)
        self.assertEqual(s["sent_bps"]["last"], 0.0)
        self.assertAlmostEqual(s["sent_bps"]["avg"], 1000.0, places=1)
        self.assertEqual(s["recv_bps"]["n"], 3)

    def test_empty_summary(self):
        s = net_diag.ByteRateTracker().summary()
        self.assertEqual(s["sent_bps"]["n"], 0)
        self.assertIsNone(s["recv_bps"]["avg"])


class TestPingTracker(unittest.TestCase):
    def test_rtt_loss(self):
        p = net_diag.PingTracker()
        p.note_ping(100.0)
        p.note_ping(105.0)
        p.note_pong(100.0, 100.1)
        p.note_pong(100.0, 100.2)  # 重複無視
        p.note_pong(999.0, 999.1)  # 未知送信無視
        s = p.summary()
        self.assertEqual(s["sent"], 2)
        self.assertEqual(s["received"], 1)
        self.assertEqual(s["lost"], 1)
        self.assertEqual(s["loss_pct"], 50.0)
        self.assertEqual(s["rtt_ms"]["n"], 1)
        self.assertAlmostEqual(s["rtt_ms"]["avg"], 100.0, places=1)

    def test_zero_sent(self):
        self.assertIsNone(net_diag.PingTracker().summary())

    def test_discard_ping_not_recorded(self):
        # 送信失敗分の pending 除去と送信数復元 (未記録のまま)
        p = net_diag.PingTracker()
        p.note_ping(1.0)
        p.note_ping(2.0)
        p.discard_ping(1.0)
        self.assertEqual(p.sent, 1)
        self.assertNotIn(1.0, p._pending)
        p.discard_ping(999.0)  # 未知キーは無視
        self.assertEqual(p.sent, 1)
        p.note_pong(2.0, 2.1)
        s = p.summary()
        self.assertEqual(s["sent"], 1)
        self.assertEqual(s["received"], 1)
        self.assertEqual(s["lost"], 0)

    def test_pending_prune(self):
        p = net_diag.PingTracker(pending_max_age_s=60.0)
        p.note_ping(0.0)
        p.note_ping(100.0)   # 0.0 は古すぎるので prune
        self.assertNotIn(0.0, p._pending)
        self.assertIn(100.0, p._pending)
        p.note_pong(0.0, 100.1)   # prune済みは無視
        p.note_pong(100.0, 100.2)
        s = p.summary()
        self.assertEqual(s["sent"], 2)
        self.assertEqual(s["received"], 1)

    def test_thread_safe_ping_pong(self):
        import threading
        p = net_diag.PingTracker()
        n = 50
        threads = []
        for i in range(n):
            t = threading.Thread(target=p.note_ping, args=(float(i),))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        threads = []
        for i in range(n):
            t = threading.Thread(target=p.note_pong,
                                 args=(float(i), float(i) + 0.01))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        s = p.summary()
        self.assertEqual(s["sent"], n)
        self.assertEqual(s["received"], n)
        self.assertEqual(s["lost"], 0)


class TestOrchestratorNetDiag(unittest.TestCase):
    def test_send_ping_and_pong(self):
        orch = test_call.Orchestrator(dial=False,
                                      save_prefix="test-netdiag")
        sent = []
        orch.send_ctrl = lambda obj: sent.append(obj)
        try:
            orch.send_ping()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["cmd"], "ping")
            self.assertEqual(orch.ping_stats.sent, 1)
            w = sent[0]["vm_send_wall"]
            orch.on_ctrl({"event": "pong", "vm_send_wall": w,
                          "pi_recv_wall": w + 0.01,
                          "pi_send_wall": w + 0.02})
            self.assertIsNotNone(orch.clock_sync)
            self.assertIn("offset_pi_minus_vm_s", orch.clock_sync)
            self.assertEqual(orch.ping_stats.received, 1)
            self.assertEqual(orch.ping_stats.summary()["rtt_ms"]["n"], 1)
            # vm_send_wall欠落pongでも落ちない
            orch.on_ctrl({"event": "pong",
                          "pi_recv_wall": w + 0.01,
                          "pi_send_wall": w + 0.02,
                          "vm_send_wall": w + 123.0})
            self.assertEqual(orch.ping_stats.received, 1)
        finally:
            orch.elog.close()
            try:
                os.remove(os.path.join(test_call.HERE,
                                       "test-netdiag-events.jsonl"))
            except OSError:
                pass

    def test_send_ping_pong_before_return(self):
        # H2: pong が send_ctrl の戻り前に到着しても received=1・loss 0
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-netdiag-pongrace")
        sent = []
        try:
            def fake_send_ctrl(obj):
                sent.append(obj)
                if obj.get("cmd") == "ping":
                    w = obj["vm_send_wall"]
                    orch.on_ctrl({"event": "pong", "vm_send_wall": w,
                                  "pi_recv_wall": w + 0.01,
                                  "pi_send_wall": w + 0.02})
            orch.send_ctrl = fake_send_ctrl
            orch.send_ping()
            self.assertEqual(len(sent), 1)
            s = orch.ping_stats.summary()
            self.assertEqual(s["sent"], 1)
            self.assertEqual(s["received"], 1)
            self.assertEqual(s["lost"], 0)
        finally:
            orch.elog.close()
            try:
                os.remove(os.path.join(
                    test_call.HERE, "test-netdiag-pongrace-events.jsonl"))
            except OSError:
                pass

    def test_send_ping_exception_leaves_sent_unchanged(self):
        # H2: 送信例外時は pending を除去し sent を増やさない
        orch = test_call.Orchestrator(
            dial=False, save_prefix="test-netdiag-sendfail")
        sent = []
        try:
            orch.send_ctrl = lambda obj: sent.append(obj)
            orch.send_ping()
            ok_wall = sent[0]["vm_send_wall"]
            self.assertEqual(orch.ping_stats.sent, 1)
            failed = []

            def fail_send(obj):
                failed.append(obj.get("vm_send_wall"))
                raise OSError("send ng")
            orch.send_ctrl = fail_send
            orch.send_ping()
            self.assertEqual(len(failed), 1)
            self.assertEqual(orch.ping_stats.sent, 1)  # 失敗分は未記録
            self.assertNotIn(failed[0], orch.ping_stats._pending)
            self.assertIn(ok_wall, orch.ping_stats._pending)
            self.assertEqual(len(orch.ping_stats._pending), 1)
        finally:
            orch.elog.close()
            try:
                os.remove(os.path.join(
                    test_call.HERE, "test-netdiag-sendfail-events.jsonl"))
            except OSError:
                pass

    def test_ping_without_ping_stats_attr(self):
        orch = object.__new__(test_call.Orchestrator)
        sent = []
        orch.send_ctrl = lambda obj: sent.append(obj)
        orch.send_ping()  # ping_stats属性なしでも例外なし
        self.assertEqual(sent[0]["cmd"], "ping")

    def test_tcp_stats_sample_and_cap(self):
        orch = test_call.Orchestrator(dial=False,
                                      save_prefix="test-netdiag-tcp")
        try:
            d = {"rtt_ms": 1.0, "cwnd": 10}
            with mock.patch.object(test_call, "run_ss_ti",
                                   return_value=d):
                orch._tcp_stats_inflight = True
                orch._sample_tcp_stats()
            self.assertEqual(orch.tcp_stats, d)
            self.assertEqual(orch.tcp_stats_samples, [d])
            self.assertFalse(orch._tcp_stats_inflight)
            orch.tcp_stats_samples = [dict(d)] * 60
            with mock.patch.object(test_call, "run_ss_ti",
                                   return_value=d):
                orch._sample_tcp_stats()
            self.assertEqual(len(orch.tcp_stats_samples), 60)
        finally:
            orch.elog.close()
            try:
                os.remove(os.path.join(test_call.HERE,
                                       "test-netdiag-tcp-events.jsonl"))
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
