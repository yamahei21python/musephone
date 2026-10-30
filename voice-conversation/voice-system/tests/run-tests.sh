#!/bin/sh
# Run every test that does not need a phone, a VM or a network.
#
#   ./tests/run-tests.sh
#
# Two suites:
#   test_python.py       - masking, WAV headers, Retry-After, module syntax
#   test_client_pure.mjs - the state machine and audio scheduler, read out
#                          of the shipped client.html (so what is tested is
#                          what deploys)
set -u
cd "$(dirname "$0")/.." || exit 1

fail=0

echo "== python =="
if python3 -m unittest discover -s tests -p 'test_*.py'; then
  :
else
  fail=1
fi

echo
echo "== client (pure blocks) =="
if command -v node >/dev/null 2>&1; then
  if node tests/test_client_pure.mjs; then
    :
  else
    fail=1
  fi
else
  echo "node not found - skipping the client suite"
fi

echo
if [ "$fail" -ne 0 ]; then
  echo "FAILED"
  exit 1
fi
echo "OK"
