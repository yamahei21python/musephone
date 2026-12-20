#!/usr/bin/env python3
"""Unit tests for the shared voice-system helpers.

Plain unittest, no third-party dependency, because these have to run on
the VM where nothing extra is installed:

    python3 -m unittest discover -s tests -p 'test_*.py'
    # or simply: ./tests/run-tests.sh
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import diag          # noqa: E402
import retry         # noqa: E402
import wav_lib       # noqa: E402


def load_by_path(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MaskingTest(unittest.TestCase):
    def test_credential_keys_are_masked(self):
        for key in ("token", "token_name", "api_key", "apiKey", "authorization",
                    "password", "secret", "device_token", "access_token"):
            out = diag.mask_fields({key: "sk-live-abcdef"})
            self.assertEqual(out[key], "[MASKED]", key)

    def test_ordinary_keys_survive(self):
        out = diag.mask_fields({"code": 1006, "ms": 1234, "wasClean": False})
        self.assertEqual(out, {"code": 1006, "ms": 1234, "wasClean": False})

    def test_oversized_string_collapses(self):
        out = diag.mask_fields({"text": "a" * 900})
        self.assertEqual(out["text"], "[OVERSIZE]")

    def test_binary_collapses_to_length(self):
        out = diag.mask_fields({"pcm": b"\x00" * 3200})
        self.assertEqual(out["pcm"], "[BINARY 3200B]")

    def test_nested_dict_is_masked_too(self):
        out = diag.mask_fields({"inner": {"token": "x", "n": 1}})
        self.assertEqual(out["inner"], {"token": "[MASKED]", "n": 1})

    def test_non_dict_input_is_safe(self):
        self.assertEqual(diag.mask_fields(None), {})
        self.assertEqual(diag.mask_fields("nope"), {})

    def test_mask_does_not_mutate_input(self):
        src = {"token": "secret-value"}
        diag.mask_fields(src)
        self.assertEqual(src["token"], "secret-value")

    def test_relay_masker_matches_shared_one(self):
        """relay.py carries its own copy (it ships as a single file).

        This is the guard that keeps the copy honest: the two must agree
        on every key either of them would mask.
        """
        relay = load_by_path("relay_under_test",
                             os.path.join(ROOT, "relay", "relay.py"))
        sample = {
            "token": "abc", "token_name": "auth_tokens/xyz", "api_key": "k",
            "authorization": "Bearer x", "password": "p", "secret": "s",
            "device_token": "d", "code": 1000, "reason": "normal",
            "wasClean": True, "blob": b"1234", "long": "z" * 900,
            "nested": {"token": "x", "n": 1,
                       "deep": {"api_key": "k2", "ok": True}},
            "items": [{"password": "p"}, {"n": 2}, "y" * 900],
            "many": list(range(30)),
        }
        self.assertEqual(relay.mask_fields(sample), diag.mask_fields(sample))
        self.assertEqual(relay.mask_fields(sample)["nested"]["deep"]["api_key"],
                         "[MASKED]")
        self.assertEqual(relay.mask_fields(sample)["items"][0]["password"],
                         "[MASKED]")
        self.assertEqual(len(relay.mask_fields(sample)["many"]), 20)


class LogEventTest(unittest.TestCase):
    def _capture(self, **kwargs):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            diag.log_event(**kwargs)
        return buf.getvalue().strip()

    def test_emits_one_json_line(self):
        line = self._capture(evt="live_close", fields={"code": 1006})
        self.assertEqual(len(line.splitlines()), 1)
        record = json.loads(line)
        self.assertEqual(record["evt"], "live_close")
        self.assertEqual(record["code"], 1006)
        self.assertEqual(record["level"], "info")
        self.assertIn("ts", record)

    def test_token_never_reaches_the_line(self):
        line = self._capture(evt="x", fields={"token_name": "auth_tokens/leak"})
        self.assertNotIn("auth_tokens/leak", line)
        self.assertEqual(json.loads(line)["token_name"], "[MASKED]")

    def test_level_filter_suppresses_debug(self):
        self.assertEqual(self._capture(evt="noise", level="debug"), "")

    def test_client_event_is_prefixed_and_warned(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            diag.client_event("live_close", {"code": 1000})
        record = json.loads(buf.getvalue().strip())
        self.assertEqual(record["evt"], "client_live_close")
        self.assertEqual(record["level"], "warn")

    def test_long_event_name_is_truncated(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            diag.client_event("e" * 200, {})
        record = json.loads(buf.getvalue().strip())
        self.assertEqual(len(record["evt"]), len("client_") + 64)


class WavTest(unittest.TestCase):
    def test_header_is_44_bytes(self):
        self.assertEqual(len(wav_lib.wav_header(24000, 100)), 44)

    def test_round_trip_fields(self):
        pcm = b"\x01\x02" * 800          # 1600 bytes = 800 samples
        data = wav_lib.pcm_to_wav(pcm, 24000)
        self.assertEqual(len(data), 44 + len(pcm))
        self.assertEqual(data[0:4], b"RIFF")
        self.assertEqual(data[8:12], b"WAVE")
        self.assertEqual(data[12:16], b"fmt ")
        self.assertEqual(data[36:40], b"data")
        self.assertEqual(int.from_bytes(data[4:8], "little"), 36 + len(pcm))
        self.assertEqual(int.from_bytes(data[22:24], "little"), 1)        # mono
        self.assertEqual(int.from_bytes(data[24:28], "little"), 24000)    # rate
        self.assertEqual(int.from_bytes(data[28:32], "little"), 48000)    # byte rate
        self.assertEqual(int.from_bytes(data[32:34], "little"), 2)        # align
        self.assertEqual(int.from_bytes(data[34:36], "little"), 16)       # bits
        self.assertEqual(int.from_bytes(data[40:44], "little"), len(pcm))
        self.assertEqual(data[44:], pcm)

    def test_custom_rate_changes_byte_rate(self):
        data = wav_lib.pcm_to_wav(b"\x00\x00", 16000)
        self.assertEqual(int.from_bytes(data[24:28], "little"), 16000)
        self.assertEqual(int.from_bytes(data[28:32], "little"), 32000)

    def test_empty_pcm_is_valid(self):
        data = wav_lib.pcm_to_wav(b"")
        self.assertEqual(len(data), 44)
        self.assertEqual(int.from_bytes(data[40:44], "little"), 0)

    def test_gemini_tts_writes_the_same_bytes(self):
        """gemini_tts.write_wav must not drift from wav_lib."""
        import tempfile
        import gemini_tts
        pcm = b"\x10\x20" * 100
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.wav")
            gemini_tts.write_wav(path, pcm, 24000)
            with open(path, "rb") as fh:
                written = fh.read()
        self.assertEqual(written, wav_lib.pcm_to_wav(pcm, 24000))


class RetryTest(unittest.TestCase):
    def test_delay_seconds_form(self):
        self.assertEqual(retry.retry_after_seconds("5"), 5.0)
        self.assertEqual(retry.retry_after_seconds(" 0 "), 0.0)

    def test_absent_or_garbage(self):
        self.assertIsNone(retry.retry_after_seconds(None))
        self.assertIsNone(retry.retry_after_seconds(""))
        self.assertIsNone(retry.retry_after_seconds("soon"))

    def test_http_date_form(self):
        import email.utils
        import time
        when = time.time() + 30
        header = email.utils.formatdate(when, usegmt=True)
        seconds = retry.retry_after_seconds(header, now=time.time())
        self.assertIsNotNone(seconds)
        self.assertTrue(28 <= seconds <= 31, seconds)

    def test_past_date_clamps_to_zero(self):
        import email.utils
        header = email.utils.formatdate(1000000, usegmt=True)
        self.assertEqual(retry.retry_after_seconds(header), 0.0)

    def test_backoff_sequence(self):
        self.assertEqual([retry.backoff_delay(i) for i in range(5)],
                         [1.0, 2.0, 4.0, 8.0, 8.0])

    def test_wait_for_prefers_the_header(self):
        class H:
            def get(self, name):
                return "7" if name == "Retry-After" else None
        self.assertEqual(retry.wait_for(429, H(), attempt=3), 7.0)

    def test_wait_for_falls_back_to_backoff(self):
        self.assertEqual(retry.wait_for(429, None, attempt=2), 4.0)
        self.assertEqual(retry.wait_for(503, None, attempt=0), 1.0)

    def test_non_retryable_status_waits_nothing(self):
        self.assertEqual(retry.wait_for(423, None, attempt=0), 0.0)
        self.assertEqual(retry.wait_for(400, None, attempt=0), 0.0)

    def test_wait_is_capped(self):
        class H:
            def get(self, name):
                return "9999"
        self.assertEqual(retry.wait_for(429, H()), 60.0)


@contextlib.contextmanager
def running_server(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def http_json(port, method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method)
    if token is not None:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        finally:
            exc.close()
        return exc.code, json.loads(raw.decode() or "{}")


def raw_request_expect_eof(port, request_bytes, timeout=3):
    """Send a request and read until EOF; timeout means keep-alive stayed open."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(request_bytes)
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


