#!/usr/bin/env python3
"""R6-lite durability battery for the voice queue.

Submits 10 jobs, races a scripted worker against the real hook worker,
kills the queue service process mid-flight (systemd restarts it), and
verifies the R1/R6 invariants: every job completes exactly once, no
result is lost, a duplicate submission stays one job, every result is
retrievable while unread and ACKable exactly once.
"""
import http.client
import json
import os
import subprocess
import sys
import time

BASE = ("127.0.0.1", int(os.environ.get("VOICE_QUEUE_PORT", "8765")))
TOKEN_PATH = os.environ.get("VOICE_TOKEN_FILE",
                            "/home/user/workspace/voice-system/.auth_token")
TOKEN = open(TOKEN_PATH).read().strip()
N = 10


def call(method, path, body=None, timeout=15):
    conn = http.client.HTTPConnection(*BASE, timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": "Bearer " + TOKEN}
    if data:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode() or "{}")


def wait_health(deadline=30):
    end = time.time() + deadline
    while time.time() < end:
        try:
            st, body = call("GET", "/health", timeout=3)
            if st == 200 and body.get("ok"):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def main():
    checks = []

    def check(name, cond, detail=""):
        checks.append((name, bool(cond), detail))
        print(f"{'PASS' if cond else 'FAIL'} {name} {detail}", flush=True)

    st, before = call("GET", "/results/unread")
    baseline_unread = len(before.get("results", []))
    print(f"baseline unread: {baseline_unread}", flush=True)

    st, _ = call("POST", "/session/start", {})
    check("session/start 201", st == 201, f"got {st}")

    prefix = f"r6-{int(time.time()) % 100000}"
    job_ids = {}
    for i in range(1, N + 1):
        st, created = call("POST", "/jobs", {
            "client_job_id": f"{prefix}-{i:02d}",
            "kind": "task",
            "payload": {"instruction": f"『R6-OK-{i}』という文字列をそのまま結果として返して"},
        })
        job_ids[i] = (created.get("job") or {}).get("id")
        if st != 201:
            check(f"submit {prefix}-{i:02d}", False, f"status {st}")
    check("10 jobs submitted", all(job_ids.values()))

    st, dup = call("POST", "/jobs", {
        "client_job_id": f"{prefix}-01", "kind": "task",
        "payload": {"instruction": "duplicate submission"},
    })
    check("duplicate client_job_id stays one job",
          st == 200 and (dup.get("job") or {}).get("id") == job_ids[1],
          f"status {st}")

    completed = set()
    killed = False
    deadline = time.time() + 240
    while len(completed) < N and time.time() < deadline:
        st, queued = call("GET", "/jobs/queued")
        for job in queued.get("jobs", []):
            jid = job.get("id")
            st2, _ = call("POST", f"/jobs/{jid}/claim", {"worker": "r6-battery"})
            if st2 != 200:
                continue  # lost the race to the real worker; fine
            num = int(job["client_job_id"].rsplit("-", 1)[1])
            st3, _ = call("POST", f"/jobs/{jid}/complete",
                          {"result": {"text": f"R6-OK-{num}"}})
            if st3 == 200:
                completed.add(jid)
        if not killed and len(completed) >= 5:
            subprocess.run(["pkill", "-9", "-f", "queue_server.py"], check=False)
            print("service killed mid-flight; waiting for systemd restart", flush=True)
            check("service auto-restarts after kill -9", wait_health())
            killed = True
        # Jobs the real worker took complete on their own; recount via unread.
        st, unread = call("GET", "/results/unread")
        ours = [e for e in unread.get("results", [])
                if (e.get("id") or e.get("job_id")) in set(job_ids.values())]
        if len(ours) >= N:
            break
        time.sleep(0.3)

    st, unread = call("GET", "/results/unread")
    ours = {}
    for e in unread.get("results", []):
        rid = e.get("id") or e.get("job_id")
        if rid in set(job_ids.values()):
            ours[rid] = e
    check("all 10 results retrievable while unread", len(ours) == N,
          f"got {len(ours)}")
    texts_ok = True
    for i, jid in job_ids.items():
        e = ours.get(jid)
        res = (e or {}).get("result") or {}
        text = res.get("text") if isinstance(res, dict) else str(res)
        if text != f"R6-OK-{i}":
            texts_ok = False
            print(f"  job {i}: unexpected result text: {text!r}", flush=True)
    check("every result text matches its job", texts_ok)

    # ACK addresses the RESULT id, not the job id: the unread view
    # carries both, and the endpoint keys on result_id.
    result_ids = {jid: (e.get("result_id") or e.get("id")) for jid, e in ours.items()}
    ack_ok = True
    for rid in result_ids.values():
        st, _ = call("POST", f"/results/{rid}/ack", {})
        if st != 200:
            ack_ok = False
    check("each result ACKs exactly once (200)", ack_ok)
    st, _ = call("POST", f"/results/{result_ids[job_ids[1]]}/ack", {})
    check("second ACK rejected (404)", st == 404, f"got {st}")

    st, status = call("GET", "/status")
    print(f"final status: {json.dumps(status, ensure_ascii=False)}", flush=True)
    st, _ = call("POST", "/session/stop", {"reason": "r6_done"})
    check("session/stop 200", st == 200, f"got {st}")

    failed = [c for c in checks if not c[1]]
    print(f"R6 BATTERY {'ALL PASS' if not failed else 'FAILURES: ' + str(len(failed))}",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
