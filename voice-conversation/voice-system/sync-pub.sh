#!/bin/bash
# Regenerate pub/ from the canonical sources, then verify the result.
#
# pub/ is what queue_server.py serves at /pub/ for the phone's one-time
# setup: pub/setup.sh fetches relay.py, relay-run.sh and client.html from
# there and installs them into ~/relay on the phone. Editing pub/ by hand
# let it drift from the real code once already (the phone kept downloading
# the pre-fix relay), so treat pub/ as build output: change the source,
# then run this script.
set -e
cd "$(dirname "$0")"

for src in relay/relay.py relay/relay-run.sh client.html; do
  [ -f "$src" ] || { echo "missing source: $src" >&2; exit 1; }
done

cp relay/relay.py     pub/relay.py
cp relay/relay-run.sh pub/relay-run.sh
cp client.html        pub/client.html
chmod +x pub/relay-run.sh

# 1) every pub/ file must be byte-identical to its source
# 2) every pub/ file must be in the queue's /pub/ allowlist, or setup.sh
#    gets a 404 and the phone cannot be provisioned
status=0
for pair in "relay/relay.py:pub/relay.py" \
            "relay/relay-run.sh:pub/relay-run.sh" \
            "client.html:pub/client.html"; do
  src=${pair%%:*}
  dst=${pair##*:}
  if cmp -s "$src" "$dst"; then
    echo "ok    $src -> $dst"
  else
    echo "DIFF  $src -> $dst" >&2
    status=1
  fi
  name=$(basename "$dst")
  if ! grep -q "\"$name\"" queue_server.py; then
    echo "WARN  $name is not in the /pub/ allowlist of queue_server.py" >&2
    status=1
  fi
done

exit $status