class QueueServerTest(unittest.TestCase):
    def _load(self, tmp, token="t" * 32):
        qs = load_by_path("queue_server_under_test",
                          os.path.join(ROOT, "queue_server.py"))
        qs.DEVICE_TOKEN = token
        qs.LOG_MODE = "off"
        qs.DB_PATH = os.path.join(tmp, "queue.db")
        qs.init_db()
        return qs

    def test_empty_token_rejects_status_and_token_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp, token="")
            with running_server(qs.Handler) as port:
                for method, path in (("GET", "/status"), ("POST", "/token/live")):
                    for tok in (None, "", "anything"):
                        code, _ = http_json(port, method, path, token=tok)
                        self.assertEqual(code, 401, (method, path, tok))
                code, _ = http_json(port, "GET", "/health")
                self.assertEqual(code, 200)

    def test_startup_exits_on_empty_or_whitespace_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content in ("", "   \n\t\n"):
                path = os.path.join(tmp, "tok")
                with open(path, "w") as fh:
                    fh.write(content)
                env = dict(os.environ, VOICE_TOKEN_FILE=path)
                proc = subprocess.run(
                    [sys.executable, os.path.join(ROOT, "queue_server.py")],
                    env=env, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(proc.returncode, 0, repr(content))
                self.assertIn("token", (proc.stderr + proc.stdout).lower())

    def test_401_closes_connection_when_body_unread(self):
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp)
            with running_server(qs.Handler) as port:
                for path in ("/voice/utterance", "/jobs"):
                    req = (f"POST {path} HTTP/1.1\r\nHost: x\r\n"
                           "Content-Length: 5\r\n\r\nAAAAA").encode()
                    resp = raw_request_expect_eof(port, req)
                    self.assertIn(b" 401 ", resp, path)

    def test_non_ascii_bearer_header_is_401_not_500(self):
        # 非ASCIIヘッダで str compare_digest が TypeError → 500 にならない
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp)
            with running_server(qs.Handler) as port:
                code, _ = http_json(port, "GET", "/status", token="\xff")
                self.assertEqual(code, 401)

    def test_concurrent_complete_and_fail_only_one_wins(self):
        token = "t" * 32
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp, token=token)
            with running_server(qs.Handler) as port:
                code, data = http_json(
                    port, "POST", "/jobs",
                    {"payload": {"instruction": "x"}}, token=token)
                self.assertEqual(code, 201)
                job_id = data["job"]["id"]
                code, _ = http_json(
                    port, "POST", f"/jobs/{job_id}/claim",
                    {"worker": "muse"}, token=token)
                self.assertEqual(code, 200)
                barrier = threading.Barrier(2)
                results = {}

                def act(action):
                    barrier.wait()
                    body = ({"result": {"ok": 1}} if action == "complete"
                            else {"error": "boom"})
                    results[action] = http_json(
                        port, "POST", f"/jobs/{job_id}/{action}",
                        body, token=token)[0]

                threads = [threading.Thread(target=act, args=(a,))
                           for a in ("complete", "fail")]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
                self.assertEqual(sorted(results.values()), [200, 409])
                code, _ = http_json(
                    port, "POST", f"/jobs/{job_id}/complete",
                    {"result": {}}, token=token)
                self.assertEqual(code, 409)


