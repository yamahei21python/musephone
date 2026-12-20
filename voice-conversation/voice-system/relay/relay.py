#!/usr/bin/env python3
"""Phone-side relay for the Muse voice system (v2).

設計: DESIGN.md §5（中継） / §6（診断）

Runs on the dedicated phone (Termux). Serves the call client page and holds
the job store locally; the VM polls this relay over Tailscale (VM-initiated)
and syncs jobs/results with the main queue. Binds 0.0.0.0:18765
(override with RELAY_PORT for local testing).

Auth: if ~/relay/.token exists, all endpoints except /health, /client and
the one-time token setup require "Authorization: Bearer <token>" (the same
device token as the VM queue). If no token file exists, every protected
endpoint refuses with 401 (fail-closed); only /health, /client and
/setup/token remain reachable.

One-time token setup: while no token file exists, a request to
  GET /setup/token/<hex-token>
from 127.0.0.1 (i.e. typed into Termux on the phone itself) writes the
token file with 600 perms. This exists because typing shell metacharacters
through adb `input text` is unreliable; a plain URL has none. Once a token
exists, the endpoint is gone (404).

Live token mailbox: the queue cannot mint Gemini Live tokens (it has no
key of its own), so the agent deposits them ahead of and during a call:
  POST /sync/token {"token_name": "auth_tokens/..."}   (VM side, auth)
  GET  /token/pending                                  (client, auth)
The mailbox is a small FIFO stack (cap 5). Each token is handed out
exactly once and expires 25 minutes after deposit; every Live
(re)connect consumes one. Token values are never written to the log.

Client diagnostics: POST /diag {"evt": ..., "fields": {...}} appends one
JSON line to the log. The client page has no console that survives a
hang-up, so this is how a dropped call gets explained after the fact.
Credential-shaped fields are masked before they are written.
"""
import contextlib
import json
import os
import re
import sqlite3
import sys
import time
import traceback
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "relay.db")
TOKEN_FILE = os.path.join(BASE, ".token")
CLIENT_HTML = os.path.join(BASE, "client.html")
PORT = int(os.environ.get("RELAY_PORT", "18765"))
STARTED_AT = time.time()
TOKEN_RE = re.compile(r"^[0-9a-f]{32,128}$")

# Masking for /diag payloads. Deliberately duplicated from
# voice-system/diag.py: this file is deployed on its own to ~/relay/ on
# the phone, so it cannot import a sibling module. Keep the two in sync.
MASK_KEY_RE = re.compile(
    r"^(api_?key|authorization|auth|bearer|access_token|refresh_token"
    r"|token|token_name|password|passwd|secret|cookie|device_token)$",
    re.IGNORECASE)
MAX_FIELD_LEN = 512
MAX_LIST_ITEMS = 20


def _mask_value(value):
    if isinstance(value, (bytes, bytearray)):
        return "[BINARY %dB]" % len(value)
    if isinstance(value, str):
        return value if len(value) <= MAX_FIELD_LEN else "[OVERSIZE]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [_mask_value(v) for v in list(value)[:MAX_LIST_ITEMS]]
    if isinstance(value, dict):
        return mask_fields(value)
    return str(value)[:MAX_FIELD_LEN]


def mask_fields(fields):
    """Return a copy of a client-supplied dict that is safe to log."""
    if not isinstance(fields, dict):
        return {}
    out = {}
    for key, value in fields.items():
        name = str(key)
        if MASK_KEY_RE.match(name):
            out[name] = "[MASKED]"
        else:
            out[name] = _mask_value(value)
    return out


def log_event(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} relay[{os.getpid()}] {msg}"
    print(line, flush=True)

def device_token():
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""

def db():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn

@contextlib.contextmanager
def db_connection():
    """Yield a DB connection that is always rolled back and closed.

    A failing BEGIN IMMEDIATE (e.g. a concurrent writer) would otherwise
    leave the write lock held on a leaked connection; rollback releases
    it before close, and both run even when a route raises.
    """
    conn = db()
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()

def init_db():
    with db_connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_job_id TEXT UNIQUE NOT NULL,
            kind TEXT NOT NULL DEFAULT 'task',
            payload TEXT NOT NULL DEFAULT '{}',
            state TEXT NOT NULL DEFAULT 'new',
            result TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        conn.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
        conn.commit()

