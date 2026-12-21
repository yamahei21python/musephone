#!/usr/bin/env python3
"""VM-side sync poller between the phone relay and the main job queue.

The phone cannot be reached inbound over Tailscale, and the relay lives on
the phone — so this poller (running on the VM) pulls work out of the relay
and pushes results back, over the local forwarder (127.0.0.1:18765):

  relay job (state=new)
    -> POST queue /jobs            (same client_job_id; queue dedups)
    -> POST relay /sync/taken
  queue result (state=done, unread, client_job_id known from the relay)
    -> POST relay /sync/result     (relay marks it done/unread for the phone)
    -> POST queue /results/<result_id>/ack   (VM copy no longer needed)
  relay ack (phone read the result)
    -> POST relay /sync/purge_acked (housekeeping, once per cycle)

If the queue is stopped (423), relay jobs are left untouched and retried on
the next cycle. Mapping state (which client_job_ids came from the relay and
which results were already pushed) lives in poller-state.json next to this
file so restarts do not duplicate work.

Usage: vm_poller.py [--once] [--interval 5]
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
import wave

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
STATE_FILE = os.path.join(BASE, "poller-state.json")
RELAY = os.environ.get("RELAY_URL", "http://127.0.0.1:18765")
QUEUE = os.environ.get("QUEUE_URL", "http://127.0.0.1:8765")

def device_token():
    try:
        with open(os.path.join(ROOT, ".auth_token")) as f:
            return f.read().strip()
    except OSError:
        return ""

TOKEN = device_token()

def _loads(raw):
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


def call(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, _loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _loads(e.read())
    except OSError as e:
        return None, {"error": str(e)}

def call_raw(base, method, path):
    """Binary GET for the hearing-check audio; returns bytes or None."""
    req = urllib.request.Request(base + path, method=method)
    tok = device_token()
    if tok:
        req.add_header("Authorization", "Bearer " + tok)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception:
        return None


# Absolute paths: the poller runs as a system service (root), where
# expanduser("~") would resolve to /root, not the workspace home.
STT_PY = os.environ.get("VOICE_STT_PY",
                        "/home/user/workspace/tools/stt-test/venv/bin/python")
VOICE_WORKER = os.environ.get("VOICE_WORKER",
                              "/home/user/workspace/voice-system/voice_worker.py")


def transcribe_pcm(raw):
    """Raw s16le 16 kHz PCM -> Japanese text via voice_worker.

    Base model on the last ~5 s only: the small model reads this
    device's audio more accurately but took ~40 s per window on this
    VM, which would stall the sync loop; base keeps the hearing-check
    display within ~10 s of what was said. HOME/HF_HUB_OFFLINE point
    the (root) service at the cached models without network access.

    Never call this on the sync loop: it takes seconds. Transcriber
    below owns that.
    """
    raw = raw[-160000:]
    fd, path = tempfile.mkstemp(prefix="poller_stt_", suffix=".wav")
    os.close(fd)
    try:
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(raw)
        env = dict(os.environ, VOICE_STT_MODEL="base",
                   HOME="/home/user", HF_HUB_OFFLINE="1")
        proc = subprocess.run([STT_PY, VOICE_WORKER, "stt", path],
                              capture_output=True, text=True, timeout=120, env=env)
        if proc.returncode != 0:
            log(f"stt failed: {proc.stderr.strip()[:200]}")
            return ""
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1]).get("text", "")
        except Exception:
            return ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


class Transcriber:
    """Runs the hearing-check STT off the sync loop.

    Previously the transcription ran inline in cycle(), so every upload
    froze job syncing for up to two minutes. One background worker is
    enough: a newer upload replaces any pending one (only the most
    recent audio matters for a "what did it hear" display).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._busy = False
        self._pending = None

    def submit(self, raw):
        with self._lock:
            if self._busy:
                self._pending = raw
                return False
            self._busy = True
        threading.Thread(target=self._drain, args=(raw,), daemon=True).start()
        return True

    def _drain(self, raw):
        while True:
            try:
                text = transcribe_pcm(raw)
                if text:
                    code, _ = call(RELAY, "POST", "/sync/transcript", {"text": text})
                    log(f"hearing-check transcript ({code}): {text[:60]}")
            except Exception as e:  # a bad transcription must not kill the worker
                log(f"hearing-check stt error: {e}")
            with self._lock:
                raw = self._pending
                self._pending = None
                if raw is None:
                    self._busy = False
                    return