class RelayServerTest(unittest.TestCase):
    def _load(self, tmp, token="t" * 32):
        relay = load_by_path("relay_server_under_test",
                             os.path.join(ROOT, "relay", "relay.py"))
        relay.DB = os.path.join(tmp, "relay.db")
        relay.TOKEN_FILE = os.path.join(tmp, ".token")
        with open(relay.TOKEN_FILE, "w") as fh:
            fh.write(token + "\n")
        relay.init_db()
        relay.log_event = lambda msg: None
        return relay

    def test_401_closes_connection_with_unread_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load(tmp)
            with running_server(relay.H) as port:
                req = (b"POST /jobs HTTP/1.1\r\nHost: x\r\n"
                       b"Content-Length: 5\r\n\r\nAAAAA")
                resp = raw_request_expect_eof(port, req)
                self.assertIn(b" 401 ", resp)

    def test_non_ascii_bearer_header_is_401_not_500(self):
        # 非ASCIIヘッダで str compare_digest が TypeError → 500 にならない
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load(tmp)
            with running_server(relay.H) as port:
                code, _ = http_json(port, "GET", "/status", token="\xff")
                self.assertEqual(code, 401)

    def test_token_mailbox_rmw_is_atomic(self):
        token = "t" * 32
        with tempfile.TemporaryDirectory() as tmp:
            relay = self._load(tmp, token=token)
            with running_server(relay.H) as port:
                barrier = threading.Barrier(12)

                def deposit(i):
                    barrier.wait()
                    http_json(port, "POST", "/sync/token",
                              {"token_name": f"auth_tokens/t{i}"}, token=token)

                threads = [threading.Thread(target=deposit, args=(i,))
                           for i in range(12)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
                code, data = http_json(port, "GET", "/token/state", token=token)
                self.assertEqual(code, 200)
                self.assertEqual(data["count"], 5)

                barrier2 = threading.Barrier(10)
                got = []
                lock = threading.Lock()

                def pop():
                    barrier2.wait()
                    code, data = http_json(
                        port, "GET", "/token/pending", token=token)
                    with lock:
                        got.append((code, data.get("token_name")))

                threads = [threading.Thread(target=pop) for _ in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
                names = [name for code, name in got if code == 200]
                self.assertEqual(len(names), 5)
                self.assertEqual(len(set(names)), 5)
                self.assertTrue(all(code in (200, 404) for code, _ in got))


class TokenKeeperRetryTest(unittest.TestCase):
    def _load(self):
        return load_by_path("token_keeper_under_test",
                            os.path.join(ROOT, "token_keeper.py"))

    def test_retry_attempt_backoff_and_retry_after(self):
        tk = self._load()
        state = {"resp": (429, {}, None)}

        def fake_call(base, method, path, body=None, timeout=25):
            return state["resp"]

        tk.call = fake_call
        with contextlib.redirect_stdout(io.StringIO()):
            state["resp"] = (429, {}, None)
            self.assertEqual(tk.top_up(attempt=0), (False, 1.0))
            self.assertEqual(tk.top_up(attempt=1), (False, 2.0))
            self.assertEqual(tk.top_up(attempt=2), (False, 4.0))
            state["resp"] = (429, {}, 7.0)
            self.assertEqual(tk.top_up(attempt=3), (False, 7.0))
            state["resp"] = (503, {}, 9999.0)
            self.assertEqual(tk.top_up(attempt=0), (False, 60.0))
            state["resp"] = (423, {}, 30.0)
            self.assertEqual(tk.top_up(attempt=0), (False, 30.0))
            state["resp"] = (423, {}, None)
            self.assertEqual(tk.top_up(attempt=0), (False, 120.0))

    def test_main_increments_attempt_across_cycles(self):
        tk = self._load()
        tk.TOKEN = "x"
        tk.stock_level = lambda: 0
        attempts = []

        class Stop(BaseException):
            pass

        def fake_top_up(attempt=0):
            attempts.append(attempt)
            if len(attempts) >= 3:
                raise Stop()
            return False, 1.0

        tk.top_up = fake_top_up
        tk.time.sleep = lambda seconds: None
        old_argv = sys.argv
        sys.argv = ["token_keeper.py", "--interval", "120", "--target", "2"]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(Stop):
                    tk.main()
        finally:
            sys.argv = old_argv
        self.assertEqual(attempts, [0, 1, 2])


class SetupScriptTest(unittest.TestCase):
    def _run_setup(self, mode):
        body = {
            "404": None,
            "garbage": b"<html>not the relay</html>",
        }[mode]

        class FakePub(BaseHTTPRequestHandler):
            def do_GET(self):
                if body is None:
                    payload = b"not found"
                    self.send_response(404)
                else:
                    payload = body
                    self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            fakebin = os.path.join(tmp, "bin")
            os.makedirs(home)
            os.makedirs(fakebin)
            for name in ("termux-wake-lock", "pkg"):
                path = os.path.join(fakebin, name)
                with open(path, "w") as fh:
                    fh.write("#!/bin/sh\nexit 0\n")
                os.chmod(path, 0o755)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), FakePub)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                env = dict(os.environ)
                env.update({
                    "HOME": home,
                    "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                    "PATH": fakebin + os.pathsep + env.get("PATH", ""),
                    "FETCH_ATTEMPTS": "2",
                    "FETCH_SLEEP": "0",
                })
                proc = subprocess.run(
                    ["bash", os.path.join(ROOT, "pub", "setup.sh")],
                    env=env, capture_output=True, text=True, timeout=20)
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5)
            relay_dir = os.path.join(home, "relay")
            leftovers = (os.listdir(relay_dir)
                         if os.path.isdir(relay_dir) else [])
            return proc, leftovers

    def test_404_fails_without_leaving_file(self):
        proc, leftovers = self._run_setup("404")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FETCH FAILED", proc.stdout + proc.stderr)
        self.assertNotIn("relay.py", leftovers)
        self.assertNotIn("relay.py.part", leftovers)

    def test_200_garbage_content_is_rejected(self):
        proc, leftovers = self._run_setup("garbage")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FETCH FAILED", proc.stdout + proc.stderr)
        self.assertNotIn("relay.py", leftovers)
        self.assertNotIn("relay.py.part", leftovers)