def result_view(r):
    """Client-facing shape for a finished job, mirroring the VM queue's
    job_view: payload/result parsed into objects, and result_id = job id
    so the shared client page's ack flow (/results/<result_id>/ack) works
    unchanged against this relay."""
    d = dict(r)
    for key in ("payload", "result"):
        if isinstance(d.get(key), str):
            try:
                d[key] = json.loads(d[key])
            except ValueError:
                pass
    d["result_id"] = d["id"]
    d["result_read"] = False
    return d

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth_ok(self):
        tok = device_token()
        if not tok:
            return False
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        # HTTPヘッダはlatin-1で復号されるため、strのcompare_digestが
        # 非ASCIIでTypeErrorにならないようbytesへ戻して比較する。
        supplied = header[7:].strip().encode("latin-1", "replace")
        return compare_digest(supplied, tok.encode("utf-8"))

    def _body(self):
        # Returns None for an invalid/negative/oversized Content-Length or
        # a chunked body; the caller answers 400 and the connection is
        # closed so unread body bytes cannot desync the next request on
        # this connection.
        if self.headers.get("Transfer-Encoding"):
            # Chunked framing has no length to drain safely: reject and
            # close rather than leave frames in the pipeline.
            self.close_connection = True
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return None
        if n < 0 or n > 1024 * 1024:
            self.close_connection = True
            return None
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        # Catch-all: a handler exception must never drop the connection
        # silently — the phone's only window into failures is this log.
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (TimeoutError, OSError):
            self.close_connection = True
        except Exception:
            log_event("GET handler error:\n" + traceback.format_exc())
            try:
                self._send(500, {"error": "internal"})
            except Exception:
                pass

    def _get(self):
        p = self.path.split("?")[0]
        # Drain any GET body up front; leaving it unread would desync the
        # next pipelined request on this keep-alive connection.
        raw = self._body()
        if raw is None:
            return self._send(400, {"error": "bad_or_oversized_body"})
        if p == "/health":
            return self._send(200, {"ok": True, "relay": True, "version": 3,
                                    "diag": True,
                                    "uptime_s": int(time.time() - STARTED_AT),
                                    "token_set": bool(device_token())})
        if p == "/client":
            try:
                with open(CLIENT_HTML, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                return self._send(404, {"error": "client_missing"})
        if p.startswith("/setup/token/"):
            # One-time, localhost-only token provisioning (see module docstring).
            if self.client_address[0] != "127.0.0.1" or device_token():
                return self._send(404, {"error": "not_found"})
            candidate = p[len("/setup/token/"):]
            if not TOKEN_RE.match(candidate):
                return self._send(400, {"error": "bad_token_format"})
            fd = os.open(TOKEN_FILE,
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, (candidate + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            log_event("device token provisioned via one-time setup endpoint")
            return self._send(200, {"ok": True, "token_set": True})
        if not self._auth_ok():
            self.close_connection = True
            return self._send(401, {"error": "unauthorized"})
        with db_connection() as conn:
            if p == "/status":
                rows = conn.execute("SELECT state, COUNT(*) c FROM jobs GROUP BY state").fetchall()
                unread = conn.execute("SELECT COUNT(*) c FROM jobs WHERE state='done'").fetchone()["c"]
                # This relay keeps its own job store, so the queue's stop flag
                # is mirrored by the VM poller (POST /sync/state) instead of
                # being read here. Without it the phone never showed 停止中.
                flag = conn.execute("SELECT v FROM kv WHERE k='queue_stopped'").fetchone()
                out = {"stopped": bool(flag and flag["v"] == "1"),
                       "counts": {r["state"]: r["c"] for r in rows},
                       "unread_results": unread}
                return self._send(200, out)
            if p == "/results/unread":
                rows = conn.execute("SELECT * FROM jobs WHERE state='done' ORDER BY id").fetchall()
                return self._send(200, {"results": [result_view(r) for r in rows]})
            if p == "/token/pending":
                # RMW (pop one token) is serialised with BEGIN IMMEDIATE so two
                # concurrent GETs cannot hand out the same single-use token.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT v FROM kv WHERE k='live_tokens'").fetchone()
                stack = []
                if row:
                    try:
                        stack = json.loads(row["v"])
                    except ValueError:
                        stack = []
                # Drop stale entries (tokens die 30 min after mint; the relay
                # hands out only tokens deposited within the last 25 min).
                fresh = [e for e in stack if time.time() - float(e.get("deposited_at", 0)) <= 25 * 60]
                if len(fresh) != len(stack):
                    log_event(f"pruned {len(stack) - len(fresh)} expired live token(s)")
                if not fresh:
                    conn.execute("DELETE FROM kv WHERE k='live_tokens'")
                    conn.commit()
                    return self._send(404, {"error": "no_token"})
                entry = fresh.pop(0)  # FIFO: oldest fresh token first, single-use.
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('live_tokens', ?)",
                             (json.dumps(fresh),))
                conn.commit()
                log_event(f"pending live token handed to the client ({len(fresh)} left)")
                return self._send(200, {"token_name": entry.get("token_name")})
            if p == "/token/state":
                # Non-consuming depth probe for the token keeper: it must not
                # call /token/pending (that hands a token out).
                row = conn.execute("SELECT v FROM kv WHERE k='live_tokens'").fetchone()
                stack = []
                if row:
                    try:
                        stack = json.loads(row["v"])
                    except ValueError:
                        stack = []
                fresh = [e for e in stack
                         if time.time() - float(e.get("deposited_at", 0)) <= 25 * 60]
                return self._send(200, {"count": len(fresh), "capacity": 5})
            if p == "/sync/new_jobs":
                rows = conn.execute("SELECT * FROM jobs WHERE state='new' ORDER BY id").fetchall()
                return self._send(200, {"jobs": [dict(r) for r in rows]})
            if p == "/sync/acked":
                rows = conn.execute("SELECT client_job_id FROM jobs WHERE state='acked'").fetchall()
                return self._send(200, {"acked": [r["client_job_id"] for r in rows]})
            if p == "/debug/pcm":
                try:
                    with open(os.path.join(BASE, "debug.pcm"), "rb") as f:
                        data = f.read()
                    return self._send(200, data, "application/octet-stream")
                except OSError:
                    return self._send(404, {"error": "no_debug_audio"})
            if p == "/transcript":
                row = conn.execute("SELECT v FROM kv WHERE k='transcript'").fetchone()
                if row:
                    return self._send(200, json.loads(row["v"]))
                return self._send(200, {"id": None, "text": None})
            if p == "/blob":
                data = b"0" * (1024 * 1024)
                return self._send(200, data, "application/octet-stream")
            return self._send(404, {"error": "not_found"})

    def do_POST(self):
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (TimeoutError, OSError):
            self.close_connection = True
        except Exception:
            log_event("POST handler error:\n" + traceback.format_exc())
            try:
                self._send(500, {"error": "internal"})
            except Exception:
                pass

    def _post(self):
        p = self.path.split("?")[0]
        if not self._auth_ok():
            # Close instead of reading the body: an early 401 must not leave
            # unread bytes on a keep-alive connection to desync the next
            # request.
            self.close_connection = True
            return self._send(401, {"error": "unauthorized"})
        raw = self._body()
        if raw is None:
            return self._send(400, {"error": "bad_or_oversized_body"})
        if p == "/debug/pcm":
            # Raw PCM capture from the client's mic debug button, so the
            # exact frames the Live pipeline would send can be inspected
            # (and speech-recognized) on the VM side.
            with open(os.path.join(BASE, "debug.pcm"), "wb") as f:
                f.write(raw)
            log_event(f"debug pcm stored ({len(raw)} bytes)")
            return self._send(200, {"stored": len(raw)})
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            return self._send(400, {"error": "bad_json"})
        if not isinstance(body, dict):
            return self._send(400, {"error": "body_must_be_object"})
        if p == "/diag":
            # Client-side diagnostics: WebSocket close code/reason, which
            # mic capture path was used, and whether a reconnect was
            # attempted or suppressed. Written as one JSON line so a call
            # that dropped at 3 a.m. can still be explained from
            # relay.log. No DB is opened: diagnostics must stay cheap
            # enough to fire on every call teardown.
            evt = body.get("evt")
            if not isinstance(evt, str) or not evt.strip():
                return self._send(400, {"error": "evt_required"})
            fields = body.get("fields")
            record = {"evt": "client_" + evt.strip()[:64]}
            record.update(mask_fields(fields if isinstance(fields, dict) else {}))
            log_event(json.dumps(record, ensure_ascii=False, sort_keys=True))
            return self._send(200, {"ok": True})
        now = time.time()
        with db_connection() as conn:
            if p == "/jobs":
                payload = body.get("payload")
                if not isinstance(payload, dict):
                    payload = {}
                instr = payload.get("instruction", "")
                if body.get("kind", "task") == "task" and not str(instr).strip():
                    return self._send(400, {"error": "instruction_required"})
                cjid = body.get("client_job_id") or f"relay-{now:.0f}-{os.getpid()}"
                cur = conn.execute("SELECT id, state FROM jobs WHERE client_job_id=?", (cjid,))
                row = cur.fetchone()
                if row:
                    return self._send(200, {"id": row["id"], "state": row["state"], "deduped": True})
                try:
                    cur = conn.execute(
                        "INSERT INTO jobs(client_job_id, kind, payload, state, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                        (cjid, body.get("kind", "task"), json.dumps(payload), "new", now, now))
                    conn.commit()
                    jid = cur.lastrowid
                except sqlite3.IntegrityError:
                    # Concurrent POST with the same client_job_id won the race.
                    conn.rollback()
                    row = conn.execute("SELECT id, state FROM jobs WHERE client_job_id=?", (cjid,)).fetchone()
                    return self._send(200, {"id": row["id"], "state": row["state"], "deduped": True})
                return self._send(201, {"id": jid, "state": "new"})
            if p.startswith("/results/") and p.endswith("/ack"):
                jid = p.split("/")[2]
                cur = conn.execute("UPDATE jobs SET state='acked', updated_at=? WHERE id=? AND state='done'", (now, jid))
                conn.commit()
                n = cur.rowcount
                return self._send(200 if n else 404, {"acked": bool(n)})
            if p == "/sync/taken":
                ids = body.get("client_job_ids") or []
                for cjid in ids:
                    conn.execute("UPDATE jobs SET state='taken', updated_at=? WHERE client_job_id=? AND state='new'", (now, cjid))
                conn.commit()
                return self._send(200, {"ok": True})
            if p == "/sync/transcript":
                text = str(body.get("text") or "").strip()
                if not text:
                    return self._send(400, {"error": "empty_text"})
                entry = {"id": f"{time.time():.3f}", "text": text}
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('transcript', ?)",
                             (json.dumps(entry, ensure_ascii=False),))
                conn.commit()
                return self._send(200, {"stored": True})
            if p == "/sync/result":
                cjid = body.get("client_job_id")
                cur = conn.execute("UPDATE jobs SET state='done', result=?, updated_at=? WHERE client_job_id=? AND state IN ('new','taken')",
                                   (json.dumps(body.get("result") or {}), now, cjid))
                conn.commit()
                n = cur.rowcount
                if not n:
                    # Idempotent re-push: a result that is already stored is a
                    # success, not an error (the poller may retry after a crash
                    # between push and its own state save).
                    row = conn.execute("SELECT state FROM jobs WHERE client_job_id=?", (cjid,)).fetchone()
                    if row and row["state"] in ("done", "acked"):
                        return self._send(200, {"stored": True, "already": True})
                    return self._send(404, {"stored": False})
                return self._send(200, {"stored": True})
            if p == "/sync/state":
                stopped = "1" if body.get("stopped") else "0"
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('queue_stopped', ?)", (stopped,))
                conn.commit()
                return self._send(200, {"ok": True, "stopped": stopped == "1"})
            if p == "/sync/purge_acked":
                conn.execute("DELETE FROM jobs WHERE state='acked'")
                conn.commit()
                return self._send(200, {"ok": True})
            if p == "/sync/token":
                name = body.get("token_name")
                if not isinstance(name, str) or not name.startswith("auth_tokens/") or len(name) > 200:
                    return self._send(400, {"error": "bad_token_name"})
                # Mailbox is a small FIFO stack (cap 5): each Live (re)connect
                # consumes one token, so a stocked stack lets the client heal
                # across reconnects without waiting for the next deposit.
                # BEGIN IMMEDIATE serialises concurrent deposits with /token/pending.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT v FROM kv WHERE k='live_tokens'").fetchone()
                stack = []
                if row:
                    try:
                        stack = json.loads(row["v"])
                    except ValueError:
                        stack = []
                stack = [e for e in stack if now - float(e.get("deposited_at", 0)) <= 25 * 60]
                stack.append({"token_name": name, "deposited_at": now})
                stack = stack[-5:]
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('live_tokens', ?)",
                             (json.dumps(stack),))
                conn.commit()
                log_event(f"live token deposited via /sync/token (stack: {len(stack)})")
                return self._send(200, {"stored": True, "stack": len(stack)})
            if p == "/session/start":
                return self._send(201, {"session_id": "relay-local", "stopped": False})
            if p == "/session/stop":
                unread = conn.execute("SELECT COUNT(*) c FROM jobs WHERE state='done'").fetchone()["c"]
                return self._send(200, {"stopped": True, "unread_results_retained": unread})
            return self._send(404, {"error": "not_found"})

if __name__ == "__main__":
    try:
        init_db()
        log_event(f"starting on port {PORT} (token_set={bool(device_token())}, db={DB})")
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
    except Exception:
        # Never die silently: leave the traceback where the launcher log is.
        traceback.print_exc()
        sys.exit(1)
