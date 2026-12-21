#!/usr/bin/env python3
"""Integration: phone relay + fake VM queue + vm_poller.cycle().

Covers the sync contract in vm_poller.py docstring:
  new relay job -> queue POST -> relay taken -> state saved
  unread queue result -> relay done -> queue ack -> no re-push after reload
  queue 423 (stopped) -> not taken -> taken after resume
  relay acked purge + queue stop flag mirror
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _path in (ROOT, HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test_python import (  # noqa: E402
    http_json, load_by_path, running_server,
)


class FakeQueue:
    def __init__(self):
        self.stopped = False
        self.jobs = {}
        self.results = {}
        self.acked = []
        self.sticky = False
        self.seq = 0
        self.rejected = 0

    def handler(self):
        state = self

        class QH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 5

            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                p = self.path.split("?")[0]
                if p == "/results/unread":
                    return self._send(
                        200, {"results": list(state.results.values())})
                if p == "/status":
                    return self._send(200, {"stopped": state.stopped})
                return self._send(404, {"error": "not_found"})

            def do_POST(self):
                p = self.path.split("?")[0]
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                if p == "/jobs":
                    if state.stopped:
                        state.rejected += 1
                        return self._send(423, {"error": "stopped"})
                    state.seq += 1
                    qid = f"q{state.seq}"
                    state.jobs[body.get("client_job_id")] = qid
                    return self._send(201, {"job": {"id": qid}})
                if p.startswith("/results/") and p.endswith("/ack"):
                    rid = p.split("/")[2]
                    state.acked.append(rid)
                    if not state.sticky:
                        state.results.pop(rid, None)
                    return self._send(200, {"acked": rid})
                return self._send(404, {"error": "not_found"})

        return QH


class RelayPollerIntegrationTest(unittest.TestCase):
    TOKEN = "t" * 32

    def _load_relay(self, tmp):
        relay = load_by_path("relay_poller_under_test",
                             os.path.join(ROOT, "relay", "relay.py"))
        relay.DB = os.path.join(tmp, "relay.db")
        relay.TOKEN_FILE = os.path.join(tmp, ".token")
        with open(relay.TOKEN_FILE, "w") as fh:
            fh.write(self.TOKEN + "\n")
        relay.init_db()
        relay.log_event = lambda msg: None
        return relay

    def _load_poller(self, tmp, relay_port, queue_port):
        pm = load_by_path("vm_poller_under_test",
                          os.path.join(ROOT, "relay", "vm_poller.py"))
        pm.RELAY = f"http://127.0.0.1:{relay_port}"
        pm.QUEUE = f"http://127.0.0.1:{queue_port}"
        pm.STATE_FILE = os.path.join(tmp, "poller-state.json")
        pm.TOKEN = self.TOKEN
        pm.submitted = []
        pm.TRANSCRIBER.submit = lambda raw: pm.submitted.append(raw) or True
        pm.log = lambda msg: None
        return pm

    def _spy(self, pm):
        calls = []
        real = pm.call

        def call(base, method, path, body=None):
            code, data = real(base, method, path, body)
            calls.append((base, method, path, code, data))
            return code, data

        pm.call = call
        return calls

    def _relay_job_state(self, relay, cjid):
        conn = sqlite3.connect(relay.DB)
        row = conn.execute(
            "SELECT state FROM jobs WHERE client_job_id=?", (cjid,)).fetchone()
        conn.close()
        return row[0] if row else None

    def _add_relay_job(self, rport, cjid):
        code, data = http_json(
            rport, "POST", "/jobs",
            {"client_job_id": cjid, "payload": {"instruction": "在庫確認"}},
            token=self.TOKEN)
        self.assertEqual(code, 201, data)

    def test_new_job_posted_taken_and_state_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load_relay(tmp)
            queue = FakeQueue()
            with running_server(relay.H) as rport, \
                    running_server(queue.handler()) as qport:
                self._add_relay_job(rport, "cjid1")
                pm = self._load_poller(tmp, rport, qport)
                st = pm.load_state()
                pm.cycle(st)
            self.assertEqual(queue.jobs, {"cjid1": "q1"})
            self.assertEqual(self._relay_job_state(relay, "cjid1"), "taken")
            self.assertEqual(st["relayed"], {"cjid1": "q1"})
            with open(pm.STATE_FILE) as fh:
                saved = json.load(fh)
            self.assertEqual(saved["relayed"], {"cjid1": "q1"})

    def test_unread_result_done_ack_and_no_repush_after_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load_relay(tmp)
            queue = FakeQueue()
            queue.results["rid1"] = {
                "client_job_id": "cjid1", "result": {"ok": 1},
                "result_id": "rid1"}
            queue.sticky = True  # keep offering the result after ack
            with running_server(relay.H) as rport, \
                    running_server(queue.handler()) as qport:
                self._add_relay_job(rport, "cjid1")
                conn = sqlite3.connect(relay.DB)
                conn.execute(
                    "UPDATE jobs SET state='taken' WHERE client_job_id='cjid1'")
                conn.commit()
                conn.close()
                pm = self._load_poller(tmp, rport, qport)
                st = {"relayed": {"cjid1": "q1"}, "pushed_results": []}
                calls = self._spy(pm)
                pm.cycle(st)
                self.assertEqual(st["pushed_results"], ["cjid1"])
                self.assertEqual(queue.acked, ["rid1"])
                pushes = [c for c in calls
                          if c[0] == pm.RELAY and c[2] == "/sync/result"]
                self.assertEqual(len(pushes), 1)
                self.assertEqual(pushes[0][3], 200)
                self.assertEqual(self._relay_job_state(relay, "cjid1"), "done")

                st2 = pm.load_state()
                self.assertEqual(st2["pushed_results"], ["cjid1"])
                calls2 = self._spy(pm)
                pm.cycle(st2)
                pushes2 = [c for c in calls2
                           if c[0] == pm.RELAY and c[2] == "/sync/result"]
                self.assertEqual(pushes2, [])
                self.assertEqual(queue.acked, ["rid1"])

    def test_queue_423_leaves_new_job_then_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load_relay(tmp)
            queue = FakeQueue()
            queue.stopped = True
            with running_server(relay.H) as rport, \
                    running_server(queue.handler()) as qport:
                self._add_relay_job(rport, "cjid1")
                pm = self._load_poller(tmp, rport, qport)
                st = pm.load_state()
                pm.cycle(st)
                self.assertEqual(queue.rejected, 1)
                self.assertEqual(queue.jobs, {})
                self.assertEqual(st["relayed"], {})
                self.assertEqual(self._relay_job_state(relay, "cjid1"), "new")

                queue.stopped = False
                st = pm.load_state()
                pm.cycle(st)
                self.assertEqual(queue.jobs, {"cjid1": "q1"})
                self.assertEqual(st["relayed"], {"cjid1": "q1"})
                self.assertEqual(self._relay_job_state(relay, "cjid1"), "taken")

    def test_acked_purge_and_stopped_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load_relay(tmp)
            queue = FakeQueue()
            with running_server(relay.H) as rport, \
                    running_server(queue.handler()) as qport:
                self._add_relay_job(rport, "cjidAck")
                conn = sqlite3.connect(relay.DB)
                conn.execute(
                    "UPDATE jobs SET state='acked' WHERE client_job_id='cjidAck'")
                conn.commit()
                conn.close()
                pm = self._load_poller(tmp, rport, qport)
                st = {"relayed": {"cjidAck": "q9"},
                      "pushed_results": ["cjidAck"]}
                pm.cycle(st)
                conn = sqlite3.connect(relay.DB)
                left = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                conn.close()
                self.assertEqual(left, 0)
                self.assertEqual(st["relayed"], {})
                self.assertEqual(st["pushed_results"], [])

                queue.stopped = True
                pm.cycle(st)
                code, status = http_json(
                    rport, "GET", "/status", token=self.TOKEN)
                self.assertEqual(code, 200)
                self.assertTrue(status["stopped"])
                self.assertIs(st["queue_stopped"], True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
