#!/usr/bin/env python3
"""Voice-conversation backend service (requirements v1.3).

設計: DESIGN.md §4（台帳） / §6（診断）

Stdlib-only HTTP service backed by SQLite. Implements:
- Job queue with states queued -> claimed -> done / failed / cancelled (R2)
- Results persisted independently of delivery; unread results are
  re-fetchable until ACKed (R1)
- claimed jobs whose lease expires are re-queued, or failed after
  MAX_ATTEMPTS (R2)
- Bearer-token auth on every endpoint except /health, /client and the
  read-only /pub/* allowlist (R3). /pub/* serves only the non-sensitive
  relay bootstrap files (setup.sh, relay.py, relay-run.sh, client.html)
  and is deliberately unauthenticated so a fresh phone can fetch them.
  Token and API-key values are never written to logs.
- Session start/stop; stop performs the R4 queue-side sequence (cancel
  queued, flag running, refuse new jobs and token issuance; unread
  results are retained, never discarded).
- Gemini Live ephemeral-token issuance with locked constraints (G6/F12):
  POST /token/live. Requires a Gemini API key in env GEMINI_API_KEY or
  the .gemini_key file; returns 503 until configured.
"""
import json
import os
import selectors
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import diag

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "queue.db")
TOKEN_PATH = os.environ.get("VOICE_TOKEN_FILE", os.path.join(BASE, ".auth_token"))
GEMINI_KEY_PATH = os.path.join(BASE, ".gemini_key")
CONFIG_PATH = os.path.join(BASE, "live_config.json")
CLIENT_PATH = os.path.join(BASE, "client.html")
HOST = os.environ.get("VOICE_QUEUE_HOST", "0.0.0.0")
PORT = int(os.environ.get("VOICE_QUEUE_PORT", "8765"))
LEASE_SECS = int(os.environ.get("VOICE_QUEUE_LEASE_SECS", "180"))
MAX_ATTEMPTS = 3
# all | writes | off. `writes` logs state-changing requests and every
# error; the 5 s poller's GETs would otherwise fill the journal.
LOG_MODE = os.environ.get("VOICE_QUEUE_LOG", "writes")
# Absolute by default: the service runs as root, where "~" is /root.
VENV_PY = os.environ.get(
    "VOICE_STT_PY", "/home/user/workspace/tools/stt-test/venv/bin/python")
WORKER_PATH = os.path.join(BASE, "voice_worker.py")
CLIPS_DIR = os.path.join(BASE, "clips")
FILLERS = {
    "work": "はい、確認しますね",
    "correct": "はい、その通りです",
    "hold": "はい、聞いています",
}


