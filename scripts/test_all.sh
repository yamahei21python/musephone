#!/bin/sh
# Run every test suite in this repository.
#
#   sh scripts/test_all.sh
#
# Runs the suites in parallel, prints each suite's output grouped under its
# own header (in a fixed order), continues through all suites and exits
# non-zero if any suite fails.
set -u

cd "$(dirname "$0")/.." || exit 2

PYTHONDONTWRITEBYTECODE=1
export PYTHONDONTWRITEBYTECODE

tmp=$(mktemp -d "${TMPDIR:-/tmp}/musephone-test.XXXXXX") || exit 2
# 片付けは EXIT のみ。INT/HUP/TERM は明示的に exit する
# (trap で rm だけ実行するとシグナルを飲み込み、wait 中断後も続行して
#  誤った PASS/FAIL 集計になる)。
trap 'rm -rf "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 129' HUP
trap 'exit 143' TERM

idx=0
: >"$tmp/suites"
: >"$tmp/pids"

launch() {
    name="$1"
    shift
    idx=$((idx + 1))
    printf '%s %s\n' "$idx" "$name" >>"$tmp/suites"
    "$@" >"$tmp/$idx.out" 2>&1 &
    printf '%s %s\n' "$idx" "$!" >>"$tmp/pids"
}

skip() {
    name="$1"
    msg="$2"
    idx=$((idx + 1))
    printf '%s %s\n' "$idx" "$name" >>"$tmp/suites"
    printf '%s\n' "$msg" >"$tmp/$idx.out"
    printf '%s\n' skip >"$tmp/$idx.rc"
}

if [ -d musephone/common/tests ]; then
    launch "musephone/common" python3 -m unittest discover -s musephone/common/tests -t . -q
else
    skip "musephone/common" "-- SKIP (no musephone/common/tests)"
fi

if [ -d dedicated-phone/phone-bridge/tests ]; then
    launch "dedicated-phone/phone-bridge" python3 -m unittest discover -s dedicated-phone/phone-bridge/tests -t dedicated-phone/phone-bridge -q
else
    skip "dedicated-phone/phone-bridge" "-- SKIP (no dedicated-phone/phone-bridge/tests)"
fi

if [ -d phone-call/tests ]; then
    launch "phone-call" sh -c 'cd phone-call && python3 -m unittest discover -s tests -q'
else
    skip "phone-call" "-- SKIP (no phone-call/tests)"
fi

if [ -f voice-conversation/voice-system/tests/run-tests.sh ]; then
    launch "voice-conversation/voice-system" sh voice-conversation/voice-system/tests/run-tests.sh
else
    skip "voice-conversation/voice-system" "-- SKIP (no run-tests.sh)"
fi

while IFS=' ' read -r i pid; do
    if wait "$pid"; then
        rc=0
    else
        rc=$?
    fi
    printf '%s\n' "$rc" >"$tmp/$i.rc"
done <"$tmp/pids"

failed=""
while IFS=' ' read -r i name; do
    printf '\n== %s ==\n' "$name"
    if [ -s "$tmp/$i.out" ]; then
        cat "$tmp/$i.out"
        if [ -n "$(tail -c 1 "$tmp/$i.out")" ]; then
            printf '\n'
        fi
    fi
    rc=$(cat "$tmp/$i.rc")
    if [ "$rc" = "skip" ]; then
        continue
    elif [ "$rc" -eq 0 ]; then
        printf '%s\n' "-- PASS: $name"
    else
        printf '%s\n' "-- FAIL: $name"
        failed="$failed $name"
    fi
done <"$tmp/suites"

if [ -n "$failed" ]; then
    printf '\nFAILED suites:%s\n' "$failed" >&2
    exit 1
fi
printf '\nAll suites passed.\n'
exit 0