TRANSCRIBER = Transcriber()


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"relayed": {}, "pushed_results": []}

def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)

def log(msg):
    print(f"{time.strftime('%H:%M:%S')} poller: {msg}", flush=True)

def cycle(st):
    changed = False
    # 1) relay -> queue: new jobs
    code, data = call(RELAY, "GET", "/sync/new_jobs")
    if code == 200 and data.get("jobs"):
        taken = []
        for job in data["jobs"]:
            cjid = job["client_job_id"]
            qcode, qdata = call(QUEUE, "POST", "/jobs", {
                "client_job_id": cjid,
                "kind": job.get("kind", "task"),
                "payload": json.loads(job.get("payload") or "{}"),
            })
            if qcode in (200, 201):
                qid = (qdata.get("job") or {}).get("id") or qdata.get("id")
                st["relayed"][cjid] = qid
                taken.append(cjid)
                changed = True
                log(f"job {cjid} -> queue #{qid}")
            elif qcode == 423:
                log("queue stopped; leaving relay jobs for next cycle")
                break
            else:
                log(f"queue rejected job {cjid}: {qcode} {qdata}")
        if taken:
            call(RELAY, "POST", "/sync/taken", {"client_job_ids": taken})
    # 2) queue -> relay: finished results for relayed jobs
    code, data = call(QUEUE, "GET", "/results/unread")
    if code == 200:
        for res in data.get("results", []):
            cjid = res.get("client_job_id")
            if cjid not in st["relayed"] or cjid in st["pushed_results"]:
                continue
            rcode, _ = call(RELAY, "POST", "/sync/result",
                            {"client_job_id": cjid, "result": res.get("result") or {}})
            if rcode == 200:
                acode, _ = call(QUEUE, "POST", f"/results/{res['result_id']}/ack")
                if acode in (200, 404):
                    # 404 = the VM copy was acked elsewhere; either way it
                    # is settled, so record the push as complete. Record
                    # only on success: otherwise the next cycle retries
                    # (the relay's /sync/result is idempotent).
                    st["pushed_results"].append(cjid)
                    changed = True
                    log(f"result for {cjid} pushed to relay")
                else:
                    log(f"queue ack failed for {cjid}: {acode}; push will retry next cycle")
            else:
                log(f"relay refused result {cjid}: {rcode}")
    # 3b) hearing check: when the client uploads new mic audio to
    # /debug/pcm (its live frames, tee'd during a call), transcribe it
    # and publish the text back so the phone can SHOW what was heard.
    # Transcription runs in the background (Transcriber): doing it here
    # froze job syncing for as long as the model took.
    raw = call_raw(RELAY, "GET", "/debug/pcm")
    if raw and len(raw) >= 16000:  # at least ~0.5 s of audio
        h = hashlib.sha256(raw).hexdigest()
        if h != st.get("pcm_hash"):
            st["pcm_hash"] = h
            changed = True
            TRANSCRIBER.submit(raw)
    # 3c) mirror the queue's stop flag so the phone can show 停止中: the
    # relay has no other way to learn it (it keeps its own job store).
    code, qstatus = call(QUEUE, "GET", "/status")
    if code == 200:
        stopped = bool(qstatus.get("stopped"))
        if stopped != st.get("queue_stopped"):
            st["queue_stopped"] = stopped
            changed = True
            scode, _ = call(RELAY, "POST", "/sync/state", {"stopped": stopped})
            log(f"queue stopped={stopped} -> relay {scode}")
    # 3) housekeeping: purge acked jobs on the relay
    code, data = call(RELAY, "GET", "/sync/acked")
    if code == 200 and data.get("acked"):
        call(RELAY, "POST", "/sync/purge_acked")
        for cjid in data["acked"]:
            st["relayed"].pop(cjid, None)
            if cjid in st["pushed_results"]:
                st["pushed_results"].remove(cjid)
        changed = True
    if changed:
        save_state(st)

def main():
    once = "--once" in sys.argv
    interval = 5.0
    if "--interval" in sys.argv:
        interval = float(sys.argv[sys.argv.index("--interval") + 1])
    st = load_state()
    log(f"started (relay={RELAY}, queue={QUEUE}, once={once})")
    while True:
        try:
            cycle(st)
        except Exception as e:  # a bad cycle must not kill the poller
            log(f"cycle error: {e}")
        if once:
            return
        time.sleep(interval)

if __name__ == "__main__":
    main()