class Worker:
    """A single long-lived voice_worker process (models loaded once).

    Requests are serialised: the box has two cores and one CPU-bound
    transcription at a time is all it can do anyway, and a single pipe
    keeps the protocol trivial. The process is restarted on any failure,
    so a crashed or hung worker costs one request, not the service.
    """

    def __init__(self, python, script):
        self._python = python
        self._script = script
        self._proc = None
        self._lock = threading.Lock()

    def _start(self):
        self._proc = subprocess.Popen(
            [self._python, self._script, "serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1,
        )

    def _stop(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    def _readline(self, timeout):
        sel = selectors.DefaultSelector()
        try:
            sel.register(self._proc.stdout, selectors.EVENT_READ)
            if not sel.select(timeout):
                raise TimeoutError(f"voice_worker timed out after {timeout}s")
        finally:
            sel.close()
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError("voice_worker exited without replying")
        return line

    def call(self, request, timeout=120):
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                self._proc.stdin.write(json.dumps(request) + "\n")
                self._proc.stdin.flush()
                line = self._readline(timeout)
            except Exception:
                self._stop()
                raise
            try:
                data = json.loads(line)
            except ValueError:
                self._stop()
                raise RuntimeError("voice_worker returned non-JSON")
            if "error" in data:
                raise RuntimeError(f"voice_worker failed: {data['error']}")
            return data


WORKER = Worker(VENV_PY, WORKER_PATH)


def run_worker(args, timeout=120):
    """["stt", path] / ["aizuchi", text] -> parsed reply, via the warm worker."""
    if args[0] == "stt":
        return WORKER.call({"cmd": "stt", "path": args[1]}, timeout=timeout)
    if args[0] == "aizuchi":
        return WORKER.call({"cmd": "aizuchi", "text": args[1]}, timeout=timeout)
    raise ValueError(f"unknown worker command {args[0]!r}")


class BadBody(Exception):
    """Request body is unreadable, malformed, or over the size cap."""


MAX_JSON_BODY = 1024 * 1024  # 1 MB; audio has its own larger path

def load_device_token(path=None):
    try:
        with open(TOKEN_PATH if path is None else path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


# Empty until __main__ validates it; importing this module (tests) must not
# raise. An empty token can never authenticate anything: _auth_ok() returns
# False up front rather than comparing against "".
DEVICE_TOKEN = load_device_token()


def gemini_api_key():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(GEMINI_KEY_PATH, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def live_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def apply_stop(conn, now):
    """R4 queue-side stop sequence. Returns (cancelled_queued, flagged_running)."""
    conn.execute("INSERT OR REPLACE INTO control(key, value) VALUES ('stopped','1')")
    cur = conn.execute(
        "UPDATE jobs SET state='cancelled', updated_at=? WHERE state='queued'", (now,))
    cancelled = cur.rowcount
    cur2 = conn.execute(
        "UPDATE jobs SET cancel_requested=1, updated_at=? WHERE state='claimed'", (now,))
    return cancelled, cur2.rowcount


def init_db():
    conn = db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            client_job_id TEXT UNIQUE,
            kind TEXT NOT NULL DEFAULT 'task',
            payload TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            worker TEXT,
            claimed_at REAL,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            result TEXT,
            result_id TEXT,
            result_read INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS control (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            started_at REAL NOT NULL,
            ended_at REAL,
            end_reason TEXT
        );
        INSERT OR IGNORE INTO control(key, value) VALUES ('stopped', '0');
        """
    )
    conn.commit()
    conn.close()


def is_stopped(conn):
    row = conn.execute("SELECT value FROM control WHERE key='stopped'").fetchone()
    return row and row["value"] == "1"


def unread_count(conn):
    return conn.execute(
        "SELECT COUNT(*) c FROM jobs WHERE state='done' AND result_read=0"
    ).fetchone()["c"]


def sweep_expired_leases(conn):
    now = time.time()
    cutoff = now - LEASE_SECS
    rows = conn.execute(
        "SELECT id, attempts FROM jobs WHERE state='claimed' AND claimed_at < ?",
        (cutoff,),
    ).fetchall()
    changed = False
    for row in rows:
        # Conditional on the same lease that was observed: if another
        # writer already completed/re-queued/re-claimed the row between
        # the SELECT and this UPDATE, leave it alone.
        if row["attempts"] >= MAX_ATTEMPTS:
            cur = conn.execute(
                "UPDATE jobs SET state='failed', error='lease expired, attempts exhausted', updated_at=? "
                "WHERE id=? AND state='claimed' AND claimed_at < ?",
                (now, row["id"], cutoff),
            )
        else:
            cur = conn.execute(
                "UPDATE jobs SET state='queued', worker=NULL, claimed_at=NULL, updated_at=? "
                "WHERE id=? AND state='claimed' AND claimed_at < ?",
                (now, row["id"], cutoff),
            )
        if cur.rowcount:
            changed = True
    if changed:
        conn.commit()
    elif rows:
        # 条件付きUPDATEが全滅した (他writerが先に状態を変えた) 場合でも、
        # no-op UPDATE は暗黙の書き込みトランザクションを開いたままにする。
        # commit/rollback で閉じないと、リクエスト終了まで書き込みロックを
        # 握り続け、他のwriterを busy_timeout まで待たせる。
        conn.rollback()


def job_view(row):
    return {
        "id": row["id"],
        "client_job_id": row["client_job_id"],
        "kind": row["kind"],
        "payload": json.loads(row["payload"]),
        "state": row["state"],
        "attempts": row["attempts"],
        "cancel_requested": bool(row["cancel_requested"]),
        "result": json.loads(row["result"]) if row["result"] else None,
        "result_id": row["result_id"],
        "result_read": bool(row["result_read"]),
        "error": row["error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def issue_live_token():
    """Create a Gemini Live ephemeral token with locked constraints.

    Returns (http_status, dict). The REST shape follows Google's
    auth_tokens.create: POST /v1beta/auth_tokens (verified against the
    official docs and a live call on 2026-10-29 — an earlier v1alpha/
    authTokens shape was wrong and returned 404). The model string
    gemini-3.8-live was likewise confirmed in Google's WebSocket guide.
    """
    key = gemini_api_key()
    if not key:
        return 503, {"error": "gemini_api_key_not_configured"}
    cfg = live_config()
    now = datetime.now(timezone.utc)
    generation_config = {"responseModalities": ["AUDIO"]}
    if cfg.get("voice_name"):
        # D5: lock the Live voice by name so it matches the TTS clips.
        generation_config["speechConfig"] = {
            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": cfg["voice_name"]}}
        }
    body = {
        "uses": 1,
        "expireTime": (now + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "newSessionExpireTime": (now + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bidiGenerateContentSetup": {
            "model": "models/" + cfg["live_model"],
            "generationConfig": generation_config,
            "systemInstruction": {"parts": [{"text": cfg["system_instruction"]}]},
            "tools": [{"functionDeclarations": cfg["tools"]}],
            "sessionResumption": {},
            "contextWindowCompression": {"slidingWindow": {}},
            # Transcriptions let the client display what was heard/said.
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        },
    }
    if cfg.get("realtime_input_config"):
        body["bidiGenerateContentSetup"]["realtimeInputConfig"] = cfg["realtime_input_config"]
    req = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/auth_tokens",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return 200, {"token_name": data.get("name"), "model": cfg["live_model"]}
    except urllib.error.HTTPError as exc:
        return 502, {"error": f"gemini token request failed: HTTP {exc.code}"}
    except Exception as exc:  # network etc.
        return 502, {"error": f"gemini token request failed: {type(exc).__name__}"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, fmt, *args):  # keep logs free of headers/credentials
        pass

    def log_request(self, code="-", size="-"):
        """One line per request: no headers, no query string, no body.

        The default http.server logging is silenced above because it can
        echo the query; this replacement keeps the observability that was
        missing entirely (nothing was logged before).
        """
        if LOG_MODE == "off":
            return
        try:
            code_num = int(code)
        except (TypeError, ValueError):
            code_num = 0
        if LOG_MODE == "writes" and self.command in ("GET", "HEAD") and code_num < 400:
            return
        path = self.path.split("?")[0]
        print(f"{time.strftime('%H:%M:%S')} {self.command} {path} {code}",
              file=sys.stderr, flush=True)

    def _send(self, code, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Retry-After lets the token keeper back off on its own schedule
        # instead of re-minting on a fixed interval (see retry.py).
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._send(404, {"error": "client not built yet"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        if not DEVICE_TOKEN:
            return False
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        # HTTPヘッダはlatin-1で復号されるため、strのcompare_digestが
        # 非ASCIIでTypeErrorにならないようbytesへ戻して比較する。
        supplied = header[7:].strip().encode("latin-1", "replace")
        return compare_digest(supplied, DEVICE_TOKEN.encode("utf-8"))

    def _prime_body(self):
        """Read a POST body once, up front (cached per request).

        Early error responses (401/423/404) must not leave an unread body
        on a keep-alive connection: the leftover bytes would be parsed as
        the start of the next request and corrupt it. Parsing problems are
        remembered and re-raised when a route actually asks for the body,
        so routes that ignore bodies are unaffected. Oversized or
        length-less bodies cannot be drained safely, so the connection is
        marked for close instead."""
        if getattr(self, "_body_primed", False):
            return
        self._body_primed = True
        self._body_cache = {}
        self._body_error = None
        self._body_fatal = False
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._body_error = BadBody("invalid Content-Length")
            self._body_fatal = True
            self.close_connection = True
            return
        if self.headers.get("Transfer-Encoding"):
            # A chunked body has no Content-Length to drain, so it cannot
            # be consumed safely: answer and close rather than leave bytes
            # that would be parsed as the start of the next request.
            self._body_error = BadBody("chunked bodies are not supported")
            self._body_fatal = True
            self.close_connection = True
            return
        if length < 0:
            # rfile.read(-1) would block until EOF instead of reading a
            # body; a negative length is a framing error, not a drainable
            # request.
            self._body_error = BadBody("invalid Content-Length")
            self._body_fatal = True
            self.close_connection = True
            return
        if length == 0:
            return
        if length > MAX_JSON_BODY:
            self._body_error = BadBody("body too large")
            self._body_fatal = True
            self.close_connection = True
            return
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            self._body_error = BadBody("malformed JSON body")
            return
        if not isinstance(parsed, dict):
            self._body_error = BadBody("body must be a JSON object")
            return
        self._body_cache = parsed

    def _body(self):
        self._prime_body()
        if getattr(self, "_body_error", None) is not None:
            raise self._body_error
        return getattr(self, "_body_cache", {})

    def _route(self, method):
        path = self.path.split("?")[0]
        parts = [p for p in path.split("/") if p]
        if method == "GET" and path == "/health":
            return self._send(200, {"ok": True})
        if method == "GET" and path == "/client":
            return self._send_html(CLIENT_PATH)
        if method == "GET" and path.startswith("/pub/"):
            # Unauthenticated bootstrap files for the phone relay setup
            # (non-sensitive: setup script, relay code, client page).
            # Explicit allowlist: nothing else in pub/ is ever served.
            name = path[len("/pub/"):]
            if name not in ("setup.sh", "relay.py", "relay-run.sh", "client.html"):
                return self._send(404, {"error": "not_found"})
            pub_path = os.path.join(BASE, "pub", name)
            if not os.path.isfile(pub_path):
                return self._send(404, {"error": "not_found"})
            with open(pub_path, "rb") as f:
                data = f.read()
            ctype = "text/plain; charset=utf-8"
            if name.endswith(".html"):
                ctype = "text/html; charset=utf-8"
            elif name.endswith(".py"):
                ctype = "text/x-python; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        # Reset the per-request body cache (a handler instance serves every
        # request on its keep-alive connection), then drain POST bodies up
        # front so early error responses never leave bytes behind. The
        # audio route is excluded: it streams its own larger body.
        self._body_primed = False
        self._body_cache = {}
        self._body_error = None
        self._body_fatal = False
        if method == "POST" and path != "/voice/utterance":
            self._prime_body()
        if getattr(self, "_body_fatal", False):
            raise self._body_error
        if not self._auth_ok():
            # Close rather than risk an unread body (e.g. /voice/utterance,
            # which is excluded from priming) desyncing the next keep-alive
            # request on this connection.
            self.close_connection = True
            return self._send(401, {"error": "unauthorized"})

        if method == "POST" and path == "/diag":
            # Client-side diagnostics (close codes, mic mode, reconnect
            # decisions). The phone has no console an operator can read
            # afterwards, so this is the only record of why a call
            # dropped. Masking happens here as well as on the client: a
            # diagnostic endpoint must never become a leak.
            data = self._body()
            evt = data.get("evt")
            if not isinstance(evt, str) or not evt.strip():
                return self._send(400, {"error": "evt_required"})
            fields = data.get("fields")
            diag.client_event(evt, fields if isinstance(fields, dict) else {})
            return self._send(200, {"ok": True})

        conn = db()
        try:
            sweep_expired_leases(conn)
            now = time.time()

            if method == "GET" and path == "/status":
                counts = {}
                for row in conn.execute("SELECT state, COUNT(*) c FROM jobs GROUP BY state"):
                    counts[row["state"]] = row["c"]
                sess = conn.execute(
                    "SELECT id FROM sessions WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
                ).fetchone()
                unread = unread_count(conn)
                return self._send(200, {
                    "stopped": is_stopped(conn),
                    "session_id": sess["id"] if sess else None,
                    "counts": counts,
                    "unread_results": unread,
                })

            if method == "POST" and path == "/session/start":
                conn.execute("INSERT OR REPLACE INTO control(key, value) VALUES ('stopped','0')")
                session_id = uuid.uuid4().hex[:16]
                conn.execute(
                    "INSERT INTO sessions(id, started_at) VALUES (?,?)", (session_id, now))
                conn.commit()
                return self._send(201, {"session_id": session_id, "stopped": False})

            if method == "POST" and path == "/session/stop":
                data = self._body()
                cancelled, flagged = apply_stop(conn, now)
                conn.execute(
                    "UPDATE sessions SET ended_at=?, end_reason=? WHERE ended_at IS NULL",
                    (now, str(data.get("reason", "call_end"))[:100]),
                )
                conn.commit()
                return self._send(200, {
                    "stopped": True,
                    "cancelled_queued": cancelled,
                    "cancel_requested_running": flagged,
                    "unread_results_retained": unread_count(conn),
                })

            if method == "POST" and path == "/voice/utterance":
                # Route B: one utterance (WAV body) -> STT -> aizuchi -> job.
                # Early returns here leave the audio body unread, so the
                # connection must close rather than corrupt the next request.
                if is_stopped(conn):
                    self.close_connection = True
                    return self._send(423, {"error": "stopped"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length <= 0 or length > 20 * 1024 * 1024:
                    self.close_connection = True
                    return self._send(400, {"error": "audio body missing or too large"})
                audio_bytes = self.rfile.read(length)
                tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
                try:
                    tmp.write(audio_bytes)
                    tmp.close()
                    stt = run_worker(["stt", tmp.name])
                except Exception as exc:
                    return self._send(502, {"error": f"stt failed: {type(exc).__name__}"})
                finally:
                    try:
                        os.unlink(tmp.name)
                    except OSError:
                        pass
                text = stt.get("text", "")
                if not text:
                    return self._send(200, {"text": "", "aizuchi": None,
                                            "filler": None, "job_id": None})
                try:
                    az = run_worker(["aizuchi", text], timeout=60)
                except Exception:
                    az = {"class": "none", "prob": 0, "completeness": 1}
                job_id = None
                if az.get("completeness", 1) >= 0.5 and az.get("class") != "hold":
                    job_id = uuid.uuid4().hex[:16]
                    client_job_id = "voice-" + job_id
                    conn.execute(
                        "INSERT INTO jobs(id, client_job_id, kind, payload, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                        (job_id, client_job_id, "task",
                         json.dumps({"instruction": text}, ensure_ascii=False), now, now),
                    )
                    conn.commit()
                filler = FILLERS.get(az.get("class"), "うん")
                if az.get("completeness", 1) < 0.5:
                    filler = "うん、聞いています"
                return self._send(200, {"text": text, "aizuchi": az,
                                        "filler": filler, "job_id": job_id})

            if method == "GET" and path == "/clips/manifest":
                manifest_path = os.path.join(CLIPS_DIR, "manifest.json")
                try:
                    with open(manifest_path, "r", encoding="utf-8") as fh:
                        return self._send(200, json.load(fh))
                except OSError:
                    return self._send(200, {"clips": []})

            if method == "GET" and len(parts) == 2 and parts[0] == "clips":
                name = os.path.basename(parts[1])
                clip_path = os.path.join(CLIPS_DIR, name)
                try:
                    with open(clip_path, "rb") as fh:
                        body = fh.read()
                except OSError:
                    return self._send(404, {"error": "clip not found"})
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if method == "POST" and path == "/token/live":
                if is_stopped(conn):
                    return self._send(423, {"error": "stopped: token issuance refused"},
                                      headers={"Retry-After": "120"})
                code, payload = issue_live_token()
                # 503 means "no API key yet" — retrying in a second is
                # pointless, so tell the keeper to wait like a stop would.
                extra = {"Retry-After": "300"} if code == 503 else None
                return self._send(code, payload, headers=extra)

            if method == "POST" and path == "/jobs":
                if is_stopped(conn):
                    return self._send(423, {"error": "stopped: new jobs refused"})
                data = self._body()
                kind = data.get("kind", "task")
                payload = data.get("payload", {})
                if kind == "task":
                    instruction = payload.get("instruction") if isinstance(payload, dict) else None
                    if not isinstance(instruction, str) or not instruction.strip():
                        return self._send(400, {"error": "task jobs require payload.instruction (non-empty string)"})
                client_job_id = data.get("client_job_id")
                if client_job_id:
                    row = conn.execute(
                        "SELECT * FROM jobs WHERE client_job_id=?", (client_job_id,)
                    ).fetchone()
                    if row:
                        return self._send(200, {"job": job_view(row), "duplicate": True})
                job_id = uuid.uuid4().hex[:16]
                try:
                    conn.execute(
                        "INSERT INTO jobs(id, client_job_id, kind, payload, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                        (job_id, client_job_id, kind,
                         json.dumps(payload, ensure_ascii=False), now, now),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    # Lost a race with a concurrent POST carrying the same
                    # client_job_id: return the winner as a duplicate.
                    conn.rollback()
                    row = conn.execute(
                        "SELECT * FROM jobs WHERE client_job_id=?", (client_job_id,)
                    ).fetchone()
                    return self._send(200, {"job": job_view(row), "duplicate": True})
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                return self._send(201, {"job": job_view(row), "duplicate": False})

            if method == "GET" and path == "/jobs/queued":
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE state='queued' ORDER BY created_at LIMIT 20"
                ).fetchall()
                return self._send(200, {"stopped": is_stopped(conn),
                                        "jobs": [job_view(r) for r in rows]})

            if len(parts) == 3 and parts[0] == "jobs" and method == "POST":
                job_id, action = parts[1], parts[2]
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not row:
                    return self._send(404, {"error": "job not found"})
                if action == "claim":
                    if is_stopped(conn):
                        return self._send(423, {"error": "stopped: claims refused"})
                    data = self._body()
                    # Atomic claim: the WHERE clause makes concurrent claims
                    # safe — exactly one claimant updates a row (N7).
                    cur = conn.execute(
                        "UPDATE jobs SET state='claimed', worker=?, claimed_at=?, attempts=attempts+1, updated_at=? WHERE id=? AND state='queued'",
                        (data.get("worker", "muse"), now, now, job_id),
                    )
                    conn.commit()
                    if cur.rowcount == 0:
                        # Re-read: `row` was fetched before the UPDATE, so
                        # its state may already be stale in a race.
                        latest = conn.execute(
                            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                        state = latest["state"] if latest else "gone"
                        return self._send(409, {"error": f"cannot claim from state {state}"})
                elif action == "complete":
                    if row["state"] != "claimed":
                        return self._send(409, {"error": f"cannot complete from state {row['state']}"})
                    data = self._body()
                    result_id = uuid.uuid4().hex[:16]
                    # Atomic transition: only one concurrent complete/fail
                    # can win from state='claimed'; the loser gets 409.
                    cur = conn.execute(
                        "UPDATE jobs SET state='done', result=?, result_id=?, result_read=0, updated_at=? WHERE id=? AND state='claimed'",
                        (json.dumps(data.get("result", {}), ensure_ascii=False), result_id, now, job_id),
                    )
                    conn.commit()
                    if cur.rowcount == 0:
                        latest = conn.execute(
                            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                        state = latest["state"] if latest else "gone"
                        return self._send(409, {"error": f"cannot complete from state {state}"})
                elif action == "fail":
                    if row["state"] != "claimed":
                        return self._send(409, {"error": f"cannot fail from state {row['state']}"})
                    data = self._body()
                    cur = conn.execute(
                        "UPDATE jobs SET state='failed', error=?, updated_at=? WHERE id=? AND state='claimed'",
                        (str(data.get("error", "failed"))[:500], now, job_id),
                    )
                    conn.commit()
                    if cur.rowcount == 0:
                        latest = conn.execute(
                            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                        state = latest["state"] if latest else "gone"
                        return self._send(409, {"error": f"cannot fail from state {state}"})
                elif action == "cancel":
                    # State-conditional updates with a bounded retry: the
                    # row read above may be stale if another writer raced
                    # us, so never overwrite the newer state.
                    for _ in range(2):
                        cur_row = conn.execute(
                            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                        if not cur_row:
                            return self._send(404, {"error": "job not found"})
                        cur_state = cur_row["state"]
                        if cur_state == "queued":
                            cur = conn.execute(
                                "UPDATE jobs SET state='cancelled', updated_at=? WHERE id=? AND state='queued'",
                                (now, job_id),
                            )
                            conn.commit()
                            if cur.rowcount:
                                break
                            continue
                        if cur_state == "claimed":
                            cur = conn.execute(
                                "UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=? AND state='claimed'",
                                (now, job_id),
                            )
                            conn.commit()
                            if cur.rowcount:
                                break
                            continue
                        break
                    else:
                        latest = conn.execute(
                            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                        state = latest["state"] if latest else "gone"
                        return self._send(409, {"error": f"cannot cancel from state {state}"})
                else:
                    return self._send(404, {"error": "unknown action"})
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                return self._send(200, {"job": job_view(row)})

            if method == "GET" and path == "/results/unread":
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE state='done' AND result_read=0 ORDER BY updated_at"
                ).fetchall()
                return self._send(200, {"results": [job_view(r) for r in rows]})

            if len(parts) == 3 and parts[0] == "results" and parts[2] == "ack" and method == "POST":
                result_id = parts[1]
                cur = conn.execute(
                    "UPDATE jobs SET result_read=1, updated_at=? WHERE result_id=? AND result_read=0",
                    (now, result_id),
                )
                conn.commit()
                if cur.rowcount == 0:
                    return self._send(404, {"error": "result not found or already acked"})
                return self._send(200, {"acked": result_id})

            if method == "POST" and path == "/control/stop":
                cancelled, flagged = apply_stop(conn, now)
                conn.commit()
                return self._send(200, {"stopped": True, "cancelled_queued": cancelled,
                                        "cancel_requested_running": flagged})

            if method == "POST" and path == "/control/resume":
                conn.execute("INSERT OR REPLACE INTO control(key, value) VALUES ('stopped','0')")
                conn.commit()
                return self._send(200, {"stopped": False})

            return self._send(404, {"error": "not found"})
        finally:
            conn.close()

    def do_GET(self):
        self._safe_route("GET")

    def do_POST(self):
        self._safe_route("POST")

    def _safe_route(self, method):
        try:
            self._route(method)
        except BadBody as exc:
            try:
                self._send(400, {"error": str(exc)})
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (TimeoutError, OSError):
            self.close_connection = True
        except Exception as exc:  # never leave a keep-alive request hanging
            try:
                self._send(500, {"error": f"internal: {type(exc).__name__}"})
            except Exception:
                pass


if __name__ == "__main__":
    if not DEVICE_TOKEN:
        raise SystemExit(f"device token is empty or missing: {TOKEN_PATH}")
    init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"voice backend listening on {HOST}:{PORT}", flush=True)
    server.serve_forever()
