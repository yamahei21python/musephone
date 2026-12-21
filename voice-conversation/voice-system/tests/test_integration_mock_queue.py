#!/usr/bin/env python3
"""Integration: phone-call prompt/setup + queue /token/live gating.

Known divergence (not tested, reported only): the queue stores a job's
instruction in payload.instruction, while build_system_prompt() reads
questions/purpose/store_name/vocabulary, so the instruction text does not
appear in the Live prompt.
"""
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(ROOT))
PHONE_CALL = os.path.join(REPO, "phone-call")
for _path in (ROOT, HERE, PHONE_CALL):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test_python import load_by_path, running_server  # noqa: E402


class MockCallPromptIntegrationTest(unittest.TestCase):
    def test_job_prompt_and_setup_vocabulary(self):
        gl = load_by_path("gemini_live_under_test",
                          os.path.join(PHONE_CALL, "gemini_live.py"))
        mc = load_by_path("mock_call_under_test",
                          os.path.join(PHONE_CALL, "mock_call.py"))
        job = mc.JOB
        prompt = gl.build_system_prompt(job)
        for question in job["questions"]:
            self.assertIn(question, prompt)
        self.assertIn(gl.SAFETY_CLAUSES, prompt)
        self.assertIn("AIアシスタントです", prompt)
        setup = gl.build_setup_message(job)
        vocab = gl.extract_vocabulary(job)
        self.assertTrue(vocab)
        self.assertEqual(
            setup["setup"]["inputAudioTranscription"]["customVocabulary"],
            vocab)


class TokenLiveIntegrationTest(unittest.TestCase):
    TOKEN = "t" * 32

    def _load(self, tmp):
        qs = load_by_path("queue_server_token_under_test",
                          os.path.join(ROOT, "queue_server.py"))
        qs.DEVICE_TOKEN = self.TOKEN
        qs.LOG_MODE = "off"
        qs.DB_PATH = os.path.join(tmp, "queue.db")
        qs.GEMINI_KEY_PATH = os.path.join(tmp, ".gemini_key")
        qs.init_db()
        return qs

    def _post(self, port, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data, method="POST")
        if token is not None:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return (resp.status, resp.headers,
                        json.loads(resp.read().decode() or "{}"))
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            finally:
                exc.close()
            return exc.code, exc.headers, json.loads(raw.decode() or "{}")

    def test_key_unset_is_503_with_retry_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp)
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
                with running_server(qs.Handler) as port:
                    code, headers, body = self._post(
                        port, "/token/live", {}, self.TOKEN)
            self.assertEqual(code, 503)
            self.assertEqual(headers.get("Retry-After"), "300")
            self.assertIn("error", body)

    def test_stopped_is_423(self):
        with tempfile.TemporaryDirectory() as tmp:
            qs = self._load(tmp)
            with running_server(qs.Handler) as port:
                code, _, _ = self._post(port, "/control/stop", {}, self.TOKEN)
                self.assertEqual(code, 200)
                code, headers, body = self._post(
                    port, "/token/live", {}, self.TOKEN)
            self.assertEqual(code, 423)
            self.assertEqual(headers.get("Retry-After"), "120")


if __name__ == "__main__":
    unittest.main(verbosity=2)