class CheckSecretsTest(unittest.TestCase):
    def test_dot_token_is_forbidden(self):
        repo = os.path.dirname(os.path.dirname(ROOT))
        script = os.path.join(repo, "scripts", "check_secrets.sh")
        if not os.path.isfile(script):
            self.skipTest("check_secrets.sh not present")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            shutil.copy(script, os.path.join(tmp, "check_secrets.sh"))
            os.makedirs(os.path.join(tmp, "relay"))
            with open(os.path.join(tmp, "relay", ".token"), "w") as fh:
                fh.write("dummy\n")
            subprocess.run(["git", "-C", tmp, "add", "-f", "relay/.token"],
                           check=True)
            proc = subprocess.run(
                ["sh", "check_secrets.sh"], cwd=tmp,
                capture_output=True, text=True, timeout=20)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("forbidden file: relay/.token", proc.stderr)


class ModuleImportTest(unittest.TestCase):
    """A syntax error in a service module must fail here, not at 3 a.m."""

    MODULES = (
        "queue_server.py",
        "token_keeper.py",
        "voice_worker.py",
        "gemini_tts.py",
        "wav_lib.py",
        "diag.py",
        "retry.py",
        "relay/relay.py",
        "relay/vm_poller.py",
    )

    def test_service_modules_compile(self):
        for name in self.MODULES:
            path = os.path.join(ROOT, name)
            if not os.path.exists(path):
                continue
            with self.subTest(module=name):
                # compile() checks syntax without writing __pycache__.
                with open(path, "rb") as fh:
                    compile(fh.read(), path, "exec")


if __name__ == "__main__":
    unittest.main(verbosity=2)
