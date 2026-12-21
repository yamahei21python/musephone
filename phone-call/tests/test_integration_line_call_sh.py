"""line_call.sh の呼び出し順・失敗時停止・hangup 検証 (bash stub 使用)。"""
import os
import stat
import subprocess
import tempfile
import unittest

import helpers  # noqa: F401

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "line_call.sh")

STUB = """#!/usr/bin/env bash
LOG="${STUB_LOG:?}"
shift   # android_control.py (PY が python の代わりに呼ばれるため)
CMD="$1"
shift
{
  printf '%s' "$CMD"
  for a in "$@"; do printf ' %s' "$a"; done
  printf '\\n'
} >> "$LOG"
if [ "$CMD" = "verify" ]; then
  KW="${1:-}"
  if [ -n "${STUB_FAIL_KEYWORDS:-}" ]; then
    IFS=',' read -r -a FAILS <<< "$STUB_FAIL_KEYWORDS"
    for f in "${FAILS[@]}"; do
      if [ "$KW" = "$f" ]; then exit 1; fi
    done
  fi
fi
exit 0
"""


class TestLineCallSh(unittest.TestCase):
    def _run(self, args, friend="本人", fail_keywords=None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        stub = os.path.join(td.name, "stub.sh")
        with open(stub, "w") as f:
            f.write(STUB)
        os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
        log = os.path.join(td.name, "calls.log")
        open(log, "w").close()
        shot_dir = os.path.join(td.name, "shots")
        env = os.environ.copy()
        env.pop("LINE_FRIEND_NAME", None)
        env.pop("STUB_FAIL_KEYWORDS", None)
        env["PYTHON"] = stub
        env["STUB_LOG"] = log
        env["LINE_CALL_SHOT_DIR"] = shot_dir
        if friend is not None:
            env["LINE_FRIEND_NAME"] = friend
        if fail_keywords:
            env["STUB_FAIL_KEYWORDS"] = fail_keywords
        r = subprocess.run(["bash", SCRIPT, *args], env=env,
                           capture_output=True, text=True, timeout=20)
        with open(log) as f:
            calls = [ln.split(" ") for ln in f.read().splitlines() if ln]
        return r, calls, shot_dir

    def _cmds(self, calls):
        return [c[0] for c in calls]

    def test_call_order_and_exit0(self):
        r, calls, shot_dir = self._run(["call"])
        self.assertEqual(r.returncode, 0, r.stderr)
        cmds = self._cmds(calls)
        self.assertEqual(cmds, [
            "home", "launch", "shot", "verify", "tap", "shot", "verify",
            "verify", "tap", "shot", "verify", "tap", "shot", "verify",
        ])
        # home / launch
        self.assertEqual(calls[0], ["home", "--wait", "1"])
        self.assertEqual(calls[1],
                         ["launch", "jp.naver.line.android", "--wait", "3"])
        # verify 順序とキーワード
        verifies = [c[1] for c in calls if c[0] == "verify"]
        self.assertEqual(verifies, [
            "友だち", "音声通話", "本人", "音声通話を開始しますか", "マイクを"])
        # tap 座標順
        taps = [c[1:3] for c in calls if c[0] == "tap"]
        self.assertEqual(taps, [
            ["250", "840"], ["288", "1205"], ["485", "830"]])
        # スクショは step1..4 が shot_dir 内
        shots = [c[1] for c in calls if c[0] == "shot"]
        self.assertEqual(len(shots), 4)
        for s in shots:
            self.assertTrue(s.startswith(shot_dir), s)
        self.assertTrue(any(s.endswith("step4-calling.png") for s in shots))

    def test_call_missing_friend_name_exit2_no_calls(self):
        r, calls, _ = self._run(["call"], friend=None)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(calls, [])

    def test_call_verify_failure_stops_before_next_tap(self):
        r, calls, _ = self._run(
            ["call"], fail_keywords="音声通話を開始しますか")
        self.assertEqual(r.returncode, 1)
        taps = [c[1:3] for c in calls if c[0] == "tap"]
        # 失敗した verify 以降の tap (485 830) は実行されない
        self.assertEqual(taps, [["250", "840"], ["288", "1205"]])
        self.assertFalse(any(c[0] == "tap" and c[1] == "485" for c in calls))
        shots = [c[1] for c in calls if c[0] == "shot"]
        self.assertTrue(any("fail-" in s for s in shots), shots)

    def test_hangup_order_and_residual_check(self):
        r, calls, _ = self._run(["hangup"], fail_keywords="マイクを")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._cmds(calls), [
            "tap", "force-stop", "home", "shot", "verify"])
        self.assertEqual(calls[0], ["tap", "360", "1265", "--wait", "2"])
        self.assertEqual(calls[1], ["force-stop", "jp.naver.line.android"])
        self.assertEqual(calls[2], ["home", "--wait", "1"])
        self.assertEqual(calls[4], ["verify", "マイクを", "--timeout", "1"])
        shots = [c[1] for c in calls if c[0] == "shot"]
        self.assertFalse(any("fail-" in s for s in shots), shots)

    def test_hangup_residual_call_screen_fails_with_shot(self):
        r, calls, _ = self._run(["hangup"])
        self.assertEqual(r.returncode, 1)
        shots = [c[1] for c in calls if c[0] == "shot"]
        self.assertTrue(any(s.endswith("fail-hangup.png") for s in shots),
                        shots)


if __name__ == "__main__":
    unittest.main()
