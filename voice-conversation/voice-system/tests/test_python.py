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
import sys
import unittest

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
        }
        self.assertEqual(relay.mask_fields(sample), diag.mask_fields(sample))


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
