#!/bin/sh
# Run every test suite in this repository.
#
#   sh scripts/test_all.sh
#
# Continues through all suites and exits non-zero if any suite fails.
set -u

cd "$(dirname "$0")/.." || exit 2

PYTHONDONTWRITEBYTECODE=1
export PYTHONDONTWRITEBYTECODE

failed=""

run_suite() {
    name="$1"
    shift
    printf '\n== %s ==\n' "$name"
    if "$@"; then
        printf '%s\n' "-- PASS: $name"
    else
        printf '%s\n' "-- FAIL: $name"
        failed="$failed $name"
    fi
}

if [ -d musephone/common/tests ]; then
    run_suite "musephone/common" python3 -m unittest discover -s musephone/common/tests -t . -q
else
    printf '\n== musephone/common ==\n-- SKIP (no musephone/common/tests)\n'
fi

if [ -d dedicated-phone/phone-bridge/tests ]; then
    run_suite "dedicated-phone/phone-bridge" python3 -m unittest discover -s dedicated-phone/phone-bridge/tests -t dedicated-phone/phone-bridge -q
else
    printf '\n== dedicated-phone/phone-bridge ==\n-- SKIP (no dedicated-phone/phone-bridge/tests)\n'
fi

if [ -d phone-call/tests ]; then
    run_suite "phone-call" sh -c 'cd phone-call && python3 -m unittest discover -s tests -q'
else
    printf '\n== phone-call ==\n-- SKIP (no phone-call/tests)\n'
fi

if [ -f voice-conversation/voice-system/tests/run-tests.sh ]; then
    run_suite "voice-conversation/voice-system" sh voice-conversation/voice-system/tests/run-tests.sh
else
    printf '\n== voice-conversation/voice-system ==\n-- SKIP (no run-tests.sh)\n'
fi

if [ -n "$failed" ]; then
    printf '\nFAILED suites:%s\n' "$failed" >&2
    exit 1
fi
printf '\nAll suites passed.\n'
exit 0
